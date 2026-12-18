"""认领「转到后台」的会话：识别对话记录末尾 continued-in 行并更新花名册会话 ID。"""; import gzip, json, os, time, zlib; from typing import Optional; from . import paths, roster, status; TAIL, MAX_HOPS, MISS_TTL = 64 * 1024, 5, 5.0; _seen, _miss = {}, {}
def _find_transcript(sid):
    pdir = paths.projects_dir()
    for pat in ('*/%s.jsonl', '*/*/%s.jsonl', '*/%s.jsonl.gz', '*/*/%s.jsonl.gz'):
        hit = next(pdir.glob(pat % sid), None)
        if hit: return hit
    return None
def _read(path, sid) -> Optional[str]:
    if str(path).endswith('.gz'):
        continued = None
        try:
            with gzip.open(str(path), 'rt', encoding='utf-8', errors='replace') as gf:
                for raw in gf:
                    try: rec = json.loads(raw)
                    except (ValueError, RecursionError): continue
                    if isinstance(rec, dict) and rec.get('sessionId') == sid:
                        if rec.get('type') in ('user', 'assistant'): continued = None
                        elif rec.get('type') == 'continued-in' and roster.is_sid(rec.get('continuedInSessionId')): continued = rec['continuedInSessionId']
        except (OSError, EOFError, gzip.BadGzipFile, zlib.error): return None
        return continued
    try:
        with open(str(path), 'rb') as f: f.seek(max(0, f.seek(0, os.SEEK_END) - TAIL)); lines = f.read().split(b'\n')
    except OSError: return None
    for line in reversed(lines):
        try: rec = json.loads(line)
        except (ValueError, RecursionError): continue
        if isinstance(rec, dict) and rec.get('sessionId') == sid:
            if rec.get('type') in ('user', 'assistant'): return None
            if rec.get('type') == 'continued-in' and roster.is_sid(rec.get('continuedInSessionId')): return rec['continuedInSessionId']
    return None
def _next(sid) -> Optional[str]:
    pdir = paths.projects_dir(); gz_key, hit = (pdir, sid, 'gz'), _seen.get(sid); path = hit and hit[0]
    if path and str(path).endswith('.gz') and pdir.is_dir():
        now = time.monotonic()
        if now >= _miss.get(gz_key, 0.0):
            plain = next(pdir.glob('*/%s.jsonl' % sid), None) or next(pdir.glob('*/*/%s.jsonl' % sid), None)
            if plain: path = plain; _miss.pop(gz_key, None)
            else: _miss[gz_key] = now + MISS_TTL
    key = path and status._stat_key(path)
    if not key:
        _seen.pop(sid, None)
        if not pdir.is_dir(): return None
        now = time.monotonic()
        if now < _miss.get((pdir, sid), 0.0): return None
        path = _find_transcript(sid); key = path and status._stat_key(path)
        if not key: _miss[(pdir, sid)] = now + MISS_TTL; return None
        _miss.pop((pdir, sid), None)
        if str(path).endswith('.gz'): _miss[gz_key] = now + MISS_TTL
        else: _miss.pop(gz_key, None)
    if hit and hit[:2] == (path, key): return hit[2]
    got = _read(path, sid); _seen[sid] = (path, key, got); return got
def continued_in(sid) -> Optional[str]:
    last = None
    for _ in range(MAX_HOPS):
        sid = _next(sid)
        if not sid: break
        last = sid
    return last
def find(doc, snap) -> list:
    listed, taken, out = {s.get('sid') for s in snap['all']}, {p.get('sid') for p in doc['people']}, []
    for p in doc['people']:
        sid = p.get('sid')
        if sid and p.get('role') != 'helper' and p.get('engine', 'Claude') == 'Claude' and not (snap['by_sid'].get(sid) or {}).get('alive'):
            new = continued_in(sid)
            if new and new in listed and new not in taken: out.append((p['id'], sid, new)); taken.add(new)
    return out
class _Unchanged(Exception): pass
def adopt(doc, snap) -> list:
    done = []
    def fn(d):
        taken = {p.get('sid') for p in d['people']}
        for pid, old, new in todo:
            p = roster.by_id(d, pid)
            if p and p.get('sid') == old and new not in taken: roster.set_session(d, pid, p.get('session'), new); taken.add(new); done.append((pid, old, new))
        if not done: raise _Unchanged
    try:
        todo = find(doc, snap)
        if todo: roster.update(fn)
        return done
    except (_Unchanged,) + roster.LOAD_ERRORS: return []
