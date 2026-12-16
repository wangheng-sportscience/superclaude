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
        self.assertIn('agy', notice)

        # 接替期间 Claude 额度恢复 → 底部提示换回 Claude
        roster.update(lambda d: d.update(engine='Agy'))
        tui.refresh(st)
        paths.usage_file().write_text(json.dumps({'rate_limits': {
            'five_hour': {'used_percentage': 5, 'resets_at': now + 25000},
            'seven_day': {'used_percentage': 40, 'resets_at': now + 86400},
        }}), encoding='utf-8')
        org.observe(now + 8000, {'five': (5, now + 25000), 'week': (40, now + 86400), 'age': 1, 'mtime': now + 8000})
        notice_back = tui.bottom_notice(st, now=now + 8000)
        self.assertIn('Claude', notice_back)
