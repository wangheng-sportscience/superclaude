import contextlib
import importlib.machinery
import importlib.util
import io
import runpy
import sys
import json
from unittest import mock

from company import card, paths, roster
from tests.helpers import Case

SID_IOS = 'fef073ee-474b-5605-9d56-a3951a6df728'
SID_APP = '2b494d3a-ecb8-56a2-b310-fc6cd3f96c66'
SID_OLD = 'aaaaaaaa-1111-4222-8333-444444444444'
SID_ARCH = 'bbbbbbbb-1111-4222-8333-444444444444'
ASSIST = '叫外包用 `superclaude assist <agy|grok|deepseek> %s <任务单文件> --dir <目录>`，放后台跑：agy 写初稿，Grok、DeepSeek 审查；规矩自动带上，别再自己拼。写和审不同家；交回来的活逐行核过再用。'


class TestCard(Case):
    def setUp(self):
        super().setUp()
        roster.load()   # 种子
        roster.update(lambda d: d['people'][2].update(old_sids=[SID_OLD]))   # app-ios 换过班
        self.doc = roster.load()

    def hook(self, raw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = card.hook_main(raw)
        return code, out.getvalue()

    def test_staff_card_has_identity_and_leader_find(self):
        t = card.text_for(self.doc, SID_IOS)
        self.assertIn('App 开发部 · iOS', t); self.assertIn('（员工）', t)
        self.assertIn(str(paths.post_file('app-ios')), t); self.assertIn('superclaude find app', t)

    def test_c11_claude_staff_card_uses_tell_when_leader_is_on_agy(self):
        def to_agy(d):
            roster.by_id(d, 'app')['engine'] = 'Agy'
            roster.set_agy_sid(d, 'app', '5b140000-1111-4222-8333-000000000011')
        roster.update(to_agy)
        doc = roster.load()
        with mock.patch.dict('os.environ', COMPANY_DATA='/Users/username/agent-company-data'):
            t = card.text_for(doc, SID_IOS)
        self.assertIn('superclaude tell app "<状态、一句结论、汇报路径>"', t)
        self.assertNotIn('superclaude find app', t)
        self.assertLessEqual(len(t), 700)

    def test_staff_without_leader_has_no_find(self):
        roster.update(lambda d: d['people'].remove(roster.by_id(d, 'app')))
        t = card.text_for(roster.load(), SID_IOS)
        self.assertNotIn('superclaude find', t); self.assertIn('先问leader', t)

    def test_staff_follows_dispatch_report_target_first(self):
        # 老板 11-26 定 A：派活时说了向谁汇报就照那个，没说才找本部门 leader（不抄送）
        t = card.text_for(self.doc, SID_IOS)
        self.assertIn('派活时说了向谁汇报，就照那个办；没说就向「App 开发部 · leader」汇报', t)
        self.assertNotIn('抄', t)
        roster.update(lambda d: d['people'].remove(roster.by_id(d, 'app')))
        self.assertIn('派活时说了向谁汇报，就照那个办', card.text_for(roster.load(), SID_IOS))

    def test_leader_card_has_call_and_handoff(self):
        t = card.text_for(self.doc, SID_APP)
        self.assertIn('（leader）', t); self.assertIn('superclaude call', t); self.assertIn('superclaude handoff', t)
        self.assertNotIn('superclaude find', t)

    def test_leader_card_warns_exit_code_3_is_not_sent(self):
        # 12-13 00:2x App leader 把 `superclaude call … | tail` 的退出码 3 吞了，以为派出去了，老板要睡了才发现 UI 没收到
        t = card.text_for(self.doc, SID_APP)
        self.assertIn('退出码 3', t); self.assertIn('没派出去', t); self.assertIn('| tail', t)

    def test_leader_card_has_acceptance_and_ask_command(self):
        # 派活带验收命令；要老板定的事改由拍板页收集，不再写汇报小节
        t = card.text_for(self.doc, SID_APP)
        self.assertIn('派活写清验收：跑哪条命令、看到什么算过', t); self.assertIn('抽查', t)
        self.assertIn('superclaude ask', t); self.assertIn('superclaude answers', t)
        self.assertIn('汇报不再写「## 要老板定」小节', t)

    def test_leader_card_tells_to_push_once(self):
        # 有人等你就推送。只有 leader 推；员工的事由 leader 上报
        t = card.text_for(self.doc, SID_APP)
        self.assertIn('PushNotification', t); self.assertIn('只调一次', t); self.assertIn('也别重发', t)
        self.assertNotIn('PushNotification', card.text_for(self.doc, SID_IOS))

    def test_console_card_is_old_role_text(self):
        t = card.text_for(self.doc, 'f728e59b-68c2-50fc-8221-f1235fa5f821')
        self.assertIn('/reports/<编号>/', t); self.assertIn('/roster.json', t); self.assertNotIn('重开任务栏', t)
        self.assertIn('编号用英文小写，不能重复；岗位文件或汇报目录已经存在的编号也不能用。', t)
        self.assertIn('superclaude archive <编号>', t); self.assertIn('superclaude handoff <编号>', t)
        self.assertIn('不算他的授权', t)
        self.assertIn('先运行 `superclaude inbox`', t); self.assertIn('`claude agents --json`', t)

    def test_console_leader_and_staff_cards_all_have_assist_instruction(self):
        for sid in ('f728e59b-68c2-50fc-8221-f1235fa5f821', SID_APP, SID_IOS):
            with self.subTest(sid):
                text = card.text_for(self.doc, sid)
                self.assertEqual(text.count(ASSIST % roster.by_sid(self.doc, sid)['id']), 1)

    def test_card_length_limits(self):
        for p in self.doc['people']:
            if p.get('sid'):
                with mock.patch.dict('os.environ', COMPANY_DATA='/Users/username/agent-company-data'):   # 真实路径长度
                    n = len(card.text_for(self.doc, p['sid']))
                self.assertLessEqual(n, {'console': 1600, 'leader': 1100}.get(p['role'], 700), p['id'])

    def test_retired_card_names_current_session(self):
        t = card.text_for(self.doc, SID_OLD)
        self.assertIn('已经换班下岗', t); self.assertIn('示例App-iOS 开发', t); self.assertNotIn('superclaude call', t)

    def test_retired_card_without_session(self):
        roster.update(lambda d: roster.by_id(d, 'app-ios').pop('session'))
        t = card.text_for(roster.load(), SID_OLD)
        self.assertNotIn('「」', t); self.assertIn('还没有新会话', t)

    def test_4_11_retired_claude_card_says_now_on_agy(self):
        def to_agy(d):
            roster.by_id(d, 'app-ios')['engine'] = 'Agy'
            roster.set_agy_sid(d, 'app-ios', '5b140000-1111-4222-8333-000000000411')
        roster.update(to_agy)
        t = card.text_for(roster.load(), SID_OLD)
        self.assertIn('现在在 agy 上', t)
        self.assertIn('superclaude tell app-ios', t)
        self.assertNotIn('还没有新会话', t)

    def test_a2_9_retired_claude_card_on_agy_replaces_tail_guidance(self):
        # Claude 岗位下岗卡保留「接新会话」
        t_claude = card.text_for(roster.load(), SID_OLD)
        self.assertIn('去任务栏点「App 开发部 · iOS」接新会话', t_claude)

        # 岗位在 Agy 上时，结尾那句一并换成打开 Agy 交互界面的正确说法，不再写「接新会话」
        roster.update(lambda d: (
            roster.by_id(d, 'app-ios').update(engine='Agy'),
            roster.set_agy_sid(d, 'app-ios', '5b140000-1111-4222-8333-00000000a209'),
        ))
        t_agy = card.text_for(roster.load(), SID_OLD)
        self.assertNotIn('接新会话', t_agy)
        self.assertIn('去任务栏点「App 开发部 · iOS」', t_agy)
        self.assertIn('Agy 交互界面', t_agy)


    def test_archived_card(self):
        doc = dict(self.doc, archived=[{'id': 'x', 'dept': 'App 开发部', 'name': '文案', 'sid': SID_ARCH, 'old_sids': [SID_OLD[:-1] + 'b']}])
        for sid in (SID_ARCH, SID_OLD[:-1] + 'b'):
            t = card.text_for(doc, sid)
            self.assertIn('已经收工归档', t); self.assertIn('App 开发部 · 文案', t)
        self.assertIn('已经换班下岗', card.text_for(doc, SID_OLD))   # 在岗人员的 old_sids 优先

    def test_starting_marker_used_only_when_fresh(self):
        card.mark_starting('App 开发部-新人', 'app-ios', now=1000)
        self.assertIn('（员工）', card.text_for(self.doc, '未知', title='App 开发部-新人', now=1120))
        self.assertIsNone(card.text_for(self.doc, '未知', title='App 开发部-新人', now=1121))
        self.assertIsNone(card.text_for(self.doc, '未知', title='别的', now=1000))
        card.mark_starting('不在册', 'nobody', now=1000)
        self.assertIsNone(card.text_for(self.doc, '未知', title='不在册', now=1000))

    def test_b19_future_starting_marker_is_not_fresh(self):
        card.mark_starting('App 开发部-新人', 'app-ios', now=2000)
        self.assertIsNone(card.text_for(self.doc, '未知', title='App 开发部-新人', now=1000))

    def test_nudge_only_over_threshold(self):
        self.assertNotIn('注意：', card.text_for(self.doc, SID_IOS, ctx=200000))
        t = card.text_for(self.doc, SID_IOS, ctx=200001)
        self.assertIn('注意：', t); self.assertIn('约 20 万', t)

    def test_unknown_sid_none(self):
        self.assertIsNone(card.text_for(self.doc, 'nope'))

    def test_hook_main_prints_json(self):
        code, out = self.hook(json.dumps({'session_id': SID_IOS, 'source': 'startup'}))
        o = json.loads(out)['hookSpecificOutput']
        self.assertEqual(code, 0); self.assertEqual(o['hookEventName'], 'SessionStart'); self.assertIn('（员工）', o['additionalContext'])

    def test_hook_silent_without_roster(self):
        paths.roster_file().unlink()
        self.assertEqual(self.hook(json.dumps({'session_id': SID_IOS})), (0, ''))
        self.assertFalse(paths.roster_file().exists())

    def test_hook_silent_on_bad_roster(self):
        paths.roster_file().write_text('{')
        self.assertEqual(self.hook(json.dumps({'session_id': SID_IOS})), (0, ''))

    def test_hook_bad_stdin_silent(self):
        for raw in ('', '{', '[]', '{"source":"startup"}', '{"session_id": 5}'):
            self.assertEqual(self.hook(raw), (0, ''), raw)

    def test_hook_passes_ctx_and_title(self):
        card.mark_starting('App 开发部-新人', 'app-ios')
        code, out = self.hook(json.dumps({'session_id': 'x', 'session_title': 'App 开发部-新人', 'context_tokens': 250000}))
        self.assertIn('约 25 万', json.loads(out)['hookSpecificOutput']['additionalContext'])


    def test_hook_closed_stdin_silent(self):
        self.assertEqual(self.hook(None), (0, ''))

        class Closed:
            def read(self):
                raise ValueError('I/O operation on closed file')
        self.assertEqual(self.hook(Closed()), (0, ''))

    def test_card_entry_loads_only_light_modules(self):
        saved = {k: v for k, v in sys.modules.items() if k == 'company' or k.startswith('company.')}
        for k in saved:
            del sys.modules[k]
        try:
            with mock.patch.object(sys, 'argv', ['superclaude', 'card']), mock.patch.object(sys, 'stdin', io.StringIO('')):
                with self.assertRaises(SystemExit) as r:
                    runpy.run_path(str(paths.repo() / 'bin' / 'superclaude'), run_name='__main__')
            self.assertEqual(r.exception.code, 0)
            heavy = [m for m in ('status', 'ext', 'call', 'tui', 'pane', 'layout', 'decide') if 'company.' + m in sys.modules]
            self.assertEqual(heavy, [])
        finally:
            for k in [k for k in sys.modules if k == 'company' or k.startswith('company.')]:
                del sys.modules[k]
            sys.modules.update(saved)


class TestFind(Case):
    def setUp(self):
        super().setUp()
        roster.load()
        loader = importlib.machinery.SourceFileLoader('superclaude_bin', str(paths.repo() / 'bin' / 'superclaude'))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        self.sc = importlib.util.module_from_spec(spec); loader.exec_module(self.sc)

    def run_find(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.sc.main(['find'] + list(args))
        return code, out.getvalue()

    def test_find_prints_session(self):
        self.fake('agents.json', json.dumps([{'sessionId': SID_IOS, 'name': '现名', 'pid': 1, 'kind': 'background', 'id': 'j1'}]))
        code, out = self.run_find('app-ios')
        self.assertEqual(code, 0); self.assertIn('会话名「现名」', out); self.assertIn('fef073ee', out)

    def test_find_falls_back_to_roster_session(self):
        self.fake('agents.json', '[]')
        self.assertIn('会话名「示例App-iOS 开发」', self.run_find('app-ios')[1])

    def test_find_no_sid_exit_1(self):
        roster.update(lambda d: roster.by_id(d, 'app-ios').pop('sid'))
        code, out = self.run_find('app-ios')
        self.assertEqual(code, 1); self.assertIn('现在没有会话', out)

    def test_find_unknown_exit_2(self):
        self.assertEqual(self.run_find('nobody')[0], 2)
        self.assertEqual(self.run_find()[0], 2)

    def test_c11_find_agy_post_prompts_tell_without_empty_session_name(self):
        # 已在 Agy 的岗位（含已有 sid 和刚对齐尚无 sid 两种）：直接提示改用 superclaude tell，不输出空会话名「」
        for sid in ('5b140000-1111-4222-8333-000000000011', None):
            with self.subTest(sid=sid):
                def to_agy(d, s=sid):
                    roster.by_id(d, 'app')['engine'] = 'Agy'
                    roster.set_agy_sid(d, 'app', s)
                roster.update(to_agy)
                code, out = self.run_find('app')
                self.assertEqual(code, 0)
                self.assertIn('superclaude tell app', out)
                self.assertNotIn('「」', out)
        # 外包 helper agy 不是岗位信箱，仍按无会话返回 1
        code_helper, out_helper = self.run_find('agy')
        self.assertEqual(code_helper, 1)
        self.assertNotIn('superclaude tell agy', out_helper)
