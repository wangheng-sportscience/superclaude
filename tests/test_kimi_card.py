import json
from unittest import mock

from company import card, paths, roster
from tests.helpers import Case


class TestKimiCard(Case):
    def setUp(self):
        super().setUp()
        self.doc = roster.load()

    def test_bad_starting_marker_is_ignored(self):
        path = paths.starting_file('App 开发部-新人')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{坏的', encoding='utf-8')
        self.assertIsNone(card.text_for(self.doc, '未知', title='App 开发部-新人', now=1000))

    def test_mark_starting_write_failure_is_silent(self):
        with mock.patch.object(card.paths, 'starting_file', side_effect=OSError('不能写')):
            card.mark_starting('App 开发部-新人', 'app-ios', now=1000)
        self.assertFalse(paths.starting_file('App 开发部-新人').exists())
