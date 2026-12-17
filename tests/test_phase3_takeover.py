"""第三期单测：superclaude 接替 agy|claude 一键切换、四项预检、--only/--all/--dry-run、幂等与任务栏底部接替/换回提示。"""
import json
import os
import subprocess
import sys
import time

from company import mail, org, paths, roster, tui
from tests.helpers import REPO, Case

BIN = str(REPO / 'bin' / 'superclaude')


class TestPhase3Takeover(Case):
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
        self.touch_taskbar()

    def touch_taskbar(self, ago=5):
        hb = paths.cache_dir() / 'tui-heartbeat'
        hb.parent.mkdir(parents=True, exist_ok=True)
        hb.touch(exist_ok=True)
        now = time.time() - ago
        os.utime(str(hb), (now, now))

    def test_preflight_blocks_when_taskbar_closed_not_logged_in_or_quota_full(self):
        from company import takeover
        # 1. 任务栏超过两分钟没刷新 → 拦住不动
        self.touch_taskbar(ago=200)
        rc, out = takeover.run(['agy'])
        self.assertEqual(rc, 1)
        self.assertIn('任务栏', out)
        self.assertNotEqual(roster.load().get('engine'), 'Agy')

        # 2. agy 未登录 → 拦住不动
        self.touch_taskbar(ago=2)
        self.fake('agy_login_rc', '1')
        rc, out = takeover.run(['agy'])
        self.assertEqual(rc, 1)
        self.assertIn('登录', out)
        self.unfake('agy_login_rc')

        # 3. 所用模型桶额度已满 100% → 拦住不动
        paths.agy_usage_file().write_text(json.dumps({
            'fetched_at': time.time(),
            'usage': {'gemini': {'five_hour': {'percent': 100, 'reset': '2099-12-31T00:00:00Z'}}, '3p': {}},
        }), encoding='utf-8')
        rc, out = takeover.run(['agy'])
        self.assertEqual(rc, 1)
        self.assertIn('额度', out)

    def test_only_dept_dry_run_busy_skip_all_flag_and_idempotent_switchback(self):
        from company import takeover
        app_sid = roster.by_id(roster.load(), 'app')['sid']
        ios_sid = roster.by_id(roster.load(), 'app-ios')['sid']
        food_sid = roster.by_id(roster.load(), 'food')['sid']
        # app 挂着后台任务（state=working, status=idle），food 正在忙（status=busy），app-ios 空闲后台会话
        self.fake('agents.json', json.dumps([
            {'kind': 'background', 'id': 'jobapp01', 'state': 'working', 'status': 'idle', 'sessionId': app_sid, 'pid': 301},
            {'kind': 'background', 'id': 'jobios01', 'state': 'done', 'status': 'idle', 'sessionId': ios_sid, 'pid': 302},
            {'kind': 'background', 'id': 'jobfood1', 'state': 'working', 'status': 'busy', 'sessionId': food_sid, 'pid': 303},
        ]))

        # --dry-run 不改花名册
        rc, out = takeover.run(['agy', '--only', 'App 开发部', '--dry-run'])
        self.assertEqual(rc, 0, out)
        self.assertNotIn('engine', next(d for d in roster.load()['depts'] if d['name'] == 'App 开发部'))

        # --only App 开发部（不带 --all）：部门标 Agy，闲员工后台被停但花名册不动，app 因挂后台任务暂不换，zongkong 不动
        rc, out = takeover.run(['agy', '--only', 'App 开发部'])
        self.assertEqual(rc, 0, out)
        doc = roster.load()
        self.assertIsNone(doc.get('engine'))
        self.assertEqual(roster.by_id(doc, 'zongkong')['engine'], 'Claude')
        self.assertEqual(roster.by_id(doc, 'app')['engine'], 'Claude')
        self.assertIn('这次没换的人', out)
        self.assertIn('stop', [c[0] for c in self.calls() if c])   # 闲员工 app-ios 的后台 Claude 会话被停
        self.assertEqual(roster.by_id(doc, 'app-ios')['engine'], 'Claude')   # 员工花名册等被 call 时再对齐

        # 加 --all：挂着后台任务的 app 也被停掉换过去，正在真忙（busy）的 food 绝不强杀
        rc, out = takeover.run(['agy', '--all'])
        self.assertEqual(rc, 0, out)
        doc = roster.load()
        self.assertEqual(doc.get('engine'), 'Agy')
        self.assertTrue(all('engine' not in d for d in doc['depts']))   # 整体接替清掉各部门单独的 engine
        self.assertEqual(roster.by_id(doc, 'zongkong')['engine'], 'Agy')
        self.assertEqual(roster.by_id(doc, 'app')['engine'], 'Agy')
        self.assertEqual(roster.by_id(doc, 'food')['engine'], 'Claude')   # 正在忙的不强杀
        self.assertIn('food', out)
        # leader 交接信里附上了本部门未收工员工
        app_mails = mail.pending_mails('app')
        self.assertTrue(any('iOS' in m['text'] for _, m in app_mails), app_mails)

        # food 闲下来后重敲一次（幂等）→ 全部换完
        self.fake('agents.json', '[]')
        r = subprocess.run([sys.executable, BIN, '接替', 'agy'], capture_output=True, text=True, env=os.environ)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertTrue(r.stdout.strip().splitlines()[-1].startswith('全部换完'), r.stdout)
        self.assertEqual(roster.by_id(roster.load(), 'food')['engine'], 'Agy')

        # 一键换回 claude
        r2 = subprocess.run([sys.executable, BIN, '接替', 'claude'], capture_output=True, text=True, env=os.environ)
        self.assertEqual(r2.returncode, 0, r2.stdout)
        doc_back = roster.load()
        self.assertEqual(doc_back.get('engine'), 'Claude')
        self.assertEqual(roster.by_id(doc_back, 'zongkong')['engine'], 'Claude')
        self.assertEqual(roster.by_id(doc_back, 'app')['engine'], 'Claude')

    def test_taskbar_bottom_takeover_and_switchback_notices(self):
        now = time.time()
        paths.claude_config().write_text(json.dumps({'oauthAccount': {
            'organizationUuid': 'org-1', 'organizationName': '主力组织', 'organizationType': 'claude_max',
        }}), encoding='utf-8')
        # Claude 5h 98%，离重置还有 2 小时（> 90 分钟），agy 有额度 → 底部提示接替
        paths.usage_file().write_text(json.dumps({'rate_limits': {
            'five_hour': {'used_percentage': 98, 'resets_at': now + 7200},
            'seven_day': {'used_percentage': 40, 'resets_at': now + 86400},
        }}), encoding='utf-8')
        paths.agy_usage_file().write_text(json.dumps({
            'fetched_at': now,
            'usage': {'gemini': {'five_hour': {'percent': 10, 'reset': '2099-12-31T00:00:00Z'}}, '3p': {}},
        }), encoding='utf-8')
        org.observe(now, {'five': (98, now + 7200), 'week': (40, now + 86400), 'age': 1, 'mtime': now})
        st = tui.State(me='zongkong', size=(36, 40))
        tui.refresh(st)
        notice = tui.bottom_notice(st, now=now)
        self.assertIn('Agy', notice)

        # 接替期间 Claude 额度恢复 → 不再出「Claude 已恢复」提示
        roster.update(lambda d: d.update(engine='Agy'))
        tui.refresh(st)
        paths.usage_file().write_text(json.dumps({'rate_limits': {
            'five_hour': {'used_percentage': 5, 'resets_at': now + 25000},
            'seven_day': {'used_percentage': 40, 'resets_at': now + 86400},
        }}), encoding='utf-8')
        org.observe(now + 8000, {'five': (5, now + 25000), 'week': (40, now + 86400), 'age': 1, 'mtime': now + 8000})
        notice_back = tui.bottom_notice(st, now=now + 8000)
        self.assertEqual(notice_back, '')

    def test_4_2_pinned_person_excluded_from_plan_not_switched_and_pause_clear(self):
        from company import agyrun, takeover
        self.fake_home()
        roster.update(lambda d: roster.by_id(d, 'zongkong').update(engine_pin='Claude'))

        rc_dry, out_dry = takeover.run(['agy', '--dry-run'])
        self.assertEqual(rc_dry, 0, out_dry)
        self.assertNotIn('zongkong', out_dry)
        self.assertTrue(out_dry.strip().splitlines()[-1].startswith('全部换完'), out_dry)

        rc, out = takeover.run(['agy'])
        self.assertEqual(rc, 0, out)
        self.assertNotIn('zongkong', out)
        self.assertNotIn('这次没换的人', out)
        self.assertTrue(out.strip().splitlines()[-1].startswith('全部换完'), out)
        self.assertEqual(roster.by_id(roster.load(), 'zongkong')['engine'], 'Claude')
        self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Agy')

        # 钉在 Agy 的人在接替 claude 时不进计划、不进 not_switched，且不误清其暂停状态
        roster.update(lambda d: (
            roster.by_id(d, 'zongkong').pop('engine_pin', None),
            roster.by_id(d, 'app').update(engine_pin='Agy'),
        ))
        agyrun.update_state('app', paused=True, failures=2, last_state='paused', last_error='连续失败')
        rc_back, out_back = takeover.run(['claude'])
        self.assertEqual(rc_back, 0, out_back)
        self.assertNotIn('（app）', out_back)
        self.assertNotIn('这次没换的人', out_back)
        self.assertEqual(roster.by_id(roster.load(), 'app')['engine'], 'Agy')
        self.assertTrue(agyrun.read_state('app').get('paused'))

    def test_4_3_pinned_claude_staff_idle_bg_not_stopped_on_takeover_agy(self):
        from company import takeover
        ios_sid = roster.by_id(roster.load(), 'app-ios')['sid']
        d3_sid = roster.by_id(roster.load(), 'app-3d')['sid']
        roster.update(lambda d: roster.by_id(d, 'app-ios').update(engine_pin='Claude'))
        self.fake('agents.json', json.dumps([
            {'kind': 'background', 'id': 'jobios01', 'state': 'done', 'status': 'idle', 'sessionId': ios_sid, 'pid': 302},
            {'kind': 'background', 'id': 'job3d001', 'state': 'done', 'status': 'idle', 'sessionId': d3_sid, 'pid': 303},
        ]))

        rc_dry, out_dry = takeover.run(['agy', '--only', 'App 开发部', '--dry-run'])
        self.assertEqual(rc_dry, 0, out_dry)
        self.assertIn('演练将停闲置员工旧 Claude 后台会话：app-3d', out_dry)
        self.assertNotIn('app-ios', out_dry)

        rc, out = takeover.run(['agy', '--only', 'App 开发部', '--all'])
        self.assertEqual(rc, 0, out)
        stopped_jobs = [c[1] for c in self.calls() if len(c) >= 2 and c[0] == 'stop']
        self.assertEqual(stopped_jobs, ['job3d001'])
        self.assertNotIn('app-ios', out)

        # 钉住 _plan_idle_claude_staff 与 _stop_idle_claude_staff 共用同一个 _idle_claude_bg 判定且结果一致
        doc_plan = roster.load()
        staffs_app = [p for p in roster.people(doc_plan) if p.get('role') == 'staff' and p.get('dept') == 'App 开发部']
        rows_check = [
            {'kind': 'background', 'id': 'jobios02', 'state': 'done', 'status': 'idle', 'sessionId': ios_sid, 'pid': 402},
            {'kind': 'background', 'id': 'job3d002', 'state': 'done', 'status': 'idle', 'sessionId': d3_sid, 'pid': 403},
        ]
        self.fake('agents.json', json.dumps(rows_check))
        self.assertEqual(
            takeover._plan_idle_claude_staff(staffs_app, rows_check, doc_plan),
            takeover._stop_idle_claude_staff(staffs_app, rows_check, force_bg=True, doc=doc_plan),
        )
        seen_docs = []

        def fake_pred(s, rows_arg, doc_arg):
            seen_docs.append(doc_arg)
            return {'id': 'jobios02', 'name': 'ios'} if s and s.get('id') == 'app-ios' else None

        from unittest import mock
        with mock.patch.object(takeover, '_idle_claude_bg', side_effect=fake_pred):
            planned_ids = takeover._plan_idle_claude_staff(staffs_app, rows_check, doc_plan)
            stopped_ids = takeover._stop_idle_claude_staff(staffs_app, rows_check, force_bg=True, doc=doc_plan)
        self.assertEqual(planned_ids, ['app-ios'])
        self.assertEqual(stopped_ids, ['app-ios'])
        self.assertTrue(all(isinstance(d, dict) for d in seen_docs))

    def test_4_9_taskbar_alive_rejects_future_heartbeat(self):
        from company import takeover
        hb = paths.cache_dir() / 'tui-heartbeat'
        hb.parent.mkdir(parents=True, exist_ok=True)
        hb.touch(exist_ok=True)
        os.utime(str(hb), (2000.0, 2000.0))
        self.assertFalse(takeover.taskbar_alive(now=1000.0))
        self.assertTrue(takeover.taskbar_alive(now=2000.0))

    def test_4_22_dry_run_and_execute_both_defer_attached_claude_session(self):
        from company import takeover
        app_sid = roster.by_id(roster.load(), 'app')['sid']
        self.fake('agents.json', json.dumps([
            {'kind': 'background', 'id': 'jobapp01', 'state': 'done', 'status': 'idle', 'sessionId': app_sid, 'pid': 301},
        ]))
        self.fake('ps.txt', 'claude attach jobapp01\n')

        rc_dry, out_dry = takeover.run(['agy', '--only', 'App 开发部', '--dry-run'])
        self.assertEqual(rc_dry, 0, out_dry)
        self.assertIn('暂不换 — 有人接着', out_dry)
        self.assertIn('这次没换的人：App 开发部 · leader（app：有人接着）', out_dry)

        rc_run, out_run = takeover.run(['agy', '--only', 'App 开发部'])
        self.assertEqual(rc_run, 0, out_run)
        self.assertIn('暂不换 — 有人接着', out_run)
        self.assertIn('这次没换的人：App 开发部 · leader（app：有人接着）', out_run)

    def test_a2_8_pinned_person_reported_in_last_line_and_taskbar_notice(self):
        from company import takeover, tui
        self.fake_home()
        roster.update(lambda d: roster.by_id(d, 'zongkong').update(engine_pin='Claude'))

        rc_dry, out_dry = takeover.run(['agy', '--dry-run'])
        self.assertEqual(rc_dry, 0, out_dry)
        last_dry = out_dry.strip().splitlines()[-1]
        self.assertNotEqual(last_dry, '全部换完')
        self.assertIn('钉住没动：总裁办公室（Claude）', last_dry)

        st = tui.State(me='zongkong')
        tui.refresh(st)
        rc, out = takeover.run(['agy', '--notify-tui'])
        self.assertEqual(rc, 0, out)
        last_line = out.strip().splitlines()[-1]
        self.assertNotEqual(last_line, '全部换完')
        self.assertIn('钉住没动：总裁办公室（Claude）', last_line)

        res = takeover.read_result() or {}
        self.assertIn('钉住没动：总裁办公室（Claude）', res.get('summary', ''))
        tui.refresh(st)
        self.assertIn('钉住没动：总裁办公室（Claude）', st.notice)

    def test_a2_12_plan_person_and_idle_claude_bg_require_doc(self):
        from company import takeover
        doc = roster.load()
        p_app = roster.by_id(doc, 'app')
        s_3d = roster.by_id(doc, 'app-3d')
        with self.assertRaises(TypeError):
            takeover._plan_person(p_app, 'Agy', [], False)
        with self.assertRaises(TypeError):
            takeover._idle_claude_bg(s_3d, [])
        self.assertEqual(takeover._plan_person(p_app, 'Claude', [], False, doc)[0], 'already')
        self.assertIsNone(takeover._idle_claude_bg(s_3d, [], doc))
