import json
import os
import time
from unittest import mock

from company import paths, roster, tui
from tests.helpers import Case


class TestKimiTui(Case):
    def setUp(self):
        super().setUp()
        self.fake('agents.json', '[]')
        roster.load()
        self.state = tui.State(me='app', size=(36, 40))
        tui.refresh(self.state)

    def test_parse_input_accepts_ss3_arrows_and_newline(self):
        self.assertEqual(tui.parse_input(b'\x1bOA\x1bOB\n'),
                         [('key', 'up'), ('key', 'down'), ('key', 'enter')])

    def test_keyboard_selection_stops_at_both_boundaries(self):
        clickable = [i for i, row in enumerate(self.state.rows) if row['kind'] in tui.CLICKABLE and row.get('pid')]
        self.state.cur = clickable[0]
        tui.on_event(self.state, ('key', 'up'))
        self.assertEqual(self.state.cur, clickable[0])
        self.state.cur = clickable[-1]
        tui.on_event(self.state, ('key', 'down'))
        self.assertEqual(self.state.cur, clickable[-1])

    def test_mtime_only_change_still_requests_tab_sync(self):
        when = time.time() + 5
        os.utime(str(paths.roster_file()), (when, when))
        self.assertEqual(tui.refresh(self.state), [('sync', [])])

    def test_switch_notice_disappears_at_exact_ten_minutes(self):
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        paths.org_state_file().write_text(json.dumps({
            'uuid': 'b', 'name': '乙组织', 'type': 'claude_max', 'switched_at': 1000,
            'orgs': {'b': {'name': '乙组织', 'type': 'claude_max'}}}), encoding='utf-8')
        self.state.notice = self.state.check = ''
        with mock.patch.object(tui.time, 'time', return_value=1600):
            self.assertEqual(tui.bottom_notice(self.state), '')
