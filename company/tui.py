"""任务栏：读鼠标和键盘、定时刷新、画屏（含 / 模糊秒跳、d 驾驶舱秒切与零重启热重载）。"""; import os, queue, re, select, signal, sys, termios, threading, time, tty; from dataclasses import dataclass, field; from typing import Optional
from . import disk, ext, layout, mail, moved, org, paths, posts, render, resume, roster, selfcheck, status
ROSTER_BAD, REFRESH_BAD = '花名册读不了，先按上一份显示', '刷新出错，状态可能不准'; CLICKABLE = ('person', 'outside'); CONFIRM_SECONDS, NOTICE_TTL, HEARTBEAT_INTERVAL = 5.0, 60.0, 15.0
MAYBE_RUNNING = '上一次接替可能还在跑，再按 T 会再起一个'; _EV = re.compile( rb'\x1b\[<(\d+);(\d+);(\d+)([Mm])|\x1b[\[O]([AB])|\x1b\[200~[\s\S]*?\x1b\[201~' rb'|\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]|([\r\n])')
@dataclass
class State:
    me: str; people: list = field(default_factory=list); archived: list = field(default_factory=list); rows: list = field(default_factory=list); top: int = 0
    cur: Optional[int] = None; size: tuple = (layout.SIDE, 40); notice: str = ''; check: str = ''; mtime: Optional[float] = None; usage_mtime: Optional[float] = None
    config_mtime: Optional[float] = None; top_engine: str = 'Claude'; quota_engine: str = 'Claude'; confirm_target: str = ''; confirm_until: float = 0.0
    takeover_seen_at: float = 0.0; notice_until: float = 0.0; takeover_target: str = ''; takeover_since: float = 0.0; takeover_retry: str = ''; started: bool = False
    org_state: dict = field(default_factory=dict); grok_5h: bool = False; async_snap: bool = False; jump_query: Optional[str] = None
def parse_input(data: bytes, jump_mode: bool = False) -> list:
    if jump_mode:
        if data == b'\x1b': return [('key', 'esc')]
        if len(data) == 1 and data in (b'\x7f', b'\x08'): return [('key', 'backspace')]
        if b'\x1b' not in data:
            out = []
            for ch in data.decode('utf-8', 'ignore'):
                if ch in ('\r', '\n'): out.append(('key', 'enter'))
                elif ch in ('\x7f', '\x08'): out.append(('key', 'backspace'))
                elif ch >= ' ': out.append(('text', ch))
            return out
    elif len(data) == 1:
        if data in (b'\r', b'\n'): return [('key', 'enter')]
        if data in (b'T', b't'): return [('key', 'takeover')]
        if data in (b'D', b'd'): return [('key', 'cockpit')]
        if data in (b'Z', b'z'): return [('key', 'home')]
        if data == b'/': return [('key', 'jump')]
        return [('key', 'cancel')]
    out = []
    for m in _EV.finditer(data):
        btn, x, y, kind, arrow, enter = m.group(1, 2, 3, 4, 5, 6)
        if btn is not None:
            if btn == b'0' and kind == b'm': out.append(('click', int(x), int(y)))
            elif btn in (b'64', b'65') and kind == b'M': out.append(('wheel', -1 if btn == b'64' else 1))
        elif arrow: out.append(('key', 'up' if arrow == b'A' else 'down'))
        elif enter: out.append(('key', 'enter'))
    return out
def _rows(people, snap, archived):
    reports = {p['id']: posts.latest_report(p['id'], with_body=False) for p in people}
    return render.build_rows(people, snap, reports, status.outside_waiting(snap, {'people': people, 'archived': archived}), disk_alert=disk.current_alert())
def _grok_has_5h(grok) -> bool: return bool(isinstance(grok, dict) and any(k == '5h' for k, _ in (grok.get('pools') or ())))
def refresh(state) -> list:
    from . import takeover; first_refresh = not state.started; state.started = True; t_res = takeover.read_result()
    if first_refresh: state.takeover_seen_at = float(t_res['at']) if t_res else time.time()
    elif t_res and float(t_res['at']) > state.takeover_seen_at:
        state.takeover_seen_at = float(t_res['at']); state.notice = str(t_res.get('summary') or ''); state.notice_until, state.takeover_target, state.takeover_retry = time.time() + NOTICE_TTL, '', ''
    snap = status.snapshot(readonly=True, async_refresh=True) if state.async_snap else status.snapshot(); lim = render.read_limits(); cfg_mtime = paths.try_or(lambda: paths.claude_config().stat().st_mtime, None, OSError)
    if (lim.get('mtime') is not None and lim.get('mtime') != state.usage_mtime) or cfg_mtime != state.config_mtime:
        state.usage_mtime, state.config_mtime = lim.get('mtime'), cfg_mtime
        if lim.get('mtime') is not None or cfg_mtime is not None: org.observe(time.time(), lim)
    state.org_state, now_ts = org.cached(), time.time(); state.grok_5h = _grok_has_5h(render._pools(paths.grok_usage_file(), now_ts))
    status.maybe_refresh_agy(); status.maybe_refresh_grok(); disk.maybe_refresh(); selfcheck.maybe_start(); resume.maybe_start(); mail.maybe_start()
    try:
        hb = paths.cache_dir() / 'tui-heartbeat'
        if not paths.stamp_fresh(hb, now_ts, HEARTBEAT_INTERVAL): paths.touch_stamp(hb, now_ts)
    except OSError: pass
    state.check = selfcheck.summary(); selected = ((state.rows[state.cur]['kind'], state.rows[state.cur].get('pid')) if state.cur is not None and 0 <= state.cur < len(state.rows) else None)
    def restore_cursor():
        if selected and selected[1]: state.cur = next((i for i, r in enumerate(state.rows) if r['kind'] == selected[0] and r.get('pid') == selected[1]), None)
    try:
        mtime = paths.roster_file().stat().st_mtime; doc = roster.fast_load()
        if moved.adopt(doc, snap): mtime = paths.roster_file().stat().st_mtime; doc = roster.fast_load()
        people = roster.people(doc); state.rows = _rows(people, snap, doc.get('archived', [])); restore_cursor()
    except roster.LOAD_ERRORS: state.notice = ROSTER_BAD; state.rows = _rows(state.people, snap, state.archived); restore_cursor(); return []
    changed = state.mtime is not None and mtime != state.mtime; now_ids = {p['id'] for p in people}; gone = sorted(p['id'] for p in state.people if p['id'] not in now_ids)
    state.people, state.mtime, state.archived = people, mtime, doc.get('archived', [])
    state.top_engine = doc.get('engine') if doc.get('engine') in ('Claude', 'Agy') else 'Claude'; c = next((p for p in people if p.get('role') == 'console'), None)
    state.quota_engine = ('Agy' if c.get('engine') in ('Agy', 'agy') else 'Claude') if c else state.top_engine
    if state.notice == ROSTER_BAD: state.notice = ''
    staying = state.me == layout.OUTSIDE or any(p['id'] == state.me for p in people); return [('sync', gone)] if changed and staying else []
def _takeover_hint(state, info, now: float) -> str:
    if state.top_engine == 'Agy': return ''
    lim = org.effective_limits(render.read_limits(), info, now); pools = [pair for pair in (lim['five'], lim['week']) if pair[0] is not None]
    if not any(pct >= resume.HOT and rst is not None and (rst - now) > 90 * 60 for pct, rst in pools): return ''
    from . import takeover; _, problems, has_data = takeover.agy_model_quota(None, now); return ('Claude 满额 · 切组织或按 T 换 Agy' if render.has_other_org(info) else 'Claude 满额 · 按 T 接替到 Agy') if (has_data and not problems) else ''
def _retry(state) -> str: return state.takeover_retry if state.notice == MAYBE_RUNNING else ''
def _jump_matches(state) -> list:
    can = [i for i, r in enumerate(state.rows) if r['kind'] in CLICKABLE and r.get('pid')]; q = (state.jump_query or '').strip().lower()
    if not q: return can
    return [i for i in can if q in str(state.rows[i].get('pid') or '').lower() or q in str(state.rows[i].get('text') or '').lower() or q in str(state.rows[i].get('dept') or '').lower()]
def bottom_notice(state, now=None, org_state=None) -> str:
    if state.jump_query is not None:
        ms = _jump_matches(state)
        if not ms: return '跳转: %s（无匹配，Esc 取消）' % state.jump_query
        cur_idx = state.cur if state.cur in ms else ms[0]; target_name = state.rows[cur_idx].get('text') or state.rows[cur_idx].get('pid') or ''; return '跳转: %s → %s（回车/Esc）' % (state.jump_query or '…', target_name)
    now_ts = time.time() if now is None else float(now)
    if state.confirm_target:
        if now_ts <= state.confirm_until: return '再按一次 T 确认 / 其它键取消'
        state.confirm_target, state.confirm_until = '', 0.0
    from . import takeover
    if state.takeover_target and now_ts - state.takeover_since > takeover.RUNNING_MAX_AGE:
        if takeover.running_state(now_ts) == 'maybe': state.notice, state.takeover_retry = MAYBE_RUNNING, state.takeover_target
        else: state.notice = '没等到接替结果，可跑 superclaude 接替 %s 查看' % state.takeover_target
        state.notice_until, state.takeover_target = now_ts + NOTICE_TTL, ''
    if state.notice_until and now_ts > state.notice_until: state.notice, state.notice_until, state.takeover_retry = '', 0.0, ''
    if state.notice or state.check: return state.notice or state.check
    info = org.cached() if org_state is None else org_state; switched = info.get('switched_at')
    if type(switched) in (int, float) and 0 <= now_ts - switched < 600: return '已切到 %s · 浏览器扩展要重登' % org.label(info, 14)
    return _takeover_hint(state, info, now_ts)
def bottom_height(h, org_state=None, grok_5h=None) -> int:
    cached = org.cached() if org_state is None else org_state; two = 1 if render.has_other_org(cached) else 0
    if h < 24: return 3 + two
    if grok_5h is None: grok_5h = _grok_has_5h(render._pools(paths.grok_usage_file(), time.time()))
    return 10 + 2 * two + (1 if grok_5h else 0)
def bottom_lines(state, w, h, now, org_state=None):
    cached = org.cached() if org_state is None else org_state; notice = bottom_notice(state, now=now, org_state=cached)
    if state.quota_engine == 'Agy':
        h_lim = render.read_helper_limits(now, with_resets=True); state.grok_5h = _grok_has_5h(h_lim.get('grok'))
        lines = render.agy_lines(h_lim.get('agy'), w, now, notice=notice, extra=True if h >= 24 else ('compact' if render.has_other_org(cached) else False))
        if h >= 24: lines += render.agy_lower_lines(render.read_limits(), cached, h_lim.get('grok'), w, now) + [render.switch_tip_line(w)]
        return lines
    if h < 24: return render.claude_lines(render.read_limits(), w, now, notice, cached)
    h_lim = render.read_helper_limits(now, with_resets=True); state.grok_5h = _grok_has_5h(h_lim.get('grok'))
    return (render.claude_lines(render.read_limits(), w, now, notice, cached, full=True) + render.claude_lower_lines(cached, h_lim, w, now) + [render.switch_tip_line(w)])
def _vis(state): return max(1, state.size[1] - bottom_height(state.size[1], state.org_state, state.grok_5h))
def _scroll(state, top): state.top = render.window(state.rows, top, _vis(state))[0]
def _keep(state, i):
    vis = _vis(state)
    if i < state.top + 1: _scroll(state, i - 1)
    elif i > state.top + vis - 2: _scroll(state, i - vis + 2)
def scroll_to_me(state) -> None:
    mine = next((i for i, r in enumerate(state.rows) if r['kind'] == 'person' and r['pid'] == state.me), None)
    if mine is not None: _keep(state, mine)
def on_event(state, ev, now=None) -> list:
    now_ts = time.time() if now is None else float(now)
    if state.confirm_target and now_ts > state.confirm_until: state.confirm_target, state.confirm_until = '', 0.0
    if state.jump_query is not None:
        if ev == ('key', 'esc') or ev[0] == 'click':
            state.jump_query = None
            if ev[0] != 'click': return []
        elif ev == ('key', 'backspace'):
            state.jump_query = state.jump_query[:-1]; ms = _jump_matches(state)
            if ms: state.cur = ms[0]; _keep(state, state.cur)
            return []
        elif ev[0] == 'text':
            state.jump_query = (state.jump_query + ev[1])[:24]; ms = _jump_matches(state)
            if ms: state.cur = ms[0]; _keep(state, state.cur)
            return []
        elif ev == ('key', 'enter'):
            ms = _jump_matches(state); target = state.cur if state.cur in ms else (ms[0] if ms else None); state.jump_query = None; return [('goto', state.rows[target]['pid'])] if target is not None else []
        elif ev[0] == 'key' and ev[1] in ('up', 'down'):
            ms = _jump_matches(state)
            if ms: step = 1 if ev[1] == 'down' else -1; at = ms.index(state.cur) + step if state.cur in ms else (0 if step > 0 else len(ms) - 1); state.cur = ms[max(0, min(len(ms) - 1, at))]; _keep(state, state.cur)
            return []
    if ev[0] == 'click' and state.jump_query is None and state.size[1] >= 24 and ev[2] >= state.size[1]: ev = ('key', 'takeover')
    if ev == ('key', 'takeover'):
        if state.confirm_target: target = state.confirm_target; state.confirm_target, state.confirm_until = '', 0.0; return [('takeover', target)]
        bottom_notice(state, now=now_ts)
        if not state.takeover_target: state.confirm_target = _retry(state) or ('claude' if state.top_engine == 'Agy' else 'agy'); state.confirm_until = now_ts + CONFIRM_SECONDS
        return []
    was_confirm = bool(state.confirm_target); state.confirm_target, state.confirm_until = '', 0.0
    if ev == ('key', 'cancel') or (was_confirm and ev[0] == 'key' and ev[1] in ('cockpit', 'home', 'jump')): return []
    if ev == ('key', 'cockpit'): return [('goto', layout.OUTSIDE)]
    if ev == ('key', 'home'): return [('goto', layout.HOME)]
    if ev == ('key', 'jump'):
        state.jump_query = ''; ms = _jump_matches(state)
        if ms and state.cur not in ms: state.cur = ms[0]; _keep(state, state.cur)
        return []
    rows, vis = state.rows, _vis(state); can = [i for i, r in enumerate(rows) if r['kind'] in CLICKABLE and r.get('pid')]
    if ev[0] == 'click':
        state.top, win = render.window(rows, state.top, vis)
        if 1 <= ev[2] <= len(win):
            i, row = win[ev[2] - 1]
            if row['kind'] == 'more': _scroll(state, state.top + row['dir'] * max(1, vis // 2))
            elif i in can: return [('goto', row['pid'])]
            elif row['kind'] in ('head', 'logo'): return [('goto', layout.OUTSIDE)]
        return []
    elif ev[0] == 'wheel': _scroll(state, state.top + 3 * ev[1])
    elif ev[1] == 'enter':
        if state.cur in can: return [('goto', rows[state.cur]['pid'])]
    elif can: step = 1 if ev[1] == 'down' else -1; at = can.index(state.cur) + step if state.cur in can else (0 if step > 0 else len(can) - 1); state.cur = can[max(0, min(len(can) - 1, at))]; _keep(state, state.cur)
    return []
def perform_action(state, a) -> None:
    is_sync = a[0] == 'sync'
    if not is_sync: state.notice_until = 0.0
    try:
        if a[0] == 'goto': layout.goto(a[1])
        elif a[0] == 'focus': ext.zj('move-focus', 'right')
        elif a[0] == 'takeover':
            from . import takeover; force, state.takeover_retry = _retry(state) == a[1], ''; res = takeover.start_async(a[1], force=force)
            if res == 'started': state.notice = '正在接替到 %s…' % ('Agy' if a[1] == 'agy' else 'Claude' if a[1] == 'claude' else a[1]); state.takeover_target, state.takeover_since = a[1], time.time()
            elif res == 'maybe': state.notice, state.takeover_retry, state.notice_until = MAYBE_RUNNING, a[1], time.time() + NOTICE_TTL
            else: state.notice, state.notice_until = ('上一次接替还在跑' if res == 'running' else '没能启动后台接替进程'), time.time() + NOTICE_TTL
            return
        else: layout.sync_tabs(state.people, a[1])
    except ext.ExtError as e: state.notice, state.notice_until = str(e), 0.0; return
    except Exception as e: state.notice, state.notice_until = '操作出错：%s' % e, 0.0; return
    if not (is_sync and state.notice_until) and state.notice not in (ROSTER_BAD, REFRESH_BAD) and not state.notice.startswith('正在接替'): state.notice = ''
def _size(): return paths.try_or(lambda: tuple(os.get_terminal_size(sys.stdout.fileno())), (layout.SIDE, 40), OSError)
def run(pid) -> None:
    me, boot_mt = pid, paths.code_mtime(force=True); state = State(me=me, size=_size()); refresh(state); state.async_snap = True; scroll_to_me(state)
    todo, flag = queue.SimpleQueue(), {'dirty': True, 'resized': False}; fd, out = sys.stdin.fileno(), sys.stdout
    def poll():
        while True:
            time.sleep(1)
            try:
                for a in refresh(state): todo.put(a)
                if state.notice == REFRESH_BAD: state.notice = ''
            except Exception: state.notice = REFRESH_BAD
            flag['dirty'] = True
    def write_out(text, flush=True) -> bool:
        try:
            out.write(text)
            if flush: out.flush()
            return True
        except (OSError, ValueError): return False
    def draw(tick, clear):
        w, h = state.size; lines = ['\x1b[2J'] if clear else []; bottom = bottom_lines(state, w, h, time.time(), state.org_state); bh = len(bottom); state.top, cur_win = render.window(state.rows, state.top, max(1, h - bh))
        for j in range(max(0, h - bh)): line = render.render_line(cur_win[j][1], w, me, state.cur is not None and cur_win[j][0] == state.cur, tick) if j < len(cur_win) else ''; lines.append('\x1b[%d;1H%s\x1b[K' % (j + 1, line))
        for j, line in enumerate(bottom): lines.append('\x1b[%d;1H%s%s\x1b[K' % (max(1, h - bh + 1 + j), line, render.RST))
        return cur_win if write_out(''.join(lines)) else None
    def spin(win, tick) -> bool:
        dots = ['\x1b[%d;%dH%s%s%s%s' % (j + 1, r['indent'] + 2, render.SEL_BG if r['pid'] == me else '', render.fg('busy'), render.SPIN[tick % len(render.SPIN)], render.RST)
                for j, (_, r) in enumerate(win[:_vis(state)]) if r['kind'] == 'person' and r['cat'] == 'busy']
        return not dots or write_out(''.join(dots))
    def restore_tty():
        for fn in (lambda: out.write('\x1b[?1000l\x1b[?1006l\x1b[?25h\x1b[?1049l'), out.flush, lambda: termios.tcsetattr(fd, termios.TCSADRAIN, old)): paths.silent(lambda: fn(), (termios.error, OSError, ValueError))
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(SystemExit)); signal.signal(signal.SIGHUP, lambda *_: (_ for _ in ()).throw(SystemExit))
    signal.signal(signal.SIGWINCH, lambda *_: flag.update(resized=True)); old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        if not write_out('\x1b[?1049h\x1b[?25l\x1b[?1000h\x1b[?1006h\x1b[2J', flush=False): return
        threading.Thread(target=poll, daemon=True).start(); win = []; j_trig = paths.cache_dir() / ('jump-trigger-%s' % pid)
        while True:
            if j_trig.exists(): paths.silent(lambda: j_trig.unlink(missing_ok=True)); on_event(state, ('key', 'jump')); flag['dirty'] = True
            while not todo.empty(): perform_action(state, todo.get()); flag['dirty'] = True
            clear = flag['resized']
            if clear: flag['resized'], state.size = False, _size(); scroll_to_me(state)
            tick = int(time.time() * 7)
            if clear or flag['dirty']:
                flag['dirty'] = False; win = draw(tick, clear)
                if win is None: return
            elif not spin(win, tick): return
            if not select.select([fd], [], [], 0.14)[0]:
                if 'unittest' not in sys.modules and not state.confirm_target and state.jump_query is None and paths.code_updated(boot_mt):
                    sc_bin = str(paths.repo() / 'bin' / 'superclaude')
                    if os.path.isfile(sys.executable) and os.path.isfile(sc_bin):
                        restore_tty()
                        try: os.execv(sys.executable, [sys.executable, sc_bin, 'ui', pid])
                        except OSError: boot_mt = paths.code_mtime(force=True); tty.setraw(fd); write_out('\x1b[?1049h\x1b[?25l\x1b[?1000h\x1b[?1006h\x1b[2J', flush=False); flag['dirty'] = True
                    else: boot_mt = paths.code_mtime(force=True)
                continue
            try: data = os.read(fd, 4096)
            except (OSError, ValueError): return
            if not data: return
            evs = parse_input(data, jump_mode=(state.jump_query is not None))
            if not evs and state.confirm_target: state.confirm_target, state.confirm_until = '', 0.0
            for ev in evs:
                for a in on_event(state, ev): perform_action(state, a)
            flag['dirty'] = True
    finally: restore_tty()
