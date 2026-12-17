"""硬盘唯一真值读数（十进制 10^9 GB，阈值只看系统口径 avail）：osascript + shutil，cache/disk.json 原子读写与限频刷新。"""
import errno, fcntl, json, math, os, re, shlex, shutil, sys, tempfile, time
from contextlib import contextmanager
from pathlib import Path
from typing import Optional
from . import ext, paths
GB, WARN_GB, URGENT_GB = 10 ** 9, 8, 5; WARN_BYTES, URGENT_BYTES = WARN_GB * GB, URGENT_GB * GB; REFRESH_INTERVAL, STALE_SECONDS = 60, 600
OSA_SCRIPT = ('ObjC.import("Foundation"); var u=$.NSURL.fileURLWithPath("/"); ' 'var k=$.NSURLVolumeAvailableCapacityForImportantUsageKey; '
              'ObjC.unwrap(u.resourceValuesForKeysError($.NSArray.arrayWithObject(k), null).objectForKey(k))')
def disk_file() -> Path: return paths.cache_dir() / 'disk.json'
def lock_file() -> Path: return paths.cache_dir() / 'disk.lock'
def fail_file() -> Path: return paths.cache_dir() / 'disk-fail-at'
def try_file() -> Path: return paths.cache_dir() / 'disk-try-at'
def _fmt_gb(num_bytes: int) -> str: t = max(0, int(num_bytes)) * 10 // GB; return '%d.%d' % (t // 10, t % 10)
@contextmanager
def _disk_lock():
    lp = lock_file(); lp.parent.mkdir(parents=True, exist_ok=True); f = open(str(lp), 'a')
    try:
        while True:
            try: fcntl.flock(f, fcntl.LOCK_EX); break
            except OSError as e:
                if e.errno != errno.EINTR: raise
        yield
    finally: f.close()
def measure() -> Optional[tuple]:
    try:
        rc, _, out = ext.osascript_js(OSA_SCRIPT, timeout=5); s = (out or '').strip() if rc == 0 else ''; avail = int(s) if re.fullmatch(r'\d+', s) else None
        free = int(shutil.disk_usage('/').free) if avail is not None else -1
    except (ext.ExtError, OSError, ValueError, TypeError): return None
    return None if (avail is None or free < 0 or (avail == 0 and free > 0)) else (avail, free)
def _clear_fail_stamps() -> None:
    for fp in (fail_file(), try_file()): paths.silent(lambda: fp.unlink(missing_ok=True))
def _atomic_write_disk(avail: int, free: int, at: float) -> None:
    p, doc = disk_file(), {'avail': int(avail), 'free': int(free), 'at': float(at)}; p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix='disk.json.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f: f.write(json.dumps(doc, ensure_ascii=False) + '\n')
        os.replace(tmp, str(p)); _clear_fail_stamps()
        try: st = p.stat(); paths._json_cache[str(p)] = ((st.st_mtime_ns, st.st_size, st.st_ino), doc)
        except OSError: pass
    except BaseException:
        if os.path.exists(tmp): os.unlink(tmp)
        raise
def read_cached(now: Optional[float] = None) -> Optional[dict]:
    now_ts, doc = (time.time() if now is None else float(now)), paths.cached_json(disk_file())
    try:
        avail, free, at = doc['avail'], doc['free'], float(doc['at'])
        if isinstance(avail, bool) or isinstance(free, bool) or int(avail) < 0 or int(free) < 0 or not math.isfinite(at): return None
    except (KeyError, TypeError, ValueError, OverflowError): return None
    return {'avail': int(avail), 'free': int(free), 'at': at, 'age': max(0.0, now_ts - at), 'stale': (now_ts - at) > STALE_SECONDS or (at - now_ts) > 5.0, 'fresh': True}
def _fallback_reading(at_now: float) -> Optional[dict]:
    old = read_cached(now=at_now)
    if old is not None: return dict(old, fresh=False)
    try:
        if not fail_file().exists(): paths.touch_stamp(fail_file(), at_now)
    except OSError: pass
    return None
def reading(max_age: float = REFRESH_INTERVAL, now: Optional[float] = None) -> Optional[dict]:
    max_age_f, t0 = float(max_age), (time.time() if now is None else float(now))
    if max_age_f > 0:
        cached = read_cached(now=t0)
        if cached is not None and 0 <= t0 - cached['at'] <= max_age_f: return cached
        if paths.stamp_fresh(try_file(), t0, REFRESH_INTERVAL): return _fallback_reading(t0)
    try:
        with _disk_lock():
            now_in = time.time() if now is None else float(now); cached = read_cached(now=now_in)
            if cached is not None and ((max_age_f > 0 and 0 <= now_in - cached['at'] <= max_age_f) or (now is None and t0 <= cached['at'] <= now_in + 5.0)): return cached
            if max_age_f > 0 and paths.stamp_fresh(try_file(), now_in, REFRESH_INTERVAL): return _fallback_reading(now_in)
            got = paths.try_or(lambda: measure(), None, Exception); at_now = time.time() if now is None else float(now)
            if got is not None:
                _clear_fail_stamps(); paths.silent(lambda: _atomic_write_disk(got[0], got[1], at_now))
                return {'avail': int(got[0]), 'free': int(got[1]), 'at': at_now, 'age': 0.0, 'stale': False, 'fresh': True}
            paths.silent(lambda: paths.touch_stamp(try_file(), at_now)); return _fallback_reading(at_now)
    except OSError: return _fallback_reading(time.time() if now is None else float(now))
def maybe_refresh(now: Optional[float] = None) -> bool:
    now_ts = time.time() if now is None else float(now); cached = read_cached(now=now_ts)
    if cached is not None and -5.0 <= now_ts - cached['at'] <= REFRESH_INTERVAL: return False
    lock, stamp = paths.cache_dir() / 'disk-refresh.lock', paths.cache_dir() / 'disk-refresh-at'
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(str(lock), 'a') as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB); now_in = time.time() if now is None else float(now); again = read_cached(now=now_in)
            if paths.stamp_fresh(stamp, now_in, REFRESH_INTERVAL, -5.0) or (again is not None and -5.0 <= now_in - again['at'] <= REFRESH_INTERVAL): return False
            paths.touch_stamp(stamp, now_in); cmd = os.environ.get('COMPANY_DISK_REFRESH')
            argv = shlex.split(cmd) if cmd else [sys.executable, str(paths.repo() / 'bin' / 'superclaude'), '硬盘', '--quiet']; return bool(argv and ext.start_detached(argv))
    except (OSError, ValueError): return False
def alert_text(info: Optional[dict]) -> str:
    if not isinstance(info, dict) or info.get('at') is None: return ''
    hm = time.strftime('%H:%M', time.localtime(float(info['at'])))
    if info.get('stale'): return '硬盘读数过期（%s 量）' % hm
    avail = info.get('avail'); return ('硬盘只剩 %s GB（%s 量）' % (_fmt_gb(int(avail)), hm)) if isinstance(avail, (int, float)) and avail < WARN_BYTES else ''
def current_alert(now: Optional[float] = None) -> str:
    now_ts = time.time() if now is None else float(now); info = read_cached(now=now_ts)
    if info is not None: return alert_text(info)
    try: first_fail = fail_file().stat().st_mtime; return '硬盘读数过期（未量出）' if ((now_ts - first_fail) > STALE_SECONDS or (first_fail - now_ts) > 5.0) else ''
    except OSError: return ''
def format_line(info: dict) -> str:
    return '系统口径可用 %s GB，真正空着 %s GB（%s 量）' % ( _fmt_gb(int(info['avail'])), _fmt_gb(int(info['free'])), time.strftime('%H:%M:%S', time.localtime(float(info['at']))))
def main(quiet: bool = False) -> int:
    res = reading(max_age=0)
    if res is None:
        if not quiet: print('硬盘读数测量失败（暂无可用读数）')
        return 1
    if not res.get('fresh', True):
        if not quiet:
            hms = time.strftime('%H:%M:%S', time.localtime(float(res['at'])))
            print('硬盘读数过期（上次 %s 量，本次测量失败）' % hms if res.get('stale') else ('本次测量失败，沿用上次：%s' % format_line(res)))
            if not res.get('stale') and res['avail'] < WARN_BYTES: print('提醒：硬盘可用空间低于 %d GB，请及时清理。' % WARN_GB)
        return 1
    if not quiet:
        print(format_line(res))
        if res['avail'] < WARN_BYTES: print('提醒：硬盘可用空间低于 %d GB，请及时清理。' % WARN_GB)
    return 0
