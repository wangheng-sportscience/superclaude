"""Grok 套餐额度：模拟终端开 Grok 界面敲 /usage 抄百分比与重置时刻写缓存，不发模型请求。"""; import fcntl, json, os, pty, re, select, shutil, signal, struct, termios, time; from datetime import datetime; from pathlib import Path
from urllib.parse import quote; from . import paths; ROWS, COLS, PAUSE, WAIT_START, WAIT_USAGE = 40, 120, 1.0, 40, 20; _SEQ = re.compile(r'\x1b\[([0-9;?]*)([ -/]*[@-~])|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b.?|([^\x1b])', re.S)
def screen(raw) -> str:
    grid, r, c = [[' '] * COLS for _ in range(ROWS)], 0, 0
    for m in _SEQ.finditer(raw):
        ch, kind = m.group(3), m.group(2)
        if kind in ('H', 'f'): a, _, b = m.group(1).partition(';'); r, c = (max(0, int(x) - 1) if x.isdigit() else 0 for x in (a, b))
        elif kind == 'J':
            for row in grid[0 if m.group(1) in ('2', '3') else min(r, ROWS):]: row[:] = [' '] * COLS
        elif kind == 'K' and r < ROWS: grid[r][c:] = [' '] * (COLS - min(c, COLS))
        elif ch == '\r': c = 0
        elif ch == '\n':
            if r >= ROWS - 1: grid.pop(0); grid.append([' '] * COLS)
            r = min(r + 1, ROWS - 1)
        elif ch and ch >= ' ':
            if r < ROWS and c < COLS: grid[r][c] = ch
            c += 1
    return '\n'.join(''.join(row).rstrip() for row in grid)
def _reset(text, now):
    year = time.localtime(now).tm_year
    for y in (year, year + 1):
        try: ts = datetime.strptime('%d %s' % (y, text), '%Y %B %d, %H:%M').timestamp()
        except (ValueError, OverflowError, OSError): return None
        if ts > now - 86400: return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(ts))
    return None
def parse(text, now):
    m = re.search(r'Weekly limit[^\n]*(?:\n[^\n]*){0,3}?\D(\d{1,3})%', text)
    if not m: return None
    pool, r = {'percent': int(m.group(1))}, re.search(r'Resets: (\w+ \d{1,2}, \d{1,2}:\d{2})', text[m.end():]); reset = _reset(r.group(1), now) if r else None
    if reset: pool['reset'] = reset
    return {'weekly': pool}
def _grok(): return os.environ.get('COMPANY_GROK') or shutil.which('grok') or str(Path.home() / '.local' / 'bin' / 'grok')
def _quit(pid, fd):
    def gone(timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                if os.waitpid(pid, os.WNOHANG)[0]: return True
                if select.select([fd], [], [], 0.1)[0]: os.read(fd, 65536)
            except ChildProcessError: return True
            except OSError: time.sleep(0.1)
        return False
    try:
        for keys in (b'\x1b', b'/exit', b'\r'): os.write(fd, keys); time.sleep(PAUSE / 2)
    except OSError: pass
    done = gone(5)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if done: break
        paths.silent(lambda: os.killpg(pid, sig)); done = gone(3)
    os.close(fd)
def refresh(grok_home=None, now=None) -> bool:
    now, exe = (time.time() if now is None else now), _grok()
    if not os.access(exe, os.X_OK): return False
    cwd = (paths.cache_dir() / 'grok-cwd'); cwd.mkdir(parents=True, exist_ok=True); cwd, env = cwd.resolve(), dict(os.environ, TERM='xterm-256color'); pid, fd = pty.fork()
    if pid == 0:
        try: fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack('HHHH', ROWS, COLS, 0, 0)); os.chdir(str(cwd)); os.execve(exe, [exe, '--no-alt-screen', '--no-memory'], env)
        finally: os._exit(127)
    buf, usage = bytearray(), None
    def until(found, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if select.select([fd], [], [], 0.2)[0]:
                try: data = os.read(fd, 65536)
                except OSError: return None
                if not data: return None
                buf.extend(data); got = found(screen(buf.decode('utf-8', 'ignore')))
                if got: return got
        return None
    try:
        first = until(lambda s: 'trust' if 'Do you trust' in s else 'ready' if '❯' in s else None, WAIT_START)
        if first == 'trust': os.write(fd, b'\r'); del buf[:]; first = until(lambda s: 'ready' if '❯' in s else None, WAIT_START)
        if first == 'ready':
            time.sleep(PAUSE)
            for ch in b'/usage': os.write(fd, bytes([ch])); time.sleep(PAUSE / 10)
            time.sleep(PAUSE); os.write(fd, b'\r'); usage = until(lambda s: 'Resets:' in s and parse(s, now), WAIT_USAGE) or parse(screen(buf.decode('utf-8', 'ignore')), now)
    except OSError: pass
    finally: _quit(pid, fd); shutil.rmtree(str(Path(grok_home or Path.home() / '.grok') / 'sessions' / quote(str(cwd), safe='')), ignore_errors=True)
    if not usage: return False
    out = paths.grok_usage_file(); tmp = out.with_name(out.name + '.tmp'); tmp.write_text(json.dumps({'fetched_at': now, 'usage': usage}), encoding='utf-8'); os.replace(str(tmp), str(out)); return True
