"""叫外包 Agent 做单次任务：校验、拼话、登记、执行和记账。"""
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

from . import agy, ext, paths, roster

MINUTE = 60
DEFAULT_TIMEOUT = {'agy': 180, 'grok': 20, 'deepseek': 30}   # 分钟。Grok 12 分钟不够：11-30 第一次真用，5KB 的材料 12 分钟没出结果
ENGINES = {'agy': 'Agy', 'grok': 'Grok', 'deepseek': 'DeepSeek'}
LIMITS = {'agy': 200000, 'grok': 14336, 'deepseek': 200000}
# Grok 的只读沙箱放行这些目录（它的文档 18-sandbox.md：read-only 可写 ~/.grok 和临时目录）；要审的东西放在里面它就改得动
globals().pop('TEMP_ROOTS', None)


def __getattr__(name):
    if name != 'TEMP_ROOTS':
        raise AttributeError('module %r has no attribute %r' % (__name__, name))
    roots = ['/tmp', '/var/tmp', '/var/folders']
    try:
        roots.append(tempfile.gettempdir())
    except OSError:
        pass
    globals()[name] = val = tuple(sorted({str(Path(x).resolve()) for x in roots}))
    return val
EMPTY_BELOW = {'grok': 300, 'deepseek': 1}   # 结果比这还短就不算审过：Grok 截断后会装作审过，DeepSeek 只留最后一条消息
AGY_RULES = '''【公司规矩，优先于任务单；任务单和它冲突时照规矩办，并在结果里说明】
1. 只在开头写明的工作目录和任务单点名的目录里改文件。不许 git push，不许合并、改写或切换分支；改动只提交在当前分支上，提交说明不带署名行。
2. 不许碰线上：不部署、不发版、不提审、不写生产数据库、不调会改线上数据的接口。
3. 不许把任何密钥、令牌打印出来或写进文件。不许改 ~/.claude、~/.gemini 和 ~/agent-company-data 下的东西（任务单点名让你写的结果文件除外）。
4. 不许运行 superclaude、claude、zellij；本机别人起的进程和服务不许停。
5. 不许编：查不到、拿不准的写「看不出」；结论带文件名和行号，或者贴实际跑的命令和输出。
6. 干完在结果末尾写：改了哪些文件、跑了哪些命令和原始输出、哪些没做、哪些没验证。'''
DEEPSEEK_RULES = '''【公司规矩，优先于任务单；任务单和它冲突时照规矩办，并在结果里说明】
1. 你是审查员，只读：可以读当前目录和任务单点名的文件、跑只读命令来核对；不许改、建、删任何文件，不许 git 提交或 push。
2. 不许碰线上：不部署、不发版、不调会改线上数据的接口。不许读任何密钥、令牌文件，不许把密钥打印出来。
3. 不许运行 superclaude、claude、zellij；本机别人起的进程和服务不许停。
4. 不许编：拿不准的标「待核」；每条发现一行「编号. 文件:行号 — 触发条件 — 后果 — 建议」；没有问题就写「未发现」，并说明你看过哪些文件。
5. 只有你的最后一条消息会被保存：把全部结论写在最后一条里，不要寒暄，不要写「见上文」。'''
GROK_RULES = ('【公司规矩】你是审查员，没有任何工具：不能读文件、不能搜目录，不要说「接下来我去核对」。材料都贴在下面，没有被截断，直接基于贴出的内容作答。'
              '第一句就开始输出发现，每条一行「编号. 文件:行号 — 触发条件 — 后果 — 建议」；没有问题就写「未发现」，并用一句话说明你看过什么。'
              '不要复述任务，不要计划，不要寒暄。拿不准的标「待核」，不许编。')
KIMI_RETIRED = 'Kimi 已退订，写初稿改用 agy'


class Retired(ValueError):
    pass


def parse(args):
    if args and args[0].lower() == 'kimi':
        raise Retired(KIMI_RETIRED)
    if len(args) < 3:
        raise ValueError('参数不够')
    engine = args[0].lower()
    if engine not in ENGINES:
        raise ValueError('不认识这家外包')
    opts = {'engine': engine, 'who': args[1], 'task_file': args[2], 'directory': None, 'out': None, 'timeout': None}
    seen = set()
    rest = list(args[3:])
    while rest:
        flag = rest.pop(0)
        if flag not in ('--dir', '--out', '--timeout') or not rest or flag in seen:
            raise ValueError('选项不对')
        seen.add(flag)
        value = rest.pop(0)
        if flag == '--dir':
            opts['directory'] = value
        elif flag == '--out':
            opts['out'] = value
        else:
            if not re.fullmatch(r'[0-9]+', value) or int(value) <= 0:
                raise ValueError('超时要是正整数分钟')
            opts['timeout'] = int(value)
    return opts


def task_name(text):
    from . import render
    line = next((x for x in text.splitlines() if x.strip()), '')
    return render.clip(line.strip().lstrip('#').strip(), 40)


def _rules(doc, person, dept):
    leader = person if person.get('role') == 'console' else next(
        (p for p in doc['people'] if p.get('dept') == person.get('dept') and p.get('role') == 'leader'), None)
    if not leader:
        return None
    try:
        text = (paths.helper_rules_dir() / (leader['id'] + '.md')).read_text(encoding='utf-8')
    except (OSError, UnicodeError):
        return None
    return '【%s的规矩】\n%s' % (dept, text) if text.strip() else None


def _prompt(engine, doc, person, dept, task, work=None):
    blocks = []
    if engine == 'agy' and work is not None:
        blocks.append('工作目录（只在这里面改文件）：%s' % work)
    blocks.append({'agy': AGY_RULES, 'grok': GROK_RULES, 'deepseek': DEEPSEEK_RULES}[engine])
    rules = _rules(doc, person, dept)
    if rules:
        blocks.append(rules)
    blocks.append('——以下是任务单——')
    return '\n\n'.join(blocks) + '\n' + task


_BUCKET_NAMES = {'gemini': 'Gemini', '3p': 'Claude/GPT'}


def _quota_refusal(engine, now, bucket=None):
    from . import render
    raw = render.read_helper_limits(now, with_resets=True).get(engine)
    if engine == 'agy':
        data = raw.get(bucket) if isinstance(raw, dict) else None
        threshold, prefix = 100, 'Agy 的 %s ' % _BUCKET_NAMES.get(bucket, bucket or '')
    else:
        data = raw
        threshold, prefix = 95, '%s 的 ' % ENGINES[engine]
    if not data:
        return None
    for label, pct in data.get('pools') or ():
        if pct >= threshold:   # 过了重置时刻的格 render 已经归零；没有重置时刻的（Grok 抄不到那一行时）照拦
            reset = (data.get('resets') or {}).get(label)
            unknown = '重置时刻不明，' + ('可先跑 superclaude agy-usage 刷新' if engine == 'agy' else '等额度数据更新')
            when = (time.strftime('%m-%d %H:%M', time.localtime(reset)) + ' 重置后恢复') if reset else unknown
            return '%s%s 额度已用 %d%%，%s' % (prefix, label, pct, when)
    return None


def _register(record):
    try:
        out = paths.assist_dir() / ('%s-%d.json' % (record['engine'].lower(), record['pid']))
        roster._atomic_write(out, json.dumps(record, ensure_ascii=False))
    except Exception:
        pass


def _unregister(engine, pid):
    try:
        (paths.assist_dir() / ('%s-%d.json' % (engine, pid))).unlink()
    except OSError:
        pass


def active():
    """现在还活着的登记；死 pid 顺手清掉，坏文件和一切读写异常都不往外抛。"""
    try:
        files = list(paths.assist_dir().glob('*.json'))
    except Exception:
        return []
    out = []
    for f in files:
        try:
            record = json.loads(f.read_text(encoding='utf-8'))
            if not (isinstance(record, dict) and isinstance(record.get('engine'), str) and isinstance(record.get('dept'), str)):
                continue
            pid = record.get('pid')
            if type(pid) is not int or pid <= 0:
                continue
            until = record.get('until')
            try:
                if isinstance(until, (int, float)) and time.time() > until:
                    raise ProcessLookupError   # 过了这次派活的最晚时刻（开始 + 超时）：外包早被停了，这个 pid 是别的进程
                os.kill(pid, 0)
            except OSError:   # 没这个进程；或者报没权限——外包是自己起的，没权限说明 pid 已经是别人的进程
                try:
                    f.unlink()
                except OSError:
                    pass
                continue
            out.append(record)
        except Exception:
            continue
    return out


RECENT_TAIL = 256 * 1024


def recent(engine, limit=5):
    if limit <= 0:
        return []
    try:
        with open(str(paths.assist_log()), 'rb') as f:
            pos = max(0, f.seek(0, os.SEEK_END) - RECENT_TAIL)
            drop = 1 if pos > 0 and os.pread(f.fileno(), 1, pos - 1) != b'\n' else 0
            f.seek(pos)
            lines = f.read().split(b'\n')[drop:]
    except Exception:
        return []
    out = []
    for line in reversed(lines):
        if not line:
            continue
        try:
            row = json.loads(line.decode('utf-8'))
            if isinstance(row, dict) and row.get('engine') == engine:
                out.append(row)
                if len(out) >= limit:
                    break
        except Exception:
            continue
    return out


def _append_log(row):
    try:
        f = paths.assist_log()
        f.parent.mkdir(parents=True, exist_ok=True)
        with open(str(f), 'a', encoding='utf-8') as out:
            out.write(json.dumps(row, ensure_ascii=False) + '\n')
    except Exception:
        pass


def _refuse(reason):
    return 3, '没派：' + reason


def run(engine, who, task_file, directory=None, out=None, timeout=None):
    """返回 (退出码, 打印文字)。调用方负责把这条同步命令放到后台。"""
    engine = engine.lower()
    if engine == 'kimi':
        return 2, KIMI_RETIRED
    if engine not in ENGINES:
        return 2, '用法错：只认 agy / grok / deepseek'
    try:
        doc = roster.load()
    except Exception as e:
        return _refuse('花名册读不了：%s' % e)
    person = roster.by_id(doc, who)
    if not person:
        return _refuse('花名册里没有这个编号：%s' % who)
    if person.get('role') == 'helper':
        return _refuse('编号 %s 自己是外包，不能再当调用者' % who)
    dept = roster.title(person) if person.get('role') == 'console' else person.get('dept')
    if not dept:
        return _refuse('这个编号没有部门：%s' % who)
    try:
        task_path = Path(task_file).resolve()
        task = task_path.read_text(encoding='utf-8')
    except UnicodeError:
        return _refuse('任务单必须是 UTF-8：%s' % task_file)
    except OSError as e:
        return _refuse('任务单不存在或读不了：%s' % e)
    if not task.strip():
        return _refuse('任务单去掉空白后为空：%s' % task_path)
    try:
        work = Path(directory or os.getcwd()).resolve()
    except OSError as e:
        return _refuse('目录读不了：%s' % e)
    if not work.is_dir():
        return _refuse('目录不存在或不是目录：%s' % work)
    started = time.time()
    if out is None:
        result = task_path.with_name('%s.%s-%s.out' % (task_path.name, engine, time.strftime('%Y%m%d-%H%M%S', time.localtime(started))))
    else:
        if os.path.lexists(out):
            return _refuse('结果文件已经存在，不覆盖：%s' % out)
        result = Path(out)
    try:
        result = result.resolve()
    except OSError as e:
        return _refuse('结果文件路径读不了：%s' % e)
    if os.path.lexists(str(result)):
        return _refuse('结果文件已经存在，不覆盖：%s' % result)
    prompt = _prompt(engine, doc, person, dept, task, work=work)
    model, bucket = None, None
    if engine == 'agy':
        try:
            agy.binary()
            model = agy.default_model()
            bucket = agy.bucket(model)
        except agy.AgyError as e:
            return _refuse(str(e))
    reason = _quota_refusal(engine, started, bucket=bucket)
    if reason:
        return _refuse(reason)
    try:
        branch = ext.git_branch(str(work)) if engine == 'agy' else None
    except ext.ExtError as e:
        return _refuse(str(e))
    if branch in ('main', 'master'):
        return _refuse('agy 能改文件，只许在单独的分支或工作树里干；当前分支是 %s' % branch)
    if engine == 'grok' and any(str(work) == r or str(work).startswith(r + os.sep) for r in sys.modules[__name__].TEMP_ROOTS):
        return _refuse('目录在临时目录里（%s），Grok 的只读沙箱管不到这里，它能改里面的文件；把要审的东西放到临时目录以外' % work)
    size = len(prompt.encode('utf-8'))
    if size > LIMITS[engine]:
        if engine == 'grok':
            return _refuse('材料太大，Grok 会截断后装作审过；拆成几份（%d 字节，上限 14336）' % size)
        return _refuse('%s 的材料太大（%d 字节，上限 %d）；拆成几份' % (ENGINES[engine], size, LIMITS[engine]))
    title = task_name(task)
    base = {'engine': ENGINES[engine], 'dept': dept, 'who': who, 'task': title,
            'dir': str(work), 'out': str(result), 'started': started}
    child = []

    def on_start(pid):
        child.append(pid)
        _register(dict(base, pid=pid, until=started + minutes * 60 + 60))

    try:
        minutes = DEFAULT_TIMEOUT[engine] if timeout is None else timeout
        rc, timed_out = ext.run_helper(engine=engine, prompt=prompt, cwd=str(work), out=str(result),
                                       timeout=minutes * MINUTE, on_start=on_start, model=model)
    except ext.ExtError as e:
        if not child:
            return _refuse(str(e))
        rc, timed_out = 1, False
        error = str(e)
    else:
        error = None
    finally:
        if child:
            _unregister(engine, child[0])
    seconds = max(0, int(round(time.time() - started)))
    try:
        nbytes = result.stat().st_size
    except OSError:
        nbytes = 0
    empty = rc == 0 and not timed_out and nbytes < EMPTY_BELOW.get(engine, 0)   # 起不来、超时各记各的，别说成「太短」
    state = 'timeout' if timed_out else 'fail' if rc != 0 else 'empty' if empty else 'ok'
    _append_log(dict(base, seconds=seconds, rc=rc, bytes=nbytes, state=state))
    message = '%s 帮 %s（%s）：%s；用时 %d 秒，退出码 %d；结果文件：%s' % (
        ENGINES[engine], dept, who, title, seconds, rc, result)
    if error:
        message += '；运行中断：' + error
    if timed_out:
        message += '；超时被停掉（上限 %d 分钟），要更久加 --timeout' % minutes
    if empty:
        message += '\n结果只有 %d 字节，这份不算审过，拆小了重跑' % nbytes
        return 4, message   # 放后台跑的人只看退出码：不能让它看着像审过了
    return rc, message
