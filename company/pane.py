"""右边的对话位：没接入会话时显示说明屏或总裁驾驶舱，按回车接进会话，退出后回到说明屏。"""; import io, os, re, select, signal, sys, termios, time, tty; from . import agy, agyrun, assist, call, decide, ext, mail, moved, paths, posts, render, roster, status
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
_EMPTY_SNAP = {'by_sid': {}, 'all': [], 'assists': [], 'helpers': [], 'stale': False}; _rep_lines_cache = {}; _ANSI_TOK = re.compile(r'(\x1b\[[0-9;]*m)')
_BAD_ESC = re.compile(r'\x1b\[[0-9;?]*[ -/]*[@-ln-zA-Z~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b(?!\[[0-9;]*m)[@-_]|[\x00-\x1a\x1c-\x1f]')
def _sanitize_cell(s: str) -> str: return _BAD_ESC.sub(' ', str(s or ''))
def _ansi_clip(s: str, n: int, ellipsis: bool = False) -> tuple:
    s = _sanitize_cell(s)
    if n <= 0: return '', 0
    pl = render.plain(s)
    if render.dw(pl) <= n: return (s + render.RST if '\x1b[' in s else s), render.dw(pl)
    lim = max(1, n - 1) if (ellipsis and n >= 2) else n
    if '\x1b[' not in s: c = render.clip(s, lim) + ('…' if ellipsis and n >= 2 else ''); return c, render.dw(c)
    out, used, colored = [], 0, False
    for part in _ANSI_TOK.split(s):
        if not part: continue
        if _ANSI_TOK.fullmatch(part): out.append(part); colored = True; continue
        for ch in part:
            w = render.cw(ch)
            if used + w > lim:
                if ellipsis and n >= 2: out.append('…'); used += 1
                if colored: out.append(render.RST)
                return ''.join(out), used
            out.append(ch); used += w
    if colored: out.append(render.RST)
    return ''.join(out), used
def _ansi_pad(s: str, n: int, ellipsis: bool = False) -> str: c, u = _ansi_clip(s, n, ellipsis=ellipsis); return c + ' ' * max(0, n - u)
def _md_lite(line):
    line = line.expandtabs(4); stripped = line.strip()
    if stripped and all(ch in _TABLE_ONLY for ch in stripped): return None, None
    if stripped.startswith('|'): line = ' · '.join(c.strip() for c in stripped.split('|') if c.strip())
    heading = re.match(r'^#{1,6}\s+', line); line, style = (line[heading.end():], 'head') if heading else (line, None); return re.sub(r'^(\s*)[-*]\s+', r'\1• ', line.replace('**', '').replace('`', '')), style
def _fold(text, width):
    text = render.plain(text)
    if width >= 1 and render.dw(text) <= width: return [text]
    bullet = re.match(r'^(\s*)• ', text); cont = render.clip(bullet.group(1) + '  ' if bullet else '', width - 2); ascii_run = lambda ch: ch.isascii() and not ch.isspace()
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
def _hold_claude(s_cur): return bool(s_cur and (s_cur.get('busy') or s_cur.get('status') == 'waiting' or (s_cur.get('state') == 'working' and s_cur.get('alive')) or (s_cur.get('alive') and s_cur.get('kind') != 'background')))
def plan(person, snap, report, size=None, doc=None, with_report=True):
    size = (100, 40) if size is None else size; finish = lambda lines, argv, up: (lines + (_report_lines(report, size, size[1] - 7 - len(lines)) if with_report else []), argv, up); engine = person.get('engine', 'Claude')
    if person.get('role') == 'helper':
        cmd = ENGINE_CMD.get(engine); lines = ['这是外包 Agent：%s。' % engine, '', ('按回车，在这里打开 %s 的界面，你可以直接用它。' % engine) if cmd else '它没有对话界面，只在后台被别的会话叫去干活。']; cur = []
        for row in snap.get('assists', ()):
            if isinstance(row, dict) and row.get('engine') == engine:
                paths.silent(lambda: cur.append('现在在帮：%s · %s（已 %d 分钟）' % (row['dept'], row['task'], int(max(0, time.time() - float(row['started'])) // 60))), (KeyError, TypeError, ValueError, OverflowError))
        if cur: lines += [''] + cur
        hist, labels = [], {'ok': '成', 'fail': '没成', 'timeout': '超时', 'empty': '结果太短'}
        for row in assist.recent(engine):
            try: hist.append('%s %s · %s（%d 分钟，%s）' % (time.strftime('%m-%d %H:%M', time.localtime(float(row['started']))), row['dept'], row['task'], int(float(row['seconds'])) // 60, labels[row['state']]))
            except (KeyError, TypeError, ValueError, OverflowError, OSError): pass
        if hist: lines += ['', '最近帮过：'] + hist
        return finish(lines, list(cmd) if cmd else None, False)
    if engine == 'Agy':
        st = agyrun.cached_state(person['id']); hp = agyrun.handover_progress(person['id'], st=st); now_txt = status.of(person, snap, report)[1]
        if agyrun.is_busy(person['id']):
            tail = agyrun.read_turn_log_tail(person['id'], 12) if with_report else []; hint = ('按回车：查看实时交接进度（不会打断后台对账，Ctrl+C 随时返回），交接完自动打开 Agy 界面。' if hp else '按回车：先看这一轮的实时日志，这一轮一结束自动打开 Agy 界面（退出 Agy 后自动回到这里）。')
            lines = ['这是一个 Agy 会话，正在后台跑一轮（%s）。' % now_txt, '', hint] + ((['', '最近进展：'] + ['  ' + x for x in tail]) if tail else [])
        else:
            hint = ('按回车：查看实时交接进度（不会打断后台对账，Ctrl+C 随时返回），交接完自动打开 Agy 界面。' if hp else '按回车，直接打开它的 Agy 交互界面（带 --mode auto --remote-control，手机/网页 antigravity.google.com 同步可看）。')
            lines = ['这是一个 Agy 岗位会话，现在的状态：%s。' % now_txt, '', hint]; why = str(st.get('last_error') or '')
            if why.startswith(agyrun.SKIPPED_BACK): lines.insert(1, why)
        return finish(lines, ext.argv_agy_open(person['id'], wait=True), False)
    want_eng = paths.try_or(lambda: roster.target_engine(roster.load() if doc is None else doc, person), engine, roster.LOAD_ERRORS); sid = person.get('sid'); s_cur = snap['by_sid'].get(sid) if sid else None
    if want_eng == 'Agy' and not _hold_claude(s_cur):
        lines = ['该岗位目标引擎已切到 Agy（当前尚未完成对齐）。', '', '按回车，自动完成引擎对齐并打开它的 Agy 交互界面。']; skip = agyrun.cached_state(person['id']).get('align_skip')
        if skip: lines.insert(1, '没切到 Agy：%s' % skip)
        return finish(lines, ext.argv_agy_open(person['id'], wait=True), False)
    if not sid and person.get('session'): return finish(['上次已经派出这个会话，但还没查到会话 ID。', '为避免重复，不会按名字乱接，也不会重新开；请让总裁办公室核对花名册。'], None, False)
    now = status.of(person, snap, report)[1]
    if s_cur and s_cur.get('kind') == 'background' and s_cur.get('job'): return finish(['这是一个后台会话，现在的状态：%s。' % now, '', '按回车，把它接到这里看细节。', '在对话里按 Ctrl+Z 可以回到这一屏，会话不会停。'], ext.argv_attach(s_cur['job']), False)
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
    fold = lambda text, indent='': ([indent + x for x in _fold(text, width - len(indent))] if width else [indent + text]); rank, blocks, staff = {'console': 0, 'leader': 1}, [], []
    for p in sorted(roster.people(doc), key=lambda p: rank.get(p.get('role'), 2)):
        report = posts.latest_report(p['id'], with_body=False); cat, text = status.of(p, snap, report); statuses[p['id']] = (cat, text); decisions = open_decisions.get(p['id'], [])
        if cat != 'wait' and not decisions: continue
        if p.get('role') not in rank: staff.append('%s（%s）' % (roster.title(p), text)); continue
        fresh = bool(report) and report.get('state') in ('等回答', '等验收')
        if fresh: report = posts.latest_report(p['id'], with_body=True) or report
        when = time.strftime('（%m-%d %H:%M 的汇报）', time.localtime(report['mtime'])) if fresh else ''; block = [('who', x) for x in fold('%s\u3000%s%s' % (roster.title(p), text, when))]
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
            ts = time.strftime('%m-%d %H:%M', time.localtime(mtime)); line = '[%s] %s · %s%s' % (ts, roster.title(p), st_txt, (' — ' + summ) if summ else ''); out += ['  ' + x for x in _fold('• ' + line, max(10, width - 2))]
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
def _clean_md_links(s: str) -> str: s = re.sub(r'\[([^\]]+)\]\(file://[^)]+\)', r'\1', str(s or '')); return re.sub(r'file:///[^\s)]+/([^/\s)]+)', r'\1', s)
def _pretty_badge(doc: dict, p: dict, ctok: int = 0) -> str:
    eng = p.get('engine', 'Claude')
    if eng == 'Agy':
        m = agy.resolve_model(p.get('model'), roster.planned_agy_model(doc, p)).replace('gemini-4-', '').replace('gemini-pro-', '').replace('claude-', '')
        parts = [ ('XHigh' if w == 'xhigh' else w.capitalize()) for w in m.split('-') if w ]
        return 'Agy ✦ ' + (' '.join(parts) or 'Default') + (' · %dk' % (ctok // 1000) if ctok >= 1000 else '')
    cm, ce = paths.try_or(lambda: roster.planned_claude_config(doc, p), (p.get('model') or '', p.get('effort') or ''), Exception); ce = p.get('effort') or ce; raw = str(p.get('model') or cm or 'default').replace('claude-', '').replace('-', ' ')
    lbl = re.sub(r'(\d)\s+(\d)', r'\1.\2', ' '.join(w.capitalize() for w in raw.split())) + (' (%s)' % ('XHigh' if ce == 'xhigh' else ce.capitalize()) if ce else ''); return 'Claude ✻ ' + lbl
def _card(heading: str, body: list, width: int, hcol: str = 'accent', max_rows: int = 0) -> list:
    w = max(10, width); heading = _sanitize_cell(heading); h_clip = render.clip(heading, max(3, w - 6)); hw = render.dw(h_clip); bar_n = max(1, w - hw - 5); w_eff = hw + bar_n + 5
    b_fg, r, in_w = render.fg('off'), render.RST, max(4, w_eff - 5)
    top = '%s╭─ %s%s%s %s╮%s' % (b_fg, render.BOLD + render.fg(hcol), h_clip, r, b_fg + '─' * bar_n, r)
    bot = '%s╰%s╯%s' % (b_fg, '─' * (w_eff - 2), r); raw_rows = []
    for raw_ln in body:
        if raw_ln == '': raw_rows.append(''); continue
        for ln in str(raw_ln).splitlines() or ['']:
            ln = _sanitize_cell(ln)
            if '\x1b[' in ln: raw_rows.append(ln); continue
            raw_rows.extend(_fold(ln, in_w))
    if max_rows > 0 and len(raw_rows) > max_rows:
        raw_rows = raw_rows[:max(1, max_rows - 1)] + [render.fg('dim') + render.clip('……（共 %d 行，按回车或 / 进对应会话看详情）' % len(raw_rows), in_w) + r]
    inner = ['%s│%s  %s %s│%s' % (b_fg, r, _ansi_pad(cell, in_w, ellipsis=('\x1b[' in cell)), b_fg, r) for cell in raw_rows]
    return [top] + inner + [bot]
def _fmt_dur(started_at: float) -> str:
    if not started_at or started_at <= 0: return ''
    sec = int(max(0, time.time() - started_at)); return ('%dm %02ds' % (sec // 60, sec % 60)) if sec >= 60 else ('%ds' % sec)
def _node(label: str, state: str, col: str = 'busy') -> str:
    if state == 'active': return render.BOLD + render.fg(col) + '◉ ' + label + render.RST
    if state == 'done': return render.fg('dim') + '✓ ' + label + render.RST
    if state == 'err': return render.BOLD + render.fg('hot') + '✖ ' + label + render.RST
    return render.fg('off') + '○ ' + label + render.RST
def visual_cards(doc: dict, p: dict, snap: dict, rep: dict, base_lines: list, argv, up: bool, align_err: str, size) -> tuple:
    cols, rows = (100, 40) if size is None else size; card_w = max(14, min(cols - 4, 92)); eng = p.get('engine', 'Claude'); ctok_v = agyrun.agy_context_tokens(p.get('sid')) if eng == 'Agy' else 0
    base_title, badge = roster.title(p), _pretty_badge(doc, p, ctok=ctok_v); gap = max(1, card_w - render.dw(base_title) - render.dw(badge))
    title = render.clip(base_title, max(8, card_w - render.dw(badge) - 2)) + ' ' * gap + '\x1b[22m' + render.fg('accent' if eng == 'Agy' else 'lead') + render.clip(badge, max(6, card_w - 10))
    cat, now_txt = status.of(p, snap, rep); arrow = render.fg('off') + ' ───▸ ' + render.RST; st_agy = agyrun.cached_state(p['id']); hp = agyrun.handover_progress(p['id'], st=st_agy) if eng == 'Agy' else None
    s_cur = (snap['by_sid'].get(p.get('sid')) if p.get('sid') else None) if eng != 'Agy' else None; busy = agyrun.is_busy(p['id']) if eng == 'Agy' else bool(s_cur and s_cur.get('busy'))
    holder = (st_agy.get('holder') if busy else '') if eng == 'Agy' else ('open' if (s_cur and s_cur.get('alive') and s_cur.get('kind') != 'background') else ('run' if busy else ''))
    need_act = bool(busy or hp or not rep); act = (agyrun.agy_activity(p['id'], p.get('sid'), busy=busy) if eng == 'Agy' else (status.claude_activity(p.get('sid')) or {})) if need_act else {}
    t_start = (agyrun._valid_ts(st_agy.get('started_at')) or 0.0) if eng == 'Agy' else paths.try_or(lambda: float(act.get('started') or 0), 0.0, (TypeError, ValueError))
    dur = _fmt_dur(t_start) if (busy or holder == 'open') else ''
    want_eng = paths.try_or(lambda: roster.target_engine(doc, p), eng, roster.LOAD_ERRORS); stage_rows, h_col = [], 'accent'
    if align_err or (want_eng != eng and not _hold_claude(s_cur)):
        h_col = 'hot' if align_err else 'wait'; why = align_err or st_agy.get('align_skip') or ('按回车自动切到 %s' % want_eng); stage_rows = [render.BOLD + render.fg(h_col) + '● 引擎切换待处理：' + str(why) + render.RST,
                      arrow.join([_node('当前 ' + eng, 'done'), _node('目标 ' + want_eng, 'err' if align_err else 'active', h_col)])]
    elif hp:
        step, total, h_lbl, h_sec = hp; h_dur = ('%dm%02ds' % (h_sec // 60, h_sec % 60)) if h_sec >= 60 else ('%ds' % h_sec); names = ('1. 读旧账写清单', '2. Grok交叉对账', '3. 补漏就绪')
        track = arrow.join(_node(nm, 'done' if idx < step else ('active' if idx == step else 'todo'), 'accent') for idx, nm in enumerate(names, 1))
        stage_rows = [render.BOLD + render.fg('accent') + ('● 换引擎交接中 · 第 %d/%d 步：%s（已 %s）' % (step, total, h_lbl, h_dur)) + render.RST, track]
    elif cat == 'busy' or holder == 'open':
        h_col = 'busy'
        if holder == 'open':
            where = '另一窗口已打开' if (eng != 'Agy' and argv is None) else ('交互对话已打开' + (' · ' + dur if dur else ''))
            stage_rows = [render.BOLD + render.fg('busy') + '● ' + where + render.RST, arrow.join([_node('接单就绪', 'done'), _node('人工交互对话中', 'active'), _node('退出回面板', 'todo')])]
            if eng != 'Agy' and argv is None: stage_rows.append('提示：到那个窗口空输入框按 ← 可转入后台，几秒后这里自动接管。')
        else:
            ph = now_txt.split('·', 1)[1].split()[0] if '·' in now_txt else '执行中'; is_read = ph in ('读代码', '查资料')
            stage_rows = [render.BOLD + render.fg('busy') + ('● 正常干活中（%s%s）' % (ph, ' · 已运行 ' + dur if dur else '')) + render.RST, arrow.join([_node('接单就绪', 'done'), _node('读码摸底', 'active' if is_read else 'done'),
                                      _node(ph if not is_read else '执行改码', 'todo' if is_read else 'active'), _node('写汇报交账', 'todo')])]
    elif cat == 'wait': h_col = 'wait'; stage_rows = [render.BOLD + render.fg('wait') + ('● 已交账 · %s' % now_txt) + render.RST,
                      arrow.join([_node('接单就绪', 'done'), _node('执行完成', 'done'), _node('已交汇报（%s）' % now_txt, 'active', 'wait')])]
    elif cat in ('hot', 'quota'): h_col = 'hot'; detail = str(st_agy.get('last_error') or now_txt); stage_rows = [render.BOLD + render.fg('hot') + ('● 需关注 · %s' % now_txt) + render.RST,
                      arrow.join([_node('接单', 'done'), _node('中断停手（%s）' % detail[:36], 'err')])]
    elif cat in ('off', 'none'): h_col = 'dim'; stage_rows = [render.fg('dim') + ('● 会话未开启（%s）' % now_txt) + render.RST, arrow.join([_node('尚未运行', 'todo'), _node('按回车在后台自动唤醒/新建会话并接入', 'todo')])]
    else: h_col = 'report' if cat == 'report' else 'dim'; stage_rows = [render.BOLD + render.fg('busy' if cat == 'report' else 'dim') + ('● 原地待命中（%s）' % now_txt) + render.RST,
                      arrow.join([_node('接单就绪', 'done'), _node('执行完成', 'done'), _node('待命中（随时可进对话）', 'active', 'accent')])]
    max_lines = max(5, rows - 5)
    extra_st = [render.fg('wait') + ('! 上下文已达 %dk（后台满 %dk 自动压缩；交互对话内可敲 /compact 省额度）' % (ctok_v // 1000, agyrun.AUTO_COMPACT_TOKENS // 1000)) + render.RST] if ctok_v >= 250000 else []
    out = _card('当前阶段', stage_rows + extra_st, card_w, hcol=h_col, max_rows=max(1, max_lines - 4)); act_rows = []
    if act.get('sender'): act_rows.append('派单：' + act['sender'])
    if act.get('task'): act_rows.append('目标：' + act['task'])
    if act.get('steps'):
        if act_rows: act_rows.append('')
        act_rows.extend(act['steps'][-4:])
    rem_act = max_lines - len(out) - 5
    if act_rows and (busy or hp or not rep) and rem_act >= 1: out += [''] + _card('本轮任务 & 实时动作' if (busy or hp) else '最近会话动作', act_rows, card_w, hcol='busy' if busy else 'dim', max_rows=rem_act)
    rem_rep = max_lines - len(out) - 5
    if rep and rem_rep >= 1:
        r_stamp = time.strftime('%m-%d %H:%M', time.localtime(rep['mtime'])); r_st = rep.get('state') or '汇报'; r_head = '上一次交账（%s · %s）' % (r_stamp, r_st) if (busy or hp) else '最新汇报摘要（%s · %s）' % (r_stamp, r_st)
        r_col = _REPORT_STATE_COLORS.get(rep.get('state'), 'dim'); cap_rows = min(6, rem_rep) if (busy or hp) else rem_rep; r_body = []
        for raw in (rep.get('body') or '').splitlines():
            t, style = _md_lite(_clean_md_links(raw))
            if not t or not t.strip(): continue
            s_t = t.strip().lstrip('>').strip()
            if not s_t or s_t in ('结论', '证据', '关键结果'): continue
            r_body.append(('• ' + s_t if (style != 'head' and not s_t.startswith(('•', '-', '1.', '2.', '3.', '4.'))) else s_t))
        if not r_body: r_body = [r_st]
        out += [''] + _card(r_head, r_body, card_w, hcol=r_col if r_col != 'dim' else 'accent', max_rows=cap_rows)
    enter_lbl = ('看交接进度' if hp else '实时盯梢' if (eng == 'Agy' and busy)
                 else '进入对话' if (eng == 'Agy' and argv) else '接入对话(Ctrl+Z退)' if (eng != 'Agy' and argv) else '唤醒并接入' if up else '暂不可接入')
    k_pill = lambda k, desc: '%s[ %s ]%s %s' % (render.BOLD + render.fg('accent'), k, render.RST, render.fg('dim') + desc + render.RST)
    foot = ' ' + k_pill('⏎ 回车', enter_lbl) + '  ' + k_pill('z', '总裁办') + '  ' + k_pill('d', '驾驶舱') + '  ' + k_pill('/', '秒跳') + '  ' + k_pill('T', '切引擎')
    if render.dw(render.plain(foot)) > max(16, cols - 2): foot, _ = _ansi_clip(foot, max(16, cols - 2))
    out = out[:max(1, max_lines - 2)] + ['', foot]; return title, out, argv, up, p.get('sid')
def _one_line_summary(p: dict, cat: str, rep) -> str:
    eng = p.get('engine', 'Claude')
    if cat == 'busy':
        act = agyrun.agy_activity(p['id'], p.get('sid'), busy=True) if eng == 'Agy' else (status.claude_activity(p.get('sid')) or {})
        s = act.get('steps')[-1] if act.get('steps') else act.get('task') or ''
        if s: return re.sub(r'^\d{2}:\d{2}\s+[▸✓•]\s*', '', s).strip()
    if rep and rep.get('body'):
        for raw in rep['body'].splitlines():
            t, style = _md_lite(_clean_md_links(raw))
            s = (t or '').strip().lstrip('>•-').strip()
            if s and style != 'head' and s not in ('结论', '证据', '关键结果'): return s
    return ''
def cockpit_cards(size=None) -> tuple:
    cols, rows = (100, 40) if size is None else size; card_w = max(14, min(cols - 4, 96)); max_lines = max(6, rows - 5)
    doc, snap = roster.fast_load(), status.snapshot(status.CACHE_TTL, readonly=True)
    people = [p for p in roster.people(doc) if p.get('role') != 'helper']
    open_dec = {}
    for it in decide.local_items():
        if it.get('state') == 'open': open_dec.setdefault(it.get('pid'), []).append(it)
    reps, sts, n_busy, n_wait, n_hot = {}, {}, 0, 0, 0
    for p in people:
        rep = posts.latest_report(p['id'], with_body=True); reps[p['id']] = rep
        c, t = status.of(p, snap, rep); sts[p['id']] = (c, t)
        if c == 'busy': n_busy += 1
        elif c == 'wait' or open_dec.get(p['id']): n_wait += 1
        elif c in ('hot', 'quota'): n_hot += 1
    base_t = '总裁驾驶舱 · 按部门总览'
    badge = '在忙 %d · 等你 %d%s · 共 %d 人' % (n_busy, n_wait, (' · 异常 %d' % n_hot if n_hot else ''), len(people))
    gap = max(1, card_w - render.dw(base_t) - render.dw(badge))
    title = render.clip(base_t, max(8, card_w - render.dw(badge) - 2)) + ' ' * gap + '\x1b[22m' + render.fg('hot' if n_hot else ('wait' if n_wait else 'busy')) + render.clip(badge, max(6, card_w - 10))
    wait_rows = []
    for p in people:
        c, t = sts[p['id']]; decs = open_dec.get(p['id'], [])
        if decs:
            for d in decs[:3]:
                rec = (' · 推荐 ' + d['recommend']) if d.get('recommend') else ''
                wait_rows.append('%s• [%s]%s %s%s' % (render.fg('wait'), roster.title(p), render.RST, d.get('title') or d['id'], rec))
        elif c == 'wait' and p.get('role') in ('console', 'leader'):
            sm = _one_line_summary(p, c, reps.get(p['id']))
            wait_rows.append('%s• [%s · %s]%s %s' % (render.fg('wait'), roster.title(p), t, render.RST, sm or '等你回话（按 / 搜名字可直达）'))
        elif c in ('hot', 'quota'):
            wait_rows.append('%s✖ [%s · %s]%s %s' % (render.fg('hot'), roster.title(p), t, render.RST, _one_line_summary(p, c, reps.get(p['id'])) or '需要处理'))
    outside_n = status.outside_waiting(snap, doc)
    if outside_n: wait_rows.append('%s• [花名册外]%s 还有 %d 个会话在等你（按 a 可看原生 Claude 列表）' % (render.fg('dim'), render.RST, outside_n))
    failed = mail.failed_notice()
    if failed: wait_rows.append(render.fg('hot') + '✖ ' + failed + render.RST)
    out = []
    if wait_rows:
        out += _card('需你拍板 / 异常关注（拍板页 %s）' % paths.paiban_url().replace('https://', ''), wait_rows, card_w, hcol='hot' if n_hot else 'wait', max_rows=min(6, max(2, max_lines // 4)))
    groups = []
    con = [p for p in people if p.get('role') == 'console']
    if con: groups.append(('总裁办公室', con[0].get('engine', doc.get('engine', 'Agy')), con))
    by_d = {}
    for p in people:
        if p.get('role') != 'console': by_d.setdefault(p.get('dept') or '其他', []).append(p)
    dept_order = [d.get('name') for d in doc.get('depts', ()) if d.get('name') in by_d] + [k for k in by_d if k not in {d.get('name') for d in doc.get('depts', ())}]
    for dn in dept_order:
        members = by_d[dn]; d_eng = next((d.get('engine') for d in doc.get('depts', ()) if d.get('name') == dn and d.get('engine')), None) or members[0].get('engine', doc.get('engine', 'Agy'))
        groups.append((dn, d_eng, members))
    in_w = max(4, card_w - 5); dept_rows = []
    est_rows = sum(len(ms) + 1 for _, _, ms in groups) + max(0, len(groups) - 1)
    add_gap = (max_lines - len(out) - 6) >= est_rows
    for gi, (gname, geng, members) in enumerate(groups):
        if gi > 0 and add_gap: dept_rows.append('')
        g_busy = sum(1 for m in members if sts[m['id']][0] == 'busy'); g_wait = sum(1 for m in members if sts[m['id']][0] == 'wait')
        icon = '✦' if geng == 'Agy' else '✻'; tag = ' · '.join(([('%d在忙' % g_busy)] if g_busy else []) + ([('%d等回/验' % g_wait)] if g_wait else []) or ['待命'])
        dept_rows.append('%s▸ %s%s %s(%s %s · %s)%s' % (render.BOLD + render.fg('lead' if gname != '总裁办公室' else 'console'), gname, render.RST, render.fg('dim'), geng, icon, tag, render.RST))
        for m in members:
            c, t = sts[m['id']]; nm = '总控对话' if m.get('role') == 'console' else m.get('name', m['id'])
            col = 'busy' if c == 'busy' else ('wait' if c == 'wait' else ('hot' if c in ('hot', 'quota') else ('accent' if c == 'report' else 'dim')))
            dot = '●' if c in ('busy', 'wait') else ('✖' if c in ('hot', 'quota') else ('✓' if c == 'report' else '▹'))
            nm_w, st_w = min(17, max(8, in_w // 4)), min(19, max(10, in_w // 4))
            nm_p = render.pad('  ' + render.clip(nm, nm_w - 3), nm_w); st_p = render.pad(render.clip(dot + ' ' + t, st_w - 1), st_w)
            sm = _one_line_summary(m, c, reps.get(m['id'])); rest_w = max(0, in_w - render.dw(nm_p) - render.dw(st_p) - 2)
            sm_s = ('  ' + render.fg('dim') + render.clip(sm, rest_w) + render.RST) if (sm and rest_w >= 8) else ''
            dept_rows.append('%s%s%s%s%s%s' % (render.fg('text' if c in ('busy', 'wait') else 'dim'), nm_p, render.RST, render.fg(col), st_p, render.RST + sm_s))
    rem_dept = max_lines - len(out) - (3 if out else 2) - 2
    if out: out.append('')
    out += _card('各部门实时总览（按部门分类 · 左栏点名字或按 / 秒跳）', dept_rows, card_w, hcol='accent', max_rows=max(3, rem_dept))
    rem_feed = max_lines - len(out) - 5
    if rem_feed >= 2:
        feed = posts.recent_feed(people, limit=min(4, rem_feed))
        if feed:
            f_rows = ['%s%s%s  [%s] %s%s' % (render.fg('dim'), time.strftime('%H:%M', time.localtime(mt)), render.RST, roster.title(fp), fst, (' — ' + fsum if fsum else '')) for mt, fp, fst, fsum in feed]
            out += [''] + _card('最近交账动态', f_rows, card_w, hcol='busy', max_rows=rem_feed)
    k_pill = lambda k, desc: '%s[ %s ]%s %s' % (render.BOLD + render.fg('accent'), k, render.RST, render.fg('dim') + desc + render.RST)
    foot = ' ' + k_pill('⏎ 回车 / z', '回总裁办公室对话') + '  ' + k_pill('/', '按名秒跳') + '  ' + k_pill('T', '切引擎') + '  ' + k_pill('a', '原生Claude列表')
    if render.dw(render.plain(foot)) > max(16, cols - 2): foot, _ = _ansi_clip(foot, max(16, cols - 2))
    out = out[:max(1, max_lines - 2)] + ['', foot]; return title, out, None, False, None
def _screen(pid, fresh=False, size=None, visual=False):
    if pid == '_outside':
        if visual: return cockpit_cards(size)
        lines, argv, up = plan_outside(size); return '总裁驾驶舱 · 等你的事', lines, argv, up, None
    try: doc = roster.load() if fresh else roster.fast_load(); p = roster.by_id(doc, pid); pure_agy = bool(p and p.get('role') != 'helper' and p.get('engine') == 'Agy' and roster.target_engine(doc, p) == 'Agy')
    except roster.RosterError: raise
    except roster.LOAD_ERRORS as e: raise roster.RosterError('花名册读不了：%s' % e) from e
    snap = dict(_EMPTY_SNAP) if pure_agy else status.snapshot(0 if fresh else status.CACHE_TTL, readonly=not fresh); align_err = None
    if not pure_agy:
        if fresh and p and p.get('role') != 'helper' and p.get('engine', 'Claude') == 'Claude' and snap.get('stale'): return ('状态未知：%s' % roster.title(p), ['现在查不到 Claude 会话状态，没有接进、恢复或新开。请稍后再试。'], None, False, None)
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
            if visual and p.get('role') != 'helper': return visual_cards(doc, p, snap, rep, [], None, False, align_err, size)
            head = ['该岗位目标引擎已切到 Agy（当前尚未完成对齐）。', '', '暂无法切到 Agy：%s' % align_err]; return roster.title(p), head + _report_lines(rep, size, ((100, 40) if size is None else size)[1] - 7 - len(head)), None, False, p.get('sid')
    use_vis = bool(visual and p.get('role') != 'helper'); lines, argv, up = plan(p, snap, rep, size=size, doc=doc, with_report=not use_vis)
    if align_err:
        if align_err not in '\n'.join(lines): lines = [lines[0], '暂无法完成引擎对齐：%s' % align_err] + lines[1:]
        if roster.target_engine(doc, p) == 'Claude' and p.get('engine') == 'Agy' and not agyrun.is_busy(pid): argv = None
    if use_vis: return visual_cards(doc, p, snap, rep, lines, argv, up, align_err, size)
    return roster.title(p), lines, argv, up, p.get('sid')
_ORIG_SCREEN = _screen
def _call_screen(pid, fresh=False, size=None): return _screen(pid, fresh=fresh, size=size, visual=True) if _screen is _ORIG_SCREEN else _screen(pid, fresh=fresh, size=size)
def _pty_closed(stdin) -> bool:
    if not isinstance(stdin, io.TextIOBase): return False
    try:
        fd = stdin.fileno()
        if hasattr(select, 'kqueue'):
            kq = select.kqueue()
            try: ev = kq.control([select.kevent(fd, select.KQ_FILTER_READ, select.KQ_EV_ADD | select.KQ_EV_ONESHOT)], 1, 0); return bool(ev and (ev[0].flags & select.KQ_EV_EOF))
            finally: kq.close()
        p = select.poll(); p.register(fd, select.POLLHUP); return any(ev & select.POLLHUP for _, ev in p.poll(0))
    except (OSError, ValueError): return True
def run(pid):
    from . import layout, takeover; signal.signal(signal.SIGINT, signal.SIG_IGN); signal.signal(signal.SIGHUP, lambda *_: sys.exit(0)); signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    os.environ['COMPANY_PANE_PID'] = pid; boot_mt = paths.code_mtime(force=True); shown, note, fresh_screen, confirm_t, key_q = None, [], None, None, []
    tty0 = paths.try_or(lambda: termios.tcgetattr(sys.stdin.fileno()), None, (termios.error, OSError, ValueError, AttributeError)) if isinstance(sys.stdin, io.TextIOBase) else None
    def set_cbreak():
        if tty0 is not None and sys.stdin.isatty(): paths.silent(lambda: tty.setcbreak(sys.stdin.fileno(), termios.TCSANOW), (termios.error, OSError, ValueError))
    def reset_tty():
        if tty0 is not None:
            try: termios.tcsetattr(sys.stdin.fileno(), termios.TCSANOW, tty0); sys.stdout.write(TTY_RESET); sys.stdout.flush()
            except (termios.error, OSError, ValueError): pass
    try:
        while True:
            set_cbreak()
            if confirm_t and time.time() > confirm_t[1]: confirm_t, note, shown = None, [], None
            size = paths.try_or(lambda: tuple(os.get_terminal_size(sys.stdout.fileno())), (100, 40), (OSError, ValueError))
            if fresh_screen is not None: title, lines, fresh_screen = fresh_screen[0], fresh_screen[1], None
            else:
                try: title, lines = _call_screen(pid, size=size)[:2]
                except roster.RosterError as e: title, lines = '花名册读不了，先等它改好', [str(e)]
                except roster.LOAD_ERRORS as e: title, lines = '读不了状态或汇报，稍后会自己重试', [str(e)]
            text = '\x1b[2J\x1b[H\n  \x1b[1m%s\x1b[0m\n\n%s\n\n  ' % (title, '\n'.join('  ' + x for x in lines + note))
            if text != shown: shown = text; sys.stdout.write(text); sys.stdout.flush()
            if not key_q:
                if not select.select([sys.stdin], [], [], 4)[0]:
                    if confirm_t and time.time() > confirm_t[1]: confirm_t, note, shown = None, [], None; continue
                    if 'unittest' not in sys.modules and not note and not confirm_t and paths.code_updated(boot_mt):
                        sc_bin = str(paths.repo() / 'bin' / 'superclaude')
                        if os.path.isfile(sys.executable) and os.path.isfile(sc_bin):
                            reset_tty()
                            try: os.execv(sys.executable, [sys.executable, sc_bin, 'pane', pid])
                            except OSError: boot_mt, shown = paths.code_mtime(force=True), None
                        else: boot_mt = paths.code_mtime(force=True)
                    continue
                if tty0 is not None and sys.stdin.isatty():
                    raw = paths.try_or(lambda: os.read(sys.stdin.fileno(), 64), b'', (OSError, ValueError))
                    key_s = '' if (not raw or raw == b'\x04') else ('\x1b' if raw.startswith(b'\x1b') else raw.decode('utf-8', 'ignore').replace('\r\n', '\n').replace('\r', '\n'))
                else:
                    line_s = sys.stdin.readline(); key_s = ('\n' if ('\r' in line_s or '\n' in line_s) else line_s) if line_s else ''
                if not key_s:
                    if not sys.stdin.isatty() or _pty_closed(sys.stdin): return
                    time.sleep(0.2); continue
                key_q.extend(list(key_s))
            ch = key_q.pop(0)
            if ch in ('t', 'T'):
                if confirm_t and time.time() <= confirm_t[1]:
                    tgt, confirm_t = confirm_t[0], None; lbl = 'Agy' if tgt == 'agy' else 'Claude'; res = paths.try_or(lambda: takeover.start_async(tgt), 'err', Exception)
                    note, shown = ['', ('正在后台全员切换到 %s…（留意左侧底部提示）' % lbl) if res == 'started' else '上一次接替还在运行中或暂无法启动'], None; continue
                doc_t = paths.try_or(roster.fast_load, None, roster.LOAD_ERRORS)
                if not isinstance(doc_t, dict): note, shown = ['', '花名册读不了，先不切引擎'], None; continue
                tgt = 'claude' if doc_t.get('engine') == 'Agy' else 'agy'; lbl = 'Agy' if tgt == 'agy' else 'Claude'
                confirm_t = (tgt, time.time() + 5.0); note, shown = ['', render.BOLD + render.fg('wait') + ('⚡ 再按一次 T 确认全员切换到 %s（5 秒内有效，其它键取消）' % lbl) + render.RST], None; continue
            if confirm_t:
                confirm_t, note, shown = None, [], None
                if ch not in ('\r', '\n', 'd', 'D', 'z', 'Z', '/'): continue
            if ch in ('z', 'Z') or (pid == layout.OUTSIDE and ch in ('\r', '\n') and _screen is _ORIG_SCREEN): paths.silent(lambda: layout.goto(layout.HOME), ext.ExtError); continue
            if pid == layout.OUTSIDE and ch in ('a', 'A'):
                shown, note = None, []; key_q.clear(); reset_tty(); c_rc, _ = _attach(pid, ext.argv_sessions(), None); reset_tty()
                if c_rc == 127: note = ['', '启动失败：命令起不来（claude）。']
                continue
            if ch in ('d', 'D'): paths.silent(lambda: layout.goto(layout.OUTSIDE), ext.ExtError); continue
            if ch == '/': paths.silent(lambda: paths.touch_stamp(paths.cache_dir() / ('jump-trigger-%s' % pid), time.time())); paths.silent(lambda: ext.zj('move-focus', 'left'), ext.ExtError); continue
            if ch not in ('\r', '\n'): continue
            shown, note = None, []; key_q.clear(); reset_tty(); sys.stdout.write('\n  正在进入会话……'); sys.stdout.flush()
            try: title, lines, argv, up, sid = _call_screen(pid, fresh=True, size=size)
            except roster.LOAD_ERRORS: continue
            if up:
                sys.stdout.write('\n  正在后台起会话，几秒后接进来……'); sys.stdout.flush()
                try: argv, sid = ext.argv_attach(call.open_bg(pid)), _READ
                except call._SwitchedToAgy as e:
                    try: title, lines, argv, up, sid = _call_screen(pid, fresh=True, size=size)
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
                try: _, _, argv, up, sid = _call_screen(pid, fresh=True, size=size)
                except roster.LOAD_ERRORS: argv, up = None, False
                if not argv or not _is_claude_attach(argv):
                    if up: note = ['', '岗位换给了新会话，等它起来后按回车接进来']
                    break
    finally: reset_tty()
