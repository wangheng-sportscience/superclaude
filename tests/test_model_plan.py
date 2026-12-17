"""双引擎模型与推理强度规划单测：顶层/部门/单人三层优先级、校验、Agy 轮转/交互、切回 Claude 自动应用、新派员工默认值。"""
import json
import os
from unittest import mock

from company import agyrun, call, ext, handoff, mail, paths, roster
from tests.helpers import Case

AGY_SID = '5b140000-3333-4444-8555-000000000a01'


class TestModelPlan(Case):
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

    def _apply_plan(self):
        def fn(d):
            d['models'] = {
                'Agy': {'console': 'gemini-4-carbon-high', 'leader': 'gemini-4-carbon-high', 'staff': 'gemini-4-neon-high'},
                'Claude': {
                    'console': {'model': 'claude-fable-5-2', 'effort': 'xhigh'},
                    'leader': {'model': 'claude-opus-5-5', 'effort': 'xhigh'},
                    'staff': {'model': 'opus', 'effort': 'high'},
                },
            }
            app_dept = next(x for x in d['depts'] if x['name'] == 'App 开发部')
            app_dept['models'] = {
                'Agy': {'leader': 'gemini-4-carbon-high', 'staff': 'gemini-4-neon-high'},
                'Claude': {
                    'leader': {'model': 'claude-fable-5-2', 'effort': 'xhigh'},
                    'staff': {'model': 'opus', 'effort': 'high'},
                },
            }
            food_dept = next(x for x in d['depts'] if x['name'] == '数据专项组')
            food_dept['models'] = {
                'Agy': {'leader': 'gemini-4-carbon-high', 'staff': 'gemini-4-neon-xhigh'},
                'Claude': {
                    'leader': {'model': 'claude-opus-5-5', 'effort': 'xhigh'},
                    'staff': {'model': 'opus', 'effort': 'high'},
                },
            }
        return roster.update(fn)

    def test_validate_rejects_invalid_models_schema(self):
        base = roster.load()
        for bad in (
            {'models': 'not-a-dict'},
            {'models': {'Grok': {'leader': 'grok-4.7'}}},
            {'models': {'Agy': {'helper': 'gemini-4-carbon-high'}}},
            {'models': {'Agy': {'leader': ''}}},
            {'models': {'Claude': {'leader': {'model': 'opus', 'effort': 'turbo'}}}},
            {'models': {'Claude': {'leader': {'model': 'opus', 'extra': 1}}}},
        ):
            doc = json.loads(json.dumps(base))
            doc.update(bad)
            with self.assertRaises(roster.RosterError):
                roster.validate(doc)

        doc_p = json.loads(json.dumps(base))
        doc_p['people'][0]['models'] = {'Agy': ''}
        with self.assertRaises(roster.RosterError):
            roster.validate(doc_p)

    def test_three_layer_precedence_for_agy_and_claude(self):
        doc = self._apply_plan()
        zong = roster.by_id(doc, 'zongkong')
        app = roster.by_id(doc, 'app')
        food = roster.by_id(doc, 'food')
        self.assertEqual(roster.planned_agy_model(doc, zong), 'gemini-4-carbon-high')
        self.assertEqual(roster.planned_claude_config(doc, zong), ('claude-fable-5-2', 'xhigh'))
        self.assertEqual(roster.planned_agy_model(doc, app), 'gemini-4-carbon-high')
        self.assertEqual(roster.planned_claude_config(doc, app), ('claude-fable-5-2', 'xhigh'))
        self.assertEqual(roster.planned_claude_config(doc, food), ('claude-opus-5-5', 'xhigh'))

        # 单人覆盖优先于部门默认
        p_staff = {'id': 'app-3d', 'dept': 'App 开发部', 'name': '美术', 'role': 'staff',
                   'models': {'Agy': 'gemini-4-neon-xhigh', 'Claude': {'effort': 'xhigh'}}}
        self.assertEqual(roster.planned_agy_model(doc, p_staff), 'gemini-4-neon-xhigh')
        self.assertEqual(roster.planned_claude_config(doc, p_staff), ('opus', 'xhigh'))

    def test_agy_run_and_open_use_planned_model_without_pinning_person_model(self):
        self._apply_plan()
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=AGY_SID),
            roster.by_id(d, 'app').pop('model', None),
        ))
        mail.enqueue('app', '按规划模型跑一轮', sender='老板', now=100.0)
        seen_models = []

        def fake_turn(prompt, cwd, model, timeout, sid=None, on_line=None):
            seen_models.append(model)
            if on_line:
                on_line(json.dumps({'event': 'result', 'result': {
                    'conversation_id': AGY_SID, 'status': 'SUCCESS', 'response': 'OK', 'denied_actions': [],
                }}) + '\n')
            return 0, False, ''

        with mock.patch.object(ext, 'agy_stream_turn', side_effect=fake_turn):
            self.assertEqual(agyrun.run_loop('app', now=105.0), 0)
        self.assertEqual(seen_models, ['gemini-4-carbon-high'])

        opened_models = []
        with mock.patch.object(ext, 'agy_interactive', side_effect=lambda cwd, m, sid: (opened_models.append(m), 0)[1]):
            self.assertEqual(agyrun.open_interactive('app', force=True), 0)
        self.assertEqual(opened_models, ['gemini-4-carbon-high'])

    def test_switchback_to_claude_applies_planned_model_and_effort(self):
        self.fake_home()
        self._apply_plan()
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == '数据专项组').update(engine='Claude'),
            roster.by_id(d, 'food').update(engine='Agy', sid=AGY_SID, claude_model='sonnet', claude_effort='low'),
        ))
        new_sid = 'ab12cd34-1111-4222-8333-00000000cafe'
        self.fake('agents.json', json.dumps([
            {'kind': 'background', 'state': 'working', 'id': 'ab12cd34', 'sessionId': new_sid, 'name': '新会话', 'pid': 209},
        ]))
        with mock.patch.object(ext, 'bg_new', return_value='ab12cd34') as bg_spy:
            res, msg = agyrun.align_person('food', now=200.0)
        self.assertEqual(res, 'aligned', msg)
        self.assertEqual(bg_spy.call_args.args[2], 'claude-opus-5-5')
        self.assertEqual(bg_spy.call_args.args[3], 'xhigh')
        food_after = roster.by_id(roster.load(), 'food')
        self.assertEqual((food_after.get('model'), food_after.get('effort')), ('claude-opus-5-5', 'xhigh'))

    def test_add_staff_and_call_inherit_department_plan(self):
        self._apply_plan()
        # Claude 部门新员工自动拿部门 Claude 规划（opus + high，而非默认 sonnet）
        doc = roster.update(lambda d: roster.add_staff(d, 'App 开发部', '新员工甲'))
        p_c = roster.find(doc, 'App 开发部', '新员工甲')
        self.assertEqual((p_c.get('model'), p_c.get('effort')), ('opus', 'high'))

        # Agy 部门新员工不硬写 model，但 planned_agy_model 命中部门员工规划
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == '数据专项组').update(engine='Agy'))
        doc2 = roster.update(lambda d: roster.add_staff(d, '数据专项组', '数据核对员'))
        p_a = roster.find(doc2, '数据专项组', '数据核对员')
        self.assertIsNone(p_a.get('model'))
        self.assertEqual(roster.planned_agy_model(doc2, p_a), 'gemini-4-neon-xhigh')

    def test_preflight_checks_planned_agy_model_buckets(self):
        from company import takeover
        self._apply_plan()
        # 给 app 单人规划一个 3P 桶模型，当 3P 桶 100% 时预检应拦截
        roster.update(lambda d: roster.by_id(d, 'app').update(models={'Agy': 'claude-opus-5-5-high'}))
        paths.agy_usage_file().parent.mkdir(parents=True, exist_ok=True)
        paths.agy_usage_file().write_text(json.dumps({
            'fetched_at': 1000.0,
            'usage': {
                'gemini': {'five_hour': {'percent': 10, 'reset': '2099-01-01T00:00:00Z'}},
                '3p': {'five_hour': {'percent': 100, 'reset': '2099-01-01T00:00:00Z'}},
            },
        }), encoding='utf-8')
        hb = paths.cache_dir() / 'tui-heartbeat'
        hb.parent.mkdir(parents=True, exist_ok=True)
        hb.write_text('ok', encoding='utf-8')
        with mock.patch.object(ext, 'agy_out', side_effect=[(0, '1.5.31', ''), (0, 'logged in', ''), (0, 'running', '')]):
            ok, probs, _, _ = takeover._preflight_agy(None, now=1000.0, dry_run=True)
        self.assertFalse(ok)
        self.assertTrue(any('3p' in x for x in probs), probs)
