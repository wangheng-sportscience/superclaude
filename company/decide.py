"""待拍板事项：本机文件是根，拍板页负责收集老板本人的回话。"""
import copy
import datetime
import json
import mimetypes
import os
import re
import socket
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import ext, paths, roster

MAX_FILE_SIZE = 20 * 1024 * 1024
PREVIEW_OVER = 200 * 1024   # 比这大的图才另做一份小的预览
QUIET = 120          # ponytail: 固定等两分钟。他点完某部门最后一件之后这么久才送：几件一趟送完，也留出改主意的时间；嫌慢再调
MAX_TRIES = 3        # 叫不起来最多试几次；之后留在「回了没送达」里，等那位 leader 自己 `answers` 取
RECENT = 3 * 86400   # 回过三天以内的事还接着看：他可能回头改主意
SHANGHAI = datetime.timezone(datetime.timedelta(hours=8))
USER_AGENT = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
ONLINE_FIELDS = ('id', 'pid', 'dept', 'who', 'title', 'context', 'options', 'recommend', 'why', 'waiting',
                 'files', 'created', 'state', 'delivered', 'withdrawn_why')
INPUT_FIELDS = frozenset(('title', 'context', 'options', 'recommend', 'why', 'waiting', 'files', 'n'))
_ID = re.compile(r'^[a-z0-9]+(?:-[a-z0-9]+)*-\d+$')


class InputError(Exception):
    pass


class Unreachable(Exception):
    pass


class Rejected(Unreachable):
    """连上了，但拍板页不收这一件（太大、格式不对）：重试也没用，不能让它拦着别的事。"""


class NoKey(Exception):
    pass


def _key():
    try:
        key = paths.paiban_key_file().read_text(encoding='utf-8').strip()
    except FileNotFoundError:
        raise NoKey('还没有钥匙文件，拍板页还没装好') from None
    except OSError:
        raise NoKey('钥匙文件读不了，拍板页还没装好') from None
    if not key:
        raise NoKey('还没有钥匙文件，拍板页还没装好')
    return key


def _http(method, path, body=None, headers=None):
    request_headers = {'Authorization': 'Bearer ' + _key(), 'User-Agent': USER_AGENT}
    data = body
    if body is not None and not isinstance(body, bytes):
        data = json.dumps(body, ensure_ascii=False).encode('utf-8')
        request_headers['Content-Type'] = 'application/json'
    request_headers.update(headers or {})
    try:
        request = urllib.request.Request(paths.paiban_url() + path, data=data, headers=request_headers, method=method)
        # 12-10：原来一律 10 秒，公司网上整表（约 650 KB）和 3 MB 以上的附件常超时；附件发送是按总时长算的
        with urllib.request.urlopen(request, timeout=120 if isinstance(body, bytes) else 30) as response:
            status = response.status if hasattr(response, 'status') else response.getcode()
            payload = response.read()
    except urllib.error.HTTPError as e:
        if e.code in (400, 404, 409, 413):   # 401 / 403 是钥匙或线路的事，每一件都一样，仍算没连上
            try:
                why = json.loads(e.read().decode('utf-8')).get('error') or ''
            except (OSError, ValueError, AttributeError):
                why = ''
            raise Rejected('拍板页没收下 %s（HTTP %d）%s' % (path, e.code, '：' + str(why) if why else '')) from None
        raise Unreachable('拍板页返回错误（HTTP %d）' % e.code) from None
    except (TimeoutError, socket.timeout):
        raise Unreachable('连接拍板页超时') from None
    except (ValueError, TypeError):
        raise Unreachable('拍板页地址或钥匙格式不对') from None
    except (urllib.error.URLError, OSError):
        raise Unreachable('连不上拍板页，请检查网络') from None
    if not 200 <= status < 300:
        raise Unreachable('拍板页返回错误（HTTP %d）' % status)
    return status, payload


def _request(method, path, body=None, headers=None):
    _, payload = _http(method, path, body, headers)
    if not payload:
        return {}
    try:
        return json.loads(payload.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        raise Unreachable('拍板页回了读不懂的内容') from None


def _json_text(item):
    return json.dumps(item, ensure_ascii=False, indent=2) + '\n'


def _atomic_create(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + '.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(text)
            f.flush()
            roster._sync_file(f.fileno())
        os.link(tmp, str(path))
        os.unlink(tmp)
        roster._sync_dir(path.parent)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _write(path, item):
    roster._atomic_write(Path(path), _json_text(item))


def _item_path(item_id):
    if not isinstance(item_id, str) or not _ID.fullmatch(item_id):
        raise InputError('事项 id 格式不对：%s' % item_id)
    pid, _, number = item_id.rpartition('-')
    return paths.decisions_dir() / pid / (number + '.json')


def _read(path):
    item = paths.cached_json(Path(path), lambda d: d if isinstance(d, dict) else None)
    if item is None:
        raise InputError('本机事项读不了：%s' % path)
    return copy.deepcopy(item)


def _items(pid=None):
    root = paths.decisions_dir()
    if pid is not None:
        roots = [root / pid]
    else:
        roots = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name) if root.is_dir() else []
    found = []
    for directory in roots:
        if not directory.is_dir():
            continue
        files = (p for p in directory.glob('*.json') if p.stem.isdigit())
        for path in sorted(files, key=lambda p: int(p.stem)):
            try:
                item = _read(path)
            except InputError:
                continue   # 一份坏文件不能让清单和同步全停
            if item.get('id') == '%s-%d' % (directory.name, int(path.stem)):
                found.append((item, path))
    return found


def local_items(pid=None):
    return [item for item, _ in _items(pid)]


def _person(pid):
    person = roster.by_id(roster.load(), pid)
    if not person or person.get('role') not in ('leader', 'console'):
        raise InputError('编号必须是花名册里的 leader 或总裁办公室；员工要他定的事写进汇报，由 leader 上报')
    return person


def _validate(data):
    if not isinstance(data, dict):
        raise InputError('事项 JSON 要是一个对象')
    unknown = sorted(set(data) - INPUT_FIELDS)
    if unknown:
        raise InputError('事项字段不认识：%s' % unknown[0])
    if 'title' not in data:
        raise InputError('缺字段 title')
    for key in ('title', 'context', 'why', 'waiting'):
        value = data.get(key, '')
        if not isinstance(value, str) or key == 'title' and not value.strip():
            raise InputError('字段 %s 类型不对，要写成文字%s' % (key, '，title 还不能是空的' if key == 'title' else ''))
    if 'options' not in data:
        options = [{'key': 'A', 'label': '同意', 'desc': ''}, {'key': 'B', 'label': '不同意', 'desc': ''}]
    else:
        if not isinstance(data['options'], list):
            raise InputError('字段 options 类型不对，要是列表')
        options = []
        keys = set()
        for option in data['options']:
            if not isinstance(option, dict):
                raise InputError('options 里每项都要是对象')
            unknown = sorted(set(option) - {'key', 'label', 'desc'})
            if unknown:
                raise InputError('选项字段不认识：%s' % unknown[0])
            for key in ('key', 'label', 'desc'):
                if key not in option or not isinstance(option[key], str):
                    raise InputError('选项字段 %s 类型不对，要写成文字' % key)
            if not option['key'].strip() or not option['label'].strip():
                raise InputError('选项的 key、label 不能是空的')
            if option['key'] in keys:
                raise InputError('选项 key 重复：%s' % option['key'])
            keys.add(option['key'])
            options.append(dict(option))
    if 'recommend' in data and not isinstance(data['recommend'], str):
        raise InputError('字段 recommend 类型不对，要写成文字')
    recommend = data.get('recommend', '')
    if 'recommend' in data and recommend not in {o['key'] for o in options}:
        raise InputError('字段 recommend 必须是某个选项的 key：%s' % recommend)
    number = data.get('n')
    if number is not None and (isinstance(number, bool) or not isinstance(number, int) or number < 1):
        raise InputError('字段 n 要是大于 0 的整数')
    file_names = data.get('files', [])
    if not isinstance(file_names, list) or any(not isinstance(x, str) for x in file_names):
        raise InputError('字段 files 类型不对，要是本机绝对路径的列表')
    basenames = set()
    for name in file_names:
        path = Path(name)
        if not path.is_absolute():
            raise InputError('附件要用本机绝对路径：%s' % name)
        try:
            size = path.stat().st_size
            is_file = path.is_file()
        except OSError:
            size, is_file = 0, False
        if not is_file:
            raise InputError('附件不存在或不是文件：%s' % name)
        if size > MAX_FILE_SIZE:
            raise InputError('附件超过 20MB：%s' % name)
        if path.name in basenames:
            raise InputError('附件原名重复，context 里会分不清：%s' % path.name)
        basenames.add(path.name)
    return {'title': data['title'], 'context': data.get('context', ''), 'options': options, 'recommend': recommend,
            'why': data.get('why', ''), 'waiting': data.get('waiting', ''), 'files': file_names, 'n': number}


def _attachments(item_id, context, file_names):
    files = []
    for index, name in enumerate(file_names, 1):
        original = Path(name).name
        extension = re.sub(r'[^A-Za-z0-9]', '', Path(original).suffix[1:])
        new_name = 'f%d%s' % (index, '.' + extension if extension else '')
        pattern = r'(!\[[^\]\n]*\]\()' + re.escape(original) + r'\)'
        context = re.sub(pattern, lambda m: m.group(1) + new_name + ')', context)
        files.append({'name': new_name, 'url': '/f/%s/%s' % (item_id, new_name),
                      'type': mimetypes.guess_type(new_name)[0] or 'application/octet-stream',
                      'path': name, 'uploaded': False})
    return context, files


def _new_item(person, spec, number, created):
    item_id = '%s-%d' % (person['id'], number)
    context, files = _attachments(item_id, spec['context'], spec['files'])
    return {'id': item_id, 'pid': person['id'], 'dept': person.get('dept') or person.get('name', ''), 'who': person['role'],
            'title': spec['title'], 'context': context, 'options': spec['options'], 'recommend': spec['recommend'],
            'why': spec['why'], 'waiting': spec['waiting'], 'files': files, 'created': created,
            'state': 'open', 'delivered': False, 'withdrawn_why': '', 'pushed': False, 'answer': None, 'answers': []}


def _public(item):
    doc = {key: item[key] for key in ONLINE_FIELDS}
    doc['files'] = [{key: f[key] for key in ('name', 'url', 'type', 'preview') if key in f} for f in item.get('files', [])]
    return doc


def _preview(item_id, attachment, content):
    """大图另传一份小的给页面显示，点开还是原图：他那边连拍板页慢，原图一张要下十几秒。做不出来、小不了多少就不做。"""
    if not attachment['type'].startswith('image/') or len(content) <= PREVIEW_OVER:
        return
    small = ext.image_preview(attachment['path'])
    if not small or len(small) > len(content) * 3 // 4:
        return
    name = attachment['name'].rsplit('.', 1)[0] + '.preview.jpg'
    _request('PUT', '/api/files/%s/%s' % (item_id, name), small, {'Content-Type': 'image/jpeg'})
    attachment['preview'] = '/f/%s/%s' % (item_id, name)


def _push(item, path):
    for attachment in item.get('files', []):
        if attachment.get('uploaded'):
            continue
        try:
            content = Path(attachment['path']).read_bytes()
        except OSError:
            raise InputError('附件读不了：%s' % attachment['path']) from None
        _preview(item['id'], attachment, content)
        target = '/api/files/%s/%s' % (item['id'], attachment['name'])
        _request('PUT', target, content, {'Content-Type': attachment['type']})
        attachment['uploaded'] = True
        _write(path, item)
    _request('PUT', '/api/items/' + item['id'], _public(item))
    item['pushed'] = True
    _write(path, item)


def _created(now):
    moment = datetime.datetime.now(SHANGHAI) if now is None else datetime.datetime.fromtimestamp(now, SHANGHAI)
    return moment.replace(microsecond=0).isoformat()


def submit(pid, data, now=None):
    person = _person(pid)
    spec = _validate(data)
    directory = paths.decisions_dir() / pid
    used = [int(p.stem) for p in directory.glob('*.json') if p.stem.isdigit()] if directory.is_dir() else []
    largest = max(used) if used else 0
    number = spec['n'] if spec['n'] is not None else largest + 1
    if number <= largest:
        raise InputError('字段 n 必须大于这个编号已有的最大序号 %d' % largest)
    created = _created(now)
    while True:
        item = _new_item(person, spec, number, created)
        path = _item_path(item['id'])
        try:
            _atomic_create(path, _json_text(item))
            break
        except FileExistsError:
            number += 1
    _push(item, path)
    return item


def update(item_id, data):
    path = _item_path(item_id)
    old = _read(path)
    _person(old['pid'])
    spec = _validate(data)
    if spec['n'] is not None and spec['n'] != int(path.stem):
        raise InputError('update 不能改序号 n')
    context, files = _attachments(item_id, spec['context'], spec['files'])
    item = dict(old)
    for key in ('title', 'options', 'recommend', 'why', 'waiting'):
        item[key] = spec[key]
    item['context'], item['files'] = context, files
    item['pushed'] = False
    _write(path, item)
    _push(item, path)
    return item


def withdraw(item_id, reason=''):
    path = _item_path(item_id)
    item = _read(path)
    _person(item['pid'])
    item['state'], item['withdrawn_why'], item['pushed'] = 'withdrawn', reason, False
    _write(path, item)
    _push(item, path)
    return item


def _try_push(item, path):
    try:
        _push(item, path)
    except (Rejected, InputError):
        pass   # 只是这一件有毛病（附件没了、内容太大）：留着 pushed=False，`answers` 的汇总会报数，不拦别的事


def sync(pairs=None):
    """本机没推上去的补推，再把他的新回话取回来。连不上抛 Unreachable；单独一件推不上去不拦别的。"""
    if pairs is None:
        pairs = _items()
    for item, path in pairs:
        if not item.get('pushed'):
            try:
                _try_push(item, path)
            except Unreachable:
                continue   # 一件附件传超时别拦住所有部门取回话：留着 pushed=False 下轮补；真断网下面的拉取照样报错
    remote = _request('GET', '/api/items')
    rows = remote.get('items', []) if isinstance(remote, dict) else []
    if not isinstance(rows, list):
        raise Unreachable('拍板页回了读不懂的事项清单')
    online = {}
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get('id'), str):
            online[row['id']] = row
    for item, path in pairs:
        answer = (online.get(item['id']) or {}).get('answer')
        if not isinstance(answer, dict):
            continue
        current = item.get('answer')
        try:
            newer = current is None or float(answer['ts']) > float(current['ts'])
        except (KeyError, TypeError, ValueError):
            continue
        if not newer:
            continue
        item['answer'] = {'choice': answer.get('choice'), 'note': answer.get('note', ''), 'ts': answer['ts']}
        item.setdefault('answers', []).append(item['answer'])
        item['delivered'], item['pushed'] = False, False
        item.pop('tries', None)   # 新回话，重新算送了几次
        if item.get('state') != 'withdrawn':   # 撤回的事只记下他回过什么，不能被旧回话顶回来
            item['state'] = 'answered'
        _write(path, item)
        _try_push(item, path)
    return pairs


_SYNC_FN = sync


def _ts(answer):
    try:
        return float(answer['ts'])
    except (KeyError, TypeError, ValueError):
        return 0.0


def _wants_sync(items, now):
    """值不值得连一次拍板页：有没推上去的、没回的、回了没送达的，或者三天内回过的。"""
    for item in items:
        if not item.get('pushed') or item.get('state') == 'open':
            return True
        answer = item.get('answer')
        if item.get('state') == 'answered' and answer and (not item.get('delivered') or now - _ts(answer) < RECENT):
            return True
    return False


def _delivery_text(items):
    return ('【拍板页回话】老板在拍板页上回了下面 %d 件。这是他本人点的原话，只对这些事和这些选项有效；'
            '已经标成送达，不用再跑 answers。照此继续。\n\n' % len(items)
            + '\n\n'.join('\n'.join(_answer_lines(item)) for item in items))


def deliver(now=None):
    """任务栏每分钟那一轮调：取回他的新回话；谁有「回了没送达」的事、会话又空着，就带着回话原文把它叫起来（先停后叫），成了标已送达。
    返回 [(人, 一句话)…] 给日志。在忙的、卡在额度上的、历史超过换班线的不动：忙完这里再送，卡住的由续接叫起来后自己 `answers` 取。
    # ponytail: 不看他是不是正在那位 leader 的页上打字（和续接一样），碰上了丢的是没发出去的那句话；要防就看那个终端最近的输入时间。"""
    from . import agyrun, call, card, mail, resume   # 放这里：这几个很重，上报和取回话用不着
    now = time.time() if now is None else now
    agyrun.flush_pending_decision_marks()
    pairs = _items()
    if not _wants_sync([item for item, _ in pairs], now):
        return []   # 没有在等的事：不连网
    try:
        synced = sync(pairs) if sync is _SYNC_FN else sync()
    except (Unreachable, NoKey):
        return []
    if isinstance(synced, list):
        pairs = synced
    todo = {}
    for item, path in pairs:
        if item.get('state') == 'answered' and not item.get('delivered') and item.get('answer') and item.get('tries', 0) < MAX_TRIES:
            todo.setdefault(item.get('pid'), []).append((item, path))
    out = []
    doc = roster.load() if todo else None
    for pid, pairs in todo.items():
        if now - max(_ts(item['answer']) for item, _ in pairs) < QUIET:
            continue
        person = roster.by_id(doc, pid)
        if not person or person.get('archived'):
            continue
        if person.get('engine') == 'Agy' or roster.target_engine(doc, person) == 'Agy':
            continue
        if paths.mail_dir(pid).is_dir():
            done_refs = mail._active_decision_refs(pid, now=now, done_only=True)
            already = [(item, p) for item, p in pairs if _ts(item['answer']) <= done_refs.get(item['id'], float('-inf'))]
            if already:
                agyrun.mark_decision_refs([i['id'] for i, _ in already], delivered=True,
                                          ref_ts={i['id']: _ts(i['answer']) for i, _ in already})
                pairs = [(item, p) for item, p in pairs if _ts(item['answer']) > done_refs.get(item['id'], float('-inf'))]
            if pairs:
                in_flight = mail._active_decision_refs(pid, now=now, pending_only=True)
                pairs = [(item, p) for item, p in pairs if _ts(item['answer']) > in_flight.get(item['id'], float('-inf'))]
            if not pairs:
                continue
        if not person.get('sid') or resume.limit_event(person['sid']):
            continue
        if (call.history_tokens(person) or 0) > card.HANDOFF_AT:
            continue   # 该换班的长会话不戳（每戳一次都带着全部历史跑一轮）：换班后新会话开工会自己 answers 取
        result, detail = call.restart_idle(person, _delivery_text([item for item, _ in pairs]))
        if result == 'skip':
            continue
        for item, path in pairs:
            if result == 'fail':
                item['tries'] = item.get('tries', 0) + 1
                _write(path, item)
                continue
            item['delivered'], item['pushed'] = True, False
            _write(path, item)
            try:
                _push(item, path)
            except (Unreachable, NoKey, InputError):
                pass   # 本机已经记了送达；网页上的「已收到」下一轮同步补上
        if result == 'fail':   # 没送成也记一笔，但别和送到了的写成一样
            out.append((person, '送回话没送成（%d 件，第 %d 次）：%s' % (len(pairs), max(item['tries'] for item, _ in pairs), detail)))
        else:
            out.append((person, '送回话 %d 件：%s' % (len(pairs), detail)))
    return out


def _display_time(ts):
    return datetime.datetime.fromtimestamp(float(ts), SHANGHAI).strftime('%m-%d %H:%M')


def _answer_lines(item):
    answer = item['answer']
    choice = answer.get('choice')
    if choice is None:
        selected = '他没选选项'
    else:
        label = next((o.get('label', '') for o in item.get('options', []) if o.get('key') == choice), '')
        selected = '他选了：%s%s' % (choice, '（%s）' % label if label else '')
    lines = ['[%s] %s' % (item['id'], item['title']), selected]
    if answer.get('note'):
        lines.append('他的原话：%s' % answer['note'])
    lines.append('回话时间：' + _display_time(answer['ts']))
    return lines


def _load_input(name):
    try:
        return json.loads(Path(name).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise InputError('事项 JSON 读不了或格式不对：%s' % name) from None


def _ask(args, now=None):
    if args[:1] == ['--update']:
        if len(args) != 3:
            raise InputError('用法：superclaude ask --update <id> <事项.json>')
        item = update(args[1], _load_input(args[2]))
        return '已更新 %s：%s' % (item['id'], item['title'])
    if args[:1] == ['--withdraw']:
        if len(args) not in (2, 3):
            raise InputError('用法：superclaude ask --withdraw <id> [原因]')
        item = withdraw(args[1], args[2] if len(args) == 3 else '')
        return '已撤回 %s：%s' % (item['id'], item['title'])
    if len(args) != 2:
        raise InputError('用法：superclaude ask <编号> <事项.json>')
    item = submit(args[0], _load_input(args[1]), now=now)
    return '已上报 %s：%s' % (item['id'], item['title'])


def _answers(args, now=None):
    again = args[1:] == ['--again']
    if len(args) > 1 and not again:
        raise InputError('用法：superclaude answers [编号] [--again]')
    synced = sync()
    if not args:
        pairs = synced if isinstance(synced, list) else _items()
        items = [item for item, _ in pairs]
        open_count = sum(item.get('state') == 'open' for item in items)
        pending_count = sum(item.get('state') == 'answered' and not item.get('delivered') for item in items)
        stuck = sum(not item.get('pushed') for item in items)
        print('%d 件没回，%d 件回了没送达' % (open_count, pending_count) + ('，%d 件没推上拍板页' % stuck if stuck else ''))
        return
    pid = args[0]
    _person(pid)
    now = time.time() if now is None else now
    items = [item for item, _ in _items(pid)]
    answered = [item for item in items if item.get('state') == 'answered' and item.get('answer')]
    # 12-12：App leader 取回话时接了 | head -4，三件只看到第一件，另两件却已标成送达，他的追问晾了一个多小时。
    # 所以首行先报件数和全部编号；一天内送达过的，平时提一句，--again 能原样重看（不改状态）
    recent = [item for item in answered if item.get('delivered') and now - _ts(item['answer']) < 86400]
    pending = [item for item in answered if not item.get('delivered')] + (recent if again else [])
    ids = lambda group: '、'.join(item['id'] for item in group)
    if not pending:
        print('没有新回话')
        if recent:
            print('24 小时内送达过 %d 件：%s（重看：superclaude answers %s --again）' % (len(recent), ids(recent), pid))
        open_items = [item for item in items if item.get('state') == 'open']
        if open_items:
            print('还没回的：')
            for item in open_items:
                print('• [%s] %s' % (item['id'], item['title']))
        return
    print('%s %d 件：%s（只看到一部分就跑 superclaude answers %s --again 重看）' % ('24 小时内的回话' if again else '新回话', len(pending), ids(pending), pid))
    print('\n\n'.join('\n'.join(_answer_lines(item)) for item in pending))
    to_push = []
    for item in pending:
        if item.get('delivered'):
            continue   # --again 重看的：早就送达过，不重写、不重推
        path = _item_path(item['id'])
        item['delivered'], item['pushed'] = True, False
        _write(path, item)
        to_push.append((item, path))
    for item, path in to_push:
        try:
            _push(item, path)
        except (Unreachable, NoKey, InputError):
            pass   # 本机已经记了送达；网页上的「已收到」下一轮同步补上


def _open(link):
    if not ext.open_url(link):
        raise OSError('open 没成功')


def _copy(link):
    if not ext.copy(link):
        raise OSError('pbcopy 没成功')


def _paiban(args):
    if args == ['--url']:
        print(paths.paiban_url())
        return
    if args not in ([], ['--copy']):
        raise InputError('用法：superclaude 拍板 [--copy|--url]')
    link = paths.paiban_url() + '/#k=' + _key()
    try:
        if args:
            _copy(link)
            print('已复制，到手机上粘贴打开')
        else:
            _open(link)
            print('已打开拍板页')
    except (OSError, ext.ExtError):
        raise Unreachable('拍板页打不开，请稍后再试') from None


def main(argv, now=None):
    try:
        if argv[:1] in (['ask'], ['上报']):
            try:
                message = _ask(argv[1:], now=now)
            except Rejected as e:
                print(e)
                print('已存本机，但拍板页没收下：改好后用 superclaude ask --update <id> <事项.json> 重报')
                return 5
            except (Unreachable, NoKey) as e:
                if isinstance(e, NoKey):
                    print(e)
                print('没连上拍板页，已存本机，下次同步会补推')
                return 5
            print(message)
            print('拍板页 ' + paths.paiban_url())
        elif argv[:1] in (['answers'], ['回话']):
            _answers(argv[1:], now=now)
        elif not argv or argv[:1] in (['拍板'], ['paiban']):
            _paiban(argv[1:])
        else:
            raise InputError('用法：superclaude ask / answers / 拍板')
        return 0
    except InputError as e:
        print(e)
        return 2
    except NoKey as e:
        print(e)
        return 5
    except Rejected as e:
        print(e)
        return 5
    except Unreachable as e:
        print('没连上拍板页：%s' % e)
        return 5
