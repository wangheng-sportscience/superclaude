"""交接体验与省费单测：Grok 优先只读对账（失败重试+回退 DeepSeek）、5 分钟短压信、业务轮不误标交接、交接中只看进度不堵后台。"""
import fcntl
import json
import os
from unittest import mock

from company import agyrun, assist, ext, mail, pane, paths, roster
from tests.helpers import Case

AGY_SID = '5b140000-2222-4333-8444-000000000f01'


class TestHandoverUX(Case):
    def setUp(self):
        super().setUp()
        self.mem = self.tmp / 'memory'
        self.mem.mkdir(parents=True, exist_ok=True)
        (self.mem / 'MEMORY.md').write_text('# 核心记忆\n', encoding='utf-8')
        self.addCleanup(self._restore, {'COMPANY_MEMORY': os.environ.get('COMPANY_MEMORY')})
        os.environ['COMPANY_MEMORY'] = str(self.mem)
        self.fake('agents.json', '[]')
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        paths.usage_file().write_text('{}', encoding='utf-8')
        roster.load()

    def _prepare_reconciling(self, pid='food', hid='hidgrok00001', at=None):
        import time as _time
        base = float(at) if at is not None else _time.time()
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == '数据专项组').update(engine='Agy'),
            roster.by_id(d, pid).update(engine='Agy', sid=AGY_SID),
        ))
        sdir = paths.agy_state_dir(pid)
        sdir.mkdir(parents=True, exist_ok=True)
        agyrun.checklist_file(pid).write_text('# 接手清单\n- 热量口径核对\n', encoding='utf-8')
        agyrun.reconcile_task_file(pid, hid).write_text('# 换引擎交接清单对账\n核对正文\n', encoding='utf-8')
        agyrun.update_state(pid, handover_stage='reconciling', handover_id=hid,
                            handover_at=base, reconcile_started_at=base + 10.0)
        return hid

    def test_reconcile_prefers_grok_readonly_and_keeps_stderr_out_of_body(self):
        hid = self._prepare_reconciling(at=1000.0)
        self.fake('grok_stdout', '【漏掉的】\n1. 漏记酸奶糖分上限 8.5g。\n')
        self.fake('grok_stderr', 'warning: macOS sandbox notice\nHooks loaded with 11 errors.\n')
        with mock.patch.object(assist, 'run') as ds_spy:
            rc = agyrun.reconcile_main('food', hid)
        self.assertEqual(rc, 0)
        self.assertEqual(ds_spy.call_count, 0)

        calls = [json.loads(line) for line in (self.fakedir / 'grok-calls.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual(len(calls), 1)
        argv = calls[0]['argv']
        self.assertIn('--sandbox', argv)
        self.assertEqual(argv[argv.index('--sandbox') + 1], 'read-only')
        self.assertIn('--prompt-file', argv)
        self.assertIn('--output-format', argv)
        self.assertEqual(argv[argv.index('--output-format') + 1], 'plain')
        self.assertNotIn('--tools', argv)
        self.assertNotIn('--add-dir', argv)
        self.assertEqual(calls[0]['memory'], '0')

        marker = json.loads(agyrun.reconcile_done_file('food').read_text(encoding='utf-8'))
        self.assertEqual(marker['rc'], 0)
        self.assertEqual(marker['reviewer'], 'grok')
        self.assertEqual(agyrun.advance_handover('food', now=1050.0), '')
        pending = [m for _, m in mail.pending_mails('food')]
        self.assertEqual(len(pending), 1)
        self.assertIn('Grok 拿你的清单和整段旧对话对过', pending[0]['text'])
        self.assertIn('酸奶糖分上限 8.5g', pending[0]['text'])
        self.assertNotIn('Hooks loaded with 11 errors', pending[0]['text'])

    def test_reconcile_retries_grok_then_falls_back_to_deepseek(self):
        hid = self._prepare_reconciling(at=1000.0)
        attempts = []

        def grok_fail_once_then_ok(task_file, cwd, out_file, timeout):
            attempts.append(1)
            if len(attempts) == 1:
                out_file.write_text('ok', encoding='utf-8')   # 过短输出视为无效
                return 0, False, ''
            out_file.write_text('核对完成：未发现遗漏或错误，全部一致。\n', encoding='utf-8')
            return 0, False, ''

        with mock.patch.object(ext, 'run_reconcile_grok', side_effect=grok_fail_once_then_ok), \
                mock.patch.object(assist, 'run') as ds_spy:
            self.assertEqual(agyrun.reconcile_main('food', hid), 0)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(ds_spy.call_count, 0)
        marker = json.loads(agyrun.reconcile_done_file('food').read_text(encoding='utf-8'))
        self.assertEqual(marker['reviewer'], 'grok')
        self.assertEqual(marker['grok_err'], '')

        # 确认 RECONCILE_TIMEOUT 严格大于 2×Grok + DeepSeek 最坏耗时
        worst = agyrun.RECONCILE_GROK_RETRIES * agyrun.RECONCILE_GROK_TIMEOUT + agyrun.RECONCILE_DS_TIMEOUT_MIN * 60
        self.assertGreater(agyrun.RECONCILE_TIMEOUT, worst)

        # Grok 两次都报「【没成】」时 grok_err 明确写「报没成」并自动回退 DeepSeek
        hid_fail = self._prepare_reconciling(hid='hidgrok00003', at=1000.0)
        self.fake('grok_rc', '0')
        self.fake('grok_stdout', '【没成】只读沙箱无法访问外部路径，长度足够二十字节。\n')
        self.fake('deepseek_stdout', 'DeepSeek 兜底对账：全部吻合，未发现遗漏。\n')
        self.assertEqual(agyrun.reconcile_main('food', hid_fail), 0)
        m_fail = json.loads(agyrun.reconcile_done_file('food').read_text(encoding='utf-8'))
        self.assertEqual(m_fail['reviewer'], 'deepseek')
        self.assertIn('报没成', m_fail['grok_err'])
        self.unfake('grok_rc')
        self.unfake('grok_stdout')
        (self.fakedir / 'grok-calls.jsonl').unlink(missing_ok=True)

        # 两次 Grok 均失败 -> 自动回退 DeepSeek
        hid2 = self._prepare_reconciling(hid='hidgrok00002', at=1000.0)
        self.fake('grok_rc', '1')
        self.fake('grok_stderr', 'rate limited')
        self.fake('deepseek_stdout', 'DeepSeek 核对发现：漏记复工通知步骤。\n')
        self.assertEqual(agyrun.reconcile_main('food', hid2), 0)
        calls = [json.loads(line) for line in (self.fakedir / 'grok-calls.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual(len(calls), agyrun.RECONCILE_GROK_RETRIES)
        marker2 = json.loads(agyrun.reconcile_done_file('food').read_text(encoding='utf-8'))
        self.assertEqual(marker2['reviewer'], 'deepseek')
        self.assertIn('Grok 第 2 次', marker2['grok_err'])
        self.assertEqual(agyrun.advance_handover('food', now=1060.0), '')
        pending = [m for _, m in mail.pending_mails('food')]
        self.assertIn('DeepSeek（Grok 对账失败已自动回退）', pending[0]['text'])
        self.assertIn('漏记复工通知步骤', pending[0]['text'])

    def test_status_of_shows_busy_not_handover_when_running_business_mail(self):
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=AGY_SID),
        ))
        app = roster.by_id(roster.load(), 'app')
        mail.enqueue('app', '【交接对账】补漏项', sender='系统交接', kind='handover', now=1200.0)
        agyrun.update_state('app', handover_stage='', handover_id='', handover_at=1000.0,
                            holder='run', turn_kind='mail')
        lp = agyrun._lock_path('app')
        lp.parent.mkdir(parents=True, exist_ok=True)
        with open(str(lp), 'a') as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.object(agyrun.time, 'time', return_value=1540.0):
                # 正在跑业务信 -> 正常显示「在忙」，不误报成「▰▰▰ 3/3 9m」
                self.assertEqual(agyrun.status_of(app, None), ('busy', '在忙'))
            # 正在跑交接信或交接期补信 -> 正常显示迷你进度条「▰▰▰ 3/3 9m」
            for tk in ('handover', 'denied_followup', 'crash_notice'):
                agyrun.update_state('app', turn_kind=tk)
                with mock.patch.object(agyrun.time, 'time', return_value=1540.0):
                    self.assertEqual(agyrun.status_of(app, None), ('busy', '▰▰▰ 3/3 9m'))

    def test_open_interactive_watches_handover_without_holding_lock_and_ctrl_c_exits_cleanly(self):
        self._prepare_reconciling(pid='food', hid='hidopen00001')
        # 1. 不带 --wait 直接被拒绝，提示 --force
        rc_refuse = agyrun.open_interactive('food', force=False, wait=False)
        self.assertEqual(rc_refuse, agyrun.OPEN_REFUSED)
        self.assertIn('--force', agyrun.take_open_note('food'))

        # 2. 带 --wait：在 _wait_for_handover 里按 Ctrl+C 干净返回 0，全程不占 run.lock、不写 holder='open'
        with mock.patch.object(agyrun, '_wait_for_handover', side_effect=KeyboardInterrupt), \
                mock.patch.object(ext, 'agy_interactive') as inter_spy:
            rc_int = agyrun.open_interactive('food', force=False, wait=True)
        self.assertEqual(rc_int, 0)
        self.assertEqual(inter_spy.call_count, 0)
        self.assertFalse(agyrun.is_busy('food'))
        self.assertNotEqual(agyrun.read_state('food').get('holder'), 'open')

        # 3. 交接在等待中完成后自动进入 Agy 交互界面
        def finish_handover(pid, person):
            self.assertFalse(agyrun.is_busy(pid))
            agyrun.clear_handover_state(pid)
            return 'done'

        with mock.patch.object(agyrun, '_wait_for_handover', side_effect=finish_handover), \
                mock.patch.object(ext, 'agy_interactive', return_value=0) as inter_spy:
            rc_ok = agyrun.open_interactive('food', force=False, wait=True)
        self.assertEqual(rc_ok, 0)
        self.assertEqual(inter_spy.call_count, 1)

        # 4. --force 允许在交接中直接强行进入交互界面
        self._prepare_reconciling(pid='food', hid='hidopen00002')
        with mock.patch.object(agyrun, '_wait_for_handover') as wait_spy, \
                mock.patch.object(ext, 'agy_interactive', return_value=0) as inter_spy:
            rc_force = agyrun.open_interactive('food', force=True, wait=True)
        self.assertEqual(rc_force, 0)
        self.assertEqual(wait_spy.call_count, 0)
        self.assertEqual(inter_spy.call_count, 1)

    def test_pane_plan_during_handover_mentions_watch_without_blocking(self):
        self._prepare_reconciling(pid='food', hid='hidpane00001', at=1000.0)
        food = roster.by_id(roster.load(), 'food')
        with mock.patch.object(agyrun.time, 'time', return_value=1120.0):
            lines, argv, up = pane.plan(food, {'by_sid': {}, 'all': []}, None, size=(100, 40))
        self.assertEqual((argv, up), (ext.argv_agy_open('food', wait=True), False))
        joined = '\n'.join(lines)
        self.assertIn('不会打断后台对账', joined)
        self.assertIn('Ctrl+C', joined)
        self.assertNotIn('交接中 ', joined)

    def test_stop_idle_old_claude_sessions_cleans_ghosts_without_touching_active_or_busy(self):
        old_idle = '00000000-0000-4000-8000-000000000001'
        old_busy = '00000000-0000-4000-8000-000000000002'
        old_attached = '00000000-0000-4000-8000-000000000003'
        old_working = '00000000-0000-4000-8000-000000000004'
        cur_sid = '00000000-0000-4000-8000-000000000099'
        person = {'id': 'app-99', 'name': '样式优化', 'sid': cur_sid,
                  'old_sids': [old_idle, old_busy, old_attached, old_working, cur_sid]}
        by_sid = {
            old_idle: {'alive': True, 'kind': 'background', 'job': 'j_idle', 'busy': False, 'waiting': False, 'state': 'done', 'name': '旧UI'},
            old_busy: {'alive': True, 'kind': 'background', 'job': 'j_busy', 'busy': True, 'waiting': False, 'state': 'working', 'name': '旧UI2'},
            old_attached: {'alive': True, 'kind': 'background', 'job': 'j_att', 'busy': False, 'waiting': False, 'state': 'done', 'name': '旧UI3'},
            old_working: {'alive': True, 'kind': 'background', 'job': 'j_work', 'busy': False, 'waiting': False, 'state': 'working', 'name': '旧UI4'},
            cur_sid: {'alive': True, 'kind': 'background', 'job': 'j_cur', 'busy': False, 'waiting': False, 'state': 'done', 'name': '现UI'},
        }

        def fake_attached(job, name, sid):
            return True if job == 'j_att' else False

        with mock.patch.object(ext, 'attached', side_effect=fake_attached), \
                mock.patch.object(ext, 'stop') as stop_spy:
            stopped = agyrun.stop_idle_old_claude_sessions(person, by_sid)
        self.assertEqual(stopped, ['j_idle'])
        stop_spy.assert_called_once_with('j_idle')
