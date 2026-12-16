"""第三段（第二期 + 第三期）审查修复回归测试：每条严重/重要/顺手修均用真实文件、真实锁与假命令验证。"""
import json
import os
import time

from company import org, paths, roster, selfcheck, tui
from tests.helpers import REPO, Case

BIN = str(REPO / 'bin' / 'superclaude')


class TestSeg3GroupATuiAndSelfcheck(Case):
    def setUp(self):
        super().setUp()
        self.mem = self.tmp / 'memory'
        self.mem.mkdir(parents=True, exist_ok=True)
        (self.mem / 'MEMORY.md').write_text('# 记忆\n', encoding='utf-8')
        self.addCleanup(self._restore, {'COMPANY_MEMORY': os.environ.get('COMPANY_MEMORY')})
        os.environ['COMPANY_MEMORY'] = str(self.mem)
        self.fake('agents.json', '[]')
        paths.usage_file().write_text('{}', encoding='utf-8')
        roster.load()
        hb = paths.cache_dir() / 'tui-heartbeat'
        hb.parent.mkdir(parents=True, exist_ok=True)
        hb.touch(exist_ok=True)

    def _setup_claude_full_and_agy_ok(self, now):
        paths.claude_config().write_text(json.dumps({'oauthAccount': {
            'organizationUuid': 'org-1', 'organizationName': '主力组织', 'organizationType': 'claude_max',
        }}), encoding='utf-8')
        paths.usage_file().write_text(json.dumps({'rate_limits': {
            'five_hour': {'used_percentage': 98, 'resets_at': now + 7200},
            'seven_day': {'used_percentage': 40, 'resets_at': now + 86400},
        }}), encoding='utf-8')
        paths.agy_usage_file().write_text(json.dumps({
            'fetched_at': now,
            'usage': {'gemini': {'five_hour': {'percent': 10, 'reset': '2099-12-31T00:00:00Z'}}, '3p': {}},
        }), encoding='utf-8')
        org.observe(now, {'five': (98, now + 7200), 'week': (40, now + 86400), 'age': 1, 'mtime': now})

    def test_01_t_key_two_step_confirm_escape_immunity_and_finite_switchback(self):
        now = time.time()
        self._setup_claude_full_and_agy_ok(now)
        st = tui.State(me='zongkong', size=(36, 40))
        tui.refresh(st)
        self.assertIn('按 T', tui.bottom_notice(st, now=now))

        # 1. 转义序列与多字节粘贴绝不触发 takeover
        self.assertEqual(tui.parse_input(b'\x1b[8;40;120t'), [])
        self.assertEqual(tui.parse_input(b'\x1b]0;window title T\x07'), [])
        for pasted in (b'git status', b'TT', b'tt'):
            acts = [a for ev in tui.parse_input(pasted) for a in tui.on_event(st, ev, now=now)]
            self.assertEqual(acts, [], pasted)

        # 2. 第一次按 T 只进入确认态，不直接执行
        acts1 = [a for ev in tui.parse_input(b'T') for a in tui.on_event(st, ev, now=now)]
        self.assertEqual(acts1, [])
        confirm_bar = tui.bottom_notice(st, now=now + 1)
        self.assertIn('再按一次 T 确认', confirm_bar)
        self.assertIn('其它键取消', confirm_bar)

        # 3. 其它键立刻取消确认态
        for ev in tui.parse_input(b'n'):
            tui.on_event(st, ev, now=now + 2)
        self.assertNotIn('再按一次 T 确认', tui.bottom_notice(st, now=now + 2))

        # 4. 超过 5 秒自动失效：第 6 秒再按 T 只是重新进入第一步确认
        for ev in tui.parse_input(b'T'):
            self.assertEqual(tui.on_event(st, ev, now=now + 3), [])
        acts_late = [a for ev in tui.parse_input(b'T') for a in tui.on_event(st, ev, now=now + 9)]
        self.assertEqual(acts_late, [])

        # 5. 5 秒内第二次按 T 才真正返回 ('takeover', 'agy')
        acts_ok = [a for ev in tui.parse_input(b'T') for a in tui.on_event(st, ev, now=now + 11)]
        self.assertEqual(acts_ok, [('takeover', 'agy')])

        # 6. Agy 模式下 Claude 恢复：刚恢复时提示换回，超过窗口期后不再常驻防误触
        roster.update(lambda d: d.update(engine='Agy'))
        tui.refresh(st)
        t_rec = now + 10000
        paths.usage_file().write_text(json.dumps({'rate_limits': {
            'five_hour': {'used_percentage': 5, 'resets_at': t_rec + 18000},
            'seven_day': {'used_percentage': 40, 'resets_at': t_rec + 86400},
        }}), encoding='utf-8')
        org.observe(t_rec, {'five': (5, t_rec + 18000), 'week': (40, t_rec + 86400), 'age': 1, 'mtime': t_rec})
        self.assertIn('按 T 换回 Claude', tui.bottom_notice(st, now=t_rec))
        self.assertEqual(tui.bottom_notice(st, now=t_rec + tui.SWITCHBACK_HINT_WINDOW + 10), '')

    def test_02_async_detached_takeover_result_notice_and_act_exception_shield(self):
        from company import takeover
        st = tui.State(me='zongkong', size=(36, 40))
        tui.refresh(st)

        # 1. 预检失败（未登录）：异步后台执行并把具体失败原因写进结果文件，任务栏下次刷新能看到具体哪条没过
        self.fake('agy_login_rc', '1')
        self.fake('agy_login_out', 'Error: not signed in')
        tui.perform_action(st, ('takeover', 'agy'))
        self.assertIn('正在接替', st.notice)
        deadline = time.time() + 8.0
        while time.time() < deadline and not takeover.result_file().exists():
            time.sleep(0.1)
        self.assertTrue(takeover.result_file().exists())
        tui.refresh(st)
        self.assertIn('登录', st.notice)
        self.assertNotEqual(st.notice.strip(), '接替预检未通过，整个不动：')

        # 2. perform_action 遇到任意非 ExtError 异常也不会炸穿任务栏主循环
        def boom(*_a, **_kw):
            raise RuntimeError('磁盘写入故障')

        orig_goto = tui.layout.goto
        tui.layout.goto = boom
        try:
            tui.perform_action(st, ('goto', 'app'))
        finally:
            tui.layout.goto = orig_goto
        self.assertIn('磁盘写入故障', st.notice)

    def test_h3_takeover_notices_expire_do_not_block_t_and_never_start_twice(self):
        import signal
        import sys
        from unittest import mock
        from company import ext, takeover
        now = time.time()
        self._setup_claude_full_and_agy_ok(now)
        st = tui.State(me='zongkong', size=(36, 40))
        tui.refresh(st)
        self.assertIn('按 T', tui.bottom_notice(st, now=now))

        # 1. 接替结果进底栏：期间按 T 仍能进确认态；60 秒后自动清掉，「按 T」重新出现
        takeover.write_result('agy', 1, '接替预检未通过，整个不动：\n• agy 尚未登录：Error')
        tui.refresh(st)
        t1 = time.time()
        self.assertIn('登录', tui.bottom_notice(st, now=t1))
        self.assertEqual(tui.on_event(st, ('key', 'takeover'), now=t1), [])
        self.assertIn('再按一次 T 确认', tui.bottom_notice(st, now=t1 + 1))
        tui.on_event(st, ('key', 'cancel'), now=t1 + 2)
        self.assertIn('登录', tui.bottom_notice(st, now=t1 + 30))
        self.assertIn('按 T', tui.bottom_notice(st, now=t1 + tui.NOTICE_TTL + 1))
        self.assertEqual(st.notice, '')

        # 2. 「正在接替」超过 120 秒没结果：改成去哪查，并恢复可按 T
        with mock.patch.object(takeover, 'start_async', return_value='started'):
            tui.perform_action(st, ('takeover', 'agy'))
        t2 = time.time()
        self.assertIn('正在接替到 agy', tui.bottom_notice(st, now=t2 + 60))
        self.assertEqual(tui.on_event(st, ('key', 'takeover'), now=t2 + 60), [])
        self.assertNotIn('再按一次 T 确认', tui.bottom_notice(st, now=t2 + 61))
        late = tui.bottom_notice(st, now=t2 + takeover.RUNNING_MAX_AGE + 1)
        self.assertEqual(late, '没等到接替结果，可跑 superclaude 接替 agy 查看')
        tui.on_event(st, ('key', 'takeover'), now=t2 + takeover.RUNNING_MAX_AGE + 2)
        self.assertIn('再按一次 T 确认', tui.bottom_notice(st, now=t2 + takeover.RUNNING_MAX_AGE + 3))

        # 3. 后台接替还在跑：同一任务栏、另一个任务栏各连按两轮 T，都只起一个进程
        real_start = ext.start_detached
        sleeper = [sys.executable, '-c', 'import time; time.sleep(30)']
        st.notice, st.confirm_target = '', ''
        st2 = tui.State(me='app', size=(36, 40))
        tui.refresh(st2)
        with mock.patch.object(ext, 'start_detached', side_effect=lambda argv: real_start(sleeper)) as spawn:
            for s in (st, st, st2, st2):
                t = time.time()
                for k in range(2):
                    for a in tui.on_event(s, ('key', 'takeover'), now=t + k):
                        tui.perform_action(s, a)
        marker = json.loads(takeover.running_file().read_text(encoding='utf-8'))
        self.addCleanup(os.kill, int(marker['pid']), signal.SIGKILL)
        self.assertEqual(spawn.call_count, 1)
        self.assertIn('正在接替到 agy', st.notice)
        self.assertIn('上一次接替还在跑', st2.notice)

    def test_h21_takeover_start_is_locked_marked_before_spawn_and_old_alive_needs_reconfirm(self):
        import fcntl
        from unittest import mock
        from company import ext, takeover
        self._setup_claude_full_and_agy_ok(time.time())
        mark = takeover.running_file()
        mark.parent.mkdir(parents=True, exist_ok=True)
        maybe = '上一次接替可能还在跑，再按 T 会再起一个'

        def write_mark(at, pid):
            mark.write_text(json.dumps({'at': at, 'pid': pid}), encoding='utf-8')

        seen = []

        def spawn_spy(argv):
            seen.append(mark.exists())
            return 4242

        # 1. 别处正拿着接替锁（正在判活、起进程）：当「还在跑」，不起
        with open(str(paths.cache_dir() / 'takeover-running.lock'), 'a') as other:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.object(ext, 'start_detached', side_effect=spawn_spy) as sp:
                self.assertEqual(takeover.start_async('agy'), 'running')
            self.assertEqual(sp.call_count, 0)
        # 2. 标记在起进程之前写；起不来删标记；标记写不进就不起
        with mock.patch.object(ext, 'start_detached', side_effect=spawn_spy):
            self.assertEqual(takeover.start_async('agy'), 'started')
        self.assertEqual(seen, [True])
        mark.unlink()
        with mock.patch.object(ext, 'start_detached', return_value=False):
            self.assertEqual(takeover.start_async('agy'), 'fail')
        self.assertFalse(mark.exists())
        mark.mkdir()
        with mock.patch.object(ext, 'start_detached', side_effect=spawn_spy) as sp2:
            self.assertEqual(takeover.start_async('agy'), 'fail')
        self.assertEqual(sp2.call_count, 0)
        mark.rmdir()
        # 3. 标记时间在未来（时钟回拨）：当失效删掉，照常起
        write_mark(time.time() + 3600, os.getpid())
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            self.assertEqual(takeover.start_async('agy'), 'started')
        # 4. 超过 120 秒没结果、进程还活着：不放行；底栏提示「可能还在跑」，再做一次两步确认才起
        write_mark(time.time() - takeover.RUNNING_MAX_AGE - 5, os.getpid())
        st = tui.State(me='zongkong', size=(36, 40))
        tui.refresh(st)
        with mock.patch.object(ext, 'start_detached', return_value=4243) as sp3:
            t = time.time()
            for k in range(2):
                for a in tui.on_event(st, ('key', 'takeover'), now=t + k):
                    tui.perform_action(st, a)
            self.assertEqual(sp3.call_count, 0)
            self.assertEqual(tui.bottom_notice(st), maybe)
            for k in range(2):
                for a in tui.on_event(st, ('key', 'takeover'), now=t + 3 + k):
                    tui.perform_action(st, a)
            self.assertEqual(sp3.call_count, 1)
        self.assertEqual(json.loads(mark.read_text(encoding='utf-8'))['pid'], 4243)
        # 5. 本任务栏起的接替过了 120 秒、进程还活着：底栏同样提示「可能还在跑」，不说「没等到结果」
        st.notice, st.notice_until = '', 0.0
        st.takeover_target, st.takeover_since = 'agy', time.time() - takeover.RUNNING_MAX_AGE - 1
        write_mark(st.takeover_since, os.getpid())
        self.assertEqual(tui.bottom_notice(st), maybe)

    def test_h37_clicking_away_from_maybe_running_notice_drops_the_forced_retry(self):
        from unittest import mock
        from company import ext, layout, takeover
        self._setup_claude_full_and_agy_ok(time.time())
        mark = takeover.running_file()
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.write_text(json.dumps({'at': time.time() - takeover.RUNNING_MAX_AGE - 5, 'pid': os.getpid()}), encoding='utf-8')
        st = tui.State(me='zongkong', size=(36, 40))
        tui.refresh(st)

        def press_t_twice(t):
            for k in range(2):
                for a in tui.on_event(st, ('key', 'takeover'), now=t + k):
                    tui.perform_action(st, a)

        with mock.patch.object(ext, 'start_detached', return_value=4243) as sp, mock.patch.object(layout, 'goto'):
            press_t_twice(time.time())
            self.assertEqual(st.notice, tui.MAYBE_RUNNING)
            tui.perform_action(st, ('goto', 'food'))   # 点一下别的行：底栏提示清掉
            self.assertEqual(tui.bottom_notice(st) == tui.MAYBE_RUNNING, False)
            press_t_twice(time.time() + 5)   # 提示没了，再按两次 T 不能强起第二个，照常先出「可能还在跑」
            self.assertEqual(sp.call_count, 0)
            self.assertEqual(st.notice, tui.MAYBE_RUNNING)

    def test_h39_marker_that_cannot_be_deleted_after_failed_spawn_is_emptied(self):
        from unittest import mock
        from company import ext, takeover
        mark = takeover.running_file()
        mark.parent.mkdir(parents=True, exist_ok=True)
        cache = mark.parent

        def spawn_fails_and_dir_turns_readonly(argv):   # 起不来，而且这时目录删不了文件
            os.chmod(str(cache), 0o500)
            return False

        try:
            with mock.patch.object(ext, 'start_detached', side_effect=spawn_fails_and_dir_turns_readonly):
                self.assertEqual(takeover.start_async('agy'), 'fail')
            self.assertEqual(mark.read_text(encoding='utf-8'), '')   # 删不掉就截成空文件：读不出就当没在跑
            self.assertEqual(takeover.running_state(time.time()), '')
        finally:
            os.chmod(str(cache), 0o700)

    def test_16_selfcheck_remote_control_does_not_block_switchback_notice(self):
        now = time.time()
        roster.update(lambda d: d.update(engine='Agy'))
        self.fake('agy_rc_status', 'Remote control daemon is not running\n')
        probs = selfcheck.run(now=now)
        self.assertEqual(probs, [])
        self.assertTrue(any('agy remote-control start' in h for h in selfcheck.hints()))
        selfcheck.save(probs, now=now)

        paths.claude_config().write_text(json.dumps({'oauthAccount': {
            'organizationUuid': 'org-1', 'organizationName': '主力组织', 'organizationType': 'claude_max',
        }}), encoding='utf-8')
        paths.usage_file().write_text(json.dumps({'rate_limits': {
            'five_hour': {'used_percentage': 5, 'resets_at': now + 18000},
            'seven_day': {'used_percentage': 20, 'resets_at': now + 86400},
        }}), encoding='utf-8')
        org.observe(now, {'five': (5, now + 18000), 'week': (20, now + 86400), 'age': 1, 'mtime': now})
        st = tui.State(me='zongkong', size=(36, 40))
        tui.refresh(st)
        self.assertEqual(st.check, '')
        self.assertIn('按 T 换回 Claude', tui.bottom_notice(st, now=now))


class TestSeg3GroupBMailAndDecide(Case):
    def setUp(self):
        super().setUp()
        self.mem = self.tmp / 'memory'
        self.mem.mkdir(parents=True, exist_ok=True)
        (self.mem / 'MEMORY.md').write_text('# 记忆\n', encoding='utf-8')
        self.addCleanup(self._restore, {'COMPANY_MEMORY': os.environ.get('COMPANY_MEMORY')})
        os.environ['COMPANY_MEMORY'] = str(self.mem)
        self.fake('agents.json', '[]')
        paths.usage_file().write_text('{}', encoding='utf-8')
        roster.load()

    def test_03_unaligned_target_agy_person_does_not_spin_or_stack_mail(self):
        from company import call, mail
        app_sid = roster.by_id(roster.load(), 'app')['sid']
        self.fake('agents.json', json.dumps([
            {'kind': 'background', 'id': 'jobapp01', 'state': 'working', 'status': 'busy', 'sessionId': app_sid, 'pid': 401},
        ]))

        def mark_dept(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'

        roster.update(mark_dept)
        mail.enqueue('app', '紧要任务', sender='老板', now=100.0)
        for t in (110.0, 120.0, 130.0):
            mail.deliver_tick(now=t)
        self.assertEqual(list((paths.mail_dir('app') / 'done').glob('*.json')), [])
        self.assertEqual(list((paths.mail_dir('app') / 'failed').glob('*.json')), [])
        pending = mail.pending_mails('app')
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0][1]['text'], '紧要任务')
        # 没对齐的人根本不进 Claude 送信分支：信原样没动过（没推后、没记尝试）
        self.assertEqual((pending[0][1]['due'], 'first_try' in pending[0][1]), (100.0, False))
        res, _ = call.restart_idle(roster.by_id(roster.load(), 'app'), '附加回话')
        self.assertEqual(res, 'skip')
        self.assertEqual(len(mail.pending_mails('app')), 1)

    def test_04_claude_delivery_bounded_retries_and_never_spawns_new_session_when_sid_missing(self):
        from company import mail

        def clear_sids(d):
            roster.by_id(d, 'zongkong').pop('sid', None)
            roster.by_id(d, 'app-ios').pop('sid', None)

        roster.update(clear_sids)
        # 哪怕当前环境有某个部门会话的身份变量，也不能把无 sid 的 zongkong 在别的部门造出假员工
        os.environ['CLAUDE_CODE_SESSION_ID'] = roster.by_id(roster.load(), 'app')['sid']
        mail.enqueue('zongkong', '给总裁办的话', sender='老板', now=100.0)
        mail.enqueue('app-ios', '给无会话员工的话', sender='老板', now=100.0)
        for t in (110.0, 130.0, 150.0, 170.0, 190.0):
            mail.deliver_tick(now=t)
        self.assertEqual([c for c in self.calls() if '--bg' in c], [])
        self.assertEqual([p for p in roster.load()['people'] if p.get('dept') and p['name'] in ('zongkong', '总裁办公室')], [])
        # 没有会话 ID（比如切回 Claude 后 ID 还没登记上）不算永久失败：信放回信箱、不计次数、往后推 60 秒再看
        for pid in ('zongkong', 'app-ios'):
            pending = mail.pending_mails(pid)
            self.assertEqual(len(pending), 1)
            self.assertEqual((pending[0][1].get('tries', 0), pending[0][1]['due']), (0, 230.0))
            self.assertEqual(list((paths.mail_dir(pid) / 'failed').glob('*.json')), [])
        self.assertFalse((paths.cache_dir() / 'mail-failed.log').exists())
        # 6 小时兜底
        mail.deliver_tick(now=110.0 + mail.DELIVER_GIVE_UP + 1)
        self.assertEqual(mail.pending_mails('zongkong'), [])
        self.assertEqual(mail.pending_mails('app-ios'), [])
        self.assertEqual(len(list((paths.mail_dir('zongkong') / 'failed').glob('*.json'))), 1)
        fail_log = (paths.cache_dir() / 'mail-failed.log').read_text(encoding='utf-8')
        self.assertIn('zongkong', fail_log)
        self.assertIn('app-ios', fail_log)

    def test_06_07_single_decide_entry_and_normal_mode_zero_mail_deliver_spawn(self):
        from unittest import mock
        from company import decide, ext, mail
        # 平时模式（全员 Claude 且信箱全空）：maybe_start 不起任何后台子进程
        with mock.patch.object(ext, 'start_detached', return_value=True) as spawn:
            self.assertFalse(mail.maybe_start(now=1000.0))
            self.assertEqual(spawn.call_count, 0)

        # 拍板回话单入口：app 在 Agy 上、food 在 Claude 上，各有一条已回答待送达事项
        import fcntl
        from company import agyrun
        agy_sid = '5b140000-1111-4222-8333-000000000011'

        def set_app_dept_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid=agy_sid)

        roster.update(set_app_dept_agy)
        now = 5000.0
        for item_id, pid in (('app-1', 'app'), ('food-1', 'food')):
            item = {
                'id': item_id, 'pid': pid, 'who': pid, 'title': '事项 ' + pid, 'state': 'answered',
                'options': [{'key': 'A', 'label': '同意'}],
                'answer': {'choice': 'A', 'note': '照办', 'ts': now - 120},
                'delivered': False, 'pushed': True, 'tries': 0,
            }
            p = decide._item_path(item_id)
            p.parent.mkdir(parents=True, exist_ok=True)
            decide._write(p, item)

        # 1) mail.deliver_tick 绝不调 decide.sync() 也绝不调 decide.deliver()；只把 Agy 的回话入信箱
        #    哪怕信被 agy-run（持运行锁）挪进 doing/ 处理中，下一拍也不会重投第二封
        with mock.patch.object(decide, 'sync') as msync, \
                mock.patch.object(decide, 'deliver') as mdeliv, \
                mock.patch.object(ext, 'start_detached', return_value=True):
            mail.deliver_tick(now=now)
            self.assertEqual(msync.call_count, 0)
            self.assertEqual(mdeliv.call_count, 0)
            app_pending = mail.pending_mails('app')
            self.assertEqual(len(app_pending), 1)
            mail.move_mail(app_pending[0][0], 'doing')
            lp = agyrun._lock_path('app')
            lp.parent.mkdir(parents=True, exist_ok=True)
            with open(str(lp), 'a') as rlock:
                fcntl.flock(rlock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                mail.deliver_tick(now=now + 15)
                self.assertEqual(mail.pending_mails('app'), [])

        # 2) resume 每分钟调的 decide.deliver 只送 Claude 的 food，跳过 Agy 的 app（不经 restart_idle 再投一封）
        with mock.patch.object(decide, 'sync', return_value=None), \
                mock.patch.object(decide, '_push', return_value=None):
            out = decide.deliver(now=now + 20)
        self.assertEqual([p['id'] for p, _ in out], ['food'])
        self.assertEqual(mail.pending_mails('app'), [])
        self.assertFalse(decide._read(decide._item_path('app-1'))['delivered'])

    def test_10_start_detached_strips_caller_session_identity(self):
        from company import ext
        os.environ['CLAUDE_CODE_SESSION_ID'] = 'claude-caller-leak'
        os.environ['ANTIGRAVITY_CONVERSATION_ID'] = 'agy-caller-leak'
        out_f = self.tmp / 'detached_env.json'
        code = (
            'import json, os, pathlib; '
            'pathlib.Path(%r).write_text(json.dumps({'
            '"c": os.environ.get("CLAUDE_CODE_SESSION_ID"), '
            '"a": os.environ.get("ANTIGRAVITY_CONVERSATION_ID")}))' % str(out_f)
        )
        import sys
        self.assertTrue(ext.start_detached([sys.executable, '-c', code]))
        deadline = time.time() + 5.0
        while time.time() < deadline and not out_f.exists():
            time.sleep(0.05)
        self.assertEqual(json.loads(out_f.read_text(encoding='utf-8')), {'c': None, 'a': None})

    def test_17_locked_mail_merge_and_state_update_plus_tabular_active_conversations(self):
        import subprocess
        import sys
        from company import agyrun, ext, mail
        # 1. 真机表格格式的 agy conversations list 输出能识别 active 会话
        s_active = 'eac3a95e-23a0-4b53-a1c1-7fb659675d0a'
        s_idle = '290fd57f-dcd9-4119-81d9-f9e677d3fdf6'
        self.fake('agy_conv_list', (
            'Saved conversations: 2 (total 40.0 MB)\n\n'
            'ID                                    SIZE     MODIFIED          STATUS  TITLE\n'
            '%s  29.9 MB  2026-12-16 17:24  active  主会话\n'
            '%s  10.1 MB  2026-12-16 17:00  idle    后台会话\n' % (s_active, s_idle)
        ))
        self.assertEqual(ext.agy_active_conversations(), {s_active})

        # 3. 多进程并发 update_state / mutate_state 不丢更新
        script = (
            'import sys; sys.path.insert(0, %r); '
            'from company import agyrun; '
            '[agyrun.mutate_state("app", lambda s: s.update({%r: int(s.get(%r) or 0) + 1})) for _ in range(25)]'
        )
        p1 = subprocess.Popen([sys.executable, '-c', script % (str(REPO), 'a', 'a')], env=os.environ)
        p2 = subprocess.Popen([sys.executable, '-c', script % (str(REPO), 'b', 'b')], env=os.environ)
        self.assertEqual(p1.wait(timeout=10), 0)
        self.assertEqual(p2.wait(timeout=10), 0)
        st = agyrun.read_state('app')
        self.assertEqual((st.get('a'), st.get('b')), (25, 25))

    def test_18_and_minor_pair_tell_rate_limit_nan_guard_and_start_fail_trace(self):
        from unittest import mock
        from company import agyrun, ext, mail
        s1 = '5b140000-1111-4222-8333-000000000021'
        s2 = '5b140000-1111-4222-8333-000000000022'

        def setup_pair(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid=s1)
            roster.by_id(d, 'app-3d').update(engine='Agy', sid=s2)

        roster.update(setup_pair)

        # 1. --in nan / inf 被拒绝，不能绕过 5 分钟自发信防死循环闸门
        os.environ['ANTIGRAVITY_CONVERSATION_ID'] = s1
        self.assertEqual(mail.tell('app', '绕过测试', delay_min=float('nan'))[0], 2)
        self.assertEqual(mail.tell('app', '绕过测试', delay_min=float('inf'))[0], 2)
        for bad in ('nan', 'inf', '-inf'):
            with self.assertRaises(ValueError):
                mail.parse_tell_args(['app', '测试', '--in', bad])

        # 2. 两个 agy 会话短时间来回互发超过上限：信仍入信箱，这一封不立即触发，状态标「等人看」但不暂停
        t0 = time.time()   # 「互发过密」按真实时钟判冷却（H54、H59）
        for idx, (caller_sid, target_id) in enumerate([
            (s1, 'app-3d'), (s2, 'app'), (s1, 'app-3d'), (s2, 'app'), (s1, 'app-3d'),
        ]):
            os.environ['ANTIGRAVITY_CONVERSATION_ID'] = caller_sid
            rc, _ = mail.tell(target_id, '收到 %d' % idx, delay_min=0, now=t0 + idx * 5)
            self.assertEqual(rc, 0)
        self.assertEqual(len(mail.pending_mails('app-3d')), 3)
        self.assertFalse(agyrun.read_state('app-3d').get('paused'))
        cat, label = agyrun.status_of(roster.by_id(roster.load(), 'app-3d'), None)
        self.assertEqual(cat, 'hot')
        self.assertIn('等人看', label)

        # 3. deliver_tick 起 agy-run 失败要留痕
        agyrun.clear_pause('app')
        with mock.patch.object(ext, 'start_detached', return_value=False):
            acts = mail.deliver_tick(now=t0 + 50)
        self.assertIn(('agy-run-fail', 'app'), acts)
        self.assertIn('agy-run', agyrun.read_state('app').get('last_error', ''))


class TestSeg3GroupCAgyRunAndStream(Case):
    def setUp(self):
        super().setUp()
        self.mem = self.tmp / 'memory'
        self.mem.mkdir(parents=True, exist_ok=True)
        (self.mem / 'MEMORY.md').write_text('# 记忆\n', encoding='utf-8')
        self.addCleanup(self._restore, {'COMPANY_MEMORY': os.environ.get('COMPANY_MEMORY')})
        os.environ['COMPANY_MEMORY'] = str(self.mem)
        self.fake('agents.json', '[]')
        paths.usage_file().write_text('{}', encoding='utf-8')
        roster.load()

        def setup_app(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            p = roster.by_id(d, 'app')
            p.update(engine='Agy', model='gemini-4-neon-xhigh')
            p.pop('sid', None)
            p.pop('session', None)

        roster.update(setup_app)

    def test_05_run_loop_exception_and_crashed_turn_increment_failures_and_pause(self):
        from unittest import mock
        from company import agyrun, mail
        # 1. MEMORY.md 含坏 UTF-8 字节 + agy 可执行文件缺失：run_loop 绝不裸崩，记失败并在连续第 2 轮暂停、不再死循环补信
        (self.mem / 'MEMORY.md').write_bytes(b'\xff\xfe# \xe8\xae\xb0\xe5\xbf\x86\n')
        (self.tmp / 'agy').unlink()
        mail.enqueue('app', '重要生产任务：发版', sender='老板', now=100.0)
        self.assertEqual(agyrun.run_loop('app', now=105.0), 0)
        st = agyrun.read_state('app')
        self.assertEqual(st.get('failures'), 2)
        self.assertTrue(st.get('paused'))
        self.assertEqual(mail.pending_mails('app'), [])
        failed_files = sorted((paths.mail_dir('app') / 'failed').glob('*.json'))
        self.assertEqual(len(failed_files), 2)
        crash_docs = [json.loads(f.read_text(encoding='utf-8')) for f in failed_files if '原信保存在' in f.read_text(encoding='utf-8')]
        self.assertEqual(len(crash_docs), 1)

        # 2. 断轮收拾（SIGKILL 留在 doing/）：第 1 次断轮补带路径的 crash_notice，第 2 次 crash_notice 再断轮直接暂停不再补信
        agyrun.clear_pause('app')
        m1 = mail.enqueue('app', '硬崩溃前任务', sender='老板', now=200.0)
        mail.move_mail(m1, 'doing')
        mail._reap_crashed_turns(roster.load(), 210.0)
        self.assertEqual(agyrun.read_state('app').get('failures'), 1)
        p_after_1 = mail.pending_mails('app')
        self.assertEqual(len(p_after_1), 1)
        self.assertEqual(p_after_1[0][1]['kind'], 'crash_notice')
        self.assertIn('failed', p_after_1[0][1]['text'])
        mail.move_mail(p_after_1[0][0], 'doing')
        mail._reap_crashed_turns(roster.load(), 220.0)
        self.assertEqual(agyrun.read_state('app').get('failures'), 2)
        self.assertTrue(agyrun.read_state('app').get('paused'))
        self.assertEqual(mail.pending_mails('app'), [])

        # 3. move_mail 返回 None 时不能紧循环卡死，要记失败退出
        agyrun.clear_pause('app')
        mail.enqueue('app', '测试挪信失败', sender='老板', now=300.0)
        with mock.patch.object(mail, 'move_mail', return_value=None):
            self.assertEqual(agyrun.run_loop('app', now=305.0), 0)
        self.assertEqual(agyrun.read_state('app').get('failures'), 1)

    def test_09_agy_stream_turn_nonblocking_partial_line_timeout_and_grandchild_pipe_holder(self):
        from company import ext
        old_grace = getattr(ext, 'STREAM_HARD_GRACE', 120)
        ext.STREAM_HARD_GRACE = 1
        self.addCleanup(setattr, ext, 'STREAM_HARD_GRACE', old_grace)

        # 1. 半截行不带换行并卡住：硬截止时间（1+1=2s）必须准时掐断，不能在 readline 上死等 6 秒
        script_partial = (
            '#!/usr/bin/python3\n'
            'import sys, time\n'
            'sys.stdout.write("{\\"event\\":\\"init\\"")\n'
            'sys.stdout.flush()\n'
            'time.sleep(6)\n'
        )
        (self.tmp / 'agy').write_text(script_partial, encoding='utf-8')
        (self.tmp / 'agy').chmod(0o755)
        t0 = time.monotonic()
        rc, timed_out, _ = ext.agy_stream_turn('hi', self.tmp, 'gemini-4-neon-xhigh', timeout=1)
        elapsed1 = time.monotonic() - t0
        self.assertTrue(timed_out)
        self.assertEqual(rc, 124)
        self.assertLess(elapsed1, 3.8)

        # 2. 孙进程继承了 stdout 管道并睡 6 秒、主进程已退出：退出后立刻清进程组并排空，不能被孙进程卡满 6 秒
        script_grandchild = (
            '#!/usr/bin/python3\n'
            'import subprocess, sys\n'
            'subprocess.Popen(["/bin/sleep", "6"])\n'
            'sys.stdout.write("{\\"event\\":\\"result\\",\\"result\\":{\\"status\\":\\"SUCCESS\\",\\"response\\":\\"OK\\"}}\\n")\n'
            'sys.stdout.flush()\n'
            'sys.exit(0)\n'
        )
        (self.tmp / 'agy').write_text(script_grandchild, encoding='utf-8')
        (self.tmp / 'agy').chmod(0o755)
        got = []
        t1 = time.monotonic()
        rc2, timed_out2, _ = ext.agy_stream_turn('hi', self.tmp, 'gemini-4-neon-xhigh', timeout=10, on_line=got.append)
        elapsed2 = time.monotonic() - t1
        self.assertEqual(rc2, 0)
        self.assertFalse(timed_out2)
        self.assertLess(elapsed2, 3.0)
        self.assertTrue(any('"SUCCESS"' in x for x in got), got)

    def test_15_memory_md_utf8_byte_split_under_23kb_with_always_on_frontmatter(self):
        from company import agyrun
        line_unit = '这是一条中文核心记忆条目，用于严格验证按 UTF-8 字节数在行边界切分规则文件。\n'
        big_mem = '# 核心记忆头\n' + (line_unit * 650) + '# 核心记忆尾_OMEGA\n'
        (self.mem / 'MEMORY.md').write_text(big_mem, encoding='utf-8')
        doc = roster.load()
        p = roster.by_id(doc, 'app')
        md = agyrun.write_agents_md(doc, p)
        self.assertLessEqual(len(md.read_bytes()), agyrun.AGENTS_MAX_BYTES)
        md_text = md.read_text(encoding='utf-8')
        self.assertIn('memory-1.md', md_text)
        self.assertIn(str(self.mem / 'MEMORY.md'), md_text)

        rules_dir = paths.agy_home('app') / '.agents' / 'rules'
        chunks = sorted(rules_dir.glob('memory-*.md'))
        self.assertGreaterEqual(len(chunks), 3)
        joined = []
        for cf in chunks:
            raw = cf.read_bytes()
            self.assertLessEqual(len(raw), 23000, cf.name)
            txt = raw.decode('utf-8')
            self.assertTrue(txt.startswith('---\ntrigger: always_on\n---\n'), cf.name)
            joined.append(txt)
        full_joined = '\n'.join(joined)
        self.assertIn('核心记忆头', full_joined)
        self.assertIn('核心记忆尾_OMEGA', full_joined)

        # MEMORY.md 缩小回 24KB 内时，旧的拆分规则文件全部清理干净
        (self.mem / 'MEMORY.md').write_text('# 短记忆\n', encoding='utf-8')
        agyrun.write_agents_md(doc, p)
        self.assertEqual(list(rules_dir.glob('memory*.md')), [])

    def test_minor_c_result_sid_no_claude_session_field_and_denied_decide_keeps_reply_text(self):
        from company import agyrun, decide, mail
        sid1 = '5b140000-1111-4222-8333-000000000031'
        # 1. 没有 init 事件，仅在 result 里给 conversation_id：同样记入 sid 且不写 Claude 的 session 字段
        self.fake('agy_stream', json.dumps({
            'event': 'result',
            'result': {'conversation_id': sid1, 'status': 'SUCCESS', 'response': '完成。', 'denied_actions': []},
        }) + '\n')
        mail.enqueue('app', '首轮无 init 测试', sender='老板', now=100.0)
        self.assertEqual(agyrun.run_loop('app', now=105.0), 0)
        p_now = roster.by_id(roster.load(), 'app')
        self.assertEqual(p_now.get('sid'), sid1)
        self.assertNotIn('session', p_now)

        # 2. 拍板回话被权限拦断时，自动补信必须保留老板回话原文，避免会话重开后丢失决定
        item = {
            'id': 'app-9', 'pid': 'app', 'who': 'app', 'title': '架构选型', 'state': 'answered',
            'options': [{'key': 'B', 'label': '采用方案B'}],
            'answer': {'choice': 'B', 'note': '立刻按方案 B 执行，别改接口', 'ts': 200.0},
            'delivered': False, 'pushed': True, 'tries': 0,
        }
        ip = decide._item_path('app-9')
        ip.parent.mkdir(parents=True, exist_ok=True)
        decide._write(ip, item)
        mail.enqueue('app', decide._delivery_text([item]), sender='拍板页', kind='decide', ref=['app-9'], now=330.0)
        self.fake('agy_stream', json.dumps({
            'event': 'result',
            'result': {'conversation_id': sid1, 'status': 'SUCCESS', 'response': '准备执行',
                       'denied_actions': [{'action': 'Bash'}]},
        }) + '\n')
        self.assertEqual(agyrun.run_loop('app', now=335.0), 0)
        # 补信也被拦、进了暂停：按 H44 回到信箱顶层等重连，不进 done/
        followups = [m for _, m in mail.pending_mails('app') if '【系统自动补信】' in m.get('text', '')]
        self.assertEqual(len(followups), 1)
        self.assertEqual((followups[0]['kind'], followups[0]['ref']), ('decide', ['app-9']))
        self.assertIn('立刻按方案 B 执行，别改接口', followups[0]['text'])


class TestSeg3GroupDAlignTakeoverAndHandoff(Case):
    def setUp(self):
        super().setUp()
        from company import call
        call.RETRY_GAP = 0
        self.mem = self.tmp / 'memory'
        self.mem.mkdir(parents=True, exist_ok=True)
        (self.mem / 'MEMORY.md').write_text('# 记忆\n', encoding='utf-8')
        self.addCleanup(self._restore, {'COMPANY_MEMORY': os.environ.get('COMPANY_MEMORY')})
        os.environ['COMPANY_MEMORY'] = str(self.mem)
        self.fake('agents.json', '[]')
        paths.usage_file().write_text('{}', encoding='utf-8')
        roster.load()
        hb = paths.cache_dir() / 'tui-heartbeat'
        hb.parent.mkdir(parents=True, exist_ok=True)
        hb.touch(exist_ok=True)

    def test_08_14_switch_preserves_claude_model_sanitizes_agy_model_purges_residual_and_opens_claude_handover(self):
        from company import agyrun, mail

        def customize(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app-3d').update(model='opus', effort='xhigh')

        roster.update(customize)
        # 1. 不传 model_override 的延迟对齐：leader 原模型 claude-fable-5-2 绝不能被带去跑 agy，且不写死默认模型以跟随 settings.json（C14）
        from company import agy
        res1, _ = agyrun.align_person('app', now=100.0)
        self.assertEqual(res1, 'aligned')
        p_app_agy = roster.by_id(roster.load(), 'app')
        self.assertNotIn('model', p_app_agy)
        self.assertEqual(agy.resolve_model(p_app_agy.get('model')), 'gemini-4-neon-xhigh')

        res2, _ = agyrun.align_person('app-3d', now=100.0)
        self.assertEqual(res2, 'aligned')
        p3d_agy = roster.by_id(roster.load(), 'app-3d')
        self.assertNotIn('model', p3d_agy)
        self.assertEqual(agy.resolve_model(p3d_agy.get('model')), 'gemini-4-neon-xhigh')
        (paths.agy_state_dir('app-3d') / 'turns.log').parent.mkdir(parents=True, exist_ok=True)
        (paths.agy_state_dir('app-3d') / 'turns.log').write_text('第1轮：已完成法线贴图烘焙\n', encoding='utf-8')

        # 塞入 4 类 agy 内部残信 + 1 封真实业务信
        for k in ('handover', 'denied_followup', 'patrol', 'crash_notice'):
            mail.enqueue('app-3d', '残信 ' + k, sender='系统', kind=k, now=110.0)
        mail.enqueue('app-3d', '真实待办：检查材质球', sender='老板', kind='mail', now=115.0)

        # 2. 切回 Claude：还原各自原本的 model / effort，丢弃 4 类残信保留真实信，并用换班在后台开 Claude 会话带上 prev-tail.md
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Claude'))
        bg_before = len([c for c in self.calls() if '--bg' in c])
        self.assertEqual(agyrun.align_person('app', now=200.0)[0], 'aligned')
        self.assertEqual(agyrun.align_person('app-3d', now=200.0)[0], 'aligned')
        bg_calls = [c for c in self.calls() if '--bg' in c][bg_before:]
        self.assertEqual(len(bg_calls), 2)
        self.assertTrue(any('prev-tail.md' in arg for c in bg_calls for arg in c), bg_calls)

        doc_back = roster.load()
        p_app = roster.by_id(doc_back, 'app')
        p_3d = roster.by_id(doc_back, 'app-3d')
        self.assertEqual(p_app['engine'], 'Claude')
        self.assertEqual(p_app['model'], 'claude-fable-5-2')
        self.assertNotIn('effort', p_app)
        self.assertEqual(p_3d['engine'], 'Claude')
        self.assertEqual(p_3d['model'], 'opus')
        self.assertEqual(p_3d['effort'], 'xhigh')

        rem_mails = mail.pending_mails('app-3d')
        self.assertEqual(len(rem_mails), 1)
        self.assertEqual(rem_mails[0][1]['text'], '真实待办：检查材质球')

    def test_11_cross_engine_handoff_both_directions_and_run_loop_holds_lock_across_align(self):
        from company import agyrun, ext, handoff, mail, posts
        # 1. Claude 会话对自己调 handoff、目标引擎是 Agy：返回文案必须提醒旧会话「这一轮说完就停下」
        app_sid = roster.by_id(roster.load(), 'app')['sid']
        post = posts.ensure_post(roster.by_id(roster.load(), 'app'))
        post.write_text('\n'.join('## %s\n已填' % s for s in (
            '负责什么', '不负责什么', '现状', '下一步', '踩过的坑', '关键文件', '量具和命令')) + '\n', encoding='utf-8')
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))
        os.environ['CLAUDE_CODE_SESSION_ID'] = app_sid
        rc1, msg1 = handoff.run(None)
        self.assertEqual(rc1, 0, msg1)
        self.assertIn('这一轮说完就停下', msg1)
        os.environ.pop('CLAUDE_CODE_SESSION_ID', None)

        # 2. Agy -> Claude 换班且当前 sid 为空：不抛 TypeError，不用 gemini 模型名去开 Claude，且花名册写回 Claude
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Claude'))
        rc2, msg2 = handoff.run('app', force=True)
        self.assertEqual(rc2, 0, msg2)
        p_after = roster.by_id(roster.load(), 'app')
        self.assertEqual(p_after['engine'], 'Claude')
        last_bg = [c for c in self.calls() if '--bg' in c][-1]
        self.assertNotIn('gemini-4-neon-xhigh', last_bg)
        self.assertIn('claude-fable-5-2', last_bg)

        # 3. run_loop 结束时既标了 handoff_after_turn、目标又切回了 Claude：持着运行锁先对齐再换班
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', model='gemini-4-neon-xhigh', claude_model='claude-fable-5-2'),
        ))
        mail.purge_residual('app')
        mail.enqueue('app', '跑完这轮就换回 Claude', sender='老板', now=300.0)
        agyrun.mark_handoff_after_turn('app')
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Claude'))
        lock_held_during_bg = []
        orig_bg_new = ext.bg_new

        def spy_bg_new(*a, **kw):
            lock_held_during_bg.append(agyrun.is_busy('app'))
            return orig_bg_new(*a, **kw)

        ext.bg_new = spy_bg_new
        try:
            self.fake('agy_stream', json.dumps({
                'event': 'result',
                'result': {'conversation_id': '5b140000-1111-4222-8333-000000000041',
                           'status': 'SUCCESS', 'response': '本轮完成', 'denied_actions': []},
            }) + '\n')
            self.assertEqual(agyrun.run_loop('app', now=305.0), 0)
        finally:
            ext.bg_new = orig_bg_new
        self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Claude')
        self.assertEqual(lock_held_during_bg, [True])

    def test_12_align_writes_handover_before_roster_and_takeover_survives_single_person_exception(self):
        from unittest import mock
        from company import agyrun, mail, takeover
        # 1. 写交接信抛错时，花名册绝不能先被改成 Agy
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))
        with mock.patch.object(mail, 'enqueue', side_effect=OSError('模拟磁盘已满')):
            res, _ = agyrun.align_person('app', now=100.0)
        self.assertIn(res, ('fail', 'skip'))
        self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Claude')

        # 2. takeover 逐人循环兜底：某一个人抛异常不影响其他人切换，且该人计入「这次没换的人」
        real_align = agyrun.align_person

        def flaky_align(pid, *a, **kw):
            if pid == 'app':
                raise RuntimeError('模拟单人岗位文件损坏')
            return real_align(pid, *a, **kw)

        with mock.patch.object(agyrun, 'align_person', side_effect=flaky_align):
            rc, out = takeover.run(['agy'])
        self.assertEqual(rc, 0, out)
        doc = roster.load()
        self.assertEqual(roster.by_id(doc, 'zongkong')['engine'], 'Agy')
        self.assertEqual(roster.by_id(doc, 'food')['engine'], 'Agy')
        self.assertEqual(roster.by_id(doc, 'app')['engine'], 'Claude')
        self.assertIn('这次没换的人', out)
        self.assertIn('app', out)

    def test_13_and_minor_d_takeover_lock_moved_adopt_dry_run_purity_pane_align_and_argless_reconnect(self):
        import subprocess
        import sys
        from company import agyrun, call, pane, takeover
        ios_sid = roster.by_id(roster.load(), 'app-ios')['sid']
        old_3d = roster.by_id(roster.load(), 'app-3d')['sid']
        moved_3d = 'c0000000-0000-4000-8000-000000000099'
        tdir = paths.projects_dir() / '-Users-x'
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / (old_3d + '.jsonl')).write_text(
            json.dumps({'type': 'user'}) + '\n'
            + json.dumps({'type': 'continued-in', 'sessionId': old_3d, 'continuedInSessionId': moved_3d}) + '\n',
            encoding='utf-8',
        )
        self.fake('agents.json', json.dumps([
            {'kind': 'background', 'id': 'jobios01', 'state': 'done', 'status': 'idle', 'sessionId': ios_sid, 'pid': 501},
            {'kind': 'background', 'id': 'job3dmvd', 'state': 'working', 'status': 'busy', 'sessionId': moved_3d, 'pid': 502},
        ]))

        # 1. --dry-run 零副作用（不刷新写 agy-usage 缓存、不改花名册），且列出将停哪些员工旧后台会话
        if paths.agy_usage_file().exists():
            paths.agy_usage_file().unlink()
        rc_dry, out_dry = takeover.run(['agy', '--only', 'App 开发部', '--dry-run'])
        self.assertEqual(rc_dry, 0, out_dry)
        self.assertFalse(paths.agy_usage_file().exists())
        self.assertIn('app-ios', out_dry)

        # 2. leader 正拿着 app-ios 的派活锁时，接替绝不强停 app-ios；app-3d 已搬家的新会话在忙也先认领、不误停
        ios_lock = call._take_lock('App 开发部', 'iOS')
        try:
            rc_tk, out_tk = takeover.run(['agy', '--only', 'App 开发部'])
        finally:
            ios_lock.close()
        self.assertEqual(rc_tk, 0, out_tk)
        self.assertEqual([c for c in self.calls() if c[:1] == ['stop']], [])
        self.assertEqual(roster.by_id(roster.load(), 'app-3d')['sid'], moved_3d)

        # 3. 目标已是 Agy、本人还在 Claude 上时，对话位按回车（_screen fresh=True）自动先对齐到 Agy
        self.fake('agents.json', '[]')
        _, _, argv, up, _ = pane._screen('app-ios', fresh=True)
        self.assertFalse(up)
        self.assertEqual(argv[-3:], ['agy-open', 'app-ios', '--wait'])
        self.assertEqual(roster.by_id(roster.load(), 'app-ios')['engine'], 'Agy')

        # 4. 不带编号的 `superclaude 重连` 也能解除被暂停的 agy 岗位
        agyrun.update_state('app', failures=2, paused=True, last_state='error', last_error='出错')
        r_rec = subprocess.run([sys.executable, BIN, '重连'], capture_output=True, text=True, env=os.environ)
        self.assertEqual(r_rec.returncode, 0, r_rec.stdout + r_rec.stderr)
        self.assertFalse(agyrun.read_state('app').get('paused'))


class TestWave3(Case):
    """第三段复审（ds-5）后的第三波修复。"""

    def setUp(self):
        super().setUp()
        from company import call
        self.addCleanup(setattr, call, 'RETRY_GAP', call.RETRY_GAP)
        call.RETRY_GAP = 0
        self.mem = self.tmp / 'memory'
        self.mem.mkdir(parents=True, exist_ok=True)
        (self.mem / 'MEMORY.md').write_text('# 记忆\n', encoding='utf-8')
        self.addCleanup(self._restore, {'COMPANY_MEMORY': os.environ.get('COMPANY_MEMORY')})
        os.environ['COMPANY_MEMORY'] = str(self.mem)
        self.fake('agents.json', '[]')
        paths.usage_file().write_text('{}', encoding='utf-8')
        roster.load()
        hb = paths.cache_dir() / 'tui-heartbeat'
        hb.parent.mkdir(parents=True, exist_ok=True)
        hb.touch(exist_ok=True)

    def test_h1_busy_target_is_not_a_failure_and_failed_mail_shows_in_inbox(self):
        from company import mail, pane
        doc = roster.load()
        app_sid, food_sid = roster.by_id(doc, 'app')['sid'], roster.by_id(doc, 'food')['sid']
        self.fake('agents.json', json.dumps([
            {'kind': 'background', 'id': 'jobapp01', 'state': 'working', 'status': 'busy', 'sessionId': app_sid, 'pid': 401},
            {'kind': 'background', 'id': 'jobfood1', 'state': 'failed', 'status': 'idle', 'sessionId': food_sid},
        ]))
        # 1. 对方在忙：跑 5 拍，信原样留在信箱、不计 tries，也不进 failed/；due 往后推 60 秒，这 60 秒里不再去查/停
        from unittest import mock
        from company import call
        mail.enqueue('app', '忙时的信', sender='老板', now=100.0)
        with mock.patch.object(call, 'restart_idle', wraps=call.restart_idle) as ri:
            for i in range(5):
                mail.deliver_tick(now=110.0 + 10 * i)
            self.assertEqual(ri.call_count, 1)
            mail.deliver_tick(now=170.0)
            self.assertEqual(ri.call_count, 2)
        pending = mail.pending_mails('app')
        self.assertEqual(len(pending), 1)
        self.assertEqual((pending[0][1].get('tries', 0), pending[0][1]['due']), (0, 230.0))
        self.assertEqual(list((paths.mail_dir('app') / 'failed').glob('*.json')), [])
        self.assertEqual(mail.failed_notice(), '')

        # 2. 对方会话出错：3 拍进 failed/，并能在「等你的事」里看到
        mail.enqueue('food', '出错会话的信', sender='老板', now=200.0)
        for t in (210.0, 220.0, 230.0):
            mail.deliver_tick(now=t)
        failed_food = list((paths.mail_dir('food') / 'failed').glob('*.json'))
        self.assertEqual(len(failed_food), 1)
        self.assertEqual(json.loads(failed_food[0].read_text(encoding='utf-8'))['tries'], 3)
        log_p = paths.cache_dir() / 'mail-failed.log'
        self.assertIn('有 1 封信没送出去，见 %s' % log_p, '\n'.join(pane.inbox_lines()))

        # 3. 兜底：从第一次尝试起超过 6 小时还送不进去，按失败处理
        self.assertEqual(len(mail.pending_mails('app')), 1)
        mail.deliver_tick(now=110.0 + mail.DELIVER_GIVE_UP + 1)
        self.assertEqual(mail.pending_mails('app'), [])
        self.assertEqual(len(list((paths.mail_dir('app') / 'failed').glob('*.json'))), 1)
        self.assertIn('有 2 封信没送出去', mail.failed_notice())

    def test_h2_aligned_person_does_not_touch_status_lock_and_takeover_reuses_snapshot(self):
        from unittest import mock
        from company import agyrun, ext, status, takeover
        # 1. 已对齐的人：不现查快照（不抢 status.lock）、不跑 claude agents
        with mock.patch.object(status, 'snapshot', wraps=status.snapshot) as snap, \
                mock.patch.object(ext, 'agents', wraps=ext.agents) as agents:
            self.assertEqual(agyrun.align_person('food', now=100.0)[0], 'noop')
        self.assertEqual(snap.call_count, 0)
        self.assertEqual(agents.call_count, 0)

        # 2. 接替：员工都没有可停的闲置后台会话时，不再逐人现查快照；只有接替开头一次 + 真要切的 leader 一次
        with mock.patch.object(status, 'snapshot', wraps=status.snapshot) as snap2:
            rc, out = takeover.run(['agy', '--only', 'App 开发部'])
        self.assertEqual(rc, 0, out)
        self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Agy')
        self.assertEqual(snap2.call_count, 2)

    def test_h4_active_conversations_parsed_by_header_and_uncertain_means_do_not_grab(self):
        from unittest import mock
        from company import ext, mail
        s1 = '5b140000-1111-4222-8333-000000000051'
        s_idle = '290fd57f-dcd9-4119-81d9-f9e677d3fdf6'

        def table(rows, cols=('STATUS', 'TITLE', 'MODIFIED', 'ID', 'SIZE')):
            rows = [dict(zip(cols, cols))] + rows
            widths = {c: max(len(r[c]) for r in rows) + 2 for c in cols}
            body = '\n'.join(''.join(r[c].ljust(widths[c]) for c in cols).rstrip() for r in rows)
            return 'Saved conversations: %d (total 40.0 MB)\n\n%s\n' % (len(rows) - 1, body)

        def row(sid, status, title):
            return {'ID': sid, 'STATUS': status, 'TITLE': title, 'MODIFIED': '2026-12-16 17:24', 'SIZE': '29.9 MB'}

        # 1. 列顺序打乱、标题带空格和中文（还含 active 字样）、UUID 大写：按表头位置取 ID 和 STATUS
        self.fake('agy_conv_list', table([row(s_idle, 'idle', 'active 方案 草稿'), row(s1.upper(), 'active', '修 bug 与 发版 计划')]))
        self.assertEqual(ext.agy_active_conversations(), {s1})

        def setup_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid=s1)

        roster.update(setup_agy)
        mail.enqueue('app', '待办', sender='老板', now=100.0)

        def tick(t):
            with mock.patch.object(ext, 'start_detached', return_value=4242) as spawn:
                acts = mail.deliver_tick(now=t)
            return [a for a in acts if a[0].startswith('agy-run')], spawn.call_count

        # 2. 它的会话正 active（大写 UUID 也认）：不抢
        self.assertEqual(tick(110.0), ([], 0))
        # 3. 子命令失败、输出里没有带 STATUS 的表头：都当「不确定」，不起 agy-run，信留在信箱
        self.fake('agy_conv_rc', '1')
        self.assertIsNone(ext.agy_active_conversations())
        self.assertEqual(tick(120.0), ([], 0))
        self.unfake('agy_conv_rc')
        self.fake('agy_conv_list', 'Error: conversation store is locked\n')
        self.assertIsNone(ext.agy_active_conversations())
        self.assertEqual(tick(130.0), ([], 0))
        self.assertEqual(len(mail.pending_mails('app')), 1)
        # 4. 明确解析出表格且它不在 active 里：才起
        self.fake('agy_conv_list', table([row(s1, 'idle', '主会话')], cols=('ID', 'SIZE', 'MODIFIED', 'STATUS', 'TITLE')))
        self.assertEqual(tick(140.0), ([('agy-run', 'app')], 1))

    def test_h5_handoff_to_agy_clears_old_pause(self):
        from unittest import mock
        from company import agyrun, ext, handoff, mail, posts
        post = posts.ensure_post(roster.by_id(roster.load(), 'app'))
        post.write_text('\n'.join('## %s\n已填' % s for s in (
            '负责什么', '不负责什么', '现状', '下一步', '踩过的坑', '关键文件', '量具和命令')) + '\n', encoding='utf-8')
        agyrun.update_state('app', failures=2, paused=True, last_state='throttled', last_error='互发过密，等人看', align_skip='正在忙')
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))
        rc, msg = handoff.run('app', force=True)
        self.assertEqual(rc, 0, msg)
        self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Agy')
        st = agyrun.read_state('app')
        self.assertEqual((st.get('paused'), st.get('failures'), st.get('last_state'), st.get('align_skip')), (False, 0, 'ok', ''))
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            acts = mail.deliver_tick(now=time.time() + 1)
        self.assertIn(('agy-run', 'app'), acts)

    def test_h6_pair_throttle_only_between_two_agy_sessions_and_never_pauses(self):
        from unittest import mock
        from company import agyrun, ext, mail
        s1 = '5b140000-1111-4222-8333-000000000061'
        s2 = '5b140000-1111-4222-8333-000000000062'

        def setup(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app-3d').update(engine='Agy', sid=s2)

        roster.update(setup)
        # 1. Claude 的 leader 5 分钟内给同一个 Agy 员工连发 6 封：不计数、不暂停、每封都立即触发
        os.environ['CLAUDE_CODE_SESSION_ID'] = roster.by_id(roster.load(), 'app')['sid']
        with mock.patch.object(mail, 'maybe_start') as ms:
            for i in range(6):
                rc, out = mail.tell('app-3d', '追加 %d' % i, now=3000.0 + i * 5)
                self.assertEqual(rc, 0, out)
                self.assertNotIn('互发过密', out)
        self.assertEqual(ms.call_count, 6)
        self.assertFalse(agyrun.read_state('app-3d').get('paused'))
        self.assertNotIn('等人看', agyrun.status_of(roster.by_id(roster.load(), 'app-3d'), None)[1])
        self.assertFalse((paths.cache_dir() / 'mail-pair-rate.json').exists())
        os.environ.pop('CLAUDE_CODE_SESSION_ID')

        # 2. 两个 Agy 会话来回互发超限：信照常入信箱，这一封不立即触发，标「互发过密，等人看」但不暂停，下个节拍照常送
        roster.update(lambda d: roster.by_id(d, 'app').update(engine='Agy', sid=s1))
        t0 = time.time()   # 「互发过密」按真实时钟判冷却（H54、H59）
        with mock.patch.object(mail, 'maybe_start') as ms2:
            for idx, (caller_sid, target_id) in enumerate([
                (s1, 'app-3d'), (s2, 'app'), (s1, 'app-3d'), (s2, 'app'), (s1, 'app-3d'),
            ]):
                os.environ['ANTIGRAVITY_CONVERSATION_ID'] = caller_sid
                self.assertEqual(mail.tell(target_id, '收到 %d' % idx, now=t0 + idx * 5)[0], 0)
        self.assertEqual(ms2.call_count, 4)
        self.assertEqual(len(mail.pending_mails('app-3d')), 9)
        self.assertFalse(agyrun.read_state('app-3d').get('paused'))
        self.assertEqual(agyrun.status_of(roster.by_id(roster.load(), 'app-3d'), None), ('hot', '互发过密，等人看'))
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            self.assertIn(('agy-run', 'app-3d'), mail.deliver_tick(now=t0 + 30))

    def test_h8_future_mail_is_not_work_until_due(self):
        from unittest import mock
        from company import ext, mail
        mail.enqueue('food', '5 分钟后提醒', sender='老板', delay_min=5, now=1000.0)
        with mock.patch.object(ext, 'start_detached', return_value=4242) as spawn:
            self.assertFalse(mail.maybe_start(now=1010.0))
            self.assertFalse(mail.maybe_start(now=1290.0))
            self.assertEqual(spawn.call_count, 0)
            self.assertTrue(mail.maybe_start(now=1300.0))
            self.assertEqual(spawn.call_count, 1)

    def test_h9_tick_never_switches_back_to_claude_and_unsure_switchback_pauses(self):
        from unittest import mock
        from company import agyrun, call, ext, mail, takeover
        roster.update(lambda d: roster.by_id(d, 'app').update(
            engine='Agy', sid='5b140000-1111-4222-8333-000000000091', model='gemini-4-neon-xhigh', claude_model='claude-fable-5-2'))
        mail.enqueue('app', '换回 Claude 前的待办', sender='老板', now=100.0)
        unsure = '切回 Claude 起会话结果不明，等人看'
        with mock.patch.object(ext, 'bg_new', side_effect=ext.ExtError('超时')) as bg:
            # 1. 送信节拍不替人切回 Claude：起会话报错时连跑 5 拍，一次也不起
            for i in range(5):
                mail.deliver_tick(now=110.0 + 10 * i)
            self.assertEqual(bg.call_count, 0)
            self.assertEqual(len(mail.pending_mails('app')), 1)
            # 2. 显式对齐失败一次：标暂停；之后送信节拍、call 触发的对齐都不再起会话
            self.assertEqual(agyrun.align_person('app', now=200.0)[0], 'fail')
            self.assertEqual(bg.call_count, 1)
            st = agyrun.read_state('app')
            self.assertEqual((st.get('paused'), st.get('last_error')), (True, unsure))
            mail.deliver_tick(now=210.0)
            self.assertEqual(agyrun.align_person('app', now=220.0)[0], 'skip')
            self.assertEqual(bg.call_count, 1)
            # 3. 再按 T（接替到 Claude）才清暂停、再试一次
            rc, out = takeover.run(['claude', '--only', 'App 开发部'])
            self.assertEqual(rc, 0, out)
            self.assertEqual(bg.call_count, 2)
            self.assertTrue(agyrun.read_state('app').get('paused'))

        # 4. 重连清掉后：新会话已起、花名册没改上（返回 0 但还在 Agy 上）也标暂停
        agyrun.clear_pause('app')
        with mock.patch.object(ext, 'bg_new', return_value='job91') as bg2, \
                mock.patch.object(call, '_find_sid', side_effect=RuntimeError('写盘出错')):
            self.assertEqual(agyrun.align_person('app', now=300.0)[0], 'fail')
            self.assertEqual(bg2.call_count, 1)
            self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Agy')
            self.assertEqual(agyrun.read_state('app').get('last_error'), unsure)
            mail.deliver_tick(now=310.0)
            self.assertEqual(bg2.call_count, 1)

    def test_h10_handover_mail_is_separate_and_rollback_keeps_original(self):
        from unittest import mock
        from company import agyrun, mail
        orig = mail.enqueue('app', '原来的任务', sender='老板', now=100.0)
        orig_bytes = orig.read_bytes()
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))
        real_update = roster.update

        def failing_update(fn):
            if getattr(fn, '__name__', '') == 'to_agy':
                raise roster.RosterError('模拟写盘失败')
            return real_update(fn)

        # 1. 切到 Agy 时花名册写失败：回滚只删交接信，原来那封原样还在
        with mock.patch.object(roster, 'update', side_effect=failing_update):
            self.assertEqual(agyrun.align_person('app', now=200.0)[0], 'fail')
        self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Claude')
        self.assertEqual([(f, f.read_bytes()) for f, _ in mail.pending_mails('app')], [(orig, orig_bytes)])
        # 2. 切换成功：交接信单独一封、排在第一封前面 1 毫秒，原信一个字节不动
        self.assertEqual(agyrun.align_person('app', now=300.0)[0], 'aligned')
        pending = mail.pending_mails('app')
        self.assertEqual([m['kind'] for _, m in pending], ['handover', 'mail'])
        self.assertAlmostEqual(pending[0][1]['due'], 99.999, places=6)
        self.assertEqual((pending[1][0], pending[1][0].read_bytes()), (orig, orig_bytes))

    def test_h11_purge_keeps_denied_decide_followup(self):
        from unittest import mock
        from company import agyrun, decide, ext, mail
        sid1 = '5b140000-1111-4222-8333-000000000111'

        def to_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1, model='gemini-4-neon-xhigh', claude_model='claude-fable-5-2')

        roster.update(to_agy)
        item = {
            'id': 'app-9', 'pid': 'app', 'who': 'app', 'title': '架构选型', 'state': 'answered',
            'options': [{'key': 'B', 'label': '采用方案B'}],
            'answer': {'choice': 'B', 'note': '立刻按方案 B 执行，别改接口', 'ts': 200.0},
            'delivered': False, 'pushed': True, 'tries': 0,
        }
        ip = decide._item_path('app-9')
        ip.parent.mkdir(parents=True, exist_ok=True)
        decide._write(ip, item)
        mail.enqueue('app', decide._delivery_text([item]), sender='拍板页', kind='decide', ref=['app-9'], now=330.0)
        self.fake('agy_stream', json.dumps({'event': 'result', 'result': {
            'conversation_id': sid1, 'status': 'SUCCESS', 'response': '准备执行', 'denied_actions': [{'action': 'Bash'}]}}) + '\n')
        real_turn = ext.agy_stream_turn

        def turn_then_switch_back(*a, **kw):   # 这一轮跑着时老板按 T 换回了 Claude
            out = real_turn(*a, **kw)
            roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Claude'))
            return out

        # 1. 拍板回话被拦：带回话原文的补信是拍板信（保留 ref），换回 Claude 清残信时不删；补信没送完前不标已送达
        with mock.patch.object(ext, 'agy_stream_turn', side_effect=turn_then_switch_back):
            self.assertEqual(agyrun.run_loop('app', now=335.0), 0)
        self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Claude')
        pending = mail.pending_mails('app')
        self.assertEqual([(m['kind'], m.get('ref')) for _, m in pending], [('decide', ['app-9'])])
        self.assertIn('立刻按方案 B 执行，别改接口', pending[0][1]['text'])
        self.assertFalse(decide._read(ip)['delivered'])

    def test_h12_orphan_or_broken_mail_is_not_work_and_archive_fails_unsent_mail(self):
        from company import handoff, mail
        # 1. 只有不在花名册上的编号的信、或一封坏 json：平时模式不算有活
        mail.enqueue('ghost', '删掉的人的信', sender='老板', now=100.0)
        mail.move_mail(mail.enqueue('ghost', '删掉的人断轮的信', sender='老板', now=100.0), 'doing')
        paths.mail_dir('food').mkdir(parents=True, exist_ok=True)
        (paths.mail_dir('food') / '0000000000100-1-1.json').write_text('{坏', encoding='utf-8')
        self.assertFalse(mail.has_mail_work(200.0))
        mail.enqueue('food', '在岗的人的信', sender='老板', now=100.0)
        self.assertTrue(mail.has_mail_work(200.0))
        # 2. Claude 员工收工：没送的信不分引擎都挪进 failed/
        mail.enqueue('app-3d', '收工前没送的信', sender='老板', now=100.0)
        rc, out = handoff.archive_cmd('app-3d')
        self.assertEqual(rc, 0, out)
        self.assertEqual(mail.pending_mails('app-3d'), [])
        self.assertEqual(len(list((paths.mail_dir('app-3d') / 'failed').glob('*.json'))), 1)

    def test_h13_agy_selfcheck_only_hints_while_nobody_uses_agy(self):
        from company import selfcheck
        (self.tmp / 'agy').unlink()   # 这台 Mac 没装 agy
        # 1. 花名册里没人用 Agy：agy 几项只当提示，不进自检失败列表（不占底栏）
        self.assertFalse(any('agy' in x for x in selfcheck.run()))
        self.assertTrue(any('agy 命令起不来' in x for x in selfcheck.hints()))
        # 2. 有部门用 Agy：照常算自检没过
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))
        self.assertTrue(any('agy 命令起不来' in x for x in selfcheck.run()))

    def test_h14_claude_delivery_of_decide_mail_marks_it_delivered(self):
        from unittest import mock
        from company import decide, mail
        item = {
            'id': 'food-9', 'pid': 'food', 'who': 'food', 'title': '菜单', 'state': 'answered',
            'options': [{'key': 'A', 'label': '同意'}], 'answer': {'choice': 'A', 'note': '照办', 'ts': 100.0},
            'delivered': False, 'pushed': True, 'tries': 0,
        }
        ip = decide._item_path('food-9')
        ip.parent.mkdir(parents=True, exist_ok=True)
        decide._write(ip, item)
        # 换回 Claude 前就进了信箱的拍板信：Claude 分支送到后标已送达，decide.deliver 不会再送一遍
        mail.enqueue('food', decide._delivery_text([item]), sender='拍板页', kind='decide', ref=['food-9'], now=200.0)
        with mock.patch.object(decide, '_push') as push:
            self.assertIn(('claude-deliver', 'food'), mail.deliver_tick(now=210.0))
        self.assertTrue(decide._read(ip)['delivered'])
        self.assertEqual(push.call_count, 1)

    def test_h15_crashed_claude_delivery_just_moves_mail_back(self):
        from company import mail
        # Claude 的人送信半路断了：doing/ 里的信挪回顶层下拍再送，不进 failed/、不写 agy 状态、不投 agy 措辞的断轮提醒
        m = mail.enqueue('food', '断轮前的信', sender='老板', now=5000.0)
        mail.move_mail(m, 'doing')
        mail._reap_crashed_turns(roster.load(), 5010.0)
        self.assertEqual([x['text'] for _, x in mail.pending_mails('food')], ['断轮前的信'])
        self.assertEqual(list((paths.mail_dir('food') / 'failed').glob('*.json')), [])
        self.assertEqual(list((paths.mail_dir('food') / 'doing').glob('*.json')), [])
        self.assertFalse(paths.agy_state_dir('food').exists())

    def test_h16_maybe_start_swallows_mailbox_os_errors(self):
        from unittest import mock
        from company import ext, mail
        mail.enqueue('food', '有信', sender='老板', now=100.0)
        with mock.patch.object(mail, '_pending_unlocked', side_effect=PermissionError('信箱读不了')), \
                mock.patch.object(ext, 'start_detached', return_value=4242) as spawn:
            self.assertFalse(mail.maybe_start(now=200.0))
        self.assertEqual(spawn.call_count, 0)

    def test_h18_takeover_refuses_when_run_from_a_session(self):
        from company import takeover
        before = paths.roster_file().read_bytes()
        refuse = (1, '接替只能由老板在任务栏按 T 或在自己的终端跑')
        os.environ['CLAUDE_CODE_SESSION_ID'] = roster.by_id(roster.load(), 'app')['sid']
        self.assertEqual(takeover.run(['agy']), refuse)
        self.assertEqual(paths.roster_file().read_bytes(), before)
        rc_dry, out_dry = takeover.run(['agy', '--only', 'App 开发部', '--dry-run'])   # 演练不改东西，照常能跑
        self.assertEqual(rc_dry, 0, out_dry)
        os.environ.pop('CLAUDE_CODE_SESSION_ID')
        os.environ['ANTIGRAVITY_CONVERSATION_ID'] = '5b140000-1111-4222-8333-000000000181'
        self.assertEqual(takeover.run(['claude']), refuse)
        self.assertEqual(paths.roster_file().read_bytes(), before)

    def test_h19_handoff_after_turn_kept_until_handoff_really_ran(self):
        from unittest import mock
        from company import agyrun, call, ext, mail

        def to_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', model='gemini-4-neon-xhigh')

        roster.update(to_agy)
        app = roster.by_id(roster.load(), 'app')
        self.fake('agy_stream', json.dumps({'event': 'result', 'result': {
            'conversation_id': '5b140000-1111-4222-8333-000000000191', 'status': 'SUCCESS', 'response': '完成',
            'denied_actions': []}}) + '\n')
        real_turn = ext.agy_stream_turn
        held = []

        def turn_while_leader_dispatches(*a, **kw):   # 这一轮跑着时 leader 拿着它的派活锁
            out = real_turn(*a, **kw)
            held.append(call._take_lock(app['dept'], app['name']))
            return out

        # 1. 轮末换班拿不到锁、跳过了：「本轮后换班」的标记留着，不先清掉
        mail.enqueue('app', '这轮跑完换班', sender='老板', now=100.0)
        agyrun.mark_handoff_after_turn('app')
        try:
            with mock.patch.object(ext, 'agy_stream_turn', side_effect=turn_while_leader_dispatches):
                self.assertEqual(agyrun.run_loop('app', now=105.0), 0)
        finally:
            for lock in held:
                lock.close()
        self.assertTrue(agyrun.read_state('app').get('handoff_after_turn'))
        self.assertEqual([m.get('kind') for _, m in mail.pending_mails('app')], [])
        # 2. 锁放开后下一轮跑完：换班真跑了才清
        mail.enqueue('app', '下一件事', sender='老板', now=200.0)
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            self.assertEqual(agyrun.run_loop('app', now=205.0), 0)
        self.assertFalse(agyrun.read_state('app').get('handoff_after_turn'))
        self.assertEqual([m.get('kind') for _, m in mail.pending_mails('app')], ['handover'])

    def test_h20_decide_reply_mail_only_carries_items_not_yet_queued(self):
        from company import decide, mail
        roster.update(lambda d: roster.by_id(d, 'app').update(engine='Agy', model='gemini-4-neon-xhigh'))
        now = 5000.0
        items = {}
        for item_id, title in (('app-1', '先送的事'), ('app-2', '后回的事')):
            items[item_id] = {
                'id': item_id, 'pid': 'app', 'who': 'app', 'title': title, 'state': 'answered',
                'options': [{'key': 'A', 'label': '同意'}], 'answer': {'choice': 'A', 'note': '照办', 'ts': now - 600},
                'delivered': False, 'pushed': True, 'tries': 0,
            }
            ip = decide._item_path(item_id)
            ip.parent.mkdir(parents=True, exist_ok=True)
            decide._write(ip, items[item_id])
        mail.enqueue('app', decide._delivery_text([items['app-1']]), sender='拍板页', kind='decide', ref=['app-1'], now=now - 300)
        # app-1 已在信箱里排着：新信只拼 app-2，同一条回话不送两遍
        mail._queue_decision_replies(roster.load(), now)
        pending = mail.pending_mails('app')
        self.assertEqual([m['ref'] for _, m in pending], [['app-1'], ['app-2']])
        self.assertNotIn('先送的事', pending[1][1]['text'])
        self.assertIn('后回的事', pending[1][1]['text'])

    def test_agy_stream_turn_read_error_other_than_eagain_ends_turn_instead_of_name_error(self):
        import errno
        from unittest import mock
        from company import ext
        real_read = os.read

        def flaky_read(fd, n):   # 只让读 agy 输出管道那一下（每次 65536 字节）出 I/O 错，Popen 自己的读不动
            if n == 65536:
                raise OSError(errno.EIO, '读管道出错')
            return real_read(fd, n)

        with mock.patch.object(os, 'read', side_effect=flaky_read):
            rc, timed_out, _ = ext.agy_stream_turn('hi', self.tmp, 'gemini-4-neon-xhigh', timeout=5)
        self.assertFalse(timed_out)
        self.assertIsInstance(rc, int)

    def test_h22_align_rechecks_target_after_snapshot(self):
        from unittest import mock
        from company import agyrun, mail, status
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))
        real_snapshot = status.snapshot

        def snapshot_while_target_flips_back(*a, **kw):   # 现查快照那几秒里，别处把目标改回了 Claude
            roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Claude'))
            return real_snapshot(*a, **kw)

        with mock.patch.object(status, 'snapshot', side_effect=snapshot_while_target_flips_back):
            self.assertEqual(agyrun.align_person('app', now=100.0)[0], 'noop')
        self.assertEqual(roster.by_id(roster.load(), 'app').get('engine', 'Claude'), 'Claude')
        self.assertEqual(mail.pending_mails('app'), [])

    def test_h23_claude_delivery_adopts_moved_session_before_waking(self):
        from unittest import mock
        from company import ext, mail
        old = roster.by_id(roster.load(), 'app-ios')['sid']
        new = 'c0000000-0000-4000-8000-000000000123'
        tdir = paths.projects_dir() / '-Users-x'
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / (old + '.jsonl')).write_text(
            json.dumps({'type': 'user', 'sessionId': old}) + '\n'
            + json.dumps({'type': 'continued-in', 'sessionId': old, 'continuedInSessionId': new}) + '\n', encoding='utf-8')
        # 花名册还指旧 sid，会话已在窗口里按 ← 转到后台成了新编号
        self.fake('agents.json', json.dumps([{'kind': 'background', 'id': 'jobnew01', 'state': 'done', 'status': 'idle', 'sessionId': new}]))
        mail.enqueue('app-ios', '新任务', sender='老板', now=100.0)
        with mock.patch.object(ext, 'agents', wraps=ext.agents) as agents, mock.patch.object(ext, 'bg_wake') as wake:
            self.assertIn(('claude-deliver', 'app-ios'), mail.deliver_tick(now=110.0))
        self.assertEqual([c.args[0] for c in wake.call_args_list], [new])   # 不用旧 sid --resume 分叉出一份
        self.assertEqual(roster.by_id(roster.load(), 'app-ios')['sid'], new)
        self.assertEqual(agents.call_count, 1)   # 认领复用送信本来就要查的那一次

    def test_h24_foreground_or_jobless_session_counts_as_delivery_failure(self):
        from company import mail
        doc = roster.load()
        food_sid, tob_sid = roster.by_id(doc, 'food')['sid'], roster.by_id(doc, 'tob')['sid']
        self.fake('agents.json', json.dumps([
            {'kind': 'interactive', 'state': 'idle', 'status': 'idle', 'sessionId': food_sid, 'pid': 701},
            {'kind': 'background', 'state': 'idle', 'status': 'idle', 'sessionId': tob_sid, 'pid': 702},
        ]))
        # 后台会话没有编号：等多久也叫不起，按失败计次，3 拍进 failed/；前台窗口开着的留信箱推迟重试（A4）
        mail.enqueue('food', '前台开着的人的信', sender='老板', now=100.0)
        mail.enqueue('tob', '没有后台编号的人的信', sender='老板', now=100.0)
        for t in (110.0, 120.0, 130.0):
            mail.deliver_tick(now=t)
        self.assertEqual(list((paths.mail_dir('food') / 'failed').glob('*.json')), [])
        self.assertEqual(len(mail.pending_mails('food')), 1)
        failed = list((paths.mail_dir('tob') / 'failed').glob('*.json'))
        self.assertEqual(len(failed), 1)
        self.assertEqual(json.loads(failed[0].read_text(encoding='utf-8'))['tries'], 3)

    def test_h25_failed_notice_counts_current_failed_mail_not_log_lines(self):
        from company import mail
        log_p = paths.cache_dir() / 'mail-failed.log'
        log_p.parent.mkdir(parents=True, exist_ok=True)
        log_p.write_text('旧的一行\n' * 5, encoding='utf-8')   # 历史日志只增不减，不能当成现在还有几封
        self.assertEqual(mail.failed_notice(), '')
        log_p.unlink()   # 日志写不进时也照样报
        f1 = mail.move_mail(mail.enqueue('food', '没送出去', sender='老板', now=100.0), 'failed')
        mail.move_mail(mail.enqueue('app', '也没送出去', sender='老板', now=100.0), 'failed')
        self.assertEqual(mail.failed_notice(), '有 2 封信没送出去，见 %s' % log_p)
        f1.unlink()
        self.assertEqual(mail.failed_notice(), '有 1 封信没送出去，见 %s' % log_p)

    def test_h26_misaligned_conversation_table_is_uncertain_and_shows_on_taskbar(self):
        from unittest import mock
        from company import agyrun, ext, mail
        s1 = '5b140000-1111-4222-8333-000000000261'
        s2 = '5b140000-1111-4222-8333-000000000262'
        head = 'Saved conversations: 1 (total 29.9 MB)\n\nID                                    SIZE     MODIFIED          STATUS  TITLE\n'
        good = head + '%s  29.9 MB  2026-12-16 17:24  idle    主会话\n' % s1
        # 1. 表头认出来了，但有一行在 ID 列切出来不是 UUID（列错位）、或 STATUS 是空的：整表不确定
        shifted = good + '会话  %s  10.1 MB  2026-12-16 17:00  active  后台\n' % s2
        no_status = good + '%s  10.1 MB  2026-12-16 17:00          后台\n' % s2
        for text in (shifted, no_status):
            self.fake('agy_conv_list', text)
            self.assertIsNone(ext.agy_active_conversations())
        self.fake('agy_conv_list', good + '\n')
        self.assertEqual(ext.agy_active_conversations(), set())

        # 2. 送信拿到「不确定」：不起 agy-run，给这个人标「查不准」，任务栏看得见；下次查准了就清掉、照常送
        def setup(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid=s1)

        roster.update(setup)
        mail.enqueue('app', '待办', sender='老板', now=100.0)
        self.fake('agy_conv_list', shifted)
        with mock.patch.object(ext, 'start_detached', return_value=4242) as spawn:
            mail.deliver_tick(now=110.0)
            self.assertEqual(spawn.call_count, 0)
            st = agyrun.read_state('app')
            self.assertEqual((st.get('last_state'), st.get('last_error')), ('uncertain', mail.UNCERTAIN))
            self.assertEqual(agyrun.status_of(roster.by_id(roster.load(), 'app'), None)[0], 'hot')
            self.fake('agy_conv_list', good)
            self.assertIn(('agy-run', 'app'), mail.deliver_tick(now=120.0))
        self.assertNotEqual(agyrun.read_state('app').get('last_state'), 'uncertain')

    def test_h27_state_write_failure_after_switching_to_agy_is_reported_not_raised(self):
        from unittest import mock
        from company import agyrun, handoff
        real_update = agyrun.update_state

        def disk_full_on_reset(pid, **kw):   # 只让「切到 agy 后清旧状态」这一笔写不进
            if 'failures' in kw and kw.get('paused') is False:
                raise OSError(28, 'No space left on device')
            return real_update(pid, **kw)

        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))
        with mock.patch.object(agyrun, 'update_state', side_effect=disk_full_on_reset):
            res, msg = agyrun.align_person('app-ios', now=100.0)
            self.assertEqual(res, 'aligned')
            self.assertIn('agy 状态没写进', msg)
            rc, msg2 = handoff.run('app', force=True)
            self.assertEqual(rc, 0, msg2)
            self.assertIn('agy 状态没写进', msg2)
        doc = roster.load()
        self.assertEqual([roster.by_id(doc, x)['engine'] for x in ('app-ios', 'app')], ['Agy', 'Agy'])

    def test_h28_reconnect_retries_switchback_once_when_agy_person_targets_claude(self):
        import importlib.machinery
        import importlib.util
        from unittest import mock
        from company import agyrun
        loader = importlib.machinery.SourceFileLoader('superclaude_h28', str(paths.repo() / 'bin' / 'superclaude'))
        sc = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(sc)
        def to_agy(d):   # 目标仍是 Claude
            roster.set_agy_sid(d, 'app', None)
            roster.by_id(d, 'app')['engine'] = 'Agy'

        roster.update(to_agy)
        agyrun.update_state('app', paused=True, last_state='error', last_error=agyrun.SWITCHBACK_UNSURE)
        self.fake('agents.json', '[]')
        with mock.patch.object(sc.mail, 'maybe_start'), mock.patch('builtins.print') as pr:
            self.assertEqual(sc.reconnect_cmd(['app']), 0)
        out = '\n'.join(str(c.args[0]) for c in pr.call_args_list)
        self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Claude', out)
        self.assertIn('切回 Claude', out)
        self.assertEqual(len([c for c in self.calls() if '--bg' in c]), 1)   # 只试一次

    def test_h29_unsure_switchback_pause_is_shown_and_cleared_by_takeover_to_agy(self):
        from company import agyrun, takeover
        TestSeg3GroupATuiAndSelfcheck._setup_claude_full_and_agy_ok(self, time.time())

        def on_agy(d):
            for pid, sid in (('app-ios', '5b140000-1111-4222-8333-000000000291'), ('app-3d', '5b140000-1111-4222-8333-000000000292')):
                roster.by_id(d, pid).update(engine='Agy', sid=sid, model='gemini-4-neon-xhigh')

        roster.update(on_agy)   # 两个员工还在 Agy 上、目标是 Claude
        agyrun.update_state('app-ios', paused=True, last_state='error', last_error=agyrun.SWITCHBACK_UNSURE)
        agyrun.update_state('app-3d', failures=2, paused=True, last_state='error', last_error='上一轮异常中断')
        # 1. 任务栏直接显示「切回结果不明」，不是笼统的「连续失败」
        self.assertEqual(agyrun.status_of(roster.by_id(roster.load(), 'app-ios'), None), ('hot', agyrun.SWITCHBACK_UNSURE))
        # 2. 放弃切回、按 T 换回 Agy：这种暂停一起清掉；别的暂停不动
        rc, out = takeover.run(['agy', '--only', 'App 开发部'])
        self.assertEqual(rc, 0, out)
        self.assertFalse(agyrun.read_state('app-ios').get('paused'))
        self.assertTrue(agyrun.read_state('app-3d').get('paused'))

    def test_h30_skipped_end_of_turn_switchback_is_visible_on_taskbar(self):
        from unittest import mock
        from company import agyrun, call, ext, mail
        roster.update(lambda d: roster.by_id(d, 'app').update(engine='Agy', model='gemini-4-neon-xhigh'))   # 目标是 Claude
        app = roster.by_id(roster.load(), 'app')
        self.fake('agy_stream', json.dumps({'event': 'result', 'result': {
            'conversation_id': '5b140000-1111-4222-8333-000000000301', 'status': 'SUCCESS', 'response': '完成',
            'denied_actions': []}}) + '\n')
        real_turn = ext.agy_stream_turn
        held = []

        def turn_while_leader_dispatches(*a, **kw):   # 这一轮跑着时 leader 拿着它的派活锁，轮末切回被跳过
            out = real_turn(*a, **kw)
            held.append(call._take_lock(app['dept'], app['name']))
            return out

        mail.enqueue('app', '最后一件', sender='老板', now=100.0)
        try:
            with mock.patch.object(ext, 'agy_stream_turn', side_effect=turn_while_leader_dispatches):
                self.assertEqual(agyrun.run_loop('app', now=105.0), 0)
        finally:
            for lock in held:
                lock.close()
        self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Agy')
        err = agyrun.read_state('app').get('last_error') or ''
        self.assertTrue(err.startswith('没切回 Claude：') and err.endswith('，superclaude 重连 app 再试'), err)
        self.assertEqual(agyrun.status_of(roster.by_id(roster.load(), 'app'), None)[0], 'hot')

    def test_h31_claude_delivery_skips_decide_mail_already_delivered_by_decision_page(self):
        from unittest import mock
        from company import decide, ext, mail
        item = {
            'id': 'food-8', 'pid': 'food', 'who': 'food', 'title': '菜单', 'state': 'answered',
            'options': [{'key': 'A', 'label': '同意'}], 'answer': {'choice': 'A', 'note': '照办', 'ts': 100.0},
            'delivered': False, 'pushed': True, 'tries': 0,
        }
        ip = decide._item_path('food-8')
        ip.parent.mkdir(parents=True, exist_ok=True)
        decide._write(ip, item)
        stale = mail.enqueue('food', '【系统自动补信】' + decide._delivery_text([item]), sender='拍板页', kind='decide', ref=['food-8'], now=200.0)
        mail.enqueue('food', '别的活', sender='老板', now=201.0)
        decide._write(ip, dict(item, delivered=True))   # 拍板页已经抢先送到了
        with mock.patch.object(ext, 'bg_wake') as wake:
            self.assertIn(('claude-deliver', 'food'), mail.deliver_tick(now=210.0))
        self.assertEqual(len(wake.call_args_list), 1)
        self.assertNotIn('系统自动补信', wake.call_args_list[0].args[1])
        self.assertTrue((paths.mail_dir('food') / 'done' / stale.name).exists())
        # 信箱里只剩送过的拍板信：一封都不发
        mail.enqueue('food', '又一封补信', sender='拍板页', kind='decide', ref=['food-8'], now=300.0)
        with mock.patch.object(ext, 'bg_wake') as wake2:
            mail.deliver_tick(now=310.0)
        self.assertEqual(wake2.call_count, 0)
        self.assertEqual(mail.pending_mails('food'), [])

    def test_h32_denied_decide_followup_is_marked_and_never_followed_up_again(self):
        from unittest import mock
        from company import agyrun, decide, ext, mail
        sid1 = '5b140000-1111-4222-8333-000000000321'

        def to_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1, model='gemini-4-neon-xhigh')

        roster.update(to_agy)
        item = {
            'id': 'app-32', 'pid': 'app', 'who': 'app', 'title': '架构选型', 'state': 'answered',
            'options': [{'key': 'B', 'label': '采用方案B'}], 'answer': {'choice': 'B', 'note': '按 B 办', 'ts': 200.0},
            'delivered': False, 'pushed': True, 'tries': 0,
        }
        ip = decide._item_path('app-32')
        ip.parent.mkdir(parents=True, exist_ok=True)
        decide._write(ip, item)
        mail.enqueue('app', decide._delivery_text([item]), sender='拍板页', kind='decide', ref=['app-32'], now=330.0)
        mail.enqueue('app', '一件普通的活', sender='老板', now=331.0)
        real_turn = ext.agy_stream_turn
        outcomes = [[{'action': 'Bash'}], [], [{'action': 'Bash'}], [{'action': 'Bash'}]]

        def turn(*a, **kw):   # 拍板信被拦 → 普通活成功（失败次数清零）→ 补信又被拦
            self.fake('agy_stream', json.dumps({'event': 'result', 'result': {
                'conversation_id': sid1, 'status': 'SUCCESS', 'response': '好', 'denied_actions': outcomes.pop(0)}}) + '\n')
            return real_turn(*a, **kw)

        with mock.patch.object(ext, 'agy_stream_turn', side_effect=turn):
            self.assertEqual(agyrun.run_loop('app', now=335.0), 0)
        done = [json.loads(f.read_text(encoding='utf-8')) for f in sorted((paths.mail_dir('app') / 'done').glob('*.json'))]
        # 补信带 followup 标记；它被拦时不再套一层补第三封；按 H64 不标送达，补信回信箱顶层、人暂停等重连
        self.assertEqual([(m['kind'], m.get('followup')) for m in done], [('decide', None), ('mail', None)])
        self.assertEqual([(m['kind'], m.get('followup')) for _, m in mail.pending_mails('app')], [('decide', True)])
        self.assertFalse(decide._read(ip)['delivered'])
        self.assertTrue(agyrun.read_state('app').get('paused'))

    def test_h33_task_called_right_after_switch_is_its_own_mail_not_merged_into_handover(self):
        from company import call, mail
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))
        self.fake('agents.json', '[]')
        code, msg = call.call('App 开发部/美术', '导出 USDZ。验收：ls out.usdz')
        self.assertEqual(code, 0, msg)
        pending = [m for _, m in mail.pending_mails('app-3d')]
        self.assertEqual([m['kind'] for m in pending], ['handover', 'mail'])
        self.assertNotIn('ls out.usdz', pending[0]['text'])
        # 人又切回 Claude、清残信：只删 agy 专用的交接信，真活原样留给 Claude
        mail.purge_residual('app-3d')
        left = [m for _, m in mail.pending_mails('app-3d')]
        self.assertEqual([m['text'] for m in left], [pending[1]['text']])
        self.assertIn('ls out.usdz', left[0]['text'])

    def test_h34_claude_turn_crashing_every_time_still_gives_up_after_six_hours(self):
        from company import mail
        # 每次都断在挪进 doing/ 之后、写 first_try 之前：挪回顶层时补上 first_try
        mail.move_mail(mail.enqueue('food', '老断的信', sender='老板', now=5000.0), 'doing')
        mail._reap_crashed_turns(roster.load(), 5010.0)
        (f, m), = mail.pending_mails('food')
        self.assertEqual(m.get('first_try'), 5010.0)
        # 6 小时后还在断：进 failed/、记日志，不再每 10 秒起一次送信
        mail.move_mail(f, 'doing')
        mail._reap_crashed_turns(roster.load(), 5010.0 + mail.DELIVER_GIVE_UP + 1)
        self.assertEqual(mail.pending_mails('food'), [])
        self.assertEqual(len(list((paths.mail_dir('food') / 'failed').glob('*.json'))), 1)
        self.assertIn('有 1 封信没送出去', mail.failed_notice())
        self.assertTrue((paths.cache_dir() / 'mail-failed.log').read_text(encoding='utf-8').strip())

    def test_h35_open_interactive_keeps_handoff_mark_until_handoff_really_ran(self):
        from unittest import mock
        from company import agyrun, call, ext, mail

        def to_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000351', model='gemini-4-neon-xhigh')

        roster.update(to_agy)
        app = roster.by_id(roster.load(), 'app')
        held = []

        def chat_while_leader_dispatches(*a, **kw):   # 人在交互里聊着，leader 拿着它的派活锁
            held.append(call._take_lock(app['dept'], app['name']))
            return 0

        agyrun.mark_handoff_after_turn('app')
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            try:
                with mock.patch.object(ext, 'agy_interactive', side_effect=chat_while_leader_dispatches):
                    self.assertEqual(agyrun.open_interactive('app'), 0)
            finally:
                for lock in held:
                    lock.close()
            self.assertTrue(agyrun.read_state('app').get('handoff_after_turn'))   # 换班拿不到锁没跑：标记留着
            with mock.patch.object(ext, 'agy_interactive', return_value=0):
                self.assertEqual(agyrun.open_interactive('app'), 0)
        self.assertFalse(agyrun.read_state('app').get('handoff_after_turn'))
        self.assertEqual([m.get('kind') for _, m in mail.pending_mails('app')], ['handover'])

    def test_h36_archive_in_normal_mode_does_not_create_mailbox(self):
        from company import handoff, mail
        self.assertFalse(paths.mail_dir('app-3d').exists())
        rc, out = handoff.archive_cmd('app-3d')
        self.assertEqual(rc, 0, out)
        self.assertFalse(paths.mail_dir('app-3d').exists())   # 平时模式收工：不新建信箱目录
        self.assertEqual(mail.pending_mails('food'), [])
        self.assertFalse(paths.mail_dir('food').exists())

    def test_h38_moved_session_not_adopted_fails_instead_of_waking_old_sid(self):
        from unittest import mock
        from company import call, ext
        old = roster.by_id(roster.load(), 'app-ios')['sid']
        new = 'c0000000-0000-4000-8000-000000000381'
        tdir = paths.projects_dir() / '-Users-x'
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / (old + '.jsonl')).write_text(
            json.dumps({'type': 'continued-in', 'sessionId': old, 'continuedInSessionId': new}) + '\n', encoding='utf-8')
        self.fake('agents.json', json.dumps([{'kind': 'background', 'id': 'jobnew38', 'state': 'done', 'status': 'idle', 'sessionId': new}]))
        person = roster.by_id(roster.load(), 'app-ios')
        with mock.patch.object(roster, 'update', side_effect=roster.RosterError('写盘失败')), \
                mock.patch.object(ext, 'bg_wake') as wake:
            self.assertEqual(call.restart_idle(person, '新任务'), ('fail', '会话已转到后台但花名册没改上'))
        self.assertEqual(wake.call_count, 0)

    def test_h40_takeover_result_lists_people_whose_agy_state_was_not_written(self):
        from unittest import mock
        from company import agyrun, takeover
        TestSeg3GroupATuiAndSelfcheck._setup_claude_full_and_agy_ok(self, time.time())
        real_update = agyrun.update_state

        def disk_full_on_reset(pid, **kw):
            if 'failures' in kw and kw.get('paused') is False:
                raise OSError(28, 'No space left on device')
            return real_update(pid, **kw)

        with mock.patch.object(agyrun, 'update_state', side_effect=disk_full_on_reset):
            rc, out = takeover.run(['agy', '--only', 'App 开发部'])
        self.assertEqual(rc, 0, out)
        self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Agy')
        self.assertIn('agy 状态没写进', out)
        self.assertIn('app', out)

    def test_h41_conversation_table_footer_is_ignored_and_count_mismatch_is_logged(self):
        from company import ext
        s1 = '5b140000-1111-4222-8333-000000000411'
        s2 = '5b140000-1111-4222-8333-000000000412'
        head = 'ID                                    SIZE     MODIFIED          STATUS  TITLE\n'
        rows = ('%s  29.9 MB  2026-12-16 17:24  active  主会话\n' % s1) + ('%s  10.1 MB  2026-12-16 17:00  idle    后台\n' % s2)
        log_p = paths.cache_dir() / 'agy-conv-parse.log'
        # 1. 表格后面多一行页脚（不像数据行）：不作废整表
        self.fake('agy_conv_list', 'Saved conversations: 2 (total 40.0 MB)\n\n' + head + rows + 'Use --limit to show more\n')
        self.assertEqual(ext.agy_active_conversations(), {s1})
        self.assertFalse(log_p.exists())
        # 2. 首行说 3 条、只解析出 2 条：不确定，落一行日志（不写会话 ID 和标题）
        self.fake('agy_conv_list', 'Saved conversations: 3 (total 40.0 MB)\n\n' + head + rows)
        self.assertIsNone(ext.agy_active_conversations())
        log = log_p.read_text(encoding='utf-8')
        self.assertEqual(len(log.splitlines()), 1)
        self.assertNotIn(s1, log)
        self.assertNotIn('主会话', log)
        # 3. 像数据行、ID 列却不是 UUID（列错位）：照旧作废，也落日志
        self.fake('agy_conv_list', head + rows + '会话  %s  10.1 MB  2026-12-16 17:00  active  后台\n' % s2)
        self.assertIsNone(ext.agy_active_conversations())
        self.assertEqual(len(log_p.read_text(encoding='utf-8').splitlines()), 2)

    def test_h42_uncertain_mark_written_once_never_breaks_the_beat_and_cleared_when_mail_gone(self):
        from unittest import mock
        from company import agyrun, ext, mail
        s1, s2 = '5b140000-1111-4222-8333-000000000421', '5b140000-1111-4222-8333-000000000422'
        head = 'ID                                    SIZE     MODIFIED          STATUS  TITLE\n'
        good = head + '%s  29.9 MB  2026-12-16 17:24  idle    a\n%s  10.1 MB  2026-12-16 17:00  idle    b\n' % (s1, s2)

        def setup(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid=s1)
            roster.by_id(d, 'app-ios').update(engine='Agy', sid=s2)

        roster.update(setup)
        a_mail = mail.enqueue('app', '待办', sender='老板', now=100.0)
        self.fake('agy_conv_list', head + '坏行 %s\n' % s1)   # 像数据行但列错位：查不准
        real_update = agyrun.update_state
        with mock.patch.object(ext, 'start_detached', return_value=4242), \
                mock.patch.object(agyrun, 'update_state', wraps=real_update) as up:
            # 1. 查不准连着两拍：只写一次
            mail.deliver_tick(now=110.0)
            mail.deliver_tick(now=120.0)
            self.assertEqual(len([c for c in up.call_args_list if c.kwargs.get('last_state') == 'uncertain']), 1)
        # 2. 状态写不进（磁盘满）也不打断这一拍
        agyrun.write_state('app', {})
        with mock.patch.object(agyrun, 'update_state', side_effect=OSError(28, 'No space left on device')):
            mail.deliver_tick(now=130.0)
        # 3. 这个人的信被挪走了；别人有信让本拍查准了：他身上的「查不准」照样清掉
        agyrun.update_state('app', last_state='uncertain', last_error=mail.UNCERTAIN)
        mail.move_mail(a_mail, 'failed')
        mail.enqueue('app-ios', '别人的信', sender='老板', now=140.0)
        self.fake('agy_conv_list', good)
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            self.assertIn(('agy-run', 'app-ios'), mail.deliver_tick(now=150.0))
        self.assertNotEqual(agyrun.read_state('app').get('last_state'), 'uncertain')

    def test_h43_uncertain_text_shown_in_full_and_running_state_is_read_only(self):
        from unittest import mock
        from company import agyrun, ext, mail, takeover
        roster.update(lambda d: roster.by_id(d, 'app').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000431'))
        agyrun.update_state('app', last_state='uncertain', last_error=mail.UNCERTAIN)
        self.assertEqual(agyrun.status_of(roster.by_id(roster.load(), 'app'), None), ('hot', mail.UNCERTAIN))
        # 时钟回拨（标记时间在未来）：看一眼只当没在跑，不删文件；起新接替时在锁里换掉
        mark = takeover.running_file()
        mark.parent.mkdir(parents=True, exist_ok=True)
        future = time.time() + 3600
        mark.write_text(json.dumps({'at': future, 'pid': os.getpid()}), encoding='utf-8')
        self.assertEqual(takeover.running_state(time.time()), '')
        self.assertEqual(json.loads(mark.read_text(encoding='utf-8'))['at'], future)
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            self.assertEqual(takeover.start_async('agy'), 'started')
        self.assertLessEqual(json.loads(mark.read_text(encoding='utf-8'))['at'], time.time())

    def test_h44_decide_mail_denied_into_pause_stays_in_inbox_and_not_delivered(self):
        from company import agyrun, decide, mail
        sid1 = '5b140000-1111-4222-8333-000000000441'

        def to_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1, model='gemini-4-neon-xhigh')

        roster.update(to_agy)
        item = {
            'id': 'app-44', 'pid': 'app', 'who': 'app', 'title': '架构选型', 'state': 'answered',
            'options': [{'key': 'B', 'label': '采用方案B'}], 'answer': {'choice': 'B', 'note': '按 B 办', 'ts': 200.0},
            'delivered': False, 'pushed': True, 'tries': 0,
        }
        ip = decide._item_path('app-44')
        ip.parent.mkdir(parents=True, exist_ok=True)
        decide._write(ip, item)
        mail.enqueue('app', decide._delivery_text([item]), sender='拍板页', kind='decide', ref=['app-44'], now=330.0)
        self.fake('agy_stream', json.dumps({'event': 'result', 'result': {
            'conversation_id': sid1, 'status': 'SUCCESS', 'response': '准备执行', 'denied_actions': [{'action': 'Bash'}]}}) + '\n')
        # 拍板信被拦 → 补信又被拦、进入暂停：回话没落实，不标送达；补信回到信箱顶层，重连后再送
        self.assertEqual(agyrun.run_loop('app', now=335.0), 0)
        self.assertTrue(agyrun.read_state('app').get('paused'))
        self.assertFalse(decide._read(ip)['delivered'])
        pending = [m for _, m in mail.pending_mails('app')]
        self.assertEqual([(m['kind'], m.get('ref')) for m in pending], [('decide', ['app-44'])])
        self.assertEqual(list((paths.mail_dir('app') / 'doing').glob('*.json')), [])

    def test_h45_only_conversation_not_found_drops_the_agy_session_id(self):
        from company import agyrun, mail
        sid1 = '5b140000-1111-4222-8333-000000000451'

        def to_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1, model='gemini-4-neon-xhigh')

        roster.update(to_agy)
        self.fake('agy_stream', '')
        self.fake('agy_rc', '1')
        # 1. 模型找不到、接口 404：普通失败，不清 sid、不另开新会话
        self.fake('agy_stderr', 'Error: model "gemini-x" not found (HTTP 404)\n')
        mail.enqueue('app', '活一', sender='老板', now=100.0)
        self.assertEqual(agyrun.run_loop('app', now=105.0), 0)
        self.assertEqual(roster.by_id(roster.load(), 'app').get('sid'), sid1)
        # 2. 真机原文：conversation "<sid>" not found：清掉 sid、按新会话重开
        agyrun.clear_pause('app')
        self.fake('agy_stderr', 'Error: Conversation "%s" not found\n' % sid1)
        mail.enqueue('app', '活二', sender='老板', now=200.0)
        self.assertEqual(agyrun.run_loop('app', now=205.0), 0)
        self.assertIsNone(roster.by_id(roster.load(), 'app').get('sid'))

    def test_h46_agy_handoff_mail_is_a_handover_sorted_first_and_purged_on_switchback(self):
        from unittest import mock
        from company import ext, handoff, mail

        def to_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000461', model='gemini-4-neon-xhigh')

        roster.update(to_agy)
        mail.enqueue('app', '早先到的活', sender='老板', now=100.0)
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            rc, out = handoff.run('app', force=True)
        self.assertEqual(rc, 0, out)
        pending = [m for _, m in mail.pending_mails('app')]
        # 新会话第一轮先读换班信（岗位文件、上一任摘录），再干早先到的活
        self.assertEqual([(m['kind'], m['text'][:5]) for m in pending], [('handover', '这是一次 '), ('mail', '早先到的活')])
        # 换班后没轮转就切回 Claude：清残信把换班信删掉（老的 handoff 拼法也认），活留着
        mail.enqueue('app', '老版本留下的换班信', sender='系统换班', kind='handoff', now=150.0)
        mail.purge_residual('app')
        self.assertEqual([m['text'] for _, m in mail.pending_mails('app')], ['早先到的活'])

    def test_h47_success_without_text_counts_response_logged_and_every_failed_mail_is_logged(self):
        from company import agyrun, handoff, mail
        sid1 = '5b140000-1111-4222-8333-000000000471'

        def to_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1, model='gemini-4-neon-xhigh')
            roster.set_agy_sid(d, 'app-3d', None)
            roster.by_id(d, 'app-3d')['engine'] = 'Agy'

        roster.update(to_agy)
        log_p = paths.cache_dir() / 'mail-failed.log'

        def result(resp):
            return json.dumps({'event': 'result', 'result': {
                'conversation_id': sid1, 'status': 'SUCCESS', 'response': resp, 'denied_actions': []}}) + '\n'

        # 1. 末步没再出字（只用工具干完了活）：rc=0、SUCCESS 就算成功
        self.fake('agy_stream', result(''))
        mail.enqueue('app', '写汇报', sender='老板', now=100.0)
        self.assertEqual(agyrun.run_loop('app', now=105.0), 0)
        self.assertEqual(len(list((paths.mail_dir('app') / 'done').glob('*.json'))), 1)
        self.assertEqual(agyrun.read_state('app').get('last_state'), 'ok')
        # 2. 没收到 text_delta、只在 result 里给了正文：补写进 turns.log
        self.fake('agy_stream', result('汇报已写好'))
        mail.enqueue('app', '再写一份', sender='老板', now=200.0)
        self.assertEqual(agyrun.run_loop('app', now=205.0), 0)
        self.assertIn('汇报已写好', (paths.agy_state_dir('app') / 'turns.log').read_text(encoding='utf-8'))
        self.assertFalse(log_p.exists())
        # 3. 挪进 failed/ 的入口都记日志：轮转出错、断轮收拾、收工
        self.fake('agy_stream', '')
        self.fake('agy_rc', '1')
        mail.enqueue('app', '会出错的活', sender='老板', now=300.0)
        self.assertEqual(agyrun.run_loop('app', now=305.0), 0)
        self.assertEqual(len(log_p.read_text(encoding='utf-8').splitlines()), 1)
        mail.move_mail(mail.enqueue('app', '断轮的活', sender='老板', now=400.0), 'doing')
        mail._reap_crashed_turns(roster.load(), 410.0)
        self.assertEqual(len(log_p.read_text(encoding='utf-8').splitlines()), 2)
        mail.enqueue('app-3d', '收工前没送的信', sender='老板', now=500.0)
        rc, out = handoff.archive_cmd('app-3d')
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(log_p.read_text(encoding='utf-8').splitlines()), 3)

    def test_h48_run_loop_and_open_yield_to_conversation_open_elsewhere_but_not_to_itself(self):
        from unittest import mock
        from company import agyrun, ext, mail
        sid1 = '5b140000-1111-4222-8333-000000000481'
        head = 'ID                                    SIZE     MODIFIED          STATUS  TITLE\n'

        def conv(state):
            return head + '%s  29.9 MB  2026-12-16 17:24  %-6s  主会话\n' % (sid1, state)

        def to_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1, model='gemini-4-neon-xhigh')

        roster.update(to_agy)
        self.fake('agy_stream', json.dumps({'event': 'result', 'result': {
            'conversation_id': sid1, 'status': 'SUCCESS', 'response': '好', 'denied_actions': []}}) + '\n')
        mail.enqueue('app', '活一', sender='老板', now=100.0)
        mail.enqueue('app', '活二', sender='老板', now=101.0)
        # 1. 会话正在手机/网页上开着（或查不准）：不动信、礼让退出
        for listing in (conv('active'), head + '坏行 %s\n' % sid1):
            self.fake('agy_conv_list', listing)
            self.assertEqual(agyrun.run_loop('app', now=105.0), 0)
            self.assertEqual(len(mail.pending_mails('app')), 2)
            self.assertEqual(list((paths.mail_dir('app') / 'doing').glob('*.json')), [])
        # 2. 自己刚跑完的会话还显示 active 一小会儿：不把自己挡住，两封都跑完
        self.fake('agy_conv_list', conv('idle'))
        real_turn = ext.agy_stream_turn

        def turn_then_still_active(*a, **kw):
            out = real_turn(*a, **kw)
            self.fake('agy_conv_list', conv('active'))
            return out

        with mock.patch.object(ext, 'agy_stream_turn', side_effect=turn_then_still_active):
            self.assertEqual(agyrun.run_loop('app', now=110.0), 0)
        self.assertEqual(mail.pending_mails('app'), [])
        self.assertEqual(len(list((paths.mail_dir('app') / 'done').glob('*.json'))), 2)
        # 3. 对话位按回车打开：会话在别处开着就不打开，给一句话
        with mock.patch.object(ext, 'agy_interactive', return_value=0) as inter, mock.patch('builtins.print') as pr:
            self.assertEqual(agyrun.open_interactive('app'), agyrun.OPEN_REFUSED)
        self.assertEqual(inter.call_count, 0)
        self.assertIn('这个会话正在别处打开着', str(pr.call_args_list))

    def test_h49_quota_check_refreshes_stale_cache_and_mail_waits_until_reset(self):
        import calendar
        from unittest import mock
        from company import agyrun, ext, mail

        def to_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000491', model='gemini-4-neon-xhigh')

        roster.update(to_agy)
        rst = float(calendar.timegm((2026, 12, 16, 20, 0, 0)))
        t = rst - 3600
        paths.agy_usage_file().parent.mkdir(parents=True, exist_ok=True)
        paths.agy_usage_file().write_text(json.dumps({'fetched_at': t - 600, 'usage': {
            'gemini': {'five_hour': {'percent': 50, 'reset': '2026-12-16T20:00:00Z'}}, '3p': {}}}), encoding='utf-8')
        self.fake('agy_usage', json.dumps({'command': {'data': {'groups': [{'name': 'Gemini Models', 'buckets': [
            {'id': 'gemini-5h', 'window': '5h', 'remaining_fraction': 0.0, 'reset_time': '2026-12-16T20:00:00Z'}]}]}}}))
        self.fake('agy_stream', '')
        self.fake('agy_rc', '1')
        # 1. 本地缓存还停在 50%：现刷一次才知道额度已用完，信等重置再送，不进 failed/
        mail.enqueue('app', '活一', sender='老板', now=t - 10)
        self.assertEqual(agyrun.run_loop('app', now=t), 0)
        st = agyrun.read_state('app')
        self.assertEqual((st.get('last_state'), st.get('quota_reset')), ('quota', rst))
        self.assertEqual(list((paths.mail_dir('app') / 'failed').glob('*.json')), [])
        # 2. 重置前新到的信：轮转和送信节拍都不起，信留着
        mail.enqueue('app', '活二', sender='老板', now=t + 5)
        with mock.patch.object(ext, 'agy_stream_turn', wraps=ext.agy_stream_turn) as turn, \
                mock.patch.object(ext, 'start_detached', return_value=4242) as spawn:
            self.assertEqual(agyrun.run_loop('app', now=t + 10), 0)
            mail.deliver_tick(now=t + 10)
        self.assertEqual((turn.call_count, spawn.call_count), (0, 0))
        self.assertEqual([m['text'] for _, m in mail.pending_mails('app', due_before=t + 10)], ['活二'])

    def test_h50_opening_agy_while_switchback_unsure_keeps_pause_and_does_not_switch_back(self):
        from unittest import mock
        from company import agyrun, ext
        # 部门已切回 Claude，人还在 agy 上：上次切回起会话结果不明，暂停等人核对
        roster.update(lambda d: roster.by_id(d, 'app').update(
            engine='Agy', sid='5b140000-1111-4222-8333-000000000501', model='gemini-4-neon-xhigh'))
        agyrun.update_state('app', paused=True, last_state='error', last_error=agyrun.SWITCHBACK_UNSURE)
        with mock.patch.object(ext, 'start_detached', return_value=4242), \
                mock.patch.object(ext, 'agy_interactive', return_value=0) as inter, \
                mock.patch.object(agyrun, 'align_person', return_value=('aligned', '')) as align, \
                mock.patch('builtins.print') as pr:
            self.assertEqual(agyrun.open_interactive('app'), 0)
        self.assertEqual((inter.call_count, align.call_count), (1, 0))
        st = agyrun.read_state('app')
        self.assertEqual((st.get('paused'), st.get('last_error'), st.get('holder')), (True, agyrun.SWITCHBACK_UNSURE, ''))
        self.assertEqual(pr.call_count, 0)   # H65：不在拉起 TUI 前打印（会被盖掉），交代留给说明屏
        self.assertIn('切回 Claude 结果不明，先核对花名册，再按 T 或 superclaude 重连', agyrun.take_open_note('app'))

    def test_h51_working_without_pid_is_not_a_background_job_and_skipped_switch_shows_on_taskbar(self):
        from unittest import mock
        from company import agyrun, ext, mail, status
        app_sid = roster.by_id(roster.load(), 'app')['sid']
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))
        # 1. state=working 但进程早没了（没有 pid）：不算挂着后台任务，照样切到 agy（和 status.py 判忙的口径一致）
        self.fake('agents.json', json.dumps([
            {'kind': 'background', 'id': 'jobapp01', 'state': 'working', 'status': 'idle', 'sessionId': app_sid}]))
        self.assertEqual(agyrun.align_person('app')[0], 'aligned')
        # 2. 送信节拍替人切 agy 没切成：原因写进 state，任务栏那行看得见；切上了就清掉
        ios = roster.by_id(roster.load(), 'app-ios')
        mail.enqueue('app-ios', '活', sender='老板', now=100.0)
        with mock.patch.object(agyrun, 'align_person', return_value=('skip', '窗口开在别处停不掉')), \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=105.0)
        snap = {'by_sid': {}, 'all': []}
        self.assertIn('没切到agy：窗口开在别处停不掉', status.of(ios, snap, None)[1])
        with mock.patch.object(agyrun, 'align_person', return_value=('noop', '已在 Agy 上')), \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            mail.deliver_tick(now=115.0)
        self.assertNotIn('没切到', status.of(ios, snap, None)[1])

    def test_h52_settings_without_model_falls_back_and_press_t_hint_matches_preflight(self):
        from unittest import mock
        from pathlib import Path
        from company import agy, render, takeover
        settings = Path(os.environ['COMPANY_AGY_SETTINGS'])
        # 1. settings.json 里没有 model 键（agy 从没让人选过模型）：用代码里的默认模型
        settings.write_text('{"theme": "dark"}', encoding='utf-8')
        self.assertEqual(agy.default_model(), agy.DEFAULT_MODEL)
        # 2. Claude 长时间满额、agy 的 gemini 桶还有：模型认不出时接替预检会拒，底栏就不提示「按 T」
        now = 1797451200.0
        paths.agy_usage_file().parent.mkdir(parents=True, exist_ok=True)
        paths.agy_usage_file().write_text(json.dumps({'fetched_at': now - 60, 'usage': {
            'gemini': {'five_hour': {'percent': 40, 'reset': '2026-12-17T20:00:00Z'}}, '3p': {}}}), encoding='utf-8')
        full = {'five': (100, now + 3 * 3600), 'week': (None, None)}
        with mock.patch.object(org, 'effective_limits', return_value=full), \
                mock.patch.object(render, 'has_other_org', return_value=False):
            settings.write_text('{"model": "Gemini 9 Ultra"}', encoding='utf-8')
            self.assertFalse(takeover._preflight_agy(None, now, dry_run=True)[0])
            self.assertEqual(tui._takeover_hint(tui.State(me=''), {}, now), '')
            settings.write_text('{"model": "Gemini 4 Neon (XHigh)"}', encoding='utf-8')
            self.assertIn('按 T', tui._takeover_hint(tui.State(me=''), {}, now))

    def test_h53_tell_signs_unknown_session_and_refuses_old_or_archived_sessions(self):
        from unittest import mock
        from company import ext, mail
        stranger = '5b140000-1111-4222-8333-000000000531'
        old_app = '5b140000-1111-4222-8333-000000000532'
        ios_sid = roster.by_id(roster.load(), 'app-ios')['sid']
        roster.update(lambda d: roster.by_id(d, 'app').setdefault('old_sids', []).append(old_app))
        roster.update(lambda d: roster.archive(d, 'app-ios'))
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            # 1. 花名册查不到的会话：署名「未知会话（前 8 位）」，不冒充老板
            os.environ['CLAUDE_CODE_SESSION_ID'] = stranger
            self.assertEqual(mail.tell('app-3d', '陌生会话来信', now=100.0)[0], 0)
            # 2. 换班前的旧会话、已收工的人的会话：拒发并说明
            for sid, why in ((old_app, '旧会话'), (ios_sid, '已收工')):
                os.environ['CLAUDE_CODE_SESSION_ID'] = sid
                rc, out = mail.tell('app-3d', '旧会话来信', now=110.0)
                self.assertEqual(rc, 1, out)
                self.assertIn(why, out)
            # 3. 没有会话 ID（他本人在终端敲）：署名老板
            os.environ.pop('CLAUDE_CODE_SESSION_ID')
            self.assertEqual(mail.tell('app-3d', '老板来信', now=120.0)[0], 0)
        got = [(m['from'], m['text'].split(' · ')[0]) for _, m in mail.pending_mails('app-3d')]
        self.assertEqual(got, [('未知会话（5b140000）', '【来自 未知会话（5b140000）'), ('老板', '【来自 老板')])

    def test_h54_throttled_mail_waits_a_window_and_mark_survives_a_good_round_until_cooldown(self):
        from unittest import mock
        from company import agyrun, ext, mail
        s1, s2 = '5b140000-1111-4222-8333-000000000541', '5b140000-1111-4222-8333-000000000542'

        def to_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid=s1, model='gemini-4-neon-xhigh')
            roster.set_agy_sid(d, 'app-3d', s2)
            roster.by_id(d, 'app-3d').update(engine='Agy', model='gemini-4-neon-xhigh')

        roster.update(to_agy)
        t0 = time.time() - 10
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            for idx, (caller_sid, target_id) in enumerate([(s1, 'app-3d'), (s2, 'app'), (s1, 'app-3d'), (s2, 'app'), (s1, 'app-3d')]):
                os.environ['ANTIGRAVITY_CONVERSATION_ID'] = caller_sid
                self.assertEqual(mail.tell(target_id, '收到 %d' % idx, now=t0 + idx * 5)[0], 0)
        # 1. 超限的那封推后一个窗口再送
        dues = [m['due'] for _, m in mail.pending_mails('app-3d')]
        self.assertEqual(dues, [t0, t0 + 10, t0 + 20 + mail.PAIR_WINDOW])
        # 2. 冷却期内 app-3d 成功跑完一轮：「互发过密」提示不洗掉；冷却过了才不显示
        self.fake('agy_stream', json.dumps({'event': 'result', 'result': {
            'conversation_id': s2, 'status': 'SUCCESS', 'response': '好', 'denied_actions': []}}) + '\n')
        self.assertEqual(agyrun.run_loop('app-3d', now=t0 + 25), 0)
        self.assertEqual(agyrun.read_state('app-3d').get('last_state'), 'ok')
        p3d = roster.by_id(roster.load(), 'app-3d')
        self.assertIn('互发过密', agyrun.status_of(p3d, None)[1])
        with mock.patch('time.time', return_value=t0 + 20 + mail.PAIR_WINDOW + 1):
            self.assertNotIn('互发过密', agyrun.status_of(p3d, None)[1])

    def test_h55_selfcheck_needs_model_settings_timeout_flags_and_zero_conversations_is_empty_set(self):
        from company import ext
        # 1. 外包和轮转都靠 --model / --settings / --print-timeout：旧版 agy 没有就在自检里报出来
        self.fake('agy_help', 'agy --mode --remote-control --conversation --output-format --effort')
        miss = ' '.join(selfcheck._agy_problems())
        for flag in ('--model', '--settings', '--print-timeout'):
            self.assertIn('找不到 %s' % flag, miss)
        # 2. 一条会话都没存过：明确是 0 条，返回空集合而不是「查不准」
        for out in ('Saved conversations: 0 (total 0 B)\n', 'No saved conversations\n', 'No saved conversations found.\n'):
            self.fake('agy_conv_list', out)
            self.assertEqual(ext.agy_active_conversations(), set(), out)
        self.fake('agy_conv_list', 'something else\n')
        self.assertIsNone(ext.agy_active_conversations())

    def test_h56_skipped_switchback_shows_press_t_within_width_and_takeover_to_agy_clears_it(self):
        from company import agyrun, pane, takeover
        TestSeg3GroupATuiAndSelfcheck._setup_claude_full_and_agy_ok(self, time.time())
        roster.update(lambda d: roster.by_id(d, 'app-ios').update(
            engine='Agy', sid='5b140000-1111-4222-8333-000000000561', model='gemini-4-neon-xhigh'))   # 目标是 Claude
        why = '没切回 Claude：查不到 Claude 会话状态：claude agents 超时，superclaude 重连 app-ios 再试'
        agyrun.update_state('app-ios', last_state='error', last_error=why)
        ios = roster.by_id(roster.load(), 'app-ios')
        # 1. 任务栏只给短句，「重连 <编号>」不被截掉；原因整句在点开它那一屏里
        self.assertEqual(agyrun.status_of(ios, None), ('hot', '没切回Claude·重连app-ios'))
        self.assertIn(why, '\n'.join(pane.plan(ios, {'by_sid': {}, 'all': []}, None)[0]))
        # 2. 放弃切回、按 T 换回 Agy：这句说明和「切回结果不明」的暂停一样清掉
        rc, out = takeover.run(['agy', '--only', 'App 开发部'])
        self.assertEqual(rc, 0, out)
        self.assertEqual(agyrun.read_state('app-ios').get('last_error'), '')

    def test_h57_takeover_logs_cleared_unsure_switchback_with_the_new_job_id(self):
        from unittest import mock
        from company import agyrun, handoff, takeover
        TestSeg3GroupATuiAndSelfcheck._setup_claude_full_and_agy_ok(self, time.time())
        roster.update(lambda d: roster.by_id(d, 'app-ios').update(
            engine='Agy', sid='5b140000-1111-4222-8333-000000000571', model='gemini-4-neon-xhigh'))   # 目标是 Claude
        # 切回时新会话起了、花名册没改上：暂停等人看
        with mock.patch.object(handoff, '_handoff', return_value=(0, '新会话已起（后台编号 bgjob571），花名册没改上，请总裁办公室核对')):
            self.assertEqual(agyrun.align_person('app-ios')[0], 'fail')
        self.assertEqual(agyrun.read_state('app-ios').get('last_error'), agyrun.SWITCHBACK_UNSURE)
        # 按 T 换回 Agy 清掉这种暂停前，接替日志留一行，带上那次起的后台编号
        rc, out = takeover.run(['agy', '--only', 'App 开发部'])
        self.assertEqual(rc, 0, out)
        self.assertFalse(agyrun.read_state('app-ios').get('paused'))
        log = (paths.cache_dir() / 'takeover.log').read_text(encoding='utf-8')
        self.assertEqual(len(log.splitlines()), 1)
        for part in ('app-ios', '切回结果不明的暂停被接替清掉，若有多出的 Claude 后台会话请核对', 'bgjob571'):
            self.assertIn(part, log)

    def test_h58_three_agy_hints_fit_the_25_column_status_at_taskbar_width_36(self):
        from company import agyrun, mail, pane, render
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))

        def on_agy(d):
            for pid, sid in (('app-ios', '5b140000-1111-4222-8333-000000000581'), ('app-3d', '5b140000-1111-4222-8333-000000000582')):
                roster.by_id(d, pid).update(engine='Agy', sid=sid, model='gemini-4-neon-xhigh')

        roster.update(on_agy)
        agyrun.update_state('app-ios', last_state='error', last_error=agyrun.SKIPPED_BACK + '正在忙，superclaude 重连 app-ios 再试')
        agyrun.update_state('app-3d', last_state='uncertain', last_error=mail.UNCERTAIN)
        why = '查不到 Claude 会话状态：claude agents 超时'
        agyrun.update_state('app', align_skip=why)   # app 还在 Claude 上，送信节拍替它切 agy 没切成
        doc, snap = roster.load(), {'by_sid': {}, 'all': []}
        rows = {r['pid']: r for r in render.build_rows(roster.people(doc), snap, {}) if r['kind'] == 'person'}
        # 任务栏宽 36、员工行状态列只剩 25 列：三句的关键字都要看得全
        for pid, key in (('app-3d', '查不准活跃会话·暂不投递'), ('app-ios', '没切回Claude·重连app-ios'), ('app', '没切到agy：查不到')):
            line = render.plain(render.render_line(rows[pid], 36, '', False))
            self.assertEqual(render.dw(line), 36, line)
            self.assertIn(key, line)
        # 和 H56 一个说法：任务栏放短句，原因整句在点开它那一屏
        self.assertIn(why, '\n'.join(pane.plan(roster.by_id(doc, 'app'), snap, None)[0]))

    def test_h59_pair_throttle_does_not_overwrite_quota_state(self):
        from unittest import mock
        from company import agyrun, ext, mail
        s1, s2 = '5b140000-1111-4222-8333-000000000591', '5b140000-1111-4222-8333-000000000592'

        def to_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid=s1)
            roster.by_id(d, 'app-3d').update(engine='Agy', sid=s2)

        roster.update(to_agy)
        t0 = time.time()
        agyrun.update_state('app-3d', last_state='quota', quota_reset=t0 + 3600, quota_bucket='gemini', last_error='额度用完')
        with mock.patch.object(ext, 'start_detached', return_value=4242):
            for idx, (caller_sid, target_id) in enumerate([(s1, 'app-3d'), (s2, 'app'), (s1, 'app-3d'), (s2, 'app'), (s1, 'app-3d')]):
                os.environ['ANTIGRAVITY_CONVERSATION_ID'] = caller_sid
                self.assertEqual(mail.tell(target_id, '收到 %d' % idx, now=t0 + idx)[0], 0)
        # 互发超限只记冷却时刻：撞额度的状态不被冲掉，额度没回来前轮转照样不起
        st = agyrun.read_state('app-3d')
        self.assertEqual((st.get('last_state'), st.get('quota_reset')), ('quota', t0 + 3600))
        self.assertEqual(st.get('throttled_until'), t0 + 4 + mail.PAIR_WINDOW)
        self.assertEqual(agyrun.status_of(roster.by_id(roster.load(), 'app-3d'), None)[0], 'quota')

    def test_h60_reopened_session_result_text_is_logged_even_if_old_session_streamed_text(self):
        from unittest import mock
        from company import agyrun, ext, mail
        sid_old, sid_new = '5b140000-1111-4222-8333-000000000601', '5b140000-1111-4222-8333-000000000602'

        def to_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid=sid_old, model='gemini-4-neon-xhigh')

        roster.update(to_agy)

        def turn(prompt, cwd, model, timeout, sid=None, on_line=None):
            if sid:   # 原会话先吐了几个字才发现记录不在
                on_line(json.dumps({'event': 'step_update', 'step_update': {'text_delta': '旧会话半句'}}))
                return 1, False, 'Error: conversation "%s" not found' % sid
            on_line(json.dumps({'event': 'result', 'result': {
                'conversation_id': sid_new, 'status': 'SUCCESS', 'response': '新会话的完整回复', 'denied_actions': []}}))
            return 0, False, ''

        mail.enqueue('app', '活', sender='老板', now=100.0)
        with mock.patch.object(ext, 'agy_stream_turn', side_effect=turn):
            self.assertEqual(agyrun.run_loop('app', now=105.0), 0)
        self.assertIn('新会话的完整回复', (paths.agy_state_dir('app') / 'turns.log').read_text(encoding='utf-8'))

    def test_h61_conv_parse_log_says_delivery_yields_and_stops_growing_past_256k(self):
        from company import ext
        log = paths.cache_dir() / 'agy-conv-parse.log'
        self.fake('agy_conv_list', 'something else\n')
        self.assertIsNone(ext.agy_active_conversations())
        self.assertIn('解析不了 agy conversations list，送信全线礼让', log.read_text(encoding='utf-8'))
        # 一直查不准、每拍记一行：过了 256 KB 就不再追加
        log.write_text('x' * (256 * 1024 + 1), encoding='utf-8')
        self.assertIsNone(ext.agy_active_conversations())
        self.assertEqual(log.stat().st_size, 256 * 1024 + 1)

    def test_h62_roster_unreadable_after_adopting_moved_session_says_so(self):
        from unittest import mock
        from company import call, ext, moved
        old = roster.by_id(roster.load(), 'app-ios')['sid']
        new = 'c0000000-0000-4000-8000-000000000621'
        tdir = paths.projects_dir() / '-Users-x'
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / (old + '.jsonl')).write_text(
            json.dumps({'type': 'continued-in', 'sessionId': old, 'continuedInSessionId': new}) + '\n', encoding='utf-8')
        self.fake('agents.json', json.dumps([{'kind': 'background', 'id': 'jobnew62', 'state': 'done', 'status': 'idle', 'sessionId': new}]))
        person = roster.by_id(roster.load(), 'app-ios')
        real_load, broken = roster.load, []

        def load(*a, **kw):
            if broken:
                raise roster.RosterError('花名册：格式不对')
            return real_load(*a, **kw)

        with mock.patch.object(moved, 'adopt', side_effect=lambda *a, **kw: broken.append(1)), \
                mock.patch.object(roster, 'load', side_effect=load), mock.patch.object(ext, 'bg_wake') as wake:
            res, why = call.restart_idle(person, '新任务')
        self.assertEqual(res, 'fail')
        self.assertIn('花名册读不了', why)
        self.assertNotIn('没改上', why)
        self.assertEqual(wake.call_count, 0)

    def test_h63_agy_open_force_skips_active_check_and_uncertain_refusal_names_it(self):
        import importlib.machinery
        import importlib.util
        from unittest import mock
        from company import agyrun, ext
        loader = importlib.machinery.SourceFileLoader('superclaude_h63', str(paths.repo() / 'bin' / 'superclaude'))
        sc = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(sc)

        def to_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000631', model='gemini-4-neon-xhigh')

        roster.update(to_agy)
        self.fake('agy_conv_list', 'something else\n')   # 会话列表解析不了：查不准
        with mock.patch.object(ext, 'start_detached', return_value=4242), \
                mock.patch.object(ext, 'agy_interactive', return_value=0) as inter, mock.patch('builtins.print') as pr:
            # 1. 查不准时对话位不打开，提示里写上出口命令
            self.assertNotEqual(sc.main(['agy-open', 'app']), 0)
            self.assertEqual(inter.call_count, 0)
            self.assertIn('superclaude agy-open app --force', str(pr.call_args_list))
            # 2. 带 --force 跳过活跃会话检查直接打开
            self.assertEqual(sc.main(['agy-open', 'app', '--force']), 0)
            self.assertEqual(inter.call_count, 1)

    def test_h64_denied_branch_never_marks_decision_delivered_even_with_zero_failures(self):
        from company import agyrun, decide, mail
        sid1 = '5b140000-1111-4222-8333-000000000641'

        def to_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1, model='gemini-4-neon-xhigh')

        roster.update(to_agy)
        item = {
            'id': 'app-64', 'pid': 'app', 'who': 'app', 'title': '架构选型', 'state': 'answered',
            'options': [{'key': 'B', 'label': '采用方案B'}], 'answer': {'choice': 'B', 'note': '按 B 办', 'ts': 200.0},
            'delivered': False, 'pushed': True, 'tries': 0,
        }
        ip = decide._item_path('app-64')
        ip.parent.mkdir(parents=True, exist_ok=True)
        decide._write(ip, item)
        mail.enqueue('app', '【系统自动补信】……按 B 办', sender='系统', kind='decide', ref=['app-64'], now=330.0, followup=True)

        def stream(denied):
            self.fake('agy_stream', json.dumps({'event': 'result', 'result': {
                'conversation_id': sid1, 'status': 'SUCCESS', 'response': '好', 'denied_actions': denied}}) + '\n')

        stream([{'action': 'Bash'}])
        # 1. 拍板补信在 failures=0 时被拦：不标送达，信回信箱顶层，人暂停等重连
        # 2. 重连后再被拦：照样不标送达
        for t in (335.0, 345.0):
            agyrun.clear_pause('app')
            self.assertEqual(agyrun.run_loop('app', now=t), 0)
            self.assertFalse(decide._read(ip)['delivered'])
            self.assertEqual([(m['kind'], m.get('followup')) for _, m in mail.pending_mails('app')], [('decide', True)])
            st = agyrun.read_state('app')
            self.assertEqual((st.get('paused'), st.get('last_error')), (True, '拍板回话被拦，等人看'))
            self.assertEqual(agyrun.status_of(roster.by_id(roster.load(), 'app'), None), ('hot', '拍板回话被拦，等人看'))
        # 3. 重连后这一轮没被拦：送进去了才标送达
        stream([])
        agyrun.clear_pause('app')
        self.assertEqual(agyrun.run_loop('app', now=355.0), 0)
        self.assertTrue(decide._read(ip)['delivered'])
        self.assertEqual(mail.pending_mails('app'), [])

    def test_h65_agy_open_refusal_and_unsure_note_stay_on_the_pane_screen(self):
        import io
        import signal
        from unittest import mock
        from company import agyrun, ext, pane
        from tests.test_pane import FakeStdin
        for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        sid1 = '5b140000-1111-4222-8333-000000000651'

        def to_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid=sid1, model='gemini-4-neon-xhigh')

        roster.update(to_agy)
        codes = []

        def child(pid, argv, sid=None):   # 对话位 fork 出去跑 superclaude agy-open：这里在本进程里跑同一个函数，它打印的会被清屏
            self.assertEqual(argv, ext.argv_agy_open('app', wait=True))
            with mock.patch('builtins.print'), mock.patch.object(ext, 'agy_interactive', return_value=0), \
                    mock.patch.object(ext, 'start_detached', return_value=4242):
                codes.append(agyrun.open_interactive('app'))
            return codes[-1], False

        def last_screen():
            out = io.StringIO()
            with mock.patch.object(pane, '_attach', side_effect=child), \
                    mock.patch.object(pane.sys, 'stdin', FakeStdin([('\n', True), ('', False)])), \
                    mock.patch.object(pane.sys, 'stdout', out), mock.patch.object(pane.select, 'select', lambda r, w, x, t: ([r[0]], [], [])):
                pane.run('app')
            return out.getvalue().split('\x1b[2J')[-1]

        # 1. 会话在别处开着被拒：专用退出码，原因留在说明屏上
        self.fake('agy_conv_list', 'Saved conversations: 1 (total 29.9 MB)\n\n'
                  'ID                                    SIZE     MODIFIED          STATUS  TITLE\n'
                  '%s  29.9 MB  2026-12-16 17:24  active  主会话\n' % sid1)
        self.assertIn('这个会话正在别处打开着', last_screen())
        self.assertEqual(codes, [agyrun.OPEN_REFUSED])
        # 2. 切回结果不明时照样打开：那句交代不在拉起 agy 前打印，退出后留在说明屏上
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        agyrun.update_state('app', paused=True, last_state='error', last_error=agyrun.SWITCHBACK_UNSURE)
        self.assertIn('切回 Claude 结果不明，先核对花名册', last_screen())
        self.assertEqual(codes[-1], 0)
        agyrun.clear_pause('app')
        self.assertNotIn('切回 Claude 结果不明', last_screen())   # 取一次就清，下次正常打开不再挂着旧话

    def test_h66_skipped_switchback_points_to_reconnect_not_t(self):
        import importlib.machinery
        import importlib.util
        from unittest import mock
        from company import agyrun, render
        loader = importlib.machinery.SourceFileLoader('superclaude_h66', str(paths.repo() / 'bin' / 'superclaude'))
        sc = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(sc)
        roster.update(lambda d: roster.by_id(d, 'app-ios').update(
            engine='Agy', sid='5b140000-1111-4222-8333-000000000661', model='gemini-4-neon-xhigh'))   # 部门仍是 Claude
        for pid in ('app-ios', 'zongkong'):   # 轮末切回被跳过留下的话
            agyrun.update_state(pid, last_state='error', last_error=agyrun.SKIPPED_BACK + '正在忙，superclaude 重连 %s 再试' % pid)
        ios = roster.by_id(roster.load(), 'app-ios')
        # 1. 任务栏指向「重连 <编号>」（顶层已是 Claude 时按 T 没用）；8 位编号也在 25 列内看得全
        self.assertEqual(agyrun.status_of(ios, None), ('hot', '没切回Claude·重连app-ios'))
        rows = {r['pid']: r for r in render.build_rows(roster.people(roster.load()), {'by_sid': {}, 'all': []}, {})
                if r['kind'] == 'person'}
        self.assertIn('没切回Claude·重连app-ios', render.plain(render.render_line(rows['app-ios'], 36, '', False)))
        self.assertEqual(agyrun.status_of(dict(ios, id='zongkong'), None)[1], '没切回Claude·重连zongkong')
        self.assertEqual(render.dw('没切回Claude·重连zongkong'), 25)
        # 2. 照提示敲 superclaude 重连 app-ios：真的再试一次切回，并清掉这句
        with mock.patch.object(agyrun, 'align_person', return_value=('aligned', '已切回')) as align, \
                mock.patch('builtins.print'), mock.patch.object(sc.mail, 'maybe_start'):
            sc.main(['重连', 'app-ios'])
        self.assertEqual(align.call_count, 1)
        self.assertEqual(agyrun.read_state('app-ios').get('last_error'), '')

    def test_h67_uncertain_mark_is_rechecked_even_when_nobody_has_due_mail(self):
        from unittest import mock
        from company import agyrun, ext, mail

        def to_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000671', model='gemini-4-neon-xhigh')

        roster.update(to_agy)
        # 1. 没人有信、也没人标着查不准：这拍不查活跃会话
        with mock.patch.object(ext, 'agy_active_conversations', wraps=ext.agy_active_conversations) as q:
            mail.deliver_tick(now=100.0)
        self.assertEqual(q.call_count, 0)
        # 2. 标着查不准、这拍没人有信：主动查一次，还查不准就照旧挂着
        agyrun.update_state('app', last_state='uncertain', last_error=mail.UNCERTAIN)
        self.fake('agy_conv_list', 'Error: conversation store is locked\n')
        mail.deliver_tick(now=110.0)
        self.assertEqual(agyrun.read_state('app').get('last_state'), 'uncertain')
        # 3. 查准了就清掉（H70：距上次查不到满 60 秒才再查）
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        with mock.patch.object(ext, 'agy_active_conversations', wraps=ext.agy_active_conversations) as q:
            mail.deliver_tick(now=170.0)
        self.assertEqual(q.call_count, 1)
        self.assertNotEqual(agyrun.read_state('app').get('last_state'), 'uncertain')
        self.assertEqual(agyrun.status_of(roster.by_id(roster.load(), 'app'), None)[1], '空闲')

    def test_h68_empty_model_falls_back_and_claude_reap_drops_agy_only_residuals(self):
        from company import agy, mail
        f = paths.agy_settings_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        # 1. settings.json 里 model 是 null 或空串：和没这个键一样用代码里的默认；文件不在仍报错（H52）
        for raw in ('{"model": null}', '{"model": ""}'):
            f.write_text(raw, encoding='utf-8')
            self.assertEqual(agy.default_model(), agy.DEFAULT_MODEL)
        f.unlink()
        with self.assertRaises(agy.AgyError):
            agy.default_model()
        # 2. Claude 上的人 doing/ 里留着 agy 专用的残信：直接删，不挪给 Claude；真信照旧挪回顶层
        for kind in mail.RESIDUAL_KINDS + ('mail',):
            mail.enqueue('app', '信：' + kind, kind=kind, now=100.0)
        for p, _ in mail.pending_mails('app'):
            mail.move_mail(p, 'doing')
        mail._reap_crashed_turns(roster.load(), 110.0)
        self.assertEqual([m['kind'] for _, m in mail.pending_mails('app')], ['mail'])
        self.assertEqual(list((paths.mail_dir('app') / 'doing').glob('*.json')), [])

    def test_h69_open_note_io_and_unknown_id_and_followup_enqueued_before_done(self):
        from unittest import mock
        from company import agyrun, ext, mail
        # 1. 没有 note：不拿锁不写文件，连目录都不建；读写出错当空串，不抛
        self.assertEqual(agyrun.take_open_note('app'), '')
        self.assertFalse(paths.agy_state_dir('app').exists())
        agyrun.update_state('app', open_note='上回的话')
        with mock.patch.object(agyrun, 'mutate_state', side_effect=OSError('磁盘满')):
            self.assertEqual(agyrun.take_open_note('app'), '')
        # 2. 编号不对：只 print 拒绝，不写 state、不建 cache/agy/<编号>/
        with mock.patch('builtins.print') as pr:
            self.assertEqual(agyrun.open_interactive('no-such'), agyrun.OPEN_REFUSED)
        self.assertTrue(pr.called)
        self.assertFalse(paths.agy_state_dir('no-such').exists())

        def to_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', model='gemini-4-neon-xhigh')
            roster.set_agy_sid(d, 'app', None)

        roster.update(to_agy)
        # 3. 首开拿不到会话 ID：走拒绝码，原因留给说明屏
        self.fake('agy_stream', '')
        with mock.patch('builtins.print'), mock.patch.object(ext, 'start_detached', return_value=4242):
            self.assertEqual(agyrun.open_interactive('app'), agyrun.OPEN_REFUSED)
        self.assertEqual(agyrun.take_open_note('app'), '未能初始化 agy 会话 ID。')
        # 4. 正常打开把上回没取走的话清掉
        sid1 = '5b140000-1111-4222-8333-000000000691'
        roster.update(lambda d: roster.set_agy_sid(d, 'app', sid1))
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        agyrun.update_state('app', open_note='上回的话')
        with mock.patch('builtins.print'), mock.patch.object(ext, 'agy_interactive', return_value=0), \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            self.assertEqual(agyrun.open_interactive('app'), 0)
        self.assertEqual(agyrun.take_open_note('app'), '')
        # 5. 被拦后补信先入队、原信再进 done/：补信写不进去时原信不会已经躺在 done/ 里
        mail.enqueue('app', '一件活', sender='老板', now=330.0)
        self.fake('agy_stream', json.dumps({'event': 'result', 'result': {
            'conversation_id': sid1, 'status': 'SUCCESS', 'response': '好', 'denied_actions': [{'action': 'Bash'}]}}) + '\n')
        real_enqueue = mail.enqueue

        def enqueue(pid, text, **kw):
            if kw.get('followup'):
                raise OSError('磁盘满')
            return real_enqueue(pid, text, **kw)

        with mock.patch.object(mail, 'enqueue', side_effect=enqueue):
            agyrun.run_loop('app', now=335.0)
        self.assertEqual(list((paths.mail_dir('app') / 'done').glob('*.json')), [])
        self.assertEqual(len(list((paths.mail_dir('app') / 'failed').glob('*.json'))), 1)

    def test_h70_unsure_prints_on_tty_recheck_backoff_and_residuals_never_reach_claude(self):
        from pathlib import Path
        from unittest import mock
        from company import agyrun, call, ext, mail
        log = paths.cache_dir() / 'mail-failed.log'

        def to_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000701', model='gemini-4-neon-xhigh')

        roster.update(to_agy)
        # 1. 切回不明时在终端里直接敲 agy-open：那句交代也打印出来
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        agyrun.update_state('app', paused=True, last_state='error', last_error=agyrun.SWITCHBACK_UNSURE)
        with mock.patch.object(agyrun.sys.stdout, 'isatty', return_value=True), mock.patch('builtins.print') as pr, \
                mock.patch.object(ext, 'agy_interactive', return_value=0), mock.patch.object(ext, 'start_detached', return_value=4242):
            self.assertEqual(agyrun.open_interactive('app'), 0)
        self.assertIn('切回 Claude 结果不明', str(pr.call_args_list))
        agyrun.clear_pause('app')
        # 2. 主动复查「查不准」带退避：同一人距上次查不到不满 60 秒不再查
        self.fake('agy_conv_list', 'Error: conversation store is locked\n')
        agyrun.update_state('app', last_state='uncertain', last_error=mail.UNCERTAIN, uncertain_at=1000.0)
        with mock.patch.object(ext, 'agy_active_conversations', wraps=ext.agy_active_conversations) as q:
            mail.deliver_tick(now=1030.0)
            self.assertEqual(q.call_count, 0)
            mail.deliver_tick(now=1061.0)   # 满 60 秒：查一次，还查不准，记下这次的时刻
            self.assertEqual(q.call_count, 1)
            mail.deliver_tick(now=1100.0)
            self.assertEqual(q.call_count, 1)
        self.assertEqual(agyrun.read_state('app').get('uncertain_at'), 1061.0)
        # 3. Claude 上的人收拾断轮：残信删不掉就记一行日志留在原处，不挪回信箱
        mail.enqueue('app-ios', '交接', kind='handover', now=100.0)
        for p, _ in mail.pending_mails('app-ios'):
            mail.move_mail(p, 'doing')
        with mock.patch.object(Path, 'unlink', side_effect=OSError('只读')):
            mail._reap_crashed_turns(roster.load(), 110.0)
        self.assertEqual(mail.pending_mails('app-ios'), [])
        self.assertIn('删不掉', log.read_text(encoding='utf-8'))
        for f in (paths.mail_dir('app-ios') / 'doing').glob('*.json'):
            f.unlink()
        # 4. Claude 的送信节拍取信时：agy 专用残信挪进 done/ 并记一行，不送给 Claude
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Claude'))
        mail.enqueue('app-ios', '巡查', kind='patrol', now=100.0)
        with mock.patch.object(call, 'restart_idle', return_value=('woke', '')) as ri:
            mail.deliver_tick(now=200.0)
        self.assertEqual(ri.call_count, 0)
        self.assertEqual(len(list((paths.mail_dir('app-ios') / 'done').glob('*.json'))), 1)
        self.assertIn('不送 Claude', log.read_text(encoding='utf-8'))
