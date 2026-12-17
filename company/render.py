"""任务栏的行和画法：全是纯函数，把花名册和状态变成一行行数据，再画成宽度正好的带色字符串。"""
import functools, math, re, time, unicodedata
from datetime import datetime
from . import org, paths, status
SPIN = '⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'; FG = {'text': '205;214;244', 'dim': '127;132;156', 'accent': '137;180;250',
      'busy': '166;227;161', 'wait': '249;226;175', 'idle': '127;132;156', 'hot': '243;139;168', 'quota': '243;139;168',
      'report': '137;180;250', 'off': '88;91;112', 'none': '88;91;112', 'ext': '203;166;247', 'lead': '250;179;135', 'console': '148;226;213',
      'five_tag': '137;220;235', 'five_ok': '137;220;235', 'five_warn': '116;199;236', 'week_tag': '203;166;247', 'week_ok': '203;166;247', 'week_warn': '250;179;135'}
RST, BOLD, ITALIC, UNBOLD, UNITALIC = '\x1b[0m', '\x1b[1m', '\x1b[3m', '\x1b[22m', '\x1b[23m'; SEL_BG = '\x1b[48;2;49;50;68m'
ALERT = '\x1b[48;2;243;139;168m\x1b[38;2;30;30;46m' + BOLD
ENGINE_ICONS = {'Claude': ('✻', '217;119;87'), 'Agy': ('✦', '137;220;235'), 'Grok': ('⬢', '205;214;244'), 'DeepSeek': ('◗', '77;107;254')}
_ANSI = re.compile(r'\x1b\[[0-9;]*m'); _PX_C, _PX_C2, _PX_G, _PX_A, _PX_A2, _PX_M = '250;179;135', '230;130;95', '249;226;175', '137;220;235', '137;180;250', '203;166;247'
LEFT_W = 6; _POOLS = (('five_hour', '5h'), ('weekly', 'Week'), ('month', 'Month')); _ISO_FRAC = re.compile(r'\.(\d+)(?=(?:[Zz]|[+-]\d{2}:\d{2})$)')
_BUCKET_LABELS = {'gemini': 'Gemini', '3p': '3P'}; _NAMED_BARS = {'3P': ('148;226;213', '166;227;161'), 'Agy 3P': ('148;226;213', '166;227;161'),
               'Gemini': ('148;226;213', '166;227;161'), 'Agy Gem': ('153;209;219', '116;199;236'), 'Grok': ('180;190;254', '137;180;250')}
_CLAUDE_BARS = (('249;226;175', '250;179;135'), ('245;194;231', '243;139;168'), ('245;224;220', '235;160;172'))
def fg(name): return '\x1b[38;2;%sm' % FG.get(name, name)
def plain(s): return _ANSI.sub('', s)
@functools.lru_cache(maxsize=4096)
def _eaw(ch): return 2 if unicodedata.east_asian_width(ch) in 'WF' else 1
def cw(ch): return 1 if ord(ch) < 128 else _eaw(ch)
def dw(s): return len(s) if s.isascii() else sum(1 if ord(c) < 128 else _eaw(c) for c in s)
def clip(s, n):
    if n <= 0: return ''
    if s.isascii(): return s[:n]
    out, used = [], 0
    for ch in s:
        w = 1 if ord(ch) < 128 else _eaw(ch)
        if used + w > n: break
        out.append(ch); used += w
    return ''.join(out)
def pad(s, n): s = clip(s, n); return s + ' ' * (n - dw(s))
def _mascot(slot):
    if slot == 0: return '    ' + fg(_PX_A2) + '▗' + fg(_PX_A) + '✦' + fg(_PX_A2) + '▖' + RST + '    '
    if slot == 1: return '  ' + fg(_PX_C2) + '▐▛███▜▌' + fg(_PX_A) + '✦' + RST + ' '
    if slot == 2: return ' ' + fg(_PX_C2) + '▝▜█████▛' + fg(_PX_A2) + '│' + RST + ' '
    return '   ' + fg(_PX_C2) + '▘▘ ▝▝' + RST + '   '
def _render_header(row, width):
    slot, right, wait = row.get('slot', 0), row.get('right', ''), row.get('wait', ''); split = bool(row.get('stale') and wait and 23 + 1 + dw(right) + 1 > width)
    if slot == 0: return (_mascot(0) + ' ' * (width - 11)) if width >= 23 else ' ' * max(0, width)
    if slot == 1:
        badge = wait if split else right
        if width >= 24 and (not badge or 23 + 1 + dw(badge) + 1 <= width):
            brand = BOLD + fg(_PX_C) + 'Super' + fg(_PX_G) + 'Com' + fg(_PX_A) + 'pa' + fg(_PX_A2) + 'ny' + RST; rtxt = (badge + ' ') if badge else ''
            return _mascot(1) + brand + ' ' * (width - 23 - dw(rtxt)) + (fg('hot' if badge == '状态可能过期' else 'wait') + rtxt + RST if rtxt else '')
        if right: rtxt = clip(right, max(0, width - 1)); rtxt = (rtxt + ' ') if rtxt else ''; return ' ' * (width - dw(rtxt)) + fg('wait') + rtxt + RST
        return BOLD + fg(_PX_C) + pad(' SuperCompany', width) + RST
    if slot == 2:
        if width >= 23:
            sub = BOLD + fg(_PX_C) + 'Claude' + UNBOLD + fg(_PX_M) + ' × ' + BOLD + fg(_PX_A) + 'Agy' + RST
            extra = ('状态可能过期 ' if 23 + 1 + dw('状态可能过期 ') <= width else '状态可能过期' if 23 + 1 + dw('状态可能过期') <= width else '') if split else ''
            return _mascot(2) + sub + ' ' * (width - 23 - dw(extra)) + (fg('hot') + extra + RST if extra else '')
        return fg(_PX_M) + pad(' Claude×Agy', width) + RST
    if width >= 23: return _mascot(3) + fg(_PX_C) + '━━━━━' + fg(_PX_M) + '·' + fg(_PX_A) + '━━━━━━' + RST + ' ' * (width - 23)
    return fg('off') + '─' * max(0, width) + RST
def _eng_name(e): return 'Agy' if e == 'agy' else (e or 'Claude')
def build_rows(people, snap, reports, outside=0, disk_alert=''):
    sts = {p['id']: status.of(p, snap, reports.get(p['id'])) for p in people}; waiting = sum(1 for c, _ in sts.values() if c == 'wait') + outside
    wait_txt = '等你回话 %d' % waiting if waiting else ''; stale = bool(snap.get('stale')); right = ('状态可能过期' + (' · ' + wait_txt if wait_txt else '')) if stale else wait_txt
    rows = [{'kind': 'blank'}, {'kind': 'logo', 'slot': 0, 'text': '', 'right': right},
            {'kind': 'head', 'slot': 1, 'text': 'SuperCompany', 'right': right, 'wait': wait_txt, 'stale': stale},
            {'kind': 'logo', 'slot': 2, 'text': 'Claude × Agy', 'right': right, 'wait': wait_txt, 'stale': stale},
            {'kind': 'logo', 'slot': 3, 'text': '', 'right': right}, {'kind': 'blank'}]
    if disk_alert: rows.append({'kind': 'alert', 'text': disk_alert})
    quota = sum(1 for c, text in sts.values() if c == 'quota' and text != status.NET_LABEL)
    if quota: rows.append({'kind': 'alert', 'text': '%d 个额度用完 · 去那页 /model 换模型' % quota})
    by_dept = {}
    for p in people: by_dept.setdefault(p.get('dept') or '', []).append(p)
    dept, dept_eng = None, ''
    for p in people:
        d, is_ext = (p.get('dept') or ''), ((p.get('dept') or '') == '外包 Agent' or p.get('role') == 'helper')
        if d != dept:
            if dept is not None: rows.append({'kind': 'blank'})
            dept, dept_eng = d, ''
            if d == '外包 Agent': rows.append({'kind': 'ext_head', 'text': '外包 · 按次叫'})
            elif d:
                grp = by_dept[d]; dept_eng = _eng_name(next((x for x in grp if x.get('role') == 'leader'), grp[0]).get('engine'))
                rows.append({'kind': 'dept', 'text': d, 'eng': dept_eng})
        cat, text = sts[p['id']]; eng = _eng_name(p.get('engine'))
        rows.append({'kind': 'person', 'pid': p['id'], 'dept': d, 'text': _eng_name(p['name']) if is_ext else p['name'],
                     'right': text, 'cat': cat, 'indent': 2 if (d or is_ext) else 0, 'role': p.get('role'),
                     'eng': '' if is_ext else (eng if (not d or eng != dept_eng) else ''), 'ext_eng': eng if is_ext else ''})
    if outside > 0: rows += [{'kind': 'blank'}, {'kind': 'outside', 'pid': '_outside', 'cat': 'wait', 'text': '任务栏以外还有 %d 个在等你' % outside}]
    return rows
def window(rows, top, vis):
    top = max(0, min(top, max(0, len(rows) - vis))); win = [(i, rows[i]) for i in range(top, min(len(rows), top + vis))]
    if top > 0: win[0] = (None, {'kind': 'more', 'dir': -1, 'text': '▲ 上面还有 %d 行' % (top + 1)})
    if top + vis < len(rows): win[-1] = (None, {'kind': 'more', 'dir': 1, 'text': '▼ 下面还有 %d 行' % (len(rows) - top - vis + 1)})
    return top, win
def render_line(row, width, me, is_cur, tick=0):
    k = row['kind']
    if k == 'blank': return ''
    if k in ('head', 'logo'): return _render_header(row, width)
    if k == 'ext_head': head = ' ┄┄ ' + row['text'] + ' '; return fg('dim') + pad(clip(head + '┄' * max(0, width - 1 - dw(head)), max(0, width - 1)), max(0, width)) + RST
    if k == 'dept':
        eng = row.get('eng', ''); base = ' ' + row['text'] + (' · ' + eng if eng else ''); ic = ENGINE_ICONS.get(eng)
        if ic and dw(base) + 2 <= width: return BOLD + fg('text') + base + UNBOLD + ' ' + fg(ic[1]) + ic[0] + ' ' * (width - dw(base) - 2) + RST
        return BOLD + fg('text') + pad(base, max(0, width)) + RST
    if k == 'alert': return ALERT + pad(' ' + row['text'], width) + RST
    if k == 'more': return fg('accent') + pad(' ' + row['text'], width) + RST
    if k == 'outside': return fg(row.get('cat', 'wait')) + pad(' ' + row['text'], width) + RST
    mine = row['pid'] == me; left = ('›' if mine else ' ') + ' ' * row['indent']; right = clip(row['right'], max(0, width - dw(left) - 8))
    room = max(0, width - dw(left) - 2 - dw(right) - 2); ext_eng, eng = row.get('ext_eng', ''), row.get('eng', ''); base = row['text'] + (' · ' + eng if eng else '')
    eic, ic = ENGINE_ICONS.get(ext_eng), ENGINE_ICONS.get(eng); lead_icon, ew = (fg(eic[1]) + eic[0] + ' ', 2) if (eic and room >= 3) else ('', 0); eroom = room - ew
    if ic and dw(base) + 2 <= eroom: name, icon_part, nw = base, ' ' + fg(ic[1]) + ic[0], ew + dw(base) + 2
    elif dw(base) <= eroom: name, icon_part, nw = base, '', ew + dw(base)
    else: name = clip(clip(base, max(0, eroom - 1)) + '…', eroom); icon_part, nw = '', ew + dw(name)
    gap = width - dw(left) - 2 - nw - dw(right) - 1; role = row.get('role'); idle_dot = '▸' if role == 'leader' else '▹' if role == 'staff' else '●'
    bullet = fg(row['cat']) + (SPIN[tick % len(SPIN)] if row['cat'] == 'busy' else idle_dot) + ' '; office, use_italic = (role == 'console'), (role in ('leader', 'staff'))
    name_color = 'dim' if ext_eng else 'console' if office else 'dim' if row['cat'] == 'none' else 'lead' if role == 'leader' else 'text'
    line = ((SEL_BG if mine else '') + left + bullet + lead_icon + (BOLD if mine or office else '') + (ITALIC if use_italic else '')
            + fg(name_color) + name + (UNITALIC if use_italic else '') + UNBOLD + icon_part + ' ' * gap + fg(row['cat']) + right + ' ' + RST)
    if role == 'helper' and row['right'].startswith('帮') and dw(plain(line)) > width: return (SEL_BG if mine else '') + fg(row['cat']) + pad(row['right'], width) + RST
    return line
def _num(v):
    try: v = float(v); return v if math.isfinite(v) else None
    except (TypeError, ValueError, OverflowError): return None
def read_limits():
    out = {'five': (None, None), 'week': (None, None), 'age': None, 'mtime': None}; doc, st = paths.cached_json(paths.usage_file(), with_stat=True)
    if not isinstance(doc, dict): return out
    try:
        rl = doc.get('rate_limits') or {}
        for k, src in (('five', 'five_hour'), ('week', 'seven_day')): out[k] = (_num((rl.get(src) or {}).get('used_percentage')), _num((rl.get(src) or {}).get('resets_at')))
        out.update(age=time.time() - st.st_mtime, mtime=st.st_mtime, mtime_ns=st.st_mtime_ns)
    except AttributeError: pass
    return out
def fmt_left(sec):
    sec = int(max(0, sec)); d, h, m = sec // 86400, sec % 86400 // 3600, sec % 3600 // 60; return '%dd%dh' % (d, h) if d else '%dh%02dm' % (h, m) if h else '%dm' % m
def _level(pct): return 'busy' if pct < 60 else 'wait' if pct < 85 else 'hot'
def _tag_color(label): s = str(label).strip(); return 'five_tag' if s == '5h' else 'week_tag' if s in ('Week', 'Wk', 'W', 'Month', 'Mo') else 'dim'
def _pool_color(label, pct):
    if pct >= 85: return 'hot'
    s = str(label).strip()
    if s == '5h': return 'five_ok' if pct < 60 else 'five_warn'
    return ('week_ok' if pct < 60 else 'week_warn') if s in ('Week', 'Wk', 'W', 'Month', 'Mo') else _level(pct)
def _segs(parts, width):
    out, left = '', width
    for color, text in parts: text = clip(text, left); left -= dw(text); out += (BOLD if color == 'title' else '') + fg('text' if color == 'title' else color) + text + UNBOLD
    return out + ' ' * left + RST
def bar_line(label, pct, resets_at, width, now):
    tcol, label = _tag_color(label), pad(label, 5)
    if pct is None:
        if width < 7: return fg('off') + pad(' %s 暂无数据' % label, width) + RST
        head = clip(label, max(0, width - 1)); return ' ' + fg(tcol) + head + fg('off') + pad(' 暂无数据', max(0, width - 1 - dw(head))) + RST
    pct, left = max(0, min(100, pct)), ''
    if resets_at: pct, left = (0, '已重置') if now > resets_at else (pct, fmt_left(resets_at - now))
    tail = ' %3d%%' % round(pct) + (' ' + pad(left, LEFT_W) if width >= 28 else ''); color = _pool_color(label, pct)
    if width < 14: return _segs([(tcol, ' ' + pad(label, max(0, width - dw(tail) - 2))), (color, tail)], max(0, width))
    n = width - 1 - dw(label) - 1 - dw(tail) - 1; fill = max(0, min(n, int(round(n * pct / 100.0)))); used = 1 + dw(label) + 1 + n + dw(tail)
    return ' ' + fg(tcol) + label + ' ' + fg(color) + '█' * fill + fg('off') + '░' * (n - fill) + fg(color) + tail + ' ' * max(0, width - used) + RST
def _seen_at(info): at = info.get('seen_at') if isinstance(info, dict) else None; return at if type(at) in (int, float) and math.isfinite(at) else 0
def _other_org(state):
    if not isinstance(state, dict) or not isinstance(state.get('uuid'), str) or not isinstance(state.get('orgs'), dict): return None
    others = [info for uid, info in state['orgs'].items() if uid != state['uuid'] and isinstance(info, dict)]; return max(others, key=_seen_at) if others else None
def has_other_org(state) -> bool: return _other_org(state) is not None
def _current_org(state):
    info = {}
    if isinstance(state, dict):
        orgs = state.get('orgs')
        if isinstance(orgs, dict) and isinstance(orgs.get(state.get('uuid')), dict): info.update(orgs[state['uuid']])
        info.update({k: state.get(k) for k in ('name', 'type', 'tier') if isinstance(state.get(k), str)})
    return info
def _org_title(state, limits, width, full=False):
    switched = state.get('switched_at') if isinstance(state, dict) else None; mtime = limits.get('mtime') if isinstance(limits, dict) else None
    pending = type(switched) in (int, float) and (type(mtime) not in (int, float) or mtime <= switched)
    has_uid = isinstance(state, dict) and isinstance(state.get('uuid'), str) and bool(state['uuid'])
    raw = (org.label(_current_org(state), 99, _other_org(state)) if has_uid else '') or 'Claude'
    prefix, suffix = (' ' if (full or raw.startswith('Claude')) else ' Claude · '), ('（待刷新）' if pending else '')
    return _segs([('title', prefix + clip(raw, max(0, width - dw(prefix) - dw(suffix))) + suffix)], max(0, width))
def _reset_text(at, fmt): return paths.try_or(lambda: time.strftime(fmt, time.localtime(at)) if at is not None else '', '', (TypeError, ValueError, OverflowError, OSError))
def _pct(v): v = _num(v); return None if v is None else round(max(0, min(100, v)))
def _other_summary(info, now):
    five, week = org._pair(info.get('five')), org._pair(info.get('week')); five_pct, five_rst, week_pct, week_rst = _pct(five[0]), _num(five[1]), _pct(week[0]), _num(week[1])
    five_stamp = _reset_text(five_rst, '%H:%M')
    if five_pct is not None and five_pct >= 95 and five_rst is not None and now <= five_rst and five_stamp: return '5h %d%% · %s 重置' % (five_pct, five_stamp)
    if week_rst is not None and now > week_rst: return '周额度已重置'
    if week_pct is None: return '周额度读不出'
    stamp = _reset_text(week_rst, '%m-%d %H:%M'); return '周 %d%%' % week_pct + (' · %s 重置' % stamp if stamp else '')
def other_org_line(state, width, now):
    info = _other_org(state)
    if info is None: return None
    tail = '：' + _other_summary(info, now)
    for text in (' 另一个 ' + org.label(info, 99, _current_org(state)) + tail, ' 另一个' + tail, ' 另一个' + tail[:-len(' 重置')] if tail.endswith(' 重置') else ''):
        if text and dw(text) <= width: break
    return _segs([('dim', text or ' 另一个' + tail)], width)
def claude_lines(limits, width, now, notice='', org_state=None, full=False):
    state = org.cached() if org_state is None else org_state; eff, two = org.effective_limits(limits, state, now), has_other_org(state)
    first = (fg('hot') + pad(' ' + notice, width) + (RST if full else '') if notice else _org_title(state, limits, width, full=full) if (full or two) else '')
    rows = [first, bar_line('5h', *eff['five'], width, now), bar_line('Week', *eff['week'], width, now)]
    if two and not full: rows.append(other_org_line(state, width, now))
    return rows
def _utc(text):
    if not isinstance(text, str): return None
    s = text.strip()
    if not ('T' in s or 't' in s or ' ' in s): return None
    s = _ISO_FRAC.sub(lambda m: '.' + (m.group(1) + '000000')[:6], s)
    if s.endswith(('Z', 'z')): s = s[:-1] + '+00:00'
    try: dt = datetime.fromisoformat(s); return dt.timestamp() if dt.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError): return None
def _pools_from_doc(doc, now, with_resets=False, key=None):
    if not isinstance(doc, dict): return None
    try:
        usage, fetched = (doc['usage'][key] if key is not None else doc['usage']), _num(doc.get('fetched_at')); got, resets = {}, {}
        for pkey, label in _POOLS:
            p = usage.get(pkey); pct = _num(p.get('percent')) if isinstance(p, dict) else None
            if pct is not None: rst = _utc(p.get('reset')); got[label] = 0 if rst is not None and rst < now else max(0, min(100, round(pct))); resets[label] = rst
    except (ValueError, KeyError, AttributeError, TypeError): return None
    pools = [(k, got[k]) for k in ('5h', 'Week' if 'Week' in got else 'Month') if k in got]
    return (dict({'pools': pools, 'at': fetched}, **({'resets': resets} if with_resets else {}))) if pools else None
def _pools(path, now, with_resets=False, key=None): return _pools_from_doc(paths.cached_json(path), now, with_resets, key)
def read_helper_limits(now=None, with_resets=False):
    now = time.time() if now is None else now; agy_doc = paths.cached_json(paths.agy_usage_file())
    gem, tp = _pools_from_doc(agy_doc, now, with_resets, 'gemini'), _pools_from_doc(agy_doc, now, with_resets, '3p')
    return {'grok': _pools(paths.grok_usage_file(), now, with_resets), 'agy': ({'gemini': gem, '3p': tp, 'at': (gem or tp)['at']} if (gem or tp) else None)}
def _agy_row(tag, short, bucket, width):
    if not bucket: return _segs([('dim', ' ' + tag + ' '), ('off', '暂无数据')] if width >= 13 else [('off', ' 暂无数据')], width)
    d = dict(bucket['pools']); p5, pw = d.get('5h'), d.get('Week')
    if p5 is None or pw is None: lbl, pct = bucket['pools'][0]; return _segs([('dim', ' %s %s' % (tag, lbl)), (_pool_color(lbl, pct), '%4d%%' % pct)], width)
    c5, cw_ = _pool_color('5h', p5), _pool_color('Week', pw)
    if width >= 18: parts = [('dim', ' %s' % tag), ('five_tag', ' 5h'), (c5, '%3d%%' % p5), ('week_tag', ' Wk'), (cw_, '%3d%%' % pw)]
    elif width == 17: parts = [('dim', ' %s' % tag), ('five_tag', ' 5h'), (c5, '%3d%%' % p5), ('week_tag', ' W'), (cw_, '%3d%%' % pw)]
    elif width >= 12: parts = [('dim', ' ' + short), (c5, '%4d%%' % p5), (cw_, '%4d%%' % pw)]
    else: lead = ' ' if 1 + len('%d%%/%d%%' % (p5, pw)) <= width else ''; parts = ([('dim', lead)] if lead else []) + [(c5, '%d%%' % p5), ('dim', '/'), (cw_, '%d%%' % pw)]
    return _segs(parts, width)
def _acct_bars(name, used):
    if name in _NAMED_BARS: return _NAMED_BARS[name]
    pref = _CLAUDE_BARS[1] if '个人' in name else _CLAUDE_BARS[0] if '团队' in name else None
    pal = pref if (pref and pref not in used) else next((p for p in _CLAUDE_BARS if p not in used), _CLAUDE_BARS[-1]); used.add(pal); return pal
def _agy_bucket_acct(name, bdata):
    bdata = bdata if isinstance(bdata, dict) else {}; pools, resets = dict(bdata.get('pools') or ()), bdata.get('resets') or {}
    return (name, (pools.get('5h'), resets.get('5h')), (pools.get('Week'), resets.get('Week')))
def _grok_acct(grok):
    pools = dict(grok['pools']) if isinstance(grok, dict) else {}; resets = (grok.get('resets') or {}) if isinstance(grok, dict) else {}
    wk = 'Month' if 'Month' in pools and 'Week' not in pools else 'Week'
    return ('Grok', (pools['5h'], resets.get('5h')) if '5h' in pools else None, (pools.get(wk), resets.get(wk), 'Mo' if wk == 'Month' else 'Wk'))
def agy_lines(limits_agy, width, now, notice='', extra=False):
    from . import agy
    width = max(0, width); cur = paths.try_or(lambda: agy.bucket(agy.default_model()), None, agy.AgyError)
    first = (fg('hot') + pad(' ' + notice, width) + RST if notice else _segs([('title', ' Agy · ' + _BUCKET_LABELS[cur] if cur in _BUCKET_LABELS else ' Agy')], width))
    bdata = limits_agy.get(cur) if (cur and isinstance(limits_agy, dict)) else None; pools = dict(bdata.get('pools') or ()) if isinstance(bdata, dict) else {}
    resets = (bdata.get('resets') or {}) if isinstance(bdata, dict) else {}
    rows = [first, bar_line('5h', pools.get('5h'), resets.get('5h'), width, now), bar_line('Week', pools.get('Week'), resets.get('Week'), width, now)]
    if extra == 'compact':
        rows.append(_agy_row('3P ', '3', limits_agy.get('3p') if isinstance(limits_agy, dict) else None, width) if cur == 'gemini'
                    else _agy_row('Gem', 'G', limits_agy.get('gemini') if isinstance(limits_agy, dict) else None, width) if cur == '3p' else _segs([('off', ' 暂无数据')], width))
    elif extra:
        okey = 'gemini' if cur == '3p' else '3p'
        rows += account_lines([_agy_bucket_acct(_BUCKET_LABELS[okey], limits_agy.get(okey) if isinstance(limits_agy, dict) else None)], width, now)
    return rows
def _pct_left(pair, now):
    if not isinstance(pair, (list, tuple)) or len(pair) < 2: return None, ''
    pct, rst = _pct(pair[0]), _num(pair[1]); return (pct, '') if (pct is None or rst is None) else ((0, '已重置') if now > rst else (pct, fmt_left(rst - now)))
def account_lines(accounts, width, now):
    width = max(0, width)
    if not accounts: return []
    used, entries, names = set(), [], []
    for raw_name, five, week in accounts:
        name = str(raw_name); names.append(name); c5, cw_ = _acct_bars(name, used); wtag = week[2] if isinstance(week, (list, tuple)) and len(week) > 2 else 'Wk'
        pools = ([('5h', *_pct_left(five, now), c5)] if five is not None else []) + ([(wtag, *_pct_left(week, now), cw_)] if week is not None else [])
        for idx, (tag, pct, rst, bcol) in enumerate(pools or [('', None, '', c5)]): entries.append((name if idx == 0 else '', tag, pct, rst, bcol))
    nw, room, show_rst = max(dw(n) for n in names), max(0, width - 1), (width >= 28); r_part = (1 + LEFT_W) if show_rst else 0
    bar_res = 4 if room >= 13 + r_part else (2 if room >= 11 + r_part else 0); name_w = max(0, min(nw, room - 9 - r_part - bar_res))
    bar_room = room - (1 + name_w + 3 + 5 + r_part); n, out = (bar_room - 1 if bar_room >= 2 else 0), []
    for disp_name, tag, pct, rst, bcol in entries:
        parts = [('text', ' ' + pad(disp_name, name_w))]
        if not tag: parts.append(('off', ' 暂无数据'))
        elif pct is None: parts += [(_tag_color(tag), ' ' + pad(tag, 2)), ('off', ' 暂无数据')]
        else:
            parts.append((_tag_color(tag), ' ' + pad(tag, 2)))
            if n >= 1: fill = max(0, min(n, int(round(n * pct / 100.0)))); parts += [('dim', ' '), (bcol, '█' * fill), ('off', '░' * (n - fill))]
            parts.append((_pool_color(tag, pct), ' %3d%%' % pct))
            if show_rst: parts.append(('dim', ' ' + pad(rst, LEFT_W)))
        out.append(_segs(parts, room) + (' ' if width else ''))
    return out
def _rule(width): return (' ' * max(0, width)) if width < 2 else (fg('off') + ' ' + '─' * (width - 2) + ' ' + RST)
def switch_tip_line(width): return ITALIC + fg('dim') + pad(' 按 T 全员切换 Claude ⇄ Agy', max(0, width)) + RST
def agy_lower_lines(limits, state, grok, width, now):
    eff, other, cur_info = org.effective_limits(limits, state, now), _other_org(state), _current_org(state)
    cur = org.label(cur_info, 99, other) if isinstance(state, dict) and isinstance(state.get('uuid'), str) else ''; accts = [(cur or 'Claude', eff['five'], eff['week'])]
    if other is not None: accts.append((org.label(other, 99, cur_info) or 'Claude', org._pair(other.get('five')), org._pair(other.get('week'))))
    accts.append(_grok_acct(grok)); return [_rule(width)] + account_lines(accts, width, now)
def claude_lower_lines(state, h_lim, width, now):
    accts, other = [], _other_org(state)
    if other is not None: accts.append((org.label(other, 99, _current_org(state)) or 'Claude', org._pair(other.get('five')), org._pair(other.get('week'))))
    agy_lim = h_lim.get('agy') if isinstance(h_lim, dict) and isinstance(h_lim.get('agy'), dict) else {}
    accts += [_agy_bucket_acct('Agy Gem', agy_lim.get('gemini')), _agy_bucket_acct('Agy 3P', agy_lim.get('3p')),
              _grok_acct(h_lim.get('grok') if isinstance(h_lim, dict) else None)]
    return [_rule(width)] + account_lines(accts, width, now)
