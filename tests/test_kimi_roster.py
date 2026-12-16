import os
from unittest import mock

from company import paths, roster
from tests.helpers import Case


class TestKimiRoster(Case):
    def test_validate_rejects_empty_document(self):
        with self.assertRaisesRegex(roster.RosterError, 'depts 和 people'):
            roster.validate({})

    def test_validate_rejects_person_without_name(self):
        doc = roster.load()
        del doc['people'][1]['name']
        with self.assertRaisesRegex(roster.RosterError, '缺编号或名字'):
            roster.validate(doc)

    def test_setting_same_session_does_not_duplicate_old_sid(self):
        doc = roster.load()
        person = roster.by_id(doc, 'app-3d')
        roster.set_session(doc, person['id'], person['session'], person['sid'])
        self.assertNotIn('old_sids', person)

    def test_add_staff_requires_a_department_leader(self):
        doc = roster.load()
        doc['people'].remove(roster.by_id(doc, 'app'))
        with self.assertRaisesRegex(roster.RosterError, '没有 leader'):
            roster.add_staff(doc, 'App 开发部', '文案')

    def test_update_callback_error_leaves_roster_unchanged(self):
        roster.load()
        before = paths.roster_file().read_bytes()

        def fail(doc):
            doc['people'].pop()
            raise RuntimeError('取消')

        with self.assertRaisesRegex(RuntimeError, '取消'):
            roster.update(fail)
        self.assertEqual(paths.roster_file().read_bytes(), before)

    def test_atomic_replace_failure_cleans_temp_and_preserves_roster(self):
        roster.load()
        before = paths.roster_file().read_bytes()
        with mock.patch.object(roster.os, 'replace', side_effect=OSError('不能替换')):
            with self.assertRaisesRegex(OSError, '不能替换'):
                roster.update(lambda doc: roster.add_staff(doc, 'App 开发部', '文案'))
        self.assertEqual(paths.roster_file().read_bytes(), before)
        self.assertEqual(list(paths.data().glob('roster.json.*')), [])
