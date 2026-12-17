"""测试公共基类：每个用例一个临时目录，环境变量全指向它，结束后原样恢复。"""
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='company-test-'))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        env = {
            'COMPANY_DATA': self.tmp / 'data',
            'COMPANY_CLAUDE': REPO / 'tests' / 'fakes' / 'claude',
            'COMPANY_ZELLIJ': REPO / 'tests' / 'fakes' / 'zellij',
            'COMPANY_PS': REPO / 'tests' / 'fakes' / 'ps',          # 不看这台机器上真的进程
            'COMPANY_PROJECTS': self.tmp / 'projects',
            'COMPANY_USAGE': self.tmp / 'usage.json',
            'COMPANY_CLAUDE_CONFIG': self.tmp / 'claude.json',   # 不存在的文件：测试不读老板真实的组织登录状态
            'COMPANY_DSH': REPO / 'tests' / 'fakes' / 'dsh',   # 也起不了真的 DeepSeek 框架
            'COMPANY_DSH_HOME': self.tmp / 'dsh-home',
            'COMPANY_GROK': REPO / 'tests' / 'fakes' / 'grok',
            'COMPANY_AGY': self.tmp / 'agy',   # 包装脚本：产品代码清了环境变量，FAKE_DIR 只能写死在这里
            'COMPANY_AGY_SETTINGS': self.tmp / 'agy-settings.json',
            'COMPANY_AGY_BRAIN': self.tmp / 'agy-brain',
            'COMPANY_AGY_USAGE_REFRESH': '/usr/bin/python3 %s' % (REPO / 'tests' / 'fakes' / 'agy_refresh'),
            'COMPANY_GROK_REFRESH': '/usr/bin/true',   # 不开真的 Grok 界面抄额度
            'COMPANY_DISK_REFRESH': '/usr/bin/true',   # 单测刷新任务栏不起真的后台硬盘测量
            'COMPANY_OSASCRIPT': '/usr/bin/false',     # 单测不跑真的 osascript，量的地方显式 mock
            'COMPANY_CLAUDE_SETTINGS': self.tmp / 'settings.json',   # 装好开工卡钩子：默认自检全过
            'COMPANY_SELFCHECK': REPO / 'tests' / 'fakes' / 'selfcheck',
            'COMPANY_RESUME': '/usr/bin/true',
            'COMPANY_MAIL_DELIVER': '/usr/bin/true',
            'COMPANY_PAIBAN_KEY_FILE': self.tmp / 'paiban-key',
            'COMPANY_PAIBAN_URL': 'https://paiban.test',
            'COMPANY_SESSION': 'test-session',
            'FAKE_DIR': self.tmp,
        }
        (self.tmp / 'settings.json').write_text(json.dumps({'hooks': {'SessionStart': [{'hooks': [
            {'type': 'command', 'command': '/usr/bin/python3 /x/bin/superclaude card 2>/dev/null || true'}]}]}}), encoding='utf-8')
        (self.tmp / 'agy').write_text('#!/bin/sh\nFAKE_DIR=%s exec /usr/bin/python3 %s "$@"\n' % (
            self.tmp, REPO / 'tests' / 'fakes' / 'agy'), encoding='utf-8')
        (self.tmp / 'agy').chmod(0o755)
        (self.tmp / 'agy-settings.json').write_text(json.dumps(
            {'model': 'Gemini 4 Neon (XHigh)', 'permissions': {'allow': ['command(agy)']}}), encoding='utf-8')
        old = {k: os.environ.get(k) for k in tuple(env) + ('CLAUDE_CODE_SESSION_ID', 'ANTIGRAVITY_CONVERSATION_ID')}
        self.addCleanup(self._restore, old)
        os.environ.update({k: str(v) for k, v in env.items()})
        os.environ.pop('CLAUDE_CODE_SESSION_ID', None)
        os.environ.pop('ANTIGRAVITY_CONVERSATION_ID', None)
        from company import agyrun, mail, moved, paths, posts, status
        for store in (paths._json_cache, posts._rep_cache, status._ctx, status._lim, status._miss,
                      moved._seen, moved._miss, agyrun._handover_mail_cache, mail._idx_err_at):
            store.clear()

    @staticmethod
    def _restore(old):
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def fake_home(self):
        """agy 的测试用：本测试的 HOME 换成临时目录。不放进 setUp：别的测试里的 git 提交要读真的 ~/.gitconfig。"""
        home = self.tmp / 'home'
        for n in ('.ssh', '.gemini', '.agents'):
            (home / n).mkdir(parents=True, exist_ok=True)
        self.addCleanup(self._restore, {'HOME': os.environ.get('HOME')})
        os.environ['HOME'] = str(home)
        return home

    @property
    def fakedir(self):
        return Path(os.environ['FAKE_DIR'])

    def fake(self, name, text):
        (self.fakedir / name).write_text(text, encoding='utf-8')

    def unfake(self, name):
        (self.fakedir / name).unlink()

    def _claude_rows(self):
        p = self.fakedir / 'calls.jsonl'
        return [json.loads(x) for x in p.read_text(encoding='utf-8').splitlines()] if p.exists() else []

    def calls(self):
        return [r['argv'] for r in self._claude_rows()]

    def call_cwds(self):
        return [r['cwd'] for r in self._claude_rows()]

    def calls_after(self, fn):
        """执行 fn，返回执行期间新增的假 claude 调用。"""
        n = len(self.calls())
        fn()
        return self.calls()[n:]
