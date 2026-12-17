"""第二期单测：agy 当员工与 leader（信箱 tell、轮转 agy-run、对话位 agy-open、AGENTS.md 记忆继承、对齐、派活、换班、状态与自检）。"""
import json
import os
import subprocess
import sys
import time

from company import call, handoff, pane, paths, posts, resume, roster, selfcheck, status
from tests.helpers import REPO, Case

BIN = str(REPO / 'bin' / 'superclaude')
AGY_SID_1 = '5b140000-1111-4222-8333-000000000001'
AGY_SID_2 = '5b140000-1111-4222-8333-000000000002'


class TestPhase2Agy(Case):
    def setUp(self):
        super().setUp()
        call.RETRY_GAP = 0
        self.mem = self.tmp / 'memory'
        self.mem.mkdir(parents=True, exist_ok=True)
        (self.mem / 'MEMORY.md').write_text('# 核心记忆\n- 偏好简洁大白话\n', encoding='utf-8')
        self.addCleanup(self._restore, {
            'COMPANY_MEMORY': os.environ.get('COMPANY_MEMORY'),
            'CLAUDE_CODE_SESSION_ID': os.environ.get('CLAUDE_CODE_SESSION_ID'),
            'ANTIGRAVITY_CONVERSATION_ID': os.environ.get('ANTIGRAVITY_CONVERSATION_ID'),
        })
        os.environ['COMPANY_MEMORY'] = str(self.mem)
        self.fake('agents.json', '[]')
        paths.usage_file().write_text('{}', encoding='utf-8')
        roster.load()

    def test_roster_target_engine_and_add_staff_and_caller_sid(self):
        doc = roster.load()
        app = roster.by_id(doc, 'app')
        zong = roster.by_id(doc, 'zongkong')
        grok = roster.by_id(doc, 'grok')
        self.assertEqual(roster.target_engine(doc, app), 'Claude')
        self.assertEqual(roster.target_engine(doc, grok), 'Grok')

        def set_dept_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.add_staff(d, 'App 开发部', '新员工')

        doc = roster.update(set_dept_agy)
        self.assertEqual(roster.target_engine(doc, roster.by_id(doc, 'app')), 'Agy')
        self.assertEqual(roster.target_engine(doc, zong), 'Claude')
        self.assertEqual(roster.find(doc, 'App 开发部', '新员工')['engine'], 'Agy')

        doc = roster.update(lambda d: (d.update(engine='Agy'), roster.by_id(d, 'zongkong').update(engine_pin='Claude')))
        self.assertEqual(roster.target_engine(doc, roster.by_id(doc, 'zongkong')), 'Claude')   # 单人钉死优先于顶层
        doc = roster.update(lambda d: roster.by_id(d, 'zongkong').pop('engine_pin'))
        self.assertEqual(roster.target_engine(doc, zong), 'Agy')

        bad = json.loads(json.dumps(doc))
        bad['engine'] = 'Kimi'
        with self.assertRaises(roster.RosterError):
            roster.validate(bad)

        os.environ.pop('CLAUDE_CODE_SESSION_ID', None)
        os.environ['ANTIGRAVITY_CONVERSATION_ID'] = AGY_SID_1
        self.assertEqual(roster.caller_sid(), AGY_SID_1)
        self.assertTrue(roster.caller_is_agy())

    def test_tell_mailbox_and_self_delay_guard(self):
        from company import mail
        os.environ['ANTIGRAVITY_CONVERSATION_ID'] = AGY_SID_1
        roster.update(lambda d: roster.by_id(d, 'app').update(engine='Agy', sid=AGY_SID_1))
        # 给自己发信不带 --in 或小于 5 分钟被拒
        rc, msg = mail.tell('app', '过会儿再看', delay_min=0)
        self.assertEqual(rc, 2)
        self.assertIn('5 分钟', msg)
        rc, msg = mail.tell('app', '过会儿再看', delay_min=3)
        self.assertEqual(rc, 2)
        # 给自己带 --in 5 通过
        rc, msg = mail.tell('app', '五分钟后检查测试', delay_min=5, now=1000.0)
        self.assertEqual(rc, 0, msg)
        items = mail.pending_mails('app')
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0][1]['due'], 1300.0)
        self.assertIn('App 开发部 · leader', items[0][1]['from'])
        # 给同事发信立即可到期，CLI 入口也通
        r = subprocess.run([sys.executable, BIN, 'tell', 'food', '请核对数据表'], capture_output=True, text=True, env=os.environ)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(mail.pending_mails('food')), 1)

    def test_agents_md_includes_agy_card_and_memory_and_splits_over_24kb(self):
        from company import agyrun
        doc = roster.update(lambda d: roster.by_id(d, 'app').update(engine='Agy', sid=AGY_SID_1))
        p = roster.by_id(doc, 'app')
        md = agyrun.write_agents_md(doc, p)
        text = md.read_text(encoding='utf-8')
        self.assertIn('App 开发部 · leader', text)
        self.assertIn('superclaude tell', text)
        self.assertIn('--in', text)
        self.assertNotIn('PushNotification', text)
        self.assertIn('核心记忆', text)
        self.assertIn(str(self.mem), text)

        # 超 24 KB 记忆按字节在行边界自动拆到 .agents/rules/memory-1.md 等
        (self.mem / 'MEMORY.md').write_text('# 超大记忆\n' + ('记忆条目内容\n' * 1500), encoding='utf-8')
        md = agyrun.write_agents_md(doc, p)
        self.assertLess(len(md.read_bytes()), 24000)
        split_file = paths.agy_home('app') / '.agents' / 'rules' / 'memory-1.md'
        self.assertTrue(split_file.exists())
        self.assertLess(len(split_file.read_bytes()), 24000)
        self.assertIn('超大记忆', split_file.read_text(encoding='utf-8'))

    def test_agy_run_captures_sid_handles_denied_followup_quota_and_pause(self):
        from company import agyrun, mail

        def setup_app(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            p = roster.by_id(d, 'app')
            p.update(engine='Agy', model='gemini-4-neon-xhigh')
            p.pop('sid', None)

        roster.update(setup_app)

        # 1. 首轮无 sid：从 stream-json init 捕获 sid，写 turns.log，信进 done/
        mail.enqueue('app', '第一封信：报到', sender='老板', now=100.0)
        stream_ok = '\n'.join([
            json.dumps({'event': 'init', 'conversation_id': AGY_SID_1}),
            json.dumps({'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'state': 'DONE', 'text_delta': '收到，已开工。'}}),
            json.dumps({'event': 'result', 'result': {
                'conversation_id': AGY_SID_1, 'status': 'SUCCESS', 'response': '收到，已开工。\n', 'denied_actions': [],
            }}),
        ]) + '\n'
        self.fake('agy_stream', stream_ok)
        self.assertEqual(agyrun.run_loop('app', now=105.0), 0)
        self.assertEqual(roster.by_id(roster.load(), 'app')['sid'], AGY_SID_1)
        self.assertEqual(len(list((paths.mail_dir('app') / 'done').glob('*.json'))), 1)
        self.assertIn('收到，已开工', (paths.agy_state_dir('app') / 'turns.log').read_text(encoding='utf-8'))

        # 2. 被权限拦断（denied_actions 非空，哪怕 response 非空）：原信进 done/，自动补一封信；补信再被拦不再补第二次且连续失败停下
        mail.enqueue('app', '第二封信：跑外部动作', sender='老板', now=200.0)
        stream_denied = '\n'.join([
            json.dumps({'event': 'init', 'conversation_id': AGY_SID_1}),
            json.dumps({'event': 'result', 'result': {
                'conversation_id': AGY_SID_1, 'status': 'SUCCESS', 'response': '准备执行…',
                'denied_actions': [{'action': 'command', 'display_name': 'Bash'}],
            }}),
        ]) + '\n'
        self.fake('agy_stream', stream_denied)
        agyrun.run_loop('app', now=205.0)
        st = agyrun.read_state('app')
        self.assertEqual(st['failures'], 2)
        self.assertTrue(st['paused'])
        self.assertEqual(mail.pending_mails('app'), [])   # 补信跑完再被拦后不再补第二次
        snap = status.snapshot(max_age=0)
        cat, label = status.of(roster.by_id(roster.load(), 'app'), snap, None)
        self.assertEqual(cat, 'hot')
        self.assertIn('连续失败', label)

        # 重连解除连续失败暂停
        r = subprocess.run([sys.executable, BIN, '重连', 'app'], capture_output=True, text=True, env=os.environ)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertFalse(agyrun.read_state('app').get('paused'))

        # 3. 额度用完到 100% 时失败：信放回信箱、到期时间改为重置时刻、不算失败次数
        reset_iso = '2099-12-20T10:00:00Z'
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        paths.agy_usage_file().write_text(json.dumps({
            'fetched_at': 300.0,
            'usage': {'gemini': {'five_hour': {'percent': 100, 'reset': reset_iso}}, '3p': {}},
        }), encoding='utf-8')
        self.fake('agy_stream', json.dumps({'event': 'result', 'result': {'status': 'ERROR', 'response': '', 'error': 'quota exhausted'}}) + '\n')
        mail.enqueue('app', '第三封信：等额度重置', sender='老板', now=300.0)
        agyrun.run_loop('app', now=305.0)
        queued = mail.pending_mails('app')
        self.assertEqual(len(queued), 1)
        self.assertGreater(queued[0][1]['due'], 1e9)
        self.assertEqual(agyrun.read_state('app')['failures'], 0)

    def test_align_call_handoff_prev_tail_pane_tail_and_selfcheck(self):
        from company import agyrun, mail
        # 造一份旧 Claude 对话记录（含用户/助手正文和大块工具输出）
        old_sid = roster.by_id(roster.load(), 'app-3d')['sid']
        tdir = paths.projects_dir() / '-Users-x'
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / (old_sid + '.jsonl')).write_text('\n'.join([
            json.dumps({'type': 'user', 'timestamp': '2026-12-16T06:00:00Z', 'message': {'content': '把模型减面'}}),
            json.dumps({'type': 'assistant', 'timestamp': '2026-12-16T06:01:00Z', 'message': {'model': 'sonnet', 'content': [
                {'type': 'tool_use', 'name': 'Bash', 'input': {'command': 'x' * 5000}},
                {'type': 'text', 'text': '已完成减面到 2 万面，下一步导出 USDZ。'},
            ]}}),
        ]) + '\n', encoding='utf-8')

        # 部门标为 Agy，leader 派活给 美术 → 自动对齐到 Agy、生成 prev-tail.md、写进信箱返回 0
        def mark_app_agy(d):
            next(x for x in d['depts'] if x['name'] == 'App 开发部')['engine'] = 'Agy'
            roster.by_id(d, 'app').update(engine='Agy', sid=AGY_SID_2)

        roster.update(mark_app_agy)
        os.environ.pop('CLAUDE_CODE_SESSION_ID', None)
        os.environ['ANTIGRAVITY_CONVERSATION_ID'] = AGY_SID_2
        code, msg = call.call('美术', '导出 USDZ。验收：ls out.usdz')
        self.assertEqual(code, 0, msg)
        p3d = roster.by_id(roster.load(), 'app-3d')
        self.assertEqual(p3d['engine'], 'Agy')
        self.assertIn(old_sid, p3d.get('old_sids', []))
        tail_md = (paths.agy_state_dir('app-3d') / 'prev-tail.md').read_text(encoding='utf-8')
        self.assertIn('把模型减面', tail_md)
        self.assertIn('已完成减面到 2 万面', tail_md)
        self.assertNotIn('x' * 1000, tail_md)   # 跳过大段工具原始输出
        mails = mail.pending_mails('app-3d')
        self.assertEqual([m['kind'] for _, m in mails], ['handover', 'mail'])   # 派的活单独一封，不合进交接信
        self.assertIn('prev-tail.md', mails[0][1]['text'])
        self.assertIn('superclaude tell app', mails[1][1]['text'])
        self.assertIn('ls out.usdz', mails[1][1]['text'])

        # Agy 调用者 call 一个开在窗口里的 Claude 同事：不返 3，直接替它投进对方信箱返 0
        food_sid = roster.by_id(roster.load(), 'food')['sid']
        self.fake('agents.json', json.dumps([{'kind': 'interactive', 'status': 'idle', 'sessionId': food_sid, 'name': '数据组', 'pid': 202}]))
        code, msg = call.call('数据专项组/leader', '同步营养标签。验收：检查字段')
        self.assertEqual(code, 0, msg)
        self.assertEqual(len(mail.pending_mails('food')), 1)

        # resume.pending 不拉起该在 Agy 上的人
        (tdir / (old_sid + '.jsonl')).write_text(json.dumps({
            'type': 'assistant', 'isApiErrorMessage': True, 'error': 'rate_limit', 'uuid': 'lim1',
            'timestamp': '2026-12-16T07:00:00Z',
            'message': {'content': [{'type': 'text', 'text': "You've hit your 5-hour limit · resets 3pm (Asia/Shanghai)"}]},
        }) + '\n', encoding='utf-8')
        roster.update(lambda d: roster.by_id(d, 'app-3d').update(sid=old_sid))
        self.assertEqual(resume.pending(roster.load(), {'since': 0, 'failed': {}, 'done': {}}, False, now=1797408000.0), [])

        # handoff --force 跳过岗位文件新鲜度检查
        fpost = paths.post_file('app')
        fpost.parent.mkdir(parents=True, exist_ok=True)
        fpost.write_text('## 现状\n旧的\n', encoding='utf-8')
        code, msg = handoff.run('app', force=False)
        self.assertEqual(code, 1)
        code, msg = handoff.run('app', force=True)
        self.assertEqual(code, 0, msg)

        # 对话位 plan：Agy 岗位闲时返回 agy-open --wait
        app_p = roster.by_id(roster.load(), 'app')
        lines, argv, up = pane.plan(app_p, status.snapshot(max_age=0), None)
        self.assertFalse(up)
        self.assertEqual(argv[-3:], ['agy-open', 'app', '--wait'])

        # superclaude tail 读取 turns.log
        (paths.agy_state_dir('app') / 'turns.log').parent.mkdir(parents=True, exist_ok=True)
        (paths.agy_state_dir('app') / 'turns.log').write_text('第1轮：核对完毕\n', encoding='utf-8')
        rt = subprocess.run([sys.executable, BIN, 'tail', 'app'], capture_output=True, text=True, env=os.environ)
        self.assertEqual(rt.returncode, 0)
        self.assertIn('第1轮：核对完毕', rt.stdout)

        # selfcheck 在顶层 engine=Agy 且 remote-control 未开时不作为失败问题占底栏，只放进 hints()
        roster.update(lambda d: d.update(engine='Agy'))
        self.fake('agy_rc_status', 'not running\n')
        self.assertEqual(selfcheck.run(), [])
        self.assertTrue(any('agy remote-control start' in x for x in selfcheck.hints()))

    def test_1_4_open_interactive_handles_roster_load_error_after_align(self):
        from unittest import mock
        from company import agyrun
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))
        first_doc = roster.load()
        calls = [first_doc]

        def flaky_load():
            if calls:
                return calls.pop(0)
            raise roster.RosterError('花名册：文件不是合法 JSON')

        with mock.patch.object(agyrun, 'align_person', return_value=('aligned', '已切到 Agy')), \
                mock.patch.object(roster, 'load', side_effect=flaky_load):
            rc = agyrun.open_interactive('app')
        self.assertEqual(rc, agyrun.OPEN_REFUSED)
        self.assertIn('不是合法 JSON', agyrun.read_state('app').get('open_note', ''))

    def test_1_1_open_interactive_grace_deadline_uses_monotonic(self):
        import errno
        from unittest import mock
        from company import agyrun, ext
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=AGY_SID_1),
        ))
        wall_times = iter([5000.0, 4000.0, 4001.0, 4002.0, 4003.0, 4004.0, 4005.0])
        mono_times = iter([100.0, 105.0, 121.0, 122.0])
        sleeps = []
        real_flock = agyrun.fcntl.flock
        first_lock = [True]

        def fake_flock(fd, op):
            if first_lock[0] and (op & agyrun.fcntl.LOCK_NB):
                first_lock[0] = False
                raise OSError(errno.EAGAIN, 'Resource temporarily unavailable')
            return real_flock(fd, op)

        def fake_sleep(sec):
            sleeps.append(sec)
            if len(sleeps) > 3:
                raise AssertionError('陷入时钟回拨死循环')

        with mock.patch.object(agyrun.fcntl, 'flock', side_effect=fake_flock), \
                mock.patch.object(agyrun, '_wait_for_run_lock'), \
                mock.patch.object(ext, 'agy_active_conversations', return_value={AGY_SID_1.lower()}), \
                mock.patch.object(agyrun.time, 'time', side_effect=lambda: next(wall_times, 4005.0)), \
                mock.patch.object(agyrun.time, 'monotonic', side_effect=lambda: next(mono_times, 130.0)), \
                mock.patch.object(agyrun.time, 'sleep', side_effect=fake_sleep), \
                mock.patch('builtins.print'):
            rc = agyrun.open_interactive('app', wait=True)
        self.assertEqual(rc, agyrun.OPEN_REFUSED)
        self.assertEqual(len(sleeps), 1)

    def test_4_13_reconnect_unpaused_agy_says_cleared_state_not_unpaused(self):
        import contextlib
        import importlib.machinery
        import importlib.util
        import io
        from unittest import mock
        from company import agyrun
        loader = importlib.machinery.SourceFileLoader('sc_4_13', BIN)
        sc = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(sc)

        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=AGY_SID_1),
        ))
        agyrun.update_state('app', paused=False, failures=0, last_state='ok', last_error='')
        buf = io.StringIO()
        with mock.patch.object(sc.mail, 'maybe_start'), contextlib.redirect_stdout(buf):
            self.assertEqual(sc.reconnect_cmd(['app']), 0)
        out = buf.getvalue()
        self.assertIn('已清状态并触发轮转', out)
        self.assertNotIn('已解除', out)

        agyrun.update_state('app', paused=True, failures=2, last_state='quota', last_error='额度')
        buf2 = io.StringIO()
        with mock.patch.object(sc.mail, 'maybe_start'), contextlib.redirect_stdout(buf2):
            self.assertEqual(sc.reconnect_cmd(['app']), 0)
        out2 = buf2.getvalue()
        self.assertIn('额度', out2)
        self.assertIn('暂停', out2)


