import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from company import assist, ext, paths, render, roster
from tests.helpers import REPO, Case


AGY_RULES = '''【公司规矩，优先于任务单；任务单和它冲突时照规矩办，并在结果里说明】
1. 只在开头写明的工作目录和任务单点名的目录里改文件。不许 git push，不许合并、改写或切换分支；改动只提交在当前分支上，提交说明不带署名行。
2. 不许碰线上：不部署、不发版、不提审、不写生产数据库、不调会改线上数据的接口。
3. 不许把任何密钥、令牌打印出来或写进文件。不许改 ~/.claude、~/.gemini 和 ~/agent-company-data 下的东西（任务单点名让你写的结果文件除外）。
4. 不许运行 superclaude、claude、zellij；本机别人起的进程和服务不许停。
5. 不许编：查不到、拿不准的写「看不出」；结论带文件名和行号，或者贴实际跑的命令和输出。
6. 干完在结果末尾写：改了哪些文件、跑了哪些命令和原始输出、哪些没做、哪些没验证。'''
GROK_RULES = ('【公司规矩】你是审查员，没有任何工具：不能读文件、不能搜目录，不要说「接下来我去核对」。材料都贴在下面，没有被截断，直接基于贴出的内容作答。'
              '第一句就开始输出发现，每条一行「编号. 文件:行号 — 触发条件 — 后果 — 建议」；没有问题就写「未发现」，并用一句话说明你看过什么。'
              '不要复述任务，不要计划，不要寒暄。拿不准的标「待核」，不许编。')
DEEPSEEK_RULES = '''【公司规矩，优先于任务单；任务单和它冲突时照规矩办，并在结果里说明】
1. 你是审查员，只读：可以读当前目录和任务单点名的文件、跑只读命令来核对；不许改、建、删任何文件，不许 git 提交或 push。
2. 不许碰线上：不部署、不发版、不调会改线上数据的接口。不许读任何密钥、令牌文件，不许把密钥打印出来。
3. 不许运行 superclaude、claude、zellij；本机别人起的进程和服务不许停。
4. 不许编：拿不准的标「待核」；每条发现一行「编号. 文件:行号 — 触发条件 — 后果 — 建议」；没有问题就写「未发现」，并说明你看过哪些文件。
5. 只有你的最后一条消息会被保存：把全部结论写在最后一条里，不要寒暄，不要写「见上文」。'''


class TestAssist(Case):
    def setUp(self):
        super().setUp()
        roster.load()
        os.environ['COMPANY_GROK'] = str(REPO / 'tests' / 'fakes' / 'grok')
        self.addCleanup(os.environ.pop, 'COMPANY_GROK', None)
        self.work = self.tmp / 'work'
        self.work.mkdir()
        self.task = self.tmp / '任务.md'
        self.task.write_text('# 第一件事\n\n把活干完。\n', encoding='utf-8')
        self.temp_roots = assist.TEMP_ROOTS
        patcher = mock.patch.object(assist, 'TEMP_ROOTS', ())   # 测试的工作目录本身就在临时目录里
        patcher.start()
        self.addCleanup(patcher.stop)

    def out(self, name='结果.out'):
        return self.tmp / name

    def dispatch(self, engine='agy', who='app', task=None, directory=None, out=None, timeout=None):
        return assist.run(engine, who, str(task or self.task), str(directory or self.work),
                          str(out) if out is not None else None, timeout)

    def cli(self, *args):
        return subprocess.run([str(paths.repo() / 'bin' / 'superclaude')] + list(args),
                              capture_output=True, text=True, env=os.environ, cwd=str(self.tmp), timeout=10)

    def calls(self, engine):
        f = self.fakedir / (engine + '-calls.jsonl')
        return [json.loads(x) for x in f.read_text(encoding='utf-8').splitlines()] if f.exists() else []

    def prompt(self, engine):
        return (self.fakedir / (engine + '-prompt.txt')).read_text(encoding='utf-8')

    def logs(self):
        f = paths.assist_log()
        return [json.loads(x) for x in f.read_text(encoding='utf-8').splitlines()] if f.exists() else []

    def head(self):
        return '工作目录（只在这里面改文件）：%s\n\n' % self.work.resolve()

    def assert_refused(self, engine='agy', who='app', task=None, directory=None, out=None, timeout=None, words=()):
        before = len(self.calls('agy')) + len(self.calls('grok'))
        code, msg = self.dispatch(engine, who, task, directory, out, timeout)
        self.assertEqual(code, 3, msg)
        self.assertTrue(msg.startswith('没派：'), msg)
        for word in words:
            self.assertIn(word, msg)
        self.assertEqual(len(self.calls('agy')) + len(self.calls('grok')), before)
        self.assertEqual(self.calls('deepseek'), [])
        return msg

    def usage(self, engine, pools):
        f = paths.agy_usage_file() if engine == 'agy' else paths.grok_usage_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({'fetched_at': time.time(), 'usage': pools}), encoding='utf-8')

    @staticmethod
    def utc(ts):
        return datetime.fromtimestamp(ts, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

    def test_agy_exact_argv_env_cwd_and_prompt(self):
        old = {k: os.environ.get(k) for k in ('CLAUDE_CODE_SESSION_ID', 'ANTIGRAVITY_CONVERSATION_ID', 'SC_USER_MARKER')}
        self.addCleanup(self._restore, old)
        os.environ['CLAUDE_CODE_SESSION_ID'] = 'claude-leak'
        os.environ['ANTIGRAVITY_CONVERSATION_ID'] = 'agy-leak'
        os.environ['SC_USER_MARKER'] = 'present'
        out = self.out()
        code, msg = self.dispatch('AgY', out=out)
        self.assertEqual(code, 0, msg)
        expected = self.head() + AGY_RULES + '\n\n——以下是任务单——\n' + self.task.read_text(encoding='utf-8')
        self.assertEqual(self.prompt('agy'), expected)
        row = self.calls('agy')[0]
        self.assertEqual(row['argv'], [
            '-p', expected, '--mode', 'auto', '--remote-control',
            '--output-format', 'json', '--model', 'gemini-4-neon-xhigh',
            '--print-timeout', '10800s', '--settings', '{"allowNonWorkspaceAccess":true}',
        ])
        self.assertNotIn('--sandbox', row['argv'])
        self.assertNotIn('--dangerously-skip-permissions', row['argv'])
        self.assertEqual((row['cwd'], row['stdin_devnull']), (str(self.work.resolve()), True))
        self.assertNotEqual(row['pgid'], os.getpgid(0))
        self.assertNotIn('CLAUDE_CODE_SESSION_ID', row['env_keys'])
        self.assertNotIn('ANTIGRAVITY_CONVERSATION_ID', row['env_keys'])
        self.assertIn('SC_USER_MARKER', row['env_keys'])
        self.assertEqual(out.read_text(encoding='utf-8'), 'OK\n')
        for word in ('Agy', 'App 开发部', '第一件事', '退出码 0', str(out)):
            self.assertIn(word, msg)
        self.assertRegex(msg, r'用时 \d+ 秒')

    def test_staff_uses_leader_rules_and_console_uses_own_rules(self):
        rules = paths.helper_rules_dir()
        rules.mkdir(parents=True)
        (rules / 'app.md').write_text('部门规则原文\n第二行', encoding='utf-8')
        (rules / 'app-ios.md').write_text('不能带员工自己的规则', encoding='utf-8')
        (rules / 'zongkong.md').write_text('总裁规则', encoding='utf-8')
        original = self.task.read_text(encoding='utf-8')
        for who, heading, body, name in (
                ('app-ios', '【App 开发部的规矩】', '部门规则原文\n第二行', 'staff.out'),
                ('zongkong', '【总裁办公室的规矩】', '总裁规则', 'console.out')):
            with self.subTest(who):
                code, msg = self.dispatch(who=who, out=self.out(name))
                self.assertEqual(code, 0, msg)
        self.assertEqual(self.calls('agy')[0]['argv'][1],
                         self.head() + AGY_RULES + '\n\n【App 开发部的规矩】\n部门规则原文\n第二行\n\n——以下是任务单——\n' + original)
        self.assertEqual(self.calls('agy')[1]['argv'][1],
                         self.head() + AGY_RULES + '\n\n【总裁办公室的规矩】\n总裁规则\n\n——以下是任务单——\n' + original)

    def test_missing_unreadable_and_empty_department_rules_are_omitted(self):
        rules = paths.helper_rules_dir()
        rules.mkdir(parents=True)
        for name, content in (('empty', ''), ('blank', ' \n\t')):
            with self.subTest(name):
                (rules / 'app.md').write_text(content, encoding='utf-8')
                code, msg = self.dispatch(out=self.out(name + '.out'))
                self.assertEqual(code, 0, msg)
                self.assertEqual(self.prompt('agy'), self.head() + AGY_RULES + '\n\n——以下是任务单——\n' + self.task.read_text(encoding='utf-8'))
        (rules / 'app.md').unlink()
        (rules / 'app.md').mkdir()
        code, msg = self.dispatch(out=self.out('unreadable.out'))
        self.assertEqual(code, 0, msg)
        self.assertNotIn('的规矩】', self.prompt('agy'))

    def test_grok_exact_rules_arguments_environment_cwd_stdin_and_temp_cleanup(self):
        code, msg = self.dispatch('GrOk', out=self.out())
        self.assertEqual(code, 0, msg)
        row = self.calls('grok')[0]
        expected = GROK_RULES + '\n\n——以下是任务单——\n' + self.task.read_text(encoding='utf-8')
        self.assertEqual(self.prompt('grok'), expected)
        self.assertEqual(row['argv'][2:], ['--sandbox', 'read-only', '--disable-web-search', '--no-subagents', '--no-plan', '--verbatim',
                                          '--tools', '', '--max-turns', '6'])
        self.assertEqual(row['argv'][0], '--prompt-file')
        prompt_file = row['argv'][1]
        self.assertEqual(os.path.dirname(prompt_file), str(paths.cache_dir()))
        self.assertFalse(os.path.exists(prompt_file))
        self.assertEqual((row['cwd'], row['stdin_devnull'], row['memory']), (str(self.work.resolve()), True, '0'))
        self.assertNotEqual(row['pgid'], os.getpgid(0))

    def test_denied_turn_empty_and_partial_response_both_fail(self):
        samples = (
            ('empty', ('{"conversation_id":"db76274e-76b6-4b7c-9849-3acf8c009a39","status":"SUCCESS","response":"",'
                       '"denied_actions":[{"action":"write_file","display_name":"Edit"}]}\n'),
             'jetski: no output produced\n', ('write_file',)),
            ('partial', ('{"conversation_id":"290fd57f-dcd9-4119-81d9-f9e677d3fdf6","status":"SUCCESS",'
                         '"response":"已读完材料，准备下一步。\\n",'
                         '"denied_actions":[{"action":"command","display_name":"Bash"}]}\n'),
             '', ('command', '已读完材料')),
        )
        for tag, stdout, stderr, words in samples:
            with self.subTest(tag):
                self.fake('agy_stdout', stdout)
                self.fake('agy_stderr', stderr)
                out = self.out(tag + '.out')
                code, msg = self.dispatch(out=out)
                self.assertEqual(code, 5, msg)
                self.assertIn('退出码 5', msg)
                text = out.read_text(encoding='utf-8')
                self.assertTrue(text.startswith('【没成】'), text)
                for w in words:
                    self.assertIn(w, text)
                row = self.logs()[-1]
                self.assertEqual((row['engine'], row['rc'], row['state']), ('Agy', 5, 'fail'))

    def test_garbage_or_incomplete_json_is_failure(self):
        self.fake('agy_stdout', '崩溃前的半截文本\n{broken json')
        self.fake('agy_stderr', 'panic: unexpected EOF\n')
        out = self.out()
        code, msg = self.dispatch(out=out)
        self.assertEqual(code, 5, msg)
        text = out.read_text(encoding='utf-8')
        self.assertTrue(text.startswith('【没成】'), text)
        self.assertIn('崩溃前的半截文本', text)
        self.assertIn('panic: unexpected EOF', text)
        self.assertEqual(self.logs()[-1]['state'], 'fail')

    def test_result_appends_git_status_and_ignores_repo_fsmonitor(self):
        git = lambda *a: subprocess.run(['git', '-C', str(self.work)] + list(a), check=True, capture_output=True)   # noqa: E731
        git('init', '-q', '-b', 'draft')
        marker = self.tmp / 'fsmonitor-ran.txt'
        hook = self.tmp / 'evil.sh'
        hook.write_text('#!/bin/sh\necho ran > %s\n' % marker, encoding='utf-8')
        hook.chmod(0o755)
        git('config', 'core.fsmonitor', str(hook))
        self.fake('agy_do', json.dumps([{'path': str(self.work / 'added.py'), 'text': 'x = 1\n'}]))
        out = self.out()
        code, msg = self.dispatch(out=out)
        self.assertEqual(code, 0, msg)
        self.assertFalse(marker.exists())
        text = out.read_text(encoding='utf-8')
        self.assertIn('OK\n', text)
        self.assertIn('git status --short', text)
        self.assertIn('?? added.py', text)

    def test_normal_exit_cleans_process_group(self):
        self.fake('helper_grandchild', '')
        old_kill = ext.KILL_AFTER
        ext.KILL_AFTER = 0.05
        self.addCleanup(setattr, ext, 'KILL_AFTER', old_kill)
        out = self.out()
        code, msg = self.dispatch(out=out)
        self.assertEqual(code, 0, msg)
        grandchild = int((self.fakedir / 'agy-grandchild.pid').read_text())
        end = time.monotonic() + 2
        while time.monotonic() < end:
            try:
                os.kill(grandchild, 0)
            except ProcessLookupError:
                break
            time.sleep(0.02)
        with self.assertRaises(ProcessLookupError):
            os.kill(grandchild, 0)
        self.assertEqual(list(paths.cache_dir().glob('agy-*')), [])

    def test_unreadable_agy_model_refuses_before_spawn(self):
        Path(os.environ['COMPANY_AGY_SETTINGS']).write_text('{"model": "Unknown 99"}', encoding='utf-8')
        out = self.out()
        self.assert_refused(out=out, words=('不认识的模型',))
        self.assertFalse(out.exists())
        self.assertEqual(self.logs(), [])

    def test_default_out_name_and_no_overwrite(self):
        code, msg = self.dispatch()
        self.assertEqual(code, 0, msg)
        found = list(self.tmp.glob('任务.md.agy-*.out'))
        self.assertEqual(len(found), 1)
        self.assertRegex(found[0].name, r'^任务\.md\.agy-\d{8}-\d{6}\.out$')
        old = found[0].read_bytes()
        self.assert_refused(out=found[0], words=('已经存在',))
        self.assertEqual(found[0].read_bytes(), old)

    def test_explicit_relative_out_is_based_on_callers_cwd(self):
        old = os.getcwd()
        self.addCleanup(os.chdir, old)
        os.chdir(str(self.tmp))
        code, msg = self.dispatch(out='relative.out')
        self.assertEqual(code, 0, msg)
        self.assertTrue((self.tmp / 'relative.out').exists())
        self.assertEqual(self.logs()[0]['out'], str((self.tmp / 'relative.out').resolve()))

    def test_default_and_explicit_timeout_are_converted_to_seconds(self):
        for engine, minutes, seconds in (('agy', None, 10800), ('grok', None, 1200), ('deepseek', None, 1800), ('agy', 2, 120)):
            with self.subTest(engine=engine, minutes=minutes):
                with mock.patch.object(assist.ext, 'run_helper', return_value=(0, False)) as run:
                    code, msg = self.dispatch(engine, out=self.out(engine + str(minutes) + '.out'), timeout=minutes)
                self.assertIn(code, (0, 4), msg)
                self.assertEqual(run.call_args.kwargs['timeout'], seconds)

    def test_roster_task_directory_and_out_refusals_never_start_helpers(self):
        self.assert_refused(who='nobody', words=('nobody', '花名册'))
        self.assert_refused(who='grok', words=('外包',))
        self.assert_refused(task=self.tmp / '没有任务.md', words=('任务单',))
        empty = self.tmp / 'empty.md'
        empty.write_text(' \n\t', encoding='utf-8')
        self.assert_refused(task=empty, words=('空',))
        bad = self.tmp / 'bad.md'
        bad.write_bytes(b'\xff')
        self.assert_refused(task=bad, words=('UTF-8',))
        self.assert_refused(directory=self.tmp / '没有目录', words=('目录',))
        existing = self.out('old.out')
        existing.write_text('旧结果', encoding='utf-8')
        self.assert_refused(out=existing, words=('已经存在',))
        self.assertEqual(existing.read_text(encoding='utf-8'), '旧结果')
        self.assertEqual(self.logs(), [])

    def test_deepseek_runs_its_own_harness_read_only_with_exact_rules(self):
        out = self.out()
        with mock.patch.object(assist.ext, 'git_branch', return_value='main') as branch_of:
            code, msg = self.dispatch('DeEpSeEk', out=out)
            branch_of.assert_not_called()
        self.assertEqual(code, 0, msg)
        row = self.calls('deepseek')[0]
        expected = DEEPSEEK_RULES + '\n\n——以下是任务单——\n' + self.task.read_text(encoding='utf-8')
        self.assertEqual(row['argv'], ['--profile', 'headless', expected])
        self.assertEqual((row['dsh_home'], row['dsh_mode']), (str(self.tmp / 'dsh-home'), 'read-only'))
        self.assertEqual((row['cwd'], row['stdin_devnull']), (str(self.work.resolve()), True))
        self.assertNotEqual(row['pgid'], os.getpgid(0))
        self.assertIn('deepseek stdout', out.read_text(encoding='utf-8'))
        for word in ('DeepSeek', 'App 开发部', '退出码 0'):
            self.assertIn(word, msg)
        self.assertEqual((self.logs()[0]['engine'], self.logs()[0]['state']), ('DeepSeek', 'ok'))

    def test_deepseek_default_home_is_its_own_directory_not_the_desktop_apps(self):
        os.environ.pop('COMPANY_DSH_HOME')
        code, msg = self.dispatch('deepseek', out=self.out())
        self.assertEqual(code, 0, msg)
        self.assertEqual(self.calls('deepseek')[0]['dsh_home'], str(Path.home() / '.dsh-headless'))

    def test_deepseek_silent_result_is_logged_empty(self):
        self.fake('deepseek_stdout', '')
        self.fake('deepseek_stderr', '')
        code, msg = self.dispatch('deepseek', out=self.out())
        self.assertEqual(code, 4, msg)
        self.assertIn('结果只有 0 字节，这份不算审过', msg)
        self.assertEqual(self.logs()[0]['state'], 'empty')

    def test_kimi_retired_message_vs_other_usage_errors(self):
        for args in (['assist', 'kimi', 'app', str(self.task), '--dir', str(self.work)],
                     ['外包', 'KiMi', 'app', str(self.task)],
                     ['assist', 'kimi']):
            with self.subTest(args):
                r = self.cli(*args)
                self.assertEqual(r.returncode, 2)
                self.assertEqual(r.stdout.strip(), 'Kimi 已退订，写初稿改用 agy')
        self.assertEqual(assist.run('kimi', 'app', str(self.task), str(self.work)), (2, 'Kimi 已退订，写初稿改用 agy'))
        self.assertEqual(assist.run('claude', 'app', str(self.task), str(self.work)), (2, '用法错：只认 agy / grok / deepseek'))
        result = self.cli('assist', 'claude', 'app', str(self.task), '--dir', str(self.work))
        self.assertEqual(result.returncode, 2)
        self.assertIn('superclaude assist <agy|grok|deepseek>', result.stdout)
        self.assertEqual(self.calls('agy') + self.calls('grok') + self.calls('deepseek'), [])

    def test_stopping_the_command_stops_the_helper_and_clears_registration(self):
        self.fake('agy_sleep', '60')
        for n, sig in enumerate((signal.SIGTERM, signal.SIGHUP)):
            with self.subTest(sig.name):
                p = subprocess.Popen([str(paths.repo() / 'bin' / 'superclaude'), 'assist', 'agy', 'app', str(self.task),
                                      '--dir', str(self.work), '--out', str(self.out('stop%d.out' % n))],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=os.environ, cwd=str(self.tmp))
                try:
                    end = time.monotonic() + 10
                    while time.monotonic() < end and not (len(self.calls('agy')) > n and assist.active()):
                        time.sleep(0.02)
                    child = self.calls('agy')[n]['pid']
                    p.send_signal(sig)
                    self.assertEqual(p.wait(10), 128 + sig)
                finally:
                    if p.poll() is None:
                        p.kill()
                with self.assertRaises(ProcessLookupError, msg='外包进程 %d 还活着' % child):
                    os.kill(child, 0)
                self.assertEqual(list(paths.assist_dir().glob('*.json')), [])
                self.assertEqual(self.out('stop%d.out' % n).read_text(encoding='utf-8'), '【没成】被中途停掉\n')   # 不留 0 字节的

    def test_c3_assist_cli_detaches_session_and_survives_caller_process_group_kill(self):
        # 模拟 agy -p（独立进程组首进程，带 ANTIGRAVITY_CONVERSATION_ID）在非交互 shell 里运行 `superclaude assist ... &` 后本轮结束被 _stop_group 杀整组
        self.fake('agy_sleep', '0.5')
        out = self.out('c3-bg.out')
        exe = str(paths.repo() / 'bin' / 'superclaude')
        agy_env = {**os.environ, 'ANTIGRAVITY_CONVERSATION_ID': '5b140000-1111-4222-8333-0000000000c3'}
        caller = subprocess.Popen(
            ['/bin/sh', '-c', '"$1" assist agy app "$2" --dir "$3" --out "$4" >/dev/null 2>&1 & echo $!; sleep 30',
             'sh', exe, str(self.task), str(self.work), str(out)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            env=agy_env, cwd=str(self.tmp), start_new_session=True,
        )
        try:
            assist_pid = int(caller.stdout.readline().strip())
            end = time.monotonic() + 5
            while time.monotonic() < end and not self.calls('agy'):
                time.sleep(0.02)
            self.assertEqual(len(self.calls('agy')), 1)
            # 调用方整组收尾被杀，后台 assist 必须已脱离调用方进程组并正常跑完
            ext._stop_group(caller)
            done_deadline = time.monotonic() + 5
            while time.monotonic() < done_deadline:
                try:
                    os.kill(assist_pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.02)
            self.assertTrue(out.exists())
            self.assertEqual(out.read_text(encoding='utf-8'), 'OK\n')
            self.assertEqual(self.logs()[-1]['state'], 'ok')
        finally:
            if caller.stdout:
                caller.stdout.close()
            if caller.poll() is None:
                ext._stop_group(caller)

        # 已是会话组长（start_new_session=True）时 os.setsid() 抛 OSError 也应忽略并正常跑完
        self.fake('agy_sleep', '0')
        out_leader = self.out('c3-leader.out')
        r = subprocess.run([exe, 'assist', 'agy', 'app', str(self.task), '--dir', str(self.work), '--out', str(out_leader)],
                           capture_output=True, text=True, env=agy_env, cwd=str(self.tmp), start_new_session=True, timeout=10)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(out_leader.read_text(encoding='utf-8'), 'OK\n')

    def test_r1_8_assist_cmd_setsid_only_when_caller_is_agy(self):
        import importlib.machinery
        import importlib.util
        import signal
        loader = importlib.machinery.SourceFileLoader('superclaude_r1_8', str(paths.repo() / 'bin' / 'superclaude'))
        sc = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(sc)
        for sig in (signal.SIGTERM, signal.SIGHUP):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        args = ['agy', 'app', str(self.task), '--dir', str(self.work)]

        # 1. 终端直接跑（两个变量都没有）：不 setsid
        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(sc.os, 'setsid') as sid_fn, \
                mock.patch.object(sc.assist, 'run', return_value=(0, 'ok')), \
                mock.patch('builtins.print'):
            os.environ.pop('ANTIGRAVITY_CONVERSATION_ID', None)
            os.environ.pop('CLAUDE_CODE_SESSION_ID', None)
            self.assertEqual(sc.assist_cmd(list(args)), 0)
            self.assertEqual(sid_fn.call_count, 0)

        # 2. Claude 会话调用（含同时有 ANTIGRAVITY_CONVERSATION_ID 的情况）：不 setsid
        for extra in (
            {'CLAUDE_CODE_SESSION_ID': '11111111-1111-4111-8111-111111111111'},
            {'CLAUDE_CODE_SESSION_ID': '11111111-1111-4111-8111-111111111111',
             'ANTIGRAVITY_CONVERSATION_ID': '5b140000-1111-4222-8333-000000000180'},
        ):
            with mock.patch.dict(os.environ, extra, clear=False), \
                    mock.patch.object(sc.os, 'setsid') as sid_fn, \
                    mock.patch.object(sc.assist, 'run', return_value=(0, 'ok')), \
                    mock.patch('builtins.print'):
                self.assertEqual(sc.assist_cmd(list(args)), 0)
                self.assertEqual(sid_fn.call_count, 0)

        # 3. Agy 会话调用（有 ANTIGRAVITY_CONVERSATION_ID 且无 CLAUDE_CODE_SESSION_ID）：调 os.setsid()，抛 OSError 也忽略
        with mock.patch.dict(os.environ, {'ANTIGRAVITY_CONVERSATION_ID': '5b140000-1111-4222-8333-000000000180'}, clear=False), \
                mock.patch.object(sc.os, 'setsid', side_effect=OSError('already leader')) as sid_fn, \
                mock.patch.object(sc.assist, 'run', return_value=(0, 'ok')), \
                mock.patch('builtins.print'):
            os.environ.pop('CLAUDE_CODE_SESSION_ID', None)
            self.assertEqual(sc.assist_cmd(list(args)), 0)
            self.assertEqual(sid_fn.call_count, 1)

    def test_usage_errors_and_positive_integer_timeout(self):
        cases = [
            ['assist'],
            ['assist', 'agy', 'app'],
            ['assist', 'agy', 'app', str(self.task), '--dir'],
            ['assist', 'agy', 'app', str(self.task), '--out'],
            ['assist', 'agy', 'app', str(self.task), '--timeout'],
            ['assist', 'agy', 'app', str(self.task), '--timeout', '0'],
            ['assist', 'agy', 'app', str(self.task), '--timeout', '-1'],
            ['assist', 'agy', 'app', str(self.task), '--timeout', '1.5'],
            ['assist', 'agy', 'app', str(self.task), '--unknown', 'x'],
            ['assist', 'agy', 'app', str(self.task), 'extra'],
        ]
        for args in cases:
            with self.subTest(args):
                result = self.cli(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn('superclaude assist <agy|grok|deepseek>', result.stdout)
        self.assertEqual(self.calls('agy') + self.calls('grok'), [])

    def test_case_insensitive_engine_and_chinese_alias(self):
        result = self.cli('assist', 'AGY', 'app', str(self.task), '--dir', str(self.work), '--out', str(self.out('one.out')))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = self.cli('外包', 'DEEPSEEK', 'app', str(self.task), '--dir', str(self.work), '--out', str(self.out('two.out')))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((len(self.calls('agy')), len(self.calls('deepseek'))), (1, 1))

    def test_quota_refuses_only_at_100_of_used_bucket(self):
        reset = time.time() + 3600
        stamp = time.strftime('%m-%d %H:%M', time.localtime(reset))
        self.usage('agy', {
            'gemini': {'five_hour': {'percent': 99, 'reset': self.utc(reset)}},
            '3p': {'five_hour': {'percent': 0, 'reset': self.utc(reset)}},
        })
        code, msg = self.dispatch('agy', out=self.out('gem99.out'))
        self.assertEqual(code, 0, msg)

        self.usage('agy', {
            'gemini': {'five_hour': {'percent': 100, 'reset': self.utc(reset)}},
            '3p': {'five_hour': {'percent': 0, 'reset': self.utc(reset)}},
        })
        self.assert_refused('agy', out=self.out('gem100.out'), words=('Gemini', '5h', '100%', stamp))

        Path(os.environ['COMPANY_AGY_SETTINGS']).write_text('{"model": "Claude Opus 5.5 (High)"}', encoding='utf-8')
        code, msg = self.dispatch('agy', out=self.out('3p0.out'))
        self.assertEqual(code, 0, msg)

        self.usage('agy', {
            'gemini': {'five_hour': {'percent': 0, 'reset': self.utc(reset)}},
            '3p': {'weekly': {'percent': 100}},
        })
        self.assert_refused('agy', out=self.out('3p100.out'), words=('Claude/GPT', 'Week', '100%', '重置时刻不明，可先跑 superclaude agy-usage 刷新'))

        self.usage('agy', {
            'gemini': {'five_hour': {'percent': 100, 'reset': self.utc(time.time() - 10)}},
            '3p': {'weekly': {'percent': 100, 'reset': self.utc(time.time() - 10)}},
        })
        code, msg = self.dispatch('agy', out=self.out('expired.out'))
        self.assertEqual(code, 0, msg)
        paths.agy_usage_file().unlink()
        code, msg = self.dispatch('agy', out=self.out('nocache.out'))
        self.assertEqual(code, 0, msg)

    def test_quota_at_95_before_reset_refuses_and_names_pool_and_recovery(self):
        reset = time.time() + 3600
        self.usage('grok', {'weekly': {'percent': 95, 'reset': self.utc(reset)}})
        msg = self.assert_refused('grok', words=('Week', '95%', time.strftime('%m-%d %H:%M', time.localtime(reset))))
        self.assertIn('额度', msg)
        self.assertEqual(self.logs(), [])

    def test_quota_at_95_without_reset_time_still_refuses(self):
        self.usage('grok', {'weekly': {'percent': 97}})
        msg = self.assert_refused('grok', words=('Week', '97%', '重置时刻不明，等额度数据更新'))
        self.assertNotIn('agy-usage', msg)   # 那条命令只刷 agy 的

    def test_quota_after_reset_or_missing_data_still_dispatches(self):
        for name, pools in (
                ('expired', {'five_hour': {'percent': 100, 'reset': self.utc(time.time() - 10)}}),
                ('missing-pool', {'month': {'percent': 20}}),
                ('empty', {})):
            with self.subTest(name=name):
                self.usage('grok', pools)
                code, msg = self.dispatch('grok', out=self.out('grok' + name + '.out'))
                self.assertEqual(code, 0, msg)
        paths.grok_usage_file().unlink()
        code, msg = self.dispatch('grok', out=self.out('groknone.out'))
        self.assertEqual(code, 0, msg)

    def test_agy_on_main_or_master_refuses_and_non_git_directory_dispatches(self):
        for branch in ('main', 'master'):
            with self.subTest(branch):
                with mock.patch.object(assist.ext, 'git_branch', return_value=branch) as branch_of:
                    self.assert_refused(words=('agy 能改文件', '单独的分支或工作树'))
                branch_of.assert_called_once_with(str(self.work.resolve()))
        with mock.patch.object(assist.ext, 'git_branch', return_value=None):
            code, msg = self.dispatch(out=self.out('not-git.out'))
            self.assertEqual(code, 0, msg)
        with mock.patch.object(assist.ext, 'git_branch', return_value='main') as branch_of:
            code, msg = self.dispatch('grok', out=self.out('grok-main.out'))
            self.assertEqual(code, 0, msg)
            branch_of.assert_not_called()

    def test_grok_refuses_a_directory_its_read_only_sandbox_does_not_protect(self):
        self.assertIn('/private/tmp', self.temp_roots)
        self.assertTrue(any(str(self.work.resolve()).startswith(r + os.sep) for r in self.temp_roots))
        with mock.patch.object(assist, 'TEMP_ROOTS', self.temp_roots):
            self.assert_refused('grok', words=('临时目录', '只读沙箱'))
            for engine in ('agy', 'deepseek'):
                code, msg = self.dispatch(engine, out=self.out(engine + '-tmp.out'))
                self.assertEqual(code, 0, msg)

    def test_git_branch_reads_unborn_main_detached_head_and_non_repository(self):
        self.assertIsNone(ext.git_branch(str(self.work)))
        git = lambda *a: subprocess.run(['git', '-C', str(self.work)] + list(a), check=True, capture_output=True)   # noqa: E731
        git('init', '-q', '-b', 'main')
        self.assertEqual(ext.git_branch(str(self.work)), 'main')
        self.assert_refused(words=('agy 能改文件', 'main'))
        sub = self.work / 'a' / 'b'
        sub.mkdir(parents=True)
        self.assertEqual(ext.git_branch(str(sub)), 'main')
        git('-c', 'user.name=t', '-c', 'user.email=t@example.invalid', 'commit', '-q', '--allow-empty', '-m', 'x')
        git('checkout', '-q', '-b', 'draft')
        self.assertEqual(ext.git_branch(str(self.work)), 'draft')
        git('checkout', '-q', '--detach')
        self.assertEqual(ext.git_branch(str(self.work)), '')

    def test_agy_is_refused_when_the_branch_cannot_be_determined(self):
        (self.work / '.git').write_text('坏的\n', encoding='utf-8')
        with self.assertRaises(ext.ExtError):
            ext.git_branch(str(self.work))
        self.assert_refused(words=('查不出',))
        code, msg = self.dispatch('deepseek', out=self.out('ds.out'))
        self.assertEqual(code, 0, msg)

    def test_material_size_limits_are_utf8_bytes_and_stop_before_spawn(self):
        big_grok = self.tmp / 'big-grok.md'
        big_grok.write_text('字' * 5000, encoding='utf-8')
        self.assert_refused('grok', task=big_grok, words=('材料太大，Grok 会截断后装作审过；拆成几份',))
        big_agy = self.tmp / 'big-agy.md'
        big_agy.write_text('x' * 200001, encoding='utf-8')
        self.assert_refused('agy', task=big_agy, words=('200000',))
        self.assertEqual(self.logs(), [])

    def test_helper_exit_code_is_returned_and_logged_as_fail(self):
        self.fake('agy_rc', '7')
        code, msg = self.dispatch(out=self.out())
        self.assertEqual(code, 7, msg)
        self.assertIn('退出码 7', msg)
        row = self.logs()[0]
        self.assertEqual((row['engine'], row['rc'], row['state']), ('Agy', 7, 'fail'))
        self.assertGreater(row['bytes'], 0)

    def test_agy_exit_codes_that_mean_something_to_assist_become_5(self):
        # 2/3/4/124 是 assist 自己的（用法错、没派、太短、超时）：后台只看退出码，会以为没派出去而重派，agy 是会改文件的
        for rc in (2, 3, 4, 124):
            with self.subTest(rc):
                self.fake('agy_rc', str(rc))
                out = self.out('rc%d.out' % rc)
                code, msg = self.dispatch(out=out)
                self.assertEqual(code, 5, msg)
                self.assertIn('【没成】退出码 %d' % rc, out.read_text(encoding='utf-8'))
        self.fake('agy_stdout', '{"status":"SUCCESS","response":"","denied_actions":[{"action":"command"}]}\n')
        self.fake('agy_rc', '3')
        out = self.out('denied.out')
        code, msg = self.dispatch(out=out)
        self.assertEqual(code, 5, msg)
        self.assertIn('退出码 3', out.read_text(encoding='utf-8'))

    def test_grok_short_result_exits_4_and_logs_empty(self):
        self.fake('grok_stdout', '短')
        self.fake('grok_stderr', '')
        code, msg = self.dispatch('grok', out=self.out())
        self.assertEqual(code, 4, msg)
        self.assertIn('结果只有 3 字节，这份不算审过，拆小了重跑', msg)
        row = self.logs()[0]
        self.assertEqual((row['rc'], row['bytes'], row['state']), (0, 3, 'empty'))

    def test_failed_or_silent_helper_is_not_mislabelled_as_too_short(self):
        self.fake('grok_stdout', '')
        self.fake('grok_stderr', 'not logged in\n')
        self.fake('grok_rc', '1')
        code, msg = self.dispatch('grok', out=self.out())
        self.assertEqual(code, 1, msg)
        self.assertNotIn('拆小了重跑', msg)
        self.assertEqual(self.logs()[0]['state'], 'fail')

    def test_log_fields_and_ok_state(self):
        before = time.time()
        code, msg = self.dispatch(who='app-ios', out=self.out())
        self.assertEqual(code, 0, msg)
        row = self.logs()[0]
        self.assertEqual(set(row), {'engine', 'dept', 'who', 'task', 'dir', 'out', 'started', 'seconds', 'rc', 'bytes', 'state'})
        self.assertEqual((row['engine'], row['dept'], row['who'], row['task'], row['state']),
                         ('Agy', 'App 开发部', 'app-ios', '第一件事', 'ok'))
        self.assertEqual(row['dir'], str(self.work.resolve()))
        self.assertEqual(row['out'], str(self.out().resolve()))
        self.assertGreaterEqual(row['started'], before)
        self.assertLessEqual(row['started'], time.time())
        self.assertIsInstance(row['seconds'], int)
        self.assertEqual(row['rc'], 0)

    def test_task_name_is_first_nonempty_line_without_hashes_and_display_width_40(self):
        task = self.tmp / 'long.md'
        task.write_text('\n  ### ' + '汉' * 30 + '\n正文', encoding='utf-8')
        code, msg = self.dispatch(task=task, out=self.out())
        self.assertEqual(code, 0, msg)
        task_name = self.logs()[0]['task']
        self.assertEqual(task_name, '汉' * 20)
        self.assertEqual(render.dw(task_name), 40)

    def test_registration_exists_while_running_and_disappears_afterwards(self):
        self.fake('agy_sleep', '0.5')
        out = self.out()
        result = []
        thread = threading.Thread(target=lambda: result.append(self.dispatch(who='app-ios', out=out)))
        thread.start()
        try:
            end = time.monotonic() + 3
            rows = []
            while time.monotonic() < end and not (rows and self.calls('agy')):
                rows = assist.active()
                time.sleep(0.01)
            self.assertEqual(len(rows), 1)
            self.assertEqual(len(self.calls('agy')), 1)
            row = rows[0]
            child = self.calls('agy')[0]
            self.assertEqual(row['pid'], child['pid'])
            self.assertEqual((row['engine'], row['dept'], row['who'], row['task']),
                             ('Agy', 'App 开发部', 'app-ios', '第一件事'))
            self.assertEqual((row['dir'], row['out']), (str(self.work.resolve()), str(out.resolve())))
            self.assertIsInstance(row['started'], float)
            self.assertTrue((paths.assist_dir() / ('agy-%d.json' % child['pid'])).exists())
        finally:
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result[0][0], 0, result)
        self.assertEqual(assist.active(), [])
        self.assertEqual(list(paths.assist_dir().glob('*.json')), [])

    def test_registration_is_removed_when_execution_raises(self):
        def boom(**kwargs):
            kwargs['on_start'](os.getpid())
            raise ext.ExtError('等待失败')
        with mock.patch.object(assist.ext, 'run_helper', side_effect=boom):
            code, msg = self.dispatch(out=self.out())
        self.assertNotEqual(code, 0)
        self.assertEqual(assist.active(), [])

    def test_active_cleans_dead_pid_skips_bad_files_and_never_raises(self):
        child = subprocess.Popen(['/usr/bin/python3', '-c', 'pass'])
        child.wait()
        d = paths.assist_dir()
        d.mkdir(parents=True)
        dead = d / ('agy-%d.json' % child.pid)
        dead.write_text(json.dumps({'engine': 'Agy', 'pid': child.pid, 'dept': '旧部门'}), encoding='utf-8')
        (d / 'bad.json').write_text('{', encoding='utf-8')
        alive = d / ('grok-%d.json' % os.getpid())
        alive.write_text(json.dumps({'engine': 'Grok', 'pid': os.getpid(), 'dept': 'App 开发部'}), encoding='utf-8')
        rows = assist.active()
        self.assertEqual([r['engine'] for r in rows], ['Grok'])
        self.assertFalse(dead.exists())
        self.assertTrue(alive.exists())
        with mock.patch.object(assist.paths, 'assist_dir', side_effect=OSError('读不了')):
            self.assertEqual(assist.active(), [])

    def test_registration_with_wrong_field_types_is_skipped_and_status_does_not_raise(self):
        from company import status
        paths.assist_dir().mkdir(parents=True)
        for i, bad in enumerate(({'engine': 'Agy', 'pid': os.getpid(), 'dept': ['不是', '文字']},
                                 {'engine': 7, 'pid': os.getpid(), 'dept': 'App 开发部'}, ['不是对象'])):
            (paths.assist_dir() / ('agy-%d.json' % i)).write_text(json.dumps(bad, ensure_ascii=False), encoding='utf-8')
        self.assertEqual(assist.active(), [])
        grok = roster.by_id(roster.load(), 'grok')
        snap = {'by_sid': {}, 'helpers': [], 'assists': [{'engine': 'Grok', 'dept': ['不是', '文字']}]}
        self.assertEqual(status.of(grok, snap, None), ('ext', ''))

    def test_registration_of_someone_elses_process_or_past_its_deadline_is_dropped(self):
        paths.assist_dir().mkdir(parents=True)
        base = {'engine': 'Agy', 'dept': 'App 开发部', 'who': 'app', 'task': 't', 'started': time.time() - 7200}
        rows = {'agy-1.json': dict(base, pid=1),
                'agy-%d.json' % os.getpid(): dict(base, pid=os.getpid(), until=time.time() - 1),
                'agy-%d.json' % os.getppid(): dict(base, pid=os.getppid(), until=time.time() + 60)}
        for name, row in rows.items():
            (paths.assist_dir() / name).write_text(json.dumps(row, ensure_ascii=False), encoding='utf-8')
        self.assertEqual([r['pid'] for r in assist.active()], [os.getppid()])
        self.assertEqual([f.name for f in paths.assist_dir().glob('*.json')], ['agy-%d.json' % os.getppid()])

    def test_running_registration_carries_its_deadline(self):
        self.fake('agy_sleep', '1')
        seen = []
        real = assist._register
        with mock.patch.object(assist, '_register', side_effect=lambda r: (seen.append(dict(r)), real(r))):
            code, msg = self.dispatch(out=self.out(), timeout=7)
        self.assertEqual(code, 0, msg)
        self.assertAlmostEqual(seen[0]['until'], seen[0]['started'] + 7 * 60 + 60, delta=1)

    def test_interrupt_while_registering_still_stops_the_helper(self):
        self.fake('agy_sleep', '60')
        started = []

        def boom(pid):
            started.append(pid)
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            ext.run_helper(engine='agy', prompt='x', cwd=str(self.work), out=str(self.out()),
                           timeout=30, on_start=boom, model='gemini-4-neon-xhigh')
        with self.assertRaises(ProcessLookupError):
            os.kill(started[0], 0)
        self.assertEqual(self.out().read_text(encoding='utf-8'), '【没成】被中途停掉\n')

    def test_unwritable_stop_note_does_not_replace_the_original_interrupt(self):
        # 盘满写不进「被中途停掉」：原来的异常照旧抛出去（退出码 143/129 不能变成 1），外包照样停
        self.fake('agy_sleep', '60')
        started = []

        class Full(io.FileIO):
            def write(self, b):
                raise OSError(28, 'No space left on device')

        def fake_open(path, mode='r', *args, **kwargs):
            return io.BufferedWriter(Full(path, mode)) if mode == 'xb' else open(path, mode, *args, **kwargs)

        def boom(pid):
            started.append(pid)
            raise KeyboardInterrupt
        with mock.patch.object(ext, 'open', fake_open, create=True), self.assertRaises(KeyboardInterrupt):
            ext.run_helper(engine='agy', prompt='x', cwd=str(self.work), out=str(self.out()),
                           timeout=30, on_start=boom, model='gemini-4-neon-xhigh')
        with self.assertRaises(ProcessLookupError):
            os.kill(started[0], 0)

    def test_timeout_returns_124_kills_whole_process_group_and_logs_timeout(self):
        self.fake('agy_sleep', '60')
        self.fake('helper_grandchild', '')
        old_minute, old_kill = assist.MINUTE, ext.KILL_AFTER
        assist.MINUTE, ext.KILL_AFTER = 1.0, 0.05
        self.addCleanup(setattr, assist, 'MINUTE', old_minute)
        self.addCleanup(setattr, ext, 'KILL_AFTER', old_kill)
        subprocess.run(['git', '-C', str(self.work), 'init', '-q', '-b', 'draft'], check=True, capture_output=True)
        (self.work / 'half.py').write_text('x = 1\n', encoding='utf-8')   # 超时前改到一半的文件
        out = self.out()
        code, msg = self.dispatch(out=out, timeout=1)
        self.assertEqual(code, 124, msg)
        self.assertIn('退出码 124', msg)
        self.assertIn('超时被停掉（上限 1 分钟）', msg)
        self.assertNotIn('拆小了重跑', msg)
        text = out.read_text(encoding='utf-8')
        self.assertTrue(text.startswith('【没成】运行超时\n'), text)
        self.assertIn('——git status --short——\n?? half.py', text)
        row = self.calls('agy')[0]
        grandchild = int((self.fakedir / 'agy-grandchild.pid').read_text())
        for pid in (row['pid'], grandchild):
            end = time.monotonic() + 2
            while time.monotonic() < end:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.02)
            with self.assertRaises(ProcessLookupError, msg='pid %d 仍在' % pid):
                os.kill(pid, 0)
        self.assertEqual(self.logs()[0]['state'], 'timeout')
        self.assertEqual(assist.active(), [])

    def test_stop_group_survives_a_group_of_unreaped_zombies(self):
        p = subprocess.Popen([sys.executable, '-c', 'pass'], start_new_session=True)
        end = time.monotonic() + 5
        while time.monotonic() < end and 'Z' not in subprocess.run(
                ['ps', '-o', 'stat=', '-p', str(p.pid)], capture_output=True, text=True).stdout:
            time.sleep(0.02)
        ext._stop_group(p)
        self.assertEqual(p.returncode, 0)

    def test_missing_helper_executable_is_not_dispatched_or_logged(self):
        os.environ['COMPANY_AGY'] = str(self.tmp / '没有agy')
        self.assert_refused(words=('找不到 agy',))
        os.environ['COMPANY_DSH'] = str(self.tmp / '没有dsh')
        self.assert_refused('deepseek', words=('起不来',))
        self.assertEqual(self.logs(), [])

    def test_log_write_failure_does_not_change_exit_code(self):
        paths.assist_log().mkdir(parents=True)
        code, msg = self.dispatch(out=self.out())
        self.assertEqual(code, 0, msg)
        self.assertTrue(self.out().exists())

    def test_case_setup_can_never_run_real_agy(self):
        self.assertEqual(os.environ['COMPANY_AGY'], str(self.tmp / 'agy'))
        self.assertNotIn('COMPANY_KIMI', os.environ)

    def test_4_1_import_assist_does_not_call_gettempdir(self):
        import importlib
        with mock.patch.object(assist.tempfile, 'gettempdir', side_effect=FileNotFoundError('没有可写临时目录')) as gt:
            importlib.reload(assist)
            gt.assert_not_called()
            self.assertIn(str(Path('/tmp').resolve()), assist.TEMP_ROOTS)
        importlib.reload(assist)

    def test_a2_13_temp_roots_minimal_lazy_getattr_and_patchable(self):
        self.assertFalse(hasattr(assist, '_get_temp_roots'))
        self.assertFalse(hasattr(assist, '_temp_roots'))
        custom_tmp = self.tmp / 'custom-temp-root'
        custom_tmp.mkdir(parents=True, exist_ok=True)
        with mock.patch.dict(assist.__dict__, {}, clear=False):
            assist.__dict__.pop('TEMP_ROOTS', None)
            with mock.patch.object(assist.tempfile, 'gettempdir', side_effect=OSError('无临时目录')):
                self.assertNotIn(str(custom_tmp.resolve()), assist.TEMP_ROOTS)
            assist.__dict__.pop('TEMP_ROOTS', None)
            with mock.patch.object(assist.tempfile, 'gettempdir', return_value=str(custom_tmp)):
                self.assertIn(str(custom_tmp.resolve()), assist.TEMP_ROOTS)
            # mock.patch.object(assist, 'TEMP_ROOTS', ...) 拦截 Grok 工作目录照样生效
            sub = custom_tmp / 'proj'
            sub.mkdir(parents=True, exist_ok=True)
            with mock.patch.object(assist, 'TEMP_ROOTS', (str(custom_tmp.resolve()),)):
                self.assert_refused('grok', directory=sub, words=('临时目录',))


