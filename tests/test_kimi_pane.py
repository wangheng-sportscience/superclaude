from unittest import mock

from company import agy, pane, roster
from tests.helpers import Case


class TestKimiPane(Case):
    def test_fold_empty_text_returns_one_empty_line(self):
        self.assertEqual(pane._fold('', 20), [''])

    def test_helper_ignores_malformed_current_assist_record(self):
        person = {'id': 'agy', 'name': 'agy', 'role': 'helper', 'engine': 'Agy'}
        snap = {'by_sid': {}, 'assists': [{'engine': 'Agy', 'dept': '部门', 'task': '任务', 'started': '不知道什么时候'}]}
        with mock.patch.object(pane.assist, 'recent', return_value=[]):
            lines, argv, up = pane.plan(person, snap, None)
        self.assertEqual(argv, [agy.binary(), '--mode', 'auto', '--remote-control', '--settings', agy.ALLOW_OUTSIDE])
        self.assertFalse(up)
        self.assertFalse(any('现在在帮' in line for line in lines))

    def test_non_claude_attach_does_not_read_roster_or_install_watch(self):
        cmd = ['agy', '--mode', 'auto', '--remote-control']
        with mock.patch.object(pane, '_run_child', return_value=(0, False)) as run_child, \
                mock.patch.object(pane.roster, 'load', side_effect=AssertionError('不该读花名册')):
            self.assertEqual(pane._attach('agy', cmd), (0, False))
        run_child.assert_called_once_with(cmd)
