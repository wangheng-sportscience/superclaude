"""任务单 D2 单测：按总裁办公室引擎排底部额度区、Claude 号改名与撞名区分、全进度条右侧对齐。"""
import json
import re
import time

from company import org, paths, render, roster, tui
from tests.helpers import Case

FILL_RE = re.compile(r'\x1b\[38;2;([0-9;]+)m█')


class TestTaskD2(Case):
    def setUp(self):
        super().setUp()
        self.fake('agents.json', '[]')
        self.fake('ps.txt', '')
        paths.usage_file().write_text('{}', encoding='utf-8')
        roster.load()

    def _put_orgs(self, now, two=True, team_tier='default_claude_max_5x',
                  personal_tier='default_claude_max_20x', cur='team', switched_at=None):
        orgs = {
            'team': {
                'name': '某团队', 'type': 'claude_team',
                **({'tier': team_tier} if team_tier else {}),
                'five': [1, now + 2 * 3600 + 600], 'week': [94, now + 5 * 86400 + 5 * 3600],
                'seen_at': now if cur == 'team' else now - 30,
            },
        }
        if two:
            orgs['personal'] = {
                'name': 'me@example.com', 'type': 'claude_max',
                **({'tier': personal_tier} if personal_tier else {}),
                'five': [0, now + 4 * 3600 + 120], 'week': [100, now + 2 * 86400 + 5 * 3600],
                'seen_at': now if cur == 'personal' else now - 30,
            }
        cur_entry = orgs[cur]
        st = {
            'uuid': cur, 'name': cur_entry['name'], 'type': cur_entry['type'],
            **({'tier': cur_entry['tier']} if 'tier' in cur_entry else {}),
            'switched_at': switched_at, 'orgs': orgs,
        }
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        paths.org_state_file().write_text(json.dumps(st, ensure_ascii=False), encoding='utf-8')
        paths.usage_file().write_text(json.dumps({'rate_limits': {
            'five_hour': {'used_percentage': cur_entry['five'][0], 'resets_at': cur_entry['five'][1]},
            'seven_day': {'used_percentage': cur_entry['week'][0], 'resets_at': cur_entry['week'][1]},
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

    @staticmethod
    def _set_engines(top_engine, console_engine):
        def edit(doc):
            doc['engine'] = top_engine
            if console_engine is None:
                doc['people'] = [p for p in doc['people'] if p.get('role') != 'console']
            else:
                for p in doc['people']:
                    if p.get('role') == 'console':
                        p['engine'] = console_engine
        roster.update(edit)

    def test_1_bottom_follows_console_engine_and_claude_mode_renders_all_bars(self):
        now = 1797400000.0
        self._put_orgs(now, two=True)
        self._put_agy_and_grok(now, grok_5h=False)

        # 旧左 Grok 右 agy 两半块函数已删
        self.assertFalse(hasattr(render, 'helper_lines'))
        self.assertFalse(hasattr(render, '_half'))
        self.assertFalse(hasattr(render, '_agy_half'))

        # 顶层是 Agy、但总裁办公室留 Claude：底栏按 Claude 排，T 键接替方向仍按 top_engine=Agy -> claude
        self._set_engines(top_engine='Agy', console_engine='Claude')
        st = tui.State(me='zongkong', size=(36, 30))
        tui.refresh(st)
        self.assertEqual(st.top_engine, 'Agy')
        raw = tui.bottom_lines(st, 36, 30, now)
        lines = [render.plain(x) for x in raw]
        # 标题 1 + 5h/Week 宽条 2 + 分界线 1 + Claude×20 两行 + Agy Gem 两行 + Agy 3P 两行 + Grok 一行 + 提示 1 = 12 行
        self.assertEqual(len(lines), 12)
        self.assertEqual(lines[0].strip(), 'Claude×5')
        self.assertTrue(lines[1].startswith(' 5h '), lines[1])
        self.assertIn('1%', lines[1]); self.assertIn('2h10m', lines[1])
        self.assertTrue(lines[2].startswith(' Week '), lines[2])
        self.assertIn('94%', lines[2]); self.assertIn('5d5h', lines[2])
        self.assertIn('─', lines[3])
        self.assertTrue(lines[4].startswith(' Claude×20 5h '), lines[4])
        self.assertTrue(lines[5].startswith('           Wk '), lines[5])
        self.assertTrue(lines[6].startswith(' Agy Gem   5h '), lines[6])
        self.assertTrue(lines[7].startswith('           Wk '), lines[7])
        self.assertTrue(lines[8].startswith(' Agy 3P    5h '), lines[8])
        self.assertTrue(lines[9].startswith('           Wk '), lines[9])
        self.assertTrue(lines[10].startswith(' Grok      Wk '), lines[10])
        self.assertEqual(lines[11].strip(), '按 T 全员切换 Claude ⇄ Agy')

        # T 键接替仍按 top_engine='Agy' -> 切回 claude
        self.assertEqual(tui.on_event(st, ('key', 'takeover'), now=now), [])
        self.assertEqual(tui.on_event(st, ('key', 'takeover'), now=now + 1), [('takeover', 'claude')])

        # 顶层是 Claude、总裁办公室是 Agy：底栏按 Agy 排，T 键接替仍按 top_engine='Claude' -> agy
        self._set_engines(top_engine='Claude', console_engine='Agy')
        st2 = tui.State(me='zongkong', size=(36, 30))
        tui.refresh(st2)
        self.assertEqual(st2.top_engine, 'Claude')
        agy_lines = [render.plain(x) for x in tui.bottom_lines(st2, 36, 30, now)]
        self.assertEqual(agy_lines[0].strip(), 'Agy · Gemini')
        self.assertTrue(agy_lines[6].startswith(' Claude×5  5h '), agy_lines[6])
        self.assertTrue(agy_lines[8].startswith(' Claude×20 5h '), agy_lines[8])
        self.assertEqual(tui.on_event(st2, ('key', 'takeover'), now=now), [])
        self.assertEqual(tui.on_event(st2, ('key', 'takeover'), now=now + 1), [('takeover', 'agy')])

        # 没有 console 时退回顶层 engine
        self._set_engines(top_engine='Agy', console_engine=None)
        st3 = tui.State(me='app', size=(36, 30))
        tui.refresh(st3)
        self.assertEqual(render.plain(tui.bottom_lines(st3, 36, 30, now)[0]).strip(), 'Agy · Gemini')

        # Claude 模式下分界线下方所有池填充色互不重复
        self._put_agy_and_grok(now, grok_5h=True)
        orgs_fill = self._put_orgs(now, two=True)
        orgs_fill['orgs']['personal']['five'][0] = 30
        paths.org_state_file().write_text(json.dumps(orgs_fill, ensure_ascii=False), encoding='utf-8')
        low_raw = render.claude_lower_lines(org.cached(), render.read_helper_limits(now, with_resets=True), 36, now)
        rgbs = [FILL_RE.search(r).group(1) for r in low_raw[1:]]
        self.assertEqual(len(rgbs), 8)
        self.assertEqual(len(set(rgbs)), 8, rgbs)

        # Claude 模式下满额提示与切组织提示仍占上方标题行位置
        self._set_engines(top_engine='Claude', console_engine='Claude')
        hot_state = self._put_orgs(now, two=True)
        hot_state['orgs']['team']['week'][0] = 98
        paths.org_state_file().write_text(json.dumps(hot_state, ensure_ascii=False), encoding='utf-8')
        st4 = tui.State(me='zongkong', size=(36, 30))
        tui.refresh(st4)
        hot_line = render.plain(tui.bottom_lines(st4, 36, 30, now)[0]).strip()
        self.assertEqual(hot_line, 'Claude 满额 · 切组织或按 T 换 Agy')
        sw_state = self._put_orgs(now, two=True, cur='personal', switched_at=now - 10)
        sw_line = render.plain(tui.bottom_lines(st4, 36, 30, now, org_state=sw_state)[0]).strip()
        self.assertEqual(sw_line, '已切到 Claude×20 · 浏览器扩展要重登')

    def test_2_org_label_renaming_no_multiplier_and_collision_suffix(self):
        team_5 = {'name': '某公司', 'type': 'claude_team', 'tier': 'default_claude_max_5x'}
        pers_20 = {'name': 'a@b.c', 'type': 'claude_max', 'tier': 'default_claude_max_20x'}
        pers_5 = {'name': 'a@b.c', 'type': 'claude_max', 'tier': 'default_claude_max_5x'}
        pers_plain = {'name': 'a@b.c', 'type': 'claude_pro'}
        team_plain = {'name': '某公司', 'type': 'claude_team'}

        # 不撞名：Claude×5 / Claude×20；无倍数写 Claude
        self.assertEqual(org.label(team_5, 99), 'Claude×5')
        self.assertEqual(org.label(pers_20, 99), 'Claude×20')
        self.assertEqual(org.label(team_5, 99, pers_20), 'Claude×5')
        self.assertEqual(org.label(pers_20, 99, team_5), 'Claude×20')
        self.assertEqual(org.label(pers_plain, 99), 'Claude')
        self.assertEqual(org.label(team_plain, 99), 'Claude')
        self.assertEqual(org.label(team_5, 99, pers_plain), 'Claude×5')
        self.assertEqual(org.label(pers_plain, 99, team_5), 'Claude')

        # 倍数相同撞名：加「团队」「个人」区分
        self.assertEqual(org.label(team_5, 99, pers_5), 'Claude×5 团队')
        self.assertEqual(org.label(pers_5, 99, team_5), 'Claude×5 个人')
        # 两个号都无倍数也撞名：Claude 团队 / Claude 个人
        self.assertEqual(org.label(team_plain, 99, pers_plain), 'Claude 团队')
        self.assertEqual(org.label(pers_plain, 99, team_plain), 'Claude 个人')

        # 底部额度区和「已切到 …」提示都联动显示撞名后缀且不被截半
        now = 1797400000.0
        st_org = self._put_orgs(now, two=True, team_tier='default_claude_max_5x',
                                personal_tier='default_claude_max_5x', cur='team', switched_at=now - 5)
        self._put_agy_and_grok(now)
        self._set_engines(top_engine='Claude', console_engine='Claude')
        st = tui.State(me='zongkong', size=(36, 30))
        tui.refresh(st)
        self.assertEqual(tui.bottom_notice(st, now=now, org_state=st_org), '已切到 Claude×5 团队 · 浏览器扩展要重登')

        st_org['switched_at'] = None
        c_lines = [render.plain(x) for x in tui.bottom_lines(st, 36, 30, now, org_state=st_org)]
        self.assertEqual(c_lines[0].strip(), 'Claude×5 团队')
        self.assertTrue(c_lines[4].startswith(' Claude×5 个人 '), c_lines[4])

    def test_3_all_progress_bars_align_percent_and_right_edge_at_width_36_and_30(self):
        now = 1797400000.0
        # 覆盖各种长度的 fmt_left（5m、2h10m、23h59m、5d5h、12d23h）以及已重置
        st_org = self._put_orgs(now, two=True)
        st_org['orgs']['team']['five'] = [7, now + 300]                     # 5m
        st_org['orgs']['team']['week'] = [64, now + 12 * 86400 + 23 * 3600] # 12d23h
        st_org['orgs']['personal']['five'] = [55, now - 5]                  # 已重置
        st_org['orgs']['personal']['week'] = [100, now + 23 * 3600 + 3540]  # 23h59m
        paths.org_state_file().write_text(json.dumps(st_org, ensure_ascii=False), encoding='utf-8')
        paths.usage_file().write_text(json.dumps({'rate_limits': {
            'five_hour': {'used_percentage': 7, 'resets_at': now + 300},
            'seven_day': {'used_percentage': 64, 'resets_at': now + 12 * 86400 + 23 * 3600},
        }}), encoding='utf-8')
        self._put_agy_and_grok(now, grok_5h=True)

        for console_eng in ('Claude', 'Agy'):
            self._set_engines(top_engine=console_eng, console_engine=console_eng)
            st = tui.State(me='zongkong', size=(36, 30))
            tui.refresh(st)
            for width in (36, 30):
                with self.subTest(console_eng=console_eng, width=width):
                    lines = [render.plain(x) for x in tui.bottom_lines(st, width, 30, now)]
                    self.assertEqual([render.dw(x) for x in lines], [width] * len(lines))
                    self.assertTrue(all(x.endswith(' ') for x in lines))
                    bar_rows = [x for x in lines if '%' in x]
                    self.assertEqual(len(bar_rows), 10)   # 宽条 2 + 四个两行池 8 = 10 条进度条
                    pct_cols = {render.dw(x[:x.index('%')]) for x in bar_rows}
                    self.assertEqual(len(pct_cols), 1, '\n'.join(lines))
            for width in (13, 14, 15, 16):
                with self.subTest(console_eng=console_eng, width=width):
                    bar_rows = [render.plain(x) for x in tui.bottom_lines(st, width, 30, now) if '%' in x]
                    self.assertEqual(len(bar_rows), 10)
                    self.assertTrue(all(x.endswith(' ') for x in bar_rows))
                    self.assertEqual(len({render.dw(x[:x.index('%')]) for x in bar_rows}), 1)

    def test_4_bottom_height_matches_bottom_lines_in_all_48_combinations(self):
        now = 1797400000.0
        for console_eng in ('Claude', 'Agy', None):
            for top_eng in ('Claude', 'Agy'):
                self._set_engines(top_engine=top_eng, console_engine=console_eng)
                eff_mode = top_eng if console_eng is None else console_eng
                for two_orgs in (False, True):
                    org_state = self._put_orgs(now, two=two_orgs)
                    for grok_5h in (False, True):
                        self._put_agy_and_grok(now, grok_5h=grok_5h)
                        for h in (23, 24):
                            with self.subTest(console=console_eng, top=top_eng, two=two_orgs, g5=grok_5h, h=h):
                                st = tui.State(me='app', size=(36, h))
                                tui.refresh(st)
                                lines = tui.bottom_lines(st, 36, h, now, org_state=org_state)
                                self.assertEqual(tui.bottom_height(h, org_state=org_state), len(lines))
                                self.assertEqual(tui.bottom_height(h), len(lines))
                                self.assertTrue(all(render.dw(render.plain(x)) in (0, 36) for x in lines))
                                if h < 24:
                                    self.assertEqual(len(lines), 4 if two_orgs else 3)
                                    if eff_mode == 'Agy':
                                        self.assertEqual(render.plain(lines[0]).strip(), 'Agy · Gemini')
