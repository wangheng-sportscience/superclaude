"""认领「转到后台」的会话：在窗口里按 ← 之后会话 ID 变了、名字不变，Claude Code 在原会话对话记录末尾追加一行
{"type": "continued-in", "sessionId": <原 ID>, "continuedInSessionId": <新 ID>}。只认这一行，不靠名字，把花名册改指新 ID。"""
import gzip
import json
import os
import time
import zlib
from typing import Optional

from . import paths, roster, status

TAIL = 64 * 1024   # 那一行是原会话写下的最后内容之一，读末尾这么多就够
MAX_HOPS = 5       # 新会话又被转了一次，它自己的记录里也有这一行：最多顺这么多次
MISS_TTL = 5.0     # 「没找到对话记录」的短缓存秒数，避免十几个任务栏每秒重扫目录
# 会话 ID -> (对话记录文件, (修改时间, 大小), 读出的下一个会话 ID)。任务栏每秒刷新：找到过的文件没变就不重找、不重读。
_seen = {}
_miss = {}


def _find_transcript(sid):
    pdir = paths.projects_dir()
    return (next(pdir.glob('*/%s.jsonl' % sid), None)
            or next(pdir.glob('*/*/%s.jsonl' % sid), None)
            or next(pdir.glob('*/%s.jsonl.gz' % sid), None)
            or next(pdir.glob('*/*/%s.jsonl.gz' % sid), None))


def _read(path, sid) -> Optional[str]:
    """对话记录末尾 sessionId 是 sid 的最后一行 continued-in 接到的会话 ID。读不了、坏行、字段不对都当没有这一行。
    倒着读，先碰到它自己的 user/assistant 行就是没有：转走之后原会话又被 --resume 接着聊过，那一行作废，
    不然它一停，花名册就被拽回转走的那份旧分叉。"""
    if str(path).endswith('.gz'):
        continued = None
        try:
            with gzip.open(str(path), 'rt', encoding='utf-8', errors='replace') as gf:
                for raw in gf:
                    try:
                        rec = json.loads(raw)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(rec, dict) or rec.get('sessionId') != sid:
                        continue
                    if rec.get('type') in ('user', 'assistant'):
                        continued = None
                    elif rec.get('type') == 'continued-in' and roster.is_sid(rec.get('continuedInSessionId')):
                        continued = rec['continuedInSessionId']
        except (OSError, EOFError, gzip.BadGzipFile, zlib.error):
            return None
        return continued
    try:
        with open(str(path), 'rb') as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - TAIL))
            lines = f.read().split(b'\n')
    except OSError:
        return None
    for line in reversed(lines):
        try:
            rec = json.loads(line)
        except (ValueError, RecursionError):
            continue   # 空行、最前面读了半截的那行
        if not isinstance(rec, dict) or rec.get('sessionId') != sid:
            continue
        if rec.get('type') in ('user', 'assistant'):
            return None
        if rec.get('type') == 'continued-in' and roster.is_sid(rec.get('continuedInSessionId')):
            return rec['continuedInSessionId']
    return None


def _next(sid) -> Optional[str]:
    pdir = paths.projects_dir()
    gz_key = (pdir, sid, 'gz')
    hit = _seen.get(sid)
    path = hit and hit[0]
    if path and str(path).endswith('.gz') and pdir.is_dir():
        now = time.monotonic()
        if now >= _miss.get(gz_key, 0.0):
            plain = next(pdir.glob('*/%s.jsonl' % sid), None) or next(pdir.glob('*/*/%s.jsonl' % sid), None)
            if plain:
                path = plain
                _miss.pop(gz_key, None)
            else:
                _miss[gz_key] = now + MISS_TTL
    key = path and status._stat_key(path)
    if not key:   # 第一次看这个会话，或者文件不在原处了：重新找（含 .jsonl.gz 和二级归档目录）
        if hit:
            _seen.pop(sid, None)
        if not pdir.is_dir():
            return None
        now = time.monotonic()
        if now < _miss.get((pdir, sid), 0.0):
            return None
        path = _find_transcript(sid)
        key = path and status._stat_key(path)
        if not key:
            _miss[(pdir, sid)] = now + MISS_TTL
            return None
        _miss.pop((pdir, sid), None)
        if str(path).endswith('.gz'):
            _miss[gz_key] = now + MISS_TTL
        else:
            _miss.pop(gz_key, None)
    if hit and hit[:2] == (path, key):
        return hit[2]
    got = _read(path, sid)
    _seen[sid] = (path, key, got)
    return got


def continued_in(sid) -> Optional[str]:
    """顺着 continued-in 找到最后接到的会话 ID；一次都没接过返回 None。"""
    last = None
    for _ in range(MAX_HOPS):
        sid = _next(sid)
        if not sid:
            break
        last = sid
    return last


def find(doc, snap) -> list:
    """要认领的 (编号, 旧会话 ID, 新会话 ID)。只看 sid 不在跑的 Claude 会话；接到的会话要在快照里（不论状态），又没被花名册上的人占着。"""
    listed = {s.get('sid') for s in snap['all']}
    taken = {p.get('sid') for p in doc['people']}
    out = []
    for p in doc['people']:
        sid = p.get('sid')
        if not sid or p.get('role') == 'helper' or p.get('engine', 'Claude') != 'Claude' or (snap['by_sid'].get(sid) or {}).get('alive'):
            continue
        new = continued_in(sid)
        if new and new in listed and new not in taken:
            out.append((p['id'], sid, new))
            taken.add(new)
    return out


class _Unchanged(Exception):
    """锁里再看，都已经被别的进程认领过了：不写花名册。写了内容也一样，但会冲掉 .bak、让十几个任务栏都以为花名册变了。"""


def adopt(doc, snap) -> list:
    """把 find 找到的写进花名册，返回实际改了的那些。在锁里再确认一次：sid 还是旧的、新的没被人占着。
    读写花名册出错不抛，返回空列表：任务栏不能因为它退出，call 照常往下走。"""
    done = []

    def fn(d):
        taken = {p.get('sid') for p in d['people']}
        for pid, old, new in todo:
            p = roster.by_id(d, pid)
            if p and p.get('sid') == old and new not in taken:
                roster.set_session(d, pid, p.get('session'), new)   # 会话名不变，旧 ID 进 old_sids
                taken.add(new)
                done.append((pid, old, new))
        if not done:
            raise _Unchanged
    try:
        todo = find(doc, snap)
        if todo:
            roster.update(fn)
        return done
    except (_Unchanged,) + roster.LOAD_ERRORS:
        return []
