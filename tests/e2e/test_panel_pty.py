"""端到端：在模拟终端（150 列 46 行）里用真的 zellij、假的 claude 运行 superclaude，看画面、点人、改花名册、缩窗口。
安全：只建、只删名字以 gongsi-test- 开头的 zellij 会话；不碰任何别的会话。"""
import fcntl
import json
import os
import pty
import re
import shutil
import signal
import struct
import subprocess
import tempfile
import termios
import threading
import time
import unittest
from pathlib import Path

from company import paths, render, roster
from tests.helpers import REPO, Case

BIN = str(REPO / 'bin' / 'superclaude')
PREFIX = 'gongsi-test-'
IOS_SID = 'fef073ee-474b-5605-9d56-a3951a6df728'   # 种子花名册里 iOS 的会话 ID
FOOD_SID = 'c5dde4ee-d444-50c2-a9f7-a7bd1e798994'  # 种子花名册里数据组 leader 的会话 ID
NEW_SID = 'ab12cd34-0000-4000-8000-00000000abcd'   # 假 claude 新开后台会话一律报编号 ab12cd34
_ESC = re.compile(r'\x1b\[[0-9;?<>=]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Za-z0-9]|\x1b[=>78]')   # CSI、OSC（zellij 用 ESC \ 收尾）、字符集
_SGR_RUN = r'((?:\x1b\[[0-9;]*m)+)'


def poll(fn, timeout, gap=0.2):
    """反复看 fn()，真了就返回；到点还不真就返回最后一次的结果。"""
    end = time.time() + timeout
    while True:
        v = fn()
        if v or time.time() > end:
            return v
        time.sleep(gap)


def clean_env(**extra):
    """给子进程的环境：去掉 zellij 自己的变量（跑测试的人可能就在某个 zellij 里），zellij 用真的。"""
    env = {k: v for k, v in os.environ.items() if k not in ('ZELLIJ', 'ZELLIJ_SESSION_NAME', 'ZELLIJ_PANE_ID')}
    env.update(TERM='xterm-256color', COMPANY_ZELLIJ='zellij', **extra)
    return env


def zellij(*args):
    return subprocess.run(['zellij'] + list(args), capture_output=True, text=True, timeout=45, env=clean_env())


def sessions():
    try:
        return zellij('list-sessions', '--no-formatting', '--short').stdout.split()
    except subprocess.TimeoutExpired:
        return []


def kill_session(name):
    """删掉测试自己建的会话，并确认它不在了。只认 gongsi-test- 开头的名字。"""
    assert name.startswith(PREFIX), name
    try:
        zellij('delete-session', '--force', name)
    except subprocess.TimeoutExpired:
        pass
    sock = Path(tempfile.gettempdir()) / ('zellij-%d' % os.getuid()) / 'contract_version_1' / name
    if not poll(lambda: not sock.exists() and name not in sessions(), 30, 0.5):
        raise AssertionError('测试会话没删掉：%s' % name)


def styles_before(raw, word):
    """原始输出里每处 word 前面紧挨着的那串样式码。"""
    return [m.group(1) for m in re.finditer(_SGR_RUN + re.escape(word), raw)]


class Term:
    """模拟终端：pty.fork 起命令，后台线程把主端的输出全收下来。"""

    def __init__(self, argv, env, cols=150, rows=46):
        self.buf, self.code = bytearray(), None
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            try:
                fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack('HHHH', rows, cols, 0, 0))
                os.execve(argv[0], argv, env)
            finally:
                os._exit(127)
        threading.Thread(target=self._drain, daemon=True).start()

    def _drain(self):
        while True:
            try:
                data = os.read(self.fd, 65536)
            except OSError:
                return
            if not data:
                return
            self.buf += data

    def mark(self):
        return len(self.buf)

    def raw(self, since=0):
        return bytes(self.buf[since:]).decode('utf-8', 'ignore')

    def text(self, since=0):
        return _ESC.sub('', self.raw(since))

    def wait(self, word, timeout, since=0):
        return poll(lambda: word in self.text(since), timeout)

    def write(self, data):
        os.write(self.fd, data)

    def resize(self, cols, rows):
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack('HHHH', rows, cols, 0, 0))
        os.kill(self.pid, signal.SIGWINCH)   # 改了主端的大小，再明着通知一次

    def exit_code(self):
        """还在跑返回 None。"""
        if self.code is None:
            pid, st = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                self.code = os.waitstatus_to_exitcode(st)
        return self.code

    quit_keys = b'/exit'   # close 先打的那句；None 就不打字（只读的终端、已经变成会话列表的窗口），直接从 SIGTERM 开始

    def close(self):
        """像人一样退出：打 /exit 再回车（分两次写，一起写会被当成粘贴），5 秒内没退再 SIGTERM，再等 5 秒还在才 SIGKILL。"""
        if self.exit_code() is None and self.quit_keys:
            try:
                self.write(self.quit_keys)
                time.sleep(1)
                self.write(b'\r')
            except OSError:   # 正好退了
                pass
            poll(lambda: self.exit_code() is not None, 5)
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if self.exit_code() is not None:
                break
            try:
                os.kill(self.pid, sig)
            except OSError:
                pass
            poll(lambda: self.exit_code() is not None, 5)
        os.close(self.fd)


def _agy_usage(now=None):
    t = time.time() if now is None else now
    iso = lambda sec: time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t + sec))
    return {"fetched_at": t, "usage": {
        "gemini": {"five_hour": {"percent": 0, "reset": iso(2 * 3600 + 30 * 60)},
                   "weekly": {"percent": 4, "reset": iso(23 * 3600 + 45 * 60)}},
        "3p": {"five_hour": {"percent": 12, "reset": iso(3 * 3600 + 30 * 60)},
               "weekly": {"percent": 85, "reset": iso(4 * 86400 + 12 * 3600 + 1800)}}}}


def _remove(pid):
    def fn(doc):
        doc['people'] = [p for p in doc['people'] if p['id'] != pid]
    return fn


class TestPanelPty(unittest.TestCase):
    """这几条共用一个 zellij 会话：起一次要好几秒。每条测试结束都把自己改过的东西改回去。"""

    @classmethod
    def setUpClass(cls):
        tmp = Path(tempfile.mkdtemp(prefix='company-e2e-'))
        cls.addClassCleanup(shutil.rmtree, str(tmp), True)
        cls.fakedir, cls.session = tmp, PREFIX + str(os.getpid())
        env = {'COMPANY_DATA': tmp / 'data', 'COMPANY_CLAUDE': REPO / 'tests' / 'fakes' / 'claude',
               'COMPANY_ZELLIJ': 'zellij', 'COMPANY_PS': REPO / 'tests' / 'fakes' / 'ps',
               'COMPANY_SELFCHECK': REPO / 'tests' / 'fakes' / 'selfcheck', 'COMPANY_RESUME': '/usr/bin/true',
               'COMPANY_PROJECTS': tmp / 'projects', 'COMPANY_USAGE': tmp / 'usage.json',
               'COMPANY_AGY': REPO / 'tests' / 'fakes' / 'agy', 'COMPANY_AGY_SETTINGS': tmp / 'agy-settings.json',
               'COMPANY_AGY_USAGE_REFRESH': '/usr/bin/python3 %s' % (REPO / 'tests' / 'fakes' / 'agy_refresh'),
               'COMPANY_GROK_REFRESH': '/usr/bin/true', 'COMPANY_DISK_REFRESH': '/usr/bin/true',
               'COMPANY_SESSION': cls.session, 'FAKE_DIR': tmp}
        old = {k: os.environ.get(k) for k in list(env) + ['ZELLIJ', 'ZELLIJ_SESSION_NAME', 'ZELLIJ_PANE_ID']}
        cls.addClassCleanup(Case._restore, old)
        os.environ.update({k: str(v) for k, v in env.items()})
        for k in ('ZELLIJ', 'ZELLIJ_SESSION_NAME', 'ZELLIJ_PANE_ID'):
            os.environ.pop(k, None)
        (tmp / 'agents.json').write_text('[]', encoding='utf-8')
        (tmp / 'agy-settings.json').write_text('{"model": "Gemini 4 Neon (XHigh)"}', encoding='utf-8')
        (tmp / 'data' / 'cache').mkdir(parents=True, exist_ok=True)
        (tmp / 'data' / 'cache' / 'agy-usage.json').write_text(json.dumps(_agy_usage()), encoding='utf-8')
        # 种子里有会话 ID 的人都造一份对话记录：对话记录不在的会被当成没有会话、按回车新开（I4）
        (tmp / 'projects' / '-x').mkdir(parents=True)
        for p in json.loads((REPO / 'seed' / 'roster.json').read_text(encoding='utf-8'))['people']:
            if p.get('sid'):
                (tmp / 'projects' / '-x' / (p['sid'] + '.jsonl')).write_text('{}\n', encoding='utf-8')
        cls.addClassCleanup(kill_session, cls.session)   # 先登记：起到一半出错也删
        cls.term = Term([BIN], clean_env())
        cls.term.quit_keys = None
        cls.addClassCleanup(cls.term.close)
        cls.addClassCleanup(kill_session, cls.session)   # 后登记的先跑：先删会话，客户端自己退出，close 不用往 zellij 里打 /exit
        if not cls.term.wait('Week', 20):
            raise AssertionError('20 秒内任务栏没起来，画面末尾：' + cls.term.text()[-800:])
        time.sleep(1)   # 等其余 10 个标签页的窗格与插件也在 zellij-server 里初始化完

    def fake(self, name, text):
        (self.fakedir / name).write_text(text, encoding='utf-8')

    def act(self, *args):
        r = zellij('--session', self.session, 'action', *args)
        if r.returncode != 0:
            raise AssertionError('zellij action %s 失败：%s' % (args[0], r.stderr))
        return r.stdout

    def tabs(self):
        return json.loads(poll(lambda: self.act('list-tabs', '-s', '-j').strip(), 15, 0.5) or '[]')

    def tab_names(self):
        return [t['name'] for t in self.tabs()]

    def active_tab(self):
        return next(t['name'] for t in self.tabs() if t.get('active') or t.get('is_active'))

    def panes(self, tab=None, command=False):
        flags = ('-a', '-j') if command else ('-s', '-t', '-g', '-j')
        raw = poll(lambda: self.act('list-panes', *flags).strip(), 30, 1.0) or '[]'
        return [p for p in json.loads(raw)
                if not p['is_plugin'] and (tab is None or p['tab_name'] == tab)]

    def pane(self, tab, title):
        return next(p for p in self.panes(tab) if p['title'] == title)

    def exited(self):
        return [(p['tab_name'], p['title']) for p in self.panes() if p['exited']]

    def screen(self):
        """当前标签页任务栏窗格里看得见的那几行（导出的内容可能带着视口以下的旧行，截掉）。"""
        p = self.pane(self.active_tab(), '任务栏')
        return self.act('dump-screen', '--pane-id', 'terminal_%d' % p['id']).split('\n')[:p['pane_content_rows']]

    def claude_calls(self):
        f = self.fakedir / 'calls.jsonl'
        return [json.loads(x)['argv'] for x in f.read_text(encoding='utf-8').splitlines()] if f.exists() else []

    def started_since(self, n):
        """第 n 次以后假 claude 收到的、不是查状态的调用。"""
        return [c for c in self.claude_calls()[n:] if c[:1] != ['agents']]

    def wait_sync(self):
        lock = paths.cache_dir() / 'tabs.lock'
        if lock.exists():
            with open(str(lock), 'r') as f:
                fcntl.flock(f, fcntl.LOCK_SH)
                fcntl.flock(f, fcntl.LOCK_UN)

    def test_starts_and_shows_everyone(self):
        words = ('SuperCompany', 'Claude × Agy', '总裁办公室', 'App 开发部', '数据专项组', 'ToB 业务部',
                 '研究部', '外包 · 按次叫', '5h', 'Week', 'Grok', 'Agy', 'Gem', '3P')
        missing = lambda: [w for w in words if w not in self.term.text()]
        poll(lambda: not missing(), 5)
        self.assertEqual(missing(), [])
        raw = self.term.raw()
        office = styles_before(raw, '总裁办公室')
        self.assertTrue(any('38;2;148;226;213' in s and re.search(r'\x1b\[(?:[0-9;]*;)?1[;m]', s) for s in office), office)
        self.assertIn('38;2;250;179;135', raw)
        # 布局写 size=37（SIDE + 1），任务栏窗格里面正好 36 列：每行画满 36 列（末尾一个空格），右边的状态字没被裁、没折行
        self.assertEqual({p['pane_content_columns'] for p in self.panes() if p['title'] == '任务栏'}, {36})
        line = next(x for x in self.screen() if '总裁办公室' in x).rstrip()
        self.assertTrue(line.endswith('没开'), line)
        self.assertEqual(render.dw(line), 35)

    def test_percent_of_agy_not_erased_by_clear_to_eol(self):
        # 写满最后一列再「清到行尾」可能擦掉最后一个字符：真实 zellij 画面里 Agy Gem / 3P 进度条行的百分比与时长都要完整，且行尾留空一列
        poll(lambda: any('Agy Gem' in x for x in self.screen()) and any('Agy 3P' in x for x in self.screen()), 5)
        scr = self.screen()
        ig = next(i for i, x in enumerate(scr) if 'Agy Gem' in x)
        i3 = next(i for i, x in enumerate(scr) if 'Agy 3P' in x)
        lg5, lgw, l35, l3w = scr[ig], scr[ig + 1], scr[i3], scr[i3 + 1]
        self.assertRegex(lg5.rstrip(), r' 0%\s+2h\d{2}m$')
        self.assertRegex(lgw.rstrip(), r' 4%\s+23h\d{2}m$')
        self.assertRegex(l35.rstrip(), r' 12%\s+3h\d{2}m$')
        self.assertRegex(l3w.rstrip(), r' 85%\s+4d12h$')
        for row in (lg5, lgw, l35, l3w):
            self.assertLessEqual(render.dw(row.rstrip()), 35, row)
            if render.dw(row) >= 36:
                self.assertEqual(render.dw(row), 36, row)
                self.assertTrue(row.endswith(' '), row)
        self.assertEqual(render.dw(lgw.rstrip()), 35, lgw)

    def test_click_switches_tab_and_focus(self):
        here = self.active_tab()
        self.assertNotEqual(here, 'app-ios')
        # 先让 iOS 那页的焦点停在任务栏上（像他上次在那页点了部门行），到达时得被挪回对话位
        for a in (('go-to-tab-name', 'app-ios'), ('move-focus', 'left'), ('go-to-tab-name', here)):
            self.act(*a)
        self.assertTrue(self.pane('app-ios', '任务栏')['is_focused'])
        bar = self.pane(here, '任务栏')
        y = bar['pane_content_y'] + 1 + next(i for i, line in enumerate(self.screen()) if 'iOS' in line)
        # 真鼠标点一下是按下加松开。zellij 0.44.3 收不到按下就不转发松开（实测单发松开什么也不发生）；任务栏只认松开
        self.term.write(b'\x1b[<0;5;%dM\x1b[<0;5;%dm' % (y, y))
        self.assertTrue(poll(lambda: self.active_tab() == 'app-ios', 5), self.active_tab())
        # 键盘焦点：到达那页和离开那页都在右边的对话位
        self.assertTrue(poll(lambda: self.pane('app-ios', '')['is_focused'], 3))
        self.assertTrue(self.pane(here, '')['is_focused'])
        # 再按回车，是对话位收到：它先在后台把 iOS 的会话叫起来（--resume … --bg，不带任务），再 attach 进来
        n = len(self.claude_calls())
        self.term.write(b'\r')
        want = [['--resume', IOS_SID, '--bg'], ['attach', IOS_SID[:8]]]
        self.assertTrue(poll(lambda: self.started_since(n) == want, 5), self.started_since(n))

    def test_roster_edit_shows_without_restart(self):
        before, here = self.tab_names(), self.active_tab()
        self.addCleanup(roster.update, _remove('app-2'))
        start = time.time()
        roster.update(lambda doc: roster.add_staff(doc, 'App 开发部', '文案'))
        self.assertTrue(self.term.wait('文案', 6))
        self.assertTrue(poll(lambda: 'app-2' in self.tab_names(), 15, 0.5), self.tab_names())
        self.wait_sync()
        # 十几个任务栏同时来同步，只建一页；那页左右两个窗格都在跑、跑的是 app-2；建完回到原来那页
        self.assertEqual(self.tab_names().count('app-2'), 1)
        running = lambda: sorted((p.get('terminal_command') or '').split()[-2:] for p in self.panes('app-2', command=True) if not p['exited'])
        self.assertEqual(running(), [['pane', 'app-2'], ['ui', 'app-2']])
        self.assertTrue(poll(lambda: self.active_tab() == here, 10, 0.5), self.active_tab())

        roster.update(lambda doc: roster.by_id(doc, 'app-2').update(name='标题党'))
        self.assertTrue(self.term.wait('标题党', 6))

        roster.update(_remove('app-2'))
        self.assertTrue(poll(lambda: 'app-2' not in self.tab_names(), 15, 0.5), self.tab_names())
        self.wait_sync()
        self.assertTrue(poll(lambda: not any('标题党' in line for line in self.screen()), 6), self.screen())
        self.assertEqual(self.tab_names(), before)          # 关掉的正是 app-2，别的页一个没少
        self.assertEqual(self.active_tab(), here)

    def test_ctrl_c_and_ctrl_d_do_not_break_the_pane(self):
        # I1：说明屏上连按两次 Ctrl+C、再按一次 Ctrl+D：对话位还活着、窗格还在，按回车照样去恢复会话
        here = self.active_tab()
        self.addCleanup(self.act, 'go-to-tab-name', here)
        self.act('go-to-tab-name', 'food'); self.act('move-focus', 'right')
        self.assertTrue(poll(lambda: self.pane('food', '')['is_focused'], 3))
        for key in (b'\x03', b'\x03', b'\x04'):
            self.term.write(key)
            time.sleep(0.8)
        self.assertEqual(self.exited(), [])
        self.assertEqual(sorted(p['title'] for p in self.panes('food')), ['', '任务栏'])
        n = len(self.claude_calls())
        self.term.write(b'\r')
        want = [['--resume', FOOD_SID, '--bg'], ['attach', FOOD_SID[:8]]]
        self.assertTrue(poll(lambda: self.started_since(n) == want, 5), self.started_since(n))

    def test_enter_on_new_person_starts_in_background_then_attaches(self):
        # 没有会话的人：按回车在后台新开（不带任务），记下会话 ID，再 attach 进来
        here = self.active_tab()
        self.addCleanup(self.fake, 'agents.json', '[]')
        self.fake('agents.json', json.dumps([{'kind': 'background', 'id': 'ab12cd34', 'sessionId': NEW_SID, 'name': 'App 开发部-文案'}],
                                            ensure_ascii=False))
        mark = self.term.mark()
        roster.update(lambda doc: roster.add_staff(doc, 'App 开发部', '文案'))
        self.addCleanup(self.act, 'go-to-tab-name', here)
        self.addCleanup(self._drop, 'app-2')
        self.assertTrue(poll(lambda: 'app-2' in self.tab_names(), 15, 0.5), self.tab_names())
        self.wait_sync()
        self.act('go-to-tab-name', 'app-2'); self.act('move-focus', 'right')
        self.assertTrue(poll(lambda: self.active_tab() == 'app-2', 10, 0.5))
        self.assertTrue(self.term.wait('App 开发部 · 文案', 15, since=mark))
        n = len(self.claude_calls())
        self.term.write(b'\r')
        want = [['--bg', '--name', 'App 开发部-文案', '--model', 'sonnet', '--effort', 'high', '--remote-control=App 开发部-文案'], ['attach', 'ab12cd34']]   # 员工也连手机（12-04）
        self.assertTrue(poll(lambda: self.started_since(n) == want, 10), self.started_since(n))
        p = roster.by_id(roster.load(), 'app-2')
        self.assertEqual((p['sid'], p['session']), (NEW_SID, 'App 开发部-文案'))

    def _drop(self, pid):
        """删掉测试加的人，等它那页关掉：后面的测试要拿开页前的标签页列表比对。"""
        roster.update(_remove(pid))
        poll(lambda: pid not in self.tab_names(), 15, 0.5)
        self.wait_sync()

    def test_removing_a_person_leaves_his_own_tabs_alone(self):
        # I6：他自己开的标签页（名字不带空格，比如 notes）在；被删的人那页关掉；当前页不变
        here = self.active_tab()
        got = {}
        roster.update(lambda doc: got.update(p=roster.add_staff(doc, 'App 开发部', '临时工')))
        pid = got['p']['id']
        self.addCleanup(self._drop, pid)
        self.assertTrue(poll(lambda: pid in self.tab_names(), 15, 0.5), self.tab_names())
        self.wait_sync()
        self.assertTrue(poll(lambda: self.active_tab() == here, 10, 0.5), self.active_tab())
        self.act('new-tab', '--name', 'notes', '--layout-string', 'layout {\n    pane command="/bin/sleep" {\n        args "300"\n    }\n}\n')
        self.assertTrue(poll(lambda: 'notes' in self.tab_names(), 15, 0.5), self.tab_names())
        notes = next(t['tab_id'] for t in self.tabs() if t['name'] == 'notes')
        self.addCleanup(self.act, 'close-tab', '--tab-id', str(notes))
        self.assertTrue(poll(lambda: self.active_tab() == 'notes', 60, 0.5), self.active_tab())
        self.act('go-to-tab-name', here)
        self.act('move-focus', 'right')
        self.assertTrue(poll(lambda: self.active_tab() == here, 10, 0.5), self.active_tab())
        self._drop(pid)
        time.sleep(2)   # 十几个任务栏都来同步过一遍
        self.assertIn('notes', self.tab_names())
        self.assertEqual(self.active_tab(), here)

    def test_status_failure_says_stale(self):
        self.addCleanup((self.fakedir / 'agents_rc').unlink, missing_ok=True)
        mark = self.term.mark()
        self.fake('agents_rc', '1')
        self.assertTrue(self.term.wait('状态可能过期', 10, since=mark))
        self.assertEqual(self.exited(), [])
        # 任务栏还在刷新：状态恢复以后提示自己消失
        (self.fakedir / 'agents_rc').unlink()
        self.assertTrue(poll(lambda: not any('状态可能过期' in line for line in self.screen()), 10), self.screen())

    def test_outside_waiting_shows_number_not_name(self):
        self.addCleanup(self.fake, 'agents.json', '[]')
        self.fake('agents.json', json.dumps([{'kind': 'interactive', 'state': 'blocked', 'pid': 4242, 'name': '不该出现的名字',
                                              'sessionId': '0e0e0e0e-0000-4000-8000-000000000001'}], ensure_ascii=False))
        self.assertTrue(self.term.wait('任务栏以外还有 1 个在等你', 10))
        self.assertNotIn('不该出现的名字', self.term.text())
        self.assertNotIn('不该出现的名字', self.term.raw())

    def test_tiny_window_survives(self):
        self.addCleanup(self._full_size)
        self.term.resize(60, 8)
        time.sleep(3)   # 要验的就是「过了 3 秒还活着」
        self.assertIsNone(self.term.exit_code())
        self.assertEqual(self.exited(), [])
        self.assertIn('5h', ''.join(self.screen()))

    def _full_size(self):
        self.term.resize(150, 46)
        poll(lambda: self.pane(self.active_tab(), '任务栏')['pane_content_rows'] == 46, 5)


class TestLauncher(Case):
    """不带参数的几种走法：在 zellij 里不开、乱写、花名册坏了不开、已开着就接回去、重开。"""

    def setUp(self):
        super().setUp()
        self.session = PREFIX + '%d-2' % os.getpid()
        os.environ['COMPANY_SESSION'] = self.session
        self.addCleanup(kill_session, self.session)

    def run_bin(self, *args, **env):
        return subprocess.run([BIN] + list(args), capture_output=True, text=True, timeout=20, env=clean_env(**env))

    def term(self, *args):
        t = Term([BIN] + list(args), clean_env())
        self.addCleanup(t.close)
        self.addCleanup(kill_session, self.session)   # 同 setUpClass：先删会话再 close
        return t

    def test_restart_and_refuse_inside_zellij(self):
        for args in ([], ['重开'], ['restart']):
            r = self.run_bin(*args, ZELLIJ='1')
            self.assertEqual(r.returncode, 1, args)
            self.assertIn('已经在 zellij 里了', r.stdout)
        r = self.run_bin('乱写')
        self.assertEqual(r.returncode, 2)
        self.assertIn('superclaude 重开', r.stdout)
        self.assertEqual(self.run_bin('-h').returncode, 0)
        paths.roster_file().parent.mkdir(parents=True, exist_ok=True)
        paths.roster_file().write_text('{坏了', encoding='utf-8')
        r = self.run_bin()
        self.assertEqual(r.returncode, 1)
        self.assertTrue(r.stdout.startswith('花名册'), r.stdout)
        self.assertNotIn(self.session, sessions())

    def test_attach_when_open_and_restart_replaces(self):
        first = self.term()
        self.assertTrue(first.wait('Week', 20), first.text()[-800:])
        second = self.term()                    # 已经开着：接回去，不另建
        self.assertTrue(second.wait('Week', 10), second.text()[-800:])
        clients = lambda: len(zellij('--session', self.session, 'action', 'list-clients').stdout.strip().splitlines()[1:])
        self.assertTrue(poll(lambda: clients() == 2, 5), clients())
        third = self.term('重开')                # 删掉旧的、重新开：旧的两个窗口退出，新的起来
        self.assertTrue(third.wait('Week', 20), third.text()[-800:])
        self.assertTrue(poll(lambda: first.exit_code() is not None and second.exit_code() is not None, 5))
        self.assertIn(self.session, sessions())
        self.assertTrue(poll(lambda: clients() == 1, 5), clients())


if __name__ == '__main__':
    unittest.main()
