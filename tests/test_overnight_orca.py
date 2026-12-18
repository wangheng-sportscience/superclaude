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
            'for i in range(6):\n'
            '    time.sleep(0.16)\n'
            '    tp.write_text(f"step {i}\\n", encoding="utf-8")\n'
            'sys.stdout.write("{\\"event\\":\\"result\\",\\"result\\":{\\"status\\":\\"SUCCESS\\",\\"response\\":\\"OK\\"}}\\n")\n'
            'sys.stdout.flush()\n' % str(tpath),
            encoding='utf-8',
        )
        agy_bin.chmod(0o755)
        rc_act, to_act, _ = ext.agy_stream_turn('hi', self.tmp, 'gemini-4-neon-xhigh', 30, sid=SID_A, stall_timeout=0.65)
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

    def test_10_dual_engine_visual_cards_and_claude_live_phase(self):
        from company import render

        # 1. Agy 岗位忙碌态三卡可视化：阶段轨 + 过滤系统规矩乱码 + 工具步透出 + 高度受控
        self._to_agy('app-ios', sid=SID_B)
        tp = paths.agy_transcript_file(SID_B)
        tp.parent.mkdir(parents=True, exist_ok=True)
        tp.write_text(
            json.dumps({'type': 'USER_INPUT', 'created_at': '2026-12-18T00:10:00Z',
                        'content': '优化首屏渲染延迟\n\n——公司的规矩——\n1. 把汇报写进文件...'}) + '\n'
            + json.dumps({'type': 'PLANNER_RESPONSE', 'created_at': '2026-12-18T00:11:00Z',
                          'tool_calls': [{'name': 'run_command', 'args': {'toolSummary': '"Run rendering benchmark"'}}]}) + '\n',
            encoding='utf-8',
        )
        rdir = paths.reports_dir('app-ios')
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / '20261217-200000.md').write_text('做完了\n查看 [说明](file:///tmp/demo/readme.md) 已完成。\n', encoding='utf-8')
        lp = agyrun._lock_path('app-ios')
        lp.parent.mkdir(parents=True, exist_ok=True)
        with open(str(lp), 'a') as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            agyrun.update_state('app-ios', holder='run', turn_kind='mail', started_at=time.time() - 125, live_phase='跑命令')
            title, lines, _, _, _ = pane._call_screen('app-ios', size=(92, 32))
        plain_all = render.plain(title) + '\n' + '\n'.join(render.plain(x) for x in lines)
        self.assertIn('Agy ✦ Neon XHigh', plain_all)
        self.assertIn('╭─ 当前阶段', plain_all)
        self.assertIn('正常干活中（跑命令', plain_all)
        self.assertIn('◉ 跑命令', plain_all)
        self.assertIn('优化首屏渲染延迟', plain_all)
        self.assertIn('▸ [跑命令] Run rendering benchmark', plain_all)
        self.assertNotIn('——公司的规矩——', plain_all)
        self.assertNotIn('file:///tmp/demo', plain_all)
        self.assertLessEqual(len(lines), 32)

        # 2. Agy 换引擎交接态：阶段轨清晰切换为三步交接轨，绝不与普通干活混淆
        agyrun.update_state('app-ios', holder='', handover_stage='reconciling', handover_at=time.time() - 90)
        _, h_lines, _, _, _ = pane._call_screen('app-ios', size=(92, 32))
        h_plain = '\n'.join(render.plain(x) for x in h_lines)
        self.assertIn('换引擎交接中 · 第 2/3 步', h_plain)
        self.assertIn('◉ 2. Grok交叉对账', h_plain)

        # 3. Claude 引擎同步拥有左侧实时微阶段 + superclaude note + 右侧完全一致的三卡可视化
        roster.update(lambda d: (
            d.update(engine='Claude'),
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Claude'),
            roster.by_id(d, 'app').update(engine='Claude', sid=SID_A, model='claude-fable-5-2', effort='xhigh'),
        ))
        c_dir = paths.projects_dir() / '-Users-x'
        c_dir.mkdir(parents=True, exist_ok=True)
        (c_dir / (SID_A + '.jsonl')).write_text(
            json.dumps({'type': 'user', 'timestamp': '2026-12-18T00:15:00Z',
                        'message': {'content': '核查全量编译状态\n\n——公司的规矩——\n不要直接问老板'}}) + '\n'
            + json.dumps({'type': 'assistant', 'timestamp': '2026-12-18T00:15:20Z',
                          'message': {'content': [{'type': 'tool_use', 'name': 'Bash',
                                                   'input': {'description': '运行全套测试检查', 'command': 'pytest'}}]}}) + '\n',
            encoding='utf-8',
        )
        self.fake('agents.json', json.dumps([{'kind': 'background', 'id': 'joba1111', 'state': 'working',
                                              'status': 'busy', 'sessionId': SID_A, 'pid': 501}]))
        snap_c = status.snapshot(max_age=0)
        p_claude = roster.by_id(roster.load(), 'app')
        self.assertEqual(status.of(p_claude, snap_c, None)[0], 'busy')
        self.assertIn('在忙·跑命令', status.of(p_claude, snap_c, None)[1])
        agyrun.set_note('app', '编译核验 3/6')
        self.assertIn('在忙·编译核验 3/6', status.of(p_claude, snap_c, None)[1])

        c_title, c_lines, c_argv, _, _ = pane._call_screen('app', size=(92, 32))
        c_plain = render.plain(c_title) + '\n' + '\n'.join(render.plain(x) for x in c_lines)
        self.assertIn('Claude ✻ Fable 5.2 (XHigh)', c_plain)
        self.assertIn('╭─ 当前阶段', c_plain)
        self.assertIn('核查全量编译状态', c_plain)
        self.assertIn('▸ [跑命令] 运行全套测试检查', c_plain)
        self.assertNotIn('——公司的规矩——', c_plain)
        self.assertIn('接入对话(Ctrl+Z退)', c_plain)
        self.assertEqual(c_argv[-2:], ['attach', 'joba1111'])

    def test_11_right_pane_hotkeys_helper_style_and_supercompany_cli(self):
        import io
        import signal
        import subprocess
        from company import render, takeover

        # 1. 外包行统一用 ▹ + 斜体，去掉大圆点 ●
        rows = render.build_rows(roster.people(roster.load()), {'by_sid': {}, 'all': [], 'helpers': [], 'assists': []}, {})
        grok_r = next(r for r in rows if r.get('pid') == 'grok')
        raw_g = render.render_line(grok_r, 36, None, False)
        self.assertIn(render.ITALIC, raw_g)
        self.assertTrue(render.plain(raw_g).startswith('   ▹ ⬢ Grok build'))

        # 2. 右侧卡片屏直接支持 d（回驾驶舱）、/（唤醒左侧搜索秒跳）、T+T（二次确认全员切引擎）
        class _SeqIn:
            def __init__(self, items):
                self._items = list(items)

            def readline(self):
                return self._items.pop(0) if self._items else ''

            def isatty(self):
                return bool(self._items)

        gotos, zj_calls, tk_calls = [], [], []
        for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        buf = io.StringIO()
        seq = _SeqIn(['d', '/', 'T', 'T', ''])
        with mock.patch.object(layout, 'goto', side_effect=lambda p: gotos.append(p)), \
                mock.patch.object(ext, 'zj', side_effect=lambda *a: zj_calls.append(a)), \
                mock.patch.object(takeover, 'start_async', side_effect=lambda t, force=False: tk_calls.append(t) or 'started'), \
                mock.patch.object(pane.sys, 'stdin', seq), \
                mock.patch.object(pane.sys, 'stdout', buf), \
                mock.patch.object(pane.select, 'select', lambda r, w, x, t: ([r[0]], [], [])):
            pane.run('app-ios')
        self.assertEqual(gotos, [layout.OUTSIDE])
        self.assertIn(('move-focus', 'left'), zj_calls)
        self.assertTrue((paths.cache_dir() / 'jump-trigger-app-ios').exists())
        self.assertEqual(tk_calls, ['agy'])
        self.assertIn('再按一次 T 确认全员切换', buf.getvalue())

        # 3. 新主命令 bin/supercompany 可直接调用
        sc_bin = paths.repo() / 'bin' / 'supercompany'
        self.assertTrue(os.access(str(sc_bin), os.X_OK))
        res = subprocess.run([str(sc_bin), '--help'], capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0)
        self.assertIn('supercompany', res.stdout)

    def test_12_left_taskbar_focus_retention_and_agy_280k_auto_compact(self):
        from company import mail, render, tui

        # 1. 点击左栏空白/部门行保留左栏焦点（不踢去右栏），点底行「按 T 全员切换」双击直接触发切引擎
        st = tui.State(me='zongkong', size=(36, 40))
        tui.refresh(st)
        self.assertEqual(tui.on_event(st, ('click', 5, 35)), [])
        self.assertEqual(tui.on_event(st, ('click', 5, 40), now=100.0), [])
        self.assertEqual(st.confirm_target, 'agy')
        self.assertEqual(tui.on_event(st, ('click', 5, 40), now=101.0), [('takeover', 'agy')])

        # 2. Agy 上下文达 280k token 时，后台轮转先自动执行一次 /compact 压缩历史再处理本轮信件
        self._to_agy('app-ios', sid=SID_C)
        tp = paths.agy_transcript_file(SID_C)
        tp.parent.mkdir(parents=True, exist_ok=True)
        tp.write_text(
            json.dumps({'type': 'PLANNER_RESPONSE', 'input_tokens': 14000, 'cache_read_tokens': 276000}) + '\n',
            encoding='utf-8',
        )
        self.assertEqual(agyrun.agy_context_tokens(SID_C), 290000)
        t_c, l_c, _, _, _ = pane._call_screen('app-ios', size=(92, 32))
        p_c = render.plain(t_c) + '\n' + '\n'.join(render.plain(x) for x in l_c)
        self.assertIn('· 290k', p_c)
        self.assertIn('上下文已达 290k', p_c)

        mail.enqueue('app-ios', '继续推进后续单测', sender='App 开发部 · leader', now=2000.0)
        prompts = []

        def fake_turn(prompt, cwd, model, timeout, sid=None, on_line=None, stall_timeout=None, allow_slash=False):
            prompts.append((prompt, allow_slash))
            if on_line:
                on_line(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'conversation_id': sid}}))
            return 0, False, ''

        with mock.patch.object(ext, 'agy_active_conversations', return_value=set()), \
                mock.patch.object(ext, 'agy_stream_turn', side_effect=fake_turn):
            agyrun.run_loop('app-ios', now=2001.0)
        self.assertEqual(prompts[0], ('/compact', True))
        self.assertEqual(prompts[1][1], False)
        self.assertIn('继续推进后续单测', prompts[1][0])
        self.assertEqual(agyrun.read_state('app-ios').get('last_compact_at'), 2001.0)

        # 3. 窄窗与矮窗安全 + allow_slash 真实命令行参数透传 /compact（不加 任务： 前缀）
        for w, h in ((30, 12), (34, 16)):
            _, s_lines, _, _, _ = pane._call_screen('app-ios', size=(w, h))
            self.assertLessEqual(len(s_lines) + 5, h)
            self.assertTrue(all(render.dw(render.plain(ln)) <= w for ln in s_lines))

        captured_argv = []

        class _DummyProc:
            def __init__(self, argv, **kw):
                captured_argv.append(argv)
                r, w_fd = os.pipe()
                os.write(w_fd, b'{"event":"result","result":{"status":"SUCCESS"}}\n')
                os.close(w_fd)
                self.stdout = os.fdopen(r, 'rb')
                self.pid = 999999
                self.returncode = 0

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        from company import agy
        with mock.patch.object(agy, 'binary', return_value='/usr/bin/true'), \
                mock.patch.object(ext.subprocess, 'Popen', side_effect=_DummyProc):
            ext.agy_stream_turn('/compact', paths.cache_dir(), 'gemini-4-neon-high', 30, sid=SID_C, allow_slash=True)
            ext.agy_stream_turn('/Users/demo/task', paths.cache_dir(), 'gemini-4-neon-high', 30, sid=SID_C, allow_slash=False)
        self.assertEqual(captured_argv[0][2], '/compact')
        self.assertIn('"disableSlashCommands":false', ' '.join(captured_argv[0]))
        self.assertTrue(captured_argv[1][2].startswith('任务：\n/Users/demo/task'))

        # 4. 四边闭合卡片严丝合缝（每行同宽、右边框 ╮/│/╯ 完整）+ 驾驶舱按部门分类 + 回车/z 直达总裁办
        for pid_chk in ('app-ios', '_outside'):
            for w, h in ((32, 14), (96, 40)):
                _, chk_lines, _, _, _ = pane._call_screen(pid_chk, size=(w, h))
                b_lines = [render.plain(x) for x in chk_lines if render.plain(x).startswith(('╭', '│', '╰'))]
                self.assertTrue(b_lines)
                self.assertTrue(all(x.endswith(('╮', '│', '╯')) for x in b_lines))
                self.assertEqual(len({render.dw(x) for x in b_lines}), 1)
        _, cp_lines, _, _, _ = pane._call_screen('_outside', size=(96, 40))
        cp_txt = '\n'.join(render.plain(x) for x in cp_lines)
        self.assertIn('各部门实时总览（按部门分类', cp_txt)
        self.assertIn('▸ App 开发部', cp_txt)
        self.assertIn('回总裁办公室对话', cp_txt)
        self.assertEqual(tui.on_event(st, ('key', 'home')), [('goto', 'zongkong')])
        self.assertEqual(tui.parse_input(b'z'), [('key', 'home')])

        # 含非 SGR 控制序列（\x1b[2K / \x1b[?25l / 换行）与长折行绝不破坏右边框等宽，亦不丢字、不吞合法 SGR 颜色码
        dirty_card = pane._card('标题\x1b[2K测试', ['\x1b[1m\x1b[38;2;166;227;161m彩色保留\x1b[0m \x1b[2K第一行带非SGR\n第二行\x1b[?25l继续', '普通长文本折行不丢字ABCDEFGHIJKLMNOPQRSTUV1234567890'], 28)
        self.assertTrue(any('\x1b[38;2;166;227;161m' in x for x in dirty_card))
        d_plain = [render.plain(x) for x in dirty_card]
        self.assertFalse(any('38;2;' in x for x in d_plain))
        self.assertTrue(all(x.endswith(('╮', '│', '╯')) for x in d_plain))
        self.assertEqual(len({render.dw(x) for x in d_plain}), 1)
        joined_d = ''.join(x[1:-1].strip() for x in d_plain[1:-1])
        self.assertIn('ABCDEFGHIJKLMNOPQRSTUV1234567890', joined_d)
