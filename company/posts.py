"""岗位文件和汇报：岗位文件让新会话能接手，汇报第一行是四种状态之一。"""
import re
import time
from pathlib import Path
from typing import Optional

from . import paths, roster, status

STATES = ('做完了', '等回答', '等验收', '卡住了')
SECTIONS = ('负责什么', '不负责什么', '现状', '下一步', '踩过的坑', '关键文件', '量具和命令')
_EMPTY = '（还没写）'
# 按时间起名的才是汇报：日期-时分或时分秒，后面可以带 -2（同一秒的第二份）或 -说明；README.md 之类的不算。
# 带说明的要第一行是状态才算（latest_report 里判），不然是附件
_REPORT_NAME = re.compile(r'(\d{8}-\d{4}(?:\d{2})?)(?:-(.+))?\.md')
_DECOR = re.compile(r'^[\s#*\-\ufeff]+|[\s#*\-\ufeff。.]+$')  # 第一行首尾的 Markdown 记号、BOM、结尾的句号
_ASK_HEAD = re.compile(r'^\s*(?:#{1,6}\s*|\*\*)要老板定')            # 「## 要老板定」小节的标题，几级标题、加粗都认
_ANY_HEAD = re.compile(r'^\s*(?:#{1,6}\s|\*\*[^*]+\*\*\s*$)')
_LIST_MARK = re.compile(r'^\s*(?:[-*•]\s+|\d+[.、)）]\s*)')
_TABLE_RULE = re.compile(r'^\|[\s:|-]+\|$')   # | --- | :-- | 这种分隔线


def asks(body: str) -> list:
    """汇报里「## 要老板定」小节的每一行（一行一件）；没有这一节，或者写的是「无」，返回空表。
    小节里有列表或表格时只算列表行、表格行（前后的说明、补充、表头不是要定的事）；都没有才把每行都算上。"""
    out, listed, on, head = [], [], False, False
    for line in body.split('\n'):
        if _ASK_HEAD.match(line):
            on = True
        elif on and _ANY_HEAD.match(line):   # 下一个标题：这一节完了
            break
        elif on:
            row = line.strip()
            if _TABLE_RULE.match(row):       # 表格的分隔线：它上面那行是表头，不是要定的事
                if head:
                    out.pop()
                    listed.pop()
                head = False
                continue
            table = len(row) > 1 and row.startswith('|') and row.endswith('|')   # 表格一行一件，格子之间换成「｜」
            text = '｜'.join(c.strip() for c in row.strip('|').split('|')) if table else _LIST_MARK.sub('', line)
            text = text.replace('**', '').replace('`', '').strip()
            head = False
            if text and text.strip('（）()。. ') not in ('无', '没有', '暂无'):
                out.append(text)
                if table or _LIST_MARK.match(line):
                    listed.append(text)
                head = table
    return listed or out


def ensure_post(person) -> Path:
    f = paths.post_file(person['id'])
    if not f.exists():
        f.parent.mkdir(parents=True, exist_ok=True)
        text = '# %s 的岗位文件\n\n' % roster.title(person)
        text += ''.join('## %s\n%s\n\n' % (s, _EMPTY) for s in SECTIONS)
        f.write_text(text, encoding='utf-8')
    return f


def missing_sections(text: str) -> list:
    body = {}  # 栏目 -> 标题下到下一个标题之间的内容
    cur = None
    for line in text.splitlines():
        if line.startswith('## '):   # 只认二级标题；### 小标题、代码块里的 # 注释都算内容
            cur = line[3:].strip()
            body.setdefault(cur, [])
        elif cur is not None:
            body[cur].append(line)
    return [s for s in SECTIONS
            if ''.join(body.get(s, [])).replace(_EMPTY, '').strip() == '']


def new_report_path(pid: str, now: Optional[float] = None) -> Path:
    d = paths.reports_dir(pid)
    d.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime('%Y%m%d-%H%M%S', time.localtime(now))
    p = d / (stamp + '.md')
    files = [x for x in d.glob(stamp + '*.md')
             if x.stem[:15] == stamp and _REPORT_NAME.fullmatch(x.name)]
    if not files:
        return p
    n = max(_order(x)[1] for x in files) + 1
    return d / ('%s-%d.md' % (stamp, n))


def _order(p: Path):
    # 同一秒的 -2、-3 要排在原文件后面；纯按文件名排会因为 '-' 小于 '.' 排反
    stamp, tail = _REPORT_NAME.fullmatch(p.name).groups()   # 只到时分的补成 00 秒再比
    return (stamp.ljust(15, '0'), int(tail) if tail and tail.isdigit() else 1, tail or '')


_rep_cache = {}   # pid -> (目录路径, 目录 stat, [(文件, stat)...], 是否含正文, 结果或 None)


def _first_nonblank_line(p: Path) -> str:
    with open(str(p), 'r', encoding='utf-8', errors='replace') as f:
        for i, raw in enumerate(f):
            s = (raw.lstrip('\ufeff') if i == 0 else raw).lstrip()
            if s:
                return s.rstrip('\r\n')
    return ''


def latest_report(pid: str, with_body: bool = True) -> Optional[dict]:
    d = paths.reports_dir(pid)
    d_key = status._stat_key(d)
    if d_key is None or not d.is_dir():
        return None
    hit = _rep_cache.get(pid)
    if (hit and hit[:2] == (str(d), d_key) and (hit[3] or not with_body or hit[4] is None)
            and all(status._stat_key(fp) == fk for fp, fk in hit[2])):
        if hit[4] is None:
            return None
        return dict(hit[4]) if with_body else dict(hit[4], body='')
    files = sorted((p for p in d.glob('*.md') if _REPORT_NAME.fullmatch(p.name) and p.is_file()), key=_order)
    checked = []
    for p in reversed(files):
        try:
            st = p.stat()
            if with_body:
                text = p.read_text(encoding='utf-8', errors='replace')
                lines = text.lstrip('\ufeff').lstrip().split('\n', 1)  # 汇报内容不可控，空文件也不能抛
                first_raw, body = lines[0], (lines[1] if len(lines) > 1 else '')
            else:
                first_raw, body = _first_nonblank_line(p), ''
        except OSError:  # 读的瞬间被删了，当它不存在
            continue
        checked.append((p, (st.st_mtime_ns, st.st_size)))
        first = _DECOR.sub('', first_raw)
        ok = first in STATES
        tail = _REPORT_NAME.fullmatch(p.name).group(2)
        if not ok and tail and not tail.isdigit():   # 带说明的文件名、第一行又不是状态：附件，接着往前找
            continue
        res = {'path': p, 'mtime': st.st_mtime, 'state': first if ok else None, 'ok': ok, 'body': body}
        _rep_cache[pid] = (str(d), d_key, checked, bool(with_body), res)
        return dict(res)
    _rep_cache[pid] = (str(d), d_key, checked, True, None)
    return None
