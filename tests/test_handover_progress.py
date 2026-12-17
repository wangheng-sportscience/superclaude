"""任务单 E 单测：Claude → Agy 交接三步进度只读查询、任务栏状态显示、对话位进度条及热路径零额外扫盘。"""
import fcntl
import json
import os
from pathlib import Path
from unittest import mock

from company import agyrun, ext, handoff, layout, mail, pane, paths, posts, render, roster, status, tui
from tests.helpers import Case

AGY_SID = '5b140000-1111-4222-8333-000000000e01'


class TestHandoverProgress(Case):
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

    def _write_claude_transcript(self, sid: str):
        tdir = paths.projects_dir() / '-Users-x'
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / (sid + '.jsonl')).write_text(
            json.dumps({'type': 'user', 'timestamp': '2026-12-16T01:00:00Z',
                        'message': {'content': '交接前约定：同步周期固定 15 分钟'}}, ensure_ascii=False) + '\n'
            + json.dumps({'type': 'assistant', 'timestamp': '2026-12-16T01:01:00Z',
                          'message': {'content': '收到，已写入配置说明。'}}, ensure_ascii=False) + '\n',
            encoding='utf-8',
        )

    def test_handover_progress_full_lifecycle_and_boundaries(self):
        # 1. 未在交接中（无 state.json / 空 state / 无旧对话记录的 Claude->Agy 接替）：均返回 None
        self.assertIsNone(agyrun.handover_progress('tob', now=100.0))
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'ToB 业务部').update(engine='Agy'))
        self.assertEqual(agyrun.align_person('tob', now=100.0)[0], 'aligned')
        # 无旧对话时不走三步对账，即便问候信来自「系统交接」也不得误判为第 3 步补漏
        self.assertEqual(mail.pending_mails('tob')[0][1]['from'], '系统交接')
        self.assertIsNone(agyrun.handover_progress('tob', now=110.0))

        # 2. 有旧对话的 Claude -> Agy 完整三步流转 -> 完成归 None
        food_sid = roster.by_id(roster.load(), 'food')['sid']
        self._write_claude_transcript(food_sid)
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == '数据专项组').update(engine='Agy'))
        self.assertEqual(agyrun.align_person('food', now=100.0)[0], 'aligned')

        # 第 1 步：wait_turn -> 读旧对话写清单
        self.assertEqual(agyrun.handover_progress('food', now=145.0), (1, 3, '读旧对话写清单', 45))

        def fake_turn(prompt, cwd, model, timeout, sid=None, on_line=None):
            if on_line:
                on_line(json.dumps({'event': 'init', 'conversation_id': AGY_SID}) + '\n')
                on_line(json.dumps({'event': 'result', 'result': {
                    'conversation_id': AGY_SID, 'status': 'SUCCESS', 'response': '已完成本轮', 'denied_actions': [],
                }}) + '\n')
            return 0, False, ''

        with mock.patch.object(ext, 'agy_stream_turn', side_effect=fake_turn), \
                mock.patch.object(ext, 'start_detached', return_value=5001):
            self.assertEqual(agyrun.run_loop('food', now=160.0), 0)

        # 第 2 步：reconciling -> DeepSeek 对账（起点仍为 handover_at=100.0）
        self.assertEqual(agyrun.handover_progress('food', now=352.0), (2, 3, 'DeepSeek 对账', 252))

        hid = agyrun.read_state('food')['handover_id']
        raw_out = agyrun.reconcile_raw_out_file('food', hid)
        raw_out.write_text('漏记了同步周期 15 分钟。\n', encoding='utf-8')
        agyrun.reconcile_done_file('food').write_text(
            json.dumps({'rc': 0, 'out': str(raw_out), 'handover_id': hid}), encoding='utf-8')
        self.assertEqual(agyrun.advance_handover('food', now=360.0), '')

        # 第 3 步（待送）：handover_stage 已清空，信箱顶层有 kind=handover & from=系统交接 -> 补漏
        self.assertEqual(agyrun.read_state('food').get('handover_stage', ''), '')
        self.assertEqual(agyrun.handover_progress('food', now=410.0), (3, 3, '补漏', 310))

        # 第 3 步（正在送）：信件挪入 doing/ 期间仍识别为 3/3 补漏
        pending_file = mail.pending_mails('food')[0][0]
        doing_file = mail.move_mail(pending_file, 'doing')
        self.assertIsNotNone(doing_file)
        self.assertEqual(agyrun.handover_progress('food', now=430.0), (3, 3, '补漏', 330))
        mail.move_mail(doing_file, '')

        # 第 3 步信处理完 = 交接完成 -> 返回 None，且 handover_at 清零
        with mock.patch.object(ext, 'agy_stream_turn', side_effect=fake_turn):
            self.assertEqual(agyrun.run_loop('food', now=450.0), 0)
        self.assertIsNone(agyrun.handover_progress('food', now=455.0))
        self.assertEqual(agyrun.read_state('food').get('handover_at'), 0.0)

        # 3. handoff.run 的 Claude -> Agy 走同一套进度；Agy -> Agy 不显示交接进度
        app_sid = roster.by_id(roster.load(), 'app')['sid']
        self._write_claude_transcript(app_sid)
        post = posts.ensure_post(roster.by_id(roster.load(), 'app'))
        post.write_text(''.join('## %s\n已填\n' % s for s in posts.SECTIONS), encoding='utf-8')
        roster.update(lambda d: next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'))
        with mock.patch.object(ext, 'start_detached', return_value=5002):
            rc_h, msg_h = handoff.run('app', force=True)
        self.assertEqual(rc_h, 0, msg_h)
        h_at_app = agyrun.read_state('app')['handover_at']
        self.assertEqual(agyrun.handover_progress('app', now=h_at_app + 12.0), (1, 3, '读旧对话写清单', 12))

        # Agy -> Agy 换班：新会话直接接手，无三步等待
        roster.update(lambda d: roster.by_id(d, 'app').update(sid='5b140000-1111-4222-8333-000000000e03'))
        with mock.patch.object(ext, 'start_detached', return_value=5003):
            rc_aa, msg_aa = handoff.run('app', force=True)
        self.assertEqual(rc_aa, 0, msg_aa)
        self.assertIsNone(agyrun.handover_progress('app', now=h_at_app + 20.0))

        # 4. 超过 HANDOVER_MAX_AGE 视为不在交接中，且只读不改 state.json
        agyrun.update_state('app', handover_stage='reconciling', handover_id='hidmax', handover_at=1000.0)
        before_raw = agyrun._state_path('app').read_text(encoding='utf-8')
        self.assertEqual(agyrun.handover_progress('app', now=1000.0 + agyrun.HANDOVER_MAX_AGE),
                         (2, 3, 'DeepSeek 对账', agyrun.HANDOVER_MAX_AGE))
        self.assertIsNone(agyrun.handover_progress('app', now=1000.0 + agyrun.HANDOVER_MAX_AGE + 1))
        self.assertEqual(agyrun._state_path('app').read_text(encoding='utf-8'), before_raw)

    def test_taskbar_status_of_and_render_line_during_handover(self):
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=AGY_SID, expect_at=1000.0),
        ))
        app = roster.by_id(roster.load(), 'app')

        # 1. 不到 1 分钟写秒；满 1 分钟按分钟取整；即便超过汇报宽限期也不报「没交汇报」
        agyrun.update_state('app', handover_stage='wait_turn', handover_id='hid1', handover_at=1000.0)
        with mock.patch.object(agyrun.time, 'time', return_value=1018.0):
            self.assertEqual(agyrun.status_of(app, None), ('busy', '交接 1/3 · 18s'))
        with mock.patch.object(agyrun.time, 'time', return_value=1060.0):
            self.assertEqual(agyrun.status_of(app, None), ('busy', '交接 1/3 · 1m'))

        # 2. 2/3 · 4m（4m12s 取整为 4m），且渲染成任务栏行带转圈符号、宽度精确等于 layout.SIDE
        agyrun.update_state('app', handover_stage='reconciling', handover_id='hid1', handover_at=1000.0)
        with mock.patch.object(agyrun.time, 'time', return_value=1252.0):
            self.assertEqual(agyrun.status_of(app, None), ('busy', '交接 2/3 · 4m'))
            rows = render.build_rows(roster.people(roster.load()), {'by_sid': {}, 'all': []}, {})
        app_row = next(r for r in rows if r.get('pid') == 'app')
        self.assertEqual((app_row['cat'], app_row['right']), ('busy', '交接 2/3 · 4m'))
        rendered_plain = render.plain(render.render_line(app_row, layout.SIDE, 'zongkong', False, tick=0))
        self.assertEqual(render.dw(rendered_plain), layout.SIDE)
        self.assertIn('⠋', rendered_plain)
        self.assertIn('交接 2/3 · 4m', rendered_plain)

        # 3. 拿着运行锁（is_busy=True）时，交接文字优先于其它 busy 文字（「在忙」）
        mail.purge_residual('app')
        mail.enqueue('app', '【交接对账】请补漏', sender='系统交接', kind='handover', now=1260.0)
        agyrun.update_state('app', handover_stage='', handover_id='', handover_at=1000.0)
        lp = agyrun._lock_path('app')
        lp.parent.mkdir(parents=True, exist_ok=True)
        with open(str(lp), 'a') as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.object(agyrun.time, 'time', return_value=1305.0):
                self.assertEqual(agyrun.status_of(app, None), ('busy', '交接 3/3 · 5m'))

    def test_pane_plan_handover_progress_bar_both_busy_and_idle_and_width_scaling(self):
        roster.update(lambda d: (
            next(x for x in d['depts'] if x['name'] == 'App 开发部').update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=AGY_SID),
        ))
        app = roster.by_id(roster.load(), 'app')
        snap = {'by_sid': {}, 'all': []}

        # 1. 不忙说明页：size=(57, 40) 恰好 20 格，2/3 填充 (1 + 0.5)/3 = 10 格实心 + 10 格空心
        agyrun.update_state('app', handover_stage='reconciling', handover_id='hid2', handover_at=1000.0)
        with mock.patch.object(agyrun.time, 'time', return_value=1252.0):
            lines_20, argv, up = pane.plan(app, snap, None, size=(57, 40))
        self.assertEqual((argv, up), (ext.argv_agy_open('app', wait=True), False))
        self.assertEqual(render.plain(lines_20[0]), '交接中 ██████████░░░░░░░░░░ 2/3 DeepSeek 对账 · 4m12s')
        self.assertEqual(render.plain(lines_20[1]), '旧对话已导出，新一任读完、DeepSeek 对完、补完漏就接手完成；期间别给它派新活。')
        self.assertIn('这是一个 Agy 岗位会话，现在的状态：交接 2/3 · 4m。', '\n'.join(lines_20))

        # 2. 宽窗口最长 30 格，窄窗口随宽度缩放；1/3 -> 5/30，2/3 -> 15/30，3/3 -> 25/30
        with mock.patch.object(agyrun.time, 'time', return_value=1252.0):
            lines_wide, _, _ = pane.plan(app, snap, None, size=(120, 40))
            lines_narrow, _, _ = pane.plan(app, snap, None, size=(48, 40))
        p_wide = render.plain(lines_wide[0])
        p_narrow = render.plain(lines_narrow[0])
        self.assertEqual((p_wide.count('█'), p_wide.count('░')), (15, 15))
        self.assertEqual(p_narrow.count('█') + p_narrow.count('░'), 11)

        # 3. 忙说明页（is_busy=True）：最上面同样有这两行，且刷新时随步骤和时间变化
        agyrun.update_state('app', handover_stage='wait_turn', handover_id='hid2', handover_at=1000.0)
        tlog = paths.agy_state_dir('app') / 'turns.log'
        tlog.parent.mkdir(parents=True, exist_ok=True)
        tlog.write_text('正在读取 prev-full.md\n', encoding='utf-8')
        lp = agyrun._lock_path('app')
        with open(str(lp), 'a') as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.object(agyrun.time, 'time', return_value=1025.0):
                _, busy_lines_1, _, _, _ = pane._screen('app', size=(100, 40))
            p_step1 = render.plain(busy_lines_1[0])
            self.assertEqual((p_step1.count('█'), p_step1.count('░')), (5, 25))
            self.assertTrue(p_step1.endswith(' 1/3 读旧对话写清单 · 25s'), p_step1)
            self.assertEqual(render.plain(busy_lines_1[1]),
                             '旧对话已导出，新一任读完、DeepSeek 对完、补完漏就接手完成；期间别给它派新活。')
            self.assertIn('这是一个 Agy 会话，正在后台跑一轮（交接 1/3 · 25s）。', '\n'.join(busy_lines_1))
            self.assertIn('  正在读取 prev-full.md', busy_lines_1)

            # 推进到第 3 步补漏并再次刷新 _screen：进度条与耗时跟着变
            mail.enqueue('app', '【交接对账】补漏项', sender='系统交接', kind='handover', now=1300.0)
            agyrun.update_state('app', handover_stage='', handover_id='', handover_at=1000.0)
            with mock.patch.object(agyrun.time, 'time', return_value=1305.0):
                _, busy_lines_3, _, _, _ = pane._screen('app', size=(100, 40))
            p_step3 = render.plain(busy_lines_3[0])
            self.assertEqual((p_step3.count('█'), p_step3.count('░')), (25, 5))
            self.assertTrue(p_step3.endswith(' 3/3 补漏 · 5m05s'), p_step3)

        # 信挪入 done/ 交接完成后再刷新：顶部两行消失
        for f_p, _ in mail.pending_mails('app'):
            mail.move_mail(f_p, 'done')
        with mock.patch.object(agyrun.time, 'time', return_value=1310.0):
            _, done_lines, _, _, _ = pane._screen('app', size=(100, 40))
        self.assertNotIn('交接中 ', '\n'.join(render.plain(x) for x in done_lines))

    def test_perf_not_in_handover_does_not_call_pending_mails_or_touch_mailbox(self):
        roster.update(lambda d: (
            d.update(engine='Agy'),
            roster.by_id(d, 'app').update(engine='Agy', sid=AGY_SID),
            roster.by_id(d, 'food').update(engine='Agy', sid='5b140000-1111-4222-8333-000000000e02'),
        ))
        agyrun.update_state('app', last_state='ok', handover_stage='', handover_at=0.0)
        mail.enqueue('app', '普通待办工作信', sender='老板', now=100.0)
        app = roster.by_id(roster.load(), 'app')
        food = roster.by_id(roster.load(), 'food')

        mail_root = paths.mail_dir('_').parent
        orig_read_text = Path.read_text
        state_reads = []
        mail_reads = []

        def spy_read_text(self_path, *a, **kw):
            if self_path == agyrun._state_path('app'):
                state_reads.append(self_path)
            if mail_root in self_path.parents:
                mail_reads.append(self_path)
            return orig_read_text(self_path, *a, **kw)

        with mock.patch.object(mail, 'pending_mails', wraps=mail.pending_mails) as spy_pending, \
                mock.patch.object(mail, '_pending_unlocked', wraps=mail._pending_unlocked) as spy_unlocked, \
                mock.patch.object(Path, 'read_text', spy_read_text):
            self.assertIsNone(agyrun.handover_progress('app', now=200.0))
            self.assertIsNone(agyrun.handover_progress('food', now=200.0))
            state_reads.clear()
            self.assertEqual(agyrun.status_of(app, None), ('idle', '空闲'))
            self.assertEqual(len(state_reads), 1)   # 空闲时复用同一份 state，0 次额外读取
            self.assertEqual(agyrun.status_of(food, None), ('idle', '空闲'))
            with mock.patch.object(agyrun, 'is_busy', return_value=True):
                state_reads.clear()
                self.assertEqual(agyrun.status_of(app, None), ('busy', '在忙'))
                self.assertEqual(len(state_reads), 0)   # 命中 paths.cached_json，不再重复读盘
            self.assertEqual(spy_pending.call_count, 0)
            self.assertEqual(spy_unlocked.call_count, 0)
            self.assertEqual(mail_reads, [])

        # 第 3 步补漏期间：只读扫描按信箱目录 mtime 缓存，目录未变时连续每秒刷新不再重读信件 JSON，也不建 .mail.lock
        mail.enqueue('food', '【交接对账】对账没做成，以 prev-full.md 为准自己核', sender='系统交接', kind='handover', now=210.0)
        (paths.mail_dir('food') / '.mail.lock').unlink(missing_ok=True)
        agyrun.update_state('food', handover_stage='', handover_at=150.0)
        with mock.patch.object(mail, 'pending_mails', wraps=mail.pending_mails) as spy_p3, \
                mock.patch.object(Path, 'read_text', spy_read_text):
            mail_reads.clear()
            self.assertEqual(agyrun.handover_progress('food', now=220.0), (3, 3, '补漏', 70))
            first_mail_reads = len(mail_reads)
            self.assertEqual(first_mail_reads, 1)
            for dt in range(5):
                self.assertEqual(agyrun.handover_progress('food', now=221.0 + dt), (3, 3, '补漏', 71 + dt))
            self.assertEqual(len(mail_reads), first_mail_reads)
            self.assertEqual(spy_p3.call_count, 0)
        self.assertFalse((paths.mail_dir('food') / '.mail.lock').exists())
