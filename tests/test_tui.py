import json
import os
import shutil
import time
from unittest import mock

from company import moved, paths, render, resume, roster, selfcheck, tui
from tests.helpers import Case

OLD3D = 'c7185d3a-37d4-5e96-8476-47ad7ab4e7bd'
MOVED3D = 'c0000000-0000-4000-8000-00000000000c'


class TestTui(Case):
    def setUp(self):
        super().setUp(); self.fake('agents.json', '[]'); roster.load()
        self.st = tui.State(me='app', size=(36, 40)); tui.refresh(self.st)

    def row_y(self, text):          # 这行在屏幕上的第几行（从 1 数），窗口够高时没有滚动
        return [r.get('text') for r in self.st.rows].index(text) + 1

    def touch_roster(self, ahead):
        os.utime(paths.roster_file(), (time.time() + ahead, time.time() + ahead))

    def put_orgs(self, both=True, switched_at=None):
        orgs = {'b': {'name': '乙组织', 'type': 'claude_max', 'five': [0, None], 'week': [0, None], 'seen_at': 90}}
        if both:
            orgs['a'] = {'name': '甲组织', 'type': 'claude_pro', 'five': [100, 500], 'week': [100, 900], 'seen_at': 80}
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        paths.org_state_file().write_text(json.dumps({
            'uuid': 'b', 'name': '乙组织', 'type': 'claude_max', 'switched_at': switched_at, 'orgs': orgs}), encoding='utf-8')

    def test_outside_count_ignores_archived_sessions(self):
        # 收工人员的旧会话停在 blocked，不能算进「任务栏以外还有 N 个在等你」
        sid = 'dddd1111-0000-4000-8000-000000000004'
        staff = next(p for p in roster.load()['people'] if p['role'] == 'staff')
        def go(doc):
            roster.by_id(doc, staff['id'])['sid'] = sid; roster.archive(doc, staff['id'])
        roster.update(go)
        snap = {**tui.status.snapshot(), 'by_sid': {sid: {'waiting': True}}}
        with mock.patch.object(tui.status, 'snapshot', return_value=snap):
            tui.refresh(self.st)
        self.assertEqual([r['text'] for r in self.st.rows if r['kind'] == 'outside'], [])

    def test_parse_input(self):
        self.assertEqual(tui.parse_input(b'\x1b[<0;11;6M'), [])                       # 按下不算
        self.assertEqual(tui.parse_input(b'\x1b[<0;11;6m'), [('click', 11, 6)])
        self.assertEqual(tui.parse_input(b'\x1b[<64;3;3M\x1b[<65;3;3M'), [('wheel', -1), ('wheel', 1)])
        self.assertEqual(tui.parse_input(b'\x1b[A\x1b[B\r'), [('key', 'up'), ('key', 'down'), ('key', 'enter')])
        self.assertEqual(tui.parse_input(b'\x1b[<0;11'), [])                          # 半截的不报错
        self.assertEqual(tui.parse_input(b'abc\xff'), [])

    def test_check_shown_when_no_notice(self):
        selfcheck.save(['zellij 换了版本'])
        tui.refresh(self.st)
        self.assertEqual(tui.bottom_notice(self.st), '自检没过：zellij 换了版本 · 运行 superclaude check 看全部')
        self.st.notice = '别的提示'
        self.assertEqual(tui.bottom_notice(self.st), '别的提示')

    def test_switch_notice_has_priority_and_disappears_after_ten_minutes(self):
        now = 2000
        self.put_orgs(switched_at=now - 300)
        self.st.notice, self.st.check = '别的提示', ''
        self.assertEqual(tui.bottom_notice(self.st), '别的提示')
        self.st.notice, self.st.check = '', '自检提示'
        self.assertEqual(tui.bottom_notice(self.st), '自检提示')
        self.st.check = ''
        with mock.patch.object(tui.time, 'time', return_value=now):
            self.assertEqual(tui.bottom_notice(self.st),
                             '已切到 乙组织 · 浏览器扩展要重登')
        with mock.patch.object(tui.time, 'time', return_value=now + 301):
            self.assertEqual(tui.bottom_notice(self.st), '')

    def test_refresh_starts_resume(self):
        calls = []
        with mock.patch.object(resume, 'maybe_start', side_effect=lambda: calls.append('叫了一次')):
            tui.refresh(self.st)
        self.assertEqual(calls, ['叫了一次'])

    def test_click_waiting_count_opens_inbox(self):
        d = paths.reports_dir('app'); d.mkdir(parents=True, exist_ok=True)
        (d / '20261126-202500.md').write_text('等回答\n要你定一件事。\n', encoding='utf-8')
        tui.refresh(self.st)
        self.assertEqual(self.st.rows[1]['right'], '等你回话 1')
        self.assertEqual(tui.on_event(self.st, ('click', 30, 1)), [])                        # 顶上留白的空行：保留左栏焦点
        self.assertEqual(tui.on_event(self.st, ('click', 30, 2)), [('goto', '_outside')])   # 点顶栏 Logo / 等你回话：直达驾驶舱

    def test_click_person_goes_there(self):
        self.assertEqual(tui.on_event(self.st, ('click', 5, self.row_y('iOS'))), [('goto', 'app-ios')])
        # 点到部门行、空行、额度区：焦点留在左任务栏，方便紧接着按 D / T / /；点顶栏 Logo 直达驾驶舱
        self.assertEqual(tui.on_event(self.st, ('click', 5, self.row_y('App 开发部'))), [])
        self.assertEqual(tui.on_event(self.st, ('click', 5, self.row_y('App 开发部') - 1)), [])   # 空行
        self.assertEqual(tui.on_event(self.st, ('click', 5, 1)), [])                              # 顶部空行
        self.assertEqual(tui.on_event(self.st, ('click', 5, 2)), [('goto', '_outside')])          # 顶栏 Logo
        self.assertEqual(tui.on_event(self.st, ('click', 5, 35)), [])                             # 底部额度区（非末行切换条）
        self.assertEqual(tui.on_event(self.st, ('click', 5, self.row_y('总裁办公室'))), [('goto', 'zongkong')])

    def test_keys_skip_unclickable_rows(self):
        self.st.cur = self.row_y('总裁办公室') - 1
        tui.on_event(self.st, ('key', 'down'))
        self.assertEqual(self.st.rows[self.st.cur]['text'], 'leader')                  # 跳过空行和部门行
        self.assertEqual(tui.on_event(self.st, ('key', 'enter')), [('goto', 'app')])

    def test_wheel_scrolls_within_bounds(self):
        self.st.size = (36, 12)
        for _ in range(50): tui.on_event(self.st, ('wheel', 1))
        self.assertLessEqual(self.st.top, len(self.st.rows)); bottom = self.st.top
        for _ in range(50): tui.on_event(self.st, ('wheel', -1))
        self.assertEqual(self.st.top, 0); self.assertGreater(bottom, 0)

    def test_roster_change_triggers_sync_and_new_row(self):
        self.assertEqual(tui.refresh(self.st), [])
        roster.update(lambda d: roster.add_staff(d, 'App 开发部', '文案'))
        os.utime(paths.roster_file(), (time.time() + 5, time.time() + 5))
        self.assertEqual(tui.refresh(self.st), [('sync', [])])
        self.assertIn('文案', [r.get('text') for r in self.st.rows])

    def test_broken_roster_keeps_last_and_says_so(self):
        n = len(self.st.rows)
        paths.roster_file().write_text('{坏的', encoding='utf-8'); os.utime(paths.roster_file(), (time.time() + 5, time.time() + 5))
        self.assertEqual(tui.refresh(self.st), [])
        self.assertEqual(len(self.st.rows), n); self.assertEqual(self.st.notice, '花名册读不了，先按上一份显示')
        shutil.copy(paths.repo() / 'seed' / 'roster.json', paths.roster_file()); os.utime(paths.roster_file(), (time.time() + 9, time.time() + 9))
        tui.refresh(self.st); self.assertEqual(self.st.notice, '')

    def test_hand_edit_mistakes_keep_last(self):
        # 手改花名册写错，任务栏都不能崩：编号写成列表、缺名字、engine 写成数字（都由 validate 拦下，抛 RosterError；
        # validate 没想到的写法冒出别的异常，refresh 也一样兜住）
        rows = [r.get('text') for r in self.st.rows]
        seed = (paths.repo() / 'seed' / 'roster.json').read_text(encoding='utf-8')
        for name, edit in (('编号是列表', lambda p: p.update(id=['app-ios'])),
                           ('缺名字', lambda p: p.pop('name')),
                           ('engine 是数字', lambda p: p.update(engine=1))):
            with self.subTest(name):
                self.st.notice = ''
                doc = json.loads(seed); edit(doc['people'][3])
                paths.roster_file().write_text(json.dumps(doc, ensure_ascii=False), encoding='utf-8'); self.touch_roster(5)
                self.assertEqual(tui.refresh(self.st), [])
                self.assertEqual([r.get('text') for r in self.st.rows], rows)
                self.assertEqual(self.st.notice, '花名册读不了，先按上一份显示')

    def test_write_landing_during_refresh_still_syncs_next_time(self):
        # 读完花名册之后、记修改时间之前又被写了一次：下一次刷新仍要发现变化去同步，不能就此再不同步
        real = roster.load

        def load_then_someone_writes():
            doc = real()
            roster.update(lambda d: roster.add_staff(d, 'App 开发部', '文案')); self.touch_roster(5)
            return doc
        with mock.patch.object(roster, 'load', load_then_someone_writes):
            tui.refresh(self.st)
        self.assertEqual(tui.refresh(self.st), [('sync', [])])
        self.assertIn('文案', [r.get('text') for r in self.st.rows])

    def test_click_does_not_move_keyboard_cursor(self):
        self.st.cur = self.row_y('总裁办公室') - 1
        self.assertEqual(tui.on_event(self.st, ('click', 5, self.row_y('iOS'))), [('goto', 'app-ios')])
        self.assertEqual(self.st.cur, self.row_y('总裁办公室') - 1)

    def test_refresh_keeps_keyboard_cursor_on_same_person(self):
        self.st.cur = next(i for i, r in enumerate(self.st.rows) if r.get('pid') == 'app-ios')
        roster.update(lambda d: d['people'].append(d['people'].pop(2)))
        self.touch_roster(5)
        tui.refresh(self.st)
        self.assertEqual(self.st.rows[self.st.cur].get('pid'), 'app-ios')
        roster.update(lambda d: d['people'].remove(roster.by_id(d, 'app-ios')))
        self.touch_roster(9)
        tui.refresh(self.st)
        self.assertIsNone(self.st.cur)

    def test_roster_failure_also_keeps_cursor_on_same_person(self):
        self.st.cur = next(i for i, r in enumerate(self.st.rows) if r.get('pid') == 'zongkong')
        self.fake('agents.json', json.dumps([{'kind': 'interactive', 'state': 'blocked', 'pid': 4242,
                                              'sessionId': '0e0e0e0e-0000-4000-8000-000000000001'}]))
        (paths.cache_dir() / 'status.json').unlink()
        paths.roster_file().write_text('{坏的', encoding='utf-8')
        self.touch_roster(5)
        tui.refresh(self.st)
        self.assertEqual(self.st.rows[self.st.cur]['kind'], 'person')
        self.assertEqual(self.st.rows[self.st.cur]['pid'], 'zongkong')

    def test_removed_persons_own_taskbar_does_not_sync(self):
        # 被删的人那页的任务栏不去同步：同步会把它自己所在的标签页关掉，关到一半它自己就没了，回不到原来那页
        gone, outside = tui.State(me='tob'), tui.State(me='_outside')
        tui.refresh(gone); tui.refresh(outside)
        roster.update(lambda d: d['people'].remove(roster.by_id(d, 'tob'))); self.touch_roster(5)
        self.assertEqual(tui.refresh(gone), [])
        # I6：同步时带上「上一份有、这一份没有」的编号，只关这些人的页
        self.assertEqual(tui.refresh(outside), [('sync', ['tob'])])
        self.assertEqual(tui.refresh(self.st), [('sync', ['tob'])])

    def test_click_more_row_only_scrolls(self):
        self.st.size = (36, 12)                     # 可见 9 行（12 行高，底部 3 行），最后一行是「▼ 下面还有 N 行」
        self.assertEqual(tui.on_event(self.st, ('click', 5, 9)), [])
        self.assertGreater(self.st.top, 0)

    def test_scroll_to_me_in_a_short_window(self):
        st = tui.State(me='agy', size=(60, 8)); tui.refresh(st)
        tui.scroll_to_me(st)
        _, win = render.window(st.rows, st.top, 8 - tui.bottom_height(8))
        self.assertIn('agy', [r.get('pid') for i, r in win if i is not None])

    def test_bottom_height_and_visible_rows(self):
        self.assertEqual((tui.bottom_height(23), tui.bottom_height(24)), (3, 10))
        self.assertEqual((tui._vis(tui.State(me='app', size=(36, 40))), tui._vis(tui.State(me='app', size=(36, 12)))), (30, 9))

    def test_bottom_height_adds_one_only_when_another_org_exists(self):
        self.put_orgs(both=False)
        self.assertEqual((tui.bottom_height(23), tui.bottom_height(24)), (3, 10))
        self.put_orgs()
        self.assertEqual((tui.bottom_height(23), tui.bottom_height(24)), (4, 12))

    def test_bottom_lines_follow_height_and_keep_exact_width(self):
        lim = {'five': (1, None), 'week': (2, None), 'age': 1, 'mtime': 100}
        for both, h in ((False, 23), (False, 24), (True, 23), (True, 24)):
            with self.subTest(both=both, h=h):
                self.put_orgs(both=both)
                with mock.patch.object(render, 'read_limits', return_value=lim):
                    lines = tui.bottom_lines(self.st, 36, h, 1000)
                self.assertEqual(len(lines), tui.bottom_height(h))
                self.assertTrue(all(render.dw(render.plain(line)) in (0, 36) for line in lines))

    def test_bottom_lines_swap_pools_in_agy_mode_and_stay_identical_in_claude_mode(self):
        now = 1797400000.0
        r5 = now + 3600
        rw = now + 4 * 86400
        expect_date = time.strftime('%m-%d', time.localtime(rw))
        paths.usage_file().write_text(json.dumps({'rate_limits': {
            'five_hour': {'used_percentage': 96, 'resets_at': r5},
            'seven_day': {'used_percentage': 82, 'resets_at': rw},
        }}), encoding='utf-8')
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        paths.agy_usage_file().write_text(json.dumps({
            'fetched_at': now - 20,
            'usage': {
                'gemini': {
                    'five_hour': {'percent': 18, 'reset': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now + 2400))},
                    'weekly': {'percent': 35, 'reset': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now + 2 * 86400))},
                },
                '3p': {
                    'five_hour': {'percent': 7, 'reset': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now + 2400))},
                    'weekly': {'percent': 50, 'reset': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now + 2 * 86400))},
                },
            },
        }), encoding='utf-8')

        # 1. Claude 模式下 bottom_lines 输出与直接拼 claude_lines(full=True) + claude_lower_lines + switch_tip_line 逐字一致
        self.st.top_engine = 'Claude'
        self.st.quota_engine = 'Claude'
        for p in self.st.people:
            if p.get('role') == 'console':
                p['engine'] = 'Claude'
        for both in (False, True):
            self.put_orgs(both=both)
            cached = tui.org.cached()
            want = (render.claude_lines(render.read_limits(), 36, now, tui.bottom_notice(self.st, now=now), cached, full=True)
                    + render.claude_lower_lines(cached, render.read_helper_limits(now, with_resets=True), 36, now)
                    + [render.switch_tip_line(36)])
            got = tui.bottom_lines(self.st, 36, 30, now, org_state=cached)
            self.assertEqual(got, want)

        # 2. Agy 模式下换位：上方是 Agy 桶进度条，下方是两个 Claude 号和 Grok；行数严格等于 bottom_height
        self.st.top_engine = 'Agy'
        self.st.quota_engine = 'Agy'
        for p in self.st.people:
            if p.get('role') == 'console':
                p['engine'] = 'Agy'
        for both, h in ((False, 23), (False, 24), (True, 23), (True, 24)):
            self.put_orgs(both=both)
            for width in (20, 24, 30, 36, 44):
                with self.subTest(both=both, h=h, width=width):
                    lines = tui.bottom_lines(self.st, width, h, now)
                    self.assertEqual(len(lines), tui.bottom_height(h))
                    self.assertEqual([render.dw(render.plain(x)) for x in lines], [width] * len(lines))

        # 下方：两个 Claude 号各占两行进度条（名字只在第一行、剩余时长），再一行 Grok，最末一行固定斜体用法提示
        self.put_orgs(both=True)
        agy_screen = [render.plain(x) for x in tui.bottom_lines(self.st, 36, 30, now)]
        self.assertEqual(len(agy_screen), tui.bottom_height(30))
        self.assertEqual(agy_screen[0].strip(), 'Agy · Gemini')
        self.assertIn('18%', agy_screen[1]); self.assertIn('40m', agy_screen[1])
        self.assertIn('35%', agy_screen[2]); self.assertIn('2d0h', agy_screen[2])
        cur5, curw, other5, otherw, grok = agy_screen[6], agy_screen[7], agy_screen[8], agy_screen[9], agy_screen[10]
        self.assertTrue(cur5.lstrip().startswith('乙组织'), cur5)
        self.assertIn('96%', cur5); self.assertIn('1h00m', cur5)
        self.assertIn('82%', curw); self.assertIn('4d0h', curw)
        self.assertTrue(other5.lstrip().startswith('甲组织'), other5)
        self.assertIn('0%', other5); self.assertNotIn('100%', other5 + otherw)   # 甲组织重置时刻 900 已过去，归 0%
        self.assertTrue(grok.lstrip().startswith('Grok'), grok)
        self.assertEqual(render.dw(curw[:curw.index('Wk')]), render.dw(otherw[:otherw.index('Wk')]))
        self.assertIn('按 T 全员切换 Claude ⇄ Agy', agy_screen[-1])

        # 只有一个号：上方照样有另一个桶两行，下方是这个号两行和 Grok 一行 + 提示一行
        self.put_orgs(both=False)
        one = [render.plain(x) for x in tui.bottom_lines(self.st, 36, 30, now)]
        self.assertEqual(len(one), tui.bottom_height(30))
        self.assertTrue(one[3].lstrip().startswith('3P'), one[3])
        self.assertTrue(one[6].lstrip().startswith('乙组织'), one[6])
        self.assertTrue(one[8].lstrip().startswith('Grok'), one[8])

        # 3. 没有 agy 数据时不抛异常，且宽度照样精确
        paths.agy_usage_file().unlink()
        no_data_lines = tui.bottom_lines(self.st, 36, 30, now)
        self.assertEqual(len(no_data_lines), tui.bottom_height(30))
        self.assertEqual([render.dw(render.plain(x)) for x in no_data_lines], [36] * len(no_data_lines))
        self.assertIn('暂无数据', render.plain(no_data_lines[1]))

    def transcript(self, *recs):
        d = paths.projects_dir() / '-Users-x'; d.mkdir(parents=True, exist_ok=True)
        f = d / (OLD3D + '.jsonl')
        f.write_text(''.join(json.dumps(r) + '\n' for r in recs), encoding='utf-8')
        return f

    def test_moved_session_is_adopted_and_drawn_with_its_own_state(self):
        # 美术在它的窗口里按了 ←：原会话不在了，后台多了一个同名的新会话，原对话记录末尾写着接到了哪里
        self.transcript({'type': 'user'}, {'type': 'continued-in', 'sessionId': OLD3D, 'continuedInSessionId': MOVED3D})
        self.fake('agents.json', json.dumps([{'kind': 'background', 'state': 'blocked', 'id': 'c0000000', 'sessionId': MOVED3D,
                                              'name': '示例App-美术', 'pid': 201}]))
        (paths.cache_dir() / 'status.json').unlink()   # setUp 那次刷新留下的空状态缓存还在有效期里
        tui.refresh(self.st)
        row = next(r for r in self.st.rows if r.get('pid') == 'app-3d')
        self.assertEqual((row['cat'], row['right']), ('wait', '等回话'))     # 不是「没开」
        self.assertEqual([r['text'] for r in self.st.rows if r['kind'] == 'outside'], [])      # 也不算任务栏以外在等的
        p = roster.by_id(roster.load(), 'app-3d')
        self.assertEqual((p['sid'], p['old_sids'], p['session']), (MOVED3D, [OLD3D], '示例App-美术'))

    def test_unchanged_transcript_is_not_read_again(self):
        # 每秒刷新：没在跑的人的对话记录，只有修改时间或大小变了才重读
        f = self.transcript({'type': 'user'})
        with mock.patch.object(moved, '_read', wraps=moved._read) as read:
            tui.refresh(self.st); tui.refresh(self.st); tui.refresh(self.st)
            self.assertEqual(read.call_count, 1)
            with open(f, 'a', encoding='utf-8') as out:
                out.write('{"type": "assistant"}\n')
            tui.refresh(self.st)
            self.assertEqual(read.call_count, 2)

    def test_click_row_numbers_in_both_heights(self):
        for h in (40, 12):
            with self.subTest(h=h):
                st = tui.State(me='app', size=(36, h)); tui.refresh(st)
                vis = tui._vis(st)
                _, win = render.window(st.rows, 0, vis)
                for y, (i, row) in enumerate(win, 1):
                    if row['kind'] == 'person':
                        self.assertEqual(tui.on_event(st, ('click', 5, y)), [('goto', row['pid'])])
                        break
                else:
                    self.fail('窗口里没有人')
                # 底部额度区的点击不换页、焦点留在左栏（末行 h>=24 时触发 T 确认）
                self.assertEqual(tui.on_event(st, ('click', 5, h - 1)), [])

    def test_b12_b13_run_handles_read_oserror_and_restores_tty_when_write_or_flush_fails(self):
        import signal
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGWINCH):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))

        for fail_step in ('write', 'flush'):
            with self.subTest(fail_step=fail_step):
                fake_in = mock.Mock()
                fake_in.fileno.return_value = 9
                fake_out = mock.Mock()
                fake_out.fileno.return_value = 10

                def on_write(s):
                    if fail_step == 'write' and '\x1b[?1000l' in s:
                        raise OSError(5, 'EIO on exit write')

                state_box = {'exiting': False}

                def on_flush():
                    if fail_step == 'flush' and state_box['exiting']:
                        raise OSError(5, 'EIO on exit flush')

                def on_read(fd, n):
                    state_box['exiting'] = True
                    raise OSError(5, 'EIO on pty close')

                fake_out.write.side_effect = on_write
                fake_out.flush.side_effect = on_flush
                with mock.patch.object(tui.sys, 'stdin', fake_in), \
                        mock.patch.object(tui.sys, 'stdout', fake_out), \
                        mock.patch.object(tui.termios, 'tcgetattr', return_value=['orig']), \
                        mock.patch.object(tui.termios, 'tcsetattr') as tcset, \
                        mock.patch.object(tui.tty, 'setraw'), \
                        mock.patch.object(tui.threading, 'Thread', return_value=mock.Mock()), \
                        mock.patch.object(tui.select, 'select', return_value=([9], [], [])), \
                        mock.patch.object(tui.os, 'read', side_effect=on_read):
                    tui.run('app')
                tcset.assert_called_once_with(9, tui.termios.TCSADRAIN, ['orig'])

    def test_b16_first_refresh_uses_dedicated_boolean_not_mtime(self):
        from company import takeover
        takeover.write_result('agy', 0, '旧结果', now=0.0)
        good_roster = paths.roster_file().read_text(encoding='utf-8')
        paths.roster_file().write_text('{坏的', encoding='utf-8')
        st = tui.State(me='app', size=(36, 40))
        tui.refresh(st)
        self.assertIsNone(st.mtime)
        takeover.write_result('agy', 1, '新接替失败原因', now=100.0)
        paths.roster_file().write_text(good_roster, encoding='utf-8')
        tui.refresh(st)
        self.assertIn('新接替失败原因', st.notice)

    def test_r1_9_run_returns_cleanly_on_entry_draw_or_spin_write_errors(self):
        import signal
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGWINCH):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        app_sid = roster.by_id(roster.load(), 'app')['sid']
        self.fake('agents.json', json.dumps([
            {'kind': 'background', 'id': 'jobapp09', 'sessionId': app_sid, 'status': 'busy', 'pid': 309},
        ]))
        (paths.cache_dir() / 'status.json').unlink(missing_ok=True)

        for err_cls in (lambda: OSError(5, 'EIO'), lambda: ValueError('closed file')):
            for phase in ('entry', 'draw_write', 'draw_flush', 'spin_write', 'spin_flush'):
                with self.subTest(err=err_cls().__class__.__name__, phase=phase):
                    fake_in = mock.Mock()
                    fake_in.fileno.return_value = 9
                    fake_out = mock.Mock()
                    fake_out.fileno.return_value = 10
                    counts = {'writes': 0, 'flushes': 0}

                    def on_write(s, phase=phase, err_cls=err_cls, counts=counts):
                        if '\x1b[?1000l' in s:
                            return
                        counts['writes'] += 1
                        if phase == 'entry' and counts['writes'] == 1:
                            raise err_cls()
                        if phase == 'draw_write' and counts['writes'] == 2:
                            raise err_cls()
                        if phase == 'spin_write' and counts['writes'] == 3:
                            raise err_cls()

                    def on_flush(phase=phase, err_cls=err_cls, counts=counts):
                        counts['flushes'] += 1
                        if phase == 'draw_flush' and counts['flushes'] == 1:
                            raise err_cls()
                        if phase == 'spin_flush' and counts['flushes'] == 2:
                            raise err_cls()

                    fake_out.write.side_effect = on_write
                    fake_out.flush.side_effect = on_flush
                    with mock.patch.object(tui.sys, 'stdin', fake_in), \
                            mock.patch.object(tui.sys, 'stdout', fake_out), \
                            mock.patch.object(tui.termios, 'tcgetattr', return_value=['orig']), \
                            mock.patch.object(tui.termios, 'tcsetattr') as tcset, \
                            mock.patch.object(tui.tty, 'setraw'), \
                            mock.patch.object(tui.threading, 'Thread', return_value=mock.Mock()), \
                            mock.patch.object(tui.select, 'select', return_value=([], [], [])):
                        self.assertIsNone(tui.run('app'))
                    tcset.assert_called_once_with(9, tui.termios.TCSADRAIN, ['orig'])

