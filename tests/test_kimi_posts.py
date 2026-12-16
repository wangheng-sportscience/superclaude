import time
from pathlib import Path
from unittest import mock

from company import paths, posts
from tests.helpers import Case


class TestKimiPosts(Case):
    def test_empty_post_is_missing_every_section(self):
        self.assertEqual(posts.missing_sections(''), list(posts.SECTIONS))

    def test_described_report_does_not_break_next_numeric_suffix(self):
        now = time.mktime((2026, 11, 18, 14, 5, 9, 0, 0, -1))
        directory = paths.reports_dir('app-3d')
        directory.mkdir(parents=True, exist_ok=True)
        (directory / '20261118-140509-折行.md').write_text('做完了\n', encoding='utf-8')
        self.assertEqual(posts.new_report_path('app-3d', now).name, '20261118-140509-2.md')

    def test_latest_report_falls_back_when_newest_disappears_during_read(self):
        directory = paths.reports_dir('app-3d')
        directory.mkdir(parents=True, exist_ok=True)
        (directory / '20261118-140509.md').write_text('做完了\n旧汇报\n', encoding='utf-8')
        newest = directory / '20261118-150509.md'
        newest.write_text('等验收\n新汇报\n', encoding='utf-8')
        read_text = Path.read_text

        def remove_before_read(path, *args, **kwargs):
            if path == newest and path.exists():
                path.unlink()
            return read_text(path, *args, **kwargs)

        with mock.patch.object(Path, 'read_text', remove_before_read):
            report = posts.latest_report('app-3d')
        self.assertEqual(report['path'].name, '20261118-140509.md')
        self.assertEqual(report['state'], '做完了')

    def test_asks_ignores_table_without_data_rows(self):
        body = '## 要老板定\n| 要定什么 | 选项 |\n|---|---|\n'
        self.assertEqual(posts.asks(body), [])
