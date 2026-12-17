import fcntl
import importlib.machinery
import json
import os
import time
from unittest import mock

from company import agy, agyrun, card, ext, layout, mail, pane, paths, posts, roster, status, tui
from tests.helpers import Case

SID_A = '99110000-1111-4222-8333-000000000001'
SID_B = '99110000-1111-4222-8333-000000000002'
SID_C = '99110000-1111-4222-8333-000000000003'


def _load_cli():
    loader = importlib.machinery.SourceFileLoader('sc_overnight_cli', str(paths.repo() / 'bin' / 'superclaude'))
    return loader.load_module()


class TestOvernightOrca(Case):
    def setUp(self):
        super().setUp()
        self.fake('agents.json', '[]')
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        settings = paths.agy_settings_file()
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps({'model': 'Gemini 4 Neon (XHigh)'}), encoding='utf-8')

    def _to_agy(self, pid, sid=SID_A):
        def _upd(d):
            p = roster.by_id(d, pid)
            if p.get('dept'):
                next(x for x in d['depts'] if x['name'] == p['dept']).update(engine='Agy')
            else:
                d['engine'] = 'Agy'
            p.update(engine='Agy', sid=sid, model='gemini-4-neon-xhigh')
        roster.update(_upd)
        return roster.by_id(roster.load(), pid)

    def test_01_awake_clock_auto_update_off_slash_guard_and_three_way_watchdog(self):
        self.assertGreater(ext.awake_clock(), 0.0)
        self.assertEqual(agy.env().get('AGY_CLI_DISABLE_AUTO_UPDATE'), 'true')

        # 1. 斜杠开头的文本自动加前缀防误触斜杠命令，同时不关掉技能扩展
        captured = {}

        class FakeProc:
            def __init__(self, argv, **kw):
                captured['argv'] = list(argv)
                r_fd, w_fd = os.pipe()
                os.write(w_fd, b'{"event":"result","result":{"status":"SUCCESS","response":"OK"}}\n')
                os.close(w_fd)
                self.stdout = os.fdopen(r_fd, 'rb')
                self.pid = os.getpid()
                self.returncode = 0

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        with mock.patch.object(ext.subprocess, 'Popen', side_effect=FakeProc), \
                mock.patch.object(ext, '_stop_group'):
            rc0, to0, _ = ext.agy_stream_turn('/plan 调优性能', self.tmp, 'gemini-4-neon-xhigh', 60)
        self.assertEqual((rc0, to0), (0, False))
        p_idx = captured['argv'].index('-p')
        self.assertTrue(captured['argv'][p_idx + 1].startswith('任务：\n/plan'))
        self.assertNotIn('--disable-slash-commands', captured['argv'])

        # 2. 真死锁看门狗：stdout、transcript、子进程树全静止超 stall_timeout 立即掐断（不等 6 小时硬上限）
        agy_bin = self.tmp / 'agy_watchdog'
        os.environ['COMPANY_AGY'] = str(agy_bin)
        agy_bin.write_text(
            '#!/usr/bin/python3\nimport sys, time\n'
            'sys.stdout.write("{\\"event\\":\\"init\\"}\\n")\n'
            'sys.stdout.flush()\n'
            'time.sleep(6)\n',
            encoding='utf-8',
        )
        agy_bin.chmod(0o755)
        t0 = time.monotonic()
        rc_stall, to_stall, _ = ext.agy_stream_turn('hi', self.tmp, 'gemini-4-neon-xhigh', 30, sid=SID_A, stall_timeout=0.35)
        self.assertEqual((rc_stall, to_stall), (124, True))
        self.assertLess(time.monotonic() - t0, 2.5)

        # 3. stdout 沉默但 transcript.jsonl 持续推进：看门狗认定在干活，绝不误杀
        tpath = paths.agy_transcript_file(SID_A)
        tpath.parent.mkdir(parents=True, exist_ok=True)
        agy_bin.write_text(
            '#!/usr/bin/python3\nimport pathlib, sys, time\n'
            'tp = pathlib.Path(%r)\n'
            'for i in range(5):\n'
            '    time.sleep(0.18)\n'
            '    tp.write_text(f"step {i}\\n", encoding="utf-8")\n'
            'sys.stdout.write("{\\"event\\":\\"result\\",\\"result\\":{\\"status\\":\\"SUCCESS\\",\\"response\\":\\"OK\\"}}\\n")\n'
            'sys.stdout.flush()\n' % str(tpath),
            encoding='utf-8',
        )
        agy_bin.chmod(0o755)
        rc_act, to_act, _ = ext.agy_stream_turn('hi', self.tmp, 'gemini-4-neon-xhigh', 30, sid=SID_A, stall_timeout=0.45)
        self.assertEqual((rc_act, to_act), (0, False))

    def test_02_poisoned_session_auto_recovery(self):
        for poison_err in ('Failed to rebuild agent: missing step', 'Error: Corrupted thought signature in history'):
            self._to_agy('app', sid=SID_A)
            calls = []

            def fake_turn(prompt, cwd, model, timeout, sid=None, on_line=None):
                calls.append(sid)
                if sid == SID_A:
                    return 1, False, poison_err
                if on_line:
                    on_line(json.dumps({'event': 'init', 'conversation_id': SID_B}))
                    on_line(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': '已自动换新会话接续'}}))
                return 0, False, ''

            mail.enqueue('app', '继续推进架构任务', sender='老板', now=100.0)
            with mock.patch.object(ext, 'agy_stream_turn', side_effect=fake_turn):
                self.assertEqual(agyrun.run_loop('app', now=105.0), 0)
            self.assertEqual(calls, [SID_A, None])
            p_after = roster.by_id(roster.load(), 'app')
            self.assertEqual(p_after['sid'], SID_B)
            self.assertIn(SID_A, p_after.get('old_sids') or [])
            self.assertEqual(agyrun.read_state('app').get('failures'), 0)

    def test_03_report_settlement_immunity_and_fallback_leader_mail(self):
        self._to_agy('app', sid=SID_A)
        self._to_agy('app-ios', sid=SID_B)

        def turn_writes_report_then_times_out(prompt, cwd, model, timeout, sid=None, on_line=None):
            rpath = posts.new_report_path('app-ios')
            rpath.write_text('等验收\n全部 6 个包编译零错误通过。\n', encoding='utf-8')
            return 3, True, 'print timeout exceeded'

        mail.enqueue('app-ios', '执行全量构建并交汇报', sender='App 开发部 · leader', sender_id='app', now=200.0)
        with mock.patch.object(ext, 'agy_stream_turn', side_effect=turn_writes_report_then_times_out):
            self.assertEqual(agyrun.run_loop('app-ios', now=205.0), 0)

        st = agyrun.read_state('app-ios')
        self.assertEqual((st.get('failures'), st.get('paused')), (0, False))
        self.assertEqual(len(list((paths.mail_dir('app-ios') / 'done').glob('*.json'))), 1)
        self.assertEqual(len(list((paths.mail_dir('app-ios') / 'failed').glob('*.json'))), 0)
        leader_mails = [m['text'] for _, m in mail.pending_mails('app')]
        self.assertEqual(len(leader_mails), 1)
        self.assertIn('【系统代补汇报通知】', leader_mails[0])
        self.assertIn('全部 6 个包编译零错误通过', leader_mails[0])

    def test_04_auto_breakpoint_continuation_once_and_pause_escalation(self):
        self._to_agy('app', sid=SID_A)
        self._to_agy('app-ios', sid=SID_B)

        with mock.patch.object(ext, 'agy_stream_turn', return_value=(3, True, 'print timeout')):
            mail.enqueue('app-ios', '分 8 批审查产物', sender='App 开发部 · leader', sender_id='app', now=300.0)
            self.assertEqual(agyrun.run_loop('app-ios', now=305.0), 0)
            st1 = agyrun.read_state('app-ios')
            self.assertEqual((st1.get('failures'), st1.get('paused')), (1, False))
            queued = mail.pending_mails('app-ios')
            self.assertEqual(len(queued), 1)
            self.assertTrue(queued[0][1].get('auto_resumed'))
            self.assertIn('【系统断点续跑】', queued[0][1]['text'])
            self.assertEqual(mail.pending_mails('app'), [])

            # 15 秒后续跑轮再次超时：不再套娃续跑第 2 次，转入 paused=True 并向 leader 发告警信（且去重只发 1 封）
            self.assertEqual(agyrun.run_loop('app-ios', now=325.0), 0)
            st2 = agyrun.read_state('app-ios')
            self.assertEqual((st2.get('failures'), st2.get('paused')), (2, True))
            self.assertEqual(mail.pending_mails('app-ios'), [])
            alerts = [m['text'] for _, m in mail.pending_mails('app')]
            self.assertEqual(len(alerts), 1)
            self.assertIn('【系统故障上报】', alerts[0])
            self.assertIn('superclaude 重连 app-ios', alerts[0])

    def test_05_is_busy_shared_lock_and_per_mail_started_at_refresh(self):
        self._to_agy('app-ios', sid=SID_B)
        self.assertFalse(agyrun.is_busy('app-ios'))
        lp = agyrun._lock_path('app-ios')
        lp.parent.mkdir(parents=True, exist_ok=True)
        with open(str(lp), 'a') as f1, open(str(lp), 'r') as r1, open(str(lp), 'r') as r2:
            # 两个共享读锁并发互不阻塞，且均不误报 is_busy
            fcntl.flock(r1, fcntl.LOCK_SH | fcntl.LOCK_NB)
            fcntl.flock(r2, fcntl.LOCK_SH | fcntl.LOCK_NB)
            self.assertFalse(agyrun.is_busy('app-ios'))
            fcntl.flock(r1, fcntl.LOCK_UN)
            fcntl.flock(r2, fcntl.LOCK_UN)
            # 独占写锁持有期间 is_busy 准确返回 True
            fcntl.flock(f1, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertTrue(agyrun.is_busy('app-ios'))

        # 连跑两封到期信时每封单独刷新 started_at
        seen_started = []
        clock_vals = iter([1000.0, 1000.0, 1000.0, 2500.0, 2500.0, 2505.0, 2505.0])

        def turn_check_started(prompt, cwd, model, timeout, sid=None, on_line=None):
            seen_started.append(agyrun.read_state('app-ios').get('started_at'))
            if on_line:
                on_line(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'ok'}}))
            return 0, False, ''

        mail.enqueue('app-ios', '第一封信', sender='老板', now=900.0)
        mail.enqueue('app-ios', '第二封信', sender='老板', now=910.0)
        with mock.patch.object(ext, 'agy_stream_turn', side_effect=turn_check_started), \
                mock.patch.object(agyrun.time, 'time', side_effect=lambda: next(clock_vals, 2510.0)):
            self.assertEqual(agyrun.run_loop('app-ios'), 0)
        self.assertEqual(seen_started, [1000.0, 2500.0])

    def test_06_live_phase_and_superclaude_note_cli(self):
        sc = _load_cli()
        p = self._to_agy('app-ios', sid=SID_B)
        lp = agyrun._lock_path('app-ios')
        lp.parent.mkdir(parents=True, exist_ok=True)
        with open(str(lp), 'a') as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            agyrun.update_state('app-ios', holder='run', turn_kind='mail', started_at=1000.0, live_phase='', note='')
            with mock.patch.object(agyrun.time, 'time', return_value=1020.0):
                self.assertEqual(agyrun.status_of(p, None), ('busy', '在忙'))
            agyrun.update_state('app-ios', live_phase='跑命令')
            with mock.patch.object(agyrun.time, 'time', return_value=1250.0):
                self.assertEqual(agyrun.status_of(p, None), ('busy', '在忙·跑命令 4m'))
            with mock.patch.object(agyrun.time, 'time', return_value=1260.0):
                self.assertEqual(sc.main(['note', 'app-ios', '审图批次 7/8']), 0)
                # 主动 note 优先于自动 live_phase
                self.assertEqual(agyrun.status_of(p, None), ('busy', '在忙·审图批次 7/8 4m'))

    def test_07_idle_open_15min_auto_hibernate_without_pending_mail(self):
        self._to_agy('app-ios', sid=SID_B)
        now = 20000.0
        tpath = paths.agy_transcript_file(SID_B)
        tpath.parent.mkdir(parents=True, exist_ok=True)
        tpath.write_text(json.dumps({'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': 'done'}) + '\n', encoding='utf-8')
        os.utime(str(tpath), (now - 1000.0, now - 1000.0))

        open_pid, agy_pid = 77101, 77102
        agyrun.write_state('app-ios', {
            'holder': 'open', 'pid': open_pid, 'started_at': now - 1000.0,
            'zellij_session': 'SuperCompany', 'auto_release_pid': 0,
        })
        procs = [
            (open_pid, 70000, '/usr/bin/python3 /repo/bin/superclaude agy-open app-ios --wait'),
            (agy_pid, open_pid, '/bin/agy --mode auto --conversation %s' % SID_B),
        ]
        tabs = [('zongkong', True, 0), ('app-ios', False, 1)]
        with mock.patch.object(ext, 'tabs_in_session', return_value=tabs), \
                mock.patch.object(ext, 'proc_table', return_value=procs), \
                mock.patch.object(ext, 'terminate_pid', return_value=True) as term:
            acts = mail.deliver_tick(now=now)
        self.assertIn(('agy-hibernate-open', 'app-ios'), acts)
        term.assert_called_once_with(agy_pid)
        self.assertEqual(agyrun.read_state('app-ios').get('auto_release_reason'), 'hibernate')

    def test_08_cockpit_fuzzy_jump_palette_card_ban_and_hot_reload_flag(self):
        doc = roster.load()
        c_txt = card.agy_card(doc, roster.by_id(doc, 'app'))
        self.assertIn('严禁在轮转内起常驻循环盯梢脚本', c_txt)
        self.assertIn('superclaude note', c_txt)

        # 1. 总裁驾驶舱同时展示异常关注与最新动态时间线
        self._to_agy('app-ios', sid=SID_B)
        agyrun.update_state('app-ios', paused=True, failures=2, last_state='error', last_error='出错（退出码 1）')
        rdir = paths.reports_dir('app')
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / '20261217-220000.md').write_text('做完了\n主线回归全部通过。\n', encoding='utf-8')
        with mock.patch.object(pane.status, 'outside_waiting', return_value=0):
            lines, _, _ = pane.plan_outside()
        joined = '\n'.join(lines)
        self.assertIn('🔴 异常关注', joined)
        self.assertIn('连续失败，等人看', joined)
        self.assertIn('🕒 最新动态', joined)
        self.assertIn('主线回归全部通过', joined)

        # 2. TUI d 键直达驾驶舱 + / 模糊秒跳搜索框
        st = tui.State(me='zongkong', size=(36, 40))
        tui.refresh(st)
        self.assertEqual(tui.parse_input(b'd'), [('key', 'cockpit')])
        self.assertEqual(tui.on_event(st, ('key', 'cockpit')), [('goto', layout.OUTSIDE)])

        self.assertEqual(tui.parse_input(b'/'), [('key', 'jump')])
        self.assertEqual(tui.on_event(st, ('key', 'jump')), [])
        self.assertEqual(st.jump_query, '')
        for ev in tui.parse_input(b'ios', jump_mode=True):
            tui.on_event(st, ev)
        self.assertEqual(st.jump_query, 'ios')
        self.assertIn('跳转: ios → iOS', tui.bottom_notice(st))
        self.assertEqual(tui.on_event(st, ('key', 'enter')), [('goto', 'app-ios')])
        self.assertIsNone(st.jump_query)

        # 3. 热重载检测函数识别文件时间戳推进并遵守禁用开关
        cur_mt = paths.code_mtime(force=True)
        os.environ.pop('COMPANY_NO_HOT_RELOAD', None)
        self.assertTrue(paths.code_updated(cur_mt - 1))
        self.assertFalse(paths.code_updated(cur_mt))
        os.environ['COMPANY_NO_HOT_RELOAD'] = '1'
        self.addCleanup(os.environ.pop, 'COMPANY_NO_HOT_RELOAD', None)
        self.assertFalse(paths.code_updated(cur_mt - 1))

    def test_09_cross_review_regressions(self):
        # 1. cached_json 遇到瞬时 OSError 不写毒缓存，恢复后同 mtime 立即读出真值
        jf = self.tmp / 'transient.json'
        jf.write_text('{"ok": 1}', encoding='utf-8')
        orig_rt = type(jf).read_text
        boom = [True]

        def flaky_rt(p, *a, **kw):
            if p == jf and boom[0]:
                boom[0] = False
                raise OSError('transient EMFILE')
            return orig_rt(p, *a, **kw)

        with mock.patch.object(type(jf), 'read_text', flaky_rt):
            self.assertIsNone(paths.cached_json(jf))
            self.assertEqual(paths.cached_json(jf), {'ok': 1})

        # 2. 真实 Agy stream-json step_update（action oneof / step_type / tool_calls）阶段识别
        self.assertEqual(agyrun._infer_phase({'step_index': 2, 'view_file': {'path': 'a.py'}}), '读代码')
        self.assertEqual(agyrun._infer_phase({'step_index': 3, 'run_command': {'cmd': 'pytest'}}), '跑命令')
        self.assertEqual(agyrun._infer_phase({'step_index': 4, 'edit_file': {'path': 'a.py'}}), '改文件')
        self.assertEqual(agyrun._infer_phase({'step_type': 'searching_web', 'state': 'ACTIVE'}), '查资料')
        self.assertEqual(agyrun._infer_phase({'tool_calls': [{'name': 'invoke_subagent'}]}), '派子代理')
        self.assertEqual(agyrun._infer_phase({'step_type': 'agent_response', 'text_delta': 'OK'}), '')

        # 3. 显式传入不存在的岗位编号时 set_note 直接报错，绝不误写到当前调用者头上
        self._to_agy('app-ios', sid=SID_B)
        os.environ['ANTIGRAVITY_CONVERSATION_ID'] = SID_B
        self.addCleanup(os.environ.pop, 'ANTIGRAVITY_CONVERSATION_ID', None)
        rc_bad, _ = agyrun.set_note('no-such-post', '测试进度')
        self.assertEqual(rc_bad, 1)
        self.assertFalse(agyrun.read_state('app-ios').get('note'))

        # 4. 上级还在 Claude 时 notify_pause 不提前消耗 pause_alerted；上级切到 Agy 后可正常补报
        roster.update(lambda d: roster.by_id(d, 'app').update(engine='Claude'))
        agyrun.update_state('app-ios', paused=True, failures=2, pause_alerted=False, last_error='运行超时')
        p_staff = roster.by_id(roster.load(), 'app-ios')
        agyrun.notify_pause(p_staff, '运行超时', 500.0)
        self.assertFalse(agyrun.read_state('app-ios').get('pause_alerted'))
        self._to_agy('app', sid=SID_A)
        agyrun.notify_pause(p_staff, '运行超时', 510.0)
        self.assertTrue(agyrun.read_state('app-ios').get('pause_alerted'))
        self.assertEqual(len(mail.pending_mails('app')), 1)

        # 5. handover 信超时也享受 1 次同类型断点续跑，不会在未写清单时提前跳进对账
        self._to_agy('food', sid=SID_C)
        agyrun.update_state('food', paused=False, failures=0, handover_stage='wait_turn', handover_id='h1218', handover_at=600.0)
        mail.enqueue('food', '【引擎接替交接】请先写接手清单', sender='系统交接', kind='handover', now=600.0)
        with mock.patch.object(ext, 'agy_stream_turn', return_value=(3, True, 'timeout')):
            self.assertEqual(agyrun.run_loop('food', now=605.0), 0)
        rem = mail.pending_mails('food')
        self.assertEqual(len(rem), 1)
        self.assertEqual((rem[0][1].get('kind'), rem[0][1].get('auto_resumed')), ('handover', True))
        self.assertEqual(agyrun.read_state('food').get('handover_stage'), 'wait_turn')
