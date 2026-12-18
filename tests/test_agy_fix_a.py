"""agy-fix-a 分支回归测试：覆盖 B1、B19、C16、A4、A1+C1+C13、A11、A12、C6+C15+A7、A3+A5+C12、A2、A6、A10、C9、C8②、C14。"""
import json
import os
import time
from unittest import mock

from company import agy, agyrun, call, decide, ext, handoff, mail, pane, paths, render, roster, status, takeover
from tests.helpers import Case


class TestAgyFixA(Case):
    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, call, 'RETRY_GAP', call.RETRY_GAP)
        call.RETRY_GAP = 0
        self.mem = self.tmp / 'memory'
        self.mem.mkdir(parents=True, exist_ok=True)
        (self.mem / 'MEMORY.md').write_text('# 核心记忆\n', encoding='utf-8')
        self.addCleanup(self._restore, {'COMPANY_MEMORY': os.environ.get('COMPANY_MEMORY')})
        os.environ['COMPANY_MEMORY'] = str(self.mem)
        self.fake('agents.json', '[]')
        paths.usage_file().write_text('{}', encoding='utf-8')
        roster.load()
        hb = paths.cache_dir() / 'tui-heartbeat'
        hb.parent.mkdir(parents=True, exist_ok=True)
        hb.touch(exist_ok=True)

    def test_b1_non_dict_mail_json_never_raises_and_moves_to_failed(self):
        food_dir = paths.mail_dir('food')
        food_dir.mkdir(parents=True, exist_ok=True)
        for idx, payload in enumerate(('[]', 'null', '5')):
            (food_dir / ('000000000010%d-1-1.json' % idx)).write_text(payload, encoding='utf-8')

        # 平时模式只读探测：不抛 AttributeError，也不当成待办起进程
        self.assertFalse(mail.has_mail_work(200.0))
        self.assertFalse(mail.maybe_start(200.0))

        # 正式读信箱（pending_mails / deliver_tick）：非 dict JSON 当坏信挪进 failed/，好信照常保留
        good = mail.enqueue('food', '正常信件', sender='老板', now=150.0)
        got = mail.pending_mails('food', due_before=200.0)
        self.assertEqual([p.name for p, _ in got], [good.name])
        failed_food = sorted((food_dir / 'failed').glob('*.json'))
        self.assertEqual(len(failed_food), 3)

        # doing/ 里有非 dict JSON：_active_decision_refs 和 _reap_crashed_turns 都不抛 AttributeError，断轮收拾挪进 failed/
        roster.update(lambda d: roster.by_id(d, 'app').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000001'))
        app_doing = paths.mail_dir('app') / 'doing'
        app_doing.mkdir(parents=True, exist_ok=True)
        (app_doing / '0000000000110-1-1.json').write_text('[]', encoding='utf-8')
        self.assertEqual(len(mail._active_decision_refs('app')), 0)
        mail._reap_crashed_turns(roster.load(), 210.0)
        self.assertEqual(list(app_doing.glob('*.json')), [])
        self.assertEqual(len(list((paths.mail_dir('app') / 'failed').glob('*.json'))), 1)

    def test_b19_mail_maybe_start_ignores_future_stamp_on_clock_rollback(self):
        mail.enqueue('food', '到期信', sender='老板', now=1000.0)
        stamp = paths.cache_dir() / 'mail-at'
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.touch(exist_ok=True)
        # 时钟回拨导致 stamp 在未来：不当作刚跑过，应立即放行并把 stamp 改回当前时刻
        os.utime(str(stamp), (2000.0, 2000.0))
        with mock.patch.object(ext, 'start_detached', return_value=4242) as spawn:
            self.assertTrue(mail.maybe_start(now=1005.0))
            self.assertEqual(spawn.call_count, 1)
            self.assertAlmostEqual(stamp.stat().st_mtime, 1005.0, places=0)
            # 正常 10 秒限频窗口内仍跳过
            self.assertFalse(mail.maybe_start(now=1010.0))
            self.assertEqual(spawn.call_count, 1)

    def test_c16_reap_crashed_turns_locks_run_lock_and_rechecks_doing(self):
        import fcntl
        from pathlib import Path
        roster.update(lambda d: roster.by_id(d, 'app').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000016'))
        doing_dir = paths.mail_dir('app') / 'doing'
        m1 = mail.move_mail(mail.enqueue('app', '正常刚跑完的信', sender='老板', now=100.0), 'doing')

        # 1. 竞态：初扫 doing/ 看到信件，紧接着后台轮转正常完结把信移入 done/ 并放锁 → 拿锁后复查为空，绝不能误判崩溃
        orig_glob = Path.glob
        moved_once = [False]

        def race_glob(path_obj, pattern):
            res = list(orig_glob(path_obj, pattern))
            if path_obj == doing_dir and not moved_once[0] and res:
                moved_once[0] = True
                mail.move_mail(m1, 'done')
            return iter(res)

        with mock.patch.object(Path, 'glob', autospec=True, side_effect=race_glob):
            mail._reap_crashed_turns(roster.load(), 110.0)
        self.assertEqual(agyrun.read_state('app').get('failures', 0), 0)
        self.assertEqual(mail.pending_mails('app'), [])
        self.assertFalse((paths.cache_dir() / 'mail-failed.log').exists())

        # 2. run.lock 正被占着时：非阻塞拿不到锁，直接跳过不碰 doing/
        m2 = mail.move_mail(mail.enqueue('app', '正在跑的信', sender='老板', now=200.0), 'doing')
        lp = agyrun._lock_path('app')
        lp.parent.mkdir(parents=True, exist_ok=True)
        with open(str(lp), 'a') as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            mail._reap_crashed_turns(roster.load(), 210.0)
        self.assertTrue(m2.exists())
        self.assertEqual(agyrun.read_state('app').get('failures', 0), 0)

        # 3. 真断轮（run.lock 空闲且持锁复查 doing/ 仍有残留）：持着 run.lock 完成收拾
        locked_during_reap = []
        orig_mutate = agyrun.mutate_state

        def spy_mutate(pid, fn):
            locked_during_reap.append(agyrun.is_busy(pid))
            return orig_mutate(pid, fn)

        with mock.patch.object(agyrun, 'mutate_state', side_effect=spy_mutate):
            mail._reap_crashed_turns(roster.load(), 220.0)
        self.assertEqual(locked_during_reap, [True])
        self.assertFalse(agyrun.is_busy('app'))
        self.assertEqual(agyrun.read_state('app').get('failures'), 1)
        self.assertEqual([m['kind'] for _, m in mail.pending_mails('app')], ['crash_notice'])

    def test_a4_foreground_claude_mail_defers_instead_of_failing(self):
        food = roster.by_id(roster.load(), 'food')
        self.fake('agents.json', json.dumps([
            {'kind': 'interactive', 'state': 'idle', 'status': 'idle', 'sessionId': food['sid'], 'pid': 701},
        ]))
        res, why = call.restart_idle(food, '待送信')
        self.assertEqual(res, 'skip')
        self.assertIn('窗口开着送不进', why)
        self.assertNotIn(call.NOT_BACKGROUND, call.GIVE_UP_SKIPS)

        mail.enqueue('food', '前台窗口开着时的信', sender='老板', now=100.0)
        for t in (110.0, 180.0, 250.0, 320.0):
            mail.deliver_tick(now=t)
        self.assertEqual(list((paths.mail_dir('food') / 'failed').glob('*.json')), [])
        pending = mail.pending_mails('food')
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0][1].get('tries', 0), 0)
        self.assertEqual(pending[0][1]['due'], 320.0 + mail.SKIP_BACKOFF)
        self.assertIn('窗口开着送不进', pending[0][1].get('last_error', ''))

        # 窗口关闭后下一次到期节拍正常送达
        self.fake('agents.json', '[]')
        self.assertIn(('claude-deliver', 'food'), mail.deliver_tick(now=400.0))
        self.assertEqual(mail.pending_mails('food'), [])
        self.assertEqual(len(list((paths.mail_dir('food') / 'done').glob('*.json'))), 1)

    def _put_decision(self, item_id, pid, choice='A', ts=100.0, delivered=False):
        item = {
            'id': item_id, 'pid': pid, 'who': 'leader', 'title': '事项 ' + item_id, 'state': 'answered',
            'options': [{'key': 'A', 'label': '方案A'}, {'key': 'B', 'label': '方案B'}, {'key': 'C', 'label': '方案C'}],
            'answer': {'choice': choice, 'note': '选' + choice, 'ts': ts},
            'delivered': delivered, 'pushed': True, 'tries': 0,
        }
        ip = decide._item_path(item_id)
        ip.parent.mkdir(parents=True, exist_ok=True)
        decide._write(ip, item)
        return ip

    def test_a1_multi_ref_writes_all_delivered_before_push_and_active_refs_checks_done(self):
        sid1 = '5b140000-1111-4222-8333-0000000000a1'
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1),
        ))
        ip1 = self._put_decision('app-1', 'app', choice='A', ts=100.0)
        ip2 = self._put_decision('app-2', 'app', choice='B', ts=100.0)
        mail._queue_decision_replies(roster.load(), 300.0)
        self.assertEqual(len(mail.pending_mails('app')), 1)

        seen_during_first_push = []

        def slow_push(item, path):
            if item['id'] == 'app-1':
                # 第一个 _push 进行中：第二条必须已落盘 delivered=True，且并发 _queue_decision_replies 绝不能重复入箱
                seen_during_first_push.append(decide._read(ip2)['delivered'])
                mail._queue_decision_replies(roster.load(), 310.0)

        self.fake('agy_stream', json.dumps({'event': 'result', 'result': {
            'conversation_id': sid1, 'status': 'SUCCESS', 'response': '已照办', 'denied_actions': []}}) + '\n')
        with mock.patch.object(decide, '_push', side_effect=slow_push):
            self.assertEqual(agyrun.run_loop('app', now=305.0), 0)
        self.assertEqual(seen_during_first_push, [True])
        self.assertEqual(mail.pending_mails('app'), [])

        # 即便 done/ 里的拍板信尚未来得及落盘 delivered=True，_active_decision_refs 看 done/ 也不会把同一回话重复入箱
        decide._write(ip2, dict(decide._read(ip2), delivered=False))
        self.assertIn('app-2', mail._active_decision_refs('app'))
        mail._queue_decision_replies(roster.load(), 320.0)
        self.assertEqual(mail.pending_mails('app'), [])

    def test_c1_amended_decision_reply_replaces_unsent_mail_and_never_marks_new_answer_from_old_turn(self):
        sid1 = '5b140000-1111-4222-8333-0000000000c1'
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1),
        ))
        ip1 = self._put_decision('app-1', 'app', choice='A', ts=100.0)
        ip2 = self._put_decision('app-2', 'app', choice='B', ts=100.0)
        mail._queue_decision_replies(roster.load(), 300.0)
        pending0 = mail.pending_mails('app')
        self.assertEqual(len(pending0), 1)
        self.assertIn('他选了：A', pending0[0][1]['text'])

        # 1. 信还在信箱没送出时老板在拍板页改选 B（ts=400）：静默期内先把旧信撤掉避免送出旧选项，过静默期后入队新选项 B
        self._put_decision('app-1', 'app', choice='B', ts=400.0)
        mail._queue_decision_replies(roster.load(), 410.0)
        self.assertEqual(mail.pending_mails('app'), [])
        mail._queue_decision_replies(roster.load(), 550.0)
        pending1 = mail.pending_mails('app')
        self.assertEqual(len(pending1), 1)
        self.assertNotIn('他选了：A', pending1[0][1]['text'])
        self.assertIn('他选了：B', pending1[0][1]['text'])
        self.assertEqual(pending1[0][1].get('ref_ts'), {'app-1': 400.0, 'app-2': 100.0})

        # 2. 轮转正跑着 B（ts=400）时老板又改选 C（ts=700）：旧轮结束绝不能把 ts=700 误标已送达；app-2（ts 未变）正常标送达
        real_turn = ext.agy_stream_turn

        def turn_while_user_amends(*a, **kw):
            self.fake('agy_stream', json.dumps({'event': 'result', 'result': {
                'conversation_id': sid1, 'status': 'SUCCESS', 'response': '已处理', 'denied_actions': []}}) + '\n')
            out = real_turn(*a, **kw)
            self._put_decision('app-1', 'app', choice='C', ts=700.0)
            return out

        with mock.patch.object(decide, '_push'), mock.patch.object(ext, 'agy_stream_turn', side_effect=turn_while_user_amends):
            self.assertEqual(agyrun.run_loop('app', now=560.0), 0)
        self.assertFalse(decide._read(ip1)['delivered'])
        self.assertEqual(decide._read(ip1)['answer']['choice'], 'C')
        self.assertTrue(decide._read(ip2)['delivered'])

        # 过静默期后 C（ts=700）不被 done/ 里 ts=400 的旧信挡住，正常补新信并送达
        mail._queue_decision_replies(roster.load(), 850.0)
        pending2 = mail.pending_mails('app')
        self.assertEqual(len(pending2), 1)
        self.assertIn('他选了：C', pending2[0][1]['text'])
        self.assertNotIn('app-2', pending2[0][1]['ref'])

    def test_c13_run_loop_skips_turn_when_all_decision_refs_already_delivered(self):
        sid1 = '5b140000-1111-4222-8333-000000000c13'
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1),
        ))
        ip1 = self._put_decision('app-1', 'app', choice='A', ts=100.0)
        mail._queue_decision_replies(roster.load(), 300.0)
        self.assertEqual(len(mail.pending_mails('app')), 1)
        # leader 已提前通过 superclaude answers 取走并标了 delivered=True
        decide._write(ip1, dict(decide._read(ip1), delivered=True))
        with mock.patch.object(ext, 'agy_stream_turn') as turn:
            self.assertEqual(agyrun.run_loop('app', now=310.0), 0)
        self.assertEqual(turn.call_count, 0)
        self.assertEqual(mail.pending_mails('app'), [])
        self.assertEqual(len(list((paths.mail_dir('app') / 'done').glob('*.json'))), 1)

    def test_a11_agy_stream_turn_success_result_not_treated_as_timeout_on_slow_exit(self):
        sid1 = '5b140000-1111-4222-8333-000000000a11'
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1),
        ))
        pid_file = self.tmp / 'slow_agy.pid'
        script = (
            '#!/usr/bin/python3\n'
            'import json, os, sys, time\n'
            'if sys.argv[1:3] == ["conversations", "list"]:\n'
            '    print("Saved conversations: 0")\n'
            '    sys.exit(0)\n'
            'open(%r, "w").write(str(os.getpid()))\n'
            'sys.stdout.write(json.dumps({"event": "result", "result": {'
            '"conversation_id": %r, "status": "SUCCESS", "response": "任务已完成", "denied_actions": []}}) + "\\n")\n'
            'sys.stdout.flush()\n'
            'os.close(1)\n'
            'time.sleep(8)\n'
        ) % (str(pid_file), sid1)
        (self.tmp / 'agy').write_text(script, encoding='utf-8')
        (self.tmp / 'agy').chmod(0o755)
        self.addCleanup(setattr, ext, 'KILL_AFTER', ext.KILL_AFTER)
        ext.KILL_AFTER = 0.3

        mail.enqueue('app', '跑一轮收尾慢的活', sender='老板', now=100.0)
        self.assertEqual(agyrun.run_loop('app', now=105.0), 0)
        self.assertEqual(agyrun.read_state('app').get('failures', 0), 0)
        self.assertEqual(agyrun.read_state('app').get('last_state'), 'ok')
        self.assertEqual(len(list((paths.mail_dir('app') / 'done').glob('*.json'))), 1)
        self.assertEqual(list((paths.mail_dir('app') / 'failed').glob('*.json')), [])
        slow_pid = int(pid_file.read_text(encoding='utf-8').strip())
        with self.assertRaises(ProcessLookupError):
            os.kill(slow_pid, 0)

    def test_a12_oserror_after_moving_done_preserves_delivered_refs_and_logs_real_path(self):
        from pathlib import Path
        sid1 = '5b140000-1111-4222-8333-000000000a12'
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1),
        ))
        ip1 = self._put_decision('app-1', 'app', choice='A', ts=100.0)
        ip2 = self._put_decision('app-2', 'app', choice='B', ts=100.0)
        mail._queue_decision_replies(roster.load(), 300.0)
        self.fake('agy_stream', json.dumps({'event': 'result', 'result': {
            'conversation_id': sid1, 'status': 'SUCCESS', 'response': '完成', 'denied_actions': []}}) + '\n')

        real_update = agyrun.update_state

        def fail_success_state_write(person_id, **kw):
            if kw.get('last_state') == 'ok' and 'quota_reset' in kw:
                raise OSError(28, 'No space left on device')
            return real_update(person_id, **kw)

        with mock.patch.object(decide, '_push'), \
                mock.patch.object(agyrun, 'update_state', side_effect=fail_success_state_write):
            self.assertEqual(agyrun.run_loop('app', now=305.0), 0)

        # 1. 已送达的拍板回话绝不能在 except 里被改标失败（tries 不能被加上 MAX_TRIES）
        for ip in (ip1, ip2):
            doc_item = decide._read(ip)
            self.assertTrue(doc_item['delivered'])
            self.assertEqual(doc_item.get('tries', 0), 0)

        # 2. 失败日志与断轮提示里记的原信路径必须真实存在（已在 done/），不能记已不存在的 doing/ 路径
        log_text = (paths.cache_dir() / 'mail-failed.log').read_text(encoding='utf-8')
        self.assertNotIn('/doing/', log_text)
        logged_path = Path(log_text.strip().splitlines()[-1].split('原信：')[-1])
        self.assertTrue(logged_path.exists(), log_text)
        for _, m in mail.pending_mails('app'):
            self.assertNotIn('/doing/', m.get('text', ''))

    def test_c6_utc_parses_fractional_seconds_and_tz_and_error_text_triggers_quota_hold(self):
        base_ts = render._utc('2026-12-22T02:24:48Z')
        self.assertIsNotNone(base_ts)
        self.assertAlmostEqual(render._utc('2026-12-22T02:24:48.123Z'), base_ts + 0.123, places=3)
        self.assertAlmostEqual(render._utc('2026-12-22T02:24:48.12Z'), base_ts + 0.12, places=2)
        self.assertAlmostEqual(render._utc('2026-12-22T02:24:48.123456789Z'), base_ts + 0.123456, places=5)
        self.assertAlmostEqual(render._utc('2026-12-22T10:24:48+08:00'), base_ts, places=3)
        self.assertAlmostEqual(render._utc('2026-12-22T10:24:48.5+08:00'), base_ts + 0.5, places=3)
        for bad in (None, 123, '', 'not-a-date', '2026-12-22', '2026-12-22T02:24:48'):
            self.assertIsNone(render._utc(bad), bad)

        sid1 = '5b140000-1111-4222-8333-0000000000c6'
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1, model='gemini-4-neon-xhigh'),
        ))
        t_now = base_ts - 3600.0
        # 1. 桶已满 100% 且 reset_time 带小数秒 + 接口回 RESOURCE_EXHAUSTED → 进 quota_hold 到重置时刻
        paths.agy_usage_file().parent.mkdir(parents=True, exist_ok=True)
        paths.agy_usage_file().write_text(json.dumps({'fetched_at': t_now, 'usage': {
            'gemini': {'five_hour': {'percent': 100, 'reset': '2026-12-22T02:24:48.25Z'}}, '3p': {}}}), encoding='utf-8')
        self.fake('agy_stream', json.dumps({'event': 'result', 'result': {
            'status': 'ERROR', 'response': '', 'error': '429 RESOURCE_EXHAUSTED: Quota exceeded'}}) + '\n')
        self.fake('agy_rc', '1')
        mail.enqueue('app', '撞限流的信', sender='老板', now=t_now - 5)
        with mock.patch.object(agy, 'refresh_usage', return_value=False):
            self.assertEqual(agyrun.run_loop('app', now=t_now), 0)
        st = agyrun.read_state('app')
        self.assertEqual(st.get('last_state'), 'quota')
        self.assertEqual(st.get('failures', 0), 0)
        self.assertTrue(agyrun.quota_hold(st, t_now + 10))
        self.assertAlmostEqual(st.get('quota_reset'), base_ts + 0.25, places=2)
        self.assertEqual(list((paths.mail_dir('app') / 'failed').glob('*.json')), [])
        self.assertEqual(len(mail.pending_mails('app')), 1)

        # 2. 用量缓存完全缺失且刷新失败，但 stderr 明确报 quota exhausted → 保底退避进 quota_hold，不进 failed/
        paths.agy_usage_file().unlink()
        agyrun.update_state('app', last_state='ok', quota_reset=None)
        for f, m in mail.pending_mails('app'):
            m['due'] = t_now
            mail._atomic_json(f, m)
        self.fake('agy_stream', '')
        self.fake('agy_stderr', 'Error: quota exhausted for model gemini-4-neon-xhigh\n')
        with mock.patch.object(agy, 'refresh_usage', return_value=False):
            self.assertEqual(agyrun.run_loop('app', now=t_now + 20), 0)
        st2 = agyrun.read_state('app')
        self.assertEqual(st2.get('last_state'), 'quota')
        self.assertEqual(st2.get('failures', 0), 0)
        self.assertGreater(st2.get('quota_reset'), t_now + 20)
        self.assertEqual(list((paths.mail_dir('app') / 'failed').glob('*.json')), [])

    def test_c15_a7_both_pools_full_picks_later_reset_and_status_shows_date_beyond_today(self):
        # 1. 5h 与 Week 同时 100% 时取较晚的重置时刻
        t_now = time.mktime((2026, 12, 17, 10, 0, 0, 0, 0, -1))
        rst_today = time.mktime((2026, 12, 17, 15, 30, 0, 0, 0, -1))
        rst_future = time.mktime((2026, 12, 22, 8, 5, 0, 0, 0, -1))
        fake_lim = {'agy': {'gemini': {
            'pools': [('5h', 100), ('Week', 100)],
            'resets': {'5h': rst_today, 'Week': rst_future},
            'at': t_now,
        }}}
        with mock.patch.object(render, 'read_helper_limits', return_value=fake_lim):
            self.assertEqual(agyrun._bucket_exhausted_reset('gemini-4-neon-xhigh', t_now), rst_future)

        # 2. 状态文字：当天重置只显示 HH:MM；跨天重置带 %m-%d %H:%M，且在 36 列任务栏里不截断、宽度严格 36
        roster.update(lambda d: roster.by_id(d, 'app').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000c15'))
        app = roster.by_id(roster.load(), 'app')
        with mock.patch('time.time', return_value=t_now):
            agyrun.update_state('app', last_state='quota', quota_reset=rst_today, quota_bucket='gemini')
            self.assertEqual(agyrun.status_of(app, None), ('quota', '额度用完 15:30'))

            agyrun.update_state('app', last_state='quota', quota_reset=rst_future, quota_bucket='gemini')
            self.assertEqual(agyrun.status_of(app, None), ('quota', '额度用完 12-22 08:05'))
            rows = {r['pid']: r for r in render.build_rows(roster.people(roster.load()), {'by_sid': {}, 'all': []}, {})
                    if r['kind'] == 'person'}
            line = render.plain(render.render_line(rows['app'], 36, '', False))
            self.assertEqual(render.dw(line), 36, line)
            self.assertIn('额度用完 12-22 08:05', line)

    def test_a3_switch_or_handoff_from_agy_yields_when_conversation_active_or_uncertain(self):
        sid1 = '5b140000-1111-4222-8333-0000000000a3'
        head = 'ID                                    SIZE     MODIFIED          STATUS  TITLE\n'
        active_tbl = head + '%s  29.9 MB  2026-12-16 17:24  active  主会话\n' % sid1

        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1, claude_model='claude-fable-5-2'),
        ))
        self.fake('agy_conv_list', active_tbl)
        # 1. Agy->Agy 换班：会话在手机/网页处于 active 时不抢
        rc_h, msg_h = handoff.run('app', force=True)
        self.assertEqual(rc_h, 1)
        self.assertIn('打开着', msg_h)
        self.assertEqual(roster.by_id(roster.load(), 'app')['sid'], sid1)

        # 2. Agy->Claude 对齐：active 与查不准都返回 skip 并写原因，不强起新 Claude 会话
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Claude'))
        res1, why1 = agyrun.align_person('app')
        self.assertEqual(res1, 'skip')
        self.assertIn('打开着', why1)
        self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Agy')
        self.assertTrue((agyrun.read_state('app').get('last_error') or '').startswith(agyrun.SKIPPED_BACK))

        self.fake('agy_conv_list', 'unparseable output\n')
        res2, why2 = agyrun.align_person('app')
        self.assertEqual(res2, 'skip')
        self.assertIn('查不准', why2)

        # 3. 持本机运行锁轮末自切（from_run_loop=True）：不被自己刚结束的 active 挡住
        self.fake('agy_conv_list', active_tbl)
        res3, _ = agyrun.align_person('app', from_run_loop=True)
        self.assertEqual(res3, 'aligned')
        self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Claude')

    def test_a5_run_loop_rechecks_active_conversations_after_30s_grace(self):
        sid1 = '5b140000-1111-4222-8333-0000000000a5'
        head = 'ID                                    SIZE     MODIFIED          STATUS  TITLE\n'
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1),
        ))
        for i in range(3):
            mail.enqueue('app', '第 %d 封信' % (i + 1), sender='老板', now=100.0 + i)
        self.fake('agy_conv_list', head + '%s  10.0 MB  2026-12-16 17:00  idle    主会话\n' % sid1)

        clock = [1000.0]
        turns = [0]

        def fake_turn(prompt, cwd, model, timeout, sid=None, on_line=None):
            turns[0] += 1
            on_line(json.dumps({'event': 'result', 'result': {
                'conversation_id': sid1, 'status': 'SUCCESS', 'response': '完成', 'denied_actions': []}}))
            self.fake('agy_conv_list', head + '%s  10.0 MB  2026-12-16 17:01  active  主会话\n' % sid1)
            # 第 1 轮结束后只过 10 秒（<30s 免查），第 2 轮结束后过 35 秒（>=30s 必须重查并礼让）
            return 0, False, ''

        orig_pending = mail.pending_mails

        def advancing_pending(pid, due_before=None):
            if turns[0] == 1:
                clock[0] = 1010.0
            elif turns[0] >= 2:
                clock[0] = 1050.0
            return orig_pending(pid, due_before=due_before)

        with mock.patch.object(ext, 'agy_stream_turn', side_effect=fake_turn), \
                mock.patch.object(mail, 'pending_mails', side_effect=advancing_pending), \
                mock.patch.object(agyrun.time, 'monotonic', side_effect=lambda: clock[0]):
            self.assertEqual(agyrun.run_loop('app', now=200.0), 0)
        self.assertEqual(turns[0], 2)
        self.assertEqual([m['text'] for _, m in orig_pending('app')], ['第 3 封信'])
        self.assertEqual(len(list((paths.mail_dir('app') / 'done').glob('*.json'))), 2)

    def test_c12_align_and_idle_staff_stop_skip_when_terminal_attached(self):
        app_sid = roster.by_id(roster.load(), 'app')['sid']
        ios_sid = roster.by_id(roster.load(), 'app-ios')['sid']
        self.fake('agents.json', json.dumps([
            {'kind': 'background', 'id': 'jobapp01', 'state': 'done', 'status': 'idle', 'sessionId': app_sid, 'pid': 301},
            {'kind': 'background', 'id': 'jobios01', 'state': 'done', 'status': 'idle', 'sessionId': ios_sid, 'pid': 302},
        ]))
        self.fake('ps.txt', 'claude attach jobapp01\nclaude attach jobios01\n')

        # 1. 有终端接着时：align_person 与非 --all 的停闲置员工都跳过，绝不调 ext.stop 踢掉正在打字的终端
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            rc, out = takeover.run(['agy', '--only', 'App 开发部'])
        self.assertEqual(rc, 0, out)
        self.assertEqual([c for c in self.calls() if c[:1] == ['stop']], [])
        self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Claude')
        self.assertIn('有人接着', out)

        # 2. ps 查不到（ext.attached 返回 None）：同样按有人接着保守跳过
        self.unfake('ps.txt')
        self.fake('ps_rc', '1')
        res_a, why_a = agyrun.align_person('app')
        self.assertEqual(res_a, 'skip')
        self.assertIn('查不到有没有人接着', why_a)
        self.assertEqual([c for c in self.calls() if c[:1] == ['stop']], [])
        self.unfake('ps_rc')

        # 3. 带 --all 时停闲置员工允许强制停止；脱离 attach 的 leader 正常对齐
        self.fake('ps.txt', 'claude attach jobios01\n')
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            rc2, out2 = takeover.run(['agy', '--only', 'App 开发部', '--all'])
        self.assertEqual(rc2, 0, out2)
        stopped_jobs = [c[1] for c in self.calls() if c[:1] == ['stop']]
        self.assertIn('jobios01', stopped_jobs)
        self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Agy')

    def test_a2_preflight_agy_refreshes_and_warns_when_quota_data_unavailable(self):
        now = time.time()
        paths.agy_usage_file().parent.mkdir(parents=True, exist_ok=True)
        # 缓存文件存在但缺 3p 桶数据
        paths.agy_usage_file().write_text(json.dumps({
            'fetched_at': now,
            'usage': {'gemini': {'five_hour': {'percent': 10, 'reset': '2099-12-31T00:00:00Z'}}, '3p': {}},
        }), encoding='utf-8')

        # 1. --dry-run 不刷写缓存，无数据时放行但明确提示「agy 额度查不准」
        with mock.patch.object(agy, 'refresh_usage') as ref_dry:
            rc_dry, out_dry = takeover.run(['agy', '--model', 'claude-opus-5-5-high', '--only', 'App 开发部', '--dry-run'])
        self.assertEqual(rc_dry, 0, out_dry)
        self.assertEqual(ref_dry.call_count, 0)
        self.assertIn('agy 额度查不准', out_dry)

        # 2. 正式接替：缺该桶数据时先现刷一次；刷新仍失败时放行但在输出和任务栏摘要里都写明「agy 额度查不准」
        with mock.patch.object(ext, 'start_detached', return_value=4242), \
                mock.patch.object(agy, 'refresh_usage', return_value=False) as ref_fail:
            rc, out = takeover.run(['agy', '--model', 'claude-opus-5-5-high', '--only', 'App 开发部', '--notify-tui'])
        self.assertEqual(rc, 0, out)
        self.assertEqual(ref_fail.call_count, 1)
        self.assertIn('agy 额度查不准', out)
        self.assertTrue(out.strip().splitlines()[-1].startswith('全部换完'), out)
        self.assertIn('agy 额度查不准', (takeover.read_result() or {}).get('summary', ''))

        # 3. 现刷后发现该桶其实已 100% 耗尽 → 预检正常拦截
        def fill_3p_full(now=None):
            paths.agy_usage_file().write_text(json.dumps({
                'fetched_at': time.time(),
                'usage': {'gemini': {}, '3p': {'five_hour': {'percent': 100, 'reset': '2099-12-31T00:00:00Z'}}},
            }), encoding='utf-8')
            return True

        paths.agy_usage_file().write_text('{"fetched_at": 1, "usage": {"gemini": {}, "3p": {}}}', encoding='utf-8')
        with mock.patch.object(agy, 'refresh_usage', side_effect=fill_3p_full):
            rc_full, out_full = takeover.run(['agy', '--model', 'claude-opus-5-5-high', '--only', '数据专项组'])
        self.assertEqual(rc_full, 1)
        self.assertIn('额度已用完', out_full)

    def test_a6_all_successful_handoff_and_align_paths_clear_handoff_after_turn(self):
        new_claude_sid = 'ab12cd34-0000-4000-8000-00000000a601'
        new_claude_sid2 = 'ab12cd34-0000-4000-8000-00000000a602'

        # 1. Claude -> Agy 对齐
        agyrun.mark_handoff_after_turn('app')
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))
        self.assertEqual(agyrun.align_person('app')[0], 'aligned')
        self.assertFalse(agyrun.read_state('app').get('handoff_after_turn'))

        # 2. Agy -> Agy 直接 handoff
        agyrun.mark_handoff_after_turn('app')
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            self.assertEqual(handoff.run('app', force=True)[0], 0)
        self.assertFalse(agyrun.read_state('app').get('handoff_after_turn'))

        # 3. Agy -> Claude 直接 handoff
        agyrun.mark_handoff_after_turn('app')
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Claude'))
        self.fake('agents.json', json.dumps([{'kind': 'background', 'id': 'ab12cd34', 'sessionId': new_claude_sid}]))
        self.assertEqual(handoff.run('app', force=True)[0], 0)
        self.assertFalse(agyrun.read_state('app').get('handoff_after_turn'))

        # 4. Claude -> Claude 直接 handoff（曾遗留过 state.json 标记）
        agyrun.mark_handoff_after_turn('app')
        self.fake('agents.json', json.dumps([{'kind': 'background', 'id': 'ab12cd34', 'sessionId': new_claude_sid2}]))
        self.assertEqual(handoff.run('app', force=True)[0], 0)
        self.assertFalse(agyrun.read_state('app').get('handoff_after_turn'))

    def test_a10_turns_log_reads_tail_bytes_only_and_rotates_at_20mb(self):
        from pathlib import Path
        roster.update(lambda d: roster.by_id(d, 'app').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000a10'))
        tlog = paths.agy_state_dir('app') / 'turns.log'
        tlog.parent.mkdir(parents=True, exist_ok=True)
        filler = 'HEAD_NEVER_READ_' + ('x' * 80) + '\n'
        tail_block = ''.join('尾部进展第 %d 行\n' % i for i in range(1, 21))
        tlog.write_text((filler * 7000) + tail_block, encoding='utf-8')
        self.assertGreater(tlog.stat().st_size, 512 * 1024)

        orig_read_text = Path.read_text

        def forbid_tlog_read_text(path_obj, *a, **kw):
            if path_obj.name.startswith('turns.log'):
                raise AssertionError('禁止整文件 read_text 读取 turns.log：%s' % path_obj)
            return orig_read_text(path_obj, *a, **kw)

        app = roster.by_id(roster.load(), 'app')
        with mock.patch.object(Path, 'read_text', autospec=True, side_effect=forbid_tlog_read_text):
            rc_t, out_t = agyrun.tail_text('app', limit=5)
            self.assertEqual(rc_t, 0)
            self.assertIn('尾部进展第 20 行', out_t)
            self.assertNotIn('HEAD_NEVER_READ_', out_t)

            prev_md = agyrun.write_prev_tail('app', None, old_engine='Agy', limit=3)
            self.assertIsNotNone(prev_md)

            with mock.patch.object(agyrun, 'is_busy', return_value=True):
                lines_p, _, _ = pane.plan(app, {'by_sid': {}, 'all': []}, None)
            self.assertIn('  尾部进展第 20 行', lines_p)

        self.assertIn('尾部进展第 20 行', prev_md.read_text(encoding='utf-8'))
        self.assertNotIn('HEAD_NEVER_READ_', prev_md.read_text(encoding='utf-8'))

        # 超过 20MB 时轮转成 turns.log.1，且只留一份备份
        self.assertEqual(agyrun.TURN_LOG_MAX_BYTES, 20 * 1024 * 1024)
        with open(str(tlog), 'wb') as f:
            f.seek(20 * 1024 * 1024)
            f.write('\n第一轮转前末尾\n'.encode('utf-8'))
        agyrun._append_turn_log('app', '第一轮转后新行\n')
        tlog1 = tlog.with_name('turns.log.1')
        self.assertTrue(tlog1.exists())
        self.assertGreater(tlog1.stat().st_size, 20 * 1024 * 1024)
        self.assertEqual(tlog.read_text(encoding='utf-8'), '第一轮转后新行\n')
        # 刚轮转完读 tail 也能衔接 turns.log.1 末尾
        _, out_rot = agyrun.tail_text('app', limit=2)
        self.assertIn('第一轮转前末尾', out_rot)
        self.assertIn('第一轮转后新行', out_rot)

        # 第二次超过 20MB：覆盖 turns.log.1，不产生 turns.log.2
        with open(str(tlog), 'wb') as f:
            f.seek(20 * 1024 * 1024)
            f.write('\n第二轮转前末尾\n'.encode('utf-8'))
        agyrun._append_turn_log('app', '第二轮转后新行\n')
        self.assertEqual(sorted(p.name for p in tlog.parent.glob('turns.log*')), ['turns.log', 'turns.log.1'])
        self.assertIn('第二轮转前末尾', agyrun.tail_text('app', limit=2)[1])

    def test_c9_open_interactive_nonzero_exit_preserves_pause_and_writes_open_note(self):
        sid1 = '5b140000-1111-4222-8333-0000000000c9'
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1),
        ))
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        agyrun.update_state('app', paused=True, failures=2, last_state='error', last_error='出错（退出码 1）')

        with mock.patch('builtins.print'), mock.patch.object(ext, 'start_detached', return_value=4242), \
                mock.patch.object(ext, 'agy_interactive', return_value=2):
            self.assertEqual(agyrun.open_interactive('app'), 2)

        st_fail = agyrun.read_state('app')
        self.assertTrue(st_fail.get('paused'))
        self.assertEqual(st_fail.get('failures'), 2)
        self.assertEqual(st_fail.get('last_error'), '出错（退出码 1）')
        self.assertEqual(st_fail.get('holder'), '')
        note = agyrun.take_open_note('app')
        self.assertIn('2', note)
        self.assertIn('出错（退出码 1）', note)

        # 正常 0 退出才解除暂停、清零失败计数
        with mock.patch('builtins.print'), mock.patch.object(ext, 'start_detached', return_value=4242), \
                mock.patch.object(ext, 'agy_interactive', return_value=0):
            self.assertEqual(agyrun.open_interactive('app'), 0)
        st_ok = agyrun.read_state('app')
        self.assertFalse(st_ok.get('paused'))
        self.assertEqual(st_ok.get('failures'), 0)
        self.assertEqual(st_ok.get('last_error'), '')
        self.assertEqual(agyrun.take_open_note('app'), '')

    def test_c8_open_interactive_without_sid_runs_first_handover_mail_into_done(self):
        sid1 = '5b140000-1111-4222-8333-0000000000c8'
        sid2 = '5b140000-1111-4222-8333-000000000882'
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))
        self.assertEqual(agyrun.align_person('app', now=100.0)[0], 'aligned')
        mail.enqueue('app', '后续业务任务', sender='老板', kind='mail', now=105.0)
        self.assertEqual([m['kind'] for _, m in mail.pending_mails('app')], ['handover', 'mail'])

        self.fake('agy_stream', '\n'.join([
            json.dumps({'event': 'init', 'conversation_id': sid1}),
            json.dumps({'event': 'result', 'result': {
                'conversation_id': sid1, 'status': 'SUCCESS', 'response': '已读交接并就绪', 'denied_actions': []}}),
        ]) + '\n')
        prompts = []
        real_turn = ext.agy_stream_turn

        def spy_turn(prompt, *a, **kw):
            prompts.append(prompt)
            return real_turn(prompt, *a, **kw)

        with mock.patch('builtins.print'), mock.patch.object(ext, 'start_detached', return_value=4242), \
                mock.patch.object(ext, 'agy_stream_turn', side_effect=spy_turn), \
                mock.patch.object(ext, 'agy_interactive', return_value=0):
            self.assertEqual(agyrun.open_interactive('app'), 0)

        self.assertEqual(len(prompts), 1)
        self.assertIn('【引擎接替交接】', prompts[0])
        self.assertNotIn('开工报到', prompts[0])
        self.assertEqual(roster.by_id(roster.load(), 'app')['sid'], sid1)
        self.assertEqual([m['kind'] for _, m in mail.pending_mails('app')], ['mail'])
        done_mails = [json.loads(f.read_text(encoding='utf-8')) for f in (paths.mail_dir('app') / 'done').glob('*.json')]
        self.assertEqual([m['kind'] for m in done_mails], ['handover'])

        # 首轮交接未成功（如被拦或报错）时不把交接信挪入 done/
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == '数据专项组').update(engine='Agy'))
        self.assertEqual(agyrun.align_person('food', now=200.0)[0], 'aligned')
        self.fake('agy_stream', '\n'.join([
            json.dumps({'event': 'init', 'conversation_id': sid2}),
            json.dumps({'event': 'result', 'result': {
                'conversation_id': sid2, 'status': 'ERROR', 'response': '', 'error': 'boom'}}),
        ]) + '\n')
        self.fake('agy_rc', '1')
        with mock.patch('builtins.print'), mock.patch.object(ext, 'start_detached', return_value=4242), \
                mock.patch.object(ext, 'agy_interactive', return_value=0):
            agyrun.open_interactive('food')
        self.assertEqual([m['kind'] for _, m in mail.pending_mails('food')], ['handover'])
        self.assertEqual(list((paths.mail_dir('food') / 'done').glob('*.json')), [])

    def test_c14_unpinned_agy_person_follows_settings_json_after_slash_model(self):
        from pathlib import Path
        sid1 = '5b140000-1111-4222-8333-000000000c14'
        settings = Path(os.environ['COMPANY_AGY_SETTINGS'])
        settings.write_text(json.dumps({'model': 'Gemini 4 Neon (XHigh)'}), encoding='utf-8')

        # 1. 不带 --model 接替/对齐：花名册不写死默认模型，每轮现读 settings.json
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            rc, out = takeover.run(['agy', '--only', 'App 开发部'])
        self.assertEqual(rc, 0, out)
        p_app = roster.by_id(roster.load(), 'app')
        self.assertEqual(p_app['engine'], 'Agy')
        self.assertNotIn('model', p_app)
        self.assertEqual(p_app.get('claude_model'), 'claude-fable-5-2')

        seen_models = []

        def fake_turn(prompt, cwd, model, timeout, sid=None, on_line=None):
            seen_models.append(model)
            on_line(json.dumps({'event': 'result', 'result': {
                'conversation_id': sid1, 'status': 'SUCCESS', 'response': '好', 'denied_actions': []}}))
            return 0, False, ''

        with mock.patch.object(ext, 'agy_stream_turn', side_effect=fake_turn):
            self.assertEqual(agyrun.run_loop('app'), 0)
        self.assertEqual(seen_models, ['gemini-4-neon-xhigh'])

        # 2. 用户在界面里 /model 切到 3P 桶模型（settings.json 更新）：下一轮和 handoff、open_interactive 立即跟随新模型
        settings.write_text(json.dumps({'model': 'Claude Sonnet 5.5 (High)'}), encoding='utf-8')
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            self.assertEqual(handoff.run('app', force=True)[0], 0)
        self.assertNotIn('model', roster.by_id(roster.load(), 'app'))
        with mock.patch.object(ext, 'agy_stream_turn', side_effect=fake_turn):
            self.assertEqual(agyrun.run_loop('app'), 0)
        self.assertEqual(seen_models[-1], 'claude-sonnet-5-5-high')

        inter_models = []
        with mock.patch('builtins.print'), mock.patch.object(ext, 'start_detached', return_value=4242), \
                mock.patch.object(ext, 'agy_interactive', side_effect=lambda cwd, m, s: (inter_models.append(m), 0)[1]):
            self.assertEqual(agyrun.open_interactive('app'), 0)
        self.assertEqual(inter_models, ['claude-sonnet-5-5-high'])

        # 3. 显式传 --model 时才写进花名册固定
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            rc2, out2 = takeover.run(['agy', '--model', 'claude-opus-5-5-high', '--only', '数据专项组'])
        self.assertEqual(rc2, 0, out2)
        self.assertEqual(roster.by_id(roster.load(), 'food').get('model'), 'claude-opus-5-5-high')

    def test_r1_2_open_interactive_first_handover_turn_starts_reconcile(self):
        sid1 = '5b140000-1111-4222-8333-000000000120'
        app_old_sid = roster.by_id(roster.load(), 'app')['sid']
        tdir = paths.projects_dir() / '-Users-x'
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / (app_old_sid + '.jsonl')).write_text(
            json.dumps({'type': 'user', 'message': {'content': '交接前约定：版本号从 2.4.0 起'}}) + '\n',
            encoding='utf-8',
        )
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))
        self.assertEqual(agyrun.align_person('app', now=100.0)[0], 'aligned')
        self.assertEqual(agyrun.read_state('app').get('handover_stage'), 'wait_turn')
        hid = agyrun.read_state('app').get('handover_id')
        self.assertTrue(hid)

        self.fake('agy_stream', '\n'.join([
            json.dumps({'event': 'init', 'conversation_id': sid1}),
            json.dumps({'event': 'result', 'result': {
                'conversation_id': sid1, 'status': 'SUCCESS', 'response': '已写接手清单', 'denied_actions': []}}),
        ]) + '\n')
        stage_during_inter = []

        def spy_inter(cwd, model, s):
            stage_during_inter.append(agyrun.read_state('app').get('handover_stage'))
            return 0

        with mock.patch('builtins.print'), \
                mock.patch.object(ext, 'start_detached', return_value=5151) as spawn, \
                mock.patch.object(ext, 'agy_interactive', side_effect=spy_inter):
            self.assertEqual(agyrun.open_interactive('app'), 0)

        self.assertEqual(stage_during_inter, ['reconciling'])
        self.assertEqual(agyrun.read_state('app').get('handover_stage'), 'reconciling')
        reconcile_calls = [c.args[0] for c in spawn.call_args_list if 'agy-reconcile' in c.args[0]]
        self.assertEqual(len(reconcile_calls), 1)
        self.assertEqual(reconcile_calls[0][-3:], ['agy-reconcile', 'app', hid])

    def test_r2_1_handoff_archive_and_restart_idle_skip_stop_when_attached_or_uncertain(self):
        doc0 = roster.load()
        app_sid = roster.by_id(doc0, 'app')['sid']
        ios_sid = roster.by_id(doc0, 'app-ios')['sid']
        food = roster.by_id(doc0, 'food')
        food_sid = food['sid']
        self.fake('agents.json', json.dumps([
            {'kind': 'background', 'id': 'jobapp21', 'state': 'done', 'status': 'idle', 'sessionId': app_sid, 'pid': 701},
            {'kind': 'background', 'id': 'jobios21', 'state': 'done', 'status': 'idle', 'sessionId': ios_sid, 'pid': 702},
            {'kind': 'background', 'id': 'jobfood21', 'state': 'done', 'status': 'idle', 'sessionId': food_sid, 'pid': 703},
        ]))
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))

        # 1. 有终端接着：换班（Claude->Agy）、收工、restart_idle 均跳过且不调 ext.stop
        self.fake('ps.txt', 'claude attach jobapp21\nclaude attach jobios21\nclaude attach jobfood21\n')
        rc_h, msg_h = handoff.run('app', force=True)
        self.assertEqual(rc_h, 1)
        self.assertIn('有人接着', msg_h)
        self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Claude')

        rc_a, msg_a = handoff.archive_cmd('app-ios')
        self.assertEqual(rc_a, 1)
        self.assertIn('有人接着', msg_a)
        self.assertIsNotNone(roster.by_id(roster.load(), 'app-ios'))

        res_r, why_r = call.restart_idle(food, '待送信')
        self.assertEqual(res_r, 'skip')
        self.assertIn('有人接着', why_r)
        self.assertNotIn(why_r, call.GIVE_UP_SKIPS)
        self.assertEqual([c for c in self.calls() if c[:1] == ['stop']], [])

        # deliver_tick 连续多拍也按临时 skip 延后，不计入永久失败
        mail.enqueue('food', '接着终端时的信', sender='老板', now=100.0)
        for t in (110.0, 180.0, 250.0, 320.0):
            mail.deliver_tick(now=t)
        self.assertEqual(list((paths.mail_dir('food') / 'failed').glob('*.json')), [])
        pending = mail.pending_mails('food')
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0][1].get('tries', 0), 0)

        # 2. ps 查不准（ext.attached 返回 None）：三处同样跳过且不调 ext.stop
        self.unfake('ps.txt')
        self.fake('ps_rc', '1')
        rc_h2, msg_h2 = handoff.run('app', force=True)
        self.assertEqual(rc_h2, 1)
        self.assertIn('查不到有没有人接着', msg_h2)
        rc_a2, msg_a2 = handoff.archive_cmd('app-ios')
        self.assertEqual(rc_a2, 1)
        self.assertIn('查不到有没有人接着', msg_a2)
        res_r2, why_r2 = call.restart_idle(food, '待送信')
        self.assertEqual(res_r2, 'skip')
        self.assertIn('查不到有没有人接着', why_r2)
        self.assertNotIn(why_r2, call.GIVE_UP_SKIPS)
        self.assertEqual([c for c in self.calls() if c[:1] == ['stop']], [])
        self.unfake('ps_rc')

    def test_r2_2_r2_11_quota_regex_narrowed_and_non_full_pool_uses_fallback_hold(self):
        # 1. 正则只认明确额度耗尽文案，不再误判裸 rate limit / too many requests / usage limit
        for hit in (
            '429 RESOURCE_EXHAUSTED',
            'Quota exceeded for metric',
            'Error: quota exhausted',
            'quota reached',
            'usage limit exceeded',
            'usage limit reached',
            'out of quota',
            'out of credits',
            'out of AI credits',
            "You've hit your weekly limit",
        ):
            self.assertTrue(agyrun._is_quota_error_text(hit, {}), hit)
        for miss in (
            'tool error: 429 too many requests from api.example.com',
            'rate limit',
            'rate-limited by upstream',
            'rate_limit',
            'rate limit exceeded on github api',
            'usage limit',
            'usage limit 50',
            'quota limit 100',
        ):
            self.assertFalse(agyrun._is_quota_error_text(miss, {}), miss)
            self.assertFalse(agyrun._is_quota_error_text('', {'error': miss}), miss)

        # 2. 报错文本命中额度耗尽，但缓存里只有 95-99% 窗口（无 100%）：一律只停 QUOTA_FALLBACK_HOLD（30 分钟），绝不停几天
        sid1 = '5b140000-1111-4222-8333-000000000222'
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1, model='gemini-4-neon-xhigh'),
        ))
        t_now = 1797500000.0
        five_days_iso = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t_now + 5 * 86400))
        four_hours_iso = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t_now + 4 * 3600))
        paths.agy_usage_file().parent.mkdir(parents=True, exist_ok=True)
        paths.agy_usage_file().write_text(json.dumps({'fetched_at': t_now, 'usage': {
            'gemini': {
                'five_hour': {'percent': 96, 'reset': four_hours_iso},
                'weekly': {'percent': 99, 'reset': five_days_iso},
            },
            '3p': {},
        }}), encoding='utf-8')

        self.fake('agy_stream', json.dumps({'event': 'result', 'result': {
            'status': 'ERROR', 'response': '', 'error': '429 RESOURCE_EXHAUSTED: Quota exceeded'}}) + '\n')
        self.fake('agy_rc', '1')
        mail.enqueue('app', '撞额度的信', sender='老板', now=t_now - 5)
        with mock.patch.object(agy, 'refresh_usage', return_value=False):
            self.assertEqual(agyrun.run_loop('app', now=t_now), 0)
        st = agyrun.read_state('app')
        self.assertEqual(st.get('last_state'), 'quota')
        self.assertEqual(st.get('quota_reset'), t_now + agyrun.QUOTA_FALLBACK_HOLD)
        pending = mail.pending_mails('app')
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0][1]['due'], t_now + agyrun.QUOTA_FALLBACK_HOLD)

        # 3. 第三方接口 429 too many requests 且桶未满 100%：走普通失败，不进 quota_hold
        for f, _ in pending:
            f.unlink()
        agyrun.clear_pause('app')
        self.fake('agy_stream', json.dumps({'event': 'result', 'result': {
            'status': 'ERROR', 'response': '', 'error': 'tool error: 429 too many requests from api.example.com'}}) + '\n')
        mail.enqueue('app', '撞第三方限流的信', sender='老板', now=t_now + 10)
        with mock.patch.object(agy, 'refresh_usage', return_value=False):
            self.assertEqual(agyrun.run_loop('app', now=t_now + 20), 0)
        st_err = agyrun.read_state('app')
        self.assertEqual(st_err.get('last_state'), 'error')
        self.assertEqual(st_err.get('failures'), 1)
        self.assertEqual(len(list((paths.mail_dir('app') / 'failed').glob('*.json'))), 1)

    def test_r2_3_quota_hold_records_bucket_releases_on_bucket_change_and_reconnect_clears_quota(self):
        import importlib.machinery
        import importlib.util
        from pathlib import Path
        sid1 = '5b140000-1111-4222-8333-000000000230'
        settings = Path(os.environ['COMPANY_AGY_SETTINGS'])
        settings.write_text(json.dumps({'model': 'Gemini 4 Neon (XHigh)'}), encoding='utf-8')
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1),
            roster.by_id(d, 'app').pop('model', None),
        ))
        t_now = time.time()
        rst_iso = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t_now + 7200))
        paths.agy_usage_file().parent.mkdir(parents=True, exist_ok=True)
        paths.agy_usage_file().write_text(json.dumps({'fetched_at': t_now, 'usage': {
            'gemini': {'five_hour': {'percent': 100, 'reset': rst_iso}},
            '3p': {'five_hour': {'percent': 10, 'reset': rst_iso}},
        }}), encoding='utf-8')

        self.fake('agy_stream', json.dumps({'event': 'result', 'result': {
            'status': 'ERROR', 'response': '', 'error': '429 RESOURCE_EXHAUSTED: Quota exceeded'}}) + '\n')
        self.fake('agy_rc', '1')
        mail.enqueue('app', '撞 gemini 额度的信', sender='老板', now=t_now - 5)
        self.assertEqual(agyrun.run_loop('app', now=t_now), 0)
        st1 = agyrun.read_state('app')
        self.assertEqual(st1.get('last_state'), 'quota')
        self.assertEqual(st1.get('quota_bucket'), 'gemini')
        self.assertTrue(agyrun.quota_hold(st1, t_now + 10))

        # 同桶换模型（仍是 gemini）：依然挡住
        settings.write_text(json.dumps({'model': 'Gemini 4 Carbon (High)'}), encoding='utf-8')
        self.assertTrue(agyrun.quota_hold(agyrun.read_state('app'), t_now + 15))
        with mock.patch.object(ext, 'start_detached', return_value=4242) as sp_hold:
            self.assertEqual(mail.deliver_tick(now=t_now + 15), [])
            self.assertEqual(sp_hold.call_count, 0)

        # /model 换到 3p 桶：立刻放行、清掉 quota 状态，且之前被推迟到重置时刻的那封信也能立刻派送完
        settings.write_text(json.dumps({'model': 'Claude Sonnet 5.5 (High)'}), encoding='utf-8')
        self.assertFalse(agyrun.quota_hold(agyrun.read_state('app'), t_now + 20))
        st_freed = agyrun.read_state('app')
        self.assertNotEqual(st_freed.get('last_state'), 'quota')
        self.assertIsNone(st_freed.get('quota_reset'))
        self.assertFalse(st_freed.get('quota_bucket'))
        with mock.patch.object(ext, 'start_detached', return_value=4242) as sp_go:
            self.assertIn(('agy-run', 'app'), mail.deliver_tick(now=t_now + 20))
            self.assertEqual(sp_go.call_count, 1)

        self.unfake('agy_rc')
        self.fake('agy_stream', json.dumps({'event': 'result', 'result': {
            'conversation_id': sid1, 'status': 'SUCCESS', 'response': '3p 桶处理完成', 'denied_actions': []}}) + '\n')
        self.assertEqual(agyrun.run_loop('app', now=t_now + 21), 0)
        self.assertEqual(mail.pending_mails('app'), [])

        # `superclaude 重连 <编号>` 也清 quota 停摆并拉回信件到期时间
        settings.write_text(json.dumps({'model': 'Gemini 4 Neon (XHigh)'}), encoding='utf-8')
        self.fake('agy_stream', json.dumps({'event': 'result', 'result': {
            'status': 'ERROR', 'response': '', 'error': '429 RESOURCE_EXHAUSTED: Quota exceeded'}}) + '\n')
        self.fake('agy_rc', '1')
        mail.enqueue('app', '第二次撞额度待重连', sender='老板', now=t_now + 30)
        self.assertEqual(agyrun.run_loop('app', now=t_now + 35), 0)
        self.assertEqual(agyrun.read_state('app').get('last_state'), 'quota')
        self.assertGreater(mail.pending_mails('app')[0][1]['due'], t_now + 3600)

        loader = importlib.machinery.SourceFileLoader('superclaude_r2_3', str(paths.repo() / 'bin' / 'superclaude'))
        sc = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(sc)
        with mock.patch.object(sc.mail, 'maybe_start') as ms, mock.patch('builtins.print'):
            self.assertEqual(sc.reconnect_cmd(['app']), 0)
        self.assertEqual(ms.call_count, 1)
        st_rec = agyrun.read_state('app')
        self.assertNotEqual(st_rec.get('last_state'), 'quota')
        self.assertIsNone(st_rec.get('quota_reset'))
        self.assertFalse(st_rec.get('quota_bucket'))
        self.assertEqual(len(mail.pending_mails('app', due_before=time.time() + 1)), 1)

    def test_r2_4_unversioned_decision_mails_in_doing_or_done_never_block_new_replies(self):
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000240'),
        ))
        self._put_decision('app-1', 'app', choice='B', ts=400.0, delivered=False)
        self._put_decision('app-2', 'app', choice='C', ts=400.0, delivered=False)
        self._put_decision('app-3', 'app', choice='A', ts=400.0, delivered=False)

        # done/ 与 doing/ 里有历史无 ref_ts 的旧信，pending 里也有一封无 ref_ts 的信
        m_done = mail.enqueue('app', '旧版已送拍板信', sender='拍板页', kind='decide', ref=['app-1'], now=100.0)
        mail.move_mail(m_done, 'done')
        m_doing = mail.enqueue('app', '旧版处理中拍板信', sender='拍板页', kind='decide', ref=['app-2'], now=101.0)
        mail.move_mail(m_doing, 'doing')
        mail.enqueue('app', '旧版待送拍板信', sender='拍板页', kind='decide', ref=['app-3'], now=102.0)

        mail._queue_decision_replies(roster.load(), 600.0)
        pending = [m for _, m in mail.pending_mails('app')]
        self.assertEqual(len(pending), 2)
        self.assertEqual(pending[0]['ref'], ['app-3'])
        self.assertEqual(pending[1]['ref'], ['app-1', 'app-2'])
        self.assertEqual(pending[1]['ref_ts'], {'app-1': 400.0, 'app-2': 400.0})

    def test_r2_5_drop_stale_pending_decisions_keeps_followups_and_archives_normal_with_log(self):
        sid1 = '5b140000-1111-4222-8333-000000000250'
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1),
        ))
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        self._put_decision('app-1', 'app', choice='A', ts=100.0)
        self._put_decision('app-2', 'app', choice='A', ts=100.0)

        normal_mail = mail.enqueue('app', '拍板回话 app-1 选 A', sender='拍板页', kind='decide',
                                   ref=['app-1'], ref_ts={'app-1': 100.0}, now=200.0)
        followup_mail = mail.enqueue(
            'app', '【系统自动补信】刚才那一轮因动作（Bash）被自动拒绝……\n\n拍板回话 app-2 选 A',
            sender='系统', kind='decide', ref=['app-2'], ref_ts={'app-2': 100.0}, now=201.0, followup=True,
        )

        # 老板把两件都改选为 B（ts=400）
        self._put_decision('app-1', 'app', choice='B', ts=400.0)
        self._put_decision('app-2', 'app', choice='B', ts=400.0)
        mail._queue_decision_replies(roster.load(), 600.0)

        # 1. 普通旧信不静默 unlink，而是标 superseded 挪进 done/ 并记一行日志（且不计入 failed_notice）
        archived_normal = paths.mail_dir('app') / 'done' / normal_mail.name
        self.assertTrue(archived_normal.is_file())
        self.assertTrue(json.loads(archived_normal.read_text(encoding='utf-8')).get('superseded'))
        log_file = paths.cache_dir() / 'mail-failed.log'
        self.assertTrue(log_file.is_file())
        self.assertIn(normal_mail.name, log_file.read_text(encoding='utf-8'))
        self.assertEqual(mail.failed_notice(), '')

        # 2. 带系统补信的信不被删掉，且改选后的新回话照常补入信箱
        pending = mail.pending_mails('app')
        self.assertEqual([p.name for p, _ in pending[:1]], [followup_mail.name])
        self.assertEqual(len(pending), 2)
        self.assertEqual(pending[1][1].get('ref_ts'), {'app-1': 400.0, 'app-2': 400.0})

        # 3. 轮转时保留下来的补信真送给会话，不被 run_loop 当普通旧信跳过
        seen_prompts = []

        def fake_turn(prompt, cwd, model, timeout, sid=None, on_line=None):
            seen_prompts.append(prompt)
            on_line(json.dumps({'event': 'result', 'result': {
                'conversation_id': sid1, 'status': 'SUCCESS', 'response': '收到', 'denied_actions': []}}))
            return 0, False, ''

        with mock.patch.object(decide, '_push'), mock.patch.object(ext, 'agy_stream_turn', side_effect=fake_turn):
            self.assertEqual(agyrun.run_loop('app', now=610.0), 0)
        self.assertEqual(len(seen_prompts), 2)
        self.assertIn('【系统自动补信】', seen_prompts[0])
        self.assertIn('他选了：B', seen_prompts[1])

    def test_r2_6_open_interactive_handover_turn_logs_to_turns_log_and_prints_progress(self):
        import io
        from contextlib import redirect_stdout
        sid1 = '5b140000-1111-4222-8333-000000000260'
        sid2 = '5b140000-1111-4222-8333-000000000261'
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            next(x for x in d['depts'] if x['name'] == '数据专项组').update(engine='Agy'),
        ))
        self.assertEqual(agyrun.align_person('app', now=100.0)[0], 'aligned')

        self.fake('agy_stream', '\n'.join([
            json.dumps({'event': 'init', 'conversation_id': sid1}),
            json.dumps({'event': 'step_update', 'step_update': {'text_delta': '先读岗位文件和最近三份汇报\n核对台账明细'}}),
            json.dumps({'event': 'step_update', 'step_update': {'text_delta': '已写出接手清单'}}),
            json.dumps({'event': 'result', 'result': {
                'conversation_id': sid1, 'status': 'SUCCESS', 'response': '完成', 'denied_actions': []}}),
        ]) + '\n')
        buf = io.StringIO()
        with redirect_stdout(buf), mock.patch.object(ext, 'start_detached', return_value=4242), \
                mock.patch.object(ext, 'agy_interactive', return_value=0):
            self.assertEqual(agyrun.open_interactive('app'), 0)

        printed = [x for x in buf.getvalue().splitlines() if x.strip()]
        self.assertGreaterEqual(len(printed), 3, printed)
        self.assertEqual(printed[0], '正在跑交接第一轮（读岗位文件、写接手清单），跑完自动打开 Agy 界面（退出 Agy 后自动回到这里）')
        self.assertIn('先读岗位文件和最近三份汇报 核对台账明细', printed[1])
        self.assertIn('已写出接手清单', printed[2])

        tlog = (paths.agy_state_dir('app') / 'turns.log').read_text(encoding='utf-8')
        self.assertIn('收信（来自 系统交接）', tlog)
        self.assertIn('先读岗位文件和最近三份汇报\n核对台账明细', tlog)
        self.assertIn('已写出接手清单', tlog)
        self.assertIn('--- 结果 status=SUCCESS rc=0 ---', tlog)

        # 只在 result.response 给了正文、无 step_update text_delta 时也补写进 turns.log 并打印摘要
        self.assertEqual(agyrun.align_person('food', now=200.0)[0], 'aligned')
        self.fake('agy_stream', '\n'.join([
            json.dumps({'event': 'init', 'conversation_id': sid2}),
            json.dumps({'event': 'result', 'result': {
                'conversation_id': sid2, 'status': 'SUCCESS', 'response': '仅在最终结果返回接手摘要', 'denied_actions': []}}),
        ]) + '\n')
        buf2 = io.StringIO()
        with redirect_stdout(buf2), mock.patch.object(ext, 'start_detached', return_value=4242), \
                mock.patch.object(ext, 'agy_interactive', return_value=0):
            self.assertEqual(agyrun.open_interactive('food'), 0)
        printed2 = [x for x in buf2.getvalue().splitlines() if x.strip()]
        self.assertEqual(printed2[0], '正在跑交接第一轮（读岗位文件、写接手清单），跑完自动打开 Agy 界面（退出 Agy 后自动回到这里）')
        self.assertTrue(any('仅在最终结果返回接手摘要' in x for x in printed2[1:]), printed2)
        self.assertIn('仅在最终结果返回接手摘要', (paths.agy_state_dir('food') / 'turns.log').read_text(encoding='utf-8'))

    def test_r2_7_open_interactive_ctrl_c_in_agy_interactive_clears_pause_without_traceback(self):
        sid1 = '5b140000-1111-4222-8333-000000000270'
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1),
        ))
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        agyrun.update_state('app', paused=True, failures=2, last_state='error', last_error='出错（退出码 1）')

        with mock.patch('builtins.print'), \
                mock.patch.object(ext, 'start_detached', return_value=4242), \
                mock.patch.object(ext, 'agy_interactive', side_effect=KeyboardInterrupt):
            rc = agyrun.open_interactive('app')

        self.assertEqual(rc, 0)
        st = agyrun.read_state('app')
        self.assertFalse(st.get('paused'))
        self.assertEqual(st.get('failures'), 0)
        self.assertEqual(st.get('last_state'), 'ok')
        self.assertEqual(st.get('last_error'), '')
        self.assertEqual(st.get('holder'), '')
        self.assertEqual(agyrun.take_open_note('app'), '')
        self.assertFalse(agyrun.is_busy('app'))

    def test_r2_8_a3_active_check_grants_20s_grace_within_30s_of_turn_end_and_separates_messages(self):
        self.fake_home()
        sid1 = '5b140000-1111-4222-8333-000000000280'
        new_claude_sid = 'ab12cd34-0000-4000-8000-000000000281'
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1, claude_model='claude-fable-5-2'),
        ))
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        self.fake('agy_stream', json.dumps({'event': 'result', 'result': {
            'conversation_id': sid1, 'status': 'SUCCESS', 'response': '完成本轮', 'denied_actions': []}}) + '\n')
        mail.enqueue('app', '触发记录上一轮结束时刻', sender='老板', now=time.time() - 2)
        self.assertEqual(agyrun.run_loop('app'), 0)
        st_after = agyrun.read_state('app')
        self.assertTrue(st_after.get('last_turn_at'))

        # 1. 上一轮结束不到 30s：命中 active 后隔 1-2s 复查，20s 内收尾变 idle 则放行换班
        mono = [1000.0]
        sleeps = []

        def fake_sleep(sec):
            sleeps.append(sec)
            mono[0] += float(sec)

        seq1 = [{sid1}, {sid1}, set()]
        with mock.patch.object(agyrun.time, 'monotonic', side_effect=lambda: mono[0]), \
                mock.patch.object(agyrun.time, 'sleep', side_effect=fake_sleep), \
                mock.patch.object(ext, 'agy_active_conversations', side_effect=lambda: seq1.pop(0)), \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            rc_ok, msg_ok = handoff.run('app', force=True)
        self.assertEqual(rc_ok, 0, msg_ok)
        self.assertEqual(len(sleeps), 2)
        self.assertTrue(all(1.0 <= s <= 2.0 for s in sleeps), sleeps)

        # 2. 累计满 20s 仍 active 才判「正在别处打开着」；查不准则报「查不准」（文案严格分开）
        roster.update(lambda d: roster.by_id(d, 'app').update(engine='Agy', sid=sid1))
        agyrun.update_state('app', last_turn_at=time.time() - 5, last_turn_sid=sid1)
        sleeps.clear()
        with mock.patch.object(agyrun.time, 'monotonic', side_effect=lambda: mono[0]), \
                mock.patch.object(agyrun.time, 'sleep', side_effect=fake_sleep), \
                mock.patch.object(ext, 'agy_active_conversations', return_value={sid1}):
            rc_act, msg_act = handoff.run('app', force=True)
        self.assertEqual(rc_act, 1)
        self.assertGreaterEqual(sum(sleeps), 20.0)
        self.assertIn('正在别处打开着', msg_act)
        self.assertNotIn('查不准', msg_act)

        with mock.patch.object(agyrun.time, 'monotonic', side_effect=lambda: mono[0]), \
                mock.patch.object(agyrun.time, 'sleep', side_effect=fake_sleep), \
                mock.patch.object(ext, 'agy_active_conversations', return_value=None):
            rc_unc, msg_unc = handoff.run('app', force=True)
        self.assertEqual(rc_unc, 1)
        self.assertIn('查不准', msg_unc)
        self.assertNotIn('先关掉那边', msg_unc)
        self.assertNotEqual(msg_act, msg_unc)

        # 3. Agy -> Claude 对齐同样享有 <30s 内最多 20s 复查宽限，且分开「在别处开着」与「查不准」文案
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Claude'))
        self.fake('agents.json', json.dumps([{'kind': 'background', 'id': 'ab12cd34', 'sessionId': new_claude_sid}]))
        agyrun.update_state('app', last_turn_at=time.time() - 10, last_turn_sid=sid1)
        with mock.patch.object(agyrun.time, 'monotonic', side_effect=lambda: mono[0]), \
                mock.patch.object(agyrun.time, 'sleep', side_effect=fake_sleep), \
                mock.patch.object(ext, 'agy_active_conversations', return_value=None):
            res_u, why_u = agyrun.align_person('app')
        self.assertEqual(res_u, 'skip')
        self.assertIn('查不准', why_u)
        self.assertNotIn('正在别处打开着', why_u)

        seq_align = [{sid1}, set()]
        with mock.patch.object(agyrun.time, 'monotonic', side_effect=lambda: mono[0]), \
                mock.patch.object(agyrun.time, 'sleep', side_effect=fake_sleep), \
                mock.patch.object(ext, 'agy_active_conversations', side_effect=lambda: seq_align.pop(0)):
            res_ok, why_ok = agyrun.align_person('app', wait_grace=True)
        self.assertEqual(res_ok, 'aligned', why_ok)
        self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Claude')

        # 4. 上一轮结束已满/超过 30 秒：命中 active 时不等待直接判在别处开着
        roster.update(lambda d: roster.by_id(d, 'app').update(engine='Agy', sid=sid1))
        agyrun.update_state('app', last_turn_at=time.time() - 35, last_turn_sid=sid1)
        sleeps.clear()
        with mock.patch.object(agyrun.time, 'sleep', side_effect=fake_sleep), \
                mock.patch.object(ext, 'agy_active_conversations', return_value={sid1}):
            res_old, why_old = agyrun.align_person('app')
        self.assertEqual(res_old, 'skip')
        self.assertEqual(sleeps, [])
        self.assertIn('正在别处打开着', why_old)
        self.assertNotIn('查不准', why_old)

    def test_r2_10_tail_file_lines_drops_single_fragment_line_when_reading_mid_file(self):
        tlog = paths.agy_state_dir('app') / 'turns.log'
        tlog.parent.mkdir(parents=True, exist_ok=True)
        # 文件总长 > max_bytes（start > 0），且末尾窗口里只有半截超长单行残片：必须丢掉残片返回 []
        tlog.write_text('前序完整行\n' + ('超长单行内容_' * 100), encoding='utf-8')
        lines, used = agyrun._tail_file_lines(tlog, max_bytes=200)
        self.assertEqual(used, 200)
        self.assertEqual(lines, [])
        self.assertEqual(agyrun.read_turn_log_tail('app', 10, max_bytes=200), [])

        # 从文件开头完整读（start == 0）且只有一行时：正常保留完整单行
        tlog.write_text('完整单行进展\n', encoding='utf-8')
        lines_full, _ = agyrun._tail_file_lines(tlog, max_bytes=200)
        self.assertEqual(lines_full, ['完整单行进展'])

    def test_r3_imp2_stale_followup_strips_decision_body_and_refs_on_queue_and_delivery(self):
        self.fake_home()
        sid1 = '5b140000-1111-4222-8333-000000000302'
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1),
        ))
        self.fake('agy_conv_list', 'Saved conversations: 0\n')

        # 1. 初选 A（ts=100）被拦，由 run_loop 真实生成带「——以下为本轮需继续落实的拍板回话原文——」的系统补信
        self._put_decision('app-1', 'app', choice='A', ts=100.0)
        mail._queue_decision_replies(roster.load(), 300.0)
        self.fake('agy_stream', json.dumps({'event': 'result', 'result': {
            'conversation_id': sid1, 'status': 'ERROR', 'response': '', 'denied_actions': ['Bash']}}) + '\n')
        orig_pending = mail.pending_mails
        calls_pm = [0]

        def one_turn_pending(pid_arg, **kw):
            calls_pm[0] += 1
            return orig_pending(pid_arg, **kw) if calls_pm[0] == 1 else []

        with mock.patch.object(mail, 'pending_mails', side_effect=one_turn_pending):
            self.assertEqual(agyrun.run_loop('app', now=305.0), 0)
        pending0 = mail.pending_mails('app')
        self.assertEqual(len(pending0), 1)
        f_up_path, f_up_doc = pending0[0]
        self.assertIn('——以下为本轮需继续落实的拍板回话原文——', f_up_doc['text'])
        self.assertIn('他选了：A', f_up_doc['text'])
        self.assertEqual(f_up_doc.get('ref'), ['app-1'])

        # 老板改选为 B（ts=400）：_drop_stale_pending_decisions 保留补信，但去掉过期拍板原文与 ref/ref_ts，新回话另排一封
        self._put_decision('app-1', 'app', choice='B', ts=400.0)
        mail._queue_decision_replies(roster.load(), 600.0)
        pending1 = mail.pending_mails('app')
        self.assertEqual(len(pending1), 2)
        kept_doc = pending1[0][1]
        self.assertEqual(pending1[0][0].name, f_up_path.name)
        self.assertIn('【系统自动补信】', kept_doc['text'])
        self.assertIn('请换不需要人工确认的做法', kept_doc['text'])
        self.assertNotIn('——以下为本轮需继续落实的拍板回话原文——', kept_doc['text'])
        self.assertNotIn('他选了：A', kept_doc['text'])
        self.assertIsNone(kept_doc.get('ref'))
        self.assertIsNone(kept_doc.get('ref_ts'))
        self.assertEqual(pending1[1][1].get('ref'), ['app-1'])
        self.assertEqual(pending1[1][1].get('ref_ts'), {'app-1': 400.0})
        self.assertIn('他选了：B', pending1[1][1]['text'])

        seen_agy = []
        delivered_after_first = []

        def fake_agy_turn(prompt, cwd, model, timeout, sid=None, on_line=None):
            seen_agy.append(prompt)
            on_line(json.dumps({'event': 'result', 'result': {
                'conversation_id': sid1, 'status': 'SUCCESS', 'response': '完成', 'denied_actions': []}}))
            return 0, False, ''

        orig_mark = agyrun.mark_decision_refs

        def spy_mark(refs_arg, **kw):
            delivered_after_first.append((list(refs_arg), kw))
            return orig_mark(refs_arg, **kw)

        with mock.patch.object(decide, '_push'), \
                mock.patch.object(agyrun, 'mark_decision_refs', side_effect=spy_mark), \
                mock.patch.object(ext, 'agy_stream_turn', side_effect=fake_agy_turn):
            self.assertEqual(agyrun.run_loop('app', now=610.0), 0)
        self.assertEqual(len(seen_agy), 2)
        self.assertNotIn('他选了：A', seen_agy[0])
        self.assertNotIn('——以下为本轮需继续落实的拍板回话原文——', seen_agy[0])
        self.assertIn('他选了：B', seen_agy[1])
        # 只有第二封真拍板回话触发了 mark_decision_refs，剥离后的补信不再算拍板回话
        self.assertEqual(len(delivered_after_first), 1)
        self.assertEqual(delivered_after_first[0][1].get('ref_ts'), {'app-1': 400.0})

        # 2. agyrun 投递口兜底（未经过 _drop_stale_pending_decisions 直接进入 run_loop 时，同样剥离过期拍板原文与 ref/ref_ts）
        self._put_decision('app-2', 'app', choice='A', ts=100.0)
        raw_follow = ('【系统自动补信】刚才那一轮因动作（Bash）被自动拒绝。请换不需要人工确认的做法收尾。'
                      '\n\n——以下为本轮需继续落实的拍板回话原文——\n'
                      + decide._delivery_text([decide._read(decide._item_path('app-2'))]))
        direct_f = mail.enqueue('app', raw_follow, sender='系统', kind='decide',
                                ref=['app-2'], ref_ts={'app-2': 100.0}, now=700.0, followup=True)
        self._put_decision('app-2', 'app', choice='C', ts=500.0)
        seen_agy.clear()
        with mock.patch.object(decide, '_push'), \
                mock.patch.object(ext, 'agy_stream_turn', side_effect=fake_agy_turn):
            self.assertEqual(agyrun.run_loop('app', now=710.0), 0)
        self.assertEqual(len(seen_agy), 1)
        self.assertIn('【系统自动补信】', seen_agy[0])
        self.assertNotIn('——以下为本轮需继续落实的拍板回话原文——', seen_agy[0])
        self.assertNotIn('他选了：A', seen_agy[0])
        self.assertFalse(decide._read(decide._item_path('app-2')).get('delivered'))
        done_doc = json.loads((paths.mail_dir('app') / 'done' / direct_f.name).read_text(encoding='utf-8'))
        self.assertIsNone(done_doc.get('ref'))
        self.assertIsNone(done_doc.get('ref_ts'))

        # 3. mail.deliver_tick 投递给 Claude 口兜底（mail.py:673）：同样剥离过期拍板原文与 ref/ref_ts，不投过期原文且不误标送达
        self._put_decision('food-1', 'food', choice='A', ts=100.0)
        food_follow = ('【系统自动补信】刚才那一轮因动作（Bash）被自动拒绝。请换不需要人工确认的做法收尾。'
                       '\n\n——以下为本轮需继续落实的拍板回话原文——\n'
                       + decide._delivery_text([decide._read(decide._item_path('food-1'))]))
        mail.enqueue('food', food_follow, sender='系统', kind='decide',
                     ref=['food-1'], ref_ts={'food-1': 100.0}, now=800.0, followup=True)
        self._put_decision('food-1', 'food', choice='B', ts=500.0)
        seen_claude = []

        def fake_restart_idle(person, prompt=''):
            seen_claude.append(prompt)
            return 'woke', '已叫醒'

        with mock.patch.object(decide, '_push'), \
                mock.patch.object(call, 'restart_idle', side_effect=fake_restart_idle):
            acts = mail.deliver_tick(now=810.0)
        self.assertIn(('claude-deliver', 'food'), acts)
        self.assertEqual(len(seen_claude), 1)
        self.assertIn('【系统自动补信】', seen_claude[0])
        self.assertNotIn('——以下为本轮需继续落实的拍板回话原文——', seen_claude[0])
        self.assertNotIn('他选了：A', seen_claude[0])
        self.assertFalse(decide._read(decide._item_path('food-1')).get('delivered'))

    def test_r3_imp3_agy_interactive_sigint_handler_and_exit_prompt(self):
        import fcntl
        import signal
        import sys
        orig_handler = signal.getsignal(signal.SIGINT)
        sentinel_called = []

        def custom_handler(signum, frame):
            sentinel_called.append(signum)

        signal.signal(signal.SIGINT, custom_handler)
        self.addCleanup(signal.signal, signal.SIGINT, orig_handler)

        # 1. 调用期间父进程 SIGINT 处理器不是默认的（也不是 SIG_IGN），返回及异常退出后均恢复原处理器
        seen_parent_handlers = []

        def fake_call_ok(argv, **kw):
            h = signal.getsignal(signal.SIGINT)
            seen_parent_handlers.append(h)
            self.assertTrue(callable(h))
            self.assertNotEqual(h, custom_handler)
            self.assertNotEqual(h, signal.default_int_handler)
            self.assertNotEqual(h, signal.SIG_DFL)
            self.assertNotEqual(h, signal.SIG_IGN)
            return 0

        with mock.patch.object(ext.subprocess, 'call', side_effect=fake_call_ok):
            self.assertEqual(ext.agy_interactive(self.tmp, 'gemini-4-neon-xhigh', '5b140000-1111-4222-8333-000000000303'), 0)
        self.assertEqual(len(seen_parent_handlers), 1)
        self.assertEqual(signal.getsignal(signal.SIGINT), custom_handler)

        with mock.patch.object(ext.subprocess, 'call', side_effect=OSError('boom')):
            with self.assertRaises(OSError):
                ext.agy_interactive(self.tmp, 'gemini-4-neon-xhigh', '5b140000-1111-4222-8333-000000000303')
        self.assertEqual(signal.getsignal(signal.SIGINT), custom_handler)

        # 2. 真实小 python 子进程验证：子进程 exec 后拿到默认处理（SIG_DFL），且父进程收到 SIGINT 时不抛异常、不杀子进程、照实返回退出码
        probe_out = self.tmp / 'sigint_probe.json'
        fake_agy_py = self.tmp / 'fake_agy_sigint.py'
        fake_agy_py.write_text(
            '#!%s\n'
            'import json, os, signal, sys, time\n'
            'h = signal.getsignal(signal.SIGINT)\n'
            'is_default = (h is signal.default_int_handler and h != signal.SIG_IGN)\n'
            'os.kill(os.getppid(), signal.SIGINT)\n'
            'time.sleep(0.05)\n'
            'with open(%r, "w", encoding="utf-8") as f:\n'
            '    json.dump({"is_default": is_default, "repr": repr(h), "argv": sys.argv[1:]}, f)\n'
            'sys.exit(int(os.environ.get("TEST_CHILD_RC", "0")))\n'
            % (sys.executable, str(probe_out)),
            encoding='utf-8',
        )
        fake_agy_py.chmod(0o755)
        with mock.patch.dict(os.environ, {'COMPANY_AGY': str(fake_agy_py), 'TEST_CHILD_RC': '0'}):
            rc0 = ext.agy_interactive(self.tmp, 'gemini-4-neon-xhigh', '5b140000-1111-4222-8333-000000000303')
        self.assertEqual(rc0, 0)
        self.assertEqual(sentinel_called, [])
        self.assertEqual(signal.getsignal(signal.SIGINT), custom_handler)
        probe_doc = json.loads(probe_out.read_text(encoding='utf-8'))
        self.assertTrue(probe_doc['is_default'], probe_doc)

        with mock.patch.dict(os.environ, {'COMPANY_AGY': str(fake_agy_py), 'TEST_CHILD_RC': '7'}):
            rc7 = ext.agy_interactive(self.tmp, 'gemini-4-neon-xhigh', '5b140000-1111-4222-8333-000000000303')
        self.assertEqual(rc7, 7)
        self.assertEqual(signal.getsignal(signal.SIGINT), custom_handler)

        # 3. agyrun.py / pane.py 给人看的说明改为「退出 agy 后自动回到这里」，不写具体按键
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000303'),
        ))
        lp = agyrun._lock_path('app')
        lp.parent.mkdir(parents=True, exist_ok=True)
        with open(str(lp), 'a') as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lines_p, _, _ = pane.plan(roster.by_id(roster.load(), 'app'), {'by_sid': {}, 'all': [], 'assists': []}, None)
        joined_p = '\n'.join(lines_p)
        self.assertIn('退出 Agy 后自动回到这里', joined_p)
        self.assertNotIn('Ctrl+C', joined_p)

    def test_r3_minor1_grace_check_uses_fresh_wall_time_instead_of_caller_now(self):
        self.fake_home()
        sid1 = '5b140000-1111-4222-8333-000000000311'
        new_claude_sid = 'ab12cd34-0000-4000-8000-000000000312'
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1, claude_model='claude-fable-5-2'),
        ))
        self.fake('agents.json', json.dumps([{'kind': 'background', 'id': 'ab12cd34', 'sessionId': new_claude_sid}]))

        # takeover 开头取了 stale_now（比该岗位上一轮刚结束的 last_turn_at 早 8 秒），宽限判断必须用现取的 time.time()
        real_now = time.time()
        stale_now = real_now - 10.0
        agyrun.update_state('app', last_turn_at=real_now - 2.0, last_turn_sid=sid1)

        mono = [2000.0]
        sleeps = []

        def fake_sleep(sec):
            sleeps.append(sec)
            mono[0] += float(sec)

        seq = [{sid1}, set()]
        with mock.patch.object(agyrun.time, 'monotonic', side_effect=lambda: mono[0]), \
                mock.patch.object(agyrun.time, 'sleep', side_effect=fake_sleep), \
                mock.patch.object(ext, 'agy_active_conversations', side_effect=lambda: seq.pop(0)), \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            code, msg = takeover.run(['claude', '--only', 'App 开发部'], now=stale_now)
        self.assertEqual(code, 0, msg)
        self.assertEqual(len(sleeps), 1, msg)
        self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Claude', msg)
        self.assertNotIn(agyrun.SKIPPED_BACK, str(agyrun.read_state('app').get('last_error') or ''))

    def test_r3_minor2_legacy_quota_without_bucket_releases_and_empty_pid_keeps_consistency(self):
        from pathlib import Path
        sid1 = '5b140000-1111-4222-8333-000000000321'
        settings = Path(os.environ['COMPANY_AGY_SETTINGS'])
        settings.write_text(json.dumps({'model': 'Gemini 4 Neon (XHigh)'}), encoding='utf-8')
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1),
            roster.by_id(d, 'app').pop('model', None),
        ))
        t_now = time.time()
        old_rst = t_now + 7200
        # 构造上线前遗留的旧停摆状态（无 quota_bucket、无 quota_pid）以及被推迟的信
        agyrun.write_state('app', {'last_state': 'quota', 'quota_reset': old_rst, 'last_error': '额度用完'})
        m_path = mail.enqueue('app', '旧停摆期间积压的信', sender='老板', now=t_now)
        m_doc = json.loads(m_path.read_text(encoding='utf-8'))
        m_doc['due'] = old_rst
        mail._atomic_json(m_path, m_doc)

        # 1. target_pid 为空（不传 pid/person 且状态中无 quota_pid）：不单方面改内存 st，内存与落盘保持一致
        st_no_pid = agyrun.read_state('app')
        self.assertTrue(agyrun.quota_hold(st_no_pid, t_now + 10))
        self.assertEqual(st_no_pid.get('last_state'), agyrun.read_state('app').get('last_state'))
        self.assertEqual(st_no_pid.get('last_state'), 'quota')

        # 2. 即使换桶命中但 target_pid 为空：同样不能只改内存 st 不落盘
        agyrun.write_state('app', {'last_state': 'quota', 'quota_reset': old_rst,
                                   'quota_bucket': '3p', 'last_error': '额度用完'})
        st_bucket_no_pid = agyrun.read_state('app')
        self.assertTrue(agyrun.quota_hold(st_bucket_no_pid, t_now + 10))
        self.assertEqual(st_bucket_no_pid.get('last_state'), 'quota')
        self.assertEqual(st_bucket_no_pid.get('last_state'), agyrun.read_state('app').get('last_state'))

        # 3. 遇到没有 quota_bucket 字段的旧停摆状态（正常带 pid / deliver_tick）：放行并清掉 quota 状态、放出积压信
        agyrun.write_state('app', {'last_state': 'quota', 'quota_reset': old_rst, 'last_error': '额度用完'})
        st_legacy = agyrun.read_state('app')
        self.assertFalse(agyrun.quota_hold(st_legacy, t_now + 15, pid='app'))
        self.assertEqual(st_legacy.get('last_state'), 'ok')
        self.assertIsNone(st_legacy.get('quota_reset'))
        disk_st = agyrun.read_state('app')
        self.assertEqual(disk_st.get('last_state'), 'ok')
        self.assertIsNone(disk_st.get('quota_reset'))
        self.assertEqual(len(mail.pending_mails('app', due_before=t_now + 15)), 1)

    def test_r3_minor3_bucket_switch_releases_mails_before_clearing_quota_and_retries_on_failure(self):
        from pathlib import Path
        sid1 = '5b140000-1111-4222-8333-000000000331'
        settings = Path(os.environ['COMPANY_AGY_SETTINGS'])
        settings.write_text(json.dumps({'model': 'Claude Sonnet 5.5 (High)'}), encoding='utf-8')
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1),
            roster.by_id(d, 'app').pop('model', None),
        ))
        t_now = time.time()
        old_rst = t_now + 7200
        agyrun.update_state('app', last_state='quota', quota_reset=old_rst,
                            quota_bucket='gemini', quota_pid='app', last_error='额度用完')
        m_path = mail.enqueue('app', '换桶后待释放的信', sender='老板', now=t_now)
        m_doc = json.loads(m_path.read_text(encoding='utf-8'))
        m_doc['due'] = old_rst
        m_doc['quota_due'] = old_rst
        mail._atomic_json(m_path, m_doc)

        # 1. mail_lock 抛 OSError 时：放信失败不清 quota 状态，保持停摆等下一拍再试
        st1 = agyrun.read_state('app')
        with mock.patch.object(mail, 'mail_lock', side_effect=OSError('disk full lock')):
            self.assertTrue(agyrun.quota_hold(st1, t_now + 10, pid='app'))
        self.assertEqual(st1.get('last_state'), 'quota')
        self.assertEqual(agyrun.read_state('app').get('last_state'), 'quota')
        self.assertEqual(mail.pending_mails('app', due_before=t_now + 10), [])

        # 2. _atomic_json 写信失败时：同样不清 quota 状态，下一拍还能进清理分支重试
        st2 = agyrun.read_state('app')
        with mock.patch.object(mail, '_atomic_json', side_effect=OSError('disk full write')):
            self.assertTrue(agyrun.quota_hold(st2, t_now + 15, pid='app'))
        self.assertEqual(st2.get('last_state'), 'quota')
        self.assertEqual(agyrun.read_state('app').get('last_state'), 'quota')
        self.assertEqual(mail.pending_mails('app', due_before=t_now + 15), [])

        # 3. 下一拍写盘恢复：严格「先放信、再清 quota 状态」，信到期且 quota 状态清干净
        order_seen = []
        orig_release = agyrun._release_quota_mails

        def spy_release(pid_arg, **kw):
            order_seen.append(('state_during_release', agyrun.read_state(pid_arg).get('last_state')))
            return orig_release(pid_arg, **kw)

        with mock.patch.object(agyrun, '_release_quota_mails', side_effect=spy_release), \
                mock.patch.object(ext, 'start_detached', return_value=4242) as sp:
            acts = mail.deliver_tick(now=t_now + 20)
        self.assertEqual(order_seen, [('state_during_release', 'quota')])
        self.assertEqual(agyrun.read_state('app').get('last_state'), 'ok')
        self.assertEqual(len(mail.pending_mails('app', due_before=t_now + 20)), 1)
        self.assertIn(('agy-run', 'app'), acts)
        self.assertEqual(sp.call_count, 1)

    def test_r3_minor4_tail_file_lines_checks_prev_byte_before_dropping_first_line(self):
        tlog = paths.agy_state_dir('app') / 'turns.log'
        tlog.parent.mkdir(parents=True, exist_ok=True)
        l1 = '第1行前置完整内容\n'.encode('utf-8')
        l2 = '第2行恰好对齐窗口起点\n'.encode('utf-8')
        l3 = '第3行末尾完整单行\n'.encode('utf-8')
        tlog.write_bytes(l1 + l2 + l3)

        # 1. start > 0 且 start-1 是 '\n'（多行窗口）：首行是完整行，不丢
        lines_multi, used_multi = agyrun._tail_file_lines(tlog, max_bytes=len(l2) + len(l3))
        self.assertEqual(used_multi, len(l2) + len(l3))
        self.assertEqual(lines_multi, ['第2行恰好对齐窗口起点', '第3行末尾完整单行'])

        # 2. start > 0 且 start-1 是 '\n'（单行窗口）：单行也是完整行而非残片，不丢
        lines_single, used_single = agyrun._tail_file_lines(tlog, max_bytes=len(l3))
        self.assertEqual(used_single, len(l3))
        self.assertEqual(lines_single, ['第3行末尾完整单行'])

        # 3. start > 0 且 start-1 不是 '\n'（多行窗口）：首行是残片，丢掉首行保留后续完整行
        lines_mid, _ = agyrun._tail_file_lines(tlog, max_bytes=len(l3) + 6)
        self.assertEqual(lines_mid, ['第3行末尾完整单行'])

        # 4. start > 0 且 start-1 不是 '\n'（单行残片窗口，R2-10 口径）：丢掉单行残片
        lines_frag, _ = agyrun._tail_file_lines(tlog, max_bytes=len(l3) - 3)
        self.assertEqual(lines_frag, [])

    def test_r3_minor5_non_blocking_grace_skip_on_default_and_tick_vs_20s_wait_on_manual_commands(self):
        self.fake_home()
        sid1 = '5b140000-1111-4222-8333-000000000351'
        new_claude_sid = 'ab12cd34-0000-4000-8000-000000000352'
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Claude'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1, claude_model='claude-fable-5-2'),
        ))
        self.fake('agents.json', json.dumps([{'kind': 'background', 'id': 'ab12cd34', 'sessionId': new_claude_sid}]))
        now_ts = time.time()
        agyrun.update_state('app', last_turn_at=now_ts - 3.0, last_turn_sid=sid1, last_state='ok', last_error='', failures=0)

        sleeps = []
        mono = [3000.0]

        def fake_sleep(sec):
            sleeps.append(sec)
            mono[0] += float(sec)

        # 1. 默认不等（wait_grace=False）：命中「刚跑完」立即返回临时跳过，不 sleep、不写 SKIPPED_BACK、不计失败
        with mock.patch.object(agyrun.time, 'monotonic', side_effect=lambda: mono[0]), \
                mock.patch.object(agyrun.time, 'sleep', side_effect=fake_sleep), \
                mock.patch.object(ext, 'agy_active_conversations', return_value={sid1}):
            b_state = agyrun.check_agy_conversation_busy('app', sid1)
            res_def, _ = agyrun.align_person('app', now=now_ts)
        self.assertEqual(sleeps, [])
        self.assertTrue(b_state)
        self.assertNotIn(b_state, ('active', 'uncertain'))
        self.assertEqual(res_def, 'skip')
        st_def = agyrun.read_state('app')
        self.assertEqual(st_def.get('last_state'), 'ok')
        self.assertEqual(st_def.get('last_error', ''), '')
        self.assertEqual(int(st_def.get('failures') or 0), 0)

        # 2. deliver_tick / _maybe_patrol_console 送信节拍不阻塞：命中「刚跑完」不 sleep、不写 SKIPPED_BACK、不计失败、不写 align_skip
        mail.enqueue('app', '节拍期间待送信', sender='老板', now=now_ts - 1.0)
        orig_align = agyrun.align_unlocked

        def race_align_to_claude(pid_arg, **kw):
            # 模拟 deliver_tick 持 mail-run.lock 进 align_person 后目标已切回 Claude，走到 check_agy_conversation_busy
            roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Claude'))
            return orig_align(pid_arg, **kw)

        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))
        with mock.patch.object(agyrun.time, 'monotonic', side_effect=lambda: mono[0]), \
                mock.patch.object(agyrun.time, 'sleep', side_effect=fake_sleep), \
                mock.patch.object(agyrun, 'align_unlocked', side_effect=race_align_to_claude), \
                mock.patch.object(ext, 'agy_active_conversations', return_value={sid1}):
            mail.deliver_tick(now=now_ts)
        self.assertEqual(sleeps, [])
        st_tick = agyrun.read_state('app')
        self.assertEqual(st_tick.get('align_skip', ''), '')
        self.assertNotIn(agyrun.SKIPPED_BACK, str(st_tick.get('last_error') or ''))
        self.assertEqual(int(st_tick.get('failures') or 0), 0)
        self.assertEqual(len(mail.pending_mails('app')), 1)

        # 3. 人手动命令（superclaude 换班 / 按 T 接替）显式传 wait_grace=True：同步等最多 20 秒复查收尾后成功切换
        seq_manual = [{sid1}, {sid1}, set()]
        with mock.patch.object(agyrun.time, 'monotonic', side_effect=lambda: mono[0]), \
                mock.patch.object(agyrun.time, 'sleep', side_effect=fake_sleep), \
                mock.patch.object(ext, 'agy_active_conversations', side_effect=lambda: seq_manual.pop(0)), \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            code_tk, msg_tk = takeover.run(['claude', '--only', 'App 开发部'], now=now_ts)
        self.assertEqual(code_tk, 0, msg_tk)
        self.assertEqual(len(sleeps), 2)
        self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Claude')

    def test_r3_minor6_drop_stale_pending_decisions_logs_actual_mark_and_move_outcome(self):
        self._put_decision('app-1', 'app', choice='A', ts=100.0)
        m1 = mail.enqueue('app', '旧拍板信 1', sender='拍板页', kind='decide',
                          ref=['app-1'], ref_ts={'app-1': 100.0}, now=200.0)
        self._put_decision('app-1', 'app', choice='B', ts=400.0)
        log_file = paths.cache_dir() / 'mail-failed.log'

        # 1. superseded 标记写失败（_atomic_json 抛 OSError）：不当成功，不移入 done/，日志不写「已挪进 done/」
        with mock.patch.object(mail, '_atomic_json', side_effect=OSError('no space for mark')):
            mail._drop_stale_pending_decisions('app', {'app-1': 400.0}, now=500.0)
        self.assertTrue(m1.is_file())
        self.assertFalse((paths.mail_dir('app') / 'done' / m1.name).exists())
        self.assertFalse(json.loads(m1.read_text(encoding='utf-8')).get('superseded'))
        log1 = log_file.read_text(encoding='utf-8')
        self.assertNotIn('已挪进 done/', log1)
        self.assertIn('superseded', log1)

        # 2. superseded 标记写成功，但 _move_unlocked 返回 None（挪不动）：日志如实写挪进 done/ 失败，不写「已挪进 done/」
        log_file.unlink(missing_ok=True)
        with mock.patch.object(mail, '_move_unlocked', return_value=None):
            mail._drop_stale_pending_decisions('app', {'app-1': 400.0}, now=510.0)
        self.assertTrue(m1.is_file())
        self.assertTrue(json.loads(m1.read_text(encoding='utf-8')).get('superseded'))
        log2 = log_file.read_text(encoding='utf-8')
        self.assertNotIn('已挪进 done/', log2)
        self.assertIn(str(m1), log2)

        # 3. 写标记与挪进 done/ 均成功：日志写「已挪进 done/」
        log_file.unlink(missing_ok=True)
        mail._drop_stale_pending_decisions('app', {'app-1': 400.0}, now=520.0)
        archived = paths.mail_dir('app') / 'done' / m1.name
        self.assertTrue(archived.is_file())
        self.assertTrue(json.loads(archived.read_text(encoding='utf-8')).get('superseded'))
        log3 = log_file.read_text(encoding='utf-8')
        self.assertIn('已挪进 done/', log3)
        self.assertIn(str(archived), log3)

    def test_r4_imp1_open_interactive_treats_sigint_exit_codes_as_user_exit(self):
        import signal
        import sys
        self.fake_home()
        sid1 = '5b140000-1111-4222-8333-000000000401'
        new_claude_sid = 'ab12cd34-0000-4000-8000-000000000402'

        # 1. ext.agy_interactive 仍照实返回 -SIGINT (-2) 与 130
        fake_agy_py = self.tmp / 'fake_agy_r4_sigint.py'
        fake_agy_py.write_text(
            '#!%s\n'
            'import os, signal, sys\n'
            'mode = os.environ.get("TEST_SIGINT_MODE", "sig")\n'
            'if mode == "sig":\n'
            '    os.kill(os.getpid(), signal.SIGINT)\n'
            'sys.exit(int(mode))\n'
            % sys.executable,
            encoding='utf-8',
        )
        fake_agy_py.chmod(0o755)
        with mock.patch.dict(os.environ, {'COMPANY_AGY': str(fake_agy_py), 'TEST_SIGINT_MODE': 'sig'}):
            self.assertEqual(ext.agy_interactive(self.tmp, 'gemini-4-neon-xhigh', sid1), -signal.SIGINT)
        with mock.patch.dict(os.environ, {'COMPANY_AGY': str(fake_agy_py), 'TEST_SIGINT_MODE': '130'}):
            self.assertEqual(ext.agy_interactive(self.tmp, 'gemini-4-neon-xhigh', sid1), 130)

        # 2. open_interactive 遇到 -SIGINT (-2)：不写异常退出 open_note、清暂停/quota、放 quota_due 信、轮末换班照常
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1, claude_model='claude-fable-5-2'),
        ))
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        t_now = time.time()
        old_rst = t_now + 7200
        m_q = mail.enqueue('app', '被额度推迟的信', sender='老板', now=t_now)
        m_q_doc = json.loads(m_q.read_text(encoding='utf-8'))
        m_q_doc['due'] = old_rst
        m_q_doc['quota_due'] = old_rst
        mail._atomic_json(m_q, m_q_doc)
        agyrun.update_state('app', paused=True, failures=2, last_state='quota', last_error='额度用完',
                            quota_reset=old_rst, quota_bucket='gemini', handoff_after_turn=True)

        handoff_calls = []
        with mock.patch('builtins.print'), \
                mock.patch.object(ext, 'start_detached', return_value=4242), \
                mock.patch.object(handoff, 'run', side_effect=lambda *a, **kw: (handoff_calls.append((a, kw)), (0, '已换班'))[1]), \
                mock.patch.object(ext, 'agy_interactive', return_value=-signal.SIGINT):
            rc_sig = agyrun.open_interactive('app')

        self.assertEqual(rc_sig, 0)
        self.assertEqual(agyrun.take_open_note('app'), '')
        st_sig = agyrun.read_state('app')
        self.assertFalse(st_sig.get('paused'))
        self.assertEqual(st_sig.get('failures'), 0)
        self.assertEqual(st_sig.get('last_state'), 'ok')
        self.assertEqual(st_sig.get('last_error'), '')
        self.assertIsNone(st_sig.get('quota_reset'))
        self.assertEqual(st_sig.get('quota_bucket'), '')
        self.assertFalse(st_sig.get('handoff_after_turn'))
        self.assertEqual(len(handoff_calls), 1)
        released_doc = json.loads(m_q.read_text(encoding='utf-8'))
        self.assertNotIn('quota_due', released_doc)
        self.assertLessEqual(released_doc['due'], time.time() + 1)

        # 3. open_interactive 遇到 130：同样按人主动退出处理，且目标引擎已改为 Claude 时轮末对齐照常执行
        for f, _ in mail.pending_mails('app'):
            f.unlink()
        m_q2 = mail.enqueue('app', '第二封被额度推迟的信', sender='老板', now=t_now)
        m_q2_doc = json.loads(m_q2.read_text(encoding='utf-8'))
        m_q2_doc['due'] = old_rst
        m_q2_doc['quota_due'] = old_rst
        mail._atomic_json(m_q2, m_q2_doc)
        agyrun.update_state('app', paused=True, failures=2, last_state='quota', last_error='额度用完',
                            quota_reset=old_rst, quota_bucket='gemini')
        self.fake('agents.json', json.dumps([{'kind': 'background', 'id': 'ab12cd34', 'sessionId': new_claude_sid}]))

        def inter_130_and_switch_target(*_a, **_kw):
            roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Claude'))
            return 130

        with mock.patch('builtins.print'), \
                mock.patch.object(ext, 'start_detached', return_value=4242), \
                mock.patch.object(ext, 'agy_interactive', side_effect=inter_130_and_switch_target):
            rc_130 = agyrun.open_interactive('app')

        self.assertEqual(rc_130, 0)
        self.assertEqual(agyrun.take_open_note('app'), '')
        st_130 = agyrun.read_state('app')
        self.assertFalse(st_130.get('paused'))
        self.assertEqual(st_130.get('failures'), 0)
        self.assertEqual(st_130.get('last_state'), 'ok')
        self.assertIsNone(st_130.get('quota_reset'))
        self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Claude')
        released_doc2 = json.loads(m_q2.read_text(encoding='utf-8'))
        self.assertNotIn('quota_due', released_doc2)
        self.assertLessEqual(released_doc2['due'], time.time() + 1)

    def test_r4_minor1_manual_quota_clear_releases_mails_first_and_keeps_quota_on_failure(self):
        self.fake_home()
        sid1 = '5b140000-1111-4222-8333-000000000411'
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1),
        ))
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        t_now = time.time()
        old_rst = t_now + 7200

        # 1. clear_pause：先 _release_quota_mails，失败时保留 quota 状态待下次重试，成功时先放信再清状态
        m1 = mail.enqueue('app', '重连待释放的额度信', sender='老板', now=t_now)
        m1_doc = json.loads(m1.read_text(encoding='utf-8'))
        m1_doc['due'] = old_rst
        m1_doc['quota_due'] = old_rst
        mail._atomic_json(m1, m1_doc)
        agyrun.update_state('app', paused=True, failures=2, last_state='quota',
                            quota_reset=old_rst, quota_bucket='gemini', quota_pid='app', last_error='额度用完')

        with mock.patch.object(mail, 'mail_lock', side_effect=OSError('disk full lock')):
            agyrun.clear_pause('app')
        st_lock_fail = agyrun.read_state('app')
        self.assertEqual(st_lock_fail.get('last_state'), 'quota')
        self.assertEqual(st_lock_fail.get('quota_reset'), old_rst)
        self.assertEqual(st_lock_fail.get('quota_bucket'), 'gemini')
        self.assertFalse(st_lock_fail.get('paused'))
        self.assertEqual(st_lock_fail.get('failures'), 0)
        self.assertEqual(mail.pending_mails('app', due_before=t_now + 10), [])

        with mock.patch.object(mail, '_atomic_json', side_effect=OSError('disk full write')):
            agyrun.clear_pause('app')
        st_write_fail = agyrun.read_state('app')
        self.assertEqual(st_write_fail.get('last_state'), 'quota')
        self.assertEqual(st_write_fail.get('quota_reset'), old_rst)
        self.assertEqual(st_write_fail.get('quota_bucket'), 'gemini')

        order_clear = []
        orig_release = agyrun._release_quota_mails

        def spy_release_clear(pid_arg, **kw):
            order_clear.append(agyrun.read_state(pid_arg).get('last_state'))
            return orig_release(pid_arg, **kw)

        with mock.patch.object(agyrun, '_release_quota_mails', side_effect=spy_release_clear):
            agyrun.clear_pause('app')
        self.assertEqual(order_clear, ['quota'])
        st_cleared = agyrun.read_state('app')
        self.assertEqual(st_cleared.get('last_state'), 'ok')
        self.assertIsNone(st_cleared.get('quota_reset'))
        self.assertEqual(st_cleared.get('quota_bucket'), '')
        self.assertEqual(len(mail.pending_mails('app', due_before=time.time() + 1)), 1)
        m1.unlink()

        # 2. open_interactive 正常退出收尾：同样先 _release_quota_mails，失败时保留 quota 状态（但清 holder/暂停），下次再试可恢复
        m2 = mail.enqueue('app', '对话位退出待释放的额度信', sender='老板', now=t_now)
        m2_doc = json.loads(m2.read_text(encoding='utf-8'))
        m2_doc['due'] = old_rst
        m2_doc['quota_due'] = old_rst
        mail._atomic_json(m2, m2_doc)
        agyrun.update_state('app', paused=True, failures=2, last_state='quota',
                            quota_reset=old_rst, quota_bucket='gemini', quota_pid='app', last_error='额度用完')

        with mock.patch('builtins.print'), \
                mock.patch.object(ext, 'start_detached', return_value=4242), \
                mock.patch.object(ext, 'agy_interactive', return_value=0), \
                mock.patch.object(mail, '_atomic_json', side_effect=OSError('disk full on exit')):
            self.assertEqual(agyrun.open_interactive('app'), 0)

        st_open_fail = agyrun.read_state('app')
        self.assertEqual(st_open_fail.get('holder'), '')
        self.assertFalse(st_open_fail.get('paused'))
        self.assertEqual(st_open_fail.get('failures'), 0)
        self.assertEqual(st_open_fail.get('last_state'), 'quota')
        self.assertEqual(st_open_fail.get('quota_reset'), old_rst)
        self.assertEqual(st_open_fail.get('quota_bucket'), 'gemini')
        self.assertEqual(mail.pending_mails('app', due_before=t_now + 10), [])

        order_open = []

        def spy_release_open(pid_arg, **kw):
            order_open.append(agyrun.read_state(pid_arg).get('last_state'))
            return orig_release(pid_arg, **kw)

        with mock.patch('builtins.print'), \
                mock.patch.object(ext, 'start_detached', return_value=4242), \
                mock.patch.object(ext, 'agy_interactive', return_value=0), \
                mock.patch.object(agyrun, '_release_quota_mails', side_effect=spy_release_open):
            self.assertEqual(agyrun.open_interactive('app'), 0)

        self.assertEqual(order_open, ['quota'])
        st_open_ok = agyrun.read_state('app')
        self.assertEqual(st_open_ok.get('last_state'), 'ok')
        self.assertIsNone(st_open_ok.get('quota_reset'))
        self.assertEqual(st_open_ok.get('quota_bucket'), '')
        self.assertEqual(len(mail.pending_mails('app', due_before=time.time() + 1)), 1)

    def test_r4_minor2_call_passes_wait_grace_true_when_aligning_target(self):
        self.fake_home()
        sid1 = '5b140000-1111-4222-8333-000000000421'
        new_claude_sid = 'ab12cd34-0000-4000-8000-000000000422'
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Claude'),
            roster.by_id(d, 'app-3d').update(engine='Agy', sid=sid1, claude_model='sonnet'),
        ))
        self.fake('agents.json', json.dumps([{'kind': 'background', 'id': 'ab12cd34', 'sessionId': new_claude_sid}]))
        now_ts = time.time()
        agyrun.update_state('app-3d', last_turn_at=now_ts - 3.0, last_turn_sid=sid1,
                            last_state='ok', last_error='', failures=0)

        sleeps = []
        mono = [4000.0]

        def fake_sleep(sec):
            sleeps.append(sec)
            mono[0] += float(sec)

        seq = [{sid1}, {sid1}, set()]
        with mock.patch.object(agyrun.time, 'monotonic', side_effect=lambda: mono[0]), \
                mock.patch.object(agyrun.time, 'sleep', side_effect=fake_sleep), \
                mock.patch.object(ext, 'agy_active_conversations', side_effect=lambda: seq.pop(0)), \
                mock.patch.object(ext, 'bg_wake', return_value='job-422') as bw, \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            code, msg = call.call('App 开发部/美术', '导出 USDZ。验收：ls out.usdz')

        self.assertEqual(code, 0, msg)
        self.assertEqual(len(sleeps), 2)
        p_after = roster.by_id(roster.load(), 'app-3d')
        self.assertEqual(p_after.get('engine'), 'Claude')
        self.assertEqual(p_after.get('sid'), new_claude_sid)
        self.assertEqual(bw.call_count, 1)

    def test_r4_minor3_deliver_tick_stale_followup_write_error_skips_and_retries_next_tick(self):
        self.fake_home()
        self._put_decision('food-1', 'food', choice='A', ts=100.0)
        food_follow = ('【系统自动补信】刚才那一轮因动作（Bash）被自动拒绝。请换不需要人工确认的做法收尾。'
                       '\n\n——以下为本轮需继续落实的拍板回话原文——\n'
                       + decide._delivery_text([decide._read(decide._item_path('food-1'))]))
        f_follow = mail.enqueue('food', food_follow, sender='系统', kind='decide',
                                ref=['food-1'], ref_ts={'food-1': 100.0}, now=800.0, followup=True)
        f_normal = mail.enqueue('food', '普通到期工作信', sender='老板', now=801.0)
        self._put_decision('food-1', 'food', choice='B', ts=500.0)

        seen_claude = []

        def fake_restart_idle(person, prompt=''):
            seen_claude.append((person['id'], prompt))
            return 'woke', '已叫醒'

        # 1. _atomic_json 写盘抛 OSError：deliver_tick 不抛异常中断、不投过期拍板原文，补信留 pending，其余信照常送达
        with mock.patch.object(decide, '_push'), \
                mock.patch.object(mail, '_atomic_json', side_effect=OSError('disk full')), \
                mock.patch.object(call, 'restart_idle', side_effect=fake_restart_idle):
            acts1 = mail.deliver_tick(now=810.0)

        self.assertIn(('claude-deliver', 'food'), acts1)
        self.assertEqual(seen_claude, [('food', '普通到期工作信')])
        self.assertTrue(f_follow.is_file())
        self.assertTrue((paths.mail_dir('food') / 'done' / f_normal.name).is_file())
        still_pending_doc = json.loads(f_follow.read_text(encoding='utf-8'))
        self.assertEqual(still_pending_doc.get('ref_ts'), {'food-1': 100.0})

        # 2. 下一拍写盘恢复：成功剥离过期拍板原文并投递补信提醒部分
        seen_claude.clear()
        with mock.patch.object(decide, '_push'), \
                mock.patch.object(call, 'restart_idle', side_effect=fake_restart_idle):
            acts2 = mail.deliver_tick(now=820.0)

        self.assertIn(('claude-deliver', 'food'), acts2)
        self.assertEqual(len(seen_claude), 1)
        self.assertIn('【系统自动补信】', seen_claude[0][1])
        self.assertNotIn('——以下为本轮需继续落实的拍板回话原文——', seen_claude[0][1])
        self.assertNotIn('他选了：A', seen_claude[0][1])
        self.assertFalse(decide._read(decide._item_path('food-1')).get('delivered'))

    def test_r4_minor4_drop_stale_pending_decisions_logs_when_followup_strip_write_fails(self):
        self.fake_home()
        self._put_decision('app-1', 'app', choice='A', ts=100.0)
        follow_txt = ('【系统自动补信】刚才那一轮因动作（Bash）被自动拒绝。请换不需要人工确认的做法收尾。'
                      '\n\n——以下为本轮需继续落实的拍板回话原文——\n'
                      + decide._delivery_text([decide._read(decide._item_path('app-1'))]))
        f_up = mail.enqueue('app', follow_txt, sender='系统', kind='decide',
                            ref=['app-1'], ref_ts={'app-1': 100.0}, now=200.0, followup=True)
        self._put_decision('app-1', 'app', choice='B', ts=400.0)
        log_file = paths.cache_dir() / 'mail-failed.log'
        person = roster.by_id(roster.load(), 'app')

        with mock.patch.object(mail, '_atomic_json', side_effect=OSError('no space for strip')):
            mail._drop_stale_pending_decisions('app', {'app-1': 400.0}, person=person, now=500.0)

        self.assertTrue(f_up.is_file())
        self.assertFalse((paths.mail_dir('app') / 'done' / f_up.name).exists())
        self.assertTrue(log_file.is_file())
        log_txt = log_file.read_text(encoding='utf-8')
        self.assertIn('补信剥离过期拍板原文写盘失败，仍留信箱', log_txt)
        self.assertIn('no space for strip', log_txt)
        self.assertIn(str(f_up), log_txt)

        # 写盘恢复后正常剥离落盘，不再新增失败日志
        log_file.unlink(missing_ok=True)
        mail._drop_stale_pending_decisions('app', {'app-1': 400.0}, person=person, now=510.0)
        self.assertFalse(log_file.exists())
        stripped_doc = json.loads(f_up.read_text(encoding='utf-8'))
        self.assertNotIn('——以下为本轮需继续落实的拍板回话原文——', stripped_doc['text'])
        self.assertIsNone(stripped_doc.get('ref'))
        self.assertIsNone(stripped_doc.get('ref_ts'))

    def test_long_first_handover_turn_starts_reconcile_hold_window_from_turn_end(self):
        self.fake_home()
        sid1 = '5b140000-1111-4222-8333-000000000909'
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.set_agy_sid(d, 'app', None),
            roster.by_id(d, 'app').update(engine='Agy'),
        ))
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        agyrun.prev_full_file('app').parent.mkdir(parents=True, exist_ok=True)
        agyrun.prev_full_file('app').write_text('旧对话全文\n', encoding='utf-8')
        clock = [1000.0]
        agyrun.update_state('app', handover_stage='wait_turn', handover_id='hid909', handover_at=clock[0])
        mail.enqueue('app', '【引擎接替交接】第一轮写清单', sender='系统交接', kind='handover', now=clock[0])
        biz = mail.enqueue('app', '积压的普通业务信', sender='员工', kind='mail', now=clock[0] + 1)

        turns_ran = []
        def slow_first_turn(prompt, cwd, model_id, timeout, sid=None, on_line=None, allow_slash=False):
            turns_ran.append(prompt)
            # 模拟交接第一轮写了 11 分钟（660s > 300s RECONCILE_HOLD_SECONDS）
            clock[0] += 660.0
            if on_line:
                on_line(json.dumps({'event': 'init', 'conversation_id': sid1}))
                on_line(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'conversation_id': sid1}}))
            return 0, False, ''

        with mock.patch.object(agyrun.time, 'time', side_effect=lambda: clock[0]), \
                mock.patch.object(ext, 'agy_stream_turn', side_effect=slow_first_turn), \
                mock.patch.object(agyrun, 'launch_reconcile_worker', return_value=True):
            agyrun.run_loop('app')

        # 第一轮跑完后 start_reconcile 必须按结束时刻 1660.0 起算 300s 对账等待窗，绝不能立刻出队普通业务信！
        self.assertEqual(len(turns_ran), 1)
        self.assertTrue(biz.is_file())
        st = agyrun.read_state('app')
        self.assertEqual(st.get('handover_stage'), 'reconciling')
        self.assertEqual(st.get('reconcile_started_at'), 1660.0)



















