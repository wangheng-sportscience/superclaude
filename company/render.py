"""任务栏的行和画法：全是纯函数，把花名册和状态变成一行行数据，再画成宽度正好的带色字符串。"""
import json
import math
import re
import time
import unicodedata
from datetime import datetime, timezone

from . import org, paths, status

SPIN = '⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
FG = {'text': '205;214;244', 'dim': '127;132;156', 'accent': '137;180;250',
      'busy': '166;227;161', 'wait': '249;226;175', 'idle': '127;132;156', 'hot': '243;139;168', 'quota': '243;139;168',
      'report': '137;180;250', 'off': '88;91;112', 'none': '88;91;112', 'ext': '203;166;247',
      'lead': '250;179;135',      # leader 的名字用橙色
      'console': '148;226;213',   # 总裁办公室：青色加粗
      'other': '205;214;244'}
RST, BOLD, UNBOLD = '\x1b[0m', '\x1b[1m', '\x1b[22m'
SEL_BG = '\x1b[48;2;49;50;68m'
ALERT = '\x1b[48;2;243;139;168m\x1b[38;2;30;30;46m' + BOLD   # 额度用完：红底深字整行
_ANSI = re.compile(r'\x1b\[[0-9;]*m')


def fg(name):
    return '\x1b[38;2;%sm' % FG[name]


def plain(s):
    return _ANSI.sub('', s)


def cw(ch):
    return 2 if unicodedata.east_asian_width(ch) in 'WF' else 1


def dw(s):
    return sum(cw(ch) for ch in s)


def clip(s, n):
    out, used = '', 0
    for ch in s:
        if used + cw(ch) > n:
            break
        out += ch
        used += cw(ch)
    return out


def pad(s, n):
    s = clip(s, n)
    return s + ' ' * (n - dw(s))


def build_rows(people, snap, reports, outside=0):
    """任务栏从上到下的每一行（不含底部的额度条）。"""
    sts = {p['id']: status.of(p, snap, reports.get(p['id'])) for p in people}
    waiting = sum(1 for c, _ in sts.values() if c == 'wait') + outside
    right = '等你回话 %d' % waiting if waiting else ''
    if snap.get('stale'):
        right = '状态可能过期' + (' · ' + right if right else '')
    rows = [{'kind': 'head', 'right': right}]
    quota = sum(1 for c, text in sts.values() if c == 'quota' and text != status.NET_LABEL)   # 连不上模型的换模型也没用，不算
    if quota:   # 12-04 老板要的：哪个模型额度用完了，左边一眼看得见
        rows.append({'kind': 'alert', 'text': '%d 个额度用完 · 去那页 /model 换模型' % quota})
    dept = None
    for p in people:
        d = p.get('dept') or ''
        if d != dept:
            if dept is not None:
                rows.append({'kind': 'blank'})
            if d:
                rows.append({'kind': 'dept', 'text': d})
            dept = d
        cat, text = sts[p['id']]
        name, engine = p['name'], p.get('engine', 'Claude')
        if engine != 'Claude' and engine.lower()[:4] not in name.lower():
            name += ' · ' + engine
        rows.append({'kind': 'person', 'pid': p['id'], 'text': name, 'right': text,
                     'cat': cat, 'indent': 2 if d else 0, 'role': p.get('role')})
    rows += [{'kind': 'blank'}, {'kind': 'outside', 'pid': '_outside',
                                  'cat': 'wait' if outside > 0 else 'text',
                                  'text': '任务栏以外还有 %d 个在等你' % outside if outside > 0 else '全部会话'}]
    home = next((p['id'] for p in people if p.get('role') == 'console'), None)
    rows += [{'kind': 'blank'}, {'kind': 'jump', 'pid': home, 'text': '＋ 加人、改任务栏：跟总裁办公室说'}]
    return rows


def window(rows, top, vis):
    """按滚动位置切出要显示的行。上下还有内容时，首行/末行换成「还有 N 行」的提示。"""
    top = max(0, min(top, max(0, len(rows) - vis)))
    win = [(i, rows[i]) for i in range(top, min(len(rows), top + vis))]
    if top > 0:
        win[0] = (None, {'kind': 'more', 'dir': -1, 'text': '▲ 上面还有 %d 行' % (top + 1)})
    if top + vis < len(rows):
        win[-1] = (None, {'kind': 'more', 'dir': 1, 'text': '▼ 下面还有 %d 行' % (len(rows) - top - vis + 1)})
    return top, win


def render_line(row, width, me, is_cur, tick=0):   # is_cur 已不画箭头，只为不改调用方保留
    k = row['kind']
    if k == 'blank':
        return ''
    if k == 'head':
        right = clip(row['right'], max(0, width - 1))
        right = right + ' ' if right else ''
        return ' ' * (width - dw(right)) + fg('wait') + right + RST
    if k == 'dept':
        return BOLD + fg('text') + pad(' ' + row['text'], width) + RST
    if k == 'alert':
        return ALERT + pad(' ' + row['text'], width) + RST
    if k == 'more':
        return fg('accent') + pad(' ' + row['text'], width) + RST
    mark = '›' if k == 'person' and row['pid'] == me else ' '
    if k in ('jump', 'outside'):
        return fg('dim' if k == 'jump' else row.get('cat', 'wait')) + pad(mark + row['text'], width) + RST
    left = mark + ' ' * row['indent']
    right = clip(row['right'], max(0, width - dw(left) - 2 - 6))
    room = max(0, width - dw(left) - 2 - dw(right) - 2)
    name = row['text'] if dw(row['text']) <= room else clip(row['text'], max(0, room - 1)) + '…'
    name = clip(name, room)
    gap = width - dw(left) - 2 - dw(name) - dw(right) - 1
    mine = row['pid'] == me
    dot = SPIN[tick % len(SPIN)] if row['cat'] == 'busy' else '●'
    office = row.get('role') == 'console'
    name_color = ('console' if office else 'dim' if row['cat'] == 'none'
                  else 'lead' if row.get('role') == 'leader' else 'text')
    line = ((SEL_BG if mine else '') + left + fg(row['cat']) + dot + ' '
            + (BOLD if mine or office else '') + fg(name_color)
            + name + UNBOLD + ' ' * gap + fg(row['cat']) + right + ' ' + RST)
    if row.get('role') == 'helper' and row['right'].startswith('帮') and dw(plain(line)) > width:
        return (SEL_BG if mine else '') + fg(row['cat']) + pad(row['right'], width) + RST
    return line


def _num(v):
    """额度文件里的数值：转成数字，转不了（字符串乱写、列表、NaN、几百位的整数）当没有。"""
    try:
        v = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return v if math.isfinite(v) else None


def read_limits():
    """{'five': (已用%, 重置时刻), 'week': (...), 'age': 文件多少秒没更新, 'mtime': 文件更新时刻}；文件没有或坏了就是 (None, None)。"""
    out = {'five': (None, None), 'week': (None, None), 'age': None, 'mtime': None}
    try:
        f = paths.usage_file()
        mtime = f.stat().st_mtime
        age = time.time() - mtime
        rl = json.loads(f.read_text(encoding='utf-8')).get('rate_limits') or {}
        for key, src in (('five', 'five_hour'), ('week', 'seven_day')):
            out[key] = (_num((rl.get(src) or {}).get('used_percentage')), _num((rl.get(src) or {}).get('resets_at')))
        out['age'], out['mtime'] = age, mtime
    except (OSError, ValueError, AttributeError, RecursionError):
        pass
    return out


def fmt_left(sec):
    sec = int(max(0, sec))
    d, h, m = sec // 86400, sec % 86400 // 3600, sec % 3600 // 60
    return '%dd%dh' % (d, h) if d else '%dh%02dm' % (h, m) if h else '%dm' % m


def _level(pct):
    return 'busy' if pct < 60 else 'wait' if pct < 85 else 'hot'


def bar_line(label, pct, resets_at, width, now):
    """一条额度：' 5h    ██████░░░░░░  43% 1h20m '"""
    label = pad(label, 5)
    if pct is None:
        return fg('off') + pad(' %s 暂无数据' % label, width) + RST
    pct = max(0, min(100, pct))
    left = ''
    if resets_at:
        pct, left = (0, '已重置') if now > resets_at else (pct, fmt_left(resets_at - now))
    tail = ' %3d%%' % round(pct) + (' ' + pad(left, 6) if width >= 28 else '')   # 尾巴定宽，两条才对齐
    color = _level(pct)
    if width < 16:
        lab = max(0, min(5, width - dw(tail) - 2))
        return _segs([('dim', ' ' + pad(label, lab)), (color, tail)], max(0, width))
    n = max(4, width - 1 - dw(label) - 1 - dw(tail) - 1)
    fill = max(0, min(n, int(round(n * pct / 100.0))))
    used = 1 + dw(label) + 1 + n + dw(tail)
    return (' ' + fg('dim') + label + ' ' + fg(color) + '█' * fill + fg('off') + '░' * (n - fill)
            + fg(color) + tail + ' ' * max(0, width - used) + RST)


def _seen_at(info):
    at = info.get('seen_at') if isinstance(info, dict) else None
    return at if type(at) in (int, float) and math.isfinite(at) else 0


def _other_org(state):
    if not isinstance(state, dict) or not isinstance(state.get('uuid'), str):
        return None
    orgs = state.get('orgs')
    if not isinstance(orgs, dict):
        return None
    others = [info for uuid, info in orgs.items() if uuid != state['uuid'] and isinstance(info, dict)]
    return max(others, key=_seen_at) if others else None


def has_other_org(state) -> bool:
    return _other_org(state) is not None


def _current_org(state):
    info = {}
    if isinstance(state, dict):
        orgs = state.get('orgs')
        if isinstance(orgs, dict) and isinstance(orgs.get(state.get('uuid')), dict):
            info.update(orgs[state['uuid']])
        info.update({key: state.get(key) for key in ('name', 'type') if isinstance(state.get(key), str)})
    return info


def _org_title(state, limits, width):
    switched = state.get('switched_at')
    mtime = limits.get('mtime') if isinstance(limits, dict) else None
    pending = type(switched) in (int, float) and (type(mtime) not in (int, float) or mtime <= switched)
    prefix, suffix = ' Claude · ', '（待刷新）' if pending else ''
    room = max(0, width - dw(prefix) - dw(suffix))
    text = prefix + org.label(_current_org(state), room) + suffix
    return _segs([('title', text)], width)


def _reset_text(at, fmt):
    try:
        return time.strftime(fmt, time.localtime(at)) if at is not None else ''
    except (TypeError, ValueError, OverflowError, OSError):
        return ''


def _pct(value):
    value = _num(value)
    return None if value is None else round(max(0, min(100, value)))


def _other_summary(info, now):
    five, week = info.get('five') or (None, None), info.get('week') or (None, None)
    try:
        five_pct, five_reset = _pct(five[0]), _num(five[1])
        week_pct, week_reset = _pct(week[0]), _num(week[1])
    except (IndexError, TypeError):
        return '周额度读不出'
    five_stamp = _reset_text(five_reset, '%H:%M')
    if five_pct is not None and five_pct >= 95 and five_reset is not None and now <= five_reset and five_stamp:
        return '5h %d%% · %s 重置' % (five_pct, five_stamp)
    if week_reset is not None and now > week_reset:
        return '周额度已重置'
    if week_pct is None:
        return '周额度读不出'
    text = '周 %d%%' % week_pct
    stamp = _reset_text(week_reset, '%m-%d %H:%M')
    return text + (' · %s 重置' % stamp if stamp else '')


def other_org_line(state, width, now):
    info = _other_org(state)
    if info is None:
        return None
    tail = '：' + _other_summary(info, now)
    # 任务栏很窄：名字放不下就不写（只有两个组织，不写也知道是哪个），再放不下就连「重置」两个字也省
    for text in (' 另一个 ' + org.label(info, 99) + tail, ' 另一个' + tail, ' 另一个' + tail[:-len(' 重置')] if tail.endswith(' 重置') else ''):
        if text and dw(text) <= width:
            break
    return _segs([('dim', text or ' 另一个' + tail)], width)


def claude_lines(limits, width, now, notice='', org_state=None):
    state = org.cached() if org_state is None else org_state
    two = has_other_org(state)
    if notice:
        first = fg('hot') + pad(' ' + notice, width)
    elif two:
        first = _org_title(state, limits, width)
    else:
        first = ''
    rows = [first, bar_line('5h', *limits['five'], width, now), bar_line('Week', *limits['week'], width, now)]
    if two:
        rows.append(other_org_line(state, width, now))
    return rows


_POOLS = (('five_hour', '5h'), ('weekly', 'Week'), ('month', 'Month'))


def _utc(text):
    """'2026-11-18T13:55:27Z' 转成时间戳；格式不对返回 None。"""
    try:
        return datetime.strptime(text, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def _pools(path, now, with_resets=False):
    try:
        doc = json.loads(path.read_text(encoding='utf-8'))
        usage, fetched = doc['usage'], _num(doc.get('fetched_at'))
        got, resets = {}, {}
        for key, label in _POOLS:
            p = usage.get(key)
            pct = _num(p.get('percent')) if isinstance(p, dict) else None
            if pct is not None:
                reset = _utc(p.get('reset'))
                got[label] = 0 if reset is not None and reset < now else max(0, min(100, round(pct)))
                resets[label] = reset
    except (OSError, ValueError, KeyError, AttributeError, TypeError, RecursionError):
        return None
    # 5h 一行；再加 Week，没有周额度池才用 Month。缺的池不显示
    pools = [(k, got[k]) for k in ('5h', 'Week' if 'Week' in got else 'Month') if k in got]
    if not pools:
        return None
    out = {'pools': pools, 'at': fetched}
    if with_resets:
        out['resets'] = resets
    return out


def _stamp(at):
    """缓存更新时刻写成 '11-18 18:23'（本机时区）；没有或者离谱就返回空串。"""
    try:
        return '' if at is None else time.strftime('%m-%d %H:%M', time.localtime(at))   # localtime(None) 是「现在」，不能放过去
    except (TypeError, ValueError, OverflowError, OSError):
        return ''


def read_helper_limits(now=None, with_resets=False):
    """Grok 和 Kimi 的额度：各是 None 或 {'pools': [(标签, 已用%)…最多两项], 'at': 缓存更新时刻或 None}。
    只读本机文件、不抛异常。with_resets 给派活闸附上重置时刻，默认返回形状不变。"""
    now = time.time() if now is None else now
    return {'grok': _pools(paths.grok_usage_file(), now, with_resets),
            'kimi': _pools(paths.kimi_usage_file(), now, with_resets)}


def _segs(parts, width):
    """把 (颜色, 文字) 若干段裁到、补到正好 width 列，每段单独上色。"""
    out, left = '', width
    for color, text in parts:
        text = clip(text, left)
        left -= dw(text)
        out += (BOLD if color == 'title' else '') + fg('text' if color == 'title' else color) + text + UNBOLD
    return out + ' ' * left + RST


def _half(title, data, width, note=''):
    """一家的三行：标题、5h 行、第二行，各自正好 width 列。note 是标题后面的灰字，放不下就整个不写。"""
    fits = note and 1 + dw(title) + 1 + dw(note) <= width
    rows = [_segs([('title', ' ' + title)] + ([('dim', ' ' + note)] if fits else []), width)]
    if not data:
        return rows + [_segs([('off', ' 暂无数据')], width), _segs([], width)]
    # 一行三样东西，窄了按「百分比 > 标签 > 小进度条」取舍：先压小进度条（可以是 0 格，连前面的空格一起省），再裁标签
    room = max(0, width - 5)                 # 5 列留给百分比 ' %3d%%'
    lab = min(5, max(0, room - 1))           # 标签列宽，前面还有 1 列边距
    n = room - 1 - lab - 1                   # 小进度条格数，<1 就不画
    for label, pct in data['pools']:
        color = _level(pct)
        parts = [('dim', ' ' + pad(label, lab + (n == 0)))]   # 恰好 0 格时标签多占一列，百分比仍贴右
        if n >= 1:
            fill = int(round(n * pct / 100.0))
            parts += [('dim', ' '), (color, '█' * fill), ('off', '░' * (n - fill))]
        rows.append(_segs(parts + [(color, ' %3d%%' % pct)], width))
    return rows + [_segs([], width)] * (3 - len(rows))


def helper_lines(limits, width, now):
    """左下角下半块的 4 行：横线、标题、两行内容；左半 Grok、右半 Kimi。now 目前用不上，重置已在读的时候处理了。"""
    lw = width // 2
    grok, kimi = limits.get('grok'), limits.get('kimi')
    left = _half('Grok', grok, lw, _stamp(grok['at']) if grok else '')
    # 最后一列留空格：写满最后一列再「清到行尾」，有的终端会把最后一个字擦掉；也和 Claude 两条右边留白对齐
    # 老板 11-19：不标「旧」，直接写缓存是什么时候更新的
    right = _half('Kimi', kimi, max(0, width - lw - 1), _stamp(kimi['at']) if kimi else '')
    rule = fg('off') + ' ' + '─' * max(0, width - 2) + ' ' + RST
    return [rule] + [a + b + ' ' for a, b in zip(left, right)]
