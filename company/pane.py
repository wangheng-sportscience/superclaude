"""右边的对话位：没接入会话时显示说明屏或总裁驾驶舱，按回车接进会话，退出后回到说明屏。"""
import io, os, re, select, signal, sys, termios, time
from . import agy, agyrun, assist, call, decide, ext, mail, moved, paths, posts, render, roster, status
def _agy_cmd():
    exe = paths.try_or(lambda: agy.binary(), os.path.abspath(os.environ.get('COMPANY_AGY') or os.path.expanduser('~/.local/bin/agy')), agy.AgyError)
    return [exe, '--mode', 'auto', '--remote-control', '--settings', agy.ALLOW_OUTSIDE]
class _EngineCmd(dict):
    def __getitem__(self, key): return _agy_cmd() if key == 'Agy' else super().__getitem__(key)
    def get(self, key, default=None): return _agy_cmd() if key == 'Agy' else super().get(key, default)
    def values(self): return [self[k] for k in self]
ENGINE_CMD = _EngineCmd({'Grok': ['grok'], 'Agy': []}); _TABLE_ONLY = frozenset('|-: \t─━│┃┼├┤┬┴╋┌┐└┘')
_REPORT_STATE_COLORS = {'做完了': 'busy', '等回答': 'wait', '等验收': 'wait', '卡住了': 'hot', None: 'dim'}; _NO_START = frozenset('，。、；：？！）」』》】〉,.;:?!)]}…')
ASK_MAX, NOBODY, WATCH_EVERY, KILL_AFTER = 6, '现在没有人在等你。', 2, 5; _READ = object(); TTY_RESET = '\x1b[?1049l\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?2004l\x1b[?25h'
_EMPTY_SNAP = {'by_sid': {}, 'all': [], 'assists': [], 'helpers': [], 'stale': False}; _rep_lines_cache = {}
def _md_lite(line):
    line = line.expandtabs(4); stripped = line.strip()
    if stripped and all(ch in _TABLE_ONLY for ch in stripped): return None, None
    if stripped.startswith('|'): line = ' · '.join(c.strip() for c in stripped.split('|') if c.strip())
    heading = re.match(r'^#{1,6}\s+', line); line, style = (line[heading.end():], 'head') if heading else (line, None)
    return re.sub(r'^(\s*)[-*]\s+', r'\1• ', line.replace('**', '').replace('`', '')), style
def _fold(text, width):
    text = render.plain(text)
    if width >= 1 and render.dw(text) <= width: return [text]
    bullet = re.match(r'^(\s*)• ', text); cont = render.clip(bullet.group(1) + '  ' if bullet else '', width - 2)
    ascii_run = lambda ch: ch.isascii() and not ch.isspace()
    def splits_short_word(pos):
        if not (0 < pos < len(text) and ascii_run(text[pos - 1]) and ascii_run(text[pos])): return False
        s, e = pos - 1, pos
        while s and ascii_run(text[s - 1]): s -= 1
        while e < len(text) and ascii_run(text[e]): e += 1
        return e - s <= min(20, width - render.dw(cont))
    def starts_bad(pos):
        while pos < len(text) and text[pos] == ' ': pos += 1
        return pos < len(text) and text[pos] in _NO_START
    out = []
    while text or not out:
        prefix = cont if out else ''; room, end, used = width - render.dw(prefix), 0, 0
        while end < len(text) and used + render.cw(text[end]) <= room: used += render.cw(text[end]); end += 1
        if text and end == 0: end = 1
        if end < len(text):
            hard_end = end
            for kw in (True, False):
                while end and (starts_bad(end) or (kw and splits_short_word(end))): end -= 1
                if end: break
                end = hard_end
            end = end or hard_end
        out.append(prefix + text[:end]); text = text[end:].lstrip(' ')
    return out
def _report_lines(report, size=None, budget=None):
    if not report: return []
    cols, rows = (100, 40) if size is None else size; budget = max(4, rows - 7 if budget is None else budget); body_s = report.get('body', '')
    ckey = (str(report.get('path') or ''), report.get('mtime'), report.get('state'), len(body_s), hash(body_s), cols, budget); hit = _rep_lines_cache.get(ckey)
    if hit is not None: return list(hit)
    width = max(10, cols - 6); raw_body = [report.get('state') or '（汇报第一行格式不对）'] + body_s.split('\n'); cleaned = []
    for raw in raw_body[1:]:
        text, style = _md_lite(raw)
        if text is None: continue
        if not text.strip():
            text, style = '', None
            if not cleaned or not cleaned[-1][0]: continue
        cleaned.append((text, style))
    content = ['    ' + render.fg(_REPORT_STATE_COLORS.get(report.get('state'), 'dim')) + x + '\x1b[0m' for x in _fold(raw_body[0], width)]
    for text, style in cleaned:
        for part in _fold(text, width): content.append('    ' + ('\x1b[1m' + part + '\x1b[22m' if style == 'head' else part))
    out = ['', '最近一次汇报（%s）：' % time.strftime('%m-%d %H:%M', time.localtime(report['mtime']))]; room = budget - len(out)
    if len(content) > room: content = content[:room - 1] + ['    ……（共 %d 行）' % len(raw_body)]
    res = out + content
    if len(_rep_lines_cache) > 64: _rep_lines_cache.clear()
    _rep_lines_cache[ckey] = res; return list(res)
def _hold_claude(s_cur):
    return bool(s_cur and (s_cur.get('busy') or s_cur.get('status') == 'waiting' or (s_cur.get('state') == 'working' and s_cur.get('alive'))
                           or (s_cur.get('alive') and s_cur.get('kind') != 'background')))
def plan(person, snap, report, size=None, doc=None):
    size = (100, 40) if size is None else size; finish = lambda lines, argv, up: (lines + _report_lines(report, size, size[1] - 7 - len(lines)), argv, up)
    engine = person.get('engine', 'Claude')
    if person.get('role') == 'helper':
        cmd = ENGINE_CMD.get(engine); lines = ['这是外包 Agent：%s。' % engine, '', ('按回车，在这里打开 %s 的界面，你可以直接用它。' % engine) if cmd else '它没有对话界面，只在后台被别的会话叫去干活。']; cur = []
        for row in snap.get('assists', ()):
            if isinstance(row, dict) and row.get('engine') == engine:
                paths.silent(lambda: cur.append('现在在帮：%s · %s（已 %d 分钟）' % (row['dept'], row['task'], int(max(0, time.time() - float(row['started'])) // 60))), (KeyError, TypeError, ValueError, OverflowError))
        if cur: lines += [''] + cur
        hist, labels = [], {'ok': '成', 'fail': '没成', 'timeout': '超时', 'empty': '结果太短'}
        for row in assist.recent(engine):
            try:
                hist.append('%s %s · %s（%d 分钟，%s）' % (time.strftime('%m-%d %H:%M', time.localtime(float(row['started']))),
                                                        row['dept'], row['task'], int(float(row['seconds'])) // 60, labels[row['state']]))
            except (KeyError, TypeError, ValueError, OverflowError, OSError): pass
        if hist: lines += ['', '最近帮过：'] + hist
        return finish(lines, list(cmd) if cmd else None, False)
    if engine == 'Agy':
        st = agyrun.cached_state(person['id']); hp = agyrun.handover_progress(person['id'], st=st); now_txt = status.of(person, snap, report)[1]
        if agyrun.is_busy(person['id']):
            tail = agyrun.read_turn_log_tail(person['id'], 12)
            hint = ('按回车：查看实时交接进度（不会打断后台对账，Ctrl+C 随时返回），交接完自动打开 Agy 界面。' if hp else '按回车：先看这一轮的实时日志，这一轮一结束自动打开 Agy 界面（退出 Agy 后自动回到这里）。')
            lines = ['这是一个 Agy 会话，正在后台跑一轮（%s）。' % now_txt, '', hint] + ((['', '最近进展：'] + ['  ' + x for x in tail]) if tail else [])
        else:
            hint = ('按回车：查看实时交接进度（不会打断后台对账，Ctrl+C 随时返回），交接完自动打开 Agy 界面。' if hp else '按回车，直接打开它的 Agy 交互界面（带 --mode auto --remote-control，手机/网页 antigravity.google.com 同步可看）。')
            lines = ['这是一个 Agy 岗位会话，现在的状态：%s。' % now_txt, '', hint]; why = str(st.get('last_error') or '')
            if why.startswith(agyrun.SKIPPED_BACK): lines.insert(1, why)
        return finish(lines, ext.argv_agy_open(person['id'], wait=True), False)
    want_eng = paths.try_or(lambda: roster.target_engine(roster.load() if doc is None else doc, person), engine, roster.LOAD_ERRORS); sid = person.get('sid')
    s_cur = snap['by_sid'].get(sid) if sid else None
    if want_eng == 'Agy' and not _hold_claude(s_cur):
        lines = ['该岗位目标引擎已切到 Agy（当前尚未完成对齐）。', '', '按回车，自动完成引擎对齐并打开它的 Agy 交互界面。']; skip = agyrun.cached_state(person['id']).get('align_skip')
        if skip: lines.insert(1, '没切到 Agy：%s' % skip)
        return finish(lines, ext.argv_agy_open(person['id'], wait=True), False)
    if not sid and person.get('session'): return finish(['上次已经派出这个会话，但还没查到会话 ID。', '为避免重复，不会按名字乱接，也不会重新开；请让总裁办公室核对花名册。'], None, False)
    now = status.of(person, snap, report)[1]
    if s_cur and s_cur.get('kind') == 'background' and s_cur.get('job'):
        return finish(['这是一个后台会话，现在的状态：%s。' % now, '', '按回车，把它接到这里看细节。', '在对话里按 Ctrl+Z 可以回到这一屏，会话不会停。'], ext.argv_attach(s_cur['job']), False)
    if s_cur and s_cur.get('alive'):
        lines = ['这个会话开在别的窗口里，现在的状态：%s。' % now, '', '想把它接进任务栏：', '  1. 等它空闲，到那个窗口，在空的输入框按 ←（它会转到后台接着跑）', '  2. 那个窗口会变成会话列表，可以关掉', '  3. 几秒后这里会自动认出它，再按回车接进来']
        if s_cur.get('busy'): lines += ['', '它现在在忙，建议等它空闲了再做，免得打断手里的活。']
        return finish(lines, None, False)
    if sid and status.has_transcript(sid): return finish(['这个会话现在没开。', '', '按回车，在后台把它叫起来（不发任何话，不花额度），再接到这里。'], None, True)
    name = roster.title(person).replace(' · ', '-'); first = ('这个人原来的会话找不到对话记录了。' if sid else '这里是总裁办公室，你的决策对话。' if person.get('role') == 'console' else '这个人现在还没有会话。')
    return finish([first, '', '按回车，在后台开一个新会话「%s」，再接到这里。' % name], None, True)
def _inbox(width=None, _ctx_out=None):
    doc, snap = roster.fast_load(), status.snapshot(status.CACHE_TTL, readonly=True); statuses = {}
    if _ctx_out is not None: _ctx_out.update(doc=doc, snap=snap, statuses=statuses)
    open_decisions, filed = {}, {}
    for item in decide.local_items():
        filed.setdefault(item.get('pid'), set()).add((item.get('title') or '').strip())
        if item.get('state') == 'open': open_decisions.setdefault(item.get('pid'), []).append(item)
    open_count = sum(len(v) for v in open_decisions.values()); headline = '拍板页 %s（%s）' % (paths.paiban_url(), '%d 件没回' % open_count if open_count else '没有等你定的')
    fold = lambda text, indent='': ([indent + x for x in _fold(text, width - len(indent))] if width else [indent + text])
    rank, blocks, staff = {'console': 0, 'leader': 1}, [], []
    for p in sorted(roster.people(doc), key=lambda p: rank.get(p.get('role'), 2)):
        report = posts.latest_report(p['id'], with_body=False); cat, text = status.of(p, snap, report); statuses[p['id']] = (cat, text); decisions = open_decisions.get(p['id'], [])
        if cat != 'wait' and not decisions: continue
        if p.get('role') not in rank: staff.append('%s（%s）' % (roster.title(p), text)); continue
        fresh = bool(report) and report.get('state') in ('等回答', '等验收')
        if fresh: report = posts.latest_report(p['id'], with_body=True) or report
        when = time.strftime('（%m-%d %H:%M 的汇报）', time.localtime(report['mtime'])) if fresh else ''
        block = [('who', x) for x in fold('%s\u3000%s%s' % (roster.title(p), text, when))]
        d_items = ['[%s] %s｜%s%s' % (it['id'], it.get('title', ''), ' / '.join('%s %s' % (o.get('key', ''), o.get('label', '')) for o in it.get('options', [])),
                                     '｜推荐 ' + it['recommend'] if it.get('recommend') else '') for it in decisions]
        legacy = [a for a in posts.asks(report['body']) if re.split('[｜|]', a)[0].strip() not in filed.get(p['id'], ())] if fresh else []; items = d_items + legacy
        if items:
            block += [('ask', x) for it in items[:ASK_MAX] for x in fold('• ' + it, '    ')]
            if len(items) > ASK_MAX: block.append(('note', '    ……还有 %d 件，点左边它那一行看全' % (len(items) - ASK_MAX)))
        elif fresh:
            head = [t.strip() for t, style in map(_md_lite, report['body'].split('\n')) if t and t.strip() and style != 'head'][:2]
            head = [x if render.dw(x) <= 120 else render.clip(x, 119) + '…' for x in head]; block += [('ask', x) for line in head for x in fold(line, '    ')]
        else: block.append(('note', '    （没有新汇报，点左边它那一行看它在问什么）'))
        blocks.append(block)
    if staff: blocks.append([('note', x) for x in fold('员工里在等的（先归各自的 leader）：' + '、'.join(staff))])
    outside = status.outside_waiting(snap, doc)
    if outside: blocks.append([('note', x) for x in fold('任务栏以外还有 %d 个会话在等你（不在花名册上，这里不列名字）。' % outside)])
    failed = mail.failed_notice()
    if failed: blocks.append([('note', x) for x in fold(failed)])
    out = []
    for b in blocks: out += ([('', '')] if out else []) + b
    return [('note', x) for x in fold(headline)] + (out or [('note', NOBODY)])
def inbox_lines(width=None) -> list:
    try: return [text for _, text in _inbox(width)]
    except (RecursionError,) + roster.LOAD_ERRORS as e: raw = str(e) if isinstance(e, roster.RosterError) else ('清单读不了：%s' % e); return [' '.join(raw.splitlines())]
def _cockpit_sections(doc: dict, snap: dict, width: int, statuses: dict = None) -> list:
    people = [p for p in roster.people(doc) if p.get('role') != 'helper']; hot_items, busy_items = [], []
    for p in people:
        cat, text = statuses[p['id']] if (statuses and p['id'] in statuses) else status.of(p, snap, posts.latest_report(p['id'], with_body=False))
        if cat in ('hot', 'quota'): hot_items.append('%s — %s' % (roster.title(p), text))
        elif cat == 'busy': busy_items.append('%s（%s）— %s' % (roster.title(p), p.get('engine', 'Claude'), text))
    out = []
    if hot_items:
        out += ['', render.BOLD + render.fg('hot') + '🔴 异常关注（%d）' % len(hot_items) + render.RST]
        for it in hot_items[:6]: out += ['  ' + x for x in _fold('• ' + it, max(10, width - 2))]
    if busy_items:
        out += ['', render.BOLD + render.fg('busy') + '🟢 正在干活（%d）' % len(busy_items) + render.RST]
        for it in busy_items[:8]: out += ['  ' + x for x in _fold('• ' + it, max(10, width - 2))]
    feed = posts.recent_feed(people, limit=6)
    if feed:
        out += ['', render.BOLD + render.fg('accent') + '🕒 最新动态' + render.RST]
        for mtime, p, st_txt, summ in feed:
            ts = time.strftime('%m-%d %H:%M', time.localtime(mtime)); line = '[%s] %s · %s%s' % (ts, roster.title(p), st_txt, (' — ' + summ) if summ else '')
            out += ['  ' + x for x in _fold('• ' + line, max(10, width - 2))]
    return out
def plan_outside(size=None):
    cols, rows = (100, 40) if size is None else size; fold_w, ctx = max(10, cols - 4), {}
    try: got = _inbox(fold_w, _ctx_out=ctx)
    except roster.LOAD_ERRORS as e: got = [('note', '花名册读不了：%s' % e)]
    lines = ['\x1b[1m' + text + '\x1b[22m' if kind == 'who' else text for kind, text in got]
    if 'doc' in ctx and 'snap' in ctx: lines += _cockpit_sections(ctx['doc'], ctx['snap'], fold_w, ctx.get('statuses'))
    tail = ['', '按回车，在这里看全部会话（claude agents）。']
    if any(kind == 'who' for kind, _ in got): tail.insert(1, '想回哪一件：点左边那个人，在他的对话里直接说。')
    room = max(1, rows - 7 - len(tail))
    if len(lines) > room: lines = lines[:room - 1] + ['……没显示完：窗口拉高一点，或者问总裁办公室「谁在等我」']
    return lines + tail, ext.argv_sessions(), False
def _run_child(argv, watch=None):
    pid = os.fork()
    if pid == 0:
        try: signal.signal(signal.SIGINT, signal.SIG_DFL); os.chdir(os.path.expanduser('~')); os.environ['CLAUDE_CODE_DISABLE_TERMINAL_TITLE'] = '1'; os.execvp(argv[0], argv)
        except OSError: pass
        os._exit(127)
    by_watch, term_at, next_watch = False, None, time.monotonic() + WATCH_EVERY
    while True:
        try: done, st = os.waitpid(pid, os.WNOHANG if watch else 0)
        except InterruptedError: continue
        if done: return st >> 8, by_watch
        now = time.monotonic()
        if term_at is None and now >= next_watch:
            next_watch = now + WATCH_EVERY; hit = paths.try_or(lambda: watch(), False, roster.LOAD_ERRORS)
            if hit: by_watch, term_at = True, now; os.kill(pid, signal.SIGTERM)
        elif term_at is not None and now - term_at >= KILL_AFTER: paths.silent(lambda: os.kill(pid, signal.SIGKILL), ProcessLookupError); term_at = now + 3600
        time.sleep(0.05)
def _sid_watch(pid, sid0):
    seen = [sid0]
    def watch():
        p = roster.by_id(roster.load(), pid)
        if not p: return True
        sid = p.get('sid')
        if seen[0] is None: seen[0] = sid; return False
        return sid != seen[0]
    return watch
def _is_claude_attach(argv): return len(argv) == 3 and argv == ext.argv_attach(argv[2])
def _attach(pid, argv, sid0=_READ):
    if not _is_claude_attach(argv): return _run_child(argv)
    if sid0 is _READ: sid0 = paths.try_or(lambda: roster.by_id(roster.load(), pid).get('sid'), None, (AttributeError,) + tuple(roster.LOAD_ERRORS))
    return _run_child(argv, _sid_watch(pid, sid0))
def _screen(pid, fresh=False, size=None):
    if pid == '_outside': lines, argv, up = plan_outside(size); return '总裁驾驶舱 · 等你的事', lines, argv, up, None
    try:
        doc = roster.load() if fresh else roster.fast_load(); p = roster.by_id(doc, pid); pure_agy = bool(p and p.get('role') != 'helper' and p.get('engine') == 'Agy' and roster.target_engine(doc, p) == 'Agy')
    except roster.RosterError: raise
    except roster.LOAD_ERRORS as e: raise roster.RosterError('花名册读不了：%s' % e) from e
    snap = dict(_EMPTY_SNAP) if pure_agy else status.snapshot(0 if fresh else status.CACHE_TTL, readonly=not fresh); align_err = None
    if not pure_agy:
        if fresh and p and p.get('role') != 'helper' and p.get('engine', 'Claude') == 'Claude' and snap.get('stale'):
            return ('状态未知：%s' % roster.title(p), ['现在查不到 Claude 会话状态，没有接进、恢复或新开。请稍后再试。'], None, False, None)
        if fresh:
            did_align = False
            try:
                moved.adopt(doc, snap); doc = roster.load(); p = roster.by_id(doc, pid)
                if p and p.get('role') != 'helper' and roster.target_engine(doc, p) != p.get('engine', 'Claude'):
                    did_align = True; res, detail = agyrun.align_person(pid, wait_grace=True)
                    if res in ('skip', 'fail'): align_err = detail
            except roster.RosterError: raise
            except roster.LOAD_ERRORS as e: raise roster.RosterError('花名册读不了：%s' % e) from e
            if did_align:
                snap = status.snapshot(0)
                try: doc = roster.load(); p = roster.by_id(doc, pid)
                except roster.RosterError: raise
                except roster.LOAD_ERRORS as e: raise roster.RosterError('花名册读不了：%s' % e) from e
    if not p: return '（已移除）', ['这个人已经不在花名册上了。'], None, False, None
    rep = posts.latest_report(pid)
    if align_err and roster.target_engine(doc, p) == 'Agy' and p.get('engine', 'Claude') != 'Agy':
        if not _hold_claude(snap['by_sid'].get(p.get('sid')) if p.get('sid') else None):
            head = ['该岗位目标引擎已切到 Agy（当前尚未完成对齐）。', '', '暂无法切到 Agy：%s' % align_err]
            return roster.title(p), head + _report_lines(rep, size, ((100, 40) if size is None else size)[1] - 7 - len(head)), None, False, p.get('sid')
    lines, argv, up = plan(p, snap, rep, size=size, doc=doc)
    if align_err:
        if align_err not in '\n'.join(lines): lines = [lines[0], '暂无法完成引擎对齐：%s' % align_err] + lines[1:]
        if roster.target_engine(doc, p) == 'Claude' and p.get('engine') == 'Agy' and not agyrun.is_busy(pid): argv = None
    return roster.title(p), lines, argv, up, p.get('sid')
def _pty_closed(stdin) -> bool:
    if not isinstance(stdin, io.TextIOBase): return False
    try:
        fd = stdin.fileno()
        if hasattr(select, 'kqueue'):
            kq = select.kqueue()
            try:
                ev = kq.control([select.kevent(fd, select.KQ_FILTER_READ, select.KQ_EV_ADD | select.KQ_EV_ONESHOT)], 1, 0); return bool(ev and (ev[0].flags & select.KQ_EV_EOF))
            finally: kq.close()
        p = select.poll(); p.register(fd, select.POLLHUP); return any(ev & select.POLLHUP for _, ev in p.poll(0))
    except (OSError, ValueError): return True
def run(pid):
    signal.signal(signal.SIGINT, signal.SIG_IGN); signal.signal(signal.SIGHUP, lambda *_: sys.exit(0)); signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    os.environ['COMPANY_PANE_PID'] = pid; boot_mt = paths.code_mtime(force=True); shown, note, fresh_screen = None, [], None
    tty0 = paths.try_or(lambda: termios.tcgetattr(sys.stdin.fileno()), None, (termios.error, OSError, ValueError, AttributeError))
    def reset_tty():
        if tty0 is not None:
            try: termios.tcsetattr(sys.stdin.fileno(), termios.TCSANOW, tty0); sys.stdout.write(TTY_RESET); sys.stdout.flush()
            except (termios.error, OSError, ValueError): pass
    while True:
        size = paths.try_or(lambda: tuple(os.get_terminal_size(sys.stdout.fileno())), (100, 40), (OSError, ValueError))
        if fresh_screen is not None: title, lines, fresh_screen = fresh_screen[0], fresh_screen[1], None
        else:
            try: title, lines = _screen(pid, size=size)[:2]
            except roster.RosterError as e: title, lines = '花名册读不了，先等它改好', [str(e)]
            except roster.LOAD_ERRORS as e: title, lines = '读不了状态或汇报，稍后会自己重试', [str(e)]
        text = '\x1b[2J\x1b[H\n  \x1b[1m%s\x1b[0m\n\n%s\n\n  ' % (title, '\n'.join('  ' + x for x in lines + note))
        if text != shown: shown = text; sys.stdout.write(text); sys.stdout.flush()
        if not select.select([sys.stdin], [], [], 4)[0]:
            if 'unittest' not in sys.modules and not note and paths.code_updated(boot_mt):
                sc_bin = str(paths.repo() / 'bin' / 'superclaude')
                if os.path.isfile(sys.executable) and os.path.isfile(sc_bin):
                    reset_tty()
                    try: os.execv(sys.executable, [sys.executable, sc_bin, 'pane', pid])
                    except OSError: boot_mt, shown = paths.code_mtime(force=True), None
                else: boot_mt = paths.code_mtime(force=True)
            continue
        if not sys.stdin.readline():
            if not sys.stdin.isatty() or _pty_closed(sys.stdin): return
            time.sleep(0.2); continue
        shown, note = None, []; sys.stdout.write('\n  正在进入会话……'); sys.stdout.flush()
        try: title, lines, argv, up, sid = _screen(pid, fresh=True, size=size)
        except roster.LOAD_ERRORS: continue
        if up:
            sys.stdout.write('\n  正在后台起会话，几秒后接进来……'); sys.stdout.flush()
            try: argv, sid = ext.argv_attach(call.open_bg(pid)), _READ
            except call._SwitchedToAgy as e:
                try: title, lines, argv, up, sid = _screen(pid, fresh=True, size=size)
                except roster.LOAD_ERRORS: argv, up = None, False
                if up or not argv: note = ['', str(e)]; continue
            except call._CallError as e: note = ['', str(e)]; continue
        if not argv: fresh_screen = (title, lines); continue
        while True:
            code, by_watch = _attach(pid, argv, sid); reset_tty()
            if code == 127: note = ['', '启动失败：命令起不来（%s）。' % argv[0]]; break
            if any(argv[i:i + 2] == ['agy-open', pid] for i in range(len(argv) - 1)): why = agyrun.take_open_note(pid); note = ['', why] if why else note
            if not by_watch: break
            note = []
            try: _, _, argv, up, sid = _screen(pid, fresh=True, size=size)
            except roster.LOAD_ERRORS: argv, up = None, False
            if not argv or not _is_claude_attach(argv):
                if up: note = ['', '岗位换给了新会话，等它起来后按回车接进来']
                break
