// 拍板页：老板一个人用的待拍板网页 + 命令行同步用的接口。
// 根在本机文件里（~/agent-company-data/decisions），这里只是把它们显示出来、收他的回话。
// 接口约定见 docs/手册.md「待拍板」一节。
import PAGE from './page.html';
import LOGIN from './login.html';

const ID = /^[a-z0-9]+(-[a-z0-9]+)*-\d+$/;
const NAME = /^[A-Za-z0-9_-][A-Za-z0-9._-]*$/;
const KEY = /^[0-9a-f]{64}$/;
const MAX_FILE = 20 * 1024 * 1024;
const MAX_DOC = 1024 * 1024;       // D1 一格最多 2MB，留一半
const MAX_NOTE = 4000;

const json = (data, status = 200) => new Response(JSON.stringify(data), {
  status, headers: { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' },
});
const fail = (status, msg) => json({ error: msg }, status);
const html = (body) => new Response(body, {
  headers: {
    'content-type': 'text/html; charset=utf-8',   // 不写 charset 中文会乱码
    'cache-control': 'no-store',
    'referrer-policy': 'no-referrer',
    'x-robots-tag': 'noindex, nofollow',
    'content-security-policy': "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src 'self' data:; media-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
  },
});
const now = () => Math.floor(Date.now() / 1000);

// 定时安全比较：先各自哈希，长度就一样了
async function same(a, b) {
  const enc = new TextEncoder();
  const [x, y] = await Promise.all([a, b].map((s) => crypto.subtle.digest('SHA-256', enc.encode(s))));
  return crypto.subtle.timingSafeEqual(x, y);
}

// 事项的 updated 和回话的 ts 共用的时刻：同一件事上严格递增。
// 这样「上报」和「回话」哪怕落在同一秒也分得出先后——网页靠它判断最新这次回话送到没有，命令行靠它认出他又改了主意。
async function stamp(env, id) {
  const [i, a] = await env.DB.batch([
    env.DB.prepare('SELECT updated FROM items WHERE id = ?1').bind(id),
    env.DB.prepare('SELECT ts FROM answers WHERE id = ?1').bind(id),
  ]);
  return Math.max(now(), ((i.results[0] || {}).updated || 0) + 1, ((a.results[0] || {}).ts || 0) + 1);
}

// 回 'bearer'（命令行）/ 'cookie'（浏览器）/ ''（没登录）
async function who(req, env) {
  if (!KEY.test(env.KEY || '')) return '';
  const h = req.headers.get('authorization') || '';
  if (h.startsWith('Bearer ')) return (await same(h.slice(7), env.KEY)) ? 'bearer' : '';
  const c = (req.headers.get('cookie') || '').match(/(?:^|;\s*)k=([0-9a-f]{64})(?:;|$)/);
  return c && (await same(c[1], env.KEY)) ? 'cookie' : '';
}

async function body(req, max) {
  if (!(req.headers.get('content-type') || '').startsWith('application/json')) return null;
  const text = await req.text();
  if (text.length > max) return null;
  try {
    const v = JSON.parse(text);
    return v && typeof v === 'object' && !Array.isArray(v) ? v : null;
  } catch (e) {
    return null;
  }
}

async function listItems(env) {
  const [items, answers] = await env.DB.batch([
    env.DB.prepare('SELECT id, doc, updated FROM items'),
    env.DB.prepare('SELECT id, choice, note, ts FROM answers'),
  ]);
  const by = Object.fromEntries(answers.results.map((a) => [a.id, { choice: a.choice, note: a.note, ts: a.ts }]));
  return json({
    items: items.results.map((r) => ({ id: r.id, doc: JSON.parse(r.doc), updated: r.updated, answer: by[r.id] || null })),
    now: now(),
  });
}

async function putItem(req, env, id) {
  const doc = await body(req, MAX_DOC);
  if (!doc) return fail(400, '事项要是一个 JSON 对象，且不超过 1MB');
  if (typeof doc.title !== 'string' || !doc.title.trim()) return fail(400, '事项缺 title');
  const t = await stamp(env, id);
  await env.DB.prepare('INSERT INTO items (id, doc, updated) VALUES (?1, ?2, ?3) ON CONFLICT(id) DO UPDATE SET doc = excluded.doc, updated = excluded.updated')
    .bind(id, JSON.stringify({ ...doc, id }), t).run();
  return json({ ok: true, updated: t });
}

async function deleteItem(env, id) {
  await env.DB.batch([
    env.DB.prepare('DELETE FROM items WHERE id = ?1').bind(id),
    env.DB.prepare('DELETE FROM answers WHERE id = ?1').bind(id),
  ]);
  const files = await env.FILES.list({ prefix: id + '/' });
  await Promise.all(files.keys.map((k) => env.FILES.delete(k.name)));
  return json({ ok: true });
}

async function answer(req, env, id) {
  const b = await body(req, MAX_NOTE * 8);
  if (!b) return fail(400, '回话要是 JSON');
  const row = await env.DB.prepare('SELECT doc FROM items WHERE id = ?1').bind(id).first();
  if (!row) return fail(404, '没有这件事：' + id);
  const doc = JSON.parse(row.doc);
  if (doc.state === 'withdrawn') return fail(409, '这件事已经撤回了');
  const choice = b.choice == null || b.choice === '' ? null : b.choice;
  const note = typeof b.note === 'string' ? b.note.trim() : '';
  if (choice !== null && !(Array.isArray(doc.options) ? doc.options : []).some((o) => o && o.key === choice)) return fail(400, '没有这个选项');
  if (note.length > MAX_NOTE) return fail(400, '批注太长，最多 ' + MAX_NOTE + ' 字');
  if (choice === null && !note) return fail(400, '选一项，或者写一句');
  const a = { choice, note, ts: await stamp(env, id) };
  await env.DB.prepare('INSERT INTO answers (id, choice, note, ts) VALUES (?1, ?2, ?3, ?4) ON CONFLICT(id) DO UPDATE SET choice = excluded.choice, note = excluded.note, ts = excluded.ts')
    .bind(id, a.choice, a.note, a.ts).run();
  return json(a);
}

async function putFile(req, env, id, name) {
  const len = +(req.headers.get('content-length') || 0);
  if (len > MAX_FILE) return fail(413, '附件超过 20MB');
  const buf = await req.arrayBuffer();
  if (buf.byteLength > MAX_FILE) return fail(413, '附件超过 20MB');
  if (!buf.byteLength) return fail(400, '附件是空的');
  await env.FILES.put(id + '/' + name, buf, { metadata: { type: req.headers.get('content-type') || 'application/octet-stream' } });
  return json({ ok: true, url: '/f/' + id + '/' + name });
}

async function getFile(req, env, id, name) {
  const { value, metadata } = await env.FILES.getWithMetadata(id + '/' + name, 'arrayBuffer');
  if (!value) return new Response('没有这个附件', { status: 404, headers: { 'content-type': 'text/plain; charset=utf-8' } });
  const type = (metadata && metadata.type) || 'application/octet-stream';
  const headers = {
    'content-type': type,
    'cache-control': 'private, max-age=3600',
    'x-content-type-options': 'nosniff',
    'accept-ranges': 'bytes',
  };
  // 附件可能是 leader 交的 HTML：关进沙盒，脚本能跑但算不上本站，拿不到 Cookie、调不了接口。
  // 视频、音频不关：单独点开时播放器要再取一次文件，关了沙盒这次不带 Cookie，被 401 挡回去放不了；有 nosniff，它们不会被当成网页
  if (!/^(video|audio)\//.test(type)) headers['content-security-policy'] = 'sandbox allow-scripts';
  // 苹果的浏览器放视频必须要 206
  const m = (req.headers.get('range') || '').match(/^bytes=(\d*)-(\d*)$/);
  if (m && (m[1] || m[2])) {
    const size = value.byteLength;
    const start = m[1] ? +m[1] : Math.max(0, size - +m[2]);
    const end = m[1] && m[2] ? Math.min(+m[2], size - 1) : size - 1;
    if (start >= size || start > end) return new Response(null, { status: 416, headers: { 'content-range': 'bytes */' + size } });
    return new Response(value.slice(start, end + 1), { status: 206, headers: { ...headers, 'content-range': `bytes ${start}-${end}/${size}` } });
  }
  return new Response(value, { headers });
}

async function login(req, env) {
  const b = await body(req, 1000);
  if (!b || typeof b.k !== 'string' || !KEY.test(env.KEY || '') || !(await same(b.k, env.KEY))) return fail(401, '钥匙不对');
  return new Response(null, { status: 204, headers: { 'set-cookie': `k=${env.KEY}; Path=/; Max-Age=31536000; HttpOnly; Secure; SameSite=Lax` } });
}

export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    const path = url.pathname;
    const method = req.method;
    try {
      if (path === '/login' && method === 'POST') return await login(req, env);
      const by = await who(req, env);
      if (path === '/' && method === 'GET') return html(by ? PAGE : LOGIN);
      const api = path.startsWith('/api/');
      if (!api && !path.startsWith('/f/')) return Response.redirect(url.origin + '/', 302);
      if (!by) return api ? fail(401, '没登录') : new Response('没登录', { status: 401, headers: { 'content-type': 'text/plain; charset=utf-8' } });
      // 浏览器带 Cookie 的写请求：只认本站发起的
      if (by === 'cookie' && method !== 'GET' && (req.headers.get('origin') || url.origin) !== url.origin) return fail(403, '来路不对');

      if (path === '/api/items' && method === 'GET') return await listItems(env);
      const seg = path.split('/').slice(1).map(decodeURIComponent);   // ['api', 'items', id] / ['f', id, name]
      const [id, name] = seg[0] === 'f' ? [seg[1], seg[2]] : [seg[2], seg[3]];
      if (!ID.test(id || '')) return fail(400, '编号不对');
      if (seg[0] === 'f' && seg.length === 3 && NAME.test(name || '') && method === 'GET') return await getFile(req, env, id, name);
      if (seg[1] === 'items' && seg.length === 3) {
        if (method === 'PUT') return await putItem(req, env, id);
        if (method === 'DELETE') return await deleteItem(env, id);
      }
      if (seg[1] === 'answers' && seg.length === 3 && method === 'POST') return await answer(req, env, id);
      if (seg[1] === 'files' && seg.length === 4 && NAME.test(name || '') && method === 'PUT') return await putFile(req, env, id, name);
      return fail(404, '没有这个接口');
    } catch (e) {
      return fail(500, '服务器出错：' + String((e && e.message) || e).slice(0, 200));
    }
  },
};
