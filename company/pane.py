"""右边的对话位：没接入会话时显示一屏说明，按回车把对应会话接进来或开起来，退出后回到说明屏。"""
import io
import os
import re
import select
import signal
import sys
import termios
import time

from . import agy, agyrun, assist, call, decide, ext, mail, moved, paths, posts, render, roster, status


def _agy_cmd():
    try:
        exe = agy.binary()
    except agy.AgyError:
        exe = os.path.abspath(os.environ.get('COMPANY_AGY') or os.path.expanduser('~/.local/bin/agy'))
    return [exe, '--mode', 'auto', '--remote-control', '--settings', agy.ALLOW_OUTSIDE]


class _EngineCmd(dict):
    def __getitem__(self, key):
        return _agy_cmd() if key == 'Agy' else super().__getitem__(key)

    def get(self, key, default=None):
        return _agy_cmd() if key == 'Agy' else super().get(key, default)

    def values(self):
        return [self[k] for k in self]


ENGINE_CMD = _EngineCmd({'Grok': ['grok'], 'Agy': []})   # DeepSeek 没有对话界面，只在后台被叫
_TABLE_ONLY = frozenset('|-: \t─━│┃┼├┤┬┴╋┌┐└┘')
_REPORT_STATE_COLORS = {'做完了': 'busy', '等回答': 'wait', '等验收': 'wait', '卡住了': 'hot', None: 'dim'}


def _md_lite(line):
    line = line.expandtabs(4)
    stripped = line.strip()
    if stripped and all(ch in _TABLE_ONLY for ch in stripped):
        return None, None
    if stripped.startswith('|'):
        line = ' · '.join(cell.strip() for cell in stripped.split('|') if cell.strip())
    style = None
    heading = re.match(r'^#{1,6}\s+', line)
    if heading:
        line, style = line[heading.end():], 'head'
    line = line.replace('**', '').replace('`', '')
    line = re.sub(r'^(\s*)[-*]\s+', r'\1• ', line)
    return line, style


def _fold(text, width):
    """按显示宽度折行：不在行首放标点，不把短英文词拦腰切开，列表项的续行缩进对齐。"""
    text = render.plain(text)
    bullet = re.match(r'^(\s*)• ', text)
    continuation = render.clip(bullet.group(1) + '  ' if bullet else '', width - 2)
    no_start = frozenset('，。、；：？！）」』》】〉,.;:?!)]}…')

    def ascii_run(ch):
        return ch.isascii() and not ch.isspace()

    def splits_short_word(pos):
        if not (0 < pos < len(text) and ascii_run(text[pos - 1]) and ascii_run(text[pos])):
            return False
        start, stop = pos - 1, pos
        while start and ascii_run(text[start - 1]):
            start -= 1
        while stop < len(text) and ascii_run(text[stop]):
            stop += 1
        return stop - start <= min(20, width - render.dw(continuation))

    def starts_bad(pos):
        while pos < len(text) and text[pos] == ' ':
            pos += 1
        return pos < len(text) and text[pos] in no_start

    out = []
    while text or not out:
        prefix = continuation if out else ''
        room = width - render.dw(prefix)
        end, used = 0, 0
        while end < len(text) and used + render.cw(text[end]) <= room:
            used += render.cw(text[end])
            end += 1
        if text and end == 0:
            end = 1
        if end < len(text):
            hard_end = end
            for keep_word in (True, False):
                while end and (starts_bad(end) or keep_word and splits_short_word(end)):
                    end -= 1
                if end:
                    break
                end = hard_end
            end = end or hard_end
        out.append(prefix + text[:end])
        text = text[end:].lstrip(' ')
    return out


def _report_lines(report, size=None, budget=None):
    if not report:
        return []
    columns, rows = (100, 40) if size is None else size
    budget = max(4, rows - 7 if budget is None else budget)
    width = max(10, columns - 2 - 4)
    raw_body = [report.get('state') or '（汇报第一行格式不对）'] + report.get('body', '').split('\n')

    def fold(text):
        return _fold(text, width)

    cleaned = []
    for raw in raw_body[1:]:
        text, style = _md_lite(raw)
        if text is None:
            continue
        if not text.strip():
            text, style = '', None
            if not cleaned or not cleaned[-1][0]:
                continue
        cleaned.append((text, style))

    content = ['    ' + render.fg(_REPORT_STATE_COLORS.get(report.get('state'), 'dim')) + x + '\x1b[0m'
               for x in fold(raw_body[0])]
    for text, style in cleaned:
        for part in fold(text):
            if style == 'head':
                part = '\x1b[1m' + part + '\x1b[22m'
            content.append('    ' + part)
    out = ['', '最近一次汇报（%s）：' % time.strftime('%m-%d %H:%M', time.localtime(report['mtime']))]
    room = budget - len(out)
    if len(content) > room:
        content = content[:room - 1] + ['    ……（共 %d 行）' % len(raw_body)]
    return out + content


def _hold_claude(s_cur):
    return bool(s_cur and (
        s_cur.get('busy')
        or s_cur.get('status') == 'waiting'
        or (s_cur.get('state') == 'working' and s_cur.get('alive'))
        or (s_cur.get('alive') and s_cur.get('kind') != 'background')
    ))


def plan(person, snap, report, size=None, doc=None):
    """返回 (说明几行, 按回车运行的命令或 None, up)。up 为真：按回车先 call.open_bg 在后台起会话，再 attach 它（此时命令是 None）。"""
    size = (100, 40) if size is None else size

    def finish(lines, argv, up):
        budget = size[1] - 7 - len(lines)
        return lines + _report_lines(report, size, budget), argv, up

    engine = person.get('engine', 'Claude')
    if person.get('role') == 'helper':
        cmd = ENGINE_CMD.get(engine)
        lines = ['这是外包 Agent：%s。' % engine, '']
        lines += (['按回车，在这里打开 %s 的界面，你可以直接用它。' % engine] if cmd else
                  ['它没有对话界面，只在后台被别的会话叫去干活。'])
        current = []
        for row in snap.get('assists', ()):
            if not isinstance(row, dict) or row.get('engine') != engine:
                continue
            try:
                minutes = int(max(0, time.time() - float(row['started'])) // 60)
                current.append('现在在帮：%s · %s（已 %d 分钟）' % (row['dept'], row['task'], minutes))
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
        if current:
            lines += [''] + current
        history = []
        labels = {'ok': '成', 'fail': '没成', 'timeout': '超时', 'empty': '结果太短'}
        for row in assist.recent(engine):
            try:
                stamp = time.strftime('%m-%d %H:%M', time.localtime(float(row['started'])))
                history.append('%s %s · %s（%d 分钟，%s）' % (
                    stamp, row['dept'], row['task'], int(float(row['seconds'])) // 60, labels[row['state']]))
            except (KeyError, TypeError, ValueError, OverflowError, OSError):
                continue
        if history:
            lines += ['', '最近帮过：'] + history
        return finish(lines, list(cmd) if cmd else None, False)
    if engine == 'Agy':
        st = agyrun.read_state(person['id'])
        hp = agyrun.handover_progress(person['id'], st=st)
        now_txt = status.of(person, snap, report)[1]
        if agyrun.is_busy(person['id']):
            tail = agyrun.read_turn_log_tail(person['id'], 12)
            enter_hint = ('按回车：查看实时交接进度（不会打断后台对账，Ctrl+C 随时返回），交接完自动打开 Agy 界面。'
                          if hp else '按回车：先看这一轮的实时日志，这一轮一结束自动打开 Agy 界面（退出 Agy 后自动回到这里）。')
            lines = ['这是一个 Agy 会话，正在后台跑一轮（%s）。' % now_txt, '', enter_hint]
            if tail:
                lines += ['', '最近进展：'] + ['  ' + x for x in tail]
        else:
            enter_hint = ('按回车：查看实时交接进度（不会打断后台对账，Ctrl+C 随时返回），交接完自动打开 Agy 界面。'
                          if hp else '按回车，直接打开它的 Agy 交互界面（带 --mode auto --remote-control，手机/网页 antigravity.google.com 同步可看）。')
            lines = ['这是一个 Agy 岗位会话，现在的状态：%s。' % now_txt, '', enter_hint]
            why = str(st.get('last_error') or '')
            if why.startswith(agyrun.SKIPPED_BACK):   # 任务栏只放得下短句，原因整句在这
                lines.insert(1, why)
        return finish(lines, ext.argv_agy_open(person['id'], wait=True), False)
    try:
        want_eng = roster.target_engine(roster.load() if doc is None else doc, person)
    except roster.LOAD_ERRORS:
        want_eng = engine
    sid = person.get('sid')
    s_cur = snap['by_sid'].get(sid) if sid else None
    if want_eng == 'Agy' and not _hold_claude(s_cur):
        lines = ['该岗位目标引擎已切到 Agy（当前尚未完成对齐）。', '',
                 '按回车，自动完成引擎对齐并打开它的 Agy 交互界面。']
        skip = agyrun.read_state(person['id']).get('align_skip')
        if skip:   # 和 Agy 那边「没切回 Claude」一样：任务栏只放短句，原因整句在这
            lines.insert(1, '没切到 Agy：%s' % skip)
        return finish(lines, ext.argv_agy_open(person['id'], wait=True), False)
    if not sid and person.get('session'):
        return finish(['上次已经派出这个会话，但还没查到会话 ID。',
                       '为避免重复，不会按名字乱接，也不会重新开；请让总裁办公室核对花名册。'], None, False)
    s = snap['by_sid'].get(sid) if sid else None
    now = status.of(person, snap, report)[1]
    # 登记在后台会话列表里的一律接：已停的 attach 会先把它叫醒再接（实测）；刚转到后台、一句话没说就停掉的
    # 还没有自己的对话记录，照样叫得回来（11-18 实测，和 call 用的 status.session_exists 一致）
    if s and s.get('kind') == 'background' and s.get('job'):
        return finish(['这是一个后台会话，现在的状态：%s。' % now, '', '按回车，把它接到这里看细节。',
                       '在对话里按 Ctrl+Z 可以回到这一屏，会话不会停。'], ext.argv_attach(s['job']), False)
    if s and s.get('alive'):
        # 按 ← 之后会话 ID 会变，任务栏靠原会话对话记录里的那一行自动认领（moved），这里重画时就成了上面「后台会话」那种
        lines = ['这个会话开在别的窗口里，现在的状态：%s。' % now, '', '想把它接进任务栏：',
                 '  1. 等它空闲，到那个窗口，在空的输入框按 ←（它会转到后台接着跑）',
                 '  2. 那个窗口会变成会话列表，可以关掉',
                 '  3. 几秒后这里会自动认出它，再按回车接进来']
        if s.get('busy'):
            lines += ['', '它现在在忙，建议等它空闲了再做，免得打断手里的活。']
        return finish(lines, None, False)
    # 下面两种都是先在后台起会话、再 attach：关掉任务栏，会话照样在后台
    if sid and status.has_transcript(sid):
        return finish(['这个会话现在没开。', '', '按回车，在后台把它叫起来（不发任何话，不花额度），再接到这里。'], None, True)
    # 没有会话，或者原来的会话对话记录不在了（叫不回来）：开一个新的
    name = roster.title(person).replace(' · ', '-')
    first = ('这个人原来的会话找不到对话记录了。' if sid else
             '这里是总裁办公室，你的决策对话。' if person.get('role') == 'console' else '这个人现在还没有会话。')
    return finish([first, '', '按回车，在后台开一个新会话「%s」，再接到这里。' % name], None, True)


ASK_MAX = 6          # 「等你的事」里一个人最多列几件
NOBODY = '现在没有人在等你。'


def _inbox(width=None):
    """[(类别, 一行字)…]，类别 who / ask / note / ''（空行）。见 inbox_lines。"""
    doc = roster.load()
    snap = status.snapshot(status.CACHE_TTL)
    open_decisions, filed = {}, {}
    for item in decide.local_items():
        filed.setdefault(item.get('pid'), set()).add((item.get('title') or '').strip())
        if item.get('state') == 'open':
            open_decisions.setdefault(item.get('pid'), []).append(item)
    open_count = sum(len(items) for items in open_decisions.values())
    headline = '拍板页 %s（%s）' % (paths.paiban_url(), '%d 件没回' % open_count if open_count else '没有等你定的')

    def fold(text, indent=''):
        return [indent + x for x in _fold(text, width - len(indent))] if width else [indent + text]

    rank = {'console': 0, 'leader': 1}
    blocks, staff = [], []
    for p in sorted(roster.people(doc), key=lambda p: rank.get(p.get('role'), 2)):   # sorted 稳定：同级保持任务栏上的顺序
        report = posts.latest_report(p['id'], with_body=False)
        cat, text = status.of(p, snap, report)
        decisions = open_decisions.get(p['id'], [])
        if cat != 'wait' and not decisions:
            continue
        if p.get('role') not in rank:
            staff.append('%s（%s）' % (roster.title(p), text))
            continue
        fresh = bool(report) and report.get('state') in ('等回答', '等验收')   # 汇报说的就是它现在在等的事
        if fresh:
            report = posts.latest_report(p['id'], with_body=True) or report
        when = time.strftime('（%m-%d %H:%M 的汇报）', time.localtime(report['mtime'])) if fresh else ''
        block = [('who', x) for x in fold('%s\u3000%s%s' % (roster.title(p), text, when))]
        decision_items = []
        for item in decisions:
            options = ' / '.join('%s %s' % (o.get('key', ''), o.get('label', '')) for o in item.get('options', []))
            line = '[%s] %s｜%s' % (item['id'], item.get('title', ''), options)   # 圆点由下面统一加
            decision_items.append(line + ('｜推荐 ' + item['recommend'] if item.get('recommend') else ''))
        # 旧汇报小节里已经搬上拍板页的事（按「要定什么」那一格认，回没回都算）不再列第二遍
        legacy = [a for a in posts.asks(report['body'])
                  if re.split('[｜|]', a)[0].strip() not in filed.get(p['id'], ())] if fresh else []
        items = decision_items + legacy
        if items:
            block += [('ask', x) for item in items[:ASK_MAX] for x in fold('• ' + item, '    ')]
            if len(items) > ASK_MAX:
                block.append(('note', '    ……还有 %d 件，点左边它那一行看全' % (len(items) - ASK_MAX)))
        elif fresh:   # 没按格式写小节：给汇报开头两行
            head = [t for t, style in map(_md_lite, report['body'].split('\n')) if t and t.strip() and style != 'head'][:2]
            head = [x if render.dw(x) <= 120 else render.clip(x, 119) + '…' for x in (t.strip() for t in head)]   # 全文点进去看，这里只要扫一眼
            block += [('ask', x) for line in head for x in fold(line, '    ')]
        else:
            block.append(('note', '    （没有新汇报，点左边它那一行看它在问什么）'))
        blocks.append(block)
    if staff:
        blocks.append([('note', x) for x in fold('员工里在等的（先归各自的 leader）：' + '、'.join(staff))])
    outside = status.outside_waiting(snap, doc)
    if outside:
        blocks.append([('note', x) for x in fold('任务栏以外还有 %d 个会话在等你（不在花名册上，这里不列名字）。' % outside)])
    failed = mail.failed_notice()
    if failed:
        blocks.append([('note', x) for x in fold(failed)])
    out = []
    for block in blocks:
        out += ([('', '')] if out else []) + block
    return [('note', x) for x in fold(headline)] + (out or [('note', NOBODY)])


def inbox_lines(width=None) -> list:
    """「等你的事」清单（不带颜色）：拍板页待办在前，花名册上在等老板的人各列本机事项和旧汇报小节；
    总裁办公室和 leader 排前面，员工只列名字，任务栏以外的只报个数。只读，不记状态；width 给了就按它折行。"""
    try:
        return [text for _, text in _inbox(width)]
    except (RecursionError,) + roster.LOAD_ERRORS as e:
        raw = str(e) if isinstance(e, roster.RosterError) else ('清单读不了：%s' % e)
        return [' '.join(raw.splitlines())]


def plan_outside(size=None):
    columns, rows = (100, 40) if size is None else size
    try:
        got = _inbox(max(10, columns - 4))
    except roster.LOAD_ERRORS as e:
        got = [('note', '花名册读不了：%s' % e)]
    lines = ['\x1b[1m' + text + '\x1b[22m' if kind == 'who' else text for kind, text in got]
    tail = ['', '按回车，在这里看全部会话（claude agents）。']
    if any(kind == 'who' for kind, _ in got):
        tail.insert(1, '想回哪一件：点左边那个人，在他的对话里直接说。')
    room = max(1, rows - 7 - len(tail))
    if len(lines) > room:
        lines = lines[:room - 1] + ['……没显示完：窗口拉高一点，或者问总裁办公室「谁在等我」']
    return lines + tail, ext.argv_sessions(), False


WATCH_EVERY = 2    # 秒：attach 期间多久看一次花名册
KILL_AFTER = 5     # 秒：SIGTERM 后多久还没退就 SIGKILL


def _run_child(argv, watch=None):
    """占满这个窗格运行命令，退出后返回 (退出码, 是否因 watch 结束)（127 = 命令没起来）。命令行一律来自 ext.argv_* 或 ENGINE_CMD。
    watch 是无参函数，子进程活着时每 WATCH_EVERY 秒调一次，真 = 该换了：只给自己 fork 的这个 pid 发 SIGTERM，
    KILL_AFTER 秒不退再 SIGKILL（后台会话不受影响）；watch 抛 roster.LOAD_ERRORS 当假。"""
    pid = os.fork()
    if pid == 0:
        try:
            signal.signal(signal.SIGINT, signal.SIG_DFL)   # 对话位自己不理 Ctrl+C（run 里设的），起的命令要照常收到
            os.chdir(os.path.expanduser('~'))
            os.environ['CLAUDE_CODE_DISABLE_TERMINAL_TITLE'] = '1'   # 不让 claude 改窗格标题（窗口标题要保持只有 SuperCompany）
            os.execvp(argv[0], argv)
        except OSError:
            pass
        os._exit(127)
    by_watch, term_at, next_watch = False, None, time.monotonic() + WATCH_EVERY
    while True:
        try:
            done, st = os.waitpid(pid, os.WNOHANG if watch else 0)
        except InterruptedError:
            continue
        if done:
            return st >> 8, by_watch
        now = time.monotonic()   # 只有 watch 不为空才会走到这里
        if term_at is None and now >= next_watch:
            next_watch = now + WATCH_EVERY
            try:
                hit = watch()
            except roster.LOAD_ERRORS:
                hit = False
            if hit:
                by_watch, term_at = True, now
                os.kill(pid, signal.SIGTERM)
        elif term_at is not None and now - term_at >= KILL_AFTER:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            term_at = now + 3600   # 只补一刀
        time.sleep(0.05)


def _sid_watch(pid, sid0):
    """watch 函数：人不在 / 收工 / sid 变了 = 真。sid0 为 None（刚开的会话 sid 还没登记）时，第一个非空 sid 当起点。"""
    seen = [sid0]

    def watch():
        p = roster.by_id(roster.load(), pid)
        if not p:
            return True
        sid = p.get('sid')
        if seen[0] is None:
            seen[0] = sid
            return False
        return sid != seen[0]
    return watch


def _is_claude_attach(argv):
    return len(argv) == 3 and argv == ext.argv_attach(argv[2])


_READ = object()   # _attach 没拿到「决定接谁时用的 sid」：自己现读
TTY_RESET = '\x1b[?1049l\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?2004l\x1b[?25h'   # 退备用屏、鼠标上报、括号粘贴，显示光标


def _attach(pid, argv, sid0=_READ):
    """运行 argv；是 Claude attach 就盯着花名册，换班时返回 True。sid0 是 _screen 算 argv 时用的 sid（没给就现读）。"""
    if not _is_claude_attach(argv):
        return _run_child(argv)
    if sid0 is _READ:
        try:
            sid0 = roster.by_id(roster.load(), pid).get('sid')
        except (AttributeError,) + tuple(roster.LOAD_ERRORS):
            sid0 = None
    return _run_child(argv, _sid_watch(pid, sid0))


_EMPTY_SNAP = {'by_sid': {}, 'all': [], 'assists': [], 'helpers': [], 'stale': False}


def _screen(pid, fresh=False, size=None):
    """(标题, 说明行, 命令, up, sid)，up 见 plan，sid 是算命令时用的会话 ID；pid 不在花名册时命令为 None。
    平时重画用 4 秒的状态缓存（十几个对话位各自每 4 秒重画）；fresh 是按回车那一下，现查。
    当前与目标引擎都是 Agy 的正式岗位完全不用 Claude 快照，直接跳过 claude agents 与 moved.adopt。"""
    if pid == '_outside':
        lines, argv, up = plan_outside(size)
        return '等你的事', lines, argv, up, None
    try:   # 花名册这一步出的任何错都算花名册的；读状态、汇报出的错另说
        doc = roster.load()
        p = roster.by_id(doc, pid)
        pure_agy = bool(p and p.get('role') != 'helper'
                        and p.get('engine') == 'Agy' and roster.target_engine(doc, p) == 'Agy')
    except roster.RosterError:
        raise
    except roster.LOAD_ERRORS as e:
        raise roster.RosterError('花名册读不了：%s' % e) from e
    snap = dict(_EMPTY_SNAP) if pure_agy else status.snapshot(0 if fresh else status.CACHE_TTL)
    align_err = None
    if not pure_agy:
        if fresh and p and p.get('role') != 'helper' and p.get('engine', 'Claude') == 'Claude' and snap.get('stale'):
            return ('状态未知：%s' % roster.title(p),
                    ['现在查不到 Claude 会话状态，没有接进、恢复或新开。请稍后再试。'], None, False, None)
        if fresh:
            did_align = False
            try:
                moved.adopt(doc, snap)
                doc = roster.load()
                p = roster.by_id(doc, pid)
                if p and p.get('role') != 'helper' and roster.target_engine(doc, p) != p.get('engine', 'Claude'):
                    did_align = True
                    res, detail = agyrun.align_person(pid, wait_grace=True)
                    if res in ('skip', 'fail'):
                        align_err = detail
            except roster.RosterError:
                raise
            except roster.LOAD_ERRORS as e:
                raise roster.RosterError('花名册读不了：%s' % e) from e
            if did_align:
                snap = status.snapshot(0)
                try:
                    doc = roster.load()
                    p = roster.by_id(doc, pid)
                except roster.RosterError:
                    raise
                except roster.LOAD_ERRORS as e:
                    raise roster.RosterError('花名册读不了：%s' % e) from e
    if not p:
        return '（已移除）', ['这个人已经不在花名册上了。'], None, False, None
    rep = posts.latest_report(pid)
    if align_err and roster.target_engine(doc, p) == 'Agy' and p.get('engine', 'Claude') != 'Agy':
        s_cur = snap['by_sid'].get(p.get('sid')) if p.get('sid') else None
        if not _hold_claude(s_cur):
            head = ['该岗位目标引擎已切到 Agy（当前尚未完成对齐）。', '', '暂无法切到 Agy：%s' % align_err]
            budget = ((100, 40) if size is None else size)[1] - 7 - len(head)
            return roster.title(p), head + _report_lines(rep, size, budget), None, False, p.get('sid')
    lines, argv, up = plan(p, snap, rep, size=size, doc=doc)
    if align_err:
        if align_err not in '\n'.join(lines):
            lines = [lines[0], '暂无法完成引擎对齐：%s' % align_err] + lines[1:]
        if roster.target_engine(doc, p) == 'Claude' and p.get('engine') == 'Agy' and not agyrun.is_busy(pid):
            argv = None
    return roster.title(p), lines, argv, up, p.get('sid')


def _pty_closed(stdin) -> bool:
    if not isinstance(stdin, io.TextIOBase):
        return False
    try:
        fd = stdin.fileno()
        if hasattr(select, 'kqueue'):
            kq = select.kqueue()
            try:
                ev = kq.control([select.kevent(fd, select.KQ_FILTER_READ, select.KQ_EV_ADD | select.KQ_EV_ONESHOT)], 1, 0)
                return bool(ev and (ev[0].flags & select.KQ_EV_EOF))
            finally:
                kq.close()
        p = select.poll()
        p.register(fd, select.POLLHUP)
        return any(ev & select.POLLHUP for _, ev in p.poll(0))
    except (OSError, ValueError):
        return True


def run(pid):
    # 说明屏上按 Ctrl+C 不能把对话位打死：进程一退，再按一次 zellij 就把这个窗格关了，这一页只剩任务栏
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGHUP, lambda *_: sys.exit(0))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    os.environ['COMPANY_PANE_PID'] = pid
    shown, note, fresh_screen = None, [], None
    try:   # 起子进程前的终端状态：claude attach 被 SIGKILL 或崩了，没机会退出 raw 模式、鼠标上报，回来要恢复
        tty0 = termios.tcgetattr(sys.stdin.fileno())
    except (termios.error, OSError, ValueError, AttributeError):
        tty0 = None

    def reset_tty():
        if tty0 is None:
            return
        try:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSANOW, tty0)
            sys.stdout.write(TTY_RESET)
            sys.stdout.flush()
        except (termios.error, OSError, ValueError):
            pass
    while True:
        try:
            size = tuple(os.get_terminal_size(sys.stdout.fileno()))
        except (OSError, ValueError):
            size = (100, 40)
        if fresh_screen is not None:
            title, lines = fresh_screen
            fresh_screen = None
        else:
            try:
                title, lines = _screen(pid, size=size)[:2]
            except roster.RosterError as e:   # 手改写坏了：提示一下接着等，改好后下一次重画自己恢复
                title, lines = '花名册读不了，先等它改好', [str(e)]
            except roster.LOAD_ERRORS as e:   # 状态缓存、汇报、对话记录读不了（磁盘、权限之类）
                title, lines = '读不了状态或汇报，稍后会自己重试', [str(e)]
        text = '\x1b[2J\x1b[H\n  \x1b[1m%s\x1b[0m\n\n%s\n\n  ' % (title, '\n'.join('  ' + x for x in lines + note))
        if text != shown:   # 内容变了才重画，免得闪
            shown = text
            sys.stdout.write(text)
            sys.stdout.flush()
        if not select.select([sys.stdin], [], [], 4)[0]:
            continue   # 没按键：过几秒刷新一次状态和汇报
        if not sys.stdin.readline():
            if not sys.stdin.isatty() or _pty_closed(sys.stdin):
                return   # 标准输入不是终端，或 PTY 主端已关闭：没人能再按回车
            time.sleep(0.2)   # 终端上按了 Ctrl+D：接着等回车，稍停一下免得空转
            continue
        shown, note = None, []
        sys.stdout.write('\n  正在进入会话……')
        sys.stdout.flush()
        try:   # 按下回车那一刻重新算一遍：刚被放到后台的就直接接进来
            title, lines, argv, up, sid = _screen(pid, fresh=True, size=size)
        except roster.LOAD_ERRORS:
            continue
        if up:
            sys.stdout.write('\n  正在后台起会话，几秒后接进来……')   # 新开要等查到会话 ID，可能十几秒，别让他对着不动的屏以为没按上
            sys.stdout.flush()
            try:
                argv, sid = ext.argv_attach(call.open_bg(pid)), _READ   # 刚开的会话：attach 前现读
            except call._SwitchedToAgy as e:
                try:
                    title, lines, argv, up, sid = _screen(pid, fresh=True, size=size)
                except roster.LOAD_ERRORS:
                    argv, up = None, False
                if up or not argv:
                    note = ['', str(e)]
                    continue
            except call._CallError as e:
                note = ['', str(e)]
                continue
        if not argv:
            fresh_screen = (title, lines)
            continue
        while True:
            code, by_watch = _attach(pid, argv, sid)
            reset_tty()
            if code == 127:
                note = ['', '启动失败：命令起不来（%s）。' % argv[0]]
                break
            if any(argv[i:i + 2] == ['agy-open', pid] for i in range(len(argv) - 1)):   # 被拒（退出码 agyrun.OPEN_REFUSED）或切回不明时的交代：它打印的会被清屏，从 state 取来留在屏上
                why = agyrun.take_open_note(pid)
                note = ['', why] if why else note
            if not by_watch:
                break
            note = []   # 换班：立刻现算，能接就不等回车；接上了就不留旧提示，免得之后正常退出时还挂着
            try:
                _, _, argv, up, sid = _screen(pid, fresh=True, size=size)
            except roster.LOAD_ERRORS:
                argv, up = None, False
            if not argv or not _is_claude_attach(argv):
                if up:   # 下一屏确实是「按回车开/接新会话」才这么说；收工、读不了、没 sid 的情况让说明屏自己说
                    note = ['', '岗位换给了新会话，等它起来后按回车接进来']
                break
