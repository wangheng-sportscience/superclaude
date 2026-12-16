import os
import time
from unittest import mock

from company import handoff, paths, posts, roster, status
from tests.helpers import Case

NEW_SID = 'ab12cd34-0000-4000-8000-00000000abcd'


class TestKimiHandoff(Case):
    def setUp(self):
        super().setUp()
        self.doc = roster.load()
        self.person = roster.by_id(self.doc, 'app-3d')

    def complete_post(self):
        path = paths.post_file(self.person['id'])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(''.join('## %s\n有内容\n' % section for section in posts.SECTIONS), encoding='utf-8')
        return path

    def test_resolve_accepts_fullwidth_slash(self):
        found, message = handoff._resolve('App 开发部／美术', self.doc, None)
        self.assertEqual(message, '')
        self.assertEqual(found['id'], 'app-3d')

    def test_missing_person_after_lock_is_refused(self):
        self.assertEqual(handoff._handoff(None, {'by_sid': {}}, None),
                         (1, '这个人已经不在花名册上了。'))

    def test_non_utf8_post_is_refused_before_starting_session(self):
        path = paths.post_file(self.person['id'])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'\xff')
        with mock.patch.object(handoff.ext, 'bg_new') as bg_new:
            code, message = handoff._handoff(self.person, {'by_sid': {}}, None)
        self.assertEqual(code, 1)
        self.assertIn('岗位文件', message)
        bg_new.assert_not_called()

    def test_post_at_exact_freshness_threshold_is_accepted(self):
        post = self.complete_post()
        now = time.time()
        old = now - handoff.POST_FRESH
        os.utime(str(post), (old, old))
        snap = {'by_sid': {self.person['sid']: {'alive': False}}}
        with mock.patch.object(handoff.time, 'time', return_value=now), \
                mock.patch.object(status, 'last_active', return_value=now), \
                mock.patch.object(handoff.ext, 'bg_new', return_value='ab12cd34') as bg_new, \
                mock.patch.object(handoff.call, '_find_sid', return_value=NEW_SID):
            code, message = handoff._handoff(self.person, snap, None)
        self.assertEqual(code, 0, message)
        bg_new.assert_called_once()
        self.assertEqual(roster.by_id(roster.load(), 'app-3d')['sid'], NEW_SID)
