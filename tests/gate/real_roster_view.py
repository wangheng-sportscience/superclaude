#!/usr/bin/python3
"""用真实花名册只读核对：拿种子花名册（老板上线后的那份）在模拟终端里把任务栏起来，看每个人的状态和真实会话对不对得上。

    cd ~/agent-company && /usr/bin/python3 tests/gate/real_roster_view.py

只查询，不碰老板的任何会话。三道硬保证：
1. COMPANY_CLAUDE 指向一个包装脚本：只把 `claude agents --json`（可带 --all）转交给真 claude，别的参数一律拒绝、以 2 退出。
   任务栏、对话位、这个脚本自己调 claude 都经过它。所以对话位上 Claude 会话那几行就算收到回车，也只会起一个被拒的命令；
   外包 Agent 里 grok、agy 两行收到回车会起它们自己的程序（不碰 Claude 会话）——这个脚本不按回车，实际都不会发生；
2. 模拟终端不发任何按键、不点任何一行：用的终端一写就抛错，这个脚本也没有发按键的函数；
3. zellij 只用 list-tabs / list-panes / dump-screen 三个只读动作（Panel 里限死了）。
包装脚本的自测用同一份模板、把放行的调用转交给 /usr/bin/true，不真的运行 claude。
zellij 会话名字是 gongsi-test-view-<进程号>；数据在 ~/agent-company-gate-<时间>-<进程号>/，跑完删。
"""
import os
import shutil
import sys
import time
import traceback

import _common as c
from _common import REPO, TMP, Panel, Term, check, summary
from company import ext, pane, paths, posts, render, roster, status

SESSION = 'gongsi-test-view-%d' % os.getpid()
WRAPPER, LOG = TMP / 'claude-query-only', TMP / 'claude-calls.log'
PROBE, PROBE_LOG = TMP / 'claude-query-only-selftest', TMP / 'selftest.log'   # 自测用：同一份模板，放行的转交给 /usr/bin/true
WINDOW = 10   # 任务栏起来以后看多少秒
WRAP = '''#!/usr/bin/python3
"""只读核对用的 claude：只转交 agents --json [--all]，别的一律拒绝。"""
import os
import sys
args = sys.argv[1:]
ok = args in (['agents', '--json'], ['agents', '--json', '--all'])
with open(%(log)r, 'a', encoding='utf-8') as f:
    f.write(('转交 ' if ok else '拒绝 ') + ' '.join(args) + '\\n')
if not ok:
    sys.stderr.write('只读核对：不许运行 claude %%s\\n' %% ' '.join(args))
    sys.exit(2)
os.execv(%(real)r, [%(real)r] + args)
'''


class NoKeys(Term):
    """只读的模拟终端：往里写（按键、点击）一律抛错。关的时候也不打 /exit，直接 SIGTERM。"""
    quit_keys = None

    def write(self, data):
        raise RuntimeError('只读核对：不许往模拟终端发按键')


class View(Panel):
    term_class = NoKeys


def logged(word, log=LOG):
    return sum(1 for x in log.read_text(encoding='utf-8').splitlines() if x.startswith(word)) if log.exists() else 0


def make_wrapper(path, log, real):
    path.write_text(WRAP % {'log': str(log), 'real': real}, encoding='utf-8')
    path.chmod(0o755)


def enter_does(lines, argv):
    """对话位说明屏上「按回车会做什么」那一句，加上会运行的命令（只取前几个参数）。"""
    say = next((x for x in lines if '按回车' in x), '（按回车不做事）')
    if not argv:
        return say
    shown = [a if len(a) <= 40 else a[:8] + '…' for a in argv[1:4]]
    return '%s  → %s %s' % (say, os.path.basename(argv[0]), ' '.join(shown))


def expected(doc, snap):
    """{(部门, 任务栏上显示的名字): (标题, status.of 算出来的状态文字)}。名字照任务栏的画法（外包 Agent 可能带引擎名）。"""
    people = roster.people(doc)
    shown = {r['pid']: r['text'] for r in render.build_rows(people, snap, {}, 0) if r['kind'] == 'person'}
    return {(p.get('dept', ''), shown[p['id']]): (roster.title(p), status.of(p, snap, posts.latest_report(p['id']))[1])
            for p in people}


def view():
    paths.roster_file().parent.mkdir(parents=True)
    shutil.copyfile(str(REPO / 'seed' / 'roster.json'), str(paths.roster_file()))
    make_wrapper(PROBE, PROBE_LOG, '/usr/bin/true')
    make_wrapper(WRAPPER, LOG, shutil.which('claude'))
    os.environ['COMPANY_CLAUDE'] = str(WRAPPER)   # 这个脚本自己、任务栏、对话位都经过包装脚本

    print('== 1. 包装脚本只许查询（自测转交给 /usr/bin/true，不运行 claude）==', flush=True)
    refused = [c.sh([str(PROBE)] + a)[0] for a in (['attach', 'abcd1234'], ['--resume', '00000000-0000-4000-8000-000000000000'],
                                                     ['agents'], ['agents', '--json', '--resume', 'x'], ['-p', '你好'])]
    passed = [c.sh([str(PROBE)] + a)[0] for a in (['agents', '--json'], ['agents', '--json', '--all'])]
    check('1 attach、--resume、不带 --json 的 agents、agents --json 后面多带参数、-p 都被拒绝（退出码 2）；agents --json [--all] 放行',
          refused == [2] * 5 and passed == [0, 0] and logged('拒绝', PROBE_LOG) == 5 and logged('转交', PROBE_LOG) == 2,
          '拒绝的退出码 %s，放行的退出码 %s' % (refused, passed))

    print('== 2. 真实情况和算出来的状态（花名册：seed/roster.json）==', flush=True)
    doc = roster.load()
    raw = ext.agents(True)
    snap = dict(status._parse(raw), stale=False)   # 和任务栏一样换算
    for p in doc['people']:
        sid = p.get('sid')
        r = next((r for r in sorted(raw, key=lambda r: not r.get('pid')) if sid and r.get('sessionId') == sid), None)
        real_s = ('没有这个会话' if sid else '花名册里没有会话 ID') if not r else 'kind=%s state=%s status=%s %s' % (
            r.get('kind'), r.get('state') or '-', r.get('status') or '-', '有 pid' if r.get('pid') else '没有 pid')
        rep = posts.latest_report(p['id'])
        now = status.of(p, snap, rep)[1] or '（不显示）'
        lines, argv, _ = pane.plan(p, snap, rep)
        print('    %s %-8s  真实：%s 算出：%s 对话位：%s ｜ %s' % (render.pad(roster.title(p), 22), (sid or '')[:8], render.pad(real_s, 48),
                                                        render.pad(now, 10), lines[0], enter_does(lines, argv)), flush=True)

    print('== 3. 把任务栏起来，等 %d 秒，读画面逐个比对 ==' % WINDOW, flush=True)
    ui = View(SESSION, COMPANY_SELFCHECK='/usr/bin/true', COMPANY_RESUME='/usr/bin/true')
    try:
        took = ui.open()
        check('3 任务栏起来了', took is not None, '用了 %s 秒' % took)
        if took is None:
            return
        n0 = logged('转交')
        time.sleep(WINDOW)
        calls = logged('转交') - n0
        # 状态会在这十几秒里变（他正在用的会话忙闲来回切）：现查一次（写进任务栏共用的状态缓存），
        # 等任务栏用上它再读画面，比对同一份快照算出来的；对不上隔几秒再来，最多三轮
        for n in range(3):
            doc = roster.load()   # 任务栏起来会认领「转到后台」的会话、改写花名册：每轮重读
            snap = status.snapshot(max_age=0)
            want = expected(doc, snap)
            time.sleep(2)
            got = ui.rows()
            bad = {k: (v, got.get(k)) for k, v in want.items() if got.get(k) != v[1]}
            if not bad:
                break
            time.sleep(3)
        for k, (title, text) in want.items():
            print('    %s 界面：%s 算出：%s' % (render.pad(title, 22), render.pad(got.get(k, '（画面上没有这一行）') or '（空）', 10),
                                            text or '（空）'))
        check('3 任务栏上每个人的状态和算出来的一致（第 %d 轮）' % (n + 1), not bad,
              '对不上的：%s' % ['%s 界面 %r 算出 %r' % (v[0][0], v[1], v[0][1]) for v in bad.values()] if bad else '')
        extra = sorted(set(got) - set(want))
        check('3 画面上没有花名册以外的人', not extra, str(extra))
    finally:
        ui.close()
    print('== 4. 这 %d 秒里 claude agents 被调了 %d 次 ==' % (WINDOW, calls))
    check('4 claude agents 调用次数不超过每 4 秒一次的 1.5 倍（%.1f）' % (1.5 * WINDOW / 4), calls <= 1.5 * WINDOW / 4, '%d 次' % calls)
    check('4 全程除了查询没有别的 claude 调用（真包装脚本一次都没拒绝过）', logged('拒绝') == 0, '拒绝了 %d 次' % logged('拒绝'))


def main():
    print('== 只读核对，zellij 会话 %s，临时目录 %s ==' % (SESSION, TMP), flush=True)
    try:
        view()
    except BaseException:
        traceback.print_exc()
        c.results.append(False)
    finally:
        shutil.rmtree(str(TMP), ignore_errors=True)
        c.leftovers_check('5')
    return summary('== 完 ==')


if __name__ == '__main__':
    sys.exit(main())
