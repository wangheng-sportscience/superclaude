import json
import time

from company import paths, render, roster
from tests.helpers import Case


class TestRender(Case):
    def setUp(self):
        super().setUp(); self.doc = roster.load(); self.people = roster.people(self.doc)
        self.snap = {'at': 0, 'stale': False, 'all': [], 'by_sid': {
            '2b494d3a-ecb8-56a2-b310-fc6cd3f96c66': {'alive': True, 'busy': True, 'waiting': False, 'failed': False},
            'fef073ee-474b-5605-9d56-a3951a6df728': {'alive': True, 'busy': False, 'waiting': True, 'failed': False}}}

    def rows(self, **kw): return render.build_rows(self.people, self.snap, kw.pop('reports', {}), **kw)

    def test_row_order(self):
        kinds = [(r['kind'], r.get('text', '')) for r in self.rows(outside=2)]
        self.assertEqual(kinds[:12], [('blank', ''), ('logo', ''), ('head', 'SuperCompany'), ('logo', 'Claude × Agy'), ('logo', ''), ('blank', ''),   # 像素标志上下各空一行
                                     ('person', '总裁办公室'), ('blank', ''),
                                     ('dept', 'App 开发部'), ('person', 'leader'), ('person', 'iOS'), ('person', '美术')])
        self.assertEqual(kinds[-2:], [('blank', ''), ('outside', '任务栏以外还有 2 个在等你')])
        self.assertEqual([r['text'] for r in self.rows() if r['kind'] == 'outside'], [])
        self.assertEqual(self.rows(outside=2)[-1]['pid'], '_outside')

    def test_supercompany_pixel_logo_header_colors_and_widths(self):
        rows = self.rows(outside=2)
        self.assertEqual(render.render_line(rows[0], 36, 'app', False), '')
        h0, h1, h2, h3 = (render.render_line(rows[i], 36, 'app', False) for i in range(1, 5))
        p0, p1, p2, p3 = render.plain(h0), render.plain(h1), render.plain(h2), render.plain(h3)
        self.assertEqual((render.dw(p0), render.dw(p1), render.dw(p2), render.dw(p3)), (36, 36, 36, 36))
        self.assertEqual(p0, '    ▗✦▖' + ' ' * 29)
        self.assertTrue(p1.startswith('  ▐▛███▜▌✦ SuperCompany '), p1)
        self.assertIn('等你回话 3', p1)
        self.assertTrue(p2.startswith(' ▝▜█████▛│ Claude × Agy'), p2)
        self.assertTrue(p3.startswith('   ▘▘ ▝▝   ━━━━━·━━━━━━'), p3)
        # 无右侧徽标时门槛：slot 1 在 24 列起走宽版（23 列走窄版），slot 0/2/3 在 23 列起走宽版（22 列走窄版）
        self.snap['by_sid'] = {}
        clean_rows = self.rows(outside=0)
        self.assertEqual(render.plain(render.render_line(clean_rows[1], 22, None, False)), ' ' * 22)
        self.assertEqual(render.plain(render.render_line(clean_rows[1], 23, None, False)), '    ▗✦▖' + ' ' * 16)
        self.assertTrue(render.plain(render.render_line(clean_rows[2], 23, None, False)).startswith(' SuperCompany'))
        self.assertEqual(render.plain(render.render_line(clean_rows[2], 24, None, False)), '  ▐▛███▜▌✦ SuperCompany ')
        self.assertTrue(render.plain(render.render_line(clean_rows[3], 22, None, False)).startswith(' Claude×Agy'))
        self.assertEqual(render.plain(render.render_line(clean_rows[3], 23, None, False)), ' ▝▜█████▛│ Claude × Agy')
        self.assertEqual(render.plain(render.render_line(clean_rows[4], 22, None, False)), '─' * 22)
        self.assertEqual(render.plain(render.render_line(clean_rows[4], 23, None, False)), '   ▘▘ ▝▝   ━━━━━·━━━━━━')
        for width in (1, 5, 10, 19, 22, 23, 24, 25, 36, 60):
            for r in clean_rows[1:5]:
                self.assertEqual(render.dw(render.plain(render.render_line(r, width, None, False))), width)
        # 同时状态过期 + 有人等：head 行保住 SuperCompany 与等你回话，下一行显示状态可能过期
        self.snap['by_sid'] = {'fef073ee-474b-5605-9d56-a3951a6df728': {'alive': True, 'busy': False, 'waiting': True, 'failed': False}}
        self.snap['stale'] = True
        srows = self.rows(outside=2)
        sp1 = render.plain(render.render_line(srows[2], 36, 'app', False))
        sp2 = render.plain(render.render_line(srows[3], 36, 'app', False))
        self.assertIn('SuperCompany', sp1); self.assertIn('等你回话 3', sp1)
        self.assertIn('Claude × Agy', sp2); self.assertIn('状态可能过期', sp2)
        for width in (1, 5, 10, 19, 22, 23, 24, 25, 36, 60):
            for r in srows[1:5]:
                self.assertEqual(render.dw(render.plain(render.render_line(r, width, None, False))), width)

    def test_outside_row_color_is_wait_only_when_someone_waits(self):
        self.assertEqual([r for r in self.rows(outside=0) if r['kind'] == 'outside'], [])
        row = next(r for r in self.rows(outside=2) if r['kind'] == 'outside')
        self.assertTrue(render.render_line(row, 36, 'app', False).startswith(render.fg('wait')))

    def test_head_counts_and_stale(self):
        self.assertEqual(self.rows()[1]['right'], '等你回话 1')
        self.assertEqual(self.rows(outside=2)[1]['right'], '等你回话 3')
        self.snap['stale'] = True
        self.assertEqual(self.rows()[1]['right'], '状态可能过期 · 等你回话 1')
        self.snap['by_sid'] = {}
        self.assertEqual(self.rows()[1]['right'], '状态可能过期')

    def test_arrow_follows_me_not_cursor(self):
        rows = self.rows(outside=1)
        for r in rows:
            if r['kind'] not in ('person', 'jump', 'outside'):
                continue
            for cur in (False, True):
                line = render.plain(render.render_line(r, 36, 'app', cur))
                self.assertEqual(line.startswith('›'), r['kind'] == 'person' and r['pid'] == 'app', (r, cur))
        self.assertTrue(any(r.get('pid') == 'app' for r in rows))
        self.assertEqual(render.dw(render.plain(render.render_line(rows[-1], 36, 'zongkong', False))), 36)

    def test_colors_by_role(self):
        by = {r['pid']: r for r in self.rows() if r['kind'] == 'person'}
        lead_line = render.render_line(by['app'], 36, None, False)
        staff_line = render.render_line(by['app-ios'], 36, None, False)
        office = render.render_line(by['zongkong'], 36, None, False)
        self.assertIn(render.FG['lead'], lead_line)
        self.assertIn(render.ITALIC, lead_line)
        self.assertIn(render.ITALIC, staff_line)
        self.assertIn(render.ITALIC, render.render_line(by['grok'], 36, None, False))
        self.assertNotIn(render.ITALIC, office)
        self.assertIn(render.FG['console'], office); self.assertIn('\x1b[1m', office)
        self.assertNotIn('\x1b[1m', staff_line)       # 普通人不加粗
        self.assertNotIn(render.FG['lead'], staff_line)
        self.assertNotIn(render.FG['console'], lead_line)
        # 左侧状态图标：leader 用 ▸、员工与外包统一用 ▹、仅总裁办用 ●（在忙时仍用 SPIN）
        self.snap['by_sid'] = {}
        idle_by = {r['pid']: r for r in self.rows() if r['kind'] == 'person'}
        self.assertTrue(render.plain(render.render_line(idle_by['app'], 36, None, False)).startswith('   ▸ leader'))
        self.assertTrue(render.plain(render.render_line(idle_by['app-ios'], 36, None, False)).startswith('   ▹ iOS'))
        self.assertTrue(render.plain(render.render_line(idle_by['grok'], 36, None, False)).startswith('   ▹ ⬢ Grok build'))
        self.assertTrue(render.plain(render.render_line(idle_by['zongkong'], 36, None, False)).startswith(' ● 总裁办公室'))
        for pid in ('app', 'app-ios', 'zongkong'):
            for w in (20, 28, 36):
                self.assertEqual(render.dw(render.plain(render.render_line(idle_by[pid], w, None, False))), w)

    def test_busy_dot_spins_and_wait_text(self):
        by = {r['pid']: r for r in self.rows() if r['kind'] == 'person'}
        a, b = (render.plain(render.render_line(by['app'], 36, None, False, tick=t)) for t in (0, 1))
        self.assertNotEqual(a, b); self.assertIn('在忙', a)
        self.assertIn('等回话', render.plain(render.render_line(by['app-ios'], 36, None, False)))

    def test_every_row_is_exact_width_even_when_tiny(self):
        long = dict(self.people[3], name='一个名字特别特别特别长的员工岗位名称', id='long')
        rows = render.build_rows(self.people + [long], self.snap, {}, outside=12)
        for width in (20, 28, 36, 60):
            for r in rows:
                line = render.render_line(r, width, 'app', r.get('pid') == 'app')
                if r['kind'] != 'blank':
                    self.assertEqual(render.dw(render.plain(line)), width, (width, r))
                self.assertNotIn('\n', line)

    def test_stale_head_never_overflows(self):
        self.snap['stale'] = True
        head = self.rows(outside=12)[1]
        for width in (10, 20, 21, 22, 36):
            self.assertEqual(render.dw(render.plain(render.render_line(head, width, None, False))), width)

    def test_window_scrolls(self):
        rows = self.rows()
        top, win = render.window(rows, 0, 6)
        self.assertEqual((top, len(win), win[-1][1]['kind']), (0, 6, 'more'))
        top, win = render.window(rows, 999, 6)
        self.assertEqual((win[0][1]['kind'], win[-1][1]['kind']), ('more', 'person'))

    def test_bars(self):
        a = render.plain(render.bar_line('5h', 43.2, 2000, 36, 1000))
        b = render.plain(render.bar_line('Week', 99, None, 36, 1000))
        self.assertEqual((render.dw(a), render.dw(b)), (36, 36)); self.assertIn(' 43% ', a)
        self.assertEqual(a.index('█'), b.index('█'))
        self.assertIn('已重置', render.bar_line('5h', 80, 500, 36, 1000))
        self.assertEqual(render.dw(render.plain(render.bar_line('5h', None, None, 20, 1000))), 20)

    def test_five_hour_and_week_use_distinct_color_tracks(self):
        # 低水位（<60%）和中水位（60%-84%，如截图 64% 与 74%）下 5h 与 Week 用不同色系；>=85% 进度条统一变红预警，标签仍分色
        low_5h = render.bar_line('5h', 30, 2000, 36, 1000)
        low_wk = render.bar_line('Week', 30, 9000, 36, 1000)
        self.assertIn(render.FG['five_ok'], low_5h)
        self.assertIn(render.FG['week_ok'], low_wk)
        self.assertNotIn(render.FG['week_ok'], low_5h)

        mid_5h = render.bar_line('5h', 64, 2000, 36, 1000)
        mid_wk = render.bar_line('Week', 74, 9000, 36, 1000)
        self.assertIn(render.FG['five_warn'], mid_5h)
        self.assertIn(render.FG['week_warn'], mid_wk)
        self.assertNotEqual(render.FG['five_warn'], render.FG['week_warn'])

        hot_5h = render.bar_line('5h', 92, 2000, 36, 1000)
        hot_wk = render.bar_line('Week', 92, 9000, 36, 1000)
        self.assertIn(render.FG['hot'], hot_5h)
        self.assertIn(render.FG['hot'], hot_wk)
        self.assertIn(render.FG['five_tag'], hot_5h)
        self.assertIn(render.FG['week_tag'], hot_wk)

    def test_claude_bar_narrow_widths_keep_percent(self):
        for width in (0, 1, 5, 10, 15, 16, 20, 28, 36):
            with self.subTest(width=width):
                line = render.plain(render.bar_line('5h', 43, 2000, width, 1000))
                self.assertEqual(render.dw(line), width)
                if width >= 10:
                    self.assertIn('43%', line)
                empty = render.plain(render.bar_line('5h', None, None, width, 1000))
                self.assertEqual(render.dw(empty), width)

    def test_read_limits_missing_or_broken(self):
        self.assertEqual(render.read_limits()['five'], (None, None))
        paths.usage_file().write_text('{坏的', encoding='utf-8')
        self.assertEqual(render.read_limits()['week'], (None, None))
        paths.usage_file().write_text(json.dumps({'rate_limits': {'five_hour': {'used_percentage': 21, 'resets_at': 2000}, 'seven_day': {'used_percentage': 38, 'resets_at': 9000}}}), encoding='utf-8')
        self.assertEqual((render.read_limits()['five'], render.read_limits()['week']), ((21, 2000), (38, 9000)))

    def test_read_limits_also_returns_file_mtime(self):
        paths.usage_file().write_text(json.dumps({'rate_limits': {}}), encoding='utf-8')
        self.assertEqual(render.read_limits()['mtime'], paths.usage_file().stat().st_mtime)
        paths.usage_file().unlink()
        self.assertIsNone(render.read_limits()['mtime'])

    def test_deeply_nested_claude_cache_does_not_raise(self):
        paths.usage_file().write_text('[' * 100000, encoding='utf-8')
        lim = render.read_limits()
        self.assertEqual((lim['five'], lim['week']), ((None, None), (None, None)))

    def test_huge_finite_percentage_is_clamped(self):
        line = render.plain(render.bar_line('5h', 1e308, None, 36, 1000))
        self.assertEqual(render.dw(line), 36)
        self.assertIn('100%', line)

    def test_read_limits_bad_types_mean_no_data(self):
        # M6：额度文件里的数值类型不对，转成数字；转不了当没有数据；画额度条不能抛
        paths.usage_file().write_text(json.dumps({'rate_limits': {
            'five_hour': {'used_percentage': '43', 'resets_at': '明天'},
            'seven_day': {'used_percentage': [1], 'resets_at': 9000}}}), encoding='utf-8')
        lim = render.read_limits()
        self.assertEqual((lim['five'], lim['week']), ((43, None), (None, 9000)))
        for key in ('five', 'week'):
            self.assertEqual(render.dw(render.plain(render.bar_line('5h', *lim[key], 36, 1000))), 36)
        self.assertIn('暂无数据', render.bar_line('Week', *lim['week'], 36, 1000))


class TestOrgRender(Case):
    def org_state(self, five=(10, None), week=(100, 2000), switched_at=100, both=True):
        orgs = {'b': {'name': '乙组织', 'type': 'claude_max', 'five': [0, None], 'week': [0, None], 'seen_at': 90}}
        if both:
            orgs['a'] = {'name': '甲组织', 'type': 'claude_pro', 'five': list(five), 'week': list(week), 'seen_at': 80}
        return {'uuid': 'b', 'name': '乙组织', 'type': 'claude_max', 'switched_at': switched_at, 'orgs': orgs}

    @staticmethod
    def limits(mtime=100):
        return {'five': (1, None), 'week': (2, None), 'age': 1, 'mtime': mtime}

    def test_one_org_is_character_for_character_the_old_layout(self):
        lim = self.limits()
        old = ['', render.bar_line('5h', *lim['five'], 36, 1000), render.bar_line('Week', *lim['week'], 36, 1000)]
        self.assertEqual(render.claude_lines(lim, 36, 1000, org_state=self.org_state(both=False)), old)
        notice = render.fg('hot') + render.pad(' 别的事', 36)
        self.assertEqual(render.claude_lines(lim, 36, 1000, '别的事', self.org_state(both=False))[0], notice)

    def test_two_orgs_put_current_name_on_existing_notice_row(self):
        lines = render.claude_lines(self.limits(), 36, 1000, org_state=self.org_state())
        self.assertEqual(len(lines), 4)
        self.assertIn('Claude · 乙组织（待刷新）', render.plain(lines[0]))
        lines = render.claude_lines(self.limits(mtime=101), 36, 1000, org_state=self.org_state())
        self.assertIn('Claude · 乙组织', render.plain(lines[0]))
        self.assertNotIn('待刷新', render.plain(lines[0]))
        lines = render.claude_lines(self.limits(), 36, 1000, '别的事', self.org_state())
        self.assertIn('别的事', lines[0])
        self.assertNotIn('Claude', lines[0])

    def test_other_org_week_summary(self):
        reset = 1764550800   # 本机时区格式由 time.strftime 生成，不断言时区换算
        lines = render.claude_lines(self.limits(), 60, reset - 60, org_state=self.org_state(week=(100, reset)))
        want = '另一个 甲组织：周 100%% · %s 重置' % time.strftime('%m-%d %H:%M', time.localtime(reset))
        self.assertEqual(render.plain(lines[-1]).strip(), want)
        self.assertIn(render.fg('dim'), lines[-1])

    def test_other_org_week_reset_has_passed(self):
        reset = 1764550800
        lines = render.claude_lines(self.limits(), 60, reset + 1, org_state=self.org_state(week=(100, reset)))
        self.assertEqual(render.plain(lines[-1]).strip(), '另一个 甲组织：周额度已重置')

    def test_other_org_hot_five_hour_takes_priority(self):
        week_reset, five_reset = 1764550800, 1764554400
        state = self.org_state(five=(100, five_reset), week=(100, week_reset))
        lines = render.claude_lines(self.limits(), 60, week_reset + 1, org_state=state)
        want = '另一个 甲组织：5h 100%% · %s 重置' % time.strftime('%H:%M', time.localtime(five_reset))
        self.assertEqual(render.plain(lines[-1]).strip(), want)


    def test_other_org_line_drops_name_then_suffix_when_narrow(self):
        # 任务栏很窄：先不写名字，再省「重置」两个字；任何宽度都不超宽、不把名字截成半个
        now = 1000000.0
        reset = now + 3 * 86400
        state = {'uuid': 'B', 'name': '乙组织', 'type': 'claude_enterprise', 'switched_at': None,
                 'orgs': {'A': {'name': 'Acme Example Org Technology', 'type': 'claude_enterprise', 'five': [10, now + 60], 'week': [100, reset], 'seen_at': now},
                          'B': {'name': '乙组织', 'type': 'claude_enterprise', 'five': [None, None], 'week': [None, None], 'seen_at': None}}}
        stamp = time.strftime('%m-%d %H:%M', time.localtime(reset))
        self.assertEqual(render.plain(render.other_org_line(state, 70, now)).rstrip(), ' 另一个 Acme Example Org Technology：周 100%% · %s 重置' % stamp)
        self.assertEqual(render.plain(render.other_org_line(state, 36, now)).rstrip(), ' 另一个：周 100%% · %s 重置' % stamp)
        self.assertEqual(render.plain(render.other_org_line(state, 31, now)).rstrip(), ' 另一个：周 100%% · %s' % stamp)
        for width in range(1, 80):
            self.assertLessEqual(render.dw(render.plain(render.other_org_line(state, width, now))), width)

    def test_two_org_lines_never_raise_or_overflow_narrow_widths(self):
        for width in (0, 1, 5, 10, 15, 16, 20, 28, 36):
            with self.subTest(width=width):
                lines = render.claude_lines(self.limits(), width, 1000, org_state=self.org_state())
                self.assertEqual([render.dw(render.plain(line)) for line in lines], [width] * 4)

    def test_b2_other_org_non_pair_five_or_week_does_not_raise_key_error(self):
        for bad_five, bad_week in (({'pct': 50}, [40, 2000]), ([10, 2000], {'pct': 80}), ('99', '99'), ([1, 2, 3], [4])):
            with self.subTest(five=bad_five, week=bad_week):
                state = self.org_state()
                state['orgs']['a']['five'] = bad_five
                state['orgs']['a']['week'] = bad_week
                lines = render.claude_lines(self.limits(), 60, 0, org_state=state)
                self.assertEqual(len(lines), 4)
        state = self.org_state()
        state['orgs']['a']['five'] = {'pct': 50}
        state['orgs']['a']['week'] = {'pct': 80}
        self.assertIn('周额度读不出', render.plain(render.claude_lines(self.limits(), 60, 1000, org_state=state)[-1]))
        state['orgs']['a']['week'] = '99'
        self.assertIn('周额度读不出', render.plain(render.claude_lines(self.limits(), 60, 0, org_state=state)[-1]))


AGY = {"fetched_at": 1794996030.49, "usage": {
    "gemini": {
        "five_hour": {"percent": 0, "reset": "2026-11-18T13:55:27Z"},
        "weekly": {"percent": 4, "reset": "2026-12-17T00:00:00Z"},
    },
    "3p": {
        "five_hour": {"percent": 12, "reset": "2026-11-18T14:55:27Z"},
        "weekly": {"percent": 85, "reset": "2026-12-18T00:00:00Z"},
    }}}

NOW = AGY['fetched_at'] + 60    # 缓存刚写完一分钟


def stamp(ts):
    """标题里的更新时刻，按本机时区。"""
    return time.strftime('%m-%d %H:%M', time.localtime(ts))


class TestHelperLimits(Case):
    def put(self, doc):
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        paths.agy_usage_file().write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding='utf-8')

    def agy(self, now=NOW):
        return render.read_helper_limits(now)['agy']

    def lines(self, width=36, now=NOW):
        from company import org
        return [render.plain(x) for x in render.claude_lower_lines(org._blank(), render.read_helper_limits(now, with_resets=True), width, now)]

    def test_claude_labels_english_and_aligned(self):
        a = render.plain(render.bar_line('5h', 34, 2000, 36, 1000))
        b = render.plain(render.bar_line('Week', 56, 9000, 36, 1000))
        self.assertTrue(a.startswith(' 5h ') and b.startswith(' Week '))
        self.assertNotIn('5小时', a + b); self.assertNotIn('本周', a + b)
        self.assertEqual((a.index('█'), a.index('%')), (b.index('█'), b.index('%')))

    def test_claude_lower_lines_two_buckets_exact_widths(self):
        self.put(AGY)
        at = AGY['fetched_at']
        self.assertEqual(render.read_helper_limits(NOW), {
            'grok': None,
            'agy': {
                'gemini': {'pools': [('5h', 0), ('Week', 4)], 'at': at},
                '3p': {'pools': [('5h', 12), ('Week', 85)], 'at': at},
                'at': at,
            },
        })
        lines60 = self.lines(60)
        self.assertEqual([render.dw(x) for x in lines60], [60] * 6)
        self.assertTrue(lines60[1].startswith(' Agy Gem 5h ') and '0%' in lines60[1])
        self.assertTrue('Wk' in lines60[2] and '4%' in lines60[2])
        self.assertTrue(lines60[3].startswith(' Agy 3P  5h ') and '12%' in lines60[3])
        self.assertTrue('Wk' in lines60[4] and '85%' in lines60[4])
        lines = self.lines(36)
        self.assertEqual([render.dw(x) for x in lines], [36] * 6)
        self.assertEqual(lines[0], ' ' + '─' * 34 + ' ')
        self.assertTrue(lines[5].startswith(' Grok    Wk ') and '暂无数据' in lines[5])

    def test_single_missing_bucket_says_no_data_on_that_row(self):
        doc = json.loads(json.dumps(AGY))
        doc['usage']['3p'] = None
        self.put(doc)
        self.assertIsNone(self.agy()['3p'])
        lines = self.lines(36)
        self.assertEqual([render.dw(x) for x in lines], [36] * 6)
        self.assertIn('0%', lines[1]); self.assertIn('4%', lines[2])
        self.assertIn('暂无数据', lines[3]); self.assertIn('暂无数据', lines[4])

    def test_grok_file_fills_grok_row_with_week_and_left_time(self):
        self.put(AGY)
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        paths.grok_usage_file().write_text(json.dumps(
            {'fetched_at': NOW - 60, 'usage': {'weekly': {'percent': 30, 'reset': '2026-12-01T06:48:00Z'}}}), encoding='utf-8')
        self.assertEqual(render.read_helper_limits(NOW)['grok'], {'pools': [('Week', 30)], 'at': NOW - 60})
        lines = self.lines()
        self.assertEqual([render.dw(x) for x in lines], [36] * 6)
        self.assertNotIn('暂无数据', lines[5])
        self.assertTrue(lines[5].startswith(' Grok    Wk ') and '30%' in lines[5], lines[5])
        self.assertEqual(render.read_helper_limits(render._utc('2026-12-01T07:00:00Z'))['grok']['pools'], [('Week', 0)])

    def test_missing_key_or_bad_percent_means_no_pool(self):
        doc = json.loads(json.dumps(AGY))
        doc['usage']['gemini'] = {'five_hour': {'percent': 'abc'}}
        doc['usage']['3p'] = {}
        self.put(doc)
        self.assertIsNone(self.agy())

    def test_broken_files_say_no_data_and_never_raise(self):
        bad = {'usage': {'gemini': {'five_hour': None, 'weekly': None}, '3p': None}}
        for name, content in (('不存在', None), ('坏 JSON', '{坏的'), ('是列表', '[]'), ('usage 是字符串', '{"usage": "x"}'),
                              ('两个桶都是空', bad), ('percent 是 abc', {'usage': {'gemini': {'weekly': {'percent': 'abc'}}}})):
            with self.subTest(name):
                if content is not None:
                    self.put(content)
                self.assertIsNone(self.agy())
                lines = self.lines()
                self.assertEqual([render.dw(x) for x in lines], [36] * 6)
                self.assertTrue(all('暂无数据' in ln for ln in lines[1:]))
                self.assertIn('Agy Gem', lines[1])

    def test_past_reset_shows_zero(self):
        doc = json.loads(json.dumps(AGY)); doc['usage']['gemini']['five_hour']['percent'] = 80
        self.put(doc)
        self.assertEqual(self.agy(now=NOW)['gemini']['pools'][0], ('5h', 80))
        after = render._utc('2026-11-18T14:00:00Z')
        self.assertEqual(render.read_helper_limits(after)['agy']['gemini']['pools'], [('5h', 0), ('Week', 4)])
        self.assertEqual(render.read_helper_limits(render._utc('2026-12-19T00:00:00Z'))['agy']['3p']['pools'], [('5h', 0), ('Week', 0)])

    def test_missing_or_absurd_fetched_at_does_not_raise(self):
        doc = dict(AGY); del doc['fetched_at']
        self.put(doc)
        self.assertIsNone(self.agy()['at'])
        self.assertEqual([render.dw(x) for x in self.lines()], [36] * 6)
        for bad in (1e30, -1e30, float('inf'), 10 ** 400):
            with self.subTest(bad=bad):
                self.put(json.dumps(dict(AGY, fetched_at=bad)))
                self.assertEqual([render.dw(x) for x in self.lines()], [36] * 6)

    def test_last_column_is_blank(self):
        self.put(AGY)
        for width in (20, 28, 36, 60):
            for x in self.lines(width):
                self.assertTrue(x.endswith(' '), (width, x))

    def test_deeply_nested_cache_does_not_raise(self):
        self.put('[' * 100000)
        self.assertIsNone(self.agy())

    def test_percent_survives_narrow_widths(self):
        self.put(AGY)
        for width in (20, 24, 28, 36, 60):
            with self.subTest(width=width):
                lines = self.lines(width)
                self.assertIn('4%', lines[2]); self.assertIn('85%', lines[4])
                self.assertEqual([render.dw(x) for x in lines], [width] * 6)
                self.assertTrue(all(x.endswith(' ') for x in lines))

    def test_width_always_exact(self):
        for doc in (None, AGY):
            if doc: self.put(doc)
            for width in (20, 28, 36, 60, 7):
                with self.subTest(width=width, doc=bool(doc)):
                    self.assertEqual([render.dw(x) for x in self.lines(width)], [width] * 6)


class TestAgyEngineQuotaSwap(Case):
    """第 3 项：顶层引擎为 Agy 时，分界线上方画当前 agy 桶进度条，下方右半块画 Claude 百分比与重置时刻/日期。"""

    def put_agy(self, doc):
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        paths.agy_usage_file().write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding='utf-8')

    def test_agy_lines_titles_bars_resets_extra_and_missing_data(self):
        now = 1797400000.0
        r5 = now + 4800          # 1h20m
        rw = now + 3 * 86400     # 3d0h
        r5_iso = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(r5))
        rw_iso = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(rw))
        self.put_agy({
            'fetched_at': now - 30,
            'usage': {
                'gemini': {'five_hour': {'percent': 25, 'reset': r5_iso}, 'weekly': {'percent': 62, 'reset': rw_iso}},
                '3p': {'five_hour': {'percent': 12, 'reset': r5_iso}, 'weekly': {'percent': 85, 'reset': rw_iso}},
            },
        })
        agy_lim = render.read_helper_limits(now, with_resets=True)['agy']

        # 默认模型属于 gemini 桶：标题 Agy · Gemini，二三行是 25%/1h20m 与 62%/3d0h
        lines = render.agy_lines(agy_lim, 36, now)
        plain_lines = [render.plain(x) for x in lines]
        self.assertEqual(len(lines), 3)
        self.assertEqual([render.dw(x) for x in plain_lines], [36] * 3)
        self.assertEqual(plain_lines[0].strip(), 'Agy · Gemini')
        self.assertIn('25%', plain_lines[1]); self.assertIn('1h20m', plain_lines[1])
        self.assertIn('62%', plain_lines[2]); self.assertIn('3d0h', plain_lines[2])

        # notice 覆盖第一行（hot 色）；extra=True 第四五行画 3P 两行进度条
        lines_extra = render.agy_lines(agy_lim, 36, now, notice='接替完成', extra=True)
        p_extra = [render.plain(x) for x in lines_extra]
        self.assertEqual(len(lines_extra), 5)
        self.assertEqual([render.dw(x) for x in p_extra], [36] * 5)
        self.assertIn(render.FG['hot'], lines_extra[0])
        self.assertIn('接替完成', p_extra[0])
        self.assertIn('3P', p_extra[3]); self.assertIn('12%', p_extra[3]); self.assertIn('85%', p_extra[4])

        # 切换到 3p 默认模型：标题 Agy · 3P，二三行画 3p 桶，extra 第四五行画 Gemini 桶
        paths.agy_settings_file().write_text(json.dumps({'model': 'Claude Opus 5.5 (High)'}), encoding='utf-8')
        lines_3p = [render.plain(x) for x in render.agy_lines(agy_lim, 36, now, extra=True)]
        self.assertEqual(lines_3p[0].strip(), 'Agy · 3P')
        self.assertIn('12%', lines_3p[1]); self.assertIn('85%', lines_3p[2])
        self.assertIn('Gemini', lines_3p[3]); self.assertIn('25%', lines_3p[3]); self.assertIn('62%', lines_3p[4])

        # 默认模型取不到时标题只写 Agy，没有 agy 数据也不抛异常且显示暂无数据
        paths.agy_settings_file().unlink()
        lines_none = [render.plain(x) for x in render.agy_lines(None, 36, now, extra=True)]
        self.assertEqual(lines_none[0].strip(), 'Agy')
        self.assertIn('暂无数据', lines_none[1])
        self.assertIn('暂无数据', lines_none[2])
        self.assertEqual([render.dw(x) for x in lines_none], [36] * 5)

    def test_account_lines_one_row_per_account_aligned_and_narrowing(self):
        now = 1797400000.0
        accts = [('Acmeexampleorg', (8, now + 9840), (92, now + 5 * 86400)),
                 ('个人', (58, now - 100), (100, now + 3 * 86400)),
                 ('Grok', None, (16, now + 3 * 86400))]
        p = lambda w: [render.plain(x) for x in render.account_lines(accts, w, now)]

        rows = p(36)                                  # 每个池子一条进度条，名字只在第一行，一律写剩余时长
        self.assertEqual([render.dw(x) for x in rows], [36] * 5)
        self.assertTrue(rows[0].startswith(' Acmeexampleorg 5h '), rows[0])
        self.assertIn('8%', rows[0]); self.assertIn('2h44m', rows[0])
        self.assertTrue(rows[1].startswith('                Wk '), rows[1])
        self.assertIn('92%', rows[1]); self.assertIn('5d0h', rows[1])
        self.assertTrue(rows[2].startswith(' 个人'), rows[2])
        self.assertIn('  0%', rows[2]); self.assertIn('已重置', rows[2])
        self.assertIn('100%', rows[3]); self.assertIn('3d0h', rows[3])
        self.assertTrue(rows[4].startswith(' Grok'), rows[4]); self.assertIn('16%', rows[4]); self.assertNotIn('5h', rows[4])
        self.assertEqual(len({render.dw(r[:r.index('%')]) for r in rows}), 1)   # 五行的百分比对成一列
        self.assertTrue(all(r.endswith(' ') for r in rows))                     # 最后一列留空

        narrow = p(24)                                # 窄了先省重置时长，进度条、百分比和名字留着
        self.assertNotIn('5d0h', narrow[1]); self.assertIn('92%', narrow[1]); self.assertTrue(narrow[2].startswith(' 个人'))

        for w in range(0, 50):
            with self.subTest(width=w):
                self.assertEqual([render.dw(x) for x in p(w)], [w] * 5)
        empty = [render.plain(x) for x in render.account_lines([('Claude', (None, None), None)], 30, now)]
        self.assertIn('暂无数据', empty[0]); self.assertEqual(render.dw(empty[0]), 30)

    def test_agy_lower_lines_current_and_other_claude_then_grok(self):
        now = 1797400000.0
        st = {'uuid': 'b', 'name': '乙组织', 'type': 'claude_team', 'switched_at': None, 'orgs': {
            'b': {'name': '乙组织', 'type': 'claude_team', 'tier': 'default_claude_max_5x', 'five': [8, now + 600], 'week': [92, now + 5 * 86400], 'seen_at': now},
            'a': {'name': 'x@y.org', 'type': 'claude_max', 'tier': 'default_claude_max_20x', 'five': [58, now - 100], 'week': [100, now + 3 * 86400], 'seen_at': now - 50}}}
        lim = {'five': (8, now + 600), 'week': (92, now + 5 * 86400), 'age': 1, 'mtime': now}
        grok = {'pools': [('Week', 16)], 'resets': {'Week': now + 3 * 86400}, 'at': now}
        rows = [render.plain(x) for x in render.agy_lower_lines(lim, st, grok, 36, now)]
        self.assertEqual(len(rows), 6)
        self.assertIn('─', rows[0])
        self.assertTrue(rows[1].startswith(' Claude×5 '), rows[1]); self.assertIn('8%', rows[1]); self.assertIn('92%', rows[2])
        self.assertTrue(rows[3].startswith(' Claude×20 '), rows[3]); self.assertIn('100%', rows[4])
        wide = [render.plain(x) for x in render.agy_lower_lines(lim, st, grok, 44, now)]
        self.assertTrue(wide[1].startswith(' Claude×5 '), wide[1]); self.assertTrue(wide[3].startswith(' Claude×20 '), wide[3])
        self.assertTrue(rows[5].startswith(' Grok'), rows[5])
        bad = dict(st, orgs=dict(st['orgs'], a=dict(st['orgs']['a'], five=[77], week='x')))   # 另一个号的数据坏了也不能拖垮任务栏
        self.assertIn('暂无数据', render.plain(render.agy_lower_lines(lim, bad, grok, 36, now)[3]))
        for w in range(0, 4):
            self.assertEqual([render.dw(render.plain(x)) for x in render.agy_lower_lines(lim, st, grok, w, now)], [w] * 6)
        one = dict(st, orgs={'b': st['orgs']['b']})
        self.assertEqual(len(render.agy_lower_lines(lim, one, None, 36, now)), 4)
        blank = {'uuid': None, 'name': '', 'type': '', 'switched_at': None, 'orgs': {}}
        none_rows = [render.plain(x) for x in render.agy_lower_lines(lim, blank, None, 36, now)]
        self.assertTrue(none_rows[1].startswith(' Claude'), none_rows[1]); self.assertIn('暂无数据', none_rows[3])
