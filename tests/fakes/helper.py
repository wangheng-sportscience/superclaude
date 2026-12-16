import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

AGY_OK = ('{"conversation_id":"db76274e-76b6-4b7c-9849-3acf8c009a39","status":"SUCCESS","response":"OK\\n",'
          '"duration_seconds":1.766227,"num_turns":1,"usage":{"input_tokens":7100,"output_tokens":4,"thinking_tokens":0,'
          '"cache_read_tokens":8755,"total_tokens":7104}}\n')


def run(engine):
    d = Path(os.environ['FAKE_DIR'])
    args = sys.argv[1:]
    prompt = (Path(args[args.index('--prompt-file') + 1]).read_text(encoding='utf-8') if '--prompt-file' in args
              else args[args.index('-p') + 1] if '-p' in args else args[-1])
    null = os.fstat(0).st_rdev == os.stat('/dev/null').st_rdev
    row = {
        'argv': args,
        'cwd': os.getcwd(),
        'pid': os.getpid(),
        'pgid': os.getpgid(0),
        'stdin_devnull': null,
        'thinking': os.environ.get('KIMI_MODEL_THINKING_EFFORT'),
        'memory': os.environ.get('GROK_MEMORY'),
        'dsh_home': os.environ.get('DSH_HOME'),
        'dsh_mode': os.environ.get('DSH_PERMISSION_MODE'),
        'env_keys': sorted(os.environ),
        'home': os.environ.get('HOME'),
        'tmpdir': os.environ.get('TMPDIR'),
        'path': os.environ.get('PATH'),
    }
    with (d / (engine + '-calls.jsonl')).open('a', encoding='utf-8') as f:
        f.write(json.dumps(row, ensure_ascii=False) + '\n')
    (d / (engine + '-prompt.txt')).write_text(prompt, encoding='utf-8')

    def read(name, default=None):
        p = d / name
        return p.read_text(encoding='utf-8') if p.exists() else default

    if (d / 'agy_do').exists() and engine == 'agy':
        for item in json.loads((d / 'agy_do').read_text(encoding='utf-8')):
            Path(item['path']).parent.mkdir(parents=True, exist_ok=True)
            Path(item['path']).write_text(item['text'], encoding='utf-8')

    if (d / 'helper_grandchild').exists():
        child = subprocess.Popen([sys.executable, '-c',
                                  'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (d / (engine + '-grandchild.pid')).write_text(str(child.pid), encoding='utf-8')
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    sleep = read(engine + '_sleep', read('helper_sleep'))
    if sleep:
        time.sleep(float(sleep))
    out = AGY_OK if engine == 'agy' else engine + ' stdout\n' + ('x' * 320 if engine == 'grok' else '')
    sys.stdout.write(read(engine + '_stdout', read('helper_stdout', out)))
    sys.stdout.flush()
    sys.stderr.write(read(engine + '_stderr', read('helper_stderr', '' if engine == 'agy' else engine + ' stderr\n')))
    sys.stderr.flush()
    return int(read(engine + '_rc', read('helper_rc', '0')).strip())
