"""硬盘唯一真值读数：osascript 系统口径 + shutil 真正空闲，cache/disk.json 原子读写与后台限频刷新。
口径约定：GB 统一按十进制 10^9（1_000_000_000 字节，和 macOS Finder / 系统设置一致）；
所有空间阈值（8 GB 提醒、5 GB 告急）都只看 avail（系统口径可用空间）。"""
import errno
import fcntl
import json
import math
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from . import ext, paths

GB = 10 ** 9
WARN_GB = 8
URGENT_GB = 5
WARN_BYTES = WARN_GB * GB
URGENT_BYTES = URGENT_GB * GB
REFRESH_INTERVAL = 60
STALE_SECONDS = 600

OSA_SCRIPT = (
    'ObjC.import("Foundation"); var u=$.NSURL.fileURLWithPath("/"); '
    'var k=$.NSURLVolumeAvailableCapacityForImportantUsageKey; '
    'ObjC.unwrap(u.resourceValuesForKeysError($.NSArray.arrayWithObject(k), null).objectForKey(k))'
)


def disk_file() -> Path:
    return paths.cache_dir() / 'disk.json'


def lock_file() -> Path:
    return paths.cache_dir() / 'disk.lock'


def fail_file() -> Path:
    return paths.cache_dir() / 'disk-fail-at'


def try_file() -> Path:
    return paths.cache_dir() / 'disk-try-at'


def _fmt_gb(num_bytes: int) -> str:
    tenths = max(0, int(num_bytes)) * 10 // GB
    return '%d.%d' % (tenths // 10, tenths % 10)


@contextmanager
def _disk_lock():
    lp = lock_file()
    lp.parent.mkdir(parents=True, exist_ok=True)
    f = open(str(lp), 'a')
    try:
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX)
                break
            except OSError as e:
                if e.errno != errno.EINTR:
                    raise
        yield
    finally:
        f.close()


def _parse_nonneg_int(raw: str) -> Optional[int]:
    s = (raw or '').strip()
    if not re.fullmatch(r'\d+', s):
        return None
    try:
        val = int(s)
    except ValueError:
        return None
    return val


def measure() -> Optional[tuple]:
    """现量一次硬盘：(系统口径可用字节, 真正空着字节)。任一步失败返回 None，绝不编数。"""
    try:
        rc, _, out = ext.osascript_js(OSA_SCRIPT, timeout=5)
    except ext.ExtError:
        return None
    if rc != 0:
        return None
    avail = _parse_nonneg_int(out)
    if avail is None:
        return None
    try:
        free = int(shutil.disk_usage('/').free)
    except (OSError, ValueError, TypeError):
        return None
    if free < 0 or (avail == 0 and free > 0):
        return None
    return avail, free


def _clear_fail_stamps() -> None:
    for fp in (fail_file(), try_file()):
        try:
            fp.unlink(missing_ok=True)
        except OSError:
            pass


def _atomic_write_disk(avail: int, free: int, at: float) -> None:
    p = disk_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    doc = {'avail': int(avail), 'free': int(free), 'at': float(at)}
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix='disk.json.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(doc, f, ensure_ascii=False)
            f.write('\n')
        os.replace(tmp, str(p))
        _clear_fail_stamps()
        try:
            st = p.stat()
            paths._json_cache[str(p)] = ((st.st_mtime_ns, st.st_size), doc)
        except OSError:
            pass
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def read_cached(now: Optional[float] = None) -> Optional[dict]:
    """只读 disk.json，不起子进程、不拿阻塞锁（供任务栏刷新直接调用）。"""
    now_ts = time.time() if now is None else float(now)
    doc = paths.cached_json(disk_file())
    try:
        avail, free, at = doc['avail'], doc['free'], float(doc['at'])
        if isinstance(avail, bool) or isinstance(free, bool) or int(avail) < 0 or int(free) < 0 or not math.isfinite(at):
            return None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return {'avail': int(avail), 'free': int(free), 'at': at, 'age': max(0.0, now_ts - at),
            'stale': (now_ts - at) > STALE_SECONDS or (at - now_ts) > 5.0, 'fresh': True}


def _fallback_reading(at_now: float) -> Optional[dict]:
    old = read_cached(now=at_now)
    if old is None:
        try:
            fp = fail_file()
            if not fp.exists():
                paths.touch_stamp(fp, at_now)
        except OSError:
            pass
        return None
    return dict(old, fresh=False)


def reading(max_age: float = REFRESH_INTERVAL, now: Optional[float] = None) -> Optional[dict]:
    """读数不超过 max_age 秒直接复用；过期或 max_age=0 则阻塞等 disk.lock 现量。写盘 ENOSPC 失败照常返回量出的真值。"""
    max_age_f = float(max_age)
    t0 = time.time() if now is None else float(now)
    if max_age_f > 0:
        cached = read_cached(now=t0)
        if cached is not None and 0 <= t0 - cached['at'] <= max_age_f:
            return cached
        if paths.stamp_fresh(try_file(), t0, REFRESH_INTERVAL):
            return _fallback_reading(t0)
    try:
        with _disk_lock():
            now_in = time.time() if now is None else float(now)
            cached = read_cached(now=now_in)
            if cached is not None:
                if max_age_f > 0 and 0 <= now_in - cached['at'] <= max_age_f:
                    return cached
                if now is None and t0 <= cached['at'] <= now_in + 5.0:
                    return cached
            if max_age_f > 0 and paths.stamp_fresh(try_file(), now_in, REFRESH_INTERVAL):
                return _fallback_reading(now_in)
            try:
                got = measure()
            except Exception:
                got = None
            at_now = time.time() if now is None else float(now)
            if got is not None:
                avail, free = got
                _clear_fail_stamps()
                try:
                    _atomic_write_disk(avail, free, at_now)
                except OSError:
                    pass
                return {
                    'avail': int(avail),
                    'free': int(free),
                    'at': at_now,
                    'age': 0.0,
                    'stale': False,
                    'fresh': True,
                }
            try:
                paths.touch_stamp(try_file(), at_now)
            except OSError:
                pass
            return _fallback_reading(at_now)
    except OSError:
        return _fallback_reading(time.time() if now is None else float(now))


def maybe_refresh(now: Optional[float] = None) -> bool:
    """任务栏后台更新入口：起进程前先打时间戳，不管量成败全机 60 秒最多起一次。"""
    now_ts = time.time() if now is None else float(now)
    cached = read_cached(now=now_ts)
    if cached is not None and -5.0 <= now_ts - cached['at'] <= REFRESH_INTERVAL:
        return False
    lock = paths.cache_dir() / 'disk-refresh.lock'
    stamp = paths.cache_dir() / 'disk-refresh-at'
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(str(lock), 'a') as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            now_in = time.time() if now is None else float(now)
            if paths.stamp_fresh(stamp, now_in, REFRESH_INTERVAL, -5.0):
                return False
            again = read_cached(now=now_in)
            if again is not None and -5.0 <= now_in - again['at'] <= REFRESH_INTERVAL:
                return False
            paths.touch_stamp(stamp, now_in)
            cmd = os.environ.get('COMPANY_DISK_REFRESH')
            argv = shlex.split(cmd) if cmd else [sys.executable, str(paths.repo() / 'bin' / 'superclaude'), '硬盘', '--quiet']
            return bool(argv and ext.start_detached(argv))
    except (OSError, ValueError):
        return False


def alert_text(info: Optional[dict]) -> str:
    """任务栏顶部提醒文案：超过 10 分钟报读数过期；未过期且 avail 低于 8 GB 报只剩 X.X GB；8 GB 及以上或无文件返回空串。"""
    if not isinstance(info, dict) or info.get('at') is None:
        return ''
    hm = time.strftime('%H:%M', time.localtime(float(info['at'])))
    if info.get('stale'):
        return '硬盘读数过期（%s 量）' % hm
    avail = info.get('avail')
    if isinstance(avail, (int, float)) and avail < WARN_BYTES:
        return '硬盘只剩 %s GB（%s 量）' % (_fmt_gb(int(avail)), hm)
    return ''


def current_alert(now: Optional[float] = None) -> str:
    """读取缓存生成任务栏提醒文案；若从开机起连续 >10 分钟量失败仍无 disk.json，报「硬盘读数过期（未量出）」。"""
    now_ts = time.time() if now is None else float(now)
    info = read_cached(now=now_ts)
    if info is not None:
        return alert_text(info)
    try:
        first_fail = fail_file().stat().st_mtime
    except OSError:
        return ''
    if (now_ts - first_fail) > STALE_SECONDS or (first_fail - now_ts) > 5.0:
        return '硬盘读数过期（未量出）'
    return ''


def format_line(info: dict) -> str:
    hms = time.strftime('%H:%M:%S', time.localtime(float(info['at'])))
    return '系统口径可用 %s GB，真正空着 %s GB（%s 量）' % (_fmt_gb(int(info['avail'])), _fmt_gb(int(info['free'])), hms)


def main(quiet: bool = False) -> int:
    res = reading(max_age=0)
    if res is None:
        if not quiet:
            print('硬盘读数测量失败（暂无可用读数）')
        return 1
    if not res.get('fresh', True):
        if not quiet:
            hms = time.strftime('%H:%M:%S', time.localtime(float(res['at'])))
            if res.get('stale'):
                print('硬盘读数过期（上次 %s 量，本次测量失败）' % hms)
            else:
                print('本次测量失败，沿用上次：%s' % format_line(res))
                if res['avail'] < WARN_BYTES:
                    print('提醒：硬盘可用空间低于 %d GB，请及时清理。' % WARN_GB)
        return 1
    if not quiet:
        print(format_line(res))
        if res['avail'] < WARN_BYTES:
            print('提醒：硬盘可用空间低于 %d GB，请及时清理。' % WARN_GB)
    return 0
