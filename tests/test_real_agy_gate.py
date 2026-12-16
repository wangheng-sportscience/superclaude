"""自测真机验收关卡 tests/gate/real_agy.py：用假 COMPANY_AGY 完整走通全部关卡断言，不花真额度、不碰正式数据。"""
import json
import os
import subprocess
import sys

from tests.helpers import REPO, Case


class TestRealAgyGate(Case):
    def gate(self, **env):
        """用假 agy 跑一遍关卡，要求全过；env 是额外的环境变量。"""
        gate = REPO / 'tests' / 'gate' / 'real_agy.py'
        self.fake('agy_stdout', json.dumps({
            'conversation_id': 'db76274e-76b6-4b7c-9849-3acf8c009a39',
            'status': 'SUCCESS',
            'response': '已新建文件。\n暗号 青柠-7391\n',
            'duration_seconds': 1.2,
            'num_turns': 1,
            'usage': {'input_tokens': 100, 'output_tokens': 20, 'total_tokens': 120},
        }, ensure_ascii=False) + '\n')
        # 包装假 agy：在它的工作目录（关卡的仓库）里建 agy_note.txt；第一次真写文件跑需要 0.6s 好让轮询抓到「帮 试验部」；
        # 如果任务单要 sleep 240（测 SIGTERM），就睡 30s
        script = (
            '#!/usr/bin/python3\n'
            'import os, sys, time\n'
            'args = sys.argv[1:]\n'
            'if "-p" in args:\n'
            '    prompt = args[args.index("-p") + 1]\n'
            '    open("agy_note.txt", "w").write("done\\n")\n'
            '    time.sleep(30 if "sleep 240" in prompt else 0.6)\n'
            'os.environ["FAKE_DIR"] = %r\n'
            'os.execv("/usr/bin/python3", ["/usr/bin/python3", %r] + args)\n'
        ) % (str(self.tmp), str(REPO / 'tests' / 'fakes' / 'agy'))
        wrapper = self.tmp / 'agy-gate-fake'
        wrapper.write_text(script, encoding='utf-8')
        wrapper.chmod(0o755)
        run_env = dict(os.environ, COMPANY_AGY=str(wrapper), COMPANY_AGY_SETTINGS=str(self.tmp / 'agy-settings.json'))
        run_env.pop('COMPANY_GATE_TMP', None)
        run_env.update(env)
        r = subprocess.run([sys.executable, str(gate)], capture_output=True, text=True, timeout=60, env=run_env)
        self.assertEqual(r.returncode, 0, r.stdout + '\n' + r.stderr)
        self.assertIn('没过 0', r.stdout)
        return r

    def test_real_agy_gate_script_passes_end_to_end_with_fake_agy(self):
        work_tmp = self.tmp / 'gate-run'
        self.gate(COMPANY_GATE_TMP=str(work_tmp))
        self.assertTrue(work_tmp.is_dir())   # 别人给的目录不删

    def test_passing_gate_removes_the_temp_dir_it_made_itself(self):
        home = self.tmp / 'home'
        home.mkdir()
        r = self.gate(HOME=str(home))
        self.assertEqual(list(home.glob('agent-company-gate-agy-*')), [])
        self.assertNotIn('临时目录', r.stdout.strip().splitlines()[-1])
