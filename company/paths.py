"""所有文件路径的唯一出处。每次调用现读环境变量，附 JSON 文件缓存、文件锁与源码热更新指纹。"""; import errno, fcntl, hashlib, json, os, time; from contextlib import contextmanager; from pathlib import Path; _json_cache = {}; _code_cache = [0.0, 0]
@contextmanager
def file_lock(lp: Path):
    lp.parent.mkdir(parents=True, exist_ok=True); f = open(str(lp), 'a')
    try:
        while True:
            try: fcntl.flock(f, fcntl.LOCK_EX); break
            except OSError as e:
                if e.errno != errno.EINTR: raise
        yield
    finally: f.close()
def read_json(path, default=None):
    try: return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError, RecursionError): return default
def silent(fn, err=OSError):
    try: return fn()
    except err: return None
def try_or(fn, default=None, err=OSError):
    try: return fn()
    except err: return default
def cached_json(path, parse=None, with_stat=False):
    try: st = path.stat()
    except OSError: return (None, None) if with_stat else None
    key, k = (st.st_mtime_ns, st.st_size, st.st_ino), str(path); hit = _json_cache.get(k)
    if hit and hit[0] == key: return (hit[1], st) if with_stat else hit[1]
    try: raw = path.read_text(encoding='utf-8')
    except OSError: return (None, None) if with_stat else None
    try:
        val = json.loads(raw)
        if parse is not None: val = parse(val)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError): val = None
    _json_cache[k] = (key, val); return (val, st) if with_stat else val
def stamp_fresh(path: Path, now: float, interval: float, low: float = 0.0) -> bool:
    try: return low <= now - path.stat().st_mtime < interval
    except OSError: return False
def touch_stamp(path: Path, now: float) -> None: path.parent.mkdir(parents=True, exist_ok=True); path.touch(exist_ok=True); os.utime(str(path), (now, now))
def repo() -> Path: return Path(__file__).resolve().parent.parent
def code_mtime(force: bool = False) -> int:
    now = time.monotonic()
    if not force and _code_cache[1] and now - _code_cache[0] < 2.0: return _code_cache[1]
    root = repo(); files = [root / 'bin' / 'superclaude', *(root / 'company').glob('*.py')]; mt = max((f.stat().st_mtime_ns for f in files if f.exists()), default=0); _code_cache[0], _code_cache[1] = now, mt; return mt
BOOT_CODE_MTIME = code_mtime(force=True)
def code_updated(since: int = 0) -> bool: base = since or BOOT_CODE_MTIME; return os.environ.get('COMPANY_NO_HOT_RELOAD') != '1' and base > 0 and code_mtime() > base
def data() -> Path: return Path(os.environ.get('COMPANY_DATA') or Path.home() / 'agent-company-data')
def roster_file() -> Path: return data() / 'roster.json'
def post_file(pid: str) -> Path: return data() / 'posts' / (pid + '.md')
def reports_dir(pid: str) -> Path: return data() / 'reports' / pid
def decisions_dir() -> Path: return data() / 'decisions'
def paiban_key_file() -> Path: return Path(os.environ.get('COMPANY_PAIBAN_KEY_FILE') or Path.home() / '.superclaude_paiban_key')
def paiban_url() -> str: return (os.environ.get('COMPANY_PAIBAN_URL') or 'https://paiban.example.com').rstrip('/')
def cache_dir() -> Path: return data() / 'cache'
def helper_rules_dir() -> Path: return data() / 'helper-rules'
def assist_dir() -> Path: return cache_dir() / 'assist'
def assist_log() -> Path: return data() / 'assist-log.jsonl'
def usage_file() -> Path: return Path(os.environ.get('COMPANY_USAGE') or Path.home() / '.claude' / 'statusline-last.json')
def claude_config() -> Path: return Path(os.environ.get('COMPANY_CLAUDE_CONFIG') or Path.home() / '.claude.json')
def org_state_file() -> Path: return cache_dir() / 'claude-orgs.json'
def agy_usage_file() -> Path: return cache_dir() / 'agy-usage.json'
def agy_settings_file() -> Path: return Path(os.environ.get('COMPANY_AGY_SETTINGS') or Path.home() / '.gemini' / 'antigravity-cli' / 'settings.json')
def agy_brain_dir() -> Path: return Path(os.environ.get('COMPANY_AGY_BRAIN') or Path.home() / '.gemini' / 'antigravity-cli' / 'brain')
def agy_transcript_file(sid: str) -> Path: return agy_brain_dir() / sid / '.system_generated' / 'logs' / 'transcript.jsonl'
def grok_usage_file() -> Path: return cache_dir() / 'grok-usage.json'
def projects_dir() -> Path: return Path(os.environ.get('COMPANY_PROJECTS') or Path.home() / '.claude' / 'projects')
def starting_file(session_name: str) -> Path: return cache_dir() / 'starting' / (hashlib.sha256(session_name.encode('utf-8')).hexdigest() + '.json')
def claude_settings() -> Path: return Path(os.environ.get('COMPANY_CLAUDE_SETTINGS') or Path.home() / '.claude' / 'settings.json')
def agy_home(pid: str) -> Path: return data() / 'agy' / pid
def agy_state_dir(pid: str) -> Path: return cache_dir() / 'agy' / pid
def mail_dir(pid: str) -> Path: return data() / 'mail' / pid
def memory_dir() -> Path: return Path(os.environ.get('COMPANY_MEMORY') or (projects_dir() / ''.join(c if c.isalnum() else '-' for c in str(Path.home())) / 'memory'))
