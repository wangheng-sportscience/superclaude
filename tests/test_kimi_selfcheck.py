import json
import os
import time
from unittest import mock

from company import paths, roster, selfcheck
from tests.helpers import Case


class TestKimiSelfcheck(Case):
    def setUp(self):
        super().setUp()
        paths.usage_file().write_text('{}', encoding='utf-8')
        roster.load()

    def test_usage_at_exact_age_threshold_is_not_stale(self):
        now = time.time()
        old = now - selfcheck.USAGE_MAX_AGE
        os.utime(str(paths.usage_file()), (old, old))
        self.assertEqual(selfcheck.run(now=now), [])

    def test_malformed_hook_entries_mean_not_installed(self):
        paths.claude_settings().write_text(json.dumps({'hooks': {'SessionStart': [None]}}), encoding='utf-8')
        self.assertFalse(selfcheck._hook_installed())

    def test_cached_non_object_is_ignored(self):
        paths.cache_dir().mkdir(parents=True, exist_ok=True)
        (paths.cache_dir() / 'selfcheck.json').write_text('[]', encoding='utf-8')
        self.assertIsNone(selfcheck.cached())

    def test_maybe_start_at_exact_interval_is_due(self):
        with mock.patch.object(selfcheck.ext, 'start_detached', return_value=True) as start:
            self.assertTrue(selfcheck.maybe_start(now=1000))
            self.assertTrue(selfcheck.maybe_start(now=1000 + selfcheck.INTERVAL))
        self.assertEqual(start.call_count, 2)
