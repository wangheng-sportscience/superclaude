from unittest import mock

from company import ext
from tests.helpers import Case


class TestKimiExt(Case):
    def test_start_detached_reaps_finished_handles(self):
        original = ext._DETACHED[:]
        self.addCleanup(ext._DETACHED.__setitem__, slice(None), original)
        finished = mock.Mock()
        finished.poll.return_value = 0
        child = mock.Mock()
        child.poll.return_value = None
        ext._DETACHED.append(finished)
        with mock.patch.object(ext.subprocess, 'Popen', return_value=child):
            self.assertTrue(ext.start_detached(['/bin/true']))
        self.assertNotIn(finished, ext._DETACHED)
        self.assertIn(child, ext._DETACHED)

    def test_start_detached_rejects_invalid_argv(self):
        with mock.patch.object(ext.subprocess, 'Popen', side_effect=ValueError('坏参数')):
            self.assertFalse(ext.start_detached([]))

    def test_tabs_rejects_non_object_entries(self):
        with mock.patch.object(ext, 'zj', return_value='[1]'):
            with self.assertRaisesRegex(ext.ExtError, '输出看不懂'):
                ext.tabs()

    def test_empty_image_preview_output_is_none(self):
        with mock.patch.object(ext, '_run', return_value=(0, '', '')):
            self.assertIsNone(ext.image_preview(str(self.tmp / '没有.png')))
