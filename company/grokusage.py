"""Grok 的套餐额度。`grok usage` 在这台机器上读不到（11-26 实测，Grok 后台服务常驻了也一样），只有界面里的 /usage 有。
所以在模拟终端里开一次 Grok 界面、敲 /usage，把屏上的百分比和重置时间抄进缓存文件，任务栏只读文件。
不给模型发消息，不花额度。Grok 改了界面读不出来时什么都不写，任务栏接着显示上一次的数和更新时间。"""
import fcntl
import json
import os
import pty
import re
import select
import shutil
import signal
import struct
import termios
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from . import paths

ROWS, COLS = 40, 120
PAUSE = 1.0          # 打字前后各等这么久：刚出输入框就打字会丢字
WAIT_START = 40      # 等界面起来的秒数
WAIT_USAGE = 20      # 等额度弹窗的秒数
_SEQ = re.compile(r'\x1b\[([0-9;?]*)([ -/]*[@-~])|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b.?|([^\x1b])', re.S)


def screen(raw) -> str:
    """终端输出还原成屏上的字。只管光标跳位、清屏、清到行尾和普通字，Grok 的界面只用这几样；别的控制码跳过。"""
    grid = [[' '] * COLS for _ in range(ROWS)]
    r = c = 0
    for m in _SEQ.finditer(raw):
        ch, kind = m.group(3), m.group(2)
        if kind in ('H', 'f'):
            a, _, b = m.group(1).partition(';')
            r, c = (max(0, int(x) - 1) if x.isdigit() else 0 for x in (a, b))   # 没写就是第 1 行第 1 列
        elif kind == 'J':
            for row in grid[0 if m.group(1) in ('2', '3') else min(r, ROWS):]:
                row[:] = [' '] * COLS
        elif kind == 'K':
            if r < ROWS:
                grid[r][c:] = [' '] * (COLS - min(c, COLS))
        elif ch == '\r':
            c = 0
        elif ch == '\n':
            if r >= ROWS - 1:          # 到底了：整屏上卷一行
                grid.pop(0)
                grid.append([' '] * COLS)
            r = min(r + 1, ROWS - 1)
        elif ch and ch >= ' ':
            if r < ROWS and c < COLS:
                grid[r][c] = ch
            c += 1
    return '\n'.join(''.join(row).rstrip() for row in grid)


def _reset(text, now):
    """'December 1, 14:48'（本机时间，没写年份）转成 '2026-12-01T06:48:00Z'；读不懂返回 None。"""
    year = time.localtime(now).tm_year
    for y in (year, year + 1):       # 年底抄到的「1 月几号」是明年的
        try:
            ts = datetime.strptime('%d %s' % (y, text), '%Y %B %d, %H:%M').timestamp()
        except (ValueError, OverflowError, OSError):
            return None
        if ts > now - 86400:
            return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(ts))
    return None


def parse(text, now):
    """屏上的字 → {'weekly': {'percent': 30, 'reset': '…Z'}}。百分比只认「Weekly limit」下面三行以内的；没有就返回 None。"""
    m = re.search(r'Weekly limit[^\n]*(?:\n[^\n]*){0,3}?\D(\d{1,3})%', text)
    if not m:
        return None
    pool = {'percent': int(m.group(1))}
    r = re.search(r'Resets: (\w+ \d{1,2}, \d{1,2}:\d{2})', text[m.end():])
    reset = _reset(r.group(1), now) if r else None
    if reset:
        pool['reset'] = reset
    return {'weekly': pool}


def _grok():
    return os.environ.get('COMPANY_GROK') or shutil.which('grok') or str(Path.home() / '.local' / 'bin' / 'grok')


def _quit(pid, fd):
    """像人一样退：Esc 关弹窗、打 /exit 回车；5 秒没退再 SIGTERM、SIGKILL（连它起的子进程一起）。"""
    def gone(timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                if os.waitpid(pid, os.WNOHANG)[0]:
                    return True
                if select.select([fd], [], [], 0.1)[0]:
                    os.read(fd, 65536)     # 接着收输出，免得它卡在写屏上
            except ChildProcessError:
                return True
            except OSError:
                time.sleep(0.1)
        return False

    try:
        for keys in (b'\x1b', b'/exit', b'\r'):   # 分开写：一起写会被当成粘贴
            os.write(fd, keys)
            time.sleep(PAUSE / 2)
    except OSError:
        pass
    done = gone(5)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if done:
            break
        try:
            os.killpg(pid, sig)        # pty.fork 出来的子进程自己是一个会话的头，进程组号就是它的 pid
        except OSError:
            pass
        done = gone(3)
    os.close(fd)


def refresh(grok_home=None, now=None) -> bool:
    """抄一次，成了返回 True。只给任务栏在后台调（`superclaude grok-usage`），全程十几秒。"""
    now = time.time() if now is None else now
    exe = _grok()
    if not os.access(exe, os.X_OK):
        return False
    cwd = paths.cache_dir() / 'grok-cwd'     # 专用空目录：Grok 按目录记会话，别混进老板干活的目录
    cwd.mkdir(parents=True, exist_ok=True)
    cwd = cwd.resolve()
    env = dict(os.environ, TERM='xterm-256color')
    pid, fd = pty.fork()
    if pid == 0:
        try:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack('HHHH', ROWS, COLS, 0, 0))
            os.chdir(str(cwd))
            os.execve(exe, [exe, '--no-alt-screen', '--no-memory'], env)
        finally:
            os._exit(127)
    buf = bytearray()

    def until(found, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if select.select([fd], [], [], 0.2)[0]:
                try:
                    data = os.read(fd, 65536)
                except OSError:
                    return None
                if not data:
                    return None
                buf.extend(data)
                got = found(screen(buf.decode('utf-8', 'ignore')))
                if got:
                    return got
        return None

    usage = None
    try:
        # 第一次在这个目录开会问信不信任；默认选「Yes, proceed」，回车就过
        first = until(lambda s: 'trust' if 'Do you trust' in s else 'ready' if '❯' in s else None, WAIT_START)
        if first == 'trust':
            os.write(fd, b'\r')
            del buf[:]
            first = until(lambda s: 'ready' if '❯' in s else None, WAIT_START)
        if first == 'ready':
            time.sleep(PAUSE)
            for ch in b'/usage':             # 一个字一个字打：一起写会被当成粘贴，不出命令菜单
                os.write(fd, bytes([ch]))
                time.sleep(PAUSE / 10)
            time.sleep(PAUSE)
            os.write(fd, b'\r')
            usage = until(lambda s: 'Resets:' in s and parse(s, now), WAIT_USAGE) or parse(screen(buf.decode('utf-8', 'ignore')), now)
    except OSError:
        pass
    finally:
        _quit(pid, fd)
        # 每开一次 Grok 留一份几十 KB 的会话记录，半小时一次攒得很快；只删这个专用目录名下的
        shutil.rmtree(str(Path(grok_home or Path.home() / '.grok') / 'sessions' / quote(str(cwd), safe='')), ignore_errors=True)
    if not usage:
        return False
    out = paths.grok_usage_file()
    tmp = out.with_name(out.name + '.tmp')
    tmp.write_text(json.dumps({'fetched_at': now, 'usage': usage}), encoding='utf-8')
    os.replace(str(tmp), str(out))
    return True
