"""agy 基础模块：可执行文件、默认模型读取、命令行拼装、输出解析与额度刷新。"""
import json
import math
import os
import re
import time
from pathlib import Path

from company import paths


class AgyError(Exception):
    pass


GEMINI = ({'gemini-4-neon-' + x for x in ('low', 'medium', 'high', 'xhigh')}
          | {'gemini-4-carbon-' + x for x in ('low', 'medium', 'high')}
          | {'gemini-4-hydrogen-' + x for x in ('low', 'medium', 'high', 'xhigh')}
          | {'gemini-pro-orchestrator', 'gemini-pro-orchestrator-neon', 'gemini-pro-orchestrator-argon'})
AGY_3P = ({'claude-opus-5-5-' + x for x in ('low', 'medium', 'high')}
          | {'claude-sonnet-5-5-' + x for x in ('low', 'medium', 'high')})
AGY_MODELS = GEMINI | AGY_3P
DEFAULT_MODEL = 'gemini-4-neon-xhigh'   # settings.json 里没选过模型时用它
_ALIASES = {
    'orchestrator': 'gemini-pro-orchestrator',
    'orchestrator-carbon': 'gemini-pro-orchestrator',
    'orchestrator-neon': 'gemini-pro-orchestrator-neon',
    'orchestrator-argon': 'gemini-pro-orchestrator-argon',
}


_GPT_MODEL = re.compile(r'^gpt-[a-z0-9][a-z0-9.-]*$')


def is_agy_model(model) -> bool:
    return isinstance(model, str) and (model in AGY_MODELS or bool(_GPT_MODEL.fullmatch(model)))


def resolve_model(*candidates) -> str:
    for m in candidates:
        if is_agy_model(m):
            return m
    try:
        m_def = default_model()
        if is_agy_model(m_def):
            return m_def
    except AgyError:
        pass
    return DEFAULT_MODEL


def binary() -> str:
    p = os.path.abspath(os.environ.get('COMPANY_AGY') or str(Path.home() / '.local' / 'bin' / 'agy'))
    if not (os.path.isfile(p) and os.access(p, os.X_OK)):
        raise AgyError('找不到 agy：%s' % p)
    return p


def bucket(model) -> str:
    if model in GEMINI:
        return 'gemini'
    if isinstance(model, str) and (model in AGY_3P or bool(_GPT_MODEL.fullmatch(model))):
        return '3p'
    raise AgyError('不认识的模型：%r（额度桶表里没有，不猜）' % (model,))


def default_model() -> str:
    f = paths.agy_settings_file()
    doc = paths.cached_json(f, lambda d: d if isinstance(d, dict) else None)
    if doc is None:
        raise AgyError('读不出 agy 的默认模型：%s' % f)
    raw = doc.get('model')
    if raw in (None, ''):   # 没选过模型（没这个键、null、空串）：只读不改，用代码里的默认
        return DEFAULT_MODEL
    if not isinstance(raw, str):
        raise AgyError('agy 的默认模型不是字符串：%s' % f)
    slug = re.sub(r'\s+', '-', re.sub(r'[()]', '', raw.lower()).strip())
    if slug.startswith('claude-'):
        slug = slug.replace('.', '-')   # 'Claude Opus 5.5 (High)' → 'claude-opus-5-5-high'
    model = _ALIASES.get(slug, slug)
    bucket(model)
    return model


ALLOW_OUTSIDE = '{"allowNonWorkspaceAccess":true}'


def argv(prompt: str, model: str, seconds: int) -> list:
    return [
        binary(), '-p', prompt, '--mode', 'auto', '--remote-control',
        '--output-format', 'json', '--model', model,
        '--print-timeout', '%ds' % max(1, int(seconds)), '--settings', ALLOW_OUTSIDE,
    ]


def env() -> dict:
    e = os.environ.copy()
    e.pop('CLAUDE_CODE_SESSION_ID', None)
    e.pop('ANTIGRAVITY_CONVERSATION_ID', None)
    return e


def _tail(raw: str, err: str) -> str:
    parts = []
    if raw and raw.strip():
        parts.append('stdout 末尾：\n' + raw.strip()[-2000:])
    if err and err.strip():
        parts.append('stderr 末尾：\n' + err.strip()[-2000:])
    return ('\n' + '\n'.join(parts)) if parts else ''


def parse_result(raw: str, err: str, rc: int) -> tuple:
    """解析 agy --output-format json 的输出，返回 (ok, 结果正文或失败说明)。"""
    doc = None
    for line in reversed((raw or '').splitlines()):
        s = line.strip()
        if s.startswith('{'):
            try:
                got = json.loads(s)
            except (ValueError, RecursionError):
                break
            if isinstance(got, dict):
                doc = got
            break
    if doc is None:
        return False, '【没成】输出不是合法 JSON（退出码 %d）%s\n' % (rc, _tail(raw, err))
    denied = doc.get('denied_actions')
    resp = doc.get('response') if isinstance(doc.get('response'), str) else ''
    if denied:
        names = [str(a.get('action') or a if isinstance(a, dict) else a) for a in (denied if isinstance(denied, list) else [denied])]
        msg = '【没成】动作在无头模式下因需人工确认被拒（退出码 %d）：%s\n' % (rc, '、'.join(names))
        if resp.strip():
            msg += '\n——被拦前已输出——\n' + resp.strip() + '\n'
        return False, msg
    if rc != 0:
        detail = doc.get('error') if isinstance(doc.get('error'), str) and doc.get('error').strip() else ''
        return False, '【没成】退出码 %d%s%s\n' % (rc, ('：' + detail.strip()) if detail else '', _tail('', err))
    if doc.get('status') != 'SUCCESS':
        detail = doc.get('error') if isinstance(doc.get('error'), str) else ''
        return False, '【没成】状态是 %r%s%s\n' % (doc.get('status'), ('：' + detail.strip()) if detail.strip() else '', _tail('', err))
    if not resp.strip():
        return False, '【没成】回答为空%s\n' % _tail('', err)
    return True, resp


_USAGE_IDS = {
    'gemini-5h': ('gemini', 'five_hour'),
    'gemini-weekly': ('gemini', 'weekly'),
    '3p-5h': ('3p', 'five_hour'),
    '3p-weekly': ('3p', 'weekly'),
}


def refresh_usage(now=None) -> bool:
    """调 agy usage --json 刷新缓存；失败不动旧文件、返回 False。"""
    from . import ext
    now = time.time() if now is None else now
    try:
        rc, stdout = ext.agy_usage()
    except (AgyError, ext.ExtError):
        return False
    if rc != 0:
        return False
    try:
        groups = json.loads(stdout)['command']['data']['groups']
    except (ValueError, KeyError, TypeError):
        return False
    if not isinstance(groups, list):
        return False
    usage = {'gemini': {}, '3p': {}}
    try:   # 怪数据（超大数、buckets 不是列表……）一律当这次没刷成
        for g in groups:
            for b in (g.get('buckets') or () if isinstance(g, dict) else ()):
                slot = _USAGE_IDS.get(b.get('id')) if isinstance(b, dict) else None
                rem = b.get('remaining_fraction') if slot else None
                if slot and type(rem) in (int, float) and math.isfinite(rem):
                    pct = 100 if rem <= 0 else min(99, max(0, int((1.0 - rem) * 100 + 1e-9)))
                    reset = b.get('reset_time') if isinstance(b.get('reset_time'), str) else None
                    usage[slot[0]][slot[1]] = {'percent': pct, 'reset': reset}
    except Exception:
        return False
    if not usage['gemini'] and not usage['3p']:
        return False
    out = paths.agy_usage_file()
    tmp = out.with_name('%s.%d.tmp' % (out.name, os.getpid()))
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps({'fetched_at': now, 'usage': usage}), encoding='utf-8')
        os.replace(str(tmp), str(out))
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return False
    return True
