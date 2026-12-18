"""任务单 G 回归单测：覆盖引擎终审 1-1..1-6 与界面终审 2-1..2-9。"""
import gzip
import json
import threading
import time
from pathlib import Path
from unittest import mock

from company import agyrun, assist, call, decide, ext, mail, moved, pane, paths, render, roster, status, tui
from tests.helpers import Case

AGY_SID = '5b140000-1111-4222-8333-000000000701'


class TestFixGEngine(Case):
    def setUp(self):
        super().setUp()
        self.fake('agents.json', '[]')
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        paths.usage_file().write_text('{}', encoding='utf-8')
        roster.load()

    def test_g_1_1_advance_handover_clears_residual_handover_at_and_stops_mailbox_stat(self):
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=AGY_SID),
        ))
        app = roster.by_id(roster.load(), 'app')

        # 情况 1：对账信被手动删除
        f1 = mail.enqueue('app', '【交接对账】补漏', sender='系统交接', kind='handover', now=100.0)
        agyrun.update_state('app', handover_stage='', handover_id='', handover_at=100.0)
        self.assertEqual(agyrun.handover_progress('app', now=120.0), (3, 3, '补漏', 20))
        f1.unlink()
        self.assertEqual(agyrun.advance_handover('app', now=130.0), '')
        self.assertEqual(agyrun.read_state('app').get('handover_at'), 0.0)
        with mock.patch.object(agyrun, '_has_system_handover_mail', wraps=agyrun._has_system_handover_mail) as spy_mail:
            self.assertIsNone(agyrun.handover_progress('app', now=135.0))
            self.assertEqual(agyrun.status_of(app, None), ('idle', '空闲'))
            self.assertEqual(spy_mail.call_count, 0)

        # 情况 2：对账信处理失败进 failed/
        f2 = mail.enqueue('app', '【交接对账】补漏2', sender='系统交接', kind='handover', now=200.0)
        agyrun.update_state('app', handover_stage='', handover_id='', handover_at=200.0)
        mail.move_mail(f2, 'failed')
        self.assertEqual(agyrun.advance_handover('app', now=210.0), '')
        self.assertEqual(agyrun.read_state('app').get('handover_at'), 0.0)
        with mock.patch.object(agyrun, '_has_system_handover_mail', wraps=agyrun._has_system_handover_mail) as spy_mail2:
            self.assertIsNone(agyrun.handover_progress('app', now=215.0))
            self.assertEqual(spy_mail2.call_count, 0)

        # 情况 3：对账信跑轮时遇到 denied 进 done/（信箱留下系统补信，不再有系统交接 handover 信）
        mail.enqueue('app', '【交接对账】补漏3', sender='系统交接', kind='handover', now=300.0)
        agyrun.update_state('app', handover_stage='', handover_id='', handover_at=300.0)

        def denied_turn(prompt, cwd, model, timeout, sid=None, on_line=None):
            if on_line:
                on_line(json.dumps({'event': 'result', 'result': {
                    'conversation_id': AGY_SID, 'status': 'SUCCESS',
                    'response': '被拦', 'denied_actions': ['shell'],
                }}) + '\n')
            return 0, False, ''

        with mock.patch.object(ext, 'agy_stream_turn', side_effect=denied_turn):
            agyrun.run_loop('app', now=310.0)
        self.assertEqual(agyrun.advance_handover('app', now=320.0), '')
        self.assertEqual(agyrun.read_state('app').get('handover_at'), 0.0)
        with mock.patch.object(agyrun, '_has_system_handover_mail', wraps=agyrun._has_system_handover_mail) as spy_mail3:
            self.assertIsNone(agyrun.handover_progress('app', now=325.0))
            self.assertEqual(spy_mail3.call_count, 0)

        # 超 2 小时兜底自愈清零
        mail.purge_residual('app')
        mail.enqueue('app', '【交接对账】超期信', sender='系统交接', kind='handover', now=400.0)
        agyrun.update_state('app', handover_stage='', handover_id='', handover_at=400.0)
        self.assertEqual(agyrun.advance_handover('app', now=400.0 + agyrun.HANDOVER_MAX_AGE + 1), '')
        self.assertEqual(agyrun.read_state('app').get('handover_at'), 0.0)

    def test_g_1_2_decide_deliver_only_marks_done_refs_delivered_and_redelivers_after_failed(self):
        t0 = 1700500000.0
        item_path = decide._item_path('app-71')
        item_path.parent.mkdir(parents=True, exist_ok=True)
        item = {
            'id': 'app-71', 'pid': 'app', 'title': '切回前旧拍板',
            'options': [{'key': 'A', 'label': '通过'}],
            'state': 'answered', 'delivered': False,
            'answer': {'choice': 'A', 'ts': t0 - 120},
        }
        decide._write(item_path, item)
        # 信箱顶层有旧拍板信，done/ 目录存在但没有该引用
        pending_f = mail.enqueue('app', decide._delivery_text([item]), sender='拍板页', kind='decide',
                                 ref=['app-71'], ref_ts={'app-71': t0 - 120}, now=t0 - 30)
        self.assertTrue((paths.mail_dir('app') / 'done').is_dir())

        with mock.patch.object(decide, 'sync', side_effect=lambda *a: decide._items()), \
                mock.patch.object(call, 'history_tokens', return_value=1000), \
                mock.patch.object(call, 'restart_idle', return_value=('woke', '已叫醒')) as spy_wake, \
                mock.patch.object(decide, '_push'):
            # 1. 信还在顶层：跳过本次（不叫醒、不标 delivered）
            self.assertEqual(decide.deliver(now=t0), [])
            self.assertEqual(spy_wake.call_count, 0)
            self.assertFalse(decide._read(item_path)['delivered'])

            # 2. 信在 doing/：同样只跳过本次（不叫醒、不标 delivered）
            doing_f = mail.move_mail(pending_f, 'doing')
            self.assertEqual(decide.deliver(now=t0 + 10), [])
            self.assertEqual(spy_wake.call_count, 0)
            self.assertFalse(decide._read(item_path)['delivered'])

            # 3. 那封信后来进了 failed/：decide.deliver 还能重投并标 delivered=True
            mail.move_mail(doing_f, 'failed')
            out = decide.deliver(now=t0 + 20)
            self.assertEqual(len(out), 1)
            self.assertEqual(spy_wake.call_count, 1)
            self.assertTrue(decide._read(item_path)['delivered'])

    def test_g_1_3_moved_gz_recheck_glob_cached_for_5_seconds(self):
        old_sid = roster.by_id(roster.load(), 'app-3d')['sid']
        next_sid = 'b0000000-0000-4000-8000-000000000073'
        new_sid = 'c0000000-0000-4000-8000-000000000073'
        tdir = paths.projects_dir() / '-Users-x'
        tdir.mkdir(parents=True, exist_ok=True)
        with gzip.open(str(tdir / (old_sid + '.jsonl.gz')), 'wt', encoding='utf-8') as gf:
            gf.write(json.dumps({'type': 'continued-in', 'sessionId': old_sid, 'continuedInSessionId': next_sid}) + '\n')

        now = [100.0]
        pdir = paths.projects_dir()
        orig_glob = Path.glob
        glob_calls = []

        def spy_glob(self_path, pat):
            if self_path == pdir and old_sid in pat:
                glob_calls.append(pat)
            return orig_glob(self_path, pat)

        with mock.patch('time.monotonic', side_effect=lambda: now[0]), \
                mock.patch.object(Path, 'glob', spy_glob):
            # 第一个 5 秒窗口内连续调用 5 次：只在首次 _find_transcript 扫一次目录
            for dt in (0.0, 1.0, 2.0, 3.0, 4.0):
                now[0] = 100.0 + dt
                self.assertEqual(moved.continued_in(old_sid), next_sid)
            first_window_globs = len(glob_calls)
            self.assertLessEqual(first_window_globs, 3)   # */jsonl + */*/jsonl + */jsonl.gz 命中即停

            # 第二个 5 秒窗口（_seen 已命中 .gz）：只复查 1 次未压缩副本，后续 4 秒不再扫目录
            glob_calls.clear()
            for dt in (6.0, 7.0, 8.0, 9.0, 10.0):
                now[0] = 100.0 + dt
                self.assertEqual(moved.continued_in(old_sid), next_sid)
            self.assertEqual(glob_calls, ['*/%s.jsonl' % old_sid, '*/*/%s.jsonl' % old_sid])

            # 过了 5 秒后出现未压缩 .jsonl 副本：立即切到未压缩文件并更新结果
            (tdir / (old_sid + '.jsonl')).write_text(
                json.dumps({'type': 'continued-in', 'sessionId': old_sid, 'continuedInSessionId': new_sid}) + '\n',
                encoding='utf-8',
            )
            now[0] = 112.0
            self.assertEqual(moved.continued_in(old_sid), new_sid)

    def test_g_1_4_pending_decision_marks_locked_against_concurrent_clobber(self):
        t0 = 1700600000.0
        for iid in ('app-81', 'app-82'):
            ip = decide._item_path(iid)
            ip.parent.mkdir(parents=True, exist_ok=True)
            decide._write(ip, {
                'id': iid, 'pid': 'app', 'state': 'answered', 'delivered': False,
                'answer': {'choice': 'A', 'ts': t0},
            })
        agyrun._save_pending_decision_marks({'app-81': {'delivered': True, 'failed': False, 'ts': t0}})

        entered_retry = threading.Event()
        allow_finish = threading.Event()
        orig_write = decide._write

        def controlled_write(path, item):
            if item.get('id') == 'app-81':
                entered_retry.set()
                allow_finish.wait(timeout=3.0)
                return orig_write(path, item)
            raise OSError('app-82 暂时写盘失败')

        t_writer = None
        with mock.patch.object(decide, '_write', side_effect=controlled_write), \
                mock.patch.object(decide, '_push'):
            t_flush = threading.Thread(target=agyrun.flush_pending_decision_marks)
            t_flush.start()
            self.assertTrue(entered_retry.wait(timeout=2.0))
            t_writer = threading.Thread(
                target=lambda: agyrun.mark_decision_refs(['app-82'], delivered=True, ref_ts={'app-82': t0}))
            t_writer.start()
            time.sleep(0.05)   # writer 在锁外等 flush 写完 remain，不会提前被 flush 覆盖
            allow_finish.set()
            t_flush.join(timeout=3.0)
            t_writer.join(timeout=3.0)

        saved = json.loads(agyrun.pending_decision_marks_file().read_text(encoding='utf-8'))
        self.assertEqual(set(saved), {'app-82'})
        self.assertTrue(decide._read(decide._item_path('app-81'))['delivered'])

    def test_g_1_5_assist_recent_keeps_first_line_when_pos_follows_newline(self):
        log_f = paths.assist_log()
        log_f.parent.mkdir(parents=True, exist_ok=True)
        head_line = (json.dumps({'engine': 'DeepSeek', 'task': '头行'}) + '\n').encode('utf-8')
        target_line = (json.dumps({'engine': 'Grok', 'task': '边界完整行'}) + '\n').encode('utf-8')
        rem = assist.RECENT_TAIL - len(target_line)
        filler_unit = (json.dumps({'engine': 'Agy', 'task': '填', 'pad': 'a' * 90}) + '\n').encode('utf-8')
        cnt = rem // len(filler_unit) - 1
        body = filler_unit * cnt
        last_pad = rem - len(body) - len((json.dumps({'engine': 'Agy', 'task': '末', 'pad': ''}) + '\n').encode('utf-8'))
        tail_line = (json.dumps({'engine': 'Agy', 'task': '末', 'pad': 'b' * last_pad}) + '\n').encode('utf-8')
        tail_bytes = target_line + body + tail_line
        self.assertEqual(len(tail_bytes), assist.RECENT_TAIL)

        # pos = len(head_line) > 0，且 pos - 1 字节恰好是 b'\n'：target_line 完整保留不丢
        log_f.write_bytes(head_line + tail_bytes)
        self.assertEqual([r['task'] for r in assist.recent('Grok', limit=5)], ['边界完整行'])

        # pos 落在半截行中间（pos - 1 不是 b'\n'）：半截第一段照常丢掉，不误解析
        log_f.write_bytes(head_line + b'X' + tail_bytes)
        self.assertEqual(assist.recent('Grok', limit=5), [])

    def test_g_1_6_agy_active_conversations_zero_with_banner_or_header(self):
        for out in (
            'Warning: CLI update available\nSaved conversations: 0 (total 0 B)\n',
            '\nNotice: telemetry disabled\nNo saved conversations found.\n',
            'Banner line\nSaved conversations: 0\nID        STATUS  TITLE\n',
        ):
            with self.subTest(out=out):
                self.fake('agy_conv_list', out)
                self.assertEqual(ext.agy_active_conversations(), set())

        # 有表头、rows == 0 且读不出 total：仍算查不准返回 None
        self.fake('agy_conv_list', 'ID        STATUS  TITLE\n')
        self.assertIsNone(ext.agy_active_conversations())


class TestFixGUi(Case):
    def setUp(self):
        super().setUp()
        self.fake('agents.json', '[]')
        self.fake('ps.txt', '')
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        paths.usage_file().write_text('{}', encoding='utf-8')
        roster.load()

    def _put_quota_fixtures(self, now, grok_5h=True):
        iso = lambda ts: time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(ts))
        orgs = {
            'team': {
                'name': '某团队', 'type': 'claude_team', 'tier': 'default_claude_max_5x',
                'five': [15, now + 2 * 3600], 'week': [64, now + 5 * 86400], 'seen_at': now,
            },
            'personal': {
                'name': 'me@example.com', 'type': 'claude_max', 'tier': 'default_claude_max_20x',
                'five': [8, now + 3 * 3600], 'week': [90, now + 2 * 86400], 'seen_at': now - 30,
            },
        }
        st_org = {'uuid': 'team', 'name': '某团队', 'type': 'claude_team',
                  'tier': 'default_claude_max_5x', 'switched_at': None, 'orgs': orgs}
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        paths.org_state_file().write_text(json.dumps(st_org, ensure_ascii=False), encoding='utf-8')
        paths.usage_file().write_text(json.dumps({'rate_limits': {
            'five_hour': {'used_percentage': 15, 'resets_at': now + 2 * 3600},
            'seven_day': {'used_percentage': 64, 'resets_at': now + 5 * 86400},
        }}), encoding='utf-8')
        paths.agy_usage_file().write_text(json.dumps({
            'fetched_at': now - 10,
            'usage': {
                'gemini': {'five_hour': {'percent': 18, 'reset': iso(now + 2400)},
                           'weekly': {'percent': 35, 'reset': iso(now + 2 * 86400)}},
                '3p': {'five_hour': {'percent': 12, 'reset': iso(now + 3600)},
                       'weekly': {'percent': 88, 'reset': iso(now + 3 * 86400)}},
            },
        }), encoding='utf-8')
        g_usage = {'weekly': {'percent': 16, 'reset': iso(now + 5 * 86400)}}
        if grok_5h:
            g_usage['five_hour'] = {'percent': 25, 'reset': iso(now + 5400)}
        paths.grok_usage_file().write_text(json.dumps({'fetched_at': now - 10, 'usage': g_usage}), encoding='utf-8')
        return st_org

    def test_g_2_1_and_2_4_bottom_height_hot_path_zero_quota_reads_and_single_source(self):
        import inspect
        self.assertFalse(hasattr(tui, '_quota_engine'))
        self.assertFalse(hasattr(tui, '_UNSET'))
        params = set(inspect.signature(tui.bottom_height).parameters)
        self.assertNotIn('state', params)
        self.assertNotIn('grok', params)

        now = 1797400000.0
        self._put_quota_fixtures(now, grok_5h=True)
        roster.update(lambda d: roster.by_id(d, 'zongkong').update(engine='Agy'))
        st = tui.State(me='app', size=(36, 40))
        tui.refresh(st)
        self.assertEqual(st.quota_engine, 'Agy')

        orig_stat = Path.stat
        stat_hits = []
        watched = {paths.agy_usage_file(), paths.grok_usage_file(), paths.org_state_file(), paths.roster_file()}

        def spy_stat(self_path, *a, **kw):
            if self_path in watched:
                stat_hits.append(self_path.name)
            return orig_stat(self_path, *a, **kw)

        with mock.patch.object(Path, 'stat', spy_stat), \
                mock.patch.object(render, 'read_helper_limits', wraps=render.read_helper_limits) as spy_hl:
            for _ in range(10):
                self.assertEqual(tui._vis(st), 40 - 13)
            self.assertEqual(stat_hits, [])
            self.assertEqual(spy_hl.call_count, 0)

    def test_g_2_2_agyrun_status_of_shares_cached_json_with_status_of(self):
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=AGY_SID),
        ))
        agyrun.update_state('app', last_state='ok', handover_stage='', handover_at=0.0)
        app = roster.by_id(roster.load(), 'app')
        app_claude = dict(app, engine='Claude')
        state_file = agyrun._state_path('app')

        orig_read_text = Path.read_text
        reads = []

        def spy_read(self_path, *a, **kw):
            if self_path == state_file:
                reads.append(self_path)
            return orig_read_text(self_path, *a, **kw)

        with mock.patch.object(Path, 'read_text', spy_read):
            self.assertEqual(agyrun.status_of(app, None), ('idle', '空闲'))
            with mock.patch.object(agyrun, 'is_busy', return_value=True):
                self.assertEqual(agyrun.status_of(app, None), ('busy', '在忙'))
            status.of(app_claude, {'by_sid': {}, 'all': []}, None)
            self.assertEqual(len(reads), 1)

    def test_g_2_3_percent_column_aligned_at_widths_13_to_16(self):
        now = 1797400000.0
        self._put_quota_fixtures(now, grok_5h=True)
        for eng in ('Claude', 'Agy'):
            roster.update(lambda d, e=eng: (
                d.update(engine=e),
                roster.by_id(d, 'zongkong').update(engine=e),
            ))
            st = tui.State(me='zongkong', size=(36, 30))
            tui.refresh(st)
            for width in (13, 14, 15, 16):
                with self.subTest(eng=eng, width=width):
                    lines = [render.plain(x) for x in tui.bottom_lines(st, width, 30, now)]
                    self.assertEqual([render.dw(x) for x in lines], [width] * len(lines))
                    bar_rows = [x for x in lines if '%' in x]
                    self.assertEqual(len(bar_rows), 10)
                    pct_cols = {render.dw(x[:x.index('%')]) for x in bar_rows}
                    self.assertEqual(len(pct_cols), 1, '\n'.join(lines))

    def test_g_2_5_account_lines_keeps_names_ending_in_max(self):
        now = 1797400000.0
        rows = [render.plain(x) for x in render.account_lines([
            ('某某 Max', (20, now + 600), (40, now + 86400)),
        ], 36, now)]
        self.assertTrue(rows[0].startswith(' 某某 Max '), rows[0])

    def test_g_2_6_build_rows_formats_helper_agy_and_render_line_does_not_rewrite_staff_named_agy(self):
        people = roster.people(roster.load()) + [
            {'id': 'app-agy-nick', 'dept': 'App 开发部', 'name': 'agy', 'role': 'staff', 'engine': 'Claude'},
        ]
        rows = render.build_rows(people, {'by_sid': {}, 'all': []}, {})
        helper_row = next(r for r in rows if r.get('pid') == 'agy')
        staff_row = next(r for r in rows if r.get('pid') == 'app-agy-nick')
        self.assertEqual(helper_row['text'], 'Agy')
        self.assertEqual(staff_row['text'], 'agy')
        staff_plain = render.plain(render.render_line(staff_row, 36, None, False))
        self.assertIn(' agy ', staff_plain)
        self.assertNotIn('Agy', staff_plain)

    def test_g_2_7_pane_screens_display_capitalized_agy(self):
        roster.update(lambda d: (
            d.update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=AGY_SID),
        ))
        app = roster.by_id(roster.load(), 'app')
        snap = {'by_sid': {}, 'all': []}
        idle_txt = '\n'.join(pane.plan(app, snap, None)[0])
        self.assertIn('这是一个 Agy 岗位会话', idle_txt)
        self.assertIn('打开它的 Agy 交互界面', idle_txt)
        self.assertNotIn('这是一个 agy', idle_txt)

        with mock.patch.object(agyrun, 'is_busy', return_value=True):
            busy_txt = '\n'.join(pane.plan(app, snap, None)[0])
        self.assertIn('这是一个 Agy 会话', busy_txt)
        self.assertIn('自动打开 Agy 界面（退出 Agy 后自动回到这里）', busy_txt)
        self.assertNotIn(' agy ', busy_txt)

        agyrun.update_state('app-ios', align_skip='正在忙')
        ios = roster.by_id(roster.load(), 'app-ios')
        pending_txt = '\n'.join(pane.plan(ios, snap, None)[0])
        self.assertIn('该岗位目标引擎已切到 Agy（当前尚未完成对齐）。', pending_txt)
        self.assertIn('没切到 Agy：正在忙', pending_txt)
        self.assertIn('打开它的 Agy 交互界面', pending_txt)
        self.assertNotIn(' agy', pending_txt)

        with mock.patch.object(pane.agyrun, 'align_person', return_value=('skip', '旧会话正忙')):
            _, fresh_lines, _, _, _ = pane._screen('app-ios', fresh=True)
        fresh_txt = '\n'.join(fresh_lines)
        self.assertIn('该岗位目标引擎已切到 Agy', fresh_txt)
        self.assertIn('暂无法切到 Agy：旧会话正忙', fresh_txt)
        self.assertNotIn(' agy', fresh_txt)

    def test_g_2_8_helper_row_keeps_spinning_status_dot_before_icon_and_tui_spin_animates_it(self):
        import signal
        snap = {'by_sid': {}, 'all': [], 'helpers': [], 'assists': [{'engine': 'Grok', 'dept': 'App 开发部'}]}
        rows = render.build_rows(roster.people(roster.load()), snap, {})
        grok_row = next(r for r in rows if r.get('pid') == 'grok')
        ds_row = next(r for r in rows if r.get('pid') == 'deepseek')
        p0 = render.plain(render.render_line(grok_row, 36, None, False, tick=0))
        p1 = render.plain(render.render_line(grok_row, 36, None, False, tick=1))
        self.assertTrue(p0.startswith('   ⠋ ⬢ Grok build'), p0)
        self.assertTrue(p1.startswith('   ⠙ ⬢ Grok build'), p1)
        self.assertTrue(render.plain(render.render_line(ds_row, 36, None, False)).startswith('   ▹ ◗ DeepSeek'))

        # tui.run 的 spin 在只有外包忙时也照旧重画转圈圆点
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGWINCH):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        fake_in, fake_out = mock.Mock(), mock.Mock()
        fake_in.fileno.return_value = 9
        fake_out.fileno.return_value = 10
        writes = []

        def on_write(s):
            writes.append(s)
            if len(writes) >= 3:
                raise OSError(5, 'stop after spin')

        fake_out.write.side_effect = on_write
        busy_snap = {'at': time.time(), 'failed': False, 'stale': False, 'by_sid': {}, 'all': [],
                     'helpers': [], 'assists': [{'engine': 'Grok', 'dept': 'App 开发部'}]}
        with mock.patch.object(status, 'snapshot', return_value=busy_snap), \
                mock.patch.object(tui.sys, 'stdin', fake_in), \
                mock.patch.object(tui.sys, 'stdout', fake_out), \
                mock.patch.object(tui.termios, 'tcgetattr', return_value=['orig']), \
                mock.patch.object(tui.termios, 'tcsetattr'), \
                mock.patch.object(tui.tty, 'setraw'), \
                mock.patch.object(tui.threading, 'Thread', return_value=mock.Mock()), \
                mock.patch.object(tui.select, 'select', return_value=([], [], [])):
            tui.run('grok')
        self.assertGreaterEqual(len(writes), 3)
        self.assertIn(';4H', writes[2])

    def test_g_2_9_taskbar_mini_handover_bar_never_overflows_narrow_sidebar(self):
        from company import agyrun
        hp = (2, 3, '交接对账', 252)
        txt = agyrun._fmt_handover_short(hp)
        self.assertEqual(txt, '▰▰▱ 2/3 4m')
        for cols in (20, 28, 34, 36):
            with self.subTest(cols=cols):
                row = {'kind': 'person', 'pid': 'app', 'dept': 'App 开发部', 'role': 'leader', 'indent': 2,
                       'text': 'leader', 'eng': 'Agy', 'cat': 'busy', 'right': txt}
                rendered = render.plain(render.render_line(row, cols, 'zongkong', False, tick=0))
                self.assertEqual(render.dw(rendered), cols, rendered)
