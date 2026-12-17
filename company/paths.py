"""所有文件路径的唯一出处。每次调用都现读环境变量，测试可以随时改。"""
import hashlib
import json
import os
from pathlib import Path

_json_cache = {}


def cached_json(path, parse=None, with_stat=False):
    """按 (st_mtime_ns, st_size) 缓存 JSON 文件解析结果；文件不在或读不了返回 None。"""
    try:
        st = path.stat()
    except OSError:
        return (None, None) if with_stat else None
    key, k = (st.st_mtime_ns, st.st_size), str(path)
    hit = _json_cache.get(k)
    if hit and hit[0] == key:
        return (hit[1], st) if with_stat else hit[1]
    try:
        raw = path.read_text(encoding='utf-8')
    except OSError:
        return (None, None) if with_stat else None
    try:
        val = json.loads(raw)
        if parse is not None:
            val = parse(val)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        val = None
    _json_cache[k] = (key, val)
    return (val, st) if with_stat else val


def stamp_fresh(path: Path, now: float, interval: float, low: float = 0.0) -> bool:
    try:
        return low <= now - path.stat().st_mtime < interval
    except OSError:
        return False


def touch_stamp(path: Path, now: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)
    os.utime(str(path), (now, now))


def repo() -> Path:
    # 从本文件位置推出仓库根，不依赖当前目录
    return Path(__file__).resolve().parent.parent


def data() -> Path:
    # 不能放在任何 git 仓库里：后台会话的当前目录进了仓库，就不许直接改仓库里的文件，汇报会写进 worktree 副本
    return Path(os.environ.get('COMPANY_DATA') or Path.home() / 'agent-company-data')


def roster_file() -> Path:
    return data() / 'roster.json'


def post_file(pid: str) -> Path:
    return data() / 'posts' / (pid + '.md')


def reports_dir(pid: str) -> Path:
    return data() / 'reports' / pid


def decisions_dir() -> Path:
    return data() / 'decisions'


def paiban_key_file() -> Path:
    return Path(os.environ.get('COMPANY_PAIBAN_KEY_FILE') or Path.home() / '.superclaude_paiban_key')


def paiban_url() -> str:
    return (os.environ.get('COMPANY_PAIBAN_URL') or 'https://paiban.example.com').rstrip('/')


def cache_dir() -> Path:
    return data() / 'cache'


def helper_rules_dir() -> Path:
    return data() / 'helper-rules'


def assist_dir() -> Path:
    return cache_dir() / 'assist'


def assist_log() -> Path:
    return data() / 'assist-log.jsonl'


def usage_file() -> Path:
    return Path(os.environ.get('COMPANY_USAGE') or Path.home() / '.claude' / 'statusline-last.json')


def claude_config() -> Path:
    return Path(os.environ.get('COMPANY_CLAUDE_CONFIG') or Path.home() / '.claude.json')


def org_state_file() -> Path:
    return cache_dir() / 'claude-orgs.json'


def agy_usage_file() -> Path:
    return cache_dir() / 'agy-usage.json'


def agy_settings_file() -> Path:
    # 他的 agy 全局设置（默认模型在这里）；只读不写
    return Path(os.environ.get('COMPANY_AGY_SETTINGS') or Path.home() / '.gemini' / 'antigravity-cli' / 'settings.json')


def agy_brain_dir() -> Path:
    return Path(os.environ.get('COMPANY_AGY_BRAIN') or Path.home() / '.gemini' / 'antigravity-cli' / 'brain')


def grok_usage_file() -> Path:
    # Grok 的额度缓存：company/grokusage.py 从 Grok 界面里抄出来写的
    return cache_dir() / 'grok-usage.json'


def projects_dir() -> Path:
    return Path(os.environ.get('COMPANY_PROJECTS') or Path.home() / '.claude' / 'projects')


def starting_file(session_name: str) -> Path:
    # 开工标记：新会话还没有会话 ID 时，靠会话名认出它是谁
    return cache_dir() / 'starting' / (hashlib.sha256(session_name.encode('utf-8')).hexdigest() + '.json')


def claude_settings() -> Path:
    return Path(os.environ.get('COMPANY_CLAUDE_SETTINGS') or Path.home() / '.claude' / 'settings.json')


def agy_home(pid: str) -> Path:
    return data() / 'agy' / pid


def agy_state_dir(pid: str) -> Path:
    return cache_dir() / 'agy' / pid


def mail_dir(pid: str) -> Path:
    return data() / 'mail' / pid


def memory_dir() -> Path:
    return Path(os.environ.get('COMPANY_MEMORY') or (projects_dir() / ''.join(c if c.isalnum() else '-' for c in str(Path.home())) / 'memory'))
