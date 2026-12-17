"""待拍板事项：本机文件是根，拍板页负责收集老板本人的回话。"""
import copy, datetime, json, mimetypes, os, re, socket, tempfile, time, urllib.error, urllib.request
from pathlib import Path
from . import ext, paths, roster
MAX_FILE_SIZE, PREVIEW_OVER = 20 * 1024 * 1024, 200 * 1024; QUIET, MAX_TRIES, RECENT = 120, 3, 3 * 86400; SHANGHAI = datetime.timezone(datetime.timedelta(hours=8))
USER_AGENT = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
ONLINE_FIELDS = ('id', 'pid', 'dept', 'who', 'title', 'context', 'options', 'recommend', 'why', 'waiting', 'files', 'created', 'state', 'delivered', 'withdrawn_why')
INPUT_FIELDS = frozenset(('title', 'context', 'options', 'recommend', 'why', 'waiting', 'files', 'n')); _ID = re.compile(r'^[a-z0-9]+(?:-[a-z0-9]+)*-\d+$'); _dir_cache, _roots_cache = {}, [0, ()]
class InputError(Exception): pass
class Unreachable(Exception): pass
class Rejected(Unreachable): pass
class NoKey(Exception): pass
def _key():
    try: key = paths.paiban_key_file().read_text(encoding='utf-8').strip()
    except FileNotFoundError: raise NoKey('还没有钥匙文件，拍板页还没装好') from None
    except OSError: raise NoKey('钥匙文件读不了，拍板页还没装好') from None
    if not key: raise NoKey('还没有钥匙文件，拍板页还没装好')
    return key
def _http(method, path, body=None, headers=None):
    req_headers = {'Authorization': 'Bearer ' + _key(), 'User-Agent': USER_AGENT}; data = body
    if body is not None and not isinstance(body, bytes): data = json.dumps(body, ensure_ascii=False).encode('utf-8'); req_headers['Content-Type'] = 'application/json'
    req_headers.update(headers or {})
    try:
        req = urllib.request.Request(paths.paiban_url() + path, data=data, headers=req_headers, method=method)
        with urllib.request.urlopen(req, timeout=120 if isinstance(body, bytes) else 30) as resp:
            st = resp.status if hasattr(resp, 'status') else resp.getcode(); payload = resp.read()
    except urllib.error.HTTPError as e:
        if e.code in (400, 404, 409, 413):
            why = paths.try_or(lambda: json.loads(e.read().decode('utf-8')).get('error') or '', '', (OSError, ValueError, AttributeError))
            raise Rejected('拍板页没收下 %s（HTTP %d）%s' % (path, e.code, '：' + str(why) if why else '')) from None
        raise Unreachable('拍板页返回错误（HTTP %d）' % e.code) from None
    except (TimeoutError, socket.timeout): raise Unreachable('连接拍板页超时') from None
    except (ValueError, TypeError): raise Unreachable('拍板页地址或钥匙格式不对') from None
    except (urllib.error.URLError, OSError): raise Unreachable('连不上拍板页，请检查网络') from None
    if not 200 <= st < 300: raise Unreachable('拍板页返回错误（HTTP %d）' % st)
    return st, payload
def _request(method, path, body=None, headers=None):
    _, payload = _http(method, path, body, headers)
    if not payload: return {}
    try: return json.loads(payload.decode('utf-8'))
    except (ValueError, UnicodeDecodeError): raise Unreachable('拍板页回了读不懂的内容') from None
def _json_text(item): return json.dumps(item, ensure_ascii=False, indent=2) + '\n'
def _atomic_create(path, text):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True); fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + '.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f: f.write(text); f.flush(); roster._sync_file(f.fileno())
        os.link(tmp, str(path)); os.unlink(tmp); roster._sync_dir(path.parent)
    except BaseException:
        if os.path.exists(tmp): os.unlink(tmp)
        raise
def _write(path, item): roster._atomic_write(Path(path), _json_text(item))
def _item_path(item_id):
    if not isinstance(item_id, str) or not _ID.fullmatch(item_id): raise InputError('事项 id 格式不对：%s' % item_id)
    pid, _, number = item_id.rpartition('-'); return paths.decisions_dir() / pid / (number + '.json')
def _read_raw(path: Path):
    item = paths.cached_json(path, lambda d: d if isinstance(d, dict) else None)
    if item is None: raise InputError('本机事项读不了：%s' % path)
    return item
def _read(path): return copy.deepcopy(_read_raw(Path(path)))
def _scan_dept_dir(directory: Path) -> list:
    key_dir, now_m = str(directory), time.monotonic(); hit = _dir_cache.get(key_dir)
    try:
        d_mt = directory.stat().st_mtime_ns
        if hit and hit[0] == d_mt and len(hit[2]) > 32 and 0 <= now_m - hit[1] < 0.25: return hit[3]
        entries = []
        with os.scandir(key_dir) as it:
            for e in it:
                if e.name.endswith('.json') and e.name[:-5].isdigit(): st = e.stat(); entries.append((int(e.name[:-5]), st.st_mtime_ns, st.st_size, e.path))
    except OSError: _dir_cache.pop(key_dir, None); return []
    entries.sort(key=lambda x: x[0]); sig = tuple((n, m, s) for n, m, s, _ in entries)
    if hit and hit[2] == sig: _dir_cache[key_dir] = (d_mt, now_m, sig, hit[3]); return hit[3]
    dept_id, pairs = directory.name, []
    for num, _, _, fpath in entries:
        p = Path(fpath)
        try: item = _read_raw(p)
        except InputError: continue
        if item.get('id') == '%s-%d' % (dept_id, num): pairs.append((item, p))
    _dir_cache[key_dir] = (d_mt, now_m, sig, pairs); return pairs
def _items(pid=None, readonly: bool = False):
    root = paths.decisions_dir()
    if pid is not None: roots = [root / pid]
    else:
        r_mt = paths.try_or(lambda: (str(root), root.stat().st_mtime_ns), None, OSError)
        if r_mt and _roots_cache[0] == r_mt: roots = _roots_cache[1]
        else:
            roots = tuple(paths.try_or(lambda: [Path(e.path) for e in sorted(os.scandir(str(root)), key=lambda x: x.name) if e.is_dir()], [], OSError))
            if r_mt: _roots_cache[0], _roots_cache[1] = r_mt, roots
    out = []
    for d in roots:
        if readonly:
            for raw, p in _scan_dept_dir(d): out.append((dict(raw), p))
            continue
        if not d.is_dir(): continue
        for p in sorted((x for x in d.glob('*.json') if x.stem.isdigit()), key=lambda x: int(x.stem)):
            try: it = _read(p)
            except InputError: continue
            if it.get('id') == '%s-%d' % (d.name, int(p.stem)): out.append((it, p))
    return out
def local_items(pid=None): return [item for item, _ in _items(pid, readonly=True)]
def _person(pid):
    person = roster.by_id(roster.load(), pid)
    if not person or person.get('role') not in ('leader', 'console'): raise InputError('编号必须是花名册里的 leader 或总裁办公室；员工要他定的事写进汇报，由 leader 上报')
    return person
def _validate(data):
    if not isinstance(data, dict): raise InputError('事项 JSON 要是一个对象')
    unknown = sorted(set(data) - INPUT_FIELDS)
    if unknown: raise InputError('事项字段不认识：%s' % unknown[0])
    if 'title' not in data: raise InputError('缺字段 title')
    for key in ('title', 'context', 'why', 'waiting'):
        val = data.get(key, '')
        if not isinstance(val, str) or (key == 'title' and not val.strip()): raise InputError('字段 %s 类型不对，要写成文字%s' % (key, '，title 还不能是空的' if key == 'title' else ''))
    if 'options' not in data: options = [{'key': 'A', 'label': '同意', 'desc': ''}, {'key': 'B', 'label': '不同意', 'desc': ''}]
    else:
        if not isinstance(data['options'], list): raise InputError('字段 options 类型不对，要是列表')
        options, keys = [], set()
        for opt in data['options']:
            if not isinstance(opt, dict): raise InputError('options 里每项都要是对象')
            unk = sorted(set(opt) - {'key', 'label', 'desc'})
            if unk: raise InputError('选项字段不认识：%s' % unk[0])
            for k in ('key', 'label', 'desc'):
                if k not in opt or not isinstance(opt[k], str): raise InputError('选项字段 %s 类型不对，要写成文字' % k)
            if not opt['key'].strip() or not opt['label'].strip(): raise InputError('选项的 key、label 不能是空的')
            if opt['key'] in keys: raise InputError('选项 key 重复：%s' % opt['key'])
            keys.add(opt['key']); options.append(dict(opt))
    if 'recommend' in data and not isinstance(data['recommend'], str): raise InputError('字段 recommend 类型不对，要写成文字')
    recommend = data.get('recommend', '')
    if 'recommend' in data and recommend not in {o['key'] for o in options}: raise InputError('字段 recommend 必须是某个选项的 key：%s' % recommend)
    num = data.get('n')
    if num is not None and (isinstance(num, bool) or not isinstance(num, int) or num < 1): raise InputError('字段 n 要是大于 0 的整数')
    fnames = data.get('files', [])
    if not isinstance(fnames, list) or any(not isinstance(x, str) for x in fnames): raise InputError('字段 files 类型不对，要是本机绝对路径的列表')
    basenames = set()
    for name in fnames:
        path = Path(name)
        if not path.is_absolute(): raise InputError('附件要用本机绝对路径：%s' % name)
        try: size, is_file = path.stat().st_size, path.is_file()
        except OSError: size, is_file = 0, False
        if not is_file: raise InputError('附件不存在或不是文件：%s' % name)
        if size > MAX_FILE_SIZE: raise InputError('附件超过 20MB：%s' % name)
        if path.name in basenames: raise InputError('附件原名重复，context 里会分不清：%s' % path.name)
        basenames.add(path.name)
    return {'title': data['title'], 'context': data.get('context', ''), 'options': options, 'recommend': recommend,
            'why': data.get('why', ''), 'waiting': data.get('waiting', ''), 'files': fnames, 'n': num}
def _attachments(item_id, context, file_names):
    files = []
    for idx, name in enumerate(file_names, 1):
        orig = Path(name).name; ext_s = re.sub(r'[^A-Za-z0-9]', '', Path(orig).suffix[1:]); new_name = 'f%d%s' % (idx, '.' + ext_s if ext_s else '')
        context = re.sub(r'(!\[[^\]\n]*\]\()' + re.escape(orig) + r'\)', lambda m: m.group(1) + new_name + ')', context)
        files.append({'name': new_name, 'url': '/f/%s/%s' % (item_id, new_name), 'type': mimetypes.guess_type(new_name)[0] or 'application/octet-stream',
                      'path': name, 'uploaded': False})
    return context, files
def _new_item(person, spec, number, created):
    item_id = '%s-%d' % (person['id'], number); context, files = _attachments(item_id, spec['context'], spec['files'])
    return {'id': item_id, 'pid': person['id'], 'dept': person.get('dept') or person.get('name', ''), 'who': person['role'],
            'title': spec['title'], 'context': context, 'options': spec['options'], 'recommend': spec['recommend'],
            'why': spec['why'], 'waiting': spec['waiting'], 'files': files, 'created': created,
            'state': 'open', 'delivered': False, 'withdrawn_why': '', 'pushed': False, 'answer': None, 'answers': []}
def _public(item):
    doc = {k: item[k] for k in ONLINE_FIELDS}; doc['files'] = [{k: f[k] for k in ('name', 'url', 'type', 'preview') if k in f} for f in item.get('files', [])]; return doc
def _preview(item_id, attachment, content):
    if not attachment['type'].startswith('image/') or len(content) <= PREVIEW_OVER: return
    small = ext.image_preview(attachment['path'])
    if not small or len(small) > len(content) * 3 // 4: return
    name = attachment['name'].rsplit('.', 1)[0] + '.preview.jpg'; _request('PUT', '/api/files/%s/%s' % (item_id, name), small, {'Content-Type': 'image/jpeg'})
    attachment['preview'] = '/f/%s/%s' % (item_id, name)
def _push(item, path):
    for att in item.get('files', []):
        if att.get('uploaded'): continue
        try: content = Path(att['path']).read_bytes()
        except OSError: raise InputError('附件读不了：%s' % att['path']) from None
        _preview(item['id'], att, content); _request('PUT', '/api/files/%s/%s' % (item['id'], att['name']), content, {'Content-Type': att['type']}); att['uploaded'] = True
        _write(path, item)
    _request('PUT', '/api/items/' + item['id'], _public(item)); item['pushed'] = True; _write(path, item)
def _created(now): m = datetime.datetime.now(SHANGHAI) if now is None else datetime.datetime.fromtimestamp(now, SHANGHAI); return m.replace(microsecond=0).isoformat()
def submit(pid, data, now=None):
    person, spec = _person(pid), _validate(data); d = paths.decisions_dir() / pid; used = [int(p.stem) for p in d.glob('*.json') if p.stem.isdigit()] if d.is_dir() else []
    largest = max(used) if used else 0; num = spec['n'] if spec['n'] is not None else largest + 1
    if num <= largest: raise InputError('字段 n 必须大于这个编号已有的最大序号 %d' % largest)
    created = _created(now)
    while True:
        item = _new_item(person, spec, num, created); path = _item_path(item['id'])
        try: _atomic_create(path, _json_text(item)); break
        except FileExistsError: num += 1
    _push(item, path); return item
def update(item_id, data):
    path = _item_path(item_id); old = _read(path); _person(old['pid']); spec = _validate(data)
    if spec['n'] is not None and spec['n'] != int(path.stem): raise InputError('update 不能改序号 n')
    context, files = _attachments(item_id, spec['context'], spec['files']); item = dict(old, context=context, files=files, pushed=False)
    for k in ('title', 'options', 'recommend', 'why', 'waiting'): item[k] = spec[k]
    _write(path, item); _push(item, path); return item
def withdraw(item_id, reason=''):
    path = _item_path(item_id); item = _read(path); _person(item['pid']); item['state'], item['withdrawn_why'], item['pushed'] = 'withdrawn', reason, False; _write(path, item)
    _push(item, path); return item
def _try_push(item, path): paths.silent(lambda: _push(item, path), (Rejected, InputError))
def sync(pairs=None):
    pairs = _items() if pairs is None else pairs
    for item, path in pairs:
        if not item.get('pushed'):
            try: _try_push(item, path)
            except Unreachable: continue
    remote = _request('GET', '/api/items'); rows = remote.get('items', []) if isinstance(remote, dict) else []
    if not isinstance(rows, list): raise Unreachable('拍板页回了读不懂的事项清单')
    online = {r['id']: r for r in rows if isinstance(r, dict) and isinstance(r.get('id'), str)}
    for item, path in pairs:
        ans = (online.get(item['id']) or {}).get('answer')
        if not isinstance(ans, dict): continue
        cur = item.get('answer')
        try:
            if not (cur is None or float(ans['ts']) > float(cur['ts'])): continue
        except (KeyError, TypeError, ValueError): continue
        item['answer'] = {'choice': ans.get('choice'), 'note': ans.get('note', ''), 'ts': ans['ts']}; item.setdefault('answers', []).append(item['answer'])
        item['delivered'], item['pushed'] = False, False; item.pop('tries', None)
        if item.get('state') != 'withdrawn': item['state'] = 'answered'
        _write(path, item); _try_push(item, path)
    return pairs
_SYNC_FN = sync
def _ts(answer): return paths.try_or(lambda: float(answer['ts']), 0.0, (KeyError, TypeError, ValueError))
def _wants_sync(items, now):
    return any(not it.get('pushed') or it.get('state') == 'open' or
               (it.get('state') == 'answered' and it.get('answer') and (not it.get('delivered') or now - _ts(it['answer']) < RECENT)) for it in items)
def _delivery_text(items):
    return ('【拍板页回话】老板在拍板页上回了下面 %d 件。这是他本人点的原话，只对这些事和这些选项有效；' '已经标成送达，不用再跑 answers。照此继续。\n\n' % len(items) + '\n\n'.join('\n'.join(_answer_lines(it)) for it in items))
def deliver(now=None):
    from . import agyrun, call, card, mail, resume
    now = time.time() if now is None else now; agyrun.flush_pending_decision_marks(); pairs = _items()
    if not _wants_sync([it for it, _ in pairs], now): return []
    try: synced = sync(pairs) if sync is _SYNC_FN else sync()
    except (Unreachable, NoKey): return []
    if isinstance(synced, list): pairs = synced
    todo = {}
    for it, p in pairs:
        if it.get('state') == 'answered' and not it.get('delivered') and it.get('answer') and it.get('tries', 0) < MAX_TRIES: todo.setdefault(it.get('pid'), []).append((it, p))
    out, doc = [], (roster.load() if todo else None)
    for pid, grp in todo.items():
        if now - max(_ts(it['answer']) for it, _ in grp) < QUIET: continue
        person = roster.by_id(doc, pid)
        if not person or person.get('archived') or person.get('engine') == 'Agy' or roster.target_engine(doc, person) == 'Agy': continue
        if paths.mail_dir(pid).is_dir():
            done_refs = mail._active_decision_refs(pid, now=now, done_only=True)
            already = [(it, p) for it, p in grp if _ts(it['answer']) <= done_refs.get(it['id'], float('-inf'))]
            if already:
                agyrun.mark_decision_refs([i['id'] for i, _ in already], delivered=True, ref_ts={i['id']: _ts(i['answer']) for i, _ in already})
                grp = [(it, p) for it, p in grp if _ts(it['answer']) > done_refs.get(it['id'], float('-inf'))]
            if grp:
                in_fl = mail._active_decision_refs(pid, now=now, pending_only=True); grp = [(it, p) for it, p in grp if _ts(it['answer']) > in_fl.get(it['id'], float('-inf'))]
            if not grp: continue
        if not person.get('sid') or resume.limit_event(person['sid']) or (call.history_tokens(person) or 0) > card.HANDOFF_AT: continue
        result, detail = call.restart_idle(person, _delivery_text([it for it, _ in grp]))
        if result == 'skip': continue
        for it, p in grp:
            if result == 'fail': it['tries'] = it.get('tries', 0) + 1; _write(p, it)
            else: it['delivered'], it['pushed'] = True, False; _write(p, it); paths.silent(lambda: _push(it, p), (Unreachable, NoKey, InputError))
        if result == 'fail': out.append((person, '送回话没送成（%d 件，第 %d 次）：%s' % (len(grp), max(i['tries'] for i, _ in grp), detail)))
        else: out.append((person, '送回话 %d 件：%s' % (len(grp), detail)))
    return out
def _display_time(ts): return datetime.datetime.fromtimestamp(float(ts), SHANGHAI).strftime('%m-%d %H:%M')
def _answer_lines(item):
    ans = item['answer']; ch = ans.get('choice')
    if ch is None: sel = '他没选选项'
    else: lbl = next((o.get('label', '') for o in item.get('options', []) if o.get('key') == ch), ''); sel = '他选了：%s%s' % (ch, '（%s）' % lbl if lbl else '')
    lines = ['[%s] %s' % (item['id'], item['title']), sel]
    if ans.get('note'): lines.append('他的原话：%s' % ans['note'])
    lines.append('回话时间：' + _display_time(ans['ts'])); return lines
def _load_input(name):
    try: return json.loads(Path(name).read_text(encoding='utf-8'))
    except (OSError, ValueError): raise InputError('事项 JSON 读不了或格式不对：%s' % name) from None
def _ask(args, now=None):
    if args[:1] == ['--update']:
        if len(args) != 3: raise InputError('用法：superclaude ask --update <id> <事项.json>')
        it = update(args[1], _load_input(args[2])); return '已更新 %s：%s' % (it['id'], it['title'])
    if args[:1] == ['--withdraw']:
        if len(args) not in (2, 3): raise InputError('用法：superclaude ask --withdraw <id> [原因]')
        it = withdraw(args[1], args[2] if len(args) == 3 else ''); return '已撤回 %s：%s' % (it['id'], it['title'])
    if len(args) != 2: raise InputError('用法：superclaude ask <编号> <事项.json>')
    it = submit(args[0], _load_input(args[1]), now=now); return '已上报 %s：%s' % (it['id'], it['title'])
def _answers(args, now=None):
    again = args[1:] == ['--again']
    if len(args) > 1 and not again: raise InputError('用法：superclaude answers [编号] [--again]')
    synced = sync()
    if not args:
        items = [it for it, _ in (synced if isinstance(synced, list) else _items())]; op = sum(it.get('state') == 'open' for it in items)
        pd = sum(it.get('state') == 'answered' and not it.get('delivered') for it in items); sk = sum(not it.get('pushed') for it in items)
        print('%d 件没回，%d 件回了没送达' % (op, pd) + ('，%d 件没推上拍板页' % sk if sk else '')); return
    pid = args[0]; _person(pid); now = time.time() if now is None else now; items = [it for it, _ in _items(pid)]
    answered = [it for it in items if it.get('state') == 'answered' and it.get('answer')]
    recent = [it for it in answered if it.get('delivered') and now - _ts(it['answer']) < 86400]
    pending = [it for it in answered if not it.get('delivered')] + (recent if again else []); ids = lambda g: '、'.join(it['id'] for it in g)
    if not pending:
        print('没有新回话')
        if recent: print('24 小时内送达过 %d 件：%s（重看：superclaude answers %s --again）' % (len(recent), ids(recent), pid))
        open_items = [it for it in items if it.get('state') == 'open']
        if open_items: print('还没回的：\n' + '\n'.join('• [%s] %s' % (it['id'], it['title']) for it in open_items))
        return
    print('%s %d 件：%s（只看到一部分就跑 superclaude answers %s --again 重看）' % ('24 小时内的回话' if again else '新回话', len(pending), ids(pending), pid))
    print('\n\n'.join('\n'.join(_answer_lines(it)) for it in pending)); to_push = []
    for it in pending:
        if not it.get('delivered'): p = _item_path(it['id']); it['delivered'], it['pushed'] = True, False; _write(p, it); to_push.append((it, p))
    for it, p in to_push: paths.silent(lambda: _push(it, p), (Unreachable, NoKey, InputError))
def _open(link):
    if not ext.open_url(link): raise OSError('open 没成功')
def _copy(link):
    if not ext.copy(link): raise OSError('pbcopy 没成功')
def _paiban(args):
    if args == ['--url']: print(paths.paiban_url()); return
    if args not in ([], ['--copy']): raise InputError('用法：superclaude 拍板 [--copy|--url]')
    link = paths.paiban_url() + '/#k=' + _key()
    try: (_copy if args else _open)(link); print('已复制，到手机上粘贴打开' if args else '已打开拍板页')
    except (OSError, ext.ExtError): raise Unreachable('拍板页打不开，请稍后再试') from None
def main(argv, now=None):
    try:
        if argv[:1] in (['ask'], ['上报']):
            try: msg = _ask(argv[1:], now=now)
            except Rejected as e: print('%s\n已存本机，但拍板页没收下：改好后用 superclaude ask --update <id> <事项.json> 重报' % e); return 5
            except (Unreachable, NoKey) as e:
                if isinstance(e, NoKey): print(e)
                print('没连上拍板页，已存本机，下次同步会补推'); return 5
            print('%s\n拍板页 %s' % (msg, paths.paiban_url()))
        elif argv[:1] in (['answers'], ['回话']): _answers(argv[1:], now=now)
        elif not argv or argv[:1] in (['拍板'], ['paiban']): _paiban(argv[1:])
        else: raise InputError('用法：superclaude ask / answers / 拍板')
        return 0
    except InputError as e: print(e); return 2
    except (NoKey, Rejected) as e: print(e); return 5
    except Unreachable as e: print('没连上拍板页：%s' % e); return 5
