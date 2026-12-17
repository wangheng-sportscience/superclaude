"""任务单 D 单测：覆盖任务栏七处界面改动与 bottom_height / bottom_lines 全组合高度一致性。"""
import json
import re
import time

from company import agyrun, org, paths, render, roster, status, takeover, tui
from tests.helpers import Case

FILL_RE = re.compile(r'\x1b\[38;2;([0-9;]+)m█')


class TestTaskD(Case):
    def setUp(self):
        super().setUp()
        self.fake('agents.json', '[]')
        self.fake('ps.txt', '')
        paths.usage_file().write_text('{}', encoding='utf-8')
        roster.load()

    def _put_two_orgs(self, now, two=True):
        orgs = {
            'team': {
                'name': '某团队', 'type': 'claude_team', 'tier': 'default_claude_max_5x',
                'five': [1, now + 2 * 3600 + 600], 'week': [94, now + 5 * 86400 + 5 * 3600], 'seen_at': now,
            },
        }
        if two:
            orgs['personal'] = {
                'name': 'me@example.com', 'type': 'claude_max', 'tier': 'default_claude_max_20x',
                'five': [0, now + 4 * 3600 + 120], 'week': [100, now + 2 * 86400 + 5 * 3600], 'seen_at': now - 30,
            }
        st = {'uuid': 'team', 'name': '某团队', 'type': 'claude_team', 'tier': 'default_claude_max_5x',
              'switched_at': None, 'orgs': orgs}
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        paths.org_state_file().write_text(json.dumps(st, ensure_ascii=False), encoding='utf-8')
        paths.usage_file().write_text(json.dumps({'rate_limits': {
            'five_hour': {'used_percentage': 1, 'resets_at': now + 2 * 3600 + 600},
            'seven_day': {'used_percentage': 94, 'resets_at': now + 5 * 86400 + 5 * 3600},
        }}), encoding='utf-8')
        return st

    def _put_agy_and_grok(self, now, grok_5h=False):
        iso = lambda ts: time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(ts))
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        paths.agy_usage_file().write_text(json.dumps({
            'fetched_at': now - 20,
            'usage': {
                'gemini': {
                    'five_hour': {'percent': 18, 'reset': iso(now + 2400)},
                    'weekly': {'percent': 35, 'reset': iso(now + 2 * 86400)},
                },
                '3p': {
                    'five_hour': {'percent': 12, 'reset': iso(now + 3600)},
                    'weekly': {'percent': 88, 'reset': iso(now + 3 * 86400)},
                },
            },
        }), encoding='utf-8')
        g_usage = {'weekly': {'percent': 16, 'reset': iso(now + 5 * 86400 + 5 * 3600)}}
        if grok_5h:
            g_usage['five_hour'] = {'percent': 25, 'reset': iso(now + 5400)}
        paths.grok_usage_file().write_text(json.dumps({'fetched_at': now - 20, 'usage': g_usage}), encoding='utf-8')

    def test_1_agy_lower_progress_bars_durations_and_colors(self):
        now = 1797400000.0
        st = self._put_two_orgs(now, two=True)
        self._put_agy_and_grok(now, grok_5h=False)
        lim = render.read_limits()
        grok = render.read_helper_limits(now, with_resets=True)['grok']

        raw = render.agy_lower_lines(lim, st, grok, 36, now)
        lines = [render.plain(x) for x in raw]
        # 分界线 1 + 团队×5 两行 + 个人×20 两行 + Grok 一行 = 6 行
        self.assertEqual(len(lines), 6)
        self.assertEqual([render.dw(x) for x in lines], [36] * 6)
        self.assertTrue(all(x.endswith(' ') for x in lines))

        # Claude 账号显示为 Claude×5 / Claude×20（不带 Max）；名字只在第一行，第二行名字列留空对齐
        for w in (36, 44):
            w_lines = [render.plain(x) for x in render.agy_lower_lines(lim, st, grok, w, now)]
            for ln in w_lines:
                self.assertNotIn('Max', ln)
        self.assertTrue(lines[1].startswith(' Claude×5  5h '), lines[1])
        self.assertTrue(lines[2].startswith('           Wk '), lines[2])
        self.assertTrue(lines[3].startswith(' Claude×20 5h '), lines[3])
        self.assertTrue(lines[4].startswith('           Wk '), lines[4])
        self.assertTrue(lines[5].startswith(' Grok      Wk '), lines[5])

        # 全部写剩余时长 fmt_left，不写 MM-DD 日期；5h 也写时长
        self.assertIn('2h10m', lines[1])
        self.assertIn('5d5h', lines[2])
        self.assertIn('4h02m', lines[3])
        self.assertIn('2d5h', lines[4])
        self.assertIn('5d5h', lines[5])
        self.assertNotIn(time.strftime('%m-%d', time.localtime(now + 5 * 86400 + 5 * 3600)), '\n'.join(lines))

        # 过了重置时刻写「已重置」并按 0%；没有重置时刻就不写时长
        edge_rows = [render.plain(x) for x in render.account_lines([
            ('Claude×5', (75, now - 10), (40, None)),
            ('个人', (20, now + 720), (10, now + 90000)),
        ], 36, now)]
        self.assertEqual(len(edge_rows), 4)
        self.assertIn('0%', edge_rows[0])
        self.assertIn('已重置', edge_rows[0])
        self.assertTrue(edge_rows[1].rstrip().endswith('40%'), edge_rows[1])
        self.assertIn('12m', edge_rows[2])
        self.assertIn('1d1h', edge_rows[3])

        # 进度条填充色各不相同；>=85% 百分比数字仍显示 hot 告警色
        filled_raw = render.account_lines([
            ('团队×5', (30, now + 3600), (94, now + 86400)),
            ('个人×20', (30, now + 3600), (100, now + 86400)),
            ('Grok', (25, now + 3600), (16, now + 86400)),
        ], 36, now)
        bar_rgbs = [FILL_RE.search(r).group(1) for r in filled_raw]
        self.assertEqual(len(bar_rgbs), 6)
        self.assertEqual(len(set(bar_rgbs)), 6, bar_rgbs)
        self.assertIn('\x1b[38;2;%sm  94%%' % render.FG['hot'], filled_raw[1])
        self.assertIn('\x1b[38;2;%sm 100%%' % render.FG['hot'], filled_raw[3])

    def test_2_agy_other_bucket_two_row_progress_bars_and_distinct_colors(self):
        now = 1797400000.0
        self._put_two_orgs(now, two=True)
        self._put_agy_and_grok(now, grok_5h=False)
        h_lim = render.read_helper_limits(now, with_resets=True)

        # 默认模型属于 gemini：上方 3P 两行进度条
        up_raw = render.agy_lines(h_lim['agy'], 36, now, extra=True)
        up = [render.plain(x) for x in up_raw]
        self.assertEqual(len(up), 5)
        self.assertEqual([render.dw(x) for x in up], [36] * 5)
        self.assertEqual(up[0].strip(), 'Agy · Gemini')
        self.assertTrue(up[3].startswith(' 3P 5h '), up[3])
        self.assertTrue(up[4].startswith('    Wk '), up[4])
        self.assertIn('12%', up[3]); self.assertIn('1h00m', up[3])
        self.assertIn('88%', up[4]); self.assertIn('3d0h', up[4])
        self.assertIn('\x1b[38;2;%sm  88%%' % render.FG['hot'], up_raw[4])

        # 3P 两条填充色互不相同，且与上方宽进度条、下方各账号进度条均不同
        tp_rgbs = [FILL_RE.search(up_raw[3]).group(1), FILL_RE.search(up_raw[4]).group(1)]
        self.assertNotEqual(tp_rgbs[0], tp_rgbs[1])
        low_raw = render.agy_lower_lines(render.read_limits(), org.cached(), h_lim['grok'], 36, now)
        low_rgbs = [FILL_RE.search(r).group(1) for r in low_raw[1:] if FILL_RE.search(r)]
        self.assertTrue(set(tp_rgbs).isdisjoint(set(low_rgbs)), (tp_rgbs, low_rgbs))

        # 切到 3P 默认模型：另一桶两行名字列写 Gemini（不是 Gem）
        paths.agy_settings_file().write_text(json.dumps({'model': 'Claude Opus 5.5 (High)'}), encoding='utf-8')
        up_3p = [render.plain(x) for x in render.agy_lines(h_lim['agy'], 36, now, extra=True)]
        self.assertEqual(len(up_3p), 5)
        self.assertEqual(up_3p[0].strip(), 'Agy · 3P')
        self.assertTrue(up_3p[3].startswith(' Gemini 5h '), up_3p[3])
        self.assertTrue(up_3p[4].startswith('        Wk '), up_3p[4])

    def test_3_switchback_removed_and_fixed_italic_tip_shown_at_bottom(self):
        self.assertFalse(hasattr(tui, 'SWITCHBACK_HINT_WINDOW'))
        st = tui.State(me='zongkong', size=(36, 30))
        self.assertFalse(hasattr(st, 'claude_recovered_at'))

        now = 1797400000.0
        self._put_two_orgs(now, two=False)
        self._put_agy_and_grok(now)

        # Agy 模式下 Claude 额度充足也不再出「Claude 已恢复」，但按两次 T 仍可切回 claude
        roster.update(lambda d: d.update(engine='Agy'))
        tui.refresh(st)
        self.assertEqual(tui.bottom_notice(st, now=now), '')
        self.assertEqual(tui.on_event(st, ('key', 'takeover'), now=now), [])
        self.assertIn('再按一次 T 确认', tui.bottom_notice(st, now=now + 1))
        self.assertEqual(tui.on_event(st, ('key', 'takeover'), now=now + 2), [('takeover', 'claude')])

        # Claude 模式下长时间满额仍保留真告警，且写大写 Agy
        roster.update(lambda d: d.update(engine='Claude'))
        paths.usage_file().write_text(json.dumps({'rate_limits': {
            'five_hour': {'used_percentage': 98, 'resets_at': now + 7200},
            'seven_day': {'used_percentage': 40, 'resets_at': now + 86400},
        }}), encoding='utf-8')
        paths.claude_config().write_text(json.dumps({'oauthAccount': {
            'organizationUuid': 'team', 'organizationName': '某团队', 'organizationType': 'claude_team',
        }}), encoding='utf-8')
        org.observe(now + 10, render.read_limits())
        tui.refresh(st)
        self.assertEqual(tui.bottom_notice(st, now=now + 10), 'Claude 满额 · 按 T 接替到 Agy')

        # h >= 24 时两种模式最底下一行都固定是斜体暗色「 按 T 全员切换 Claude ⇄ Agy」，窄宽截断不换行；h < 24 不显示
        for eng in ('Claude', 'Agy'):
            st.top_engine = eng
            lines = tui.bottom_lines(st, 36, 24, now + 10)
            last = lines[-1]
            self.assertIn('\x1b[3m', last)
            self.assertIn(render.FG['dim'], last)
            self.assertEqual(render.plain(last), render.pad(' 按 T 全员切换 Claude ⇄ Agy', 36))
            narrow_last = tui.bottom_lines(st, 14, 24, now + 10)[-1]
            self.assertNotIn('\n', narrow_last)
            self.assertEqual(render.dw(render.plain(narrow_last)), 14)
            short_lines = [render.plain(x) for x in tui.bottom_lines(st, 36, 23, now + 10)]
            self.assertFalse(any('全员切换' in x for x in short_lines))

    def test_4_drop_all_sessions_and_add_person_rows(self):
        st = tui.State(me='agy', size=(36, 40))
        tui.refresh(st)
        texts = [r.get('text', '') for r in st.rows]
        kinds = [r['kind'] for r in st.rows]
        self.assertNotIn('全部会话', texts)
        self.assertFalse(any('加人' in t for t in texts))
        self.assertNotIn('jump', kinds)
        self.assertNotIn('outside', kinds)
        self.assertNotIn('jump', tui.CLICKABLE)
        self.assertNotEqual(st.rows[-1]['kind'], 'blank')

        # N > 0 时「任务栏以外还有 N 个在等你」照旧显示、照旧可点
        rows_wait = render.build_rows(st.people, {'by_sid': {}, 'all': []}, {}, outside=2)
        self.assertEqual(rows_wait[-2]['kind'], 'blank')
        self.assertEqual(rows_wait[-1]['kind'], 'outside')
        self.assertEqual(rows_wait[-1]['text'], '任务栏以外还有 2 个在等你')
        st.rows = rows_wait
        y = len(rows_wait)
        self.assertEqual(tui.on_event(st, ('click', 5, y)), [('goto', '_outside')])

    def test_5_dept_and_person_engine_badges_icons_and_narrow_truncation(self):
        people = [
            {'id': 'zongkong', 'dept': '', 'name': '总裁办公室', 'role': 'console', 'engine': 'Claude'},
            {'id': 'tob', 'dept': 'ToB 业务部', 'name': 'leader', 'role': 'leader', 'engine': 'Agy'},
            {'id': 'tob-2', 'dept': 'ToB 业务部', 'name': '后端', 'role': 'staff', 'engine': 'Agy'},
            {'id': 'tob-3', 'dept': 'ToB 业务部', 'name': '算法', 'role': 'staff', 'engine': 'Claude'},
            {'id': 'nl-1', 'dept': '无主管组', 'name': '甲员', 'role': 'staff', 'engine': 'Agy'},
            {'id': 'nl-2', 'dept': '无主管组', 'name': '乙员', 'role': 'staff', 'engine': 'Claude'},
        ]
        rows = render.build_rows(people, {'by_sid': {}, 'all': []}, {})
        rendered = [render.render_line(r, 36, None, False) for r in rows if r['kind'] != 'blank']
        plains = [render.plain(x) for x in rendered]

        # 总裁办公室：无部门必带「 · Claude ✻」，暖橙图标，名字颜色仍是 console
        zk_raw, zk_p = next((raw, pl) for raw, pl in zip(rendered, plains) if '总裁办公室' in pl)
        self.assertIn('总裁办公室 · Claude ✻', zk_p)
        self.assertIn('217;119;87', zk_raw)
        self.assertIn(render.FG['console'], zk_raw)

        # ToB 业务部：取 leader 的 Agy，同为 Agy 的员工不重复写，不同引擎的员工写「 · Claude ✻」
        tob_raw, tob_p = next((raw, pl) for raw, pl in zip(rendered, plains) if 'ToB 业务部' in pl)
        self.assertEqual(tob_p.strip(), 'ToB 业务部 · Agy ✦')
        self.assertIn('137;220;235', tob_raw)
        b_p = next(pl for pl in plains if '后端' in pl)
        self.assertNotIn('· Agy', b_p)
        alg_raw, alg_p = next((raw, pl) for raw, pl in zip(rendered, plains) if '算法' in pl)
        self.assertIn('算法 · Claude ✻', alg_p)
        self.assertIn('217;119;87', alg_raw)

        # 无 leader 部门取第一个人的引擎
        nl_p = next(pl for pl in plains if '无主管组' in pl)
        self.assertEqual(nl_p.strip(), '无主管组 · Agy ✦')
        j_p = next(pl for pl in plains if '甲员' in pl)
        self.assertNotIn('· Agy', j_p)
        y_p = next(pl for pl in plains if '乙员' in pl)
        self.assertIn('乙员 · Claude ✻', y_p)

        # 窄宽时先省图标，再截名字：构造正好放得下「总裁办公室 · Claude」（19 列）但放不下「 ✻」（21 列）的宽度
        # left=1 (' '), dot=2 ('● '), right='没有会话' (8), gap+trail=2 => room = width - 13；width=32 时 room=19
        zk_row = next(r for r in rows if r.get('pid') == 'zongkong')
        p32 = render.plain(render.render_line(zk_row, 32, None, False))
        self.assertEqual(render.dw(p32), 32)
        self.assertIn('总裁办公室 · Claude', p32)
        self.assertNotIn('✻', p32)
        self.assertNotIn('…', p32)
        p28 = render.plain(render.render_line(zk_row, 28, None, False))
        self.assertEqual(render.dw(p28), 28)
        self.assertNotIn('✻', p28)
        self.assertIn('…', p28)

    def test_6_helpers_section_dashed_header_icons_dim_names_and_click(self):
        doc = roster.load()
        snap = {'by_sid': {}, 'all': [], 'helpers': [], 'assists': [{'engine': 'Grok', 'dept': 'App 开发部'}]}
        rows = render.build_rows(roster.people(doc), snap, {})
        ext_idx = next(i for i, r in enumerate(rows) if '外包' in r.get('text', ''))
        head_raw = render.render_line(rows[ext_idx], 36, None, False)
        head_p = render.plain(head_raw)
        self.assertEqual(render.dw(head_p), 36)
        self.assertTrue(head_p.startswith(' ┄┄ 外包 · 按次叫 ┄┄┄┄┄'), head_p)
        self.assertTrue(head_p.endswith('┄ '))
        self.assertEqual(render.dw(head_p.rstrip(' ')), 35)
        self.assertIn(render.FG['dim'], head_raw)
        self.assertNotIn(render.BOLD, head_raw)

        expected = [
            ('grok', '   ⠋ ⬢ Grok build', '205;214;244', '帮 App 开发部'),
            ('deepseek', '   ● ◗ DeepSeek', '77;107;254', ''),
            ('agy', '   ● ✦ Agy', '137;220;235', ''),
        ]
        for offset, (pid, prefix, rgb, rtxt) in enumerate(expected, 1):
            r = rows[ext_idx + offset]
            self.assertEqual(r['pid'], pid)
            raw = render.render_line(r, 36, None, False)
            pl = render.plain(raw)
            self.assertEqual(render.dw(pl), 36)
            self.assertTrue(pl.startswith(prefix), pl)
            self.assertNotIn(' · ', pl)
            self.assertIn(rgb, raw)
            self.assertIn(render.FG['dim'], raw)
            if rtxt:
                self.assertIn(rtxt, pl)

        # 点选跳转行为不变
        st = tui.State(me='app', size=(36, 40))
        st.rows = rows
        self.assertEqual(tui.on_event(st, ('click', 5, ext_idx + 1)), [('focus',)])
        self.assertEqual(tui.on_event(st, ('click', 5, ext_idx + 2)), [('goto', 'grok')])

    def test_7_agy_capitalized_across_all_taskbar_display_strings(self):
        rows = render.build_rows(roster.people(roster.load()), {'by_sid': {}, 'all': []}, {})
        logo_row = next(r for r in rows if r.get('text') == 'Claude × Agy')
        logo_p = render.plain(render.render_line(logo_row, 36, None, False))
        self.assertIn('Claude × Agy', logo_p)
        self.assertIn('Claude×Agy', render.plain(render.render_line(logo_row, 18, None, False)))

        # Claude 模式分界线下方 Agy 两桶名称
        now = 1797400000.0
        self._put_agy_and_grok(now)
        hl = [render.plain(x) for x in render.claude_lower_lines(org.cached(), render.read_helper_limits(now, with_resets=True), 36, now)]
        self.assertTrue(any('Agy Gem' in x for x in hl))
        self.assertTrue(any('Agy 3P' in x for x in hl))
        self.assertFalse(any(' agy' in x for x in hl))

        # status.of 未切过去提示
        agyrun.update_state('app-ios', align_skip='正在忙')
        p_ios = roster.by_id(roster.load(), 'app-ios')
        self.assertIn('没切到Agy：正在忙', status.of(p_ios, {'by_sid': {}, 'all': []}, None)[1])

        # 命令参数与花名册原值保持小写 agy
        st = tui.State(me='app', size=(36, 40))
        st.takeover_target, st.takeover_since = 'agy', 10.0
        self.assertEqual(tui.bottom_notice(st, now=10.0 + takeover.RUNNING_MAX_AGE + 5),
                         '没等到接替结果，可跑 superclaude 接替 agy 查看')
        seed_doc = json.loads((paths.repo() / 'seed' / 'roster.json').read_text(encoding='utf-8'))
        self.assertEqual(roster.by_id(seed_doc, 'agy')['name'], 'agy')

    def test_8_bottom_height_matches_bottom_lines_in_all_16_combinations(self):
        now = 1797400000.0
        for mode in ('Claude', 'Agy'):
            def set_mode(d, m=mode):
                d['engine'] = m
                for p in d['people']:
                    if p.get('role') == 'console':
                        p['engine'] = m
            roster.update(set_mode)
            for two_orgs in (False, True):
                org_state = self._put_two_orgs(now, two=two_orgs)
                for grok_5h in (False, True):
                    self._put_agy_and_grok(now, grok_5h=grok_5h)
                    for h in (23, 24):
                        with self.subTest(mode=mode, two_orgs=two_orgs, grok_5h=grok_5h, h=h):
                            st = tui.State(me='app', size=(36, h))
                            tui.refresh(st)
                            lines = tui.bottom_lines(st, 36, h, now, org_state=org_state)
                            bh = tui.bottom_height(h, org_state=org_state)
                            self.assertEqual(bh, len(lines))
                            self.assertEqual(tui.bottom_height(h), len(lines))
                            self.assertTrue(all(render.dw(render.plain(x)) in (0, 36) for x in lines))
                            if h < 24:
                                self.assertEqual(len(lines), 4 if two_orgs else 3)
                                if mode == 'Agy':
                                    self.assertEqual(render.plain(lines[0]).strip(), 'Agy · Gemini')
