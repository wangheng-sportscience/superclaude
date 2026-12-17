"""自检：外部依赖（claude、zellij、额度数据、钩子、花名册）变了，用一句话点名报出来。"""
import json, time
from typing import Optional
from . import agy, ext, paths, roster, status
NEEDED_FLAGS = ('--bg', '--resume', '--name', '--model', '--effort', '--remote-control', 'attach')
AGY_NEEDED_FLAGS = ('--mode', '--remote-control', '--conversation', '--output-format', '--model', '--settings', '--print-timeout'); INTERVAL, USAGE_MAX_AGE = 3600, 12 * 3600
def _agy_problems() -> list:
    out = []
    try:
        rc, _, _ = ext.agy_out(['--version'])
        if rc != 0: raise ext.ExtError('退出码 %d' % rc)
    except ext.ExtError as e: return ['agy 命令起不来：%s' % e]
    try: ahelp = ext.agy_out(['--help'])[1]; out += ['agy --help 里找不到 %s：外包与接替靠它' % f for f in AGY_NEEDED_FLAGS if f not in ahelp]
    except ext.ExtError as e: out.append('agy --help 用不了：%s' % e)
    try: agy.default_model()
    except agy.AgyError as e: out.append(str(e))
    return out
def _hook_installed() -> bool:
    try:
        doc = json.loads(paths.claude_settings().read_text(encoding='utf-8'))
        return any('superclaude card' in h.get('command', '') for g in doc['hooks']['SessionStart'] for h in g.get('hooks', []))
    except (OSError, ValueError, KeyError, TypeError, AttributeError): return False
def run(now=None) -> list:
    now, out = (time.time() if now is None else now), []
    try:
        rc, _ = ext.claude_out(['--version'])
        if rc != 0: raise ext.ExtError('退出码 %d' % rc)
    except ext.ExtError as e: out.append('claude 命令起不来：%s' % e)
    else:
        try: helptext = ext.claude_out(['--help'])[1]; out += ['claude --help 里找不到 %s：后台新开、叫醒、接入会话、总裁办公室连手机靠它' % f for f in NEEDED_FLAGS if f not in helptext]
        except ext.ExtError as e: out.append('claude --help 用不了：%s' % e)
        try: rows = ext.agents(True); out += ['claude agents 的输出少了字段 %s：任务栏靠它认人' % f for f in ('sessionId', 'kind') if any(isinstance(r, dict) and f not in r for r in rows)]
        except ext.ExtError as e: out.append('claude agents --json 用不了：%s' % e)
    try:
        v = ext.zellij_out(['--version'])[1].strip()
        if not v.startswith('zellij 0.44'): out.append('zellij 换了版本（现在 %s，按 0.44 测的）：先跑一遍 tests/gate 再用' % v)
    except ext.ExtError as e: out.append('zellij 起不来：%s' % e)
    doc, roster_err = None, None
    try: doc = roster.load()
    except Exception as e: roster_err = '花名册读不了：%s' % e
    if not (isinstance(doc, dict) and doc.get('engine') == 'Agy'):
        u = paths.usage_file()
        try:
            age = now - u.stat().st_mtime
            if age > USAGE_MAX_AGE: out.append('额度数据 %d 小时没更新（%s）：额度条可能是旧的' % (age // 3600, u))
        except OSError: out.append('额度数据 不在（%s）：额度条可能是旧的' % u)
    if not _hook_installed(): out.append('开工卡钩子没装（%s）：会话开工不知道自己是谁' % paths.claude_settings())
    if roster_err is not None: out.append(roster_err)
    if doc is not None and roster.uses_agy(doc): out += _agy_problems()
    return out
def hints() -> list:
    doc = paths.try_or(lambda: roster.load(), None, Exception)
    if not (isinstance(doc, dict) and roster.uses_agy(doc)): return ['提示（还没人用 agy，不算自检没过）：' + x for x in _agy_problems()]
    if doc.get('engine') != 'Agy': return []
    try:
        if 'not running' in ext.agy_out(['remote-control', 'status'])[1].lower(): return ['提示：手机网页接续空闲会话需运行 `agy remote-control start`（当前常驻守护进程未开启）']
    except ext.ExtError: pass
    return []
def save(problems, now=None) -> None:
    roster._atomic_write(paths.cache_dir() / 'selfcheck.json', json.dumps({'at': time.time() if now is None else now, 'problems': list(problems)}, ensure_ascii=False))
def cached() -> Optional[dict]:
    d = paths.cached_json(paths.cache_dir() / 'selfcheck.json', lambda x: x if isinstance(x, dict) and isinstance(x.get('problems'), list) else None)
    return dict(d) if d else None
def summary() -> str:
    p = (cached() or {}).get('problems') or []; return ('自检没过：%s%s · 运行 superclaude check 看全部' % (p[0], '（共 %d 条）' % len(p) if len(p) > 1 else '')) if p else ''
def maybe_start(now=None) -> bool: return status.maybe_spawn('selfcheck.lock', 'selfcheck-at', INTERVAL, 'COMPANY_SELFCHECK', ['check', '--quiet'], now)
def main(quiet=False) -> int:
    problems, save_err = run(), None
    try: save(problems)
    except OSError as e: save_err = '自检结果写不进缓存：%s' % ' '.join(str(e).splitlines())
    if quiet and save_err:
        try:
            paths.cache_dir().mkdir(parents=True, exist_ok=True)
            with open(str(paths.cache_dir() / 'selfcheck-save.log'), 'a', encoding='utf-8') as f: f.write('%s %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), save_err))
        except OSError: pass
    elif not quiet:
        print('\n'.join(problems) if problems else '自检通过：claude、zellij、开工卡钩子、额度数据、花名册都正常。')
        if save_err: print(save_err)
        for line in hints(): print(line)
    return 1 if problems else 0
