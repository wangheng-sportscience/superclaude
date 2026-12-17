"""第 3 项单测：Claude → agy 换引擎交接防漏三层（prev-full.md 全量导出含 gz/压缩前/单行工具、交接信三条规矩、接手清单与 DeepSeek 对账压信放行及超时兜底）。"""
import gzip
import json
import os
from unittest import mock

from company import agyrun, call, ext, handoff, mail, paths, posts, roster, tui
from tests.helpers import Case

AGY_SID = '5b140000-1111-4222-8333-000000000991'


class TestHandoverGuard(Case):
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
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        paths.usage_file().write_text('{}', encoding='utf-8')
        roster.load()

    def _sample_records(self):
        long_user = '数据组第 1 项约定：脱脂牛奶每 100g 蛋白质固定按 3.4g 核对。' + ('细节补充说明' * 300)
        long_ans = '收到，已记入核对脚本并逐条比对 420 条记录。' + ('核对结论正文' * 300)
        long_cmd = 'python3 scripts/check_food.py --strict --table=dairy --threshold=3.4\necho second_line_' + ('x' * 200)
        return [
            {'type': 'user', 'timestamp': '2026-12-15T01:00:00Z', 'message': {'content': long_user}},
            {'type': 'assistant', 'timestamp': '2026-12-15T01:01:00Z', 'message': {'content': [
                {'type': 'text', 'text': '我先读取台账并跑校验脚本。'},
                {'type': 'tool_use', 'id': 'tu1', 'name': 'Read', 'input': {'file_path': '/Users/username/food/ledger.md'}},
                {'type': 'tool_use', 'id': 'tu2', 'name': 'Bash', 'input': {'command': long_cmd}},
            ]}},
            {'type': 'user', 'timestamp': '2026-12-15T01:02:00Z', 'message': {'content': [
                {'type': 'tool_result', 'tool_use_id': 'tu2', 'content': 'RAW_TOOL_OUTPUT_SHOULD_NOT_APPEAR_' + ('Z' * 2000)},
            ]}},
            {'type': 'system', 'subtype': 'compact_boundary', 'timestamp': '2026-12-15T05:00:00Z'},
            {'type': 'user', 'isCompactSummary': True, 'timestamp': '2026-12-15T05:00:01Z',
             'message': {'content': '【压缩摘要】前序已完成乳制品前 200 条。'}},
            {'type': 'user', 'timestamp': '2026-12-16T02:00:00Z', 'message': {'content': '压缩后继续：把酸奶糖分上限改成 8.5g'}},
            {'type': 'assistant', 'timestamp': '2026-12-16T02:01:00Z', 'message': {'content': long_ans}},
        ]

    def test_write_prev_full_reads_jsonl_and_gz_keeps_pre_compact_and_single_line_tools(self):
        tdir = paths.projects_dir() / '-Users-x'
        tdir.mkdir(parents=True, exist_ok=True)
        recs = self._sample_records()
        raw_jsonl = '\n'.join(json.dumps(r, ensure_ascii=False) for r in recs) + '\n'

        # 1. 普通 .jsonl：从头到尾不截断、含 compact 前全文、工具调用一行（含工具名+路径/命令前120字）、不含工具原始输出
        food_sid = roster.by_id(roster.load(), 'food')['sid']
        (tdir / (food_sid + '.jsonl')).write_text(raw_jsonl, encoding='utf-8')
        out1 = agyrun.write_prev_full('food', food_sid)
        self.assertEqual(out1, paths.agy_state_dir('food') / 'prev-full.md')
        txt1 = out1.read_text(encoding='utf-8')
        self.assertIn('脱脂牛奶每 100g 蛋白质固定按 3.4g 核对。' + ('细节补充说明' * 300), txt1)
        self.assertIn('收到，已记入核对脚本并逐条比对 420 条记录。' + ('核对结论正文' * 300), txt1)
        self.assertIn('压缩后继续：把酸奶糖分上限改成 8.5g', txt1)
        self.assertNotIn('RAW_TOOL_OUTPUT_SHOULD_NOT_APPEAR_', txt1)

        tool_lines = [line for line in txt1.splitlines() if 'Read' in line or 'Bash' in line]
        self.assertEqual(len(tool_lines), 2, tool_lines)
        self.assertIn('/Users/username/food/ledger.md', tool_lines[0])
        self.assertIn('python3 scripts/check_food.py --strict', tool_lines[1])
        self.assertIn('echo second_line_', tool_lines[1])   # 换行被压成单行
        self.assertNotIn('x' * 130, tool_lines[1])          # 命令只保留前 120 字

        # 2. 压缩归档的 .jsonl.gz 也能完整读取
        tob_sid = roster.by_id(roster.load(), 'tob')['sid']
        with gzip.open(str(tdir / (tob_sid + '.jsonl.gz')), 'wt', encoding='utf-8') as gf:
            gf.write(raw_jsonl)
        out2 = agyrun.write_prev_full('tob', tob_sid)
        self.assertEqual(out2, paths.agy_state_dir('tob') / 'prev-full.md')
        txt2 = out2.read_text(encoding='utf-8')
        self.assertIn('脱脂牛奶每 100g 蛋白质固定按 3.4g 核对', txt2)
        self.assertIn('压缩后继续：把酸奶糖分上限改成 8.5g', txt2)

        # 3. handoff.py 从 Claude -> Agy 时同样生成 prev-full.md
        app_sid = roster.by_id(roster.load(), 'app')['sid']
        (tdir / (app_sid + '.jsonl')).write_text(raw_jsonl, encoding='utf-8')
        fpost = posts.ensure_post(roster.by_id(roster.load(), 'app'))
        fpost.write_text(''.join('## %s\n有内容\n' % s for s in posts.SECTIONS), encoding='utf-8')
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))
        rc, msg = handoff.run('app', force=True)
        self.assertEqual(rc, 0, msg)
        self.assertTrue((paths.agy_state_dir('app') / 'prev-full.md').is_file())

    def test_greet_mail_has_prev_full_path_and_three_rules(self):
        food_sid = roster.by_id(roster.load(), 'food')['sid']
        tdir = paths.projects_dir() / '-Users-x'
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / (food_sid + '.jsonl')).write_text('\n'.join(
            json.dumps(r, ensure_ascii=False) for r in self._sample_records()) + '\n', encoding='utf-8')

        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == '数据专项组').update(engine='Agy'))
        res, why = agyrun.align_person('food', now=1000.0)
        self.assertEqual(res, 'aligned', why)
        pending = mail.pending_mails('food')
        self.assertEqual(len(pending), 1)
        greet = pending[0][1]['text']
        self.assertIn(str(paths.agy_state_dir('food') / 'prev-full.md'), greet)
        self.assertIn(str(paths.agy_state_dir('food') / '接手清单.md'), greet)
        self.assertIn('prev-full.md', greet)
        self.assertIn('搜不到问 leader', greet)
        self.assertIn('不许凭印象做', greet)
        self.assertIn('台账文件为准，对话只当参考', greet)
        self.assertIn('第一轮先写接手清单', greet)
        self.assertIn('交接对账', greet)
        self.assertIn('先按它补岗位文件和清单', greet)
        self.assertNotIn('写完就结束这一轮，不做别的', greet)

    def test_no_mail_blocking_during_handover_and_self_heals_corrupt_or_expired_state(self):
        food_sid = roster.by_id(roster.load(), 'food')['sid']
        tdir = paths.projects_dir() / '-Users-x'
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / (food_sid + '.jsonl')).write_text('\n'.join(
            json.dumps(r, ensure_ascii=False) for r in self._sample_records()) + '\n', encoding='utf-8')

        # 1. 切换前后排队的业务信绝不被 handover_stage 压住：就算还没写清单、甚至交接信不在了，业务信照常派送
        mail.enqueue('food', '业务信1：核对坚果热量表', sender='老板', now=100.0)
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == '数据专项组').update(engine='Agy'))
        self.assertEqual(agyrun.align_person('food', now=110.0)[0], 'aligned')
        mail.enqueue('food', '业务信2：导出本周台账', sender='老板', now=115.0)

        all_before = mail.pending_mails('food')
        self.assertEqual([m['kind'] for _, m in all_before], ['handover', 'mail', 'mail'])
        with mock.patch.object(ext, 'start_detached', return_value=4242) as spawn:
            acts_deliver = mail.deliver_tick(now=120.0)
        self.assertIn(('agy-run', 'food'), acts_deliver)
        self.assertEqual(spawn.call_count, 1)

        # 2. 交接轮跑完后后台起对账，进入 reconciling 5 分钟短压期：不抢跑后面两封业务信，等对账回来先补漏
        seen_prompts = []

        def fake_turns(prompt, cwd, model, timeout, sid=None, on_line=None):
            seen_prompts.append(prompt)
            if on_line:
                on_line(json.dumps({'event': 'init', 'conversation_id': AGY_SID}) + '\n')
                on_line(json.dumps({'event': 'result', 'result': {
                    'conversation_id': AGY_SID, 'status': 'SUCCESS', 'response': '已完成本轮。', 'denied_actions': [],
                }}) + '\n')
            return 0, False, ''

        with mock.patch.object(ext, 'agy_stream_turn', side_effect=fake_turns), \
                mock.patch.object(ext, 'start_detached', return_value=5678) as ds_spawn:
            self.assertEqual(agyrun.run_loop('food', now=130.0), 0)

        self.assertEqual(len(seen_prompts), 1)
        self.assertIn('第一轮先写接手清单', seen_prompts[0])
        self.assertEqual(len(mail.pending_mails('food')), 2)
        self.assertEqual(ds_spawn.call_count, 1)
        self.assertEqual(agyrun.read_state('food').get('handover_stage'), 'reconciling')

        # 3. 对账短压 5 分钟内新来业务信不提前拉起 agy-run；超过 5 分钟自动放行防卡死
        mail.enqueue('food', '对账期间的新业务信', sender='老板', now=150.0)
        with mock.patch.object(ext, 'start_detached', return_value=6000) as spawn_mid:
            self.assertEqual(mail.deliver_tick(now=160.0), [])
            self.assertEqual(spawn_mid.call_count, 0)
            self.assertIn(('agy-run', 'food'), mail.deliver_tick(now=130.0 + agyrun.RECONCILE_HOLD_SECONDS + 1.0))
            self.assertEqual(spawn_mid.call_count, 1)

        # 4. 流式直写防竞态：光有 交接对账.md 或临时输出文件、没有完成标记时，deliver_tick 绝不把半截文件当完成投出
        hid = agyrun.read_state('food').get('handover_id')
        self.assertTrue(hid)
        reconcile_out = paths.agy_state_dir('food') / '交接对账.md'
        reconcile_out.write_text('半截流式输出...', encoding='utf-8')
        for f_p, _ in mail.pending_mails('food'):
            mail.move_mail(f_p, 'done')
        with mock.patch.object(ext, 'start_detached', return_value=6000):
            self.assertEqual(mail.deliver_tick(now=170.0), [])
        self.assertEqual(agyrun.read_state('food').get('handover_stage'), 'reconciling')
        self.assertEqual(mail.pending_mails('food'), [])

        # 旧批次 handover_id 不匹配的完成标记或损坏标记：自愈清掉旧标记，绝不串批次投递
        done_marker = agyrun.reconcile_done_file('food')
        done_marker.write_text(json.dumps({'rc': 0, 'out': str(reconcile_out), 'handover_id': 'stale_other_hid'}), encoding='utf-8')
        with mock.patch.object(ext, 'start_detached', return_value=6000):
            self.assertEqual(mail.deliver_tick(now=180.0), [])
        self.assertFalse(done_marker.exists())
        self.assertEqual(agyrun.read_state('food').get('handover_stage'), 'reconciling')

        # 写入当前批次匹配的完成标记 {rc, out, handover_id} 后：结果作为 kind='handover'、prepend=True 插到信箱最前面
        mail.enqueue('food', '对账期间的新业务信', sender='老板', now=185.0)
        uniq_out = paths.agy_state_dir('food') / ('交接对账-%s.out.md' % hid)
        uniq_out.write_text('1. 漏掉了脱脂牛奶蛋白质 3.4g 的固定约定。\n', encoding='utf-8')
        done_marker.write_text(json.dumps({'rc': 0, 'out': str(uniq_out), 'handover_id': hid}), encoding='utf-8')
        with mock.patch.object(ext, 'start_detached', return_value=6001) as spawn_go:
            acts_go = mail.deliver_tick(now=200.0)
        self.assertIn(('agy-run', 'food'), acts_go)
        self.assertEqual(spawn_go.call_count, 1)
        self.assertEqual(agyrun.read_state('food').get('handover_stage', ''), '')
        self.assertFalse(done_marker.exists())
        queued_after = [m for _, m in mail.pending_mails('food')]
        self.assertEqual([m['kind'] for m in queued_after], ['handover', 'mail'])
        self.assertIn('交接对账', queued_after[0]['text'])
        self.assertIn('漏掉了脱脂牛奶蛋白质 3.4g', queued_after[0]['text'])
        self.assertEqual(queued_after[1]['text'], '对账期间的新业务信')

        # 5. state.json 交接字段自愈：异常 stage / 非法 handover_id / 超过 2 小时一律自动清掉，且绝不影响收信
        for f_p, _ in mail.pending_mails('food'):
            mail.move_mail(f_p, 'done')
        for bad_state, tick_now in (
            ({'handover_stage': 'unknown_bad_stage', 'handover_id': 'hid1', 'handover_at': 300.0}, 310.0),
            ({'handover_stage': 'reconciling', 'handover_id': '../bad/id', 'handover_at': 300.0, 'reconcile_started_at': 300.0}, 310.0),
            ({'handover_stage': 'reconciling', 'handover_id': '', 'handover_at': 300.0, 'reconcile_started_at': 300.0}, 310.0),
            ({'handover_stage': 'reconciling', 'handover_id': 'hid_old', 'handover_at': 300.0, 'reconcile_started_at': 305.0}, 300.0 + 7201.0),
        ):
            agyrun.update_state('food', **bad_state)
            mail.enqueue('food', '自愈期间照常送的信', sender='老板', now=tick_now)
            with mock.patch.object(ext, 'start_detached', return_value=6100):
                acts_heal = mail.deliver_tick(now=tick_now + 1)
            self.assertIn(('agy-run', 'food'), acts_heal)
            st_healed = agyrun.read_state('food')
            self.assertEqual(st_healed.get('handover_stage', ''), '')
            self.assertEqual(st_healed.get('handover_id', ''), '')
            for f_p, _ in mail.pending_mails('food'):
                mail.move_mail(f_p, 'done')

    def test_reconcile_timeout_or_failure_posts_honest_fallback_even_when_mailbox_empty(self):
        tdir = paths.projects_dir() / '-Users-x'
        tdir.mkdir(parents=True, exist_ok=True)
        raw_jsonl = '\n'.join(json.dumps(r, ensure_ascii=False) for r in self._sample_records()) + '\n'
        for pid in ('tob', 'study'):
            sid = roster.by_id(roster.load(), pid)['sid']
            (tdir / (sid + '.jsonl')).write_text(raw_jsonl, encoding='utf-8')

        # 1. 信箱为空时超过 40 分钟（2400 秒）没出结果：deliver_tick 在 if not due: continue 前投递「对账没做成，以 prev-full.md 为准自己核」
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'ToB 业务部').update(engine='Agy'))
        self.assertEqual(agyrun.align_person('tob', now=500.0)[0], 'aligned')
        first_h = mail.pending_mails('tob')[0][0]
        first_h.unlink()

        with mock.patch.object(ext, 'start_detached', return_value=7777):
            self.assertEqual(mail.deliver_tick(now=520.0), [])
        self.assertEqual(agyrun.read_state('tob').get('handover_stage'), 'reconciling')
        self.assertEqual(mail.pending_mails('tob'), [])

        with mock.patch.object(ext, 'start_detached', return_value=7778):
            self.assertEqual(mail.deliver_tick(now=520.0 + agyrun.RECONCILE_TIMEOUT - 60), [])
        self.assertEqual(agyrun.read_state('tob').get('handover_stage'), 'reconciling')

        with mock.patch.object(ext, 'start_detached', return_value=7779):
            acts_timeout = mail.deliver_tick(now=520.0 + agyrun.RECONCILE_TIMEOUT + 1)
        self.assertIn(('agy-run', 'tob'), acts_timeout)
        self.assertEqual(agyrun.read_state('tob').get('handover_stage', ''), '')
        tob_mails = [m for _, m in mail.pending_mails('tob')]
        self.assertEqual([m['kind'] for m in tob_mails], ['handover'])
        self.assertIn('对账没做成，以 prev-full.md 为准自己核', tob_mails[0]['text'])
        for f_done, _ in mail.pending_mails('tob'):
            mail.move_mail(f_done, 'done')

        # 2. agy-reconcile 完成标记返回非 0（例如 assist 拒派 rc=3 或运行失败 rc=1）：不等 40 分钟，当拍立刻插队投递「对账没做成，以 prev-full.md 为准自己核」
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == '研究部').update(engine='Agy'))
        self.assertEqual(agyrun.align_person('study', now=4000.0)[0], 'aligned')
        mail.pending_mails('study')[0][0].unlink()
        with mock.patch.object(ext, 'start_detached', return_value=8888) as sp_study:
            self.assertEqual(mail.deliver_tick(now=4010.0), [])
        study_hid = agyrun.read_state('study').get('handover_id')
        self.assertEqual(sp_study.call_args.args[0][-3:], ['agy-reconcile', 'study', study_hid])
        mail.enqueue('study', '心率区间文献核查', sender='老板', now=4015.0)
        agyrun.reconcile_done_file('study').write_text(
            json.dumps({'rc': 3, 'out': '', 'handover_id': study_hid}), encoding='utf-8')
        with mock.patch.object(ext, 'start_detached', return_value=8889):
            acts_fail = mail.deliver_tick(now=4020.0)
        self.assertIn(('agy-run', 'study'), acts_fail)
        study_mails = [m for _, m in mail.pending_mails('study')]
        self.assertEqual([m['kind'] for m in study_mails], ['handover', 'mail'])
        self.assertIn('对账没做成，以 prev-full.md 为准自己核', study_mails[0]['text'])
        self.assertEqual(study_mails[1]['text'], '心率区间文献核查')

    def test_agy_to_claude_switchback_keeps_existing_behavior_without_checklist_gate(self):
        self.fake_home()
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == '研究部').update(engine='Claude'),
            roster.by_id(d, 'study').update(engine='Agy', sid=AGY_SID, model='gemini-4-neon-xhigh', claude_model='claude-fable-5-2'),
        ))
        new_sid = 'ab12cd34-0000-4000-8000-00000000abcd'
        self.fake('agents.json', json.dumps([
            {'kind': 'background', 'state': 'working', 'id': 'ab12cd34', 'sessionId': new_sid, 'name': '新会话', 'pid': 109},
        ]))
        res, msg = agyrun.align_person('study', now=5000.0)
        self.assertEqual(res, 'aligned', msg)
        self.assertEqual(roster.by_id(roster.load(), 'study')['engine'], 'Claude')
        self.assertFalse((paths.agy_state_dir('study') / 'prev-full.md').exists())
        self.assertEqual(agyrun.read_state('study').get('handover_stage', ''), '')

    def test_end_to_end_reconcile_with_fake_dsh_via_assist_deepseek(self):
        import time as _time
        # 模拟 Grok 失败触发自动回退到 DeepSeek 端到端链路
        self.fake('grok_rc', '1')
        self.fake('grok_stderr', 'grok temporary failure\n')
        self.fake('deepseek_stdout', '核对发现：接手清单漏记了酸奶糖分上限 8.5g。\n')
        self.fake('deepseek_stderr', '')
        food_sid = roster.by_id(roster.load(), 'food')['sid']
        tdir = paths.projects_dir() / '-Users-x'
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / (food_sid + '.jsonl')).write_text('\n'.join(
            json.dumps(r, ensure_ascii=False) for r in self._sample_records()) + '\n', encoding='utf-8')
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == '数据专项组').update(engine='Agy'))
        now = _time.time()
        self.assertEqual(agyrun.align_person('food', now=now)[0], 'aligned')
        mail.enqueue('food', '交接期等待补漏的业务信', sender='老板', now=now + 1)
        ran_prompts = []

        def write_checklist(prompt, cwd, model, timeout, sid=None, on_line=None):
            ran_prompts.append(prompt)
            (paths.agy_state_dir('food') / '接手清单.md').write_text('# 接手清单\n- 乳制品核对\n', encoding='utf-8')
            if on_line:
                on_line(json.dumps({'event': 'result', 'result': {
                    'conversation_id': AGY_SID, 'status': 'SUCCESS', 'response': '清单已写。', 'denied_actions': [],
                }}) + '\n')
            return 0, False, ''

        with mock.patch.object(ext, 'agy_stream_turn', side_effect=write_checklist):
            self.assertEqual(agyrun.run_loop('food', now=now + 2), 0)
        # 写完清单进入 reconciling 5 分钟短压：业务信暂留信箱，等对账回来先补漏
        self.assertEqual(len(ran_prompts), 1)
        mail.enqueue('food', '对账期间新进箱的业务信', sender='老板', now=now + 2.5)

        done_f = agyrun.reconcile_done_file('food')
        deadline = _time.time() + 8.0
        while _time.time() < deadline:
            if done_f.is_file():
                break
            _time.sleep(0.05)
        self.assertTrue(done_f.is_file())
        marker1 = json.loads(done_f.read_text(encoding='utf-8'))
        self.assertEqual(marker1['rc'], 0)
        self.assertEqual(marker1['reviewer'], 'deepseek')
        self.assertEqual(marker1['handover_id'], agyrun.read_state('food').get('handover_id'))

        with mock.patch.object(ext, 'start_detached', return_value=9100):
            acts = mail.deliver_tick(now=_time.time() + 3)
        self.assertIn(('agy-run', 'food'), acts)
        pending = [m for _, m in mail.pending_mails('food')]
        self.assertEqual([m['kind'] for m in pending], ['handover', 'mail', 'mail'])
        self.assertIn('DeepSeek（Grok 对账失败已自动回退）', pending[0]['text'])
        self.assertIn('漏记了酸奶糖分上限 8.5g', pending[0]['text'])
        self.assertEqual(pending[1]['text'], '交接期等待补漏的业务信')
        self.assertEqual(pending[2]['text'], '对账期间新进箱的业务信')

        # 同一个人第二次交接（即使旧 交接对账.md 已存在、且本轮没写出接手清单.md）：唯一路径不撞 --out 已存在，改拿 prev-full.md 对岗位文件
        for f_p, _ in mail.pending_mails('food'):
            mail.move_mail(f_p, 'done')
        self.fake('deepseek_stdout', '第二次对账：岗位文件漏记了第 2 批抽检比例。\n')
        roster.update(lambda d: roster.by_id(d, 'food').update(engine='Claude', sid=food_sid))
        self.assertEqual(agyrun.align_person('food', now=_time.time() + 5)[0], 'aligned')
        self.assertFalse((paths.agy_state_dir('food') / '接手清单.md').exists())

        def turn_without_checklist(prompt, cwd, model, timeout, sid=None, on_line=None):
            if on_line:
                on_line(json.dumps({'event': 'result', 'result': {
                    'conversation_id': AGY_SID, 'status': 'SUCCESS', 'response': '本轮未写清单。', 'denied_actions': [],
                }}) + '\n')
            return 0, False, ''

        with mock.patch.object(ext, 'agy_stream_turn', side_effect=turn_without_checklist):
            self.assertEqual(agyrun.run_loop('food', now=_time.time() + 6), 0)
        hid2 = agyrun.read_state('food').get('handover_id')
        self.assertNotEqual(hid2, marker1['handover_id'])
        task2_txt = agyrun.reconcile_task_file('food', hid2).read_text(encoding='utf-8')
        self.assertIn(str(paths.post_file('food')), task2_txt)
        self.assertIn('最后一条回复', task2_txt)

        deadline2 = _time.time() + 8.0
        while _time.time() < deadline2 and not done_f.is_file():
            _time.sleep(0.05)
        self.assertTrue(done_f.is_file())
        with mock.patch.object(ext, 'start_detached', return_value=9200):
            acts2 = mail.deliver_tick(now=_time.time() + 10)
        self.assertIn(('agy-run', 'food'), acts2)
        pending2 = [m for _, m in mail.pending_mails('food')]
        self.assertIn('第二次对账：岗位文件漏记了第 2 批抽检比例', pending2[0]['text'])

    def test_handover_boundaries_no_transcript_handoff_switchback_archive_and_answers_hint(self):
        # 1. 原 Claude 岗位尚无对话文件（write_prev_full 返回 None）：正常发交接信，但绝不进 wait_turn/reconciling 空转对账
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'ToB 业务部').update(engine='Agy'))
        self.assertIsNone(agyrun._find_claude_transcript(roster.by_id(roster.load(), 'tob')['sid']))
        self.assertEqual(agyrun.align_person('tob', now=6000.0)[0], 'aligned')
        self.assertEqual(agyrun.read_state('tob').get('handover_stage', ''), '')
        self.assertEqual(agyrun.read_state('tob').get('handover_id', ''), '')
        greet_tob = mail.pending_mails('tob')[0][1]['text']
        self.assertIn('不要跑 superclaude answers', greet_tob)
        self.assertIn('老板', greet_tob)

        # 2. handoff.py 从 Claude -> Agy（有旧对话记录）时：同样清理旧交接文件、附三条防漏规矩并启动不拦信对账
        app_sid = roster.by_id(roster.load(), 'app')['sid']
        tdir = paths.projects_dir() / '-Users-x'
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / (app_sid + '.jsonl')).write_text('\n'.join(
            json.dumps(r, ensure_ascii=False) for r in self._sample_records()) + '\n', encoding='utf-8')
        stale_chk = paths.agy_state_dir('app') / '接手清单.md'
        stale_chk.parent.mkdir(parents=True, exist_ok=True)
        stale_chk.write_text('上次残留的旧清单', encoding='utf-8')
        post = posts.ensure_post(roster.by_id(roster.load(), 'app'))
        post.write_text(''.join('## %s\n已更新\n' % s for s in posts.SECTIONS), encoding='utf-8')
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))
        rc_h, msg_h = handoff.run('app', force=True)
        self.assertEqual(rc_h, 0, msg_h)
        self.assertFalse(stale_chk.exists())
        self.assertEqual(agyrun.read_state('app').get('handover_stage'), 'wait_turn')
        self.assertTrue(agyrun.read_state('app').get('handover_id'))
        handoff_mail = mail.pending_mails('app')[0][1]['text']
        self.assertIn('交接防漏三条硬规矩', handoff_mail)

        # 3. 直接用 handoff.run 从 Agy -> Claude 切回，或员工 archive 收工：必须彻底清空 handover_stage、handover_id 与完成标记
        self.fake_home()
        agyrun.reconcile_done_file('app').write_text('{"rc": 0}', encoding='utf-8')
        new_sid = 'ab12cd34-0000-4000-8000-00000000abcd'
        self.fake('agents.json', json.dumps([
            {'kind': 'background', 'state': 'working', 'id': 'ab12cd34', 'sessionId': new_sid, 'name': '新会话', 'pid': 109},
        ]))
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Claude'))
        rc_back, msg_back = handoff.run('app', force=True)
        self.assertEqual(rc_back, 0, msg_back)
        self.assertEqual(agyrun.read_state('app').get('handover_stage', ''), '')
        self.assertEqual(agyrun.read_state('app').get('handover_id', ''), '')
        self.assertFalse(agyrun.reconcile_done_file('app').exists())

        roster.update(lambda d: roster.by_id(d, 'app-3d').update(engine='Agy', sid=AGY_SID))
        agyrun.update_state('app-3d', handover_stage='reconciling', handover_id='hid3d', handover_at=6100.0, reconcile_started_at=6105.0)
        agyrun.reconcile_done_file('app-3d').parent.mkdir(parents=True, exist_ok=True)
        agyrun.reconcile_done_file('app-3d').write_text('{"rc": 0}', encoding='utf-8')
        rc_arc, msg_arc = handoff.archive_cmd('app-3d')
        self.assertEqual(rc_arc, 0, msg_arc)
        self.assertEqual(agyrun.read_state('app-3d').get('handover_stage', ''), '')
        self.assertEqual(agyrun.read_state('app-3d').get('handover_id', ''), '')
        self.assertFalse(agyrun.reconcile_done_file('app-3d').exists())

    def test_write_prev_full_streams_large_file_chains_moved_sids_filters_synthetic_and_handles_corrupt_gz(self):
        import tracemalloc
        tdir = paths.projects_dir() / '-Users-x'
        tdir.mkdir(parents=True, exist_ok=True)

        # 1. 大文件流式读写验证：写入 ~8 MB 多轮对话 + 单条 1.2 MB 超长消息，峰值内存远低于整文件大小，且超长消息一字不漏
        big_sid = '11111111-2222-4333-8444-555555555551'
        huge_single_msg = '超长单条核对明细开头_' + ('明细逐条核查的记录ABCD1234_' * 45000) + '_超长单条核对明细结尾'
        big_path = tdir / (big_sid + '.jsonl')
        with open(str(big_path), 'w', encoding='utf-8') as bf:
            for i in range(1800):
                row = {'type': 'user' if i % 2 == 0 else 'assistant',
                       'timestamp': '2026-12-15T00:00:00Z',
                       'message': {'content': ('第%04d轮流水记录_' % i) + ('数据行内容_' * 400)}}
                bf.write(json.dumps(row, ensure_ascii=False) + '\n')
            # 穿插合成限额假消息与 API 报错假消息：应当被过滤
            bf.write(json.dumps({'type': 'assistant', 'isApiErrorMessage': True,
                                 'message': {'model': '<synthetic>', 'content': 'API_ERROR_SYNTHETIC_NOISE'}}) + '\n')
            bf.write(json.dumps({'type': 'user', 'isCompactSummary': True, 'timestamp': '2026-12-16T00:00:00Z',
                                 'message': {'content': '前序 1800 轮系统自动压缩摘要'}}) + '\n')
            bf.write(json.dumps({'type': 'user', 'timestamp': '2026-12-16T00:01:00Z',
                                 'message': {'content': huge_single_msg}}, ensure_ascii=False) + '\n')

        file_bytes = big_path.stat().st_size
        self.assertGreater(file_bytes, 8 * 1024 * 1024)
        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            out_big = agyrun.write_prev_full('food', big_sid)
            _, peak_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        self.assertIsNotNone(out_big)
        # 若全量攒进 turns 再 join，峰值内存会超过 2 * file_bytes（>16 MB）；逐行流式写峰值仅取决于单条超长消息（< 6 MB）
        self.assertLess(peak_bytes, 6 * 1024 * 1024, 'write_prev_full 未流式读写，峰值内存 %d 字节' % peak_bytes)
        big_out_txt = out_big.read_text(encoding='utf-8')
        self.assertIn(huge_single_msg, big_out_txt)
        self.assertNotIn('API_ERROR_SYNTHETIC_NOISE', big_out_txt)
        self.assertIn('历史压缩摘要', big_out_txt)

        # 2. 按 ← 转到后台的前序会话链（old_sids -> continued-in -> 当前 sid，且当前新 sid 尚未产生 .jsonl）：照样完整导出前序历史
        old_moved_sid = '22222222-3333-4444-8555-666666666661'
        cur_moved_sid = '22222222-3333-4444-8555-666666666662'
        (tdir / (old_moved_sid + '.jsonl')).write_text(
            json.dumps({'type': 'user', 'message': {'content': '转后台前窗口里的关键约定：钠含量按 mg 计'}}, ensure_ascii=False) + '\n'
            + json.dumps({'type': 'continued-in', 'sessionId': old_moved_sid, 'continuedInSessionId': cur_moved_sid}) + '\n',
            encoding='utf-8',
        )
        roster.update(lambda d: roster.by_id(d, 'study').update(sid=cur_moved_sid, old_sids=[old_moved_sid]))
        out_chain = agyrun.write_prev_full('study', cur_moved_sid)
        self.assertIsNotNone(out_chain)
        self.assertIn('转后台前窗口里的关键约定：钠含量按 mg 计', out_chain.read_text(encoding='utf-8'))

        # 3. 损坏或截断的 .jsonl.gz（触发 BadGzipFile / EOFError）：兜住异常返回 None，绝不炸断对齐
        bad_gz_sid = '33333333-4444-4555-8666-777777777771'
        valid_gz_bytes = gzip.compress((json.dumps({'type': 'user', 'message': {'content': '半截压缩'}}) + '\n').encode('utf-8'))
        (tdir / (bad_gz_sid + '.jsonl.gz')).write_bytes(valid_gz_bytes[:-6])   # 截断尾部触发 EOFError
        self.assertIsNone(agyrun.write_prev_full('tob', bad_gz_sid))
        self.assertFalse(agyrun.prev_full_file('tob').exists())

    def test_r1_5_write_prev_full_skips_deeply_nested_recursion_error_line(self):
        tdir = paths.projects_dir() / '-Users-x'
        tdir.mkdir(parents=True, exist_ok=True)
        sid = '44444444-5555-4666-8777-888888888881'
        deep_bad = '[' * 100000 + ']' * 100000
        (tdir / (sid + '.jsonl')).write_text(
            json.dumps({'type': 'user', 'message': {'content': '深层坏行之前的关键约定'}}, ensure_ascii=False) + '\n'
            + deep_bad + '\n'
            + json.dumps({'type': 'assistant', 'message': {'content': '深层坏行之后仍正常导出'}}, ensure_ascii=False) + '\n',
            encoding='utf-8',
        )
        out = agyrun.write_prev_full('food', sid)
        self.assertIsNotNone(out)
        txt = out.read_text(encoding='utf-8')
        self.assertIn('深层坏行之前的关键约定', txt)
        self.assertIn('深层坏行之后仍正常导出', txt)

    def test_r1_6_claude_transcript_chain_follows_gzipped_predecessors(self):
        tdir = paths.projects_dir() / '-Users-x'
        sub_archive = tdir / 'archive'
        sub_archive.mkdir(parents=True, exist_ok=True)
        sid1 = '55555555-1111-4222-8333-000000000001'
        sid2 = '55555555-1111-4222-8333-000000000002'
        sid3 = '55555555-1111-4222-8333-000000000003'
        sid_fork = '55555555-1111-4222-8333-000000000099'

        # sid1 在二级目录 *.jsonl.gz，接 sid2
        with gzip.open(str(sub_archive / (sid1 + '.jsonl.gz')), 'wt', encoding='utf-8') as gf1:
            gf1.write(json.dumps({'type': 'user', 'message': {'content': '第一棒压缩会话约定：阈值 1.2'}}, ensure_ascii=False) + '\n')
            gf1.write(json.dumps({'type': 'continued-in', 'sessionId': sid1, 'continuedInSessionId': sid2}) + '\n')
        # sid2 在一级目录 *.jsonl.gz，接 sid3
        with gzip.open(str(tdir / (sid2 + '.jsonl.gz')), 'wt', encoding='utf-8') as gf2:
            gf2.write(json.dumps({'type': 'user', 'message': {'content': '第二棒压缩会话约定：阈值 2.4'}}, ensure_ascii=False) + '\n')
            gf2.write(json.dumps({'type': 'continued-in', 'sessionId': sid2, 'continuedInSessionId': sid3}) + '\n')
        # sid_fork 虽曾 continued-in 到 sid3，但之后又在原会话聊过（continued-in 作废）
        with gzip.open(str(tdir / (sid_fork + '.jsonl.gz')), 'wt', encoding='utf-8') as gff:
            gff.write(json.dumps({'type': 'user', 'message': {'content': '作废分叉不应串入'}}, ensure_ascii=False) + '\n')
            gff.write(json.dumps({'type': 'continued-in', 'sessionId': sid_fork, 'continuedInSessionId': sid3}) + '\n')
            gff.write(json.dumps({'type': 'user', 'sessionId': sid_fork, 'message': {'content': '原会话继续聊'}}) + '\n')
        # sid3 当前会话 .jsonl
        (tdir / (sid3 + '.jsonl')).write_text(
            json.dumps({'type': 'user', 'message': {'content': '第三棒当前会话约定：阈值 3.6'}}, ensure_ascii=False) + '\n',
            encoding='utf-8',
        )

        roster.update(lambda d: roster.by_id(d, 'study').update(sid=sid3, old_sids=[sid1, sid2, sid_fork]))
        out = agyrun.write_prev_full('study', sid3)
        self.assertIsNotNone(out)
        txt = out.read_text(encoding='utf-8')
        i1 = txt.find('第一棒压缩会话约定：阈值 1.2')
        i2 = txt.find('第二棒压缩会话约定：阈值 2.4')
        i3 = txt.find('第三棒当前会话约定：阈值 3.6')
        self.assertTrue(0 <= i1 < i2 < i3, txt)
        self.assertNotIn('作废分叉不应串入', txt)

    def test_r1_7_align_and_handoff_write_new_handover_id_before_cleaning_old_reconcile_files(self):
        tdir = paths.projects_dir() / '-Users-x'
        tdir.mkdir(parents=True, exist_ok=True)
        raw_jsonl = '\n'.join(json.dumps(r, ensure_ascii=False) for r in self._sample_records()) + '\n'
        for pid in ('food', 'app'):
            sid = roster.by_id(roster.load(), pid)['sid']
            (tdir / (sid + '.jsonl')).write_text(raw_jsonl, encoding='utf-8')
            post = posts.ensure_post(roster.by_id(roster.load(), pid))
            post.write_text(''.join('## %s\n已填\n' % s for s in posts.SECTIONS), encoding='utf-8')

        for pid in ('food', 'app'):
            agyrun.update_state(pid, handover_stage='reconciling', handover_id='oldbatch0001',
                                handover_at=100.0, reconcile_started_at=105.0)
            agyrun.reconcile_done_file(pid).parent.mkdir(parents=True, exist_ok=True)
            agyrun.reconcile_done_file(pid).write_text(
                json.dumps({'rc': 0, 'out': 'stale', 'handover_id': 'oldbatch0001'}), encoding='utf-8')

        seen_hids_on_clean = []
        orig_prep = agyrun.prepare_handover_files

        def spy_prep_simulates_old_worker(target_pid):
            orig_prep(target_pid)
            cur_hid = agyrun.read_state(target_pid).get('handover_id')
            seen_hids_on_clean.append((target_pid, cur_hid))
            # 模拟旧批次 agy-reconcile 子进程恰在清理刚结束时抢锁写完成标记
            with mock.patch('company.assist.run', return_value=(0, 'ok')):
                agyrun.reconcile_main(target_pid, 'oldbatch0001')

        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == '数据专项组').update(engine='Agy'),
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
        ))
        with mock.patch.object(agyrun, 'prepare_handover_files', side_effect=spy_prep_simulates_old_worker), \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            self.assertEqual(agyrun.align_person('food', now=200.0)[0], 'aligned')
            self.assertEqual(handoff.run('app', force=True)[0], 0)

        self.assertEqual(len(seen_hids_on_clean), 2)
        for target_pid, hid_at_clean in seen_hids_on_clean:
            self.assertNotEqual(hid_at_clean, 'oldbatch0001', target_pid)
            self.assertEqual(hid_at_clean, agyrun.read_state(target_pid).get('handover_id'))
            self.assertFalse(agyrun.reconcile_done_file(target_pid).exists(), target_pid)

        # Agy -> Agy 换班（无新 prev-full，handover_id 置空）：同样先置空 handover_id 再清旧对账文件
        agyrun.update_state('app', handover_stage='reconciling', handover_id='oldbatch0002',
                            handover_at=300.0, reconcile_started_at=305.0)
        agyrun.reconcile_done_file('app').write_text(
            json.dumps({'rc': 0, 'out': 'stale', 'handover_id': 'oldbatch0002'}), encoding='utf-8')
        orig_clean = agyrun.cleanup_reconcile_temp_files
        seen_agy_handoff_hid = []

        def spy_clean_simulates_old_worker(target_pid, keep_hid=''):
            orig_clean(target_pid, keep_hid=keep_hid)
            seen_agy_handoff_hid.append(agyrun.read_state(target_pid).get('handover_id'))
            with mock.patch('company.assist.run', return_value=(0, 'ok')):
                agyrun.reconcile_main(target_pid, 'oldbatch0002')

        with mock.patch.object(agyrun, 'cleanup_reconcile_temp_files', side_effect=spy_clean_simulates_old_worker), \
                mock.patch.object(ext, 'start_detached', return_value=4242):
            self.assertEqual(handoff.run('app', force=True)[0], 0)
        self.assertEqual(seen_agy_handoff_hid, [''])
        self.assertFalse(agyrun.reconcile_done_file('app').exists())

    def test_r3_imp1_transcript_and_stream_json_loads_catch_recursion_error(self):
        from company import agy, resume, status
        tdir = paths.projects_dir() / '-Users-x'
        tdir.mkdir(parents=True, exist_ok=True)
        sid = '66666666-5555-4666-8777-888888888881'
        deep_bad = '{"type":"assistant","usage":' + '[' * 5000 + ']' * 5000 + '}'
        (tdir / (sid + '.jsonl')).write_text(
            json.dumps({
                'type': 'user',
                'timestamp': '2026-12-16T10:00:00Z',
                'message': {'content': '深层嵌套前的问题'},
            }, ensure_ascii=False) + '\n'
            + json.dumps({
                'type': 'assistant',
                'uuid': 'u-ok-1',
                'timestamp': '2026-12-16T10:01:00Z',
                'message': {
                    'model': 'claude-fable-5-2',
                    'usage': {'input_tokens': 120, 'cache_read_input_tokens': 30},
                    'content': [{'type': 'text', 'text': '深层嵌套前的回答'}],
                },
            }, ensure_ascii=False) + '\n'
            + deep_bad + '\n',
            encoding='utf-8',
        )

        # 1. _extract_claude_dialogue / write_prev_tail 跳过深层嵌套坏行
        tail_out = agyrun.write_prev_tail('food', sid, old_engine='Claude')
        self.assertIsNotNone(tail_out)
        tail_txt = tail_out.read_text(encoding='utf-8')
        self.assertIn('深层嵌套前的问题', tail_txt)
        self.assertIn('深层嵌套前的回答', tail_txt)

        # 2. status.last_active / status.context_tokens / resume.limit_event 均跳过深层嵌套坏行
        self.assertIsNotNone(status.last_active(sid))
        self.assertEqual(status.context_tokens(sid), 150)
        self.assertIsNone(resume.limit_event(sid))

        # 3. ext.agy_stream_turn(handle_line) + agyrun.run_loop(on_line) + agy.parse_result 也接住 RecursionError
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == '数据专项组').update(engine='Agy'),
            roster.by_id(d, 'food').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000661'),
        ))
        self.fake('agy_conv_list', 'Saved conversations: 0\n')
        stream_payload = '\n'.join([
            deep_bad,
            json.dumps({'event': 'result', 'result': {
                'conversation_id': '5b140000-1111-4222-8333-000000000661',
                'status': 'SUCCESS', 'response': '流式正常完成', 'denied_actions': [],
            }}),
        ]) + '\n'
        self.fake('agy_stream', stream_payload)
        mail.enqueue('food', '测试流式深层嵌套坏行', sender='老板', now=100.0)
        self.assertEqual(agyrun.run_loop('food', now=110.0), 0)
        self.assertEqual(mail.pending_mails('food'), [])
        ok_p, body_p = agy.parse_result(deep_bad + '\n', '', 0)
        self.assertFalse(ok_p)
        self.assertIn('不是合法 JSON', body_p)





