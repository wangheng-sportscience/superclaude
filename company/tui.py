"""任务栏：读鼠标和键盘、定时刷新、画屏。
能抽出来的判断都在 parse_input / refresh / on_event 里；run 只管终端、线程和画屏。"""
import os
import queue
import re
import select
import signal
import sys
import termios
import threading
import time
import tty
from dataclasses import dataclass, field
from typing import Optional

from . import ext, layout, moved, org, paths, posts, render, resume, roster, selfcheck, status

ROSTER_BAD = '花名册读不了，先按上一份显示'
REFRESH_BAD = '刷新出错，状态可能不准'
CLICKABLE = ('person', 'outside', 'jump')
_EV = re.compile(rb'\x1b\[<(\d+);(\d+);(\d+)([Mm])|\x1b[\[O]([AB])|([\r\n])')


@dataclass
class State:
    me: str
    people: list = field(default_factory=list)
    archived: list = field(default_factory=list)   # 收工人员，读花名册失败时沿用上次的
    rows: list = field(default_factory=list)
    top: int = 0
    cur: Optional[int] = None
    size: tuple = (layout.SIDE, 40)   # （列，行）
    notice: str = ''                  # 额度条上面那行提示，没有是空字符串
    check: str = ''                   # 自检没过时的一句话，notice 空着才显示
    mtime: Optional[float] = None     # 上次读成功的花名册的修改时间


def parse_input(data: bytes) -> list:
    out = []
    for m in _EV.finditer(data):
        btn, x, y, kind, arrow = m.group(1, 2, 3, 4, 5)
        if btn is not None:
            # 只认松开：在 zellij 里点一个没聚焦的窗格，按下被 zellij 拿去聚焦，程序只收得到松开
            if btn == b'0' and kind == b'm':
                out.append(('click', int(x), int(y)))
            elif btn in (b'64', b'65') and kind == b'M':
                out.append(('wheel', -1 if btn == b'64' else 1))
        elif arrow:
            out.append(('key', 'up' if arrow == b'A' else 'down'))
        else:
            out.append(('key', 'enter'))
    return out


def _rows(people, snap, archived):
    reports = {p['id']: posts.latest_report(p['id']) for p in people}
    return render.build_rows(people, snap, reports, status.outside_waiting(snap, {'people': people, 'archived': archived}))


def refresh(state) -> list:
    snap = status.snapshot()
    status.maybe_refresh_kimi()
    status.maybe_refresh_grok()
    selfcheck.maybe_start()
    resume.maybe_start()
    state.check = selfcheck.summary()
    selected = ((state.rows[state.cur]['kind'], state.rows[state.cur].get('pid'))
                if state.cur is not None and 0 <= state.cur < len(state.rows) else None)

    def restore_cursor():
        if selected and selected[1]:
            kind, pid = selected
            state.cur = next((i for i, r in enumerate(state.rows)
                              if r['kind'] == kind and r.get('pid') == pid), None)

    try:
        # 先取修改时间再读：读完之后又被写了，下次刷新看到的修改时间就不同，会再同步一次；反过来就漏掉了
        mtime = paths.roster_file().stat().st_mtime
        doc = roster.load()
        if moved.adopt(doc, snap):   # 认领了在窗口里按 ← 转到后台的会话：这一轮就按改过的花名册画
            mtime = paths.roster_file().stat().st_mtime
            doc = roster.load()
        people = roster.people(doc)
        state.rows = _rows(people, snap, doc.get('archived', []))   # 新花名册画不出来也算读不了
        restore_cursor()
    except roster.LOAD_ERRORS:
        state.notice = ROSTER_BAD
        state.rows = _rows(state.people, snap, state.archived)
        restore_cursor()
        return []
    changed = state.mtime is not None and mtime != state.mtime
    now = {p['id'] for p in people}
    gone = sorted(p['id'] for p in state.people if p['id'] not in now)   # 只关这些人的页
    state.people, state.mtime, state.archived = people, mtime, doc.get('archived', [])
    if state.notice == ROSTER_BAD:
        state.notice = ''
    # 被删的人那页不去同步：同步要关掉它自己所在的标签页，关到一半它就没了，回不到原来那页
    staying = state.me == layout.OUTSIDE or any(p['id'] == state.me for p in people)
    return [('sync', gone)] if changed and staying else []


def bottom_notice(state) -> str:
    existing = state.notice or state.check
    if existing:
        return existing
    info = org.cached()
    switched = info.get('switched_at')
    if type(switched) in (int, float) and 0 <= time.time() - switched < 600:
        # 任务栏窄，只放得下一句。12-12 换成最要他动手的那件：扩展按组织匹配，不重登就报 not connected；
        # 卡住的会话自动接上不用他管，写在 README
        return '已切到 %s · 浏览器扩展要重登' % org.label(info, 12)
    return ''


def bottom_height(h, org_state=None) -> int:
    """单组织照旧；另一个组织摘要占一行。24 行起再加 Grok/Kimi 四行。"""
    state = org.cached() if org_state is None else org_state
    return (7 if h >= 24 else 3) + (1 if render.has_other_org(state) else 0)


def bottom_lines(state, w, h, now, org_state=None):
    cached = org.cached() if org_state is None else org_state
    lines = render.claude_lines(render.read_limits(), w, now, bottom_notice(state), cached)
    if h >= 24:
        lines += render.helper_lines(render.read_helper_limits(now), w, now)
    return lines


def _vis(state):
    return max(1, state.size[1] - bottom_height(state.size[1]))


def _scroll(state, top):
    state.top = render.window(state.rows, top, _vis(state))[0]


def _keep(state, i):
    """让第 i 行落在可见范围里，且不在首末两行（那两行可能被「还有 N 行」占掉）。"""
    vis = _vis(state)
    if i < state.top + 1:
        _scroll(state, i - 1)
    elif i > state.top + vis - 2:
        _scroll(state, i - vis + 2)


def scroll_to_me(state) -> None:
    mine = next((i for i, r in enumerate(state.rows) if r['kind'] == 'person' and r['pid'] == state.me), None)
    if mine is not None:
        _keep(state, mine)


def on_event(state, ev) -> list:
    rows, vis = state.rows, _vis(state)
    can = [i for i, r in enumerate(rows) if r['kind'] in CLICKABLE and r.get('pid')]
    if ev[0] == 'click':
        state.top, win = render.window(rows, state.top, vis)
        if 1 <= ev[2] <= len(win):
            i, row = win[ev[2] - 1]
            if row['kind'] == 'more':
                _scroll(state, state.top + row['dir'] * max(1, vis // 2))
            elif i in can:   # 不动键盘光标：cur 是行号，刷新后行号会变，回车可能去错人
                return [('goto', row['pid'])]
            elif row['kind'] == 'head' and '等你回话' in row.get('right', ''):   # 点右上角的数字：去看「等你的事」
                return [('goto', layout.OUTSIDE)]
        # 点哪儿都一样：zellij 把焦点给了任务栏，还给右边的对话位，不然接着打的字没反应
        return [('focus',)]
    elif ev[0] == 'wheel':
        _scroll(state, state.top + 3 * ev[1])
    elif ev[1] == 'enter':
        if state.cur in can:
            return [('goto', rows[state.cur]['pid'])]
    elif can:
        step = 1 if ev[1] == 'down' else -1
        at = can.index(state.cur) + step if state.cur in can else (0 if step > 0 else len(can) - 1)
        state.cur = can[max(0, min(len(can) - 1, at))]
        _keep(state, state.cur)
    return []


def _size():
    try:
        return tuple(os.get_terminal_size(sys.stdout.fileno()))
    except OSError:
        return (layout.SIDE, 40)


def run(pid) -> None:
    me = pid
    state = State(me=me, size=_size())
    refresh(state)
    scroll_to_me(state)
    todo = queue.SimpleQueue()                    # 刷新线程交给主循环去做的动作
    flag = {'dirty': True, 'resized': False}
    fd, out = sys.stdin.fileno(), sys.stdout

    def poll():
        # 查状态可能要等一两秒，放在线程里，点击不卡；主循环只读 state，不会等它
        while True:
            time.sleep(1)
            try:
                for a in refresh(state):
                    todo.put(a)
                if state.notice == REFRESH_BAD:
                    state.notice = ''
            except Exception:   # 意外的错不能让刷新停掉、任务栏停在旧状态装正常
                state.notice = REFRESH_BAD
            flag['dirty'] = True

    def act(a):
        try:
            if a[0] == 'goto':
                layout.goto(a[1])
            elif a[0] == 'focus':
                ext.zj('move-focus', 'right')
            else:
                layout.sync_tabs(state.people, a[1])
        except ext.ExtError as e:
            state.notice = str(e)
            return
        if state.notice not in (ROSTER_BAD, REFRESH_BAD):
            state.notice = ''   # 上一次操作的出错提示，这次做成了就清掉

    def draw(win, tick, clear):
        w, h = state.size
        lines = ['\x1b[2J'] if clear else []
        org_state = org.cached()
        bh = bottom_height(h, org_state)
        for j in range(max(0, h - bh)):
            line = render.render_line(win[j][1], w, me, state.cur is not None and win[j][0] == state.cur, tick) if j < len(win) else ''
            lines.append('\x1b[%d;1H%s\x1b[K' % (j + 1, line))
        bottom = bottom_lines(state, w, h, time.time(), org_state)
        for j, line in enumerate(bottom):
            lines.append('\x1b[%d;1H%s%s\x1b[K' % (max(1, h - bh + 1 + j), line, render.RST))
        out.write(''.join(lines))
        out.flush()

    def spin(win, tick):
        """只重画在忙的那几个小圆点，不整屏重画。"""
        dots = ['\x1b[%d;%dH%s%s%s%s' % (j + 1, r['indent'] + 2, render.SEL_BG if r['pid'] == me else '',
                                         render.fg('busy'), render.SPIN[tick % len(render.SPIN)], render.RST)
                for j, (_, r) in enumerate(win[:max(0, state.size[1] - bottom_height(state.size[1]))])
                if r['kind'] == 'person' and r['cat'] == 'busy']
        if dots:
            out.write(''.join(dots))
            out.flush()

    def bye(*_):
        raise SystemExit

    signal.signal(signal.SIGTERM, bye)
    signal.signal(signal.SIGHUP, bye)
    signal.signal(signal.SIGWINCH, lambda *_: flag.update(resized=True))
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        out.write('\x1b[?1049h\x1b[?25l\x1b[?1000h\x1b[?1006h\x1b[2J')   # 备用屏、藏光标、开鼠标上报
        threading.Thread(target=poll, daemon=True).start()
        win = []
        while True:
            while not todo.empty():
                act(todo.get())
                flag['dirty'] = True
            clear = flag['resized']
            if clear:   # 窗口大小变了：整屏清掉旧内容，再把自己那行滚进可见范围
                flag['resized'] = False
                state.size = _size()
                scroll_to_me(state)
            tick = int(time.time() * 7)
            if clear or flag['dirty']:
                flag['dirty'] = False
                state.top, win = render.window(state.rows, state.top, _vis(state))
                draw(win, tick, clear)
            else:
                spin(win, tick)
            if not select.select([fd], [], [], 0.14)[0]:
                continue
            data = os.read(fd, 4096)
            if not data:   # 终端没了
                return
            for ev in parse_input(data):
                for a in on_event(state, ev):
                    act(a)
            flag['dirty'] = True
    finally:
        out.write('\x1b[?1000l\x1b[?1006l\x1b[?25h\x1b[?1049l')
        out.flush()
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
