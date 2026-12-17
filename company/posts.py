"""岗位文件和汇报：岗位文件让新会话能接手，汇报第一行是四种状态之一，另供驾驶舱读取最新动态流。"""
import re, time
from pathlib import Path
from typing import Optional
from . import paths, roster, status
STATES = ('做完了', '等回答', '等验收', '卡住了'); SECTIONS = ('负责什么', '不负责什么', '现状', '下一步', '踩过的坑', '关键文件', '量具和命令'); _EMPTY = '（还没写）'
_REPORT_NAME = re.compile(r'(\d{8}-\d{4}(?:\d{2})?)(?:-(.+))?\.md'); _DECOR = re.compile(r'^[\s#*\-\ufeff]+|[\s#*\-\ufeff。.]+$')
_ASK_HEAD = re.compile(r'^\s*(?:#{1,6}\s*|\*\*)要老板定'); _ANY_HEAD = re.compile(r'^\s*(?:#{1,6}\s|\*\*[^*]+\*\*\s*$)'); _LIST_MARK = re.compile(r'^\s*(?:[-*•]\s+|\d+[.、)）]\s*)')
_TABLE_RULE = re.compile(r'^\|[\s:|-]+\|$'); _rep_cache = {}
def asks(body: str) -> list:
    out, listed, on, head = [], [], False, False
    for line in body.split('\n'):
        if _ASK_HEAD.match(line): on = True
        elif on and _ANY_HEAD.match(line): break
        elif on:
            row = line.strip()
            if _TABLE_RULE.match(row):
                if head: out.pop(); listed.pop()
                head = False; continue
            table = len(row) > 1 and row.startswith('|') and row.endswith('|')
            text = ('｜'.join(c.strip() for c in row.strip('|').split('|')) if table else _LIST_MARK.sub('', line)); text = text.replace('**', '').replace('`', '').strip()
            head = False
            if text and text.strip('（）()。. ') not in ('无', '没有', '暂无'):
                out.append(text)
                if table or _LIST_MARK.match(line): listed.append(text)
                head = table
    return listed or out
def ensure_post(person) -> Path:
    f = paths.post_file(person['id'])
    if not f.exists():
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text('# %s 的岗位文件\n\n' % roster.title(person) + ''.join('## %s\n%s\n\n' % (s, _EMPTY) for s in SECTIONS), encoding='utf-8')
    return f
def missing_sections(text: str) -> list:
    body, cur = {}, None
    for line in text.splitlines():
        if line.startswith('## '): cur = line[3:].strip(); body.setdefault(cur, [])
        elif cur is not None: body[cur].append(line)
    return [s for s in SECTIONS if ''.join(body.get(s, [])).replace(_EMPTY, '').strip() == '']
def _order(p: Path): stamp, tail = _REPORT_NAME.fullmatch(p.name).groups(); return stamp.ljust(15, '0'), (int(tail) if tail and tail.isdigit() else 1), (tail or '')
def new_report_path(pid: str, now: Optional[float] = None) -> Path:
    d = paths.reports_dir(pid); d.mkdir(parents=True, exist_ok=True); stamp = time.strftime('%Y%m%d-%H%M%S', time.localtime(now))
    files = [x for x in d.glob(stamp + '*.md') if x.stem[:15] == stamp and _REPORT_NAME.fullmatch(x.name)]
    return (d / (stamp + '.md')) if not files else (d / ('%s-%d.md' % (stamp, max(_order(x)[1] for x in files) + 1)))
def _first_two_lines(p: Path) -> tuple:
    first, summary = '', ''
    with open(str(p), 'r', encoding='utf-8', errors='replace') as f:
        for i, raw in enumerate(f):
            s = (raw.lstrip('\ufeff') if i == 0 else raw).strip()
            if not s: continue
            if not first: first = s
            elif not all(ch in '|-: \t─━' for ch in s):
                summary = re.sub(r'^[#>*\-\s]+', '', s).replace('**', '').replace('`', '').strip()
                if summary: break
    return first, summary
def latest_report(pid: str, with_body: bool = True) -> Optional[dict]:
    d = paths.reports_dir(pid); d_key = status._stat_key(d)
    if d_key is None or not d.is_dir(): return None
    hit = _rep_cache.get(pid)
    if (hit and hit[:2] == (str(d), d_key) and (hit[3] or not with_body or hit[4] is None) and all(status._stat_key(fp) == fk for fp, fk in hit[2])):
        return None if hit[4] is None else (dict(hit[4]) if with_body else dict(hit[4], body=''))
    files = sorted((p for p in d.glob('*.md') if _REPORT_NAME.fullmatch(p.name) and p.is_file()), key=_order); checked = []
    for p in reversed(files):
        try:
            st = p.stat()
            if with_body:
                lines = p.read_text(encoding='utf-8', errors='replace').lstrip('\ufeff').lstrip().split('\n', 1)
                first_raw, body = lines[0], (lines[1] if len(lines) > 1 else ''); summary = next((re.sub(r'^[#>*\-\s]+', '', ln).replace('**', '').replace('`', '').strip()
                                for ln in body.splitlines() if ln.strip() and not all(ch in '|-: \t─━' for ch in ln.strip())), '')
            else: first_raw, summary = _first_two_lines(p); body = ''
        except OSError: continue
        checked.append((p, (st.st_mtime_ns, st.st_size))); first = _DECOR.sub('', first_raw); ok, tail = first in STATES, _REPORT_NAME.fullmatch(p.name).group(2)
        if not ok and tail and not tail.isdigit(): continue
        res = {'path': p, 'mtime': st.st_mtime, 'state': first if ok else None, 'ok': ok, 'body': body, 'summary': summary}
        _rep_cache[pid] = (str(d), d_key, checked, bool(with_body), res); return dict(res)
    _rep_cache[pid] = (str(d), d_key, checked, True, None); return None
def recent_feed(people: list, limit: int = 10) -> list:
    items = []
    for p in people:
        if p.get('role') == 'helper': continue
        rep = latest_report(p['id'], with_body=False)
        if rep and rep.get('mtime'): items.append((float(rep['mtime']), p, rep.get('state') or '汇报', rep.get('summary') or rep['path'].name))
    items.sort(key=lambda x: x[0], reverse=True); return items[:max(0, limit)]
