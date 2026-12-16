import datetime
import json
from unittest import mock

from company import call, decide, paths, resume, roster
from tests.helpers import Case

ANSWER_TS = datetime.datetime(2026, 11, 28, 1, 12, tzinfo=datetime.timezone.utc).timestamp()
CREATED = '2026-11-28T00:30:00+08:00'


class TestKimiDecideDelivery(Case):
    def setUp(self):
        super().setUp()
        roster.load()
        self.app = roster.by_id(roster.load(), 'app')
        self.console = roster.by_id(roster.load(), 'zongkong')
        self.sync_patch = mock.patch.object(decide, 'sync')
        self.sync = self.sync_patch.start()
        self.addCleanup(self.sync_patch.stop)
        self.push_patch = mock.patch.object(decide, '_push')
        self.push = self.push_patch.start()
        self.addCleanup(self.push_patch.stop)
        self.limit_patch = mock.patch.object(resume, 'limit_event', return_value=None)
        self.limit_patch.start()
        self.addCleanup(self.limit_patch.stop)
        self.history_patch = mock.patch.object(call, 'history_tokens', return_value=0)
        self.history = self.history_patch.start()
        self.addCleanup(self.history_patch.stop)
        self.restart_patch = mock.patch.object(call, 'restart_idle', return_value=('woke', '重连了'))
        self.restart = self.restart_patch.start()
        self.addCleanup(self.restart_patch.stop)

    def make_item(self, person, number, answer_ts=ANSWER_TS, title='发不发 1.0.9', delivered=False):
        spec = decide._validate({'title': title})
        item = decide._new_item(person, spec, number, CREATED)
        item.update(state='answered', delivered=delivered, pushed=True,
                    answer={'choice': 'A', 'note': '就这么办', 'ts': answer_ts})
        item['answers'] = [item['answer']]
        path = paths.decisions_dir() / person['id'] / ('%d.json' % number)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(item, ensure_ascii=False), encoding='utf-8')
        return item

    def local(self, pid, number=1):
        return json.loads((paths.decisions_dir() / pid / ('%d.json' % number)).read_text(encoding='utf-8'))

    def test_answer_at_exact_quiet_threshold_is_delivered(self):
        self.make_item(self.app, 1)
        out = decide.deliver(now=ANSWER_TS + decide.QUIET)
        self.assertEqual(len(out), 1)
        self.restart.assert_called_once()
        self.assertTrue(self.local('app')['delivered'])

    def test_different_owners_are_delivered_in_separate_wakes(self):
        self.make_item(self.app, 1)
        self.make_item(self.console, 1, title='系统的一件事')
        out = decide.deliver(now=ANSWER_TS + decide.QUIET)
        self.assertEqual(self.restart.call_count, 2)
        self.assertEqual(len(out), 2)
        for args in self.restart.call_args_list:
            self.assertIn('回了下面 1 件', args.args[1])

    def test_new_answer_for_one_owner_does_not_delay_another_owner(self):
        self.make_item(self.app, 1, answer_ts=ANSWER_TS + 100)
        self.make_item(self.console, 1, title='系统的一件事')
        out = decide.deliver(now=ANSWER_TS + decide.QUIET)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0][0]['id'], 'zongkong')
        self.assertFalse(self.local('app')['delivered'])
        self.assertTrue(self.local('zongkong')['delivered'])

    def test_owner_without_session_is_not_restarted(self):
        self.make_item(self.app, 1)
        roster.update(lambda doc: roster.by_id(doc, 'app').pop('sid'))
        self.assertEqual(decide.deliver(now=ANSWER_TS + decide.QUIET), [])
        self.restart.assert_not_called()
        self.assertFalse(self.local('app')['delivered'])

    def test_unknown_history_length_does_not_block_delivery(self):
        self.make_item(self.app, 1)
        self.history.return_value = None
        self.assertEqual(len(decide.deliver(now=ANSWER_TS + decide.QUIET)), 1)
        self.restart.assert_called_once()

    def test_failed_owner_does_not_block_later_owner(self):
        self.make_item(self.app, 1)
        self.make_item(self.console, 1, title='系统的一件事')
        self.restart.side_effect = [('fail', '原进程一直没退出'), ('woke', '重连了')]
        decide.deliver(now=ANSWER_TS + decide.QUIET)
        self.assertEqual(self.restart.call_count, 2)
        self.assertEqual(self.local('app')['tries'], 1)
        self.assertFalse(self.local('app')['delivered'])
        self.assertTrue(self.local('zongkong')['delivered'])

    def test_delivered_answer_at_exact_recent_threshold_needs_no_sync(self):
        self.make_item(self.app, 1, delivered=True)
        self.assertEqual(decide.deliver(now=ANSWER_TS + decide.RECENT), [])
        self.sync.assert_not_called()
        self.restart.assert_not_called()

    def test_delivered_answer_inside_recent_window_still_syncs_changed_mind(self):
        self.make_item(self.app, 1, delivered=True)
        self.assertEqual(decide.deliver(now=ANSWER_TS + decide.RECENT - 1), [])
        self.sync.assert_called_once_with()
        self.restart.assert_not_called()

    def test_automatic_delivery_omits_empty_note(self):
        item = self.make_item(self.app, 1)
        item['answer'].update(choice=None, note='')
        path = paths.decisions_dir() / 'app' / '1.json'
        path.write_text(json.dumps(item, ensure_ascii=False), encoding='utf-8')
        decide.deliver(now=ANSWER_TS + decide.QUIET)
        text = self.restart.call_args.args[1]
        self.assertIn('他没选选项', text)
        self.assertNotIn('他的原话', text)
