import json
import os
import sys
import threading
import time
from unittest import mock

from company import paths, render, roster, status
from tests.helpers import Case

SAMPLE = [
    {"kind": "interactive", "status": "busy", "sessionId": "2b494d3a-ecb8-56a2-b310-fc6cd3f96c66", "name": "示例App", "pid": 101},
    {"kind": "interactive", "status": "idle", "sessionId": "fef073ee-474b-5605-9d56-a3951a6df728", "name": "示例App-iOS 开发", "pid": 102},
    {"kind": "background", "state": "blocked", "id": "aaaa1111", "sessionId": "aaaa1111-0000-4000-8000-000000000001", "name": "花名册以外的会话"},
    {"kind": "background", "state": "working", "status": "busy", "id": "bbbb2222", "sessionId": "bbbb2222-0000-4000-8000-000000000002", "name": "App 开发部-文案", "pid": 103},
    {"kind": "background", "state": "failed", "id": "cccc3333", "sessionId": "cccc3333-0000-4000-8000-000000000003", "name": "示例App"},
]

class TestStatus(Case):
    def setUp(self):
        super().setUp(); self.fake('agents.json', json.dumps(SAMPLE)); self.doc = roster.load()

    def person(self, pid): return roster.by_id(self.doc, pid)

    def test_snapshot_caches_for_four_seconds(self):
        a = status.snapshot(); n = len(self.calls()); b = status.snapshot()
        self.assertEqual(len(self.calls()), n)
        self.assertFalse(a['stale']); self.assertEqual(a['by_sid'].keys(), b['by_sid'].keys())
        self.assertGreater(len(self.calls_after(lambda: status.snapshot(max_age=0))), 0)

    def test_failure_keeps_last_snapshot_and_marks_stale(self):
        status.snapshot(); self.fake('agents_rc', '1')
        s = status.snapshot(max_age=0)
        self.assertTrue(s['stale']); self.assertIn('2b494d3a-ecb8-56a2-b310-fc6cd3f96c66', s['by_sid'])

    def test_failure_without_cache_is_empty_and_stale(self):
        self.fake('agents_rc', '1')
        self.assertEqual((status.snapshot()['stale'], status.snapshot()['by_sid']), (True, {}))

    def test_many_at_once_ask_claude_once(self):
        # 十几个任务栏常在同一秒发现缓存过期（真 zellij 里实测每 4 秒同时起 11 个）：只让一个去查，别的用它查到的
        self.fake('agents_sleep', '0.3')
        out = []
        threads = [threading.Thread(target=lambda: out.append(status.snapshot())) for _ in range(8)]
        n = len(self.calls())
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(self.calls()) - n, 1)
        self.assertEqual([(s['stale'], len(s['by_sid'])) for s in out], [(False, len(SAMPLE))] * 8)

    def test_failure_is_remembered_within_ttl(self):
        # 查失败了也记一笔：有效期内别的任务栏不再一个接一个去查，照样标过期
        status.snapshot(); self.fake('agents_rc', '1')
        self.assertTrue(status.snapshot(max_age=0)['stale'])
        self.assertEqual(self.calls_after(status.snapshot), [])
        s = status.snapshot()
        self.assertTrue(s['stale']); self.assertIn('2b494d3a-ecb8-56a2-b310-fc6cd3f96c66', s['by_sid'])

    def test_cache_dir_failure_returns_empty_stale_snapshot(self):
        paths.cache_dir().write_text('不是目录', encoding='utf-8')
        s = status.snapshot()
        self.assertTrue(s['stale'])
        self.assertTrue(s['failed'])
        self.assertEqual((s['by_sid'], s['all'], s['helpers']), ({}, [], []))

    def test_lock_failure_keeps_disk_cache(self):
        before = status.snapshot()
        lock = paths.cache_dir() / 'status.lock'
        lock.unlink()
        lock.mkdir()
        with mock.patch.object(status.time, 'time', return_value=before['at'] + status.CACHE_TTL + 1):
            after = status.snapshot()
        self.assertTrue(after['stale'])
        self.assertTrue(after['failed'])
        self.assertEqual(after['by_sid'].keys(), before['by_sid'].keys())

    def test_of_table(self):
        s = status.snapshot()
        rep = lambda state, ok=True: {'state': state, 'ok': ok, 'body': '', 'mtime': 0, 'path': None}
        self.assertEqual(status.of(self.person('app'), s, None), ('busy', '在忙'))          # 同名的出错旧会话不影响它
        self.assertEqual(status.of(self.person('app'), s, rep('卡住了')), ('busy', '在忙'))   # 在忙压过旧汇报
        self.assertEqual(status.of(self.person('app-ios'), s, None), ('idle', '空闲'))
        self.assertEqual(status.of(self.person('app-ios'), s, rep('做完了')), ('report', '做完了'))
        self.assertEqual(status.of(self.person('app-ios'), s, rep('等验收')), ('wait', '等验收'))
        self.assertEqual(status.of(self.person('app-ios'), s, rep('卡住了')), ('hot', '卡住了'))
        self.assertEqual(status.of(self.person('app-ios'), s, rep(None, ok=False)), ('hot', '汇报格式不对'))
        self.assertEqual(status.of(self.person('app-3d'), s, None), ('off', '没开'))
        self.assertEqual(status.of(self.person('grok'), s, None), ('ext', ''))
        self.assertEqual(status.of({'id': 'x', 'role': 'staff', 'dept': 'App 开发部', 'name': '新人'}, s, None), ('none', '没有会话'))
        blocked = dict(self.person('app-3d'), sid='aaaa1111-0000-4000-8000-000000000001')
        self.assertEqual(status.of(blocked, s, rep('做完了')), ('wait', '等回话'))
        failed = dict(self.person('app-3d'), sid='cccc3333-0000-4000-8000-000000000003')
        self.assertEqual(status.of(failed, s, None), ('hot', '出错'))
        # I3：派过活（expect_at）却没交汇报。宽限期内不报；过了宽限期没汇报、或者最新汇报比派活早 → 没交汇报；有更新的汇报照汇报显示
        now = time.time()
        sent = lambda ago: dict(self.person('app-3d'), expect_report='/r.md', expect_at=now - ago)
        late = status.REPORT_GRACE + 5
        self.assertEqual(status.of(sent(10), s, None), ('off', '没开'))
        self.assertEqual(status.of(sent(late), s, None), ('hot', '没交汇报'))
        self.assertEqual(status.of(sent(late), s, dict(rep('做完了'), mtime=now - late - 100)), ('hot', '没交汇报'))   # 上一件事的「做完了」
        self.assertEqual(status.of(sent(late), s, dict(rep('做完了'), mtime=now - 1)), ('report', '做完了'))
        self.assertEqual(status.of(dict(sent(late), sid='bbbb2222-0000-4000-8000-000000000002'), s, None), ('busy', '在忙'))   # 在忙压过它
        self.assertEqual(status.REPORT_GRACE, 60)

    def test_working_without_process_is_not_busy(self):
        # 12-04 App leader：进程早没了，claude agents 还写着 state=working，被当成在忙，拍板回话两个钟头没送
        rows = [{'kind': 'background', 'state': 'working', 'id': 'dddd4444', 'sessionId': 'dddd4444-0000-4000-8000-000000000004', 'name': 'x'},
                {'kind': 'background', 'state': 'working', 'id': 'eeee5555', 'sessionId': 'eeee5555-0000-4000-8000-000000000005', 'name': 'y', 'pid': 9}]
        by = status._parse(rows)['by_sid']
        self.assertEqual([by[r['sessionId']]['busy'] for r in rows], [False, True])

    def test_idle_process_with_stale_working_state_is_not_busy(self):
        # 12-11 数据组 leader：进程在、status=idle，state 还停在 working，被当成在忙，拍板回话（food-8）一直不送。行是当时 claude agents --json 的原样
        rows = [{'pid': 50456, 'id': '1b48d3d3', 'kind': 'background', 'sessionId': '1b48d3d3-3f99-45e9-bbad-80f491e58807', 'name': '数据专项组-leader-1209-0749', 'status': 'idle', 'state': 'working'}]
        self.assertFalse(status._parse(rows)['by_sid'][rows[0]['sessionId']]['busy'])

    def test_report_grace_can_be_shortened_by_env(self):
        # 只给试验脚本用：COMPANY_REPORT_GRACE 把宽限期调短；写坏了照默认 60 秒
        self.addCleanup(os.environ.pop, 'COMPANY_REPORT_GRACE', None)
        s, p = status.snapshot(), dict(self.person('app-3d'), expect_report='/r.md', expect_at=time.time() - 10)
        self.assertEqual(status.of(p, s, None), ('off', '没开'))
        os.environ['COMPANY_REPORT_GRACE'] = '5'
        self.assertEqual(status.of(p, s, None), ('hot', '没交汇报'))
        os.environ['COMPANY_REPORT_GRACE'] = '五秒'
        self.assertEqual(status.of(p, s, None), ('off', '没开'))

    def test_outside_waiting_counts_only_non_roster(self):
        self.assertEqual(status.outside_waiting(status.snapshot(), self.doc), 1)

    def test_outside_waiting_ignores_old_sids(self):
        # 换班下岗的旧会话停在 blocked，不能算成「任务栏以外还有 N 个在等你」
        self.person('app')['old_sids'] = ['aaaa1111-0000-4000-8000-000000000001']
        self.assertEqual(status.outside_waiting(status.snapshot(), self.doc), 0)

    def test_outside_waiting_ignores_archived(self):
        self.doc['archived'] = [{'id': 'x', 'sid': 'aaaa1111-0000-4000-8000-000000000002', 'old_sids': ['aaaa1111-0000-4000-8000-000000000003']}]
        snap = {'by_sid': {'aaaa1111-0000-4000-8000-000000000002': {'waiting': True}, 'aaaa1111-0000-4000-8000-000000000003': {'waiting': True}}}
        self.assertEqual(status.outside_waiting(snap, self.doc), 0)

    def transcript(self, sid, read):
        """末行 assistant 的 usage 三项合计 1 + read。"""
        d = paths.projects_dir() / '-Users-someone'; d.mkdir(parents=True, exist_ok=True)
        f = d / (sid + '.jsonl')
        f.write_text(json.dumps({'type': 'assistant', 'message': {'id': 'm', 'usage': {
            'input_tokens': 1, 'cache_read_input_tokens': read, 'cache_creation_input_tokens': 0, 'output_tokens': 9}}}) + '\n', encoding='utf-8')
        return f

    def test_handoff_hint_when_idle_over_threshold(self):
        from company import card
        self.assertEqual((status.HANDOFF_AT, card.HANDOFF_AT), (200000, 200000))
        s = status.snapshot()
        self.transcript(self.person('app-ios')['sid'], 249999)      # 空闲
        self.transcript(self.person('app')['sid'], 249999)          # 在忙
        self.transcript(self.person('app-3d')['sid'], 199998)       # 没开，合计 199999
        self.assertEqual(status.of(self.person('app-ios'), s, None), ('idle', '空闲 · 该换班'))
        self.assertEqual(status.of(self.person('app'), s, None), ('busy', '在忙'))
        self.assertEqual(status.of(self.person('app-3d'), s, None), ('off', '没开'))
        rep = {'state': '等验收', 'ok': True, 'body': '', 'mtime': 0, 'path': None}
        self.assertEqual(status.of(self.person('app-ios'), s, rep), ('wait', '等验收'))   # 等他的事不加提示

    def test_connection_error_shows_red_without_the_quota_alert(self):
        # 12-07：断网后会话停在连接报错上；标红写明原因，但顶上那条「额度用完 · 去换模型」不能把它算进去
        sid = 'aaaa1111-0000-4000-8000-000000000001'                    # 状态是 blocked
        d = paths.projects_dir() / '-Users-someone'; d.mkdir(parents=True, exist_ok=True)
        (d / (sid + '.jsonl')).write_text(json.dumps({
            'type': 'assistant', 'isApiErrorMessage': True, 'error': 'server_error', 'uuid': 'n1',
            'timestamp': '2026-12-06T22:25:00.288Z', 'message': {'model': '<synthetic>', 'content': [{'type': 'text',
            'text': 'API Error: Connection refused — a firewall or proxy may be blocking it (ECONNREFUSED)'}]}}) + '\n', encoding='utf-8')
        s = status.snapshot()
        p = dict(self.person('app-3d'), sid=sid)
        self.assertEqual(status.of(p, s, None), ('quota', '连不上模型'))
        rows = render.build_rows([p], s, {})
        self.assertNotIn('alert', [r['kind'] for r in rows])

    def test_quota_limit_shows_red_instead_of_waiting(self):
        # 12-04：某部门 leader 卡在 Fable 额度上，任务栏却写「等回话」，他以为在等他
        sid = 'aaaa1111-0000-4000-8000-000000000001'                    # 状态是 blocked
        d = paths.projects_dir() / '-Users-someone'; d.mkdir(parents=True, exist_ok=True)
        f = d / (sid + '.jsonl')
        def write(*recs):
            f.write_text(''.join(json.dumps(r) + '\n' for r in recs), encoding='utf-8')
        hard = {'type': 'assistant', 'isApiErrorMessage': True, 'error': 'rate_limit', 'uuid': 'h1',
                'timestamp': '2026-12-04T14:43:41.000Z', 'message': {'content': [{'type': 'text',
                'text': "You've hit your Fable limit · resets 8am (Asia/Shanghai). Run /usage-credits to continue or switch models with /model."}]}}
        write({'type': 'user', 'uuid': 'u1', 'timestamp': '2026-12-04T14:43:34.000Z', 'message': {'content': '拍板页回话'}}, hard)
        s = status.snapshot()
        p = dict(self.person('app-3d'), sid=sid)
        cat, text = status.of(p, s, None)
        self.assertEqual(cat, 'quota')
        self.assertTrue(text.startswith('Fable 用完 '), text)
        self.assertEqual(status.of(dict(p, sid='bbbb2222-0000-4000-8000-000000000002'), s, None), ('busy', '在忙'))   # 在忙压过它
        write(hard, {'type': 'user', 'uuid': 'u2', 'timestamp': '2026-12-04T14:50:00.000Z', 'message': {'content': '继续'}})
        self.assertEqual(status.of(p, s, None), ('wait', '等回话'))          # 他说过话：不再算卡着
        rows = render.build_rows([dict(p, sid=sid)], s, {})
        self.assertNotIn('alert', [r['kind'] for r in rows])
        write(hard)
        rows = render.build_rows([p], s, {})
        alert = [r for r in rows if r['kind'] == 'alert']
        self.assertEqual([r['text'] for r in alert], ['1 个额度用完 · 去那页 /model 换模型'])
        for width in (20, 36):
            self.assertEqual(render.dw(render.plain(render.render_line(alert[0], width, None, False))), width)

    def test_ctx_cached_rereads_only_on_change(self):
        sid = self.person('app-ios')['sid']
        f = self.transcript(sid, 249999)
        self.assertEqual(status.ctx_cached(sid), 250000)
        st = f.stat()
        f.write_bytes(b'x' * st.st_size)                             # 读不出长度，但修改时间、大小都不变
        os.utime(str(f), ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertIsNone(status.context_tokens(sid))
        self.assertEqual(status.ctx_cached(sid), 250000)             # 没重读
        self.transcript(sid, 2999999)                                # 大小变了
        self.assertEqual(status.ctx_cached(sid), 3000000)
        self.assertIsNone(status.ctx_cached('00000000-0000-4000-8000-000000000000'))

    def test_context_tokens_reads_tail_of_big_file(self):
        sid = 'c7185d3a-37d4-5e96-8476-47ad7ab4e7bd'
        d = paths.projects_dir() / '-Users-someone'; d.mkdir(parents=True)
        line = lambda i, r, w: json.dumps({'type': 'assistant', 'message': {'id': 'm', 'usage': {'input_tokens': i, 'cache_read_input_tokens': r, 'cache_creation_input_tokens': w, 'output_tokens': 9}}})
        with open(d / (sid + '.jsonl'), 'w', encoding='utf-8') as f:
            f.write(line(1, 2, 3) + '\n'); f.write(('{"type": "user", "pad": "%s"}\n' % ('字' * 1000)) * 3000)
            f.write(line(584, 700000, 44000) + '\n'); f.write('{"type": "user"}\n')
        t = time.time()
        self.assertEqual(status.context_tokens(sid), 744584)
        self.assertLess(time.time() - t, 1.0)
        self.assertIsNone(status.context_tokens('00000000-0000-4000-8000-000000000000'))

    def test_corrupt_cache_is_ignored(self):
        f = paths.cache_dir() / 'status.json'; f.parent.mkdir(parents=True); f.write_text('{"at": 1', encoding='utf-8')
        s = status.snapshot()
        self.assertFalse(s['stale']); self.assertIn('2b494d3a-ecb8-56a2-b310-fc6cd3f96c66', s['by_sid'])

    def test_b9_read_cache_drops_non_dict_elements(self):
        from company import moved
        f = paths.cache_dir() / 'status.json'
        f.parent.mkdir(parents=True, exist_ok=True)
        good_sid = '2b494d3a-ecb8-56a2-b310-fc6cd3f96c66'
        bad_sid = 'fef073ee-474b-5605-9d56-a3951a6df728'
        f.write_text(json.dumps({
            'at': time.time(),
            'by_sid': {good_sid: {'alive': True, 'busy': True}, bad_sid: '坏元素', 'x': 123, 'y': None},
            'all': [{'sid': good_sid, 'alive': True}, '坏行', 42, None, [1, 2]],
            'failed': False,
        }), encoding='utf-8')
        snap = status.snapshot(max_age=3600)
        self.assertEqual(list(snap['by_sid'].keys()), [good_sid])
        self.assertEqual(snap['all'], [{'sid': good_sid, 'alive': True}])
        self.assertEqual(status.of(self.person('app-ios'), snap, None), ('off', '没开'))
        self.assertEqual(moved.find(self.doc, snap), [])

    def test_b10_future_cache_at_is_not_treated_as_fresh(self):
        f = paths.cache_dir() / 'status.json'
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({'at': time.time() + 3600, 'by_sid': {}, 'all': [], 'failed': False}), encoding='utf-8')
        n = len(self.calls())
        snap = status.snapshot(max_age=4)
        self.assertGreater(len(self.calls()), n)
        self.assertIn('2b494d3a-ecb8-56a2-b310-fc6cd3f96c66', snap['by_sid'])

    def test_session_exists(self):
        # 叫得回来的会话：有对话记录，或者登记在后台会话列表里（刚转到后台、一句话没说就停掉的还没有对话记录，11-18 实测叫得回来）
        s = status.snapshot()
        self.assertTrue(status.session_exists('cccc3333-0000-4000-8000-000000000003', s))    # 停掉的后台会话，没有对话记录
        self.assertTrue(status.session_exists('aaaa1111-0000-4000-8000-000000000001', s))    # 后台、没 pid
        self.assertFalse(status.session_exists('fef073ee-474b-5605-9d56-a3951a6df728', s))   # 开在窗口里、没有对话记录
        sid = 'c7185d3a-37d4-5e96-8476-47ad7ab4e7bd'
        self.assertFalse(status.session_exists(sid, s))                                       # 不在列表里、没有对话记录
        d = paths.projects_dir() / '-Users-someone'; d.mkdir(parents=True)
        (d / (sid + '.jsonl')).write_text('{}\n', encoding='utf-8')
        self.assertTrue(status.session_exists(sid, s))

    def test_has_transcript(self):
        sid = 'c7185d3a-37d4-5e96-8476-47ad7ab4e7bd'
        self.assertFalse(status.has_transcript(sid))
        d = paths.projects_dir() / '-Users-someone'; d.mkdir(parents=True)
        (d / (sid + '.jsonl')).write_text('{}\n', encoding='utf-8')
        self.assertTrue(status.has_transcript(sid))


PS = """??       /Users/someone/.local/bin/agy -p 写初稿 --mode auto
ttys003  /Users/someone/.grok/bin/grok
??       /usr/bin/python3 /Users/someone/agent-company/bin/superclaude pane agy
??       /bin/bash -c agy -p hello
ttys001  -zsh
"""


class TestHelperBusy(Case):
    """外包 Agent 在不在干活：leader 用 `agy -p` / `grok -p` 派的活没有终端，任务栏按进程认（老板 11-19 要看得到）。"""
    def setUp(self):
        super().setUp(); self.fake('agents.json', json.dumps(SAMPLE)); self.doc = roster.load()

    def of(self, pid):
        return status.of(roster.by_id(self.doc, pid), status.snapshot(max_age=0), None)

    def test_headless_process_shows_busy(self):
        self.fake('ps.txt', PS)
        self.assertEqual(self.of('agy'), ('busy', '在忙'))

    def test_other_taskbars_reading_the_cache_see_busy_too(self):
        # 十几个任务栏里只有一个真去查，其余读缓存：读回来的也得带着「谁在忙」，不然只有一个窗口显示在忙
        self.fake('ps.txt', PS)
        status.snapshot(max_age=0)
        cached = status.snapshot(max_age=3600)
        self.assertEqual(status.of(roster.by_id(self.doc, 'agy'), cached, None), ('busy', '在忙'))

    def test_failed_refresh_keeps_last_known_busy(self):
        self.fake('ps.txt', PS)
        status.snapshot(max_age=0)
        self.fake('agents.json', '不是 JSON')            # 下一次查 claude 失败：留着旧状态，外包那一行也别跟着变
        snap = status.snapshot(max_age=0)
        self.assertTrue(snap['stale'])
        self.assertEqual(status.of(roster.by_id(self.doc, 'agy'), snap, None), ('busy', '在忙'))

    def test_window_he_opened_himself_does_not_count(self):
        self.fake('ps.txt', PS)                       # grok 那一行有终端：是他自己开着的界面
        self.assertEqual(self.of('grok'), ('ext', ''))
        self.fake('ps.txt', PS.replace('ttys003', '??     '))
        self.assertEqual(self.of('grok'), ('busy', '在忙'))

    def test_lines_copied_from_this_machine(self):
        real = ('??       node /Users/someone/.local/bin/agy -p 只回一个字：好\n??       (grok-1.0.89-maco)\n??       <defunct>\n'
                '??       /bin/bash -lc source "$HOME/.bashrc" 2>/dev/null; builtin printf \'%s%s\'\n??       (bash)\n')
        self.fake('ps.txt', real)                      # 只有这些过渡样子时：都不算，也不报错
        self.assertEqual(status.snapshot(max_age=0)['helpers'], [])
        self.fake('ps.txt', real + '??       agy -p 只回一个字：好\n??       grok -p 只回一个字：好 --max-turns 1\n')
        self.assertEqual(status.snapshot(max_age=0)['helpers'], ['Agy', 'Grok'])

    def test_helpers_busy_recognizes_agy_print_and_ignores_daemon(self):
        for line in ('??       agy -p hello\n',
                     '??       /Users/username/.local/bin/agy --mode auto -p hi\n',
                     '??       /Users/username/.local/bin/agy --print hi\n',
                     '??       agy --prompt=hi\n'):
            with self.subTest(line=line):
                self.fake('ps.txt', line)
                self.assertEqual(status.snapshot(max_age=0)['helpers'], ['Agy'])
        idle_ps = ('??       /Users/username/.local/bin/agy remote-control serve\n'
                   '??       agy remote-control start\n'
                   '??       /Applications/Antigravity.app/Contents/MacOS/agy\n'
                   'ttys001  /Users/username/.local/bin/agy -p hi\n'
                   '??       /usr/bin/python3 /Users/username/agent-company/bin/superclaude pane agy\n')
        self.fake('ps.txt', idle_ps)
        self.assertEqual(status.snapshot(max_age=0)['helpers'], [])

    def test_no_process_means_idle(self):
        for pid in ('agy', 'grok', 'deepseek'):
            self.assertEqual(self.of(pid), ('ext', ''))

    def test_other_commands_mentioning_agy_do_not_count(self):
        self.fake('ps.txt', '\n'.join(PS.splitlines()[2:]) + '\n')    # 只剩任务栏自己的 pane agy 和 bash -c
        self.assertEqual(self.of('agy'), ('ext', ''))

    def test_ps_failing_does_not_break_the_snapshot(self):
        for name, setup in (('退出码非 0', lambda: self.fake('ps_rc', '1')),
                            ('命令起不来', lambda: os.environ.__setitem__('COMPANY_PS', str(self.tmp / '没有这个命令')))):
            with self.subTest(name):
                setup()
                snap = status.snapshot(max_age=0)
                self.assertFalse(snap['stale']); self.assertEqual(snap['helpers'], [])
                self.assertIn('2b494d3a-ecb8-56a2-b310-fc6cd3f96c66', snap['by_sid'])

    def test_old_cache_without_helpers_key_is_fine(self):
        snap = status.snapshot(max_age=0); snap.pop('helpers', None)
        self.assertEqual(status.of(roster.by_id(self.doc, 'agy'), snap, None), ('ext', ''))

    def test_registered_assist_shows_one_department_or_department_count(self):
        agy_p = roster.by_id(self.doc, 'agy')
        one = {'by_sid': {}, 'helpers': [], 'assists': [{'engine': 'Agy', 'dept': 'App 开发部'}]}
        self.assertEqual(status.of(agy_p, one, None), ('busy', '帮 App 开发部'))
        two = dict(one, assists=one['assists'] + [{'engine': 'Agy', 'dept': '数据专项组'}])
        self.assertEqual(status.of(agy_p, two, None), ('busy', '帮 2 个部门'))
        same = dict(one, assists=one['assists'] * 2)
        self.assertEqual(status.of(agy_p, same, None), ('busy', '帮 App 开发部'))
        other = dict(one, assists=[{'engine': 'Grok', 'dept': 'App 开发部'}])
        self.assertEqual(status.of(agy_p, other, None), ('ext', ''))

    def test_registered_assist_precedes_process_fallback(self):
        agy_p = roster.by_id(self.doc, 'agy')
        self.assertEqual(status.of(agy_p, {'by_sid': {}, 'helpers': ['Agy'], 'assists': []}, None), ('busy', '在忙'))
        snap = {'by_sid': {}, 'helpers': ['Agy'], 'assists': [{'engine': 'Agy', 'dept': '研究部'}]}
        self.assertEqual(status.of(agy_p, snap, None), ('busy', '帮 研究部'))

    def test_snapshot_reads_assists_only_on_real_refresh_and_old_cache_is_fine(self):
        d = paths.assist_dir(); d.mkdir(parents=True)
        f = d / ('agy-%d.json' % os.getpid())
        f.write_text(json.dumps({'engine': 'Agy', 'pid': os.getpid(), 'dept': 'App 开发部'}), encoding='utf-8')
        snap = status.snapshot(max_age=0)
        self.assertEqual(snap['assists'][0]['dept'], 'App 开发部')
        f.unlink()
        self.assertEqual(len(status.snapshot(max_age=3600)['assists']), 1)
        self.assertEqual(status.snapshot(max_age=0)['assists'], [])
        snap.pop('assists', None)
        self.assertEqual(status.of(roster.by_id(self.doc, 'agy'), snap, None), ('ext', ''))

    def test_assist_status_line_is_clipped_to_narrow_width(self):
        agy_p = roster.by_id(self.doc, 'agy')
        snap = {'by_sid': {}, 'helpers': [], 'assists': [{'engine': 'Agy', 'dept': '一个非常非常长的部门名字'}]}
        rows = render.build_rows([agy_p], snap, {})
        line = next(row for row in rows if row['kind'] == 'person')
        for width in (1, 5, 10, 16):
            self.assertLessEqual(render.dw(render.plain(render.render_line(line, width, 'agy', False))), width)


class TestAgyRefresh(Case):
    def log(self):
        f = self.fakedir / 'agy-refresh.log'
        return f.read_text(encoding='utf-8').splitlines() if f.exists() else []

    def wait_log(self, n):
        end = time.monotonic() + 3
        while time.monotonic() < end:
            lines = self.log()
            if len(lines) >= n:
                return lines
            time.sleep(0.02)
        return self.log()

    def test_due_runs_once_then_waits_six_hundred_seconds(self):
        now = 100000.0
        self.assertTrue(status.maybe_refresh_agy(now))
        self.assertFalse(status.maybe_refresh_agy(now))
        self.assertFalse(status.maybe_refresh_agy(now + 599))
        self.assertEqual(self.wait_log(1), ['called'])
        self.assertTrue(status.maybe_refresh_agy(now + 600))
        self.assertEqual(self.wait_log(2), ['called', 'called'])
        self.assertTrue((paths.cache_dir() / 'agy-refresh-at').exists())

    def test_simultaneous_due_calls_start_only_once(self):
        now, out = 200000.0, []
        barrier = threading.Barrier(8)

        def refresh():
            barrier.wait()
            out.append(status.maybe_refresh_agy(now))

        threads = [threading.Thread(target=refresh) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(out), 1)
        self.assertEqual(self.wait_log(1), ['called'])

    def test_missing_command_is_silent_and_rate_limited(self):
        os.environ['COMPANY_AGY_USAGE_REFRESH'] = str(self.tmp / '没有这条命令')
        self.assertFalse(status.maybe_refresh_agy(300000.0))
        self.assertFalse(status.maybe_refresh_agy(300001.0))
        self.assertEqual(self.log(), [])

    def test_default_command_is_superclaude_agy_usage(self):
        os.environ.pop('COMPANY_AGY_USAGE_REFRESH', None)
        with mock.patch.object(status.ext, 'start_detached', return_value=True) as start:
            self.assertTrue(status.maybe_refresh_agy(350000.0))
        self.assertEqual(start.call_args.args[0], [sys.executable, str(paths.repo() / 'bin' / 'superclaude'), 'agy-usage'])

    def test_b19_future_refresh_stamp_is_expired(self):
        now = 100000.0
        with mock.patch.object(status.ext, 'start_detached', return_value=True) as start:
            self.assertTrue(status.maybe_refresh_agy(now + 5000))
            self.assertTrue(status.maybe_refresh_agy(now))
            self.assertTrue(status.maybe_refresh_grok(now + 5000))
            self.assertTrue(status.maybe_refresh_grok(now))
        self.assertEqual(start.call_count, 4)


class TestGrokRefresh(Case):
    """Grok 的额度半小时抄一次，和 agy 各记各的时间。log 复用 agy 那个假脚本。"""
    log, wait_log = TestAgyRefresh.log, TestAgyRefresh.wait_log

    def test_due_runs_once_then_waits_half_an_hour(self):
        os.environ['COMPANY_GROK_REFRESH'] = os.environ['COMPANY_AGY_USAGE_REFRESH']
        self.addCleanup(os.environ.pop, 'COMPANY_GROK_REFRESH', None)
        now = 400000.0
        self.assertTrue(status.maybe_refresh_grok(now))
        self.assertFalse(status.maybe_refresh_grok(now + 1799))
        self.assertEqual(self.wait_log(1), ['called'])
        self.assertTrue(status.maybe_refresh_agy(now))          # 各记各的：Grok 刚抄过不挡 agy
        self.assertTrue(status.maybe_refresh_grok(now + 1800))
        self.assertEqual(self.wait_log(3), ['called'] * 3)
        self.assertTrue((paths.cache_dir() / 'grok-refresh-at').exists())

    def test_default_command_is_our_own_reader(self):
        os.environ.pop('COMPANY_GROK_REFRESH', None)
        with mock.patch.object(status.ext, 'start_detached', return_value=True) as start:
            self.assertTrue(status.maybe_refresh_grok(500000.0))
        self.assertEqual(start.call_args.args[0], [sys.executable, str(paths.repo() / 'bin' / 'superclaude'), 'grok-usage'])

    def test_test_environment_never_starts_real_grok(self):
        self.assertEqual(os.environ['COMPANY_GROK_REFRESH'], '/usr/bin/true')
