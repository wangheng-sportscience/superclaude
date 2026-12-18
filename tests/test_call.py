import errno
import fcntl
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import threading
import time
from unittest import mock

from company import call, paths, posts, roster
from tests.helpers import Case

LEADER = '2b494d3a-ecb8-56a2-b310-fc6cd3f96c66'
OLD3D = 'c7185d3a-37d4-5e96-8476-47ad7ab4e7bd'
NEWSID = 'ab12cd34-0000-4000-8000-00000000abcd'

class TestCall(Case):
    def setUp(self):
        super().setUp(); call.RETRY_GAP = 0
        self.addCleanup(self._restore, {'CLAUDE_CODE_SESSION_ID': os.environ.get('CLAUDE_CODE_SESSION_ID')})
        os.environ['CLAUDE_CODE_SESSION_ID'] = LEADER
        self.agents = [{"kind": "interactive", "status": "idle", "sessionId": LEADER, "name": "示例App", "pid": 101},
                       {"kind": "interactive", "status": "idle", "sessionId": "fef073ee-474b-5605-9d56-a3951a6df728", "name": "示例App-iOS 开发", "pid": 102},
                       {"kind": "background", "state": "working", "id": "ab12cd34", "sessionId": NEWSID, "name": "App 开发部-文案", "pid": 103}]
        self.fake('agents.json', json.dumps(self.agents)); roster.load()

    def transcript(self, sid, tokens):
        d = paths.projects_dir() / '-Users-x'; d.mkdir(parents=True, exist_ok=True)
        (d / (sid + '.jsonl')).write_text(json.dumps({'type': 'assistant', 'message': {'id': 'm', 'usage': {'input_tokens': tokens, 'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 0}}}) + '\n', encoding='utf-8')

    def bg_calls(self): return [c for c in self.calls() if '--bg' in c]

    def dispatch_lock(self, dept, name):
        key = (dept + '\0' + name).encode('utf-8')
        return paths.cache_dir() / ('call-%s.lock' % hashlib.sha256(key).hexdigest())

    def assertExpects(self, pid, msg, t0):
        """I3：派出成功时，花名册里给这个人记下这次该交的汇报（完整路径）和派出时刻。"""
        p = roster.by_id(roster.load(), pid)
        self.assertIsInstance(p['expect_report'], str); self.assertIn(p['expect_report'] + ' 。', msg)
        self.assertEqual(os.path.dirname(p['expect_report']), str(paths.reports_dir(pid)))
        self.assertTrue(t0 <= p['expect_at'] <= time.time(), (t0, p['expect_at']))

    def test_new_person(self):
        t0 = time.time(); code, msg = call.call('文案', '写三条标题')
        self.assertEqual(code, 0); self.assertIn('ab12cd34', msg); self.assertIn('模型 sonnet', msg)
        self.assertExpects('app-2', msg, t0)
        argv = self.bg_calls()[-1]
        self.assertEqual(argv[:7], ['--bg', '--name', 'App 开发部-文案', '--model', 'sonnet', '--effort', 'high'])
        p = roster.find(roster.load(), 'App 开发部', '文案')
        self.assertEqual((p['id'], p['sid'], p['session']), ('app-2', NEWSID, 'App 开发部-文案'))
        self.assertEqual(argv[7], '--remote-control=App 开发部-文案')   # 员工也连手机（12-04 老板定）
        text = argv[8]
        self.assertTrue(text.startswith('写三条标题\n\n——公司的规矩——'))
        for must in ('「App 开发部 · leader」派给你的', '「App 开发部 · 文案」', str(paths.post_file('app-2')), str(paths.reports_dir('app-2')),
                     '做完了 / 等回答 / 等验收 / 卡住了', 'superclaude find app', '发一条', '不要直接去问老板', '超过十分钟的活不要派给子代理'):
            self.assertIn(must, text)
        self.assertTrue(paths.post_file('app-2').exists())

    def test_dispatch_timestamp_is_taken_after_background_command_returns(self):
        clock = [100.0]

        def started(*args, **kw):
            clock[0] = 200.0
            return 'ab12cd34'

        with mock.patch.object(call.time, 'time', side_effect=lambda: clock[0]), \
                mock.patch.object(call.ext, 'bg_new', side_effect=started):
            code, msg = call.call('文案', '写三条标题')
        self.assertEqual(code, 0, msg)
        p = roster.find(roster.load(), 'App 开发部', '文案')
        self.assertEqual(p['expect_at'], 200.0)

    def test_model_override(self):
        call.call('文案', '难活', model='opus')
        self.assertEqual(self.bg_calls()[-1][3:5], ['--model', 'opus'])

    def test_model_override_is_remembered_so_handoff_keeps_it(self):
        # 11-30 有部门报：--model opus 派的员工换班后掉回 sonnet——换班取的是花名册里的模型，而派活时没写回去
        call.call('文案', '难活', model='opus')
        self.assertEqual(next(p for p in roster.load()['people'] if p['name'] == '文案')['model'], 'opus')

    def test_online_sends_nothing(self):
        code, msg = call.call('iOS', '修一个崩溃')
        self.assertEqual(code, 3); self.assertEqual(self.bg_calls(), [])
        self.assertIn('会话「示例App-iOS 开发」', msg); self.assertIn('——公司的规矩——', msg); self.assertNotIn('修一个崩溃\n\n', msg)
        self.assertNotIn('expect_at', roster.by_id(roster.load(), 'app-ios'))     # 没派出不记

    def test_online_says_not_sent_on_first_and_last_line(self):
        # 12-13 00:2x App leader 接了 `| tail`，开头那句「要改发跨会话消息」被截掉，以为派出去了
        code, msg = call.call('iOS', '修一个崩溃')
        lines = msg.strip().splitlines()
        self.assertEqual(code, 3)
        self.assertTrue(lines[0].startswith('没派出去'), lines[0])
        self.assertIn('没派出去', lines[-1]); self.assertIn('示例App-iOS 开发', lines[-1])

    def test_wake_short_session(self):
        self.transcript(OLD3D, 150000)
        t0 = time.time(); code, msg = call.call('美术', '接着量')
        self.assertEqual(code, 0); self.assertEqual(self.bg_calls()[-1][:3], ['--resume', OLD3D, '--bg'])
        self.assertIn('15 万', msg); self.assertNotIn('比较贵', msg)
        self.assertExpects('app-3d', msg, t0)
        p = roster.by_id(roster.load(), 'app-3d'); self.assertEqual(p['sid'], OLD3D); self.assertNotIn('old_sids', p)   # 叫醒不换会话

    def test_long_session_without_post_is_refused(self):
        self.transcript(OLD3D, 744584); before = paths.roster_file().read_bytes()
        code, msg = call.call('美术', '接着量')
        self.assertEqual(code, 4); self.assertEqual(self.bg_calls(), [])
        self.assertIn('74 万', msg); self.assertIn('--wake', msg)
        self.assertEqual(paths.roster_file().read_bytes(), before)

    def test_long_session_with_complete_post_gets_fresh_session(self):
        self.transcript(OLD3D, 744584)
        f = paths.post_file('app-3d'); f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(''.join('## %s\n有内容\n' % s for s in posts.SECTIONS), encoding='utf-8')
        t0 = time.time(); code, msg = call.call('美术', '接着量')
        self.assertEqual(code, 0); self.assertEqual(self.bg_calls()[-1][:3], ['--bg', '--name', 'App 开发部-美术'])
        p = roster.by_id(roster.load(), 'app-3d')
        self.assertEqual((p['sid'], p['old_sids']), (NEWSID, [OLD3D]))
        self.assertIn('没有叫醒它', msg); self.assertIn('--wake', msg)
        self.assertExpects('app-3d', msg, t0)

    def test_forced_wake_warns(self):
        self.transcript(OLD3D, 744584)
        code, msg = call.call('美术', '接着量', wake=True)
        self.assertEqual(code, 0); self.assertEqual(self.bg_calls()[-1][:3], ['--resume', OLD3D, '--bg'])
        self.assertTrue(msg.startswith('注意：这次比较贵，它带着 74 万的历史。'))

    def test_missing_transcript_starts_new(self):
        # I4：老会话的对话记录不在了，当作没有会话：后台新开一个接手，花名册改指新会话，旧 ID 进 old_sids
        t0 = time.time(); code, msg = call.call('美术', '接着量')
        self.assertEqual(code, 0); self.assertEqual(self.bg_calls()[-1][:5], ['--bg', '--name', 'App 开发部-美术', '--model', 'sonnet'])
        self.assertIn('开工前先读你的岗位文件', self.bg_calls()[-1][-1])
        self.assertTrue(msg.startswith('「App 开发部 · 美术」原来那个会话的对话记录找不到了，新开了一个会话接手（后台编号 ab12cd34，模型 sonnet）。\n'), msg)
        self.assertIn('老板在任务栏上能看到它在忙。', msg); self.assertNotIn('--wake', msg)
        p = roster.by_id(roster.load(), 'app-3d')
        self.assertEqual((p['sid'], p['session'], p['old_sids']), (NEWSID, 'App 开发部-美术', [OLD3D]))
        self.assertExpects('app-3d', msg, t0)

    def test_missing_transcript_with_wake_also_starts_new(self):
        code, msg = call.call('美术', '接着量', wake=True)
        self.assertEqual(code, 0); self.assertEqual(self.bg_calls()[-1][:3], ['--bg', '--name', 'App 开发部-美术'])
        self.assertIn('--wake 用不上：没有可以接着的对话记录。', msg)
        self.assertEqual(roster.by_id(roster.load(), 'app-3d')['old_sids'], [OLD3D])

    def test_unreadable_transcript_counts_as_zero_and_wakes(self):
        # 对话记录文件在、但读不出历史长度：按 0 处理，叫醒
        d = paths.projects_dir() / '-Users-x'; d.mkdir(parents=True); (d / (OLD3D + '.jsonl')).write_text('{}\n', encoding='utf-8')
        code, msg = call.call('美术', '接着量')
        self.assertEqual(code, 0); self.assertEqual(self.bg_calls()[-1][:3], ['--resume', OLD3D, '--bg'])
        self.assertIn('不到 1 万', msg)

    def test_unparsable_bg_output_changes_nothing(self):
        self.fake('bg_out', 'Error: 换了说法'); before = paths.roster_file().read_bytes()
        code, msg = call.call('文案', '写三条标题')
        self.assertEqual(code, 1); self.assertIn('换了说法', msg)
        self.assertEqual(json.loads(paths.roster_file().read_bytes()), json.loads(before))

    def test_stale_status_does_not_dispatch(self):
        self.fake('agents_rc', '1')
        code, msg = call.call('文案', '写三条标题')
        self.assertEqual(code, 1); self.assertIn('查不到会话状态', msg); self.assertEqual(self.bg_calls(), [])

    def test_errors(self):
        self.assertEqual(call.call('Grok build', 'x')[0], 1)                    # 找不到同部门的人会走新开，所以外包 Agent 要写全
        self.assertEqual(call.call('外包 Agent/Grok build', '审一下')[0], 1)
        self.assertEqual(call.call('leader', 'x')[0], 1)                        # 叫自己
        self.assertEqual(call.call('没有的部门/甲', 'x')[0], 1)
        os.environ['CLAUDE_CODE_SESSION_ID'] = '99999999-0000-4000-8000-000000000000'
        code, msg = call.call('文案', 'x'); self.assertEqual(code, 1); self.assertIn('部门/名字', msg)
        self.assertEqual(self.bg_calls(), [])

    def test_helper_error_points_to_assist_command(self):
        for target in ('外包 Agent/Grok build', '外包 Agent/agy', 'agy'):
            code, msg = call.call(target, '审一下')
            self.assertEqual(code, 1, target)
            self.assertIn('superclaude assist <agy|grok|deepseek>', msg)
            self.assertNotIn('还没接入这条命令', msg)
        self.assertEqual(self.bg_calls(), [])

    def test_cli(self):
        r = subprocess.run([str(paths.repo() / 'bin' / 'superclaude'), 'call', 'iOS', '修一个崩溃'], capture_output=True, text=True, env=os.environ)
        self.assertEqual(r.returncode, 3); self.assertIn('会话「示例App-iOS 开发」', r.stdout)
        r = subprocess.run([str(paths.repo() / 'bin' / 'superclaude'), 'call', '文案', '难活', '--model', 'opus'], capture_output=True, text=True, env=os.environ)
        self.assertEqual(r.returncode, 0); self.assertIn('模型 opus', r.stdout)

    # —— 以下是简报之外、为实现里实际存在的分支补的测试 ——

    def test_wan(self):
        self.assertEqual([call.wan(n) for n in (744584, 150000, 10000, 9999, 0)], ['74 万', '15 万', '1 万', '不到 1 万', '不到 1 万'])

    def test_brief_without_back_drops_item_3(self):
        p = roster.by_id(roster.load(), 'app-3d')
        text = call.brief('任务', p, None, '/r.md', '/p.md')
        self.assertIn('「老板」派给你的', text); self.assertNotIn('跨会话消息', text)
        self.assertIn('2. 更新岗位文件', text); self.assertNotIn('\n3. ', text)

    def test_brief_asks_for_command_output_as_evidence(self):
        p = roster.by_id(roster.load(), 'app-3d')
        text = call.brief('任务', p, None, '/r.md', '/p.md')
        self.assertIn('贴实际跑的命令和输出原文', text); self.assertIn('只写「测过了」不算', text)

    def test_call_reminds_when_task_has_no_acceptance(self):
        code, msg = call.call('文案', '写三条标题')
        self.assertEqual(code, 0); self.assertIn('没写怎么验收', msg)
        code, msg = call.call('文案二', '写三条标题。验收：运行 wc -l out.txt，输出 3 算过')
        self.assertEqual(code, 0); self.assertNotIn('没写怎么验收', msg)

    def test_brief_reports_via_find_not_fixed_name(self):
        doc = roster.load(); caller = roster.by_id(doc, 'app-1') or roster.by_sid(doc, LEADER)
        p = roster.by_id(doc, 'app-3d')
        text = call.brief('任务', p, caller, '/r.md', '/p.md')
        self.assertIn('superclaude find %s' % caller['id'], text)
        self.assertNotIn('示例App', text)

    def test_new_dispatch_writes_starting_marker_before_bg(self):
        f = paths.starting_file('App 开发部-文案')
        self.fake('expect_marker', str(f))
        code, _ = call.call('文案', '写三条标题')
        self.assertEqual(code, 0)
        self.assertEqual((self.fakedir / 'marker_seen').read_text(), '1')
        self.assertEqual(json.loads(f.read_text(encoding='utf-8'))['pid'], 'app-2')

    def test_wake_does_not_write_marker(self):
        self.transcript(OLD3D, 150000)
        code, _ = call.call('美术', '接着量')
        self.assertEqual(code, 0)
        p = roster.by_id(roster.load(), 'app-3d')
        self.assertFalse(paths.starting_file('%s-%s' % (p['dept'], p['name'])).exists())

    def test_fullwidth_slash_and_spaces(self):
        code, msg = call.call(' App 开发部 ／ 文案 ', '写三条标题')
        self.assertEqual(code, 0); self.assertEqual(self.bg_calls()[-1][2], 'App 开发部-文案')

    def test_caller_without_dept_must_name_dept(self):
        os.environ['CLAUDE_CODE_SESSION_ID'] = 'f728e59b-68c2-50fc-8221-f1235fa5f821'   # 总裁办公室，没有部门
        code, msg = call.call('文案', 'x')
        self.assertEqual(code, 1); self.assertIn('部门/名字', msg); self.assertEqual(self.bg_calls(), [])

    def test_dept_without_leader_cannot_add(self):
        before = paths.roster_file().read_bytes()
        code, msg = call.call('外包 Agent/甲', 'x')
        self.assertEqual(code, 1); self.assertIn('没有 leader', msg); self.assertEqual(self.bg_calls(), [])
        self.assertEqual(paths.roster_file().read_bytes(), before)

    def test_failed_new_person_leaves_no_post_file(self):
        self.fake('bg_out', 'Error: 换了说法')
        call.call('文案', '写三条标题')
        self.assertFalse(paths.post_file('app-2').exists())
        self.assertFalse(paths.reports_dir('app-2').exists())   # 编号没用上：不留空的汇报目录，下次还是 app-2

    def test_new_without_session_id_records_name_only(self):
        self.fake('agents.json', json.dumps(self.agents[:2]))
        code, msg = call.call('文案', '写三条标题')
        self.assertEqual(code, 0); self.assertIn('没查到它的会话 ID，花名册里先只记了名字', msg)
        p = roster.find(roster.load(), 'App 开发部', '文案')
        self.assertEqual(p['session'], 'App 开发部-文案'); self.assertNotIn('sid', p)

    def test_name_only_record_is_not_dispatched_twice(self):
        self.fake('agents.json', json.dumps(self.agents[:2]))
        code, msg = call.call('文案', '写三条标题')
        self.assertEqual(code, 0, msg)
        self.assertNotIn('sid', roster.find(roster.load(), 'App 开发部', '文案'))
        n = len(self.bg_calls())
        code, msg = call.call('文案', '重复任务')
        self.assertEqual(code, 1, msg)
        self.assertIn('已经派出', msg)
        self.assertIn('核对花名册', msg)
        self.assertEqual(len(self.bg_calls()), n)

    def test_fresh_without_session_id_retires_old_sid(self):
        self.fake('agents.json', json.dumps(self.agents[:2])); self.transcript(OLD3D, 744584)
        f = paths.post_file('app-3d'); f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(''.join('## %s\n有内容\n' % s for s in posts.SECTIONS), encoding='utf-8')
        code, msg = call.call('美术', '接着量')
        self.assertEqual(code, 0); self.assertIn('没查到它的会话 ID', msg)
        p = roster.by_id(roster.load(), 'app-3d')
        self.assertNotIn('sid', p); self.assertEqual((p['session'], p['old_sids']), ('App 开发部-美术', [OLD3D]))

    def test_roster_write_failure_after_dispatch_still_reports_sent(self):
        self.fake('agents.json', json.dumps(self.agents[:2] + [dict(self.agents[2], sessionId='不是会话ID')]))
        code, msg = call.call('文案', '写三条标题')
        self.assertEqual(code, 0); self.assertIn('ab12cd34', msg); self.assertIn('花名册没记上', msg)

    # —— 修复轮 1 ——

    def test_wake_that_starts_a_copy_counts_as_sent(self):
        copy = 'ffff0000-0000-4000-8000-000000000001'
        self.fake('agents.json', json.dumps(self.agents + [{"kind": "background", "state": "working", "id": "ffff0000", "sessionId": copy, "name": "示例App-美术", "pid": 104}]))
        self.fake('bg_out', 'backgrounded · ffff0000'); self.transcript(OLD3D, 150000)
        code, msg = call.call('美术', '接着量')
        self.assertEqual(code, 0); self.assertIn('别再叫一次', msg); self.assertIn('ffff0000', msg)
        self.assertTrue(msg.startswith('注意：没有接着「App 开发部 · 美术」原来的会话，claude 另起了一份新会话在干这件事（后台编号 ffff0000）。'))
        p = roster.by_id(roster.load(), 'app-3d')
        self.assertEqual((p['sid'], p['old_sids']), (copy, [OLD3D]))
        self.assertExpects('app-3d', msg, 0)

    def test_roster_oserror_after_dispatch_still_reports_sent(self):
        self.transcript(OLD3D, 744584)
        f = paths.post_file('app-3d'); f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(''.join('## %s\n有内容\n' % s for s in posts.SECTIONS), encoding='utf-8')
        with mock.patch.object(roster, 'update', side_effect=OSError('磁盘满了')):
            code, msg = call.call('美术', '接着量')
        self.assertEqual(code, 0); self.assertIn('别再叫一次', msg); self.assertIn('磁盘满了', msg)

    def test_rollback_failure_is_reported_not_raised(self):
        self.fake('bg_out', 'Error: 换了说法'); real, n = roster.update, []
        def flaky(fn):
            n.append(1)
            if len(n) > 1:
                raise OSError('磁盘满了')
            return real(fn)
        with mock.patch.object(roster, 'update', side_effect=flaky):
            code, msg = call.call('文案', '写三条标题')
        self.assertEqual(code, 1); self.assertIn('换了说法', msg)
        self.assertTrue(msg.endswith('\n另外，花名册里刚加的「App 开发部 · 文案」没能删掉，请手动删。'))

    def test_unknown_caller_new_message_promises_file_only(self):
        os.environ['CLAUDE_CODE_SESSION_ID'] = '99999999-0000-4000-8000-000000000000'
        code, msg = call.call('App 开发部/文案', '写三条标题')
        self.assertEqual(code, 0); self.assertNotIn('跨会话消息', msg); self.assertIn('它做完会把汇报写进文件 ', msg)

    def test_session_id_lookup_stops_at_deadline(self):
        self.addCleanup(setattr, call, 'LOOKUP_DEADLINE', call.LOOKUP_DEADLINE); call.LOOKUP_DEADLINE = 0
        self.fake('agents.json', json.dumps(self.agents[:2]))
        code, msg = call.call('文案', '写三条标题')
        self.assertEqual(code, 0); self.assertIn('没查到它的会话 ID', msg)
        self.assertLessEqual(len([c for c in self.calls() if c[:1] == ['agents']]), 2)   # 派前现查一次 + 派后最多一次

    def test_cli_usage(self):
        exe = str(paths.repo() / 'bin' / 'superclaude')
        # 不带参数是打开任务栏（任务 9），在 tests/e2e 里测
        for args in (['list'], ['call', '文案'], ['call', '文案', ' '], ['call', '文案', 'x', '--model']):
            r = subprocess.run([exe] + args, capture_output=True, text=True, env=os.environ)
            self.assertEqual(r.returncode, 2, args); self.assertIn('superclaude call <名字或部门/名字>', r.stdout)
        self.assertEqual(self.bg_calls(), [])

    # —— 任务 15：转到后台的会话 ——

    def hop(self, old, new):
        d = paths.projects_dir() / '-Users-x'; d.mkdir(parents=True, exist_ok=True)
        with open(d / (old + '.jsonl'), 'a', encoding='utf-8') as f:
            f.write(json.dumps({'type': 'continued-in', 'sessionId': old, 'continuedInSessionId': new}) + '\n')

    def test_leader_moved_to_background_is_still_recognized(self):
        # leader 在窗口里按了 ←：环境里是新会话 ID，花名册里还是旧的，任务栏也没开着
        moved_sid = 'dddd0000-0000-4000-8000-00000000000d'
        self.fake('agents.json', json.dumps([{"kind": "background", "state": "working", "id": "dddd0000", "sessionId": moved_sid,
                                              "name": "示例App", "pid": 301}] + self.agents[1:]))
        self.hop(LEADER, moved_sid)
        os.environ['CLAUDE_CODE_SESSION_ID'] = moved_sid
        real = call.status.snapshot

        def check(*args, **kwargs):
            with open(str(self.dispatch_lock('App 开发部', '文案')), 'a') as f:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return real(*args, **kwargs)

        with mock.patch.object(call.status, 'snapshot', side_effect=check):
            code, msg = call.call('文案', '写三条标题')
        self.assertEqual(code, 0, msg)
        text = self.bg_calls()[-1][-1]
        self.assertIn('这件事是「App 开发部 · leader」派给你的', text); self.assertIn('superclaude find app', text)
        p = roster.by_id(roster.load(), 'app')
        self.assertEqual((p['sid'], p['old_sids'], p['session']), (moved_sid, [LEADER], '示例App'))

    def test_callee_moved_to_background_counts_as_online(self):
        # 被叫的人已经转到后台：算在线（退出码 3），不能拿旧 ID 去叫醒出一份新的
        moved_sid = 'eeee0000-0000-4000-8000-00000000000e'
        self.fake('agents.json', json.dumps(self.agents + [{"kind": "background", "state": "blocked", "id": "eeee0000",
                                                            "sessionId": moved_sid, "name": "示例App-美术", "pid": 302}]))
        self.transcript(OLD3D, 1000); self.hop(OLD3D, moved_sid)
        code, msg = call.call('美术', '接着量')
        self.assertEqual(code, 3, msg); self.assertEqual(self.bg_calls(), [])
        self.assertIn('会话「示例App-美术」', msg)
        self.assertEqual(roster.by_id(roster.load(), 'app-3d')['sid'], moved_sid)

    def test_callee_moved_then_stopped_before_writing_is_woken_not_replaced(self):
        # 转到后台、一句话没说就被停掉：列表里还在（没 pid），自己还没有对话记录（11-18 实测叫得回来、记得之前的事）。
        # 叫醒它，不新开；历史长度按原会话的记录算（转过去的 leader 几十万 token 的历史都在那里）
        moved_sid = 'ffff1111-0000-4000-8000-00000000000f'
        self.fake('agents.json', json.dumps(self.agents + [{"kind": "background", "state": "stopped", "id": "ffff1111",
                                                            "sessionId": moved_sid, "name": "示例App-美术"}]))
        self.transcript(OLD3D, 120000); self.hop(OLD3D, moved_sid)
        code, msg = call.call('美术', '接着量')
        self.assertEqual(code, 0, msg); self.assertEqual(self.bg_calls()[-1][:3], ['--resume', moved_sid, '--bg'])
        self.assertIn('12 万', msg)
        p = roster.by_id(roster.load(), 'app-3d')
        self.assertEqual((p['sid'], p['old_sids']), (moved_sid, [OLD3D]))
        # 原会话的历史超过门槛、又没有写好的岗位文件：按门槛拒绝（退出码 4），也不新开
        self.transcript(OLD3D, 744584); self.hop(OLD3D, moved_sid)
        n = len(self.bg_calls())
        code, msg = call.call('美术', '接着量')
        self.assertEqual(code, 4, msg); self.assertIn('74 万', msg); self.assertEqual(len(self.bg_calls()), n)

    def test_rereads_roster_even_when_someone_else_adopted_first(self):
        # 现查状态那一秒里任务栏先认领了：call 自己的 adopt 返回空，磁盘上的花名册已经是新的。
        # 叫人的 leader（环境里是新 ID）要认得出，被叫的人要按新的那份（在线，退出码 3）处理，不能拿旧 ID 叫醒出一份分叉
        lead_new, d3_new = 'dddd0000-0000-4000-8000-00000000000d', 'eeee0000-0000-4000-8000-00000000000e'
        self.fake('agents.json', json.dumps(self.agents[1:] + [
            {"kind": "background", "state": "working", "id": "dddd0000", "sessionId": lead_new, "name": "示例App", "pid": 301},
            {"kind": "background", "state": "blocked", "id": "eeee0000", "sessionId": d3_new, "name": "示例App-美术", "pid": 302}]))
        self.transcript(OLD3D, 1000)
        os.environ['CLAUDE_CODE_SESSION_ID'] = lead_new

        def taskbar_got_there_first(doc, snap):
            roster.update(lambda d: (roster.set_session(d, 'app', '示例App', lead_new),
                                     roster.set_session(d, 'app-3d', '示例App-美术', d3_new)))
            return []
        with mock.patch.object(call.moved, 'adopt', side_effect=taskbar_got_there_first):
            code, msg = call.call('美术', '接着量')
        self.assertEqual(code, 3, msg); self.assertEqual(self.bg_calls(), [])
        self.assertIn('会话「示例App-美术」', msg); self.assertIn('这件事是「App 开发部 · leader」派给你的', msg)

    def test_history_length_comes_from_the_nearest_readable_old_session_in_the_chain(self):
        # A 接到 B、B 又接到 C；花名册 sid 是 C、old_sids 是 [A, B]；B 只有那一行 continued-in、C 还没有记录，
        # 都读不出历史长度：按 A 的 40 万算（没有写好的岗位文件，退出码 4），不能按 0 直接叫醒
        b, c = 'bbbb0000-0000-4000-8000-00000000000b', 'cccc0000-0000-4000-8000-00000000000c'
        self.fake('agents.json', json.dumps(self.agents + [{"kind": "background", "state": "stopped", "id": "cccc0000",
                                                            "sessionId": c, "name": "示例App-美术"}]))
        self.transcript(OLD3D, 400000); self.hop(OLD3D, b); self.hop(b, c)
        roster.update(lambda d: roster.by_id(d, 'app-3d').update(sid=c, old_sids=[OLD3D, b]))
        code, msg = call.call('美术', '接着量')
        self.assertEqual(code, 4, msg); self.assertIn('40 万', msg); self.assertEqual(self.bg_calls(), [])

    # —— 总审查修复：M10、M7 ——

    def test_any_error_after_dispatch_still_reports_sent(self):
        # M10：派出后没查到会话 ID、这个人又刚好被删了；或者查会话 ID 时出了意外。都已派出，退出码 0，提示别再叫一次
        def removed_meanwhile(job):
            roster.update(lambda d: d['people'].remove(roster.by_id(d, 'app-2')))
        with mock.patch.object(call, '_find_sid', side_effect=removed_meanwhile):
            code, msg = call.call('文案', '写三条标题')
        self.assertEqual(code, 0); self.assertIn('ab12cd34', msg); self.assertIn('别再叫一次', msg)
        with mock.patch.object(call, '_find_sid', side_effect=RuntimeError('意外')):
            code, msg = call.call('文案', '再写三条')
        self.assertEqual(code, 0); self.assertIn('别再叫一次', msg); self.assertIn('意外', msg)

    # —— A56：同一个人同时只能有一个 call 在派活 ——

    def test_held_dispatch_lock_blocks_then_release_allows_dispatch(self):
        lock = self.dispatch_lock('App 开发部', '文案')
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(str(lock), 'w') as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            before = self.calls()
            code, msg = call.call('App 开发部/文案', '不该派出')
            self.assertEqual(code, 1, msg)
            self.assertIn('「App 开发部 · 文案」正在被另一个会话派活', msg)
            self.assertIn('别马上再叫', msg)
            self.assertEqual(self.calls(), before)   # 连现查状态都不做，更不会起后台命令
            self.assertIsNone(roster.find(roster.load(), 'App 开发部', '文案'))
        code, msg = call.call('App 开发部/文案', '锁释放后可以派')
        self.assertEqual(code, 0, msg)
        self.assertEqual(len(self.bg_calls()), 1)

    def test_dispatch_lock_is_held_before_fresh_status(self):
        lock = self.dispatch_lock('App 开发部', '文案')
        real = call.status.snapshot

        def check(*args, **kwargs):
            with open(str(lock), 'w') as f:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return real(*args, **kwargs)

        with mock.patch.object(call.status, 'snapshot', side_effect=check):
            code, msg = call.call('App 开发部/文案', '先拿锁再查状态')
        self.assertEqual(code, 0, msg)

    def test_concurrent_call_dispatches_once_and_retry_sees_saved_roster(self):
        entered, release = threading.Event(), threading.Event()
        started, results = [], {}
        guard = threading.Lock()

        def bg_new(*args, **kw):
            with guard:
                started.append(args)
                first = len(started) == 1
            if first:
                entered.set()
                if not release.wait(5):
                    raise RuntimeError('测试没等到释放')
            return 'ab12cd34'

        def run(which):
            results[which] = call.call('文案', '任务 %d' % which)

        second = None
        with mock.patch.object(call.ext, 'bg_new', side_effect=bg_new):
            first = threading.Thread(target=run, args=(1,))
            first.start()
            try:
                self.assertTrue(entered.wait(2))
                second = threading.Thread(target=run, args=(2,))
                second.start()
                second.join(2)
            finally:
                release.set()
                first.join(2)
                if second:
                    second.join(2)
        self.assertFalse(first.is_alive()); self.assertFalse(second.is_alive())
        self.assertEqual(results[1][0], 0, results[1])
        self.assertEqual(results[2][0], 1, results[2])
        self.assertIn('正在被另一个会话派活', results[2][1])
        self.assertEqual(len(started), 1)
        code, msg = call.call('文案', '第一个写完花名册后再试')
        self.assertEqual(code, 3, msg)   # 新 sid 已写完并在线；不能再按新人派一次
        self.assertEqual(len(started), 1)

    def test_interrupted_dispatch_lock_is_retried(self):
        lock = self.dispatch_lock('App 开发部', '文案')
        real = call.fcntl.flock
        interrupted = []

        def flaky(f, operation):
            if f.name == str(lock) and not interrupted:
                interrupted.append(1)
                raise InterruptedError(errno.EINTR, '信号中断')
            return real(f, operation)

        with mock.patch.object(call.fcntl, 'flock', side_effect=flaky):
            code, msg = call.call('App 开发部/文案', '中断后重试')
        self.assertEqual(code, 0, msg)
        self.assertEqual(interrupted, [1])

    def test_unqualified_target_with_slash_in_callers_dept_is_not_reparsed(self):
        leader_sid = 'aaaa0000-0000-4000-8000-00000000000a'

        def add_depts(doc):
            doc['depts'] += [{'name': '工程'}, {'name': '工程/张三'}]
            doc['people'] += [
                {'id': 'plain', 'dept': '工程', 'name': 'leader', 'role': 'leader', 'engine': 'Claude'},
                {'id': 'slash', 'dept': '工程/张三', 'name': 'leader', 'role': 'leader', 'engine': 'Claude', 'sid': leader_sid},
            ]

        roster.update(add_depts)
        os.environ['CLAUDE_CODE_SESSION_ID'] = leader_sid
        code, msg = call.call('员工', '不能派到另一个部门')
        self.assertEqual(code, 0, msg)
        self.assertEqual(self.bg_calls()[-1][2], '工程/张三-员工')
        self.assertIsNotNone(roster.find(roster.load(), '工程/张三', '员工'))
        self.assertIsNone(roster.find(roster.load(), '工程', '张三/员工'))

    def test_resolution_lock_does_not_block_another_caller(self):
        key = '文案'.encode('utf-8')
        lock = paths.cache_dir() / ('call-resolve-%s.lock' % hashlib.sha256(key).hexdigest())
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(str(lock), 'w') as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code, msg = call.call('文案', '同名但另一个部门')
        self.assertEqual(code, 0, msg)
        self.assertEqual(len(self.bg_calls()), 1)

    def test_lock_open_permission_error_is_not_reported_as_busy(self):
        calls = self.calls()
        with mock.patch.object(call, 'open', create=True,
                               side_effect=PermissionError(errno.EACCES, '权限不足')):
            code, msg = call.call('App 开发部/文案', '不该派出')
        self.assertEqual(code, 1, msg)
        self.assertIn('派活锁', msg); self.assertIn('缓存目录', msg)
        self.assertNotIn('正在被另一个会话派活', msg)
        self.assertEqual(self.calls(), calls)
        self.assertEqual(self.bg_calls(), [])

    def test_broken_cache_dir_refuses_before_status_or_dispatch(self):
        paths.cache_dir().write_text('不是目录', encoding='utf-8')
        before = paths.roster_file().read_bytes()
        calls = self.calls()
        code, msg = call.call('App 开发部/文案', '不该派出')
        self.assertEqual(code, 1, msg)
        self.assertIn('派活锁', msg); self.assertIn('这次没派', msg)
        self.assertEqual(self.calls(), calls)
        self.assertEqual(self.bg_calls(), [])
        self.assertEqual(paths.roster_file().read_bytes(), before)


    def test_new_leader_connects_remote_and_gets_leader_brief(self):
        # 叫起一个还没有会话的 leader（新部门开张）：启动就连手机；派活单不用写给员工的那两条
        code, msg = call.call('ToB 业务部/leader', '开张：先读岗位文件。验收：汇报里贴调研页链接')
        self.assertEqual(code, 0, msg)
        argv = self.bg_calls()[-1]
        self.assertIn('--remote-control=ToB 业务部-leader', argv)
        text = argv[-1]
        self.assertTrue(text.startswith('开张：先读岗位文件。'))
        self.assertIn('要老板拍板的事用 `superclaude ask tob <事项.json>` 上报', text)   # 和开工卡说的是同一个办法
        self.assertNotIn('## 要老板定', text)
        self.assertNotIn('不要直接去问老板', text); self.assertNotIn('先写进汇报问 leader', text)
        self.assertEqual(roster.by_id(roster.load(), 'tob')['sid'], NEWSID)

    # —— 对话位按回车，先在后台起会话再接进来 ——

    def test_open_bg_new_records_sid_and_marker(self):
        roster.update(lambda d: roster.add_staff(d, 'App 开发部', '文案'))
        f = paths.starting_file('App 开发部-文案')
        self.fake('expect_marker', str(f))
        self.assertEqual(call.open_bg('app-2'), 'ab12cd34')
        self.assertEqual(self.bg_calls(), [['--bg', '--name', 'App 开发部-文案', '--model', 'sonnet', '--effort', 'high', '--remote-control=App 开发部-文案']])   # 不带任务；员工也连手机
        self.assertEqual((self.fakedir / 'marker_seen').read_text(), '1')   # 起之前写好：开工卡靠名字认人
        self.assertEqual(json.loads(f.read_text(encoding='utf-8'))['pid'], 'app-2')
        p = roster.by_id(roster.load(), 'app-2')
        self.assertEqual((p['sid'], p['session']), (NEWSID, 'App 开发部-文案'))
        self.assertNotIn('expect_at', p)   # 没派活，不等汇报

    def test_open_bg_new_console_connects_remote(self):
        # 总裁办公室在对话位新开：带远程参数，手机上直接看得到；别人不带（上一条的整行断言管着）
        self.assertEqual(call.open_bg('zongkong'), 'ab12cd34')
        self.assertEqual(self.bg_calls(), [['--bg', '--name', '总裁办公室', '--model', 'claude-fable-5-2', '--remote-control=总裁办公室']])

    def test_open_bg_new_leader_connects_remote(self):
        self.assertEqual(call.open_bg('tob'), 'ab12cd34')
        self.assertEqual(self.bg_calls()[-1][-1], '--remote-control=' + self.bg_calls()[-1][2])

    def test_open_bg_new_without_sid_records_name_only(self):
        # 查不到会话 ID 照样接；花名册只记名字、旧 ID 进 old_sids，说明屏会提示核对花名册
        self.fake('agents.json', json.dumps(self.agents[:2]))
        self.assertEqual(call.open_bg('app-3d'), 'ab12cd34')
        p = roster.by_id(roster.load(), 'app-3d')
        self.assertNotIn('sid', p); self.assertEqual((p['session'], p['old_sids']), ('App 开发部-美术', [OLD3D]))

    def test_open_bg_wakes_without_prompt(self):
        self.transcript(OLD3D, 1000); before = paths.roster_file().read_bytes()
        self.assertEqual(call.open_bg('app-3d'), OLD3D[:8])
        self.assertEqual(self.bg_calls(), [['--resume', OLD3D, '--bg']])
        self.assertEqual(paths.roster_file().read_bytes(), before)   # 还是原来的会话
        self.assertFalse(paths.starting_file('App 开发部-美术').exists())

    def test_open_bg_wake_copy_repoints_roster(self):
        copy = 'ffff0000-0000-4000-8000-000000000001'
        self.fake('agents.json', json.dumps(self.agents + [{"kind": "background", "state": "blocked", "id": "ffff0000", "sessionId": copy, "name": "示例App-美术", "pid": 104}]))
        self.fake('bg_out', 'backgrounded · ffff0000'); self.transcript(OLD3D, 1000)
        self.assertEqual(call.open_bg('app-3d'), 'ffff0000')
        p = roster.by_id(roster.load(), 'app-3d')
        self.assertEqual((p['sid'], p['old_sids'], p['session']), (copy, [OLD3D], '示例App-美术'))

    def test_open_bg_returns_existing_job(self):
        # 按回车前一刻别人（call、另一个对话位）刚把它叫到后台：直接接那一份，不再起
        self.fake('agents.json', json.dumps(self.agents + [{"kind": "background", "state": "working", "id": "c7185d3a", "sessionId": OLD3D, "name": "示例App-美术", "pid": 105}]))
        self.assertEqual(call.open_bg('app-3d'), 'c7185d3a')
        self.assertEqual(self.bg_calls(), [])

    def test_open_bg_lock_held_shows_message(self):
        lock = call._take_lock('App 开发部', '美术'); self.addCleanup(lock.close)
        with self.assertRaises(call._CallError) as e:
            call.open_bg('app-3d')
        self.assertIn('正在被另一个会话派活', str(e.exception)); self.assertEqual(self.bg_calls(), [])

    def test_open_bg_ext_error_keeps_roster(self):
        self.fake('bg_out', 'Error: 换了说法'); before = paths.roster_file().read_bytes()
        for has in (False, True):   # 新开、叫醒
            if has:
                self.transcript(OLD3D, 1000)
            with self.assertRaises(call._CallError) as e:
                call.open_bg('app-3d')
            self.assertTrue(str(e.exception).startswith('没能在后台起「App 开发部 · 美术」：'), e.exception)
            self.assertIn('换了说法', str(e.exception))
            self.assertEqual(paths.roster_file().read_bytes(), before)

    def test_open_bg_never_raises_anything_but_call_error(self):
        # 校验允许不写 dept（总裁办公室）：不能因为取不到 dept 抛 KeyError，对话位只接 _CallError，别的异常会让窗格退出
        roster.update(lambda d: roster.by_id(d, 'zongkong').pop('dept'))
        self.assertEqual(call.open_bg('zongkong'), 'ab12cd34')
        self.assertEqual(self.bg_calls()[-1][:3], ['--bg', '--name', '总裁办公室'])
        # 读花名册冒出意外的异常（还没起会话）：也转成 _CallError
        with mock.patch.object(call.roster, 'load', side_effect=KeyError('people')):
            with self.assertRaises(call._CallError):
                call.open_bg('zongkong')
        self.assertEqual(len(self.bg_calls()), 1)

    def test_open_bg_refusals_start_nothing(self):
        cases = [('app-ios', '它开在别的窗口里'), ('没有这个人', '不在花名册上')]
        roster.update(lambda d: roster.by_id(d, 'app-3d').pop('sid'))   # 只记了会话名：可能刚被 call 派出去，别再开一份
        cases.append(('app-3d', '只有会话名'))
        for pid, words in cases:
            with self.assertRaises(call._CallError) as e:
                call.open_bg(pid)
            self.assertIn(words, str(e.exception), pid)
        self.fake('agents_rc', '1')
        with self.assertRaises(call._CallError) as e:
            call.open_bg('app')
        self.assertIn('查不到', str(e.exception))
        self.assertEqual(self.bg_calls(), [])

    def test_b6_open_bg_refuses_when_switched_to_agy_under_lock(self):
        # 1. 目标引擎已切到 Agy（本人尚未完成对齐）
        roster.update(lambda d: d.update(engine='Agy'))
        before = paths.roster_file().read_text(encoding='utf-8')
        with self.assertRaises(call._CallError) as e1:
            call.open_bg('app-3d')
        self.assertIn('已切到 agy', str(e1.exception))
        self.assertEqual(self.bg_calls(), [])
        self.assertEqual(paths.roster_file().read_text(encoding='utf-8'), before)

        # 2. 等派活锁期间被切到 engine='Agy'：拿锁后重读花名册必须拦下，不起 claude --bg、不覆盖 agy sid
        roster.update(lambda d: d.update(engine='Claude'))
        agy_sid = '5b140000-1111-4222-8333-0000000000b6'
        real_take = call._take_lock

        def switch_while_taking_lock(dept, name, resolving=False):
            lk = real_take(dept, name, resolving=resolving)
            roster.update(lambda d: (d.update(engine='Agy'),
                                     roster.set_agy_sid(d, 'app-3d', agy_sid),
                                     roster.by_id(d, 'app-3d').update(engine='Agy')))
            return lk

        with mock.patch.object(call, '_take_lock', side_effect=switch_while_taking_lock):
            with self.assertRaises(call._CallError) as e2:
                call.open_bg('app-3d')
        self.assertIn('已切到 agy', str(e2.exception))
        self.assertEqual(self.bg_calls(), [])
        p = roster.by_id(roster.load(), 'app-3d')
        self.assertEqual((p['engine'], p['sid']), ('Agy', agy_sid))

    def test_a8_call_with_model_on_existing_agy_person_returns_nonzero_and_explains(self):
        # 1. 已在 agy 的人带 --model：明确返回非 0 并提示去 agy 界面 /model 换，不投信、不改模型
        def setup_agy(d):
            d['engine'] = 'Agy'
            roster.set_agy_sid(d, 'app-3d', '5b140000-1111-4222-8333-0000000000a8')
            roster.by_id(d, 'app-3d').update(engine='Agy', model='gemini-4-neon-xhigh')
        roster.update(setup_agy)
        code, msg = call.call('美术', '测一下换模型', model='claude-opus-5-5-high')
        self.assertNotEqual(code, 0)
        self.assertIn('已在 agy 的人不能临时换模型，请在 agy 界面 /model 换', msg)
        self.assertEqual(list(paths.mail_dir('app-3d').glob('*.json')), [])
        self.assertEqual(roster.by_id(roster.load(), 'app-3d')['model'], 'gemini-4-neon-xhigh')

        # 命令行入口同样返回非 0 并打印该说明
        exe = str(paths.repo() / 'bin' / 'superclaude')
        r = subprocess.run([exe, 'call', '美术', '测一下换模型', '--model', 'claude-opus-5-5-high'],
                           capture_output=True, text=True, env=os.environ)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('已在 agy 的人不能临时换模型，请在 agy 界面 /model 换', r.stdout)

        # 不带 --model 照常入信箱
        code_ok, _ = call.call('美术', '正常任务')
        self.assertEqual(code_ok, 0)

        # 2. 归档过的 agy 员工带 --model 叫回时同样拒绝且不动花名册
        roster.update(lambda d: roster.archive(d, 'app-3d'))
        code_arch, msg_arch = call.call('美术', '归档后再叫', model='claude-opus-5-5-high')
        self.assertNotEqual(code_arch, 0)
        self.assertIn('已在 agy 的人不能临时换模型，请在 agy 界面 /model 换', msg_arch)
        self.assertIsNone(roster.by_id(roster.load(), 'app-3d'))

        # 3. 尚未对齐到 agy 的 Claude 员工首次按 --model 对齐、以及新建 agy 员工带 --model：仍按指定模型生效
        self.fake('agents.json', '[]')
        code_align, _ = call.call('iOS', '对齐并指定模型', model='claude-opus-5-5-high')
        self.assertEqual(code_align, 0)
        self.assertEqual(roster.by_id(roster.load(), 'app-ios')['model'], 'claude-opus-5-5-high')

        code_new, _ = call.call('文案', '新建并指定模型', model='claude-opus-5-5-high')
        self.assertEqual(code_new, 0)
        self.assertEqual(roster.find(roster.load(), 'App 开发部', '文案')['model'], 'claude-opus-5-5-high')

    def test_call_restored_archived_staff_aligns_across_engines_without_spawning_wrong_engine(self):
        from company import agyrun, mail
        # 1. 在 Claude 期归档的员工，切到 Agy 后再按原名 call：必须直接进 Agy 信箱，绝不落回起 Claude 后台会话
        roster.update(lambda d: roster.archive(d, 'app-3d'))
        agyrun.update_state('app-3d', paused=True, failures=3, last_state='error', last_error='旧错', handover_stage='wait_turn')
        roster.update(lambda d: d.update(engine='Agy'))
        with mock.patch.object(mail, 'maybe_start'):
            bad_code, bad_msg = call.call('App 开发部/美术', '无效模型测试', model='not-an-agy-model')
            self.assertNotEqual(bad_code, 0)
            self.assertIn('不认识的 agy 模型', bad_msg)
            self.assertIsNone(roster.by_id(roster.load(), 'app-3d'))

            ok_code, ok_msg = call.call('App 开发部/美术', '在 Agy 上复用旧岗名干新活', model='gemini-4-neon-high')
        self.assertEqual(ok_code, 0, ok_msg)
        self.assertEqual(self.bg_calls(), [])
        p_agy = roster.by_id(roster.load(), 'app-3d')
        self.assertEqual((p_agy['engine'], p_agy.get('model')), ('Agy', 'gemini-4-neon-high'))
        self.assertEqual(len(mail.pending_mails('app-3d')), 1)
        st = agyrun.read_state('app-3d')
        self.assertEqual((st.get('paused'), st.get('failures'), st.get('handover_stage')), (False, 0, ''))

        # 2. 在 Agy 期归档的员工，切回 Claude 后再按原名 call（含带 Claude --model 及启动失败回滚）
        for f, _ in mail.pending_mails('app-3d'):
            f.unlink(missing_ok=True)
        roster.update(lambda d: (roster.archive(d, 'app-3d'), d.update(engine='Claude')))
        self.fake('bg_out', 'boom')
        fail_code, _ = call.call('App 开发部/美术', '切回 Claude 启动失败应完整回滚', model='sonnet')
        self.assertEqual(fail_code, 1)
        self.assertIsNone(roster.by_id(roster.load(), 'app-3d'))
        self.assertEqual(roster.load()['archived'][0]['engine'], 'Agy')

        self.unfake('bg_out')
        before_bg = len(self.bg_calls())
        self.fake('agents.json', json.dumps([{'sessionId': '99990000-1111-4222-8333-000000000009', 'name': 'App 开发部-美术', 'kind': 'background', 'jobId': 'j99'}]))
        c_code, c_msg = call.call('App 开发部/美术', '切回 Claude 正常拉起', model='sonnet')
        self.assertEqual(c_code, 0, c_msg)
        p_claude = roster.by_id(roster.load(), 'app-3d')
        self.assertEqual((p_claude['engine'], p_claude['model']), ('Claude', 'sonnet'))
        self.assertEqual(len(self.bg_calls()), before_bg + 1)

    def test_2_3_roster_error_or_deleted_person_after_enqueue_reports_queued(self):
        from company import mail
        # 1. Claude 在线窗口亲手送分支：刚被删人时不抛 AttributeError
        real_update = roster.update

        def drop_then_update(fn):
            doc = roster.load()
            doc['people'] = [x for x in doc['people'] if x['id'] != 'app-ios']
            fn(doc)
            return doc

        with mock.patch.object(roster, 'update', side_effect=drop_then_update):
            code_hand, msg_hand = call.call('iOS', '修一个崩溃')
        self.assertEqual(code_hand, 3, msg_hand)

        # 2. 已在 Agy 的人：入队后 roster.update 抛 OSError，不带 traceback 退出，且说清信已入队、别再叫一次
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app-3d').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000231'),
        ))
        with mock.patch.object(roster, 'update', side_effect=OSError('花名册盘满')):
            code_agy, msg_agy = call.call('美术', '导出模型。验收：ls')
        self.assertEqual(code_agy, 0, msg_agy)
        self.assertEqual(len(mail.pending_mails('app-3d')), 1)
        self.assertIn('信箱', msg_agy)
        self.assertIn('别再叫一次', msg_agy)
        self.assertIn('花名册盘满', msg_agy)

        # 3. 新建 Agy 员工：add_staff 成功，入队后记汇报时抛 OSError
        n = []

        def fail_second(fn):
            n.append(1)
            if len(n) == 2:
                raise OSError('第二次写盘失败')
            return real_update(fn)

        with mock.patch.object(roster, 'update', side_effect=fail_second):
            code_new, msg_new = call.call('新员工甲', '写文档。验收：cat')
        self.assertEqual(code_new, 0, msg_new)
        self.assertIn('信箱', msg_new)
        self.assertIn('别再叫一次', msg_new)
        self.assertIn('第二次写盘失败', msg_new)

        # 4. Agy 调用者叫在线 Claude 同事：代投信箱后 roster.update 抛 OSError
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').pop('engine', None),
            roster.by_id(d, 'app').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000232'),
        ))
        os.environ.pop('CLAUDE_CODE_SESSION_ID', None)
        os.environ['ANTIGRAVITY_CONVERSATION_ID'] = '5b140000-1111-4222-8333-000000000232'
        with mock.patch.object(roster, 'update', side_effect=OSError('代投后写盘失败')):
            code_proxy, msg_proxy = call.call('iOS', '修一个崩溃。验收：pytest')
        self.assertEqual(code_proxy, 0, msg_proxy)
        self.assertEqual(len(mail.pending_mails('app-ios')), 1)
        self.assertIn('信箱', msg_proxy)
        self.assertIn('别再叫一次', msg_proxy)
        self.assertIn('代投后写盘失败', msg_proxy)

    def test_2_1_align_back_to_claude_refreshes_snapshot_and_never_starts_duplicate_session(self):
        from company import agyrun
        self.fake_home()
        aligned_sid = 'ee112233-0000-4000-8000-000000000211'
        roster.update(lambda d: roster.by_id(d, 'app-3d').update(
            engine='Agy', sid='5b140000-1111-4222-8333-000000000211', model='gemini-4-neon-xhigh'))
        # 初始 agents.json 里只有 leader（没有 aligned_sid）
        self.fake('agents.json', json.dumps([self.agents[0]]))
        real_bg_new = call.ext.bg_new
        bg_new_calls = []

        def spawn_and_register(name, prompt=None, model=None, effort=None, remote=False):
            bg_new_calls.append(name)
            self.fake('bg_out', 'backgrounded · ee112233')
            self.fake('agents.json', json.dumps([
                self.agents[0],
                {'kind': 'background', 'state': 'working', 'status': 'busy', 'id': 'ee112233',
                 'sessionId': aligned_sid, 'name': name, 'pid': 701},
            ]))
            return real_bg_new(name, prompt, model, effort, remote)

        with mock.patch.object(call.ext, 'bg_new', side_effect=spawn_and_register):
            code, msg = call.call('美术', '切回后派活。验收：pytest')
        # 对齐已起了一份新 Claude 会话在跑交接，绝不能再起第二份
        self.assertEqual(len(bg_new_calls), 1, msg)
        self.assertEqual(code, 0, msg)
        self.assertEqual(roster.by_id(roster.load(), 'app-3d')['sid'], aligned_sid)

        # 就算对齐起出的新会话还没出现在 agents.json 且尚无对话记录，刚对齐过也不能再走 new 分支多开一份
        aligned_sid2 = 'ee112233-0000-4000-8000-000000000212'
        roster.update(lambda d: roster.by_id(d, 'app-3d').update(
            engine='Agy', sid='5b140000-1111-4222-8333-000000000212', model='gemini-4-neon-xhigh'))
        self.fake('agents.json', json.dumps([self.agents[0]]))

        def fake_align(pid, **kw):
            roster.update(lambda d: roster.by_id(d, pid).update(
                engine='Claude', model='sonnet', session='App 开发部-美术-1217-0700', sid=aligned_sid2))
            return 'aligned', '已切回'

        bg_new_calls2 = []
        with mock.patch.object(agyrun, 'align_unlocked', side_effect=fake_align), \
                mock.patch.object(call.ext, 'bg_new', side_effect=lambda *a, **kw: (bg_new_calls2.append(a), 'ab12cd34')[1]):
            code2, msg2 = call.call('美术', '切回尚未落盘时派活。验收：pytest')
        self.assertEqual(bg_new_calls2, [], msg2)
        self.assertEqual(code2, 0, msg2)
        self.assertIn('App 开发部-美术-1217-0700', msg2)

    def test_a2_1_align_back_to_claude_enqueues_mail_without_second_session(self):
        from company import agyrun, mail
        self.fake_home()
        aligned_sid = 'ee112233-0000-4000-8000-00000000a201'
        roster.update(lambda d: roster.by_id(d, 'app-3d').update(
            engine='Agy', sid='5b140000-1111-4222-8333-00000000a201', model='gemini-4-neon-xhigh'))
        self.fake('agents.json', json.dumps([self.agents[0]]))
        real_bg_new = call.ext.bg_new
        bg_new_calls = []

        def spawn_and_register(name, prompt=None, model=None, effort=None, remote=False):
            bg_new_calls.append(name)
            self.fake('bg_out', 'backgrounded · ee112233')
            self.fake('agents.json', json.dumps([
                self.agents[0],
                {'kind': 'background', 'state': 'working', 'status': 'busy', 'id': 'ee112233',
                 'sessionId': aligned_sid, 'name': name, 'pid': 711},
            ]))
            return real_bg_new(name, prompt, model, effort, remote)

        with mock.patch.object(call.ext, 'bg_new', side_effect=spawn_and_register):
            code, msg = call.call('美术', '切回后投信箱派活。验收：pytest')

        # 1. 对齐只起了一份新 Claude 后台会话，绝不起第二份会话
        self.assertEqual(len(bg_new_calls), 1, msg)
        # 2. 任务已投进对方信箱并返回 0，照实说明「已投进信箱，等刚起的后台会话交接完再送」，不误报「窗口正开着」
        self.assertEqual(code, 0, msg)
        self.assertIn('已投进信箱，等刚起的后台会话交接完再送', msg)
        self.assertNotIn('窗口正开着', msg)
        pending = mail.pending_mails('app-3d')
        self.assertEqual(len(pending), 1)
        self.assertIn('切回后投信箱派活。验收：pytest', pending[0][1]['text'])

        # 刚起的后台会话还没落进 agents.json 时同样不起第二份会话且把任务投进信箱
        aligned_sid2 = 'ee112233-0000-4000-8000-00000000a202'
        roster.update(lambda d: roster.by_id(d, 'app-3d').update(
            engine='Agy', sid='5b140000-1111-4222-8333-00000000a202', model='gemini-4-neon-xhigh'))
        self.fake('agents.json', json.dumps([self.agents[0]]))

        def fake_align(pid, **kw):
            roster.update(lambda d: roster.by_id(d, pid).update(
                engine='Claude', model='sonnet', session='App 开发部-美术-1217-0800', sid=aligned_sid2))
            return 'aligned', '已切回'

        bg_new_calls2 = []
        with mock.patch.object(agyrun, 'align_unlocked', side_effect=fake_align), \
                mock.patch.object(call.ext, 'bg_new', side_effect=lambda *a, **kw: (bg_new_calls2.append(a), 'ab12cd34')[1]):
            code2, msg2 = call.call('美术', '第二封切回派活。验收：pytest')
        self.assertEqual(bg_new_calls2, [], msg2)
        self.assertEqual(code2, 0, msg2)
        self.assertIn('已投进信箱，等刚起的后台会话交接完再送', msg2)
        self.assertEqual(len(mail.pending_mails('app-3d')), 2)

class TestReconnect(Case):
    sid = LEADER
    job = sid[:8]

    def setUp(self):
        super().setUp()
        roster.load()
        self.person = roster.by_id(roster.load(), 'app')
        os.environ['CLAUDE_CODE_SESSION_ID'] = 'another-session'
        self.fake('ps.txt', '')
        self.set_agent()

    def agent(self, **changes):
        row = {'kind': 'background', 'status': 'idle', 'state': 'done', 'id': self.job,
               'sessionId': self.sid, 'name': '示例App', 'pid': 12345}
        row.update(changes)
        return row

    def set_agent(self, **changes):
        self.fake('agents.json', json.dumps([self.agent(**changes)]))

    def action_calls(self):
        return [c for c in self.calls() if c[:1] == ['stop'] or '--resume' in c]

    def test_live_idle_background_stops_waits_and_wakes_without_prompt(self):
        self.fake('stop_clears', '')
        with mock.patch.object(os, 'kill', side_effect=ProcessLookupError), \
                mock.patch.object(call.time, 'sleep', return_value=None):
            result, message = call.restart_idle(self.person)
        self.assertEqual(result, 'woke', message)
        self.assertEqual(self.action_calls(), [['stop', self.job], ['--resume', self.sid, '--bg']])

    def test_stopped_background_wakes_directly_and_prompt_is_optional(self):
        for prompt in (None, '他的回话'):
            with self.subTest(prompt=prompt):
                self.set_agent(pid=None)
                result, message = call.restart_idle(self.person, prompt)
                self.assertEqual(result, 'woke', message)
                want = ['--resume', self.sid, '--bg'] + ([prompt] if prompt is not None else [])
                self.assertEqual(self.action_calls()[-1], want)
                self.assertNotIn(['stop', self.job], self.action_calls())

    def test_session_blocked_on_his_answer_is_exactly_the_one_to_wake(self):
        # 真 leader 报完事等他回话时就是 state=blocked、status=idle（11-28 数据组、某部门实测）：送回话要叫的正是它
        self.set_agent(state='blocked')
        self.fake('stop_clears', '')
        with mock.patch.object(os, 'kill', side_effect=ProcessLookupError), \
                mock.patch.object(call.time, 'sleep', return_value=None):
            result, message = call.restart_idle(self.person, '他的回话')
        self.assertEqual(result, 'woke', message)
        self.assertEqual(self.action_calls(), [['stop', self.job], ['--resume', self.sid, '--bg', '他的回话']])

    def test_stale_snapshot_skips(self):
        self.fake('agents_rc', '1')
        result, message = call.restart_idle(self.person)
        self.assertEqual((result, '查不到' in message), ('skip', True))
        self.assertEqual(self.action_calls(), [])

    def test_every_unsafe_agent_state_skips(self):
        cases = (
            ({'kind': 'interactive'}, '后台'),
            ({'id': None}, '后台编号'),
            ({'status': 'busy'}, '在忙'),
            ({'state': 'working'}, '在忙'),
            ({'status': 'waiting'}, '等批准'),
            ({'status': 'waiting', 'state': 'blocked'}, '等批准'),
            ({'state': 'failed'}, '出错'),
        )
        for changes, words in cases:
            with self.subTest(changes=changes):
                self.set_agent(**changes)
                result, message = call.restart_idle(self.person)
                self.assertEqual(result, 'skip')
                self.assertIn(words, message)
                self.assertEqual(self.action_calls(), [])

    def test_session_missing_from_the_list_is_stopped_and_wakes_directly(self):
        # 停着的会话只有 blocked 的还列出来；done / stopped 的不带 --all 查不到（11-28 真关卡实测）。隔了一小时他才点，就是这种
        self.fake('agents.json', '[]')
        result, message = call.restart_idle(self.person, '他的回话')
        self.assertEqual(result, 'woke', message)
        self.assertIn('后台编号 %s' % self.sid[:8], message)
        self.assertEqual(self.action_calls(), [['--resume', self.sid, '--bg', '他的回话']])

    def test_held_dispatch_lock_skips(self):
        self.set_agent()
        lock = call._take_lock(self.person['dept'], self.person['name'])
        self.addCleanup(lock.close)
        result, message = call.restart_idle(self.person)
        self.assertEqual(result, 'skip')
        self.assertIn('派活', message)
        self.assertEqual(self.action_calls(), [])

    def test_reconnect_command_skips_the_calling_session(self):
        os.environ['CLAUDE_CODE_SESSION_ID'] = self.sid
        for command in ('重连', 'reconnect'):
            with self.subTest(command=command):
                result = subprocess.run([str(paths.repo() / 'bin' / 'superclaude'), command, 'app'],
                                        capture_output=True, text=True, env=os.environ)
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertIn('跳过：这是运行命令的会话自己', result.stdout)
        self.assertEqual(self.action_calls(), [])

    def test_reconnect_without_ids_visits_every_console_leader_and_staff(self):
        loader = importlib.machinery.SourceFileLoader('superclaude_reconnect', str(paths.repo() / 'bin' / 'superclaude'))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        sc = importlib.util.module_from_spec(spec)
        loader.exec_module(sc)
        expected = [p['id'] for p in roster.people(roster.load()) if p.get('role') in ('console', 'leader', 'staff')]
        with mock.patch.object(sc.call, 'restart_idle', return_value=('skip', '在忙')) as restart, \
                mock.patch('builtins.print') as pr:
            code = sc.reconnect_cmd([])
        self.assertEqual(code, 0)
        self.assertEqual([c.args[0]['id'] for c in restart.call_args_list], expected)
        self.assertEqual(pr.call_count, len(expected))
        self.assertTrue(all('跳过：在忙' in c.args[0] for c in pr.call_args_list))


class TestRestart(Case):
    """M7：superclaude 重开：删掉旧会话后，等到会话列表里没有这个名字（最多 3 秒）再新建。"""

    def setUp(self):
        super().setUp()
        loader = importlib.machinery.SourceFileLoader('superclaude_bin', str(paths.repo() / 'bin' / 'superclaude'))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        self.sc = importlib.util.module_from_spec(spec); loader.exec_module(self.sc)
        self.addCleanup(self._restore, {'ZELLIJ': os.environ.pop('ZELLIJ', None)})
        self.log = []

    def go(self, lists, restart=False):
        """跑一次 open_panel：记下查会话、删会话和 execvp（新建记 --new-session-with-layout，接回记会话名）。exec 了返回 'exec'。"""
        lists = iter(lists)

        class Exec(Exception):
            pass

        def execvp(f, argv):
            self.argv = argv
            self.log.append(('exec', argv[-2] if '--new-session-with-layout' in argv else argv[-1]))
            raise Exec

        def sessions():
            v = next(lists, [])
            self.log.append(('sessions', v))
            return v
        with mock.patch.object(self.sc.ext, 'delete_session', lambda n: self.log.append(('delete', n))), \
                mock.patch.object(self.sc.ext, 'sessions', sessions), mock.patch.object(self.sc.os, 'execvp', execvp), \
                mock.patch.object(self.sc.os, 'chdir', lambda d: None), mock.patch.object(self.sc.time, 'sleep', lambda s: None):
            try:
                return self.sc.open_panel(restart=restart)
            except Exec:
                return 'exec'

    def open_plain(self, lists):
        self.assertEqual(self.go(lists), 'exec')

    def open(self, lists):
        self.assertEqual(self.go(lists, restart=True), 'exec')

    def default_name(self):
        os.environ.pop('COMPANY_SESSION')
        self.addCleanup(os.environ.__setitem__, 'COMPANY_SESSION', 'test-session')

    def test_plain_open_attaches_a_legacy_session_and_deletes_nothing(self):
        # 老板正开着的旧名会话：随手敲一次 superclaude 只能接回去，不能把窗格全关掉
        self.default_name()
        for old in ('SuperClaude', 'gongsi'):
            with self.subTest(old):
                self.log = []
                self.open_plain([[old]])
                self.assertEqual(self.log, [('sessions', [old]), ('exec', old)])
                self.assertEqual(self.argv[-2:], ['attach', old])

    def test_plain_open_prefers_the_new_name_over_a_legacy_one(self):
        self.default_name()
        self.open_plain([['SuperClaude', 'SuperCompany']])
        self.assertEqual(self.log, [('sessions', ['SuperClaude', 'SuperCompany']), ('exec', 'SuperCompany')])

    def test_restart_deletes_legacy_sessions_then_builds_supercompany(self):
        self.default_name()
        self.open([['gongsi', 'SuperClaude'], [], [], []])
        self.assertEqual(self.log, [('sessions', ['gongsi', 'SuperClaude']), ('delete', 'gongsi'), ('sessions', []),
                                    ('delete', 'SuperClaude'), ('sessions', []), ('delete', 'SuperCompany'), ('sessions', []),
                                    ('exec', '--new-session-with-layout')])
        self.assertEqual(self.argv[self.argv.index('--session') + 1], 'SuperCompany')

    def test_restart_stops_when_a_legacy_session_will_not_go_away(self):
        self.default_name()
        clock = iter(range(0, 100))
        with mock.patch.object(self.sc.time, 'monotonic', lambda: next(clock)), mock.patch('builtins.print') as pr:
            self.assertEqual(self.go([['SuperClaude']] * 100, restart=True), 1)
        pr.assert_called_with('旧任务栏会话 SuperClaude 没退干净，稍后再试')
        self.assertNotIn('exec', [x[0] for x in self.log])
        self.assertEqual([x for x in self.log if x[0] == 'delete'], [('delete', 'SuperClaude')])

    def test_company_session_never_touches_legacy_sessions(self):
        self.open_plain([['SuperClaude']])
        self.assertEqual(self.log, [('sessions', ['SuperClaude']), ('exec', '--new-session-with-layout')])
        self.log = []
        self.open([['SuperClaude', 'test-session'], ['SuperClaude']])
        self.assertEqual([x for x in self.log if x[0] == 'delete'], [('delete', 'test-session')])

    def test_legacy_check_failure_is_a_message_not_a_traceback(self):
        os.environ.pop('COMPANY_SESSION')
        self.addCleanup(os.environ.__setitem__, 'COMPANY_SESSION', 'test-session')
        def boom():
            raise self.sc.ext.ExtError('zellij 超时')
        with mock.patch.object(self.sc.ext, 'sessions', boom), mock.patch('builtins.print') as pr:
            self.assertEqual(self.sc.open_panel(restart=False), 1)
        pr.assert_called_with('任务栏打不开：zellij 超时')

    def test_default_name_is_supercompany_and_attaches_existing(self):
        os.environ.pop('COMPANY_SESSION')
        self.addCleanup(os.environ.__setitem__, 'COMPANY_SESSION', 'test-session')
        self.open_plain([['SuperCompany']])
        self.assertEqual(self.log[-1], ('exec', 'SuperCompany'))

    def test_restart_waits_until_old_session_is_gone(self):
        self.open([['test-session'], ['test-session'], ['别的', 'test-session'], ['别的']])
        self.assertEqual(self.log, [('sessions', ['test-session']), ('delete', 'test-session'), ('sessions', ['test-session']),
                                    ('sessions', ['别的', 'test-session']), ('sessions', ['别的']), ('exec', '--new-session-with-layout')])

    def test_restart_gives_up_waiting_after_3_seconds(self):
        clock = iter(range(0, 100))
        with mock.patch.object(self.sc.time, 'monotonic', lambda: next(clock)), mock.patch('builtins.print') as pr:
            self.assertEqual(self.go([['test-session']] * 100, restart=True), 1)
        pr.assert_called_with('旧任务栏会话 test-session 没退干净，稍后再试')
        self.assertNotIn('exec', [x[0] for x in self.log])
        self.assertLessEqual(len([x for x in self.log if x[0] == 'sessions']), 4)

    def test_b17_restart_stops_when_current_session_will_not_go_away(self):
        self.default_name()
        clock = iter(range(0, 100))
        with mock.patch.object(self.sc.time, 'monotonic', lambda: next(clock)), mock.patch('builtins.print') as pr:
            self.assertEqual(self.go([['SuperCompany']] * 100, restart=True), 1)
        pr.assert_called_with('旧任务栏会话 SuperCompany 没退干净，稍后再试')
        self.assertNotIn('exec', [x[0] for x in self.log])
        self.assertEqual([x for x in self.log if x[0] == 'delete'], [('delete', 'SuperCompany')])
