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

from . import disk, ext, layout, mail, moved, org, paths, posts, render, resume, roster, selfcheck, status

ROSTER_BAD = '花名册读不了，先按上一份显示'
REFRESH_BAD = '刷新出错，状态可能不准'
CLICKABLE = ('person', 'outside', 'jump')
CONFIRM_SECONDS = 5.0
SWITCHBACK_HINT_WINDOW = 600.0
NOTICE_TTL = 60.0   # 接替结果这类提示在底栏留这么久自动清掉
MAYBE_RUNNING = '上一次接替可能还在跑，再按 T 会再起一个'
_EV = re.compile(
    rb'\x1b\[<(\d+);(\d+);(\d+)([Mm])'
    rb'|\x1b[\[O]([AB])'
    rb'|\x1b\[200~[\s\S]*?\x1b\[201~'
    rb'|\x1b\[[0-9;?]*[ -/]*[@-~]'
    rb'|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)'
    rb'|\x1b[@-_]'
    rb'|([\r\n])'
)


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
    usage_mtime: Optional[float] = None   # 上次观测进组织缓存的 Claude 额度文件修改时间
    top_engine: str = 'Claude'        # 花名册顶层当前默认引擎
    confirm_target: str = ''          # T 键第一步确认的目标（agy / claude）
    confirm_until: float = 0.0        # T 键确认截止时间戳
    claude_recovered_at: Optional[float] = None   # Agy 模式下首次看到 Claude 额度恢复的时刻
    takeover_seen_at: float = 0.0     # 已读取的后台接替结果时间戳
    notice_until: float = 0.0         # notice 到这个时刻自动清掉；0 是不过期。会过期的提示不挡 T 键
    takeover_target: str = ''         # 本任务栏起的后台接替还没等到结果：方向（agy / claude）
    takeover_since: float = 0.0       # 那次后台接替起的时刻
    takeover_retry: str = ''          # 底栏提示「可能还在跑」时再两步确认就强起这个方向；提示被清掉或盖掉就不算（见 _retry）
    started: bool = False             # 是否已完成首次刷新


def parse_input(data: bytes) -> list:
    if len(data) == 1:
        if data in (b'\r', b'\n'):
            return [('key', 'enter')]
        if data in (b'T', b't'):
            return [('key', 'takeover')]
        return [('key', 'cancel')]
    out = []
    for m in _EV.finditer(data):
        btn, x, y, kind, arrow, enter = m.group(1, 2, 3, 4, 5, 6)
        if btn is not None:
            # 只认松开：在 zellij 里点一个没聚焦的窗格，按下被 zellij 拿去聚焦，程序只收得到松开
            if btn == b'0' and kind == b'm':
                out.append(('click', int(x), int(y)))
            elif btn in (b'64', b'65') and kind == b'M':
                out.append(('wheel', -1 if btn == b'64' else 1))
        elif arrow:
            out.append(('key', 'up' if arrow == b'A' else 'down'))
        elif enter:
            out.append(('key', 'enter'))
    return out


def _rows(people, snap, archived):
    reports = {p['id']: posts.latest_report(p['id']) for p in people}
    return render.build_rows(people, snap, reports, status.outside_waiting(snap, {'people': people, 'archived': archived}),
                             disk_alert=disk.current_alert())


def refresh(state) -> list:
    from . import takeover
    first_refresh = not state.started
    state.started = True
    t_res = takeover.read_result()
    if first_refresh:
        state.takeover_seen_at = float(t_res['at']) if t_res else time.time()
    elif t_res and float(t_res['at']) > state.takeover_seen_at:
        state.takeover_seen_at = float(t_res['at'])
        state.notice = str(t_res.get('summary') or '')
        state.notice_until, state.takeover_target, state.takeover_retry = time.time() + NOTICE_TTL, '', ''
    snap = status.snapshot()
    lim = render.read_limits()
    if lim.get('mtime') is not None and lim.get('mtime') != state.usage_mtime:
        state.usage_mtime = lim['mtime']
        org.observe(time.time(), lim)
    status.maybe_refresh_agy()
    status.maybe_refresh_grok()
    disk.maybe_refresh()
    selfcheck.maybe_start()
    resume.maybe_start()
    mail.maybe_start()
    try:
        hb = paths.cache_dir() / 'tui-heartbeat'
        hb.parent.mkdir(parents=True, exist_ok=True)
        hb.touch(exist_ok=True)
        now_hb = time.time()
        os.utime(str(hb), (now_hb, now_hb))
    except OSError:
        pass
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
    state.top_engine = doc.get('engine') if doc.get('engine') in ('Claude', 'Agy') else 'Claude'
    if state.notice == ROSTER_BAD:
        state.notice = ''
    # 被删的人那页不去同步：同步要关掉它自己所在的标签页，关到一半它就没了，回不到原来那页
    staying = state.me == layout.OUTSIDE or any(p['id'] == state.me for p in people)
    return [('sync', gone)] if changed and staying else []


def _takeover_hint(state, info, now: float) -> str:
    lim = org.effective_limits(render.read_limits(), info, now)
    pools = [pair for pair in (lim['five'], lim['week']) if pair[0] is not None]
    if state.top_engine == 'Agy':
        recovered = bool(pools and all(pct < resume.HOT or (rst is not None and now >= rst) for pct, rst in pools))
        if not recovered:
            state.claude_recovered_at = None
            return ''
        if state.claude_recovered_at is None:
            state.claude_recovered_at = now
        if 0 <= now - state.claude_recovered_at < SWITCHBACK_HINT_WINDOW:
            return 'Claude 已恢复 · 按 T 换回 Claude'
        return ''
    state.claude_recovered_at = None
    long_exhausted = any(pct >= resume.HOT and rst is not None and (rst - now) > 90 * 60 for pct, rst in pools)
    if not long_exhausted:
        return ''
    from . import takeover
    _, problems, has_data = takeover.agy_model_quota(None, now)   # 和接替预检同一个判定：预检会拒的不提示「按 T」
    if has_data and not problems:
        return 'Claude 满额 · 切组织或按 T 换 agy' if render.has_other_org(info) else 'Claude 满额 · 按 T 接替到 agy'
    return ''


def _retry(state) -> str:
    """强起第二个接替只认底栏正显示着「可能还在跑」的时候：提示被点别处清掉、被别的话盖掉，都不再强起。"""
    return state.takeover_retry if state.notice == MAYBE_RUNNING else ''


def bottom_notice(state, now=None) -> str:
    now_ts = time.time() if now is None else float(now)
    if state.confirm_target:
        if now_ts <= state.confirm_until:
            return '再按一次 T 确认 / 其它键取消'
        state.confirm_target, state.confirm_until = '', 0.0
    from . import takeover
    if state.takeover_target and now_ts - state.takeover_since > takeover.RUNNING_MAX_AGE:
        if takeover.running_state(now_ts) == 'maybe':
            state.notice, state.takeover_retry = MAYBE_RUNNING, state.takeover_target
        else:
            state.notice = '没等到接替结果，可跑 superclaude 接替 %s 查看' % state.takeover_target
        state.notice_until, state.takeover_target = now_ts + NOTICE_TTL, ''
    if state.notice_until and now_ts > state.notice_until:
        state.notice, state.notice_until, state.takeover_retry = '', 0.0, ''
    existing = state.notice or state.check
    if existing:
        return existing
    info = org.cached()
    switched = info.get('switched_at')
    if type(switched) in (int, float) and 0 <= now_ts - switched < 600:
        return '已切到 %s · 浏览器扩展要重登' % org.label(info, 12)
    return _takeover_hint(state, info, now_ts)


def bottom_height(h, org_state=None) -> int:
    """单组织照旧；另一个组织摘要占一行。24 行起再加 Grok/agy 四行。"""
    state = org.cached() if org_state is None else org_state
    return (7 if h >= 24 else 3) + (1 if render.has_other_org(state) else 0)


def bottom_lines(state, w, h, now, org_state=None):
    cached = org.cached() if org_state is None else org_state
    if state.top_engine == 'Agy':
        notice = bottom_notice(state, now=now)
        h_lim = render.read_helper_limits(now, with_resets=True)
        # 上方 agy；h>=24 时第四行固定是另一个桶，分界线下方每个 Claude 号一行、再一行 Grok
        lines = render.agy_lines(h_lim.get('agy'), w, now, notice=notice, extra=h >= 24 or render.has_other_org(cached))
        if h >= 24:
            lines += render.agy_lower_lines(render.read_limits(), cached, h_lim.get('grok'), w, now)
        return lines
    lines = render.claude_lines(render.read_limits(), w, now, bottom_notice(state, now=now), cached)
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


def on_event(state, ev, now=None) -> list:
    now_ts = time.time() if now is None else float(now)
    if state.confirm_target and now_ts > state.confirm_until:
        state.confirm_target, state.confirm_until = '', 0.0
    if ev == ('key', 'takeover'):
        if state.confirm_target:
            target = state.confirm_target
            state.confirm_target, state.confirm_until = '', 0.0
            return [('takeover', target)]
        hint = bottom_notice(state, now=now_ts)
        if '按 T' not in hint and state.notice_until:   # 会过期的提示盖住了「按 T」，照样能按
            hint = _takeover_hint(state, org.cached(), now_ts)
        if '按 T' in hint:
            state.confirm_target = _retry(state) or ('claude' if state.top_engine == 'Agy' else 'agy')
            state.confirm_until = now_ts + CONFIRM_SECONDS
        return []
    state.confirm_target, state.confirm_until = '', 0.0
    if ev == ('key', 'cancel'):
        return []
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
            elif row['kind'] in ('head', 'logo') and '等你回话' in row.get('right', ''):   # 点头部「等你回话 N」：去看「等你的事」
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


def perform_action(state, a) -> None:
    state.notice_until = 0.0
    try:
        if a[0] == 'goto':
            layout.goto(a[1])
        elif a[0] == 'focus':
            ext.zj('move-focus', 'right')
        elif a[0] == 'takeover':
            from . import takeover
            force, state.takeover_retry = _retry(state) == a[1], ''
            res = takeover.start_async(a[1], force=force)
            if res == 'started':
                state.notice = '正在接替到 %s…' % a[1]
                state.takeover_target, state.takeover_since = a[1], time.time()
            elif res == 'maybe':
                state.notice, state.takeover_retry = MAYBE_RUNNING, a[1]
                state.notice_until = time.time() + NOTICE_TTL
            else:
                state.notice = '上一次接替还在跑' if res == 'running' else '没能启动后台接替进程'
                state.notice_until = time.time() + NOTICE_TTL
            return
        else:
            layout.sync_tabs(state.people, a[1])
    except ext.ExtError as e:
        state.notice = str(e)
        return
    except Exception as e:
        state.notice = '操作出错：%s' % e
        return
    if state.notice not in (ROSTER_BAD, REFRESH_BAD) and not state.notice.startswith('正在接替'):
        state.notice = ''   # 上一次操作的出错提示，这次做成了就清掉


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
        perform_action(state, a)

    def write_out(text, flush=True) -> bool:
        try:
            out.write(text)
            if flush:
                out.flush()
            return True
        except (OSError, ValueError):
            return False

    def draw(win, tick, clear) -> bool:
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
        return write_out(''.join(lines))

    def spin(win, tick) -> bool:
        """只重画在忙的那几个小圆点，不整屏重画。"""
        dots = ['\x1b[%d;%dH%s%s%s%s' % (j + 1, r['indent'] + 2, render.SEL_BG if r['pid'] == me else '',
                                         render.fg('busy'), render.SPIN[tick % len(render.SPIN)], render.RST)
                for j, (_, r) in enumerate(win[:max(0, state.size[1] - bottom_height(state.size[1]))])
                if r['kind'] == 'person' and r['cat'] == 'busy']
        return not dots or write_out(''.join(dots))

    def bye(*_):
        raise SystemExit

    signal.signal(signal.SIGTERM, bye)
    signal.signal(signal.SIGHUP, bye)
    signal.signal(signal.SIGWINCH, lambda *_: flag.update(resized=True))
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        if not write_out('\x1b[?1049h\x1b[?25l\x1b[?1000h\x1b[?1006h\x1b[2J', flush=False):   # 备用屏、藏光标、开鼠标上报
            return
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
                if not draw(win, tick, clear):
                    return
            else:
                if not spin(win, tick):
                    return
            if not select.select([fd], [], [], 0.14)[0]:
                continue
            try:
                data = os.read(fd, 4096)
            except (OSError, ValueError):
                return
            if not data:   # 终端没了
                return
            evs = parse_input(data)
            if not evs and state.confirm_target:
                state.confirm_target, state.confirm_until = '', 0.0
            for ev in evs:
                for a in on_event(state, ev):
                    act(a)
            flag['dirty'] = True
    finally:
        try:
            out.write('\x1b[?1000l\x1b[?1006l\x1b[?25h\x1b[?1049l')
        except (OSError, ValueError):
            pass
        try:
            out.flush()
        except (OSError, ValueError):
            pass
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        except (termios.error, OSError, ValueError):
            pass
