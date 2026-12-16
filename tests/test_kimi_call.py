import errno
import os
from unittest import mock

from company import call, roster
from tests.helpers import Case

NEW_SID = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'


class TestKimiCall(Case):
    def test_lock_failure_closes_file_and_is_not_reported_as_busy(self):
        handle = mock.Mock()
        with mock.patch.object(call, 'open', create=True, return_value=handle), \
                mock.patch.object(call.fcntl, 'flock', side_effect=OSError(errno.ENOLCK, '锁不可用')):
            with self.assertRaises(call._CallError) as caught:
                call._take_lock('部门', '名字')
        handle.close.assert_called_once_with()
        self.assertIn('派活锁', str(caught.exception))
        self.assertNotIn('正在被另一个会话派活', str(caught.exception))

    def test_restart_rechecks_session_id_after_taking_lock(self):
        roster.load()
        person = roster.by_id(roster.load(), 'app')
        take_lock = call._take_lock

        def changed_while_waiting(dept, name):
            lock = take_lock(dept, name)
            roster.update(lambda doc: roster.set_session(doc, 'app', '新会话', NEW_SID))
            return lock

        with mock.patch.object(call, '_take_lock', side_effect=changed_while_waiting), \
                mock.patch.object(call.ext, 'agents') as agents:
            result, message = call.restart_idle(person)
        self.assertEqual((result, message), ('skip', '花名册已经改了'))
        agents.assert_not_called()

    def test_history_ignores_old_session_that_did_not_continue_into_current(self):
        person = {'sid': 'current', 'old_sids': ['old']}
        ctx_of = mock.Mock(side_effect=lambda sid: 400000 if sid == 'old' else None)
        with mock.patch.object(call.moved, 'continued_in', return_value=False):
            self.assertIsNone(call.history_tokens(person, ctx_of))
        ctx_of.assert_called_once_with('current')
