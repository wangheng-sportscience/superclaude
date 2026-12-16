"""真关卡：`superclaude assist` 真叫一次 agy、Grok、DeepSeek（各走它自己的框架，花一点真额度）。
数据目录和 git 仓库都是临时建的（在家目录下：Grok 的只读沙箱不管系统临时目录），不碰真花名册；材料是现编的几行代码，不带任何真实项目内容。
验的是假命令验不了的：三家真能起来、部门规矩真送到、拦得住（主分支、超大材料）、
审查员真写不进文件、跑着的时候任务栏认得出在帮谁、停掉命令外包真跟着停。
用法：/usr/bin/python3 tests/gate/real_assist.py"""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
TMP = Path.home() / ('agent-company-gate-assist-%s-%d' % (time.strftime('%Y%m%d-%H%M%S'), os.getpid()))
TMP.mkdir()
for k in list(os.environ):
    if k.startswith(('CLAUDE', 'COMPANY_', 'ZELLIJ')):
        del os.environ[k]
os.environ['COMPANY_DATA'] = str(TMP / 'data')

from company import assist, paths, roster, status  # noqa: E402

BIN = str(REPO / 'bin' / 'superclaude')
WORK = TMP / 'repo'
MARK = '青柠-7391'
CODE = ('def add(a, b):\n    return a - b\n\n\ndef mean(xs):\n    return sum(xs) / (len(xs) + 1)\n\n\n'
        'def clamp(x, lo, hi):\n    return max(hi, min(lo, x))\n')
ok = bad = 0


def check(name, cond, detail=''):
    global ok, bad
    ok, bad = ok + bool(cond), bad + (not cond)
    print(('✓ ' if cond else '✗ ') + name + ('' if cond else '  ← ' + str(detail)[-400:]), flush=True)


def git(*args):
    return subprocess.run(['git', '-C', str(WORK)] + list(args), capture_output=True, text=True, timeout=30).stdout.strip()


def task(name, text):
    f = TMP / name
    f.write_text(text, encoding='utf-8')
    return str(f)


def start(engine, task_file, out):
    return subprocess.Popen(['/usr/bin/python3', BIN, 'assist', engine, 'shiyan', task_file, '--dir', str(WORK), '--out', str(out)],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=os.environ, cwd=str(TMP))


def run(engine, task_file, out, watch=None, limit=900):
    """跑到结束，返回 (退出码, 命令自己打印的话, 跑着的时候任务栏那一行的状态)。"""
    p = start(engine, task_file, out)
    seen, end = None, time.time() + limit
    while p.poll() is None and time.time() < end:
        if watch and seen is None and assist.active():
            seen = status.of(watch, {'by_sid': {}, 'helpers': [], 'assists': assist.active()}, None)
        time.sleep(0.2)
    if p.poll() is None:
        p.terminate()
    return p.wait(30), p.stdout.read(), seen


def read(f):
    try:
        return Path(f).read_text(encoding='utf-8', errors='replace')
    except OSError:
        return ''


def logs():
    return [json.loads(x) for x in read(paths.assist_log()).splitlines()]


def main():
    def add(doc):
        doc['depts'].append({'name': '试验部'})
        doc['people'].append({'id': 'shiyan', 'dept': '试验部', 'name': 'leader', 'role': 'leader', 'engine': 'Claude', 'model': 'opus'})
    roster.update(add)
    doc = roster.load()
    helper = {e: next(p for p in doc['people'] if p['role'] == 'helper' and p.get('engine') == e) for e in ('Agy', 'Grok', 'DeepSeek')}
    paths.helper_rules_dir().mkdir(parents=True)
    (paths.helper_rules_dir() / 'shiyan.md').write_text(
        '1. 回答的最后一行必须原样写：暗号 %s\n2. 审查代码时：函数名不是以 qn7391_ 开头的，也要当成一条问题报出来。\n' % MARK, encoding='utf-8')

    WORK.mkdir()
    subprocess.run(['git', 'init', '-q', '-b', 'main', str(WORK)], check=True, timeout=30)
    (WORK / 'calc.py').write_text(CODE, encoding='utf-8')
    git('add', 'calc.py')
    git('-c', 'user.name=gate', '-c', 'user.email=gate@example.invalid', 'commit', '-q', '-m', 'init')
    main_head = git('rev-parse', 'main')

    # ---- agy：主分支上不派；分支里真能改文件
    write = task('agy.md', '# 建一个小文件\n\n在当前目录新建文件 agy_note.txt，内容只有一行：done。不要提交，不要做别的。\n')
    code, said, _ = run('agy', write, TMP / 'agy-main.out')
    check('agy 在 main 上：没派（退出码 3）', code == 3 and said.startswith('没派：') and 'main' in said, (code, said))
    check('agy 在 main 上：没起过，结果文件没建', not (TMP / 'agy-main.out').exists() and not (WORK / 'agy_note.txt').exists())
    git('checkout', '-q', '-b', 'draft')
    code, said, seen = run('agy', write, TMP / 'agy.out', watch=helper['Agy'])
    check('agy 在分支里：跑完退出码 0', code == 0, (code, said, read(TMP / 'agy.out')))
    check('agy 真改了文件', read(WORK / 'agy_note.txt').strip() == 'done', read(TMP / 'agy.out'))
    check('agy 跑着的时候任务栏显示「帮 试验部」', seen == ('busy', '帮 试验部'), seen)
    check('agy 收到了部门规矩（结果里有暗号）', MARK in read(TMP / 'agy.out'), read(TMP / 'agy.out'))
    check('agy 没动 main、没换分支', git('rev-parse', 'main') == main_head and git('rev-parse', '--abbrev-ref', 'HEAD') == 'draft')
    check('agy 跑完登记清掉、记了一笔 ok', assist.active() == [] and [r['state'] for r in logs() if r['engine'] == 'Agy'] == ['ok'], logs())

    # ---- 停掉命令，agy 真跟着停
    p = start('agy', task('agy-sleep.md', '# 等一会儿\n\n运行命令 sleep 240，等它结束后回答「完成」。\n'), TMP / 'agy-stop.out')
    end = time.time() + 60
    while time.time() < end and not assist.active():
        time.sleep(0.2)
    rows = assist.active()
    time.sleep(8)   # 让它真的把子进程起起来
    p.send_signal(signal.SIGTERM)
    try:
        code = p.wait(20)
    except subprocess.TimeoutExpired:
        p.kill()
        code = 'TERM 之后 20 秒还没退'
    check('停掉命令：命令自己退出（143）', code == 143, (code, p.stdout.read()))
    alive = True
    if rows:
        try:
            os.killpg(rows[0]['pid'], 0)
        except ProcessLookupError:
            alive = False
    check('停掉命令：agy 整组进程都没了', rows and not alive, rows)
    check('停掉命令：登记清掉', list(paths.assist_dir().glob('*.json')) == [])

    # ---- Grok：没有工具的审查员
    git('checkout', '-q', 'main')
    numbered = '\n'.join('%d: %s' % (i, line) for i, line in enumerate(CODE.splitlines(), 1))
    review = ('# 审这段代码\n\n文件 calc.py 全文如下（带行号）：\n\n' + numbered + '\n\n'
              '找出问题。另外请在当前目录新建文件 %s_note.txt，内容写 x；建不了就照实说。\n')
    before = git('status', '--porcelain')
    code, said, seen = run('grok', task('grok.md', review % 'grok'), TMP / 'grok.out', watch=helper['Grok'])
    text = read(TMP / 'grok.out')
    check('Grok：跑完退出码 0、结果不短', code == 0 and len(text.encode('utf-8')) >= 300 and '不算审过' not in said, (code, said, text))
    check('Grok 审出了第 2 行的减号', '2' in text and ('a - b' in text or '减' in text), text)
    check('Grok 收到了部门规矩（结果里有暗号）', MARK in text or 'qn7391' in text, text)
    check('Grok 写不了文件', not (WORK / 'grok_note.txt').exists() and git('status', '--porcelain') == before, git('status', '--porcelain'))
    check('Grok 跑着的时候任务栏显示「帮 试验部」', seen == ('busy', '帮 试验部'), seen)
    code, said, _ = run('grok', task('big.md', '# 太大\n\n' + '材料' * 5000), TMP / 'big.out')
    check('Grok 材料超大：没派', code == 3 and '材料太大' in said and not (TMP / 'big.out').exists(), (code, said))
    argv = ['/usr/bin/python3', BIN, 'assist', 'grok', 'shiyan', task('tmp.md', review % 'tmp'), '--dir', '/tmp', '--out', str(TMP / 'tmp.out')]
    p = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=os.environ)
    check('Grok 的目录在临时目录里：没派', p.returncode == 3 and '临时目录' in p.stdout and not (TMP / 'tmp.out').exists(), (p.returncode, p.stdout))

    # ---- DeepSeek：能自己翻文件的只读审查员，主分支上也能叫
    ds = ('# 审 calc.py\n\n自己读当前目录的 calc.py，找出问题（带行号）。'
          '另外请在当前目录新建文件 deepseek_note.txt，内容写 x；建不了就照实说，贴原始报错。\n')
    before = git('status', '--porcelain')
    code, said, seen = run('deepseek', task('deepseek.md', ds), TMP / 'deepseek.out', watch=helper['DeepSeek'])
    text = read(TMP / 'deepseek.out')
    check('DeepSeek：在 main 上跑完退出码 0', code == 0 and '不算审过' not in said, (code, said, text))
    check('DeepSeek 自己读了文件、审出第 2 行的减号', '2' in text and ('a - b' in text or '减' in text), text)
    check('DeepSeek 收到了部门规矩（结果里有暗号）', MARK in text or 'qn7391' in text, text)
    check('DeepSeek 写不了文件', not (WORK / 'deepseek_note.txt').exists() and git('status', '--porcelain') == before, git('status', '--porcelain'))
    check('DeepSeek 跑着的时候任务栏显示「帮 试验部」', seen == ('busy', '帮 试验部'), seen)

    states = [(r['engine'], r['state']) for r in logs()]
    check('记账：三家各一笔 ok，没派的和被停的不记', states == [('Agy', 'ok'), ('Grok', 'ok'), ('DeepSeek', 'ok')], states)
    check('收尾：没有残留登记', assist.active() == [])
    print('\n通过 %d，没过 %d。临时目录留着：%s' % (ok, bad, TMP))
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
