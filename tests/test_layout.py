import json

from company import ext, layout, roster
from tests.helpers import Case


class TestLayout(Case):
    def setUp(self):
        super().setUp(); self.people = roster.people(roster.load())
        self.fake('tabs.txt', ''.join(p['id'] + '\n' for p in self.people) + '_outside\n'); self.fake('active_tab', 'app')

    def tabs(self): return (self.fakedir / 'tabs.txt').read_text(encoding='utf-8').split()

    def active(self): return (self.fakedir / 'active_tab').read_text(encoding='utf-8').strip()

    def zj_calls(self):
        return [json.loads(x)[1:] for x in (self.fakedir / 'zj_calls.jsonl').read_text(encoding='utf-8').splitlines()]

    def test_layout_has_a_tab_per_person_plus_outside(self):
        kdl = layout.layout_kdl(self.people)
        for p in self.people:
            self.assertIn('tab name="%s"' % p['id'], kdl)
        self.assertIn('tab name="_outside"', kdl)
        tab = layout.tab_kdl('app')
        self.assertIn('ui', tab); self.assertIn('pane', tab); self.assertIn('size=%d' % (layout.SIDE + 1), tab)

    def test_zellij_config_disables_pane_frames(self):
        cfg = (layout.paths.repo() / 'zellij' / 'config.kdl').read_text(encoding='utf-8')
        self.assertIn('pane_frames false', cfg)
        self.assertNotIn('pane_frames true', cfg)

    def test_dialog_pane_has_no_name(self):
        kdl = layout.tab_kdl('app')
        self.assertNotIn('对话位', kdl); self.assertIn('pane focus=true name="" command', kdl)

    def test_sync_is_noop_when_equal(self):
        self.assertEqual(layout.sync_tabs(self.people), ([], []))

    def test_sync_adds_and_closes(self):
        new = {'id': 'app-2', 'dept': 'App 开发部', 'name': '文案', 'role': 'staff', 'engine': 'Claude'}
        people = [p for p in self.people if p['id'] != 'tob'] + [new]
        self.assertEqual(layout.sync_tabs(people, gone=['tob']), (['app-2'], ['tob']))
        self.assertIn('app-2', self.tabs()); self.assertNotIn('tob', self.tabs()); self.assertIn('_outside', self.tabs())
        self.assertEqual(self.active(), 'app')
        self.assertEqual(layout.sync_tabs(people, gone=['tob']), ([], []))

    def test_close_by_tab_id_without_switching(self):
        # I6：关的不是当前页：按 tab_id 直接关，不切页、不动焦点
        tid = next(t[2] for t in ext.tabs() if t[0] == 'tob')
        n = len(self.zj_calls())
        self.assertEqual(layout.sync_tabs([p for p in self.people if p['id'] != 'tob'], gone=['tob']), ([], ['tob']))
        self.assertEqual(self.zj_calls()[n:], [['list-tabs', '-s', '-j'], ['close-tab', '--tab-id', str(tid)]])
        self.assertNotIn('tob', self.tabs()); self.assertEqual(self.active(), 'app')

    def test_closing_the_active_tab_lands_on_console(self):
        self.fake('active_tab', 'tob')
        layout.sync_tabs([p for p in self.people if p['id'] != 'tob'], gone=['tob'])
        self.assertNotIn('tob', self.tabs())
        self.assertEqual(self.active(), 'zongkong')
        # 落到别的页也要把焦点给右边的对话位，不然他打的字被任务栏吞掉
        self.assertEqual(self.zj_calls()[-2:], [['go-to-tab-name', 'zongkong'], ['move-focus', 'right']])

    def test_sync_goes_back_even_when_a_command_fails(self):
        # 新建标签页会换掉当前页：中途出错也要回到原来那页，焦点给对话位
        self.fake('zj_fail_on', 'new-tab')
        new = {'id': 'app-2', 'dept': 'App 开发部', 'name': '文案', 'role': 'staff', 'engine': 'Claude'}
        with self.assertRaises(ext.ExtError):
            layout.sync_tabs(self.people + [new])
        self.assertEqual(self.active(), 'app')
        self.assertEqual(self.zj_calls()[-2:], [['go-to-tab-name', 'app'], ['move-focus', 'right']])

    def test_sync_only_closes_tabs_of_people_just_removed(self):
        # I6：只关「上一份花名册里有、现在没有」的；老板自己开的页（带不带空格都一样）、不在 gone 里的一律不碰
        self.fake('tabs.txt', (self.fakedir / 'tabs.txt').read_text(encoding='utf-8') + 'Tab #9\nnotes\n')
        people = [p for p in self.people if p['id'] not in ('tob', 'food')]
        self.assertEqual(layout.sync_tabs(people, gone=['tob']), ([], ['tob']))
        lines = (self.fakedir / 'tabs.txt').read_text(encoding='utf-8').splitlines()
        for kept in ('Tab #9', 'notes', 'food', '_outside'):
            self.assertIn(kept, lines)
        self.assertNotIn('tob', lines)
        self.assertEqual(layout.sync_tabs(people), ([], []))       # 没有 gone：什么都不关

    def test_goto_focuses_right_on_both_tabs(self):
        # 先把离开的那页焦点还给对话位，再切页，再把到达那页的焦点给对话位
        layout.goto('app-ios')
        self.assertEqual(self.zj_calls(), [['move-focus', 'right'], ['go-to-tab-name', 'app-ios'], ['move-focus', 'right']])
        self.assertEqual(self.active(), 'app-ios')

    def test_sync_waits_when_new_tab_returns_empty_on_router_timeout(self):
        # zellij 0.44.3 高负载下 new-tab 超 1 秒先空手返回，异步落页后才变成 active；sync_tabs 须等它落完再切回原页
        from unittest import mock
        calls = []
        tabs_seq = [
            [('zongkong', False, 0), ('app', True, 1), ('_outside', False, 9)],
            [('zongkong', False, 0), ('app', True, 1), ('app-2', False, 2), ('_outside', False, 9)],
            [('zongkong', False, 0), ('app', False, 1), ('app-2', True, 2), ('_outside', False, 9)],
        ]
        with mock.patch.object(layout.ext, 'tabs', side_effect=lambda: tabs_seq.pop(0)), \
                mock.patch.object(layout.ext, 'zj', side_effect=lambda *a: (calls.append(a), '')[1]), \
                mock.patch('time.sleep'):
            new = {'id': 'app-2', 'dept': 'App 开发部', 'name': '文案', 'role': 'staff', 'engine': 'Claude'}
            layout.sync_tabs([p for p in self.people if p['id'] in ('zongkong', 'app')] + [new])
        self.assertEqual(tabs_seq, [])
        self.assertEqual([c[0] for c in calls], ['new-tab', 'go-to-tab-name', 'move-focus'])
        self.assertEqual(calls[1], ('go-to-tab-name', 'app'))

    def test_2_6_closed_outside_tab_is_restored_by_sync_and_goto(self):
        self.fake('tabs.txt', ''.join(p['id'] + '\n' for p in self.people))
        self.assertNotIn('_outside', self.tabs())
        self.assertEqual(layout.sync_tabs(self.people), (['_outside'], []))
        self.assertIn('_outside', self.tabs())
        self.assertEqual(self.active(), 'app')

        # 还没触发花名册变更时直接点去 _outside 页，也能自己补回来并切过去
        self.fake('tabs.txt', ''.join(p['id'] + '\n' for p in self.people))
        layout.goto('_outside')
        self.assertIn('_outside', self.tabs())
        self.assertEqual(self.active(), '_outside')

    def test_a2_6_goto_and_sync_tabs_share_new_tab_wait_helper(self):
        from unittest import mock
        self.assertTrue(callable(getattr(layout, '_new_tab', None)))
        with mock.patch.object(layout, '_new_tab', wraps=layout._new_tab) as spy_new:
            self.fake('tabs.txt', ''.join(p['id'] + '\n' for p in self.people))
            layout.sync_tabs(self.people)
            self.fake('tabs.txt', ''.join(p['id'] + '\n' for p in self.people))
            layout.goto('_outside')
        self.assertEqual([c.args[0] for c in spy_new.call_args_list], ['_outside', '_outside'])


