from company import layout, roster
from tests.helpers import Case


class TestKimiLayout(Case):
    def test_empty_people_still_create_focused_outside_tab(self):
        text = layout.layout_kdl([])
        self.assertEqual(text.count('tab name='), 1)
        self.assertIn('tab name="_outside" focus=true', text)

    def test_gone_tab_still_in_roster_is_not_closed(self):
        people = roster.people(roster.load())
        self.fake('tabs.txt', ''.join(person['id'] + '\n' for person in people) + '_outside\n')
        self.fake('active_tab', 'app')
        self.assertEqual(layout.sync_tabs(people, gone=['app']), ([], []))
        self.assertIn('app', (self.fakedir / 'tabs.txt').read_text(encoding='utf-8').splitlines())
