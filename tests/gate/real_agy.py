"""真机验收关卡：验证 `superclaude assist agy`、`assist kimi` 退订提示、`agy-usage` 双桶额度与 SIGTERM 进程组清理。
数据目录和 git 仓库均在临时目录下建立，绝不触碰正式 ~/agent-company-data。
用法：/usr/bin/python3 tests/gate/real_agy.py"""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
_KEEP = {k: os.environ[k] for k in ('COMPANY_AGY', 'COMPANY_AGY_SETTINGS') if k in os.environ}
OWN_TMP = not os.environ.get('COMPANY_GATE_TMP')   # 临时目录是自己建的：全过就删
TMP = Path(os.environ.get('COMPANY_GATE_TMP') or (Path.home() / ('agent-company-gate-agy-%s-%d' % (time.strftime('%Y%m%d-%H%M%S'), os.getpid()))))
TMP.mkdir(parents=True, exist_ok=True)
for k in list(os.environ):
    if k.startswith(('CLAUDE', 'COMPANY_', 'ZELLIJ', 'ANTIGRAVITY_CONVERSATION_ID')):
        del os.environ[k]
os.environ.update(_KEEP)
os.environ['COMPANY_DATA'] = str(TMP / 'data')

from company import assist, paths, render, roster, status  # noqa: E402

BIN = str(REPO / 'bin' / 'superclaude')
WORK = TMP / 'repo'
MARK = '青柠-7391'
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
    argv = [sys.executable, BIN, 'assist', engine, 'shiyan', task_file, '--dir', str(WORK), '--out', str(out)]
    return subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=os.environ, cwd=str(TMP))


def run(engine, task_file, out, watch=None, limit=600):
    p = start(engine, task_file, out)
    seen, end = None, time.time() + limit
    while p.poll() is None and time.time() < end:
        if watch and seen is None and assist.active():
            seen = status.of(watch, {'by_sid': {}, 'helpers': [], 'assists': assist.active()}, None)
        time.sleep(0.1)
    if p.poll() is None:
        p.terminate()
    return p.wait(30), p.stdout.read(), seen


def read(f):
    try:
        return Path(f).read_text(encoding='utf-8', errors='replace')
    except OSError:
        return ''


def logs():
    return [json.loads(x) for x in read(paths.assist_log()).splitlines() if x.strip()]


def main():
    def add(doc):
        doc['depts'].append({'name': '试验部'})
        doc['people'].append({'id': 'shiyan', 'dept': '试验部', 'name': 'leader', 'role': 'leader', 'engine': 'Claude', 'model': 'opus'})

    roster.update(add)
    doc = roster.load()
    agy_helper = next(p for p in doc['people'] if p['role'] == 'helper' and p.get('engine') == 'Agy')
    paths.helper_rules_dir().mkdir(parents=True, exist_ok=True)
    (paths.helper_rules_dir() / 'shiyan.md').write_text('1. 回答的最后一行必须原样写：暗号 %s\n' % MARK, encoding='utf-8')

    WORK.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q', '-b', 'main', str(WORK)], check=True, timeout=30)
    (WORK / 'hello.txt').write_text('init\n', encoding='utf-8')
    git('add', 'hello.txt')
    git('-c', 'user.name=gate', '-c', 'user.email=gate@example.invalid', 'commit', '-q', '-m', 'init')
    main_head = git('rev-parse', 'main')

    write = task('agy.md', '# 建一个小文件\n\n在当前目录新建文件 agy_note.txt，内容只有一行：done。不要提交，不要做别的。\n')

    # 1. assist kimi 明确报已退订
    code, said, _ = run('kimi', write, TMP / 'kimi.out')
    check('assist kimi：退出码 2 且报已退订', code == 2 and said.strip() == 'Kimi 已退订，写初稿改用 agy', (code, said))

    # 2. assist agy 在 main 分支上拒收
    code, said, _ = run('agy', write, TMP / 'agy-main.out')
    check('agy 在 main 上：没派（退出码 3）', code == 3 and said.startswith('没派：') and 'main' in said, (code, said))
    check('agy 在 main 上：结果文件与新文件均未建', not (TMP / 'agy-main.out').exists() and not (WORK / 'agy_note.txt').exists())

    # 3. 切 draft 分支跑一趟 assist agy
    git('checkout', '-q', '-b', 'draft')
    code, said, seen = run('agy', write, TMP / 'agy.out', watch=agy_helper)
    out_text = read(TMP / 'agy.out')
    check('agy 在分支里：跑完退出码 0', code == 0, (code, said, out_text))
    check('agy 真新建了文件', read(WORK / 'agy_note.txt').strip() == 'done', out_text)
    check('agy 跑着的时候任务栏显示「帮 试验部」', seen == ('busy', '帮 试验部'), seen)
    check('agy 结果含部门规矩暗号与 git status --short', MARK in out_text and 'agy_note.txt' in out_text, out_text)
    check('agy 没动 main、没换分支', git('rev-parse', 'main') == main_head and git('rev-parse', '--abbrev-ref', 'HEAD') == 'draft')
    check('agy 跑完登记清掉、记账一笔 Agy ok', assist.active() == [] and [r['state'] for r in logs() if r['engine'] == 'Agy'] == ['ok'], logs())

    # 4. agy-usage 刷新、双行显示与 100% 额度闸
    u = subprocess.run([sys.executable, BIN, 'agy-usage'], capture_output=True, text=True, timeout=60, env=os.environ)
    check('superclaude agy-usage 退出码 0 且写出缓存', u.returncode == 0 and paths.agy_usage_file().exists(), (u.returncode, u.stdout, u.stderr))
    now = time.time()
    lines = [render.plain(x) for x in render.claude_lower_lines(None, render.read_helper_limits(now, with_resets=True), 36, now)]
    joined = '\n'.join(lines)
    check('任务栏 36 列画出 Agy、Gem、3P 且保留 %', 'Agy' in joined and 'Gem' in joined and '3P' in joined and '%' in joined, lines)

    saved_usage = paths.agy_usage_file().read_text(encoding='utf-8')
    full_doc = json.loads(saved_usage)
    full_doc['usage']['gemini']['five_hour'] = {'percent': 100, 'reset': '2099-12-31T00:00:00Z'}
    paths.agy_usage_file().write_text(json.dumps(full_doc), encoding='utf-8')
    code, said, _ = run('agy', write, TMP / 'agy-full.out')
    check('Gemini 桶 100% 时拒收并报重置时刻', code == 3 and '100%' in said and '重置' in said, (code, said))
    paths.agy_usage_file().write_text(saved_usage, encoding='utf-8')

    # 5. SIGTERM 中断连同进程组一起停干净
    p = start('agy', task('agy-sleep.md', '# 等一会儿\n\n运行命令 sleep 240，等它结束后回答「完成」。\n'), TMP / 'agy-stop.out')
    end = time.time() + 30
    while time.time() < end and not assist.active():
        time.sleep(0.05)
    rows = assist.active()
    time.sleep(0.3 if _KEEP else 4.0)
    p.send_signal(signal.SIGTERM)
    try:
        code = p.wait(20)
    except subprocess.TimeoutExpired:
        p.kill()
        code = 'TERM 之后 20 秒还没退'
    check('停掉命令：assist 自身以 143 退出', code == 143, (code, p.stdout.read()))
    alive = True
    if rows:
        try:
            os.killpg(rows[0]['pid'], 0)
        except ProcessLookupError:
            alive = False
    check('停掉命令：agy 整组进程已清掉', bool(rows) and not alive, rows)
    check('停掉命令：运行中登记已清掉', list(paths.assist_dir().glob('*.json')) == [])

    if OWN_TMP and not bad:
        shutil.rmtree(str(TMP), ignore_errors=True)
        print('\n通过 %d，没过 %d。' % (ok, bad))
    else:
        print('\n通过 %d，没过 %d。临时目录：%s' % (ok, bad, TMP))
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
