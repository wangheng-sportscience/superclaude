// 真关卡：拍板页在手机和电脑宽度下的样子和点选（无头 Chrome）。真连线上，只碰 shiyan-* 的事项，跑完删干净。钥匙只从文件读，不打印。
// 用法：node tests/gate/real_paiban_page.js [--keep]   截图存到系统临时目录，路径在最后一行。
// 要 puppeteer-core：环境变量 PUPPETEER_CORE 指到它的目录，默认用本机已有的那份。
const fs = require('fs');
const os = require('os');
const path = require('path');
const puppeteer = require(process.env.PUPPETEER_CORE || 'puppeteer-core');

const BASE = process.env.PAIBAN_BASE || 'https://paiban.example.com';   // 改页面时先指到本地 wrangler dev 验
const KEY = fs.readFileSync(path.join(os.homedir(), '.superclaude_paiban_key'), 'utf8').trim();
const OUT = fs.mkdtempSync(path.join(os.tmpdir(), 'paiban-shots-'));
const KEEP = process.argv.includes('--keep');
let ok = 0, bad = 0;
const check = (name, cond, detail) => { cond ? ok++ : bad++; console.log((cond ? '✓ ' : '✗ ') + name + (cond ? '' : '  ← ' + String(detail).slice(0, 300).split(KEY).join('<钥匙>'))); };
const api = (method, p, body, type) => fetch(BASE + p, { method, headers: { authorization: 'Bearer ' + KEY, 'content-type': type || 'application/json', 'user-agent': 'Mozilla/5.0 Chrome/130.0' }, body: body == null ? undefined : type ? body : JSON.stringify(body) });

const long = ['## 背景', '新版本准备发布。现在卡在构建缓存占了 **41 GB**，硬盘只剩 `2.6 GB`，再跑一次打包就会失败。', '',
  '| 方案 | 腾出空间 | 代价 |', '|---|---|---|', '| A 全删 | 41 GB | 下次构建要重新下载，约 40 分钟 |', '| B 只删旧版本的 | 17 GB | 不影响当前构建 |', '',
  '- 两种都不动项目文件和用户数据', '- 详细清单见 https://example.com/list', '', '![现在的硬盘占用](f1.png)', '',
  '补充：如果选 B，空间可能在两周内再次不够，到时还要再定一次。这一段是为了把正文撑长，看「展开全文」好不好用。'.repeat(3)].join('\n');
const items = {
  'shiyan-161': { pid: 'shiyan', dept: '试验一部', who: 'leader', title: '删不删构建缓存，给打包腾硬盘', context: long,
    options: [{ key: 'A', label: '全删', desc: '腾出 41 GB，下次构建前要重新下载' }, { key: 'B', label: '只删旧版本的', desc: '腾出 17 GB' }, { key: 'C', label: '先不动', desc: '打包会失败，等你回来再说' }],
    recommend: 'B', why: '够这次打包用，又不用重新下载', waiting: '今晚没法打包，发布顺延一天',
    files: [{ name: 'f1.png', url: '/f/shiyan-161/f1.png', type: 'image/png', preview: '/f/shiyan-161/f1.preview.jpg' }, { name: 'f2.html', url: '/f/shiyan-161/f2.html', type: 'text/html' }],
    created: '2026-11-27T23:11:00+08:00', state: 'open', delivered: false },
  'shiyan-162': { pid: 'shiyan', dept: '试验一部', who: 'leader', title: '线上两台设备同时改会丢数据，要不要发补丁', context: '只影响同时在两台设备上改的人，估计不到 1%。', created: '2026-11-27T23:20:00+08:00', state: 'open', delivered: false },
  'shiyan-163': { pid: 'shiyan', dept: '试验二部', who: 'leader', title: '<img src=x onerror=alert(1)> 封面用哪一版插画', context: '<script>document.title="坏了"</script> 这行应该原样显示成文字。',
    options: [{ key: '甲', label: '写实' }, { key: '乙', label: '线稿' }], recommend: '甲', why: '主体更清楚', created: '2026-11-27T23:30:00+08:00', state: 'open', delivered: false },
};

(async () => {
  // 一张 600x300 的绿色 PNG 太啰嗦，用 SVG 当图
  const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="600" height="260"><rect width="600" height="260" fill="#0B5748"/><rect x="40" y="60" width="380" height="50" rx="8" fill="#24C789"/><rect x="40" y="140" width="520" height="50" rx="8" fill="#F2C374"/></svg>';
  items['shiyan-161'].files[0].type = 'image/svg+xml';
  // 线上可能已经有真的事项：数字都按「原来几件 + 试验的几件」算
  const base = (await (await api('GET', '/api/items')).json()).items.filter((x) => x.doc.state !== 'withdrawn' && !x.answer).length;
  for (const [id, doc] of Object.entries(items)) check('上报 ' + id, (await api('PUT', '/api/items/' + id, doc)).ok);
  check('传图', (await api('PUT', '/api/files/shiyan-161/f1.png', svg, 'image/svg+xml')).ok);
  check('传预览图', (await api('PUT', '/api/files/shiyan-161/f1.preview.jpg', svg, 'image/svg+xml')).ok);
  check('传 HTML 附件', (await api('PUT', '/api/files/shiyan-161/f2.html', '<!doctype html><meta charset="utf-8"><h1>附件页</h1><script>fetch("/api/items").then(r=>document.body.append("接口状态 "+r.status))</script>', 'text/html; charset=utf-8')).ok);
  // 64x64、两帧的 H.264 小视频（ffmpeg 生成，1.6 KB）
  const mp4 = Buffer.from('AAAAIGZ0eXBpc29tAAACAGlzb21pc28yYXZjMW1wNDEAAAM0bW9vdgAAAGxtdmhkAAAAAAAAAAAAAAAAAAAD6AAAAZAAAQAAAQAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAgAAAl50cmFrAAAAXHRraGQAAAADAAAAAAAAAAAAAAABAAAAAAAAAZAAAAAAAAAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAABAAAAAAEAAAABAAAAAAAAkZWR0cwAAABxlbHN0AAAAAAAAAAEAAAGQAAAAAAABAAAAAAHWbWRpYQAAACBtZGhkAAAAAAAAAAAAAAAAAAAoAAAAEABVxAAAAAAALWhkbHIAAAAAAAAAAHZpZGUAAAAAAAAAAAAAAABWaWRlb0hhbmRsZXIAAAABgW1pbmYAAAAUdm1oZAAAAAEAAAAAAAAAAAAAACRkaW5mAAAAHGRyZWYAAAAAAAAAAQAAAAx1cmwgAAAAAQAAAUFzdGJsAAAAwXN0c2QAAAAAAAAAAQAAALFhdmMxAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAAAAEAAQABIAAAASAAAAAAAAAABFUxhdmM2Mi4yOC4xMDIgbGlieDI2NAAAAAAAAAAAAAAAGP//AAAAN2F2Y0MBZAAK/+EAGmdkAAqscgREJsBEAAADAAQAAAMAKDxIlhGAAQAGaOhDjyyL/fj4AAAAABBwYXNwAAAAAQAAAAEAAAAUYnRydAAAAAAAADpwAAAAAAAAABhzdHRzAAAAAAAAAAEAAAACAAAIAAAAABRzdHNzAAAAAAAAAAEAAAABAAAAHHN0c2MAAAAAAAAAAQAAAAEAAAACAAAAAQAAABxzdHN6AAAAAAAAAAAAAAACAAAC3QAAAA8AAAAUc3RjbwAAAAAAAAABAAADZAAAAGJ1ZHRhAAAAWm1ldGEAAAAAAAAAIWhkbHIAAAAAAAAAAG1kaXJhcHBsAAAAAAAAAAAAAAAALWlsc3QAAAAlqXRvbwAAAB1kYXRhAAAAAQAAAABMYXZmNjIuMTIuMTAyAAAACGZyZWUAAAL0bWRhdAAAAq8GBf//q9xF6b3m2Ui3lizYINkj7u94MjY0IC0gY29yZSAxNjUgcjMyMjIgYjM1NjA1YSAtIEguMjY0L01QRUctNCBBVkMgY29kZWMgLSBDb3B5bGVmdCAyMDAzLTIwMjUgLSBodHRwOi8vd3d3LnZpZGVvbGFuLm9yZy94MjY0Lmh0bWwgLSBvcHRpb25zOiBjYWJhYz0xIHJlZj0xNiBkZWJsb2NrPTE6MDowIGFuYWx5c2U9MHgzOjB4MTMzIG1lPXVtaCBzdWJtZT0xMCBwc3k9MSBwc3lfcmQ9MS4wMDowLjAwIG1peGVkX3JlZj0xIG1lX3JhbmdlPTI0IGNocm9tYV9tZT0xIHRyZWxsaXM9MiA4eDhkY3Q9MSBjcW09MCBkZWFkem9uZT0yMSwxMSBmYXN0X3Bza2lwPTEgY2hyb21hX3FwX29mZnNldD0tMiB0aHJlYWRzPTIgbG9va2FoZWFkX3RocmVhZHM9MSBzbGljZWRfdGhyZWFkcz0wIG5yPTAgZGVjaW1hdGU9MSBpbnRlcmxhY2VkPTAgYmx1cmF5X2NvbXBhdD0wIGNvbnN0cmFpbmVkX2ludHJhPTAgYmZyYW1lcz04IGJfcHlyYW1pZD0yIGJfYWRhcHQ9MiBiX2JpYXM9MCBkaXJlY3Q9MyB3ZWlnaHRiPTEgb3Blbl9nb3A9MCB3ZWlnaHRwPTIga2V5aW50PTI1MCBrZXlpbnRfbWluPTUgc2NlbmVjdXQ9NDAgaW50cmFfcmVmcmVzaD0wIHJjX2xvb2thaGVhZD02MCByYz1jcmYgbWJ0cmVlPTEgY3JmPTIzLjAgcWNvbXA9MC42MCBxcG1pbj0wIHFwbWF4PTY5IHFwc3RlcD00IGlwX3JhdGlvPTEuNDAgYXE9MToxLjAwAIAAAAAmZYiBAAIf/ubA+ZZWc1d5E26/KrSLlJeKSOrCiJeV3ezaG+F4beEAAAALQZoILYh///6pnTQ=', 'base64');
  check('传视频附件', (await api('PUT', '/api/files/shiyan-161/f3.mp4', mp4, 'video/mp4')).ok);

  const browser = await puppeteer.launch({ executablePath: '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', headless: 'new', args: ['--hide-scrollbars'] });
  try {
    // 没登录的人看到什么
    const anon = await (await browser.createBrowserContext()).newPage();
    await anon.setViewport({ width: 390, height: 844, deviceScaleFactor: 2, isMobile: true, hasTouch: true });
    await anon.goto(BASE + '/', { waitUntil: 'networkidle0' });
    const anonText = await anon.evaluate(() => document.body.innerText);
    check('没登录：只有登录提示，没有任何事项', anonText.includes('还没登录') && !anonText.includes('构建缓存'), anonText);
    await anon.screenshot({ path: path.join(OUT, 'shot-0-login.png') });

    // 手机：用登录链接进
    const ctx = await browser.createBrowserContext();
    const page = await ctx.newPage();
    const errors = [];
    page.on('pageerror', (e) => errors.push(String(e)));
    page.on('console', (m) => { if (m.type() === 'error' && !m.text().includes('cloudflareinsights')) errors.push(m.text()); });   // CF 自动塞的统计脚本被本页的安全策略拦掉，是故意的
    page.on('dialog', (d) => { errors.push('弹了对话框：' + d.message()); d.dismiss(); });
    await page.emulateMediaFeatures([{ name: 'prefers-color-scheme', value: 'light' }]);   // 这台电脑是深色模式，先看浅色
    await page.setViewport({ width: 390, height: 844, deviceScaleFactor: 2, isMobile: true, hasTouch: true });
    await page.goto(BASE + '/#k=' + KEY, { waitUntil: 'networkidle0' });
    await page.waitForSelector('.card', { timeout: 15000 });
    check('登录后地址栏里没有钥匙', !(await page.url()).includes(KEY) && !(await page.url()).includes('#'), '还带着 #');
    const text = await page.evaluate(() => document.body.innerText);
    check('看得到三件事和部门', ['shiyan-161', 'shiyan-162', 'shiyan-163', '试验一部', '试验二部', (base + 3) + ' 件等你定'].every((s) => text.includes(s)), text.slice(0, 400));
    check('页面上没有多出来的 null / undefined / [object 字样', !/\bnull\b|undefined|\[object/.test(text), (text.match(/.{0,20}(null|undefined|\[object).{0,20}/) || [''])[0]);
    check('推荐、理由、耽误什么都显示', ['推荐', '推荐理由：够这次打包用', '不定会耽误：今晚没法打包'].every((s) => text.includes(s)), text.slice(0, 600));
    check('没给选项的事默认 同意 / 不同意', await page.evaluate(() => [...document.querySelectorAll('#c-shiyan-162 .opt .k')].map((n) => n.textContent).join('/') === '同意/不同意'));
    check('带尖括号的标题原样显示成文字，没被当成网页', text.includes('<img src=x onerror=alert(1)>') && text.includes('<script>document.title="坏了"</script>') && !(await page.title()).includes('坏了'), await page.title());
    check('表格、列表、粗体、行内代码、链接、图都画出来了', await page.evaluate(() => { const c = document.querySelector('#c-shiyan-161 .md'); return !!(c.querySelector('table th') && c.querySelectorAll('tr').length === 3 && c.querySelector('li') && c.querySelector('b') && c.querySelector('code') && c.querySelector('a[href="https://example.com/list"]') && c.querySelector('a[href="/f/shiyan-161/f1.png"] > img[src="/f/shiyan-161/f1.preview.jpg"][loading="lazy"]')); }));
    check('折起来看不到的图先不下', await page.evaluate(() => { const i = document.querySelector('#c-shiyan-161 img'); return !i.complete || i.naturalWidth === 0; }));
    check('没在正文里用到的附件单独列出', await page.evaluate(() => [...document.querySelectorAll('#c-shiyan-161 .files a')].map((a) => a.textContent).join() === '附件 f2.html'));
    check('长正文先折起来，有「展开全文」', await page.evaluate(() => { const c = document.querySelector('#c-shiyan-161'); return c.querySelector('.md').classList.contains('clip') && !c.querySelector('.more').hidden; }));
    check('短正文不折', await page.evaluate(() => { const c = document.querySelector('#c-shiyan-162'); return !c.querySelector('.md').classList.contains('clip') && c.querySelector('.more').hidden; }));
    const noScroll = () => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth);
    check('手机宽度不横向滚动', await noScroll());
    check('选项够大好点（高 ≥ 48）', await page.evaluate(() => [...document.querySelectorAll('.opt')].every((b) => b.getBoundingClientRect().height >= 48)));
    check('提交键一开始是灰的', await page.evaluate(() => document.querySelector('#c-shiyan-161 .go').disabled));
    check('手机宽度：选项还在详情下面', await page.evaluate(() => { const c = document.querySelector('#c-shiyan-161'), p = c.querySelector('.pick'), i = c.querySelector('.info'); return !!p && !!i && p.getBoundingClientRect().top >= i.getBoundingClientRect().bottom; }));
    await page.screenshot({ path: path.join(OUT, 'shot-1-phone.png') });
    await page.screenshot({ path: path.join(OUT, 'shot-1-phone-full.png'), fullPage: true });

    // 展开、筛部门
    await page.click('#c-shiyan-161 .more');
    check('点「展开全文」后不再折', await page.evaluate(() => !document.querySelector('#c-shiyan-161 .md').classList.contains('clip')));
    check('展开后图（预览那份）真的加载出来了', await page.waitForFunction(() => { const i = document.querySelector('#c-shiyan-161 img'); return i.complete && i.naturalWidth > 0; }, { timeout: 15000 }).then(() => true, () => false));
    await page.evaluate(() => [...document.querySelectorAll('.chip')].find((c) => c.textContent.startsWith('试验二部')).click());
    check('点部门只看这个部门', await page.evaluate(() => document.querySelectorAll('article.card').length === 1 && !!document.querySelector('#c-shiyan-163')));
    await page.evaluate(() => document.querySelector('.chip').click());

    // 选、写、提交
    await page.evaluate(() => { document.querySelector('#c-shiyan-161').dataset.mark = '1'; document.querySelector('#c-shiyan-161 .opt:nth-child(2)').click(); });
    check('点选项不重画整件事（展开的正文、正放着的视频不受影响）', await page.evaluate(() => document.querySelector('#c-shiyan-161').dataset.mark === '1'));
    check('点了 B：B 高亮，提交键亮了', await page.evaluate(() => { const c = document.querySelector('#c-shiyan-161'); return c.querySelector('.opt.on .k').textContent === 'B' && !c.querySelector('.go').disabled; }));
    await page.type('#c-shiyan-161 textarea', '先删旧的，不够再说');
    await page.evaluate(() => document.querySelector('#c-shiyan-161 .opt.on').scrollIntoView({ block: 'center' }));
    await page.screenshot({ path: path.join(OUT, 'shot-2-chosen.png') });
    check('写着字的时候再点选项，字不丢', await page.evaluate(() => { document.querySelector('#c-shiyan-161 .opt:nth-child(1)').click(); document.querySelector('#c-shiyan-161 .opt:nth-child(2)').click(); return document.querySelector('#c-shiyan-161 textarea').value === '先删旧的，不够再说' && document.querySelector('#c-shiyan-161 .opt.on .k').textContent === 'B'; }));
    await page.click('#c-shiyan-161 .go');
    await page.waitForFunction(() => !document.querySelector('#c-shiyan-161') && document.body.innerText.includes('已经回过的'), { timeout: 15000 });
    let got = (await (await api('GET', '/api/items')).json()).items.find((x) => x.id === 'shiyan-161').answer;
    check('提交后服务器上是 B 和那句话', got && got.choice === 'B' && got.note === '先删旧的，不够再说', JSON.stringify(got));
    const t2 = await page.evaluate(() => document.body.innerText);
    check('页面上挪到「已经回过的」，写着选了 B、还没送到', t2.includes('你选了 B') && t2.includes('只删旧运行时') && t2.includes('先删旧的，不够再说') && t2.includes('还没送到提的人') && t2.includes((base + 2) + ' 件等你定'), t2.slice(0, 500));

    // 只写一句、不选选项
    await page.type('#c-shiyan-162 textarea', '先问问有几个人碰到了');
    await page.click('#c-shiyan-162 .go');
    await page.waitForFunction(() => !document.querySelector('#c-shiyan-162'), { timeout: 15000 });
    got = (await (await api('GET', '/api/items')).json()).items.find((x) => x.id === 'shiyan-162').answer;
    check('只写一句不选选项也能交', got && got.choice === null && got.note === '先问问有几个人碰到了', JSON.stringify(got));

    // 命令行那头取走并送达之后，页面上的状态
    await api('PUT', '/api/items/shiyan-161', { ...items['shiyan-161'], state: 'answered', delivered: true });
    await page.click('#reload');
    await page.waitForFunction(() => [...document.querySelectorAll('.done')].some((c) => c.textContent.includes('shiyan-161') && c.textContent.includes('提的人已收到')), { timeout: 15000 });   // 只认这一件：页上别的事早就有这几个字
    check('送达后显示「提的人已收到」', true);
    await page.evaluate(() => scrollTo(0, document.body.scrollHeight));
    await page.screenshot({ path: path.join(OUT, 'shot-3-answered.png') });

    // 改主意
    await page.evaluate(() => [...document.querySelectorAll('.done')].find((c) => c.textContent.includes('shiyan-161')).querySelector('.ghost').click());
    await page.waitForSelector('#c-shiyan-161');
    check('点「改」：回到可选状态，原来的选择和批注还在', await page.evaluate(() => { const c = document.querySelector('#c-shiyan-161'); return c.querySelector('.opt.on .k').textContent === 'B' && c.querySelector('textarea').value === '先删旧的，不够再说' && c.querySelector('.go').textContent === '改成这个'; }));
    await page.evaluate(() => document.querySelector('#c-shiyan-161 .opt:nth-child(1)').click());
    await page.click('#c-shiyan-161 .go');
    await page.waitForFunction(() => !document.querySelector('#c-shiyan-161'), { timeout: 15000 });
    got = (await (await api('GET', '/api/items')).json()).items.find((x) => x.id === 'shiyan-161').answer;
    const t3 = await page.evaluate(() => document.body.innerText);
    check('改成 A：服务器上是 A；页面又回到「还没送到」（因为是新回话）', got.choice === 'A' && /shiyan-161[\s\S]{0,40}还没送到提的人/.test(t3), JSON.stringify(got) + t3.slice(-300));

    // 撤回的不显示
    await api('PUT', '/api/items/shiyan-163', { ...items['shiyan-163'], state: 'withdrawn' });
    await page.click('#reload');
    await page.waitForFunction(() => !document.body.innerText.includes('shiyan-163'), { timeout: 15000 });
    check('撤回的事不再显示；都回完了显示「都定完了」', base > 0 || (await page.evaluate(() => document.body.innerText)).includes('都定完了'));

    // HTML 附件关在沙盒里：它调接口拿不到数据
    const att = await ctx.newPage();
    await att.goto(BASE + '/f/shiyan-161/f2.html', { waitUntil: 'networkidle0' });
    const attText = await att.evaluate(() => document.body.innerText);
    check('HTML 附件能看，但它里面的脚本调不了接口', attText.includes('附件页') && !attText.includes('接口状态 200'), attText);
    await att.close();

    // 视频附件单独点开（新标签页）也得放得了：要是也关进沙盒，播放器算不上本站，再取文件时不带 Cookie，被 401 挡回去（12-07 app-259 他点不开）
    const vid = await ctx.newPage();
    await vid.goto(BASE + '/f/shiyan-161/f3.mp4', { waitUntil: 'load' }).catch(() => {});
    const played = await vid.waitForFunction(() => { const v = document.querySelector('video'); return !!v && v.readyState >= 1 && v.videoWidth === 64; }, { timeout: 8000 }).then(() => true, () => false);
    check('视频附件单独点开能放', played, await vid.evaluate(() => { const v = document.querySelector('video'); return v ? 'readyState ' + v.readyState + '，networkState ' + v.networkState : '页面上没有播放器'; }).catch(String));
    await vid.close();

    // 深色、电脑宽度
    await api('PUT', '/api/items/shiyan-163', items['shiyan-163']);
    await page.emulateMediaFeatures([{ name: 'prefers-color-scheme', value: 'dark' }]);
    await page.click('#reload');
    await page.waitForSelector('#c-shiyan-163');
    await page.evaluate(() => { scrollTo(0, 0); document.querySelector('#c-shiyan-163 .opt').click(); });
    await page.screenshot({ path: path.join(OUT, 'shot-4-dark.png') });
    await page.emulateMediaFeatures([{ name: 'prefers-color-scheme', value: 'light' }]);
    await page.setViewport({ width: 1280, height: 860, deviceScaleFactor: 1 });
    await page.screenshot({ path: path.join(OUT, 'shot-5-desktop.png') });
    check('电脑宽度不横向滚动', await noScroll());

    // 数据没变就不重画：整页重画会让他正看的图跳一下、正打的字丢光标
    await page.waitForSelector('#c-shiyan-163', { timeout: 15000 });   // 上面换成电脑宽度时 puppeteer 会整页重新加载，线上要等三四秒

    // 电脑宽度：左边详情、右边选项；附件里的图和视频直接摆出来；点图在本页放大（12-07 他说每次都要单独点开、选项在下面还得翻回去看）
    const at = (n, type, extra) => ({ name: n, url: '/f/shiyan-164/' + n, type, ...extra });
    items['shiyan-164'] = { pid: 'shiyan', dept: '试验二部', who: 'leader', title: '新形象用哪一版', context: long, options: items['shiyan-161'].options, recommend: 'A', why: '认得出是原来那位',
      files: [at('f1.png', 'image/svg+xml', { preview: '/f/shiyan-164/f1.preview.jpg' }), at('f4.png', 'image/svg+xml', { path: '/tmp/出图/c1-留眼镜.png' }), at('f5.png', 'image/svg+xml'), at('f3.mp4', 'video/mp4'), at('f2.html', 'text/html'), at('f6.png', 'image/svg+xml')],
      created: '2026-12-07T12:50:00+08:00', state: 'open', delivered: false };
    const tall = svg.replace(/260/g, '900');   // 竖图：把左边撑得比一屏长，好验右边跟不跟着走
    check('上报 shiyan-164', (await api('PUT', '/api/items/shiyan-164', items['shiyan-164'])).ok);
    for (const [n, data, type] of [['f1.png', svg, 'image/svg+xml'], ['f1.preview.jpg', svg, 'image/svg+xml'], ['f4.png', tall, 'image/svg+xml'], ['f5.png', tall, 'image/svg+xml'], ['f3.mp4', mp4, 'video/mp4'], ['f2.html', '<!doctype html><h1>附件页</h1>', 'text/html; charset=utf-8'], ['f6.png', svg, 'image/svg+xml']])
      if (!(await api('PUT', '/api/files/shiyan-164/' + n, data, type)).ok) check('传 shiyan-164 的 ' + n, false, '没传上');
    await page.click('#reload');
    await page.waitForSelector('#c-shiyan-164', { timeout: 15000 });
    const geo = await page.evaluate(() => { const c = document.querySelector('#c-shiyan-164'); const q = (s) => c.querySelector(s) ? c.querySelector(s).getBoundingClientRect() : {}; const i = q('.info'), p = q('.pick'); return { infoRight: i.right, infoTop: i.top, infoH: i.height, pickLeft: p.left, pickTop: p.top, vh: innerHeight }; });
    check('电脑宽度：选项在详情右边', geo.pickLeft >= geo.infoRight && Math.abs(geo.pickTop - geo.infoTop) < 4, JSON.stringify(geo));
    // 折不折是画出来之后下一帧才量的，所以等一下再看
    check('电脑宽度：长正文不折', await page.waitForFunction(() => { const c = document.querySelector('#c-shiyan-164'), m = c.querySelector('.md'); return !m.classList.contains('clip') && m.scrollHeight <= m.clientHeight + 1 && c.querySelector('.more').hidden; }, { timeout: 3000 }).then(() => true, () => false));
    const laid = await page.evaluate(() => { const c = document.querySelector('#c-shiyan-164'); return { shots: [...c.querySelectorAll('.shots img, .shots video')].map((n) => n.getAttribute('src')).join(), links: [...c.querySelectorAll('.files a')].map((a) => a.textContent).join(), caps: [...c.querySelectorAll('.shots figcaption')].map((n) => n.textContent).join('|') }; });
    check('没在正文里用到的图和视频直接摆在页面上，不用点开', laid.shots === '/f/shiyan-164/f4.png,/f/shiyan-164/f5.png,/f/shiyan-164/f3.mp4,/f/shiyan-164/f6.png' && laid.links === '附件 f2.html', JSON.stringify(laid));
    check('每个附件下面写着第几个、原来叫什么', laid.caps === '附件 2　c1-留眼镜|附件 3　f5.png|附件 4　f3.mp4|附件 6　f6.png', laid.caps);
    await page.evaluate(() => { const s = document.querySelector('#c-shiyan-164 .shots'); if (s) s.scrollIntoView({ block: 'center' }); });
    check('摆出来的图真的加载出来了', await page.waitForFunction(() => { const i = document.querySelector('#c-shiyan-164 .shots img'); return i.complete && i.naturalWidth > 0; }, { timeout: 8000 }).then(() => true, () => false));
    await page.evaluate(() => document.querySelector('#c-shiyan-164 .shots figure:last-child').scrollIntoView({ block: 'center' }));
    const rows = await page.waitForFunction(() => { const s = document.querySelector('#c-shiyan-164 .shots'), f = [...s.querySelectorAll('figure')].map((x) => x.getBoundingClientRect().width), i = s.querySelector('figure:last-child img'); return i.complete && i.naturalWidth > 0 && f[3] >= s.clientWidth - 2 && f[0] < s.clientWidth * 0.6; }, { timeout: 8000 }).then(() => true, () => false);
    check('横着的图自己占一整行，竖着的并排', rows);
    await page.evaluate(() => document.querySelector('#c-shiyan-164 .shots').scrollIntoView({ block: 'center' }));
    await page.screenshot({ path: path.join(OUT, 'shot-6-desktop-two-columns.png') });
    await page.evaluate(() => { const i = (document.querySelector('#c-shiyan-164 .info') || document.querySelector('#c-shiyan-164')).getBoundingClientRect(); scrollTo(0, scrollY + i.bottom - innerHeight + 40); });   // 翻到详情最底下
    const stick = await page.evaluate(() => { const c = document.querySelector('#c-shiyan-164'); const p = (c.querySelector('.pick') || c).getBoundingClientRect(); return { cardTop: c.getBoundingClientRect().top, pickTop: p.top, pickBottom: p.bottom, vh: innerHeight }; });
    check('往下翻详情时，选项一直停在眼前', stick.cardTop < -200 && stick.pickTop >= 0 && stick.pickBottom <= stick.vh, JSON.stringify(stick));
    await page.screenshot({ path: path.join(OUT, 'shot-7-desktop-scrolled.png') });
    const tabs = (await ctx.pages()).length;
    await page.evaluate(() => { const i = document.querySelector('#c-shiyan-164 .shots img'); if (i) i.click(); });
    check('点图在本页放大，不开新标签页；放大看的是原图', (await ctx.pages()).length === tabs && await page.evaluate(() => { const i = document.querySelector('dialog[open] img'); return !!i && i.getAttribute('src') === '/f/shiyan-164/f4.png'; }));
    await new Promise((r) => setTimeout(r, 400));
    await page.screenshot({ path: path.join(OUT, 'shot-8-viewer.png') });
    await page.keyboard.press('ArrowRight');
    check('放大后按右方向键看下一张', await page.evaluate(() => { const i = document.querySelector('dialog[open] img'); return !!i && i.getAttribute('src') === '/f/shiyan-164/f5.png'; }));
    await page.keyboard.press('ArrowRight');
    check('视频也排在里面一起翻', await page.evaluate(() => { const v = document.querySelector('dialog[open] video'); return !!v && v.getAttribute('src') === '/f/shiyan-164/f3.mp4'; }));
    for (let i = 0; i < 3; i++) await page.keyboard.press('ArrowLeft');
    check('按左方向键往回翻，能翻到正文里嵌的那张', await page.evaluate(() => { const i = document.querySelector('dialog[open] img'); return !!i && i.getAttribute('src') === '/f/shiyan-164/f1.png'; }));
    await page.keyboard.press('Escape');
    check('按 Esc 关掉放大', await page.evaluate(() => !document.querySelector('dialog[open]')));
    await page.evaluate(() => scrollTo(0, 0));
    await page.evaluate(() => { document.querySelector('#c-shiyan-163').dataset.mark = '1'; });
    await Promise.all([page.waitForResponse((r) => r.url().endsWith('/api/items') && r.request().method() === 'GET'), page.click('#reload')]);
    await new Promise((r) => setTimeout(r, 500));
    check('数据没变时刷新不重画', await page.evaluate(() => document.querySelector('#c-shiyan-163').dataset.mark === '1'));

    // 网慢时：提交之前发出去的刷新，结果晚到了，不许把刚提交的回话盖回去（他那边取一次清单要三四秒）
    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
    const stale = await (await api('GET', '/api/items')).text();      // 提交之前服务器的样子
    let held = null;
    const hold = (r) => { if (!held && r.method() === 'GET' && r.url().endsWith('/api/items')) held = r; else r.continue(); };
    await page.setRequestInterception(true);
    page.on('request', hold);
    await page.click('#reload');                                      // 这次取数先扣住
    for (let i = 0; i < 100 && !held; i++) await sleep(100);
    await page.evaluate(() => { const c = document.querySelector('#c-shiyan-163'); if (!c.querySelector('.opt.on')) c.querySelector('.opt').click(); });
    await page.click('#c-shiyan-163 .go');
    await page.waitForFunction(() => !document.querySelector('#c-shiyan-163'), { timeout: 15000 });
    await held.respond({ status: 200, contentType: 'application/json; charset=utf-8', body: stale });   // 旧结果现在才到
    await sleep(800);
    check('晚到的旧刷新结果没把刚提交的回话盖回去', await page.evaluate(() => !document.querySelector('#c-shiyan-163') && [...document.querySelectorAll('.done')].some((c) => c.textContent.includes('shiyan-163') && c.textContent.includes('你选了'))));
    page.off('request', hold);
    await page.setRequestInterception(false);
    check('全程没有脚本报错、没有弹对话框', errors.length === 0, errors.join(' | '));
  } finally {
    await browser.close();
    if (!KEEP) for (const id of Object.keys(items)) await api('DELETE', '/api/items/' + id);
    const left = (await (await api('GET', '/api/items')).json()).items.map((x) => x.id).filter((id) => id.startsWith('shiyan-'));
    if (!KEEP) check('清理干净', left.length === 0, left.join());
  }
  console.log('截图在 ' + OUT);
  console.log(`结果：${ok}/${ok + bad} 通过`);
  process.exit(bad ? 1 : 0);
})().catch((e) => { console.log('脚本自己出错：' + String(e && e.stack || e).split(KEY).join('<钥匙>').slice(0, 600)); process.exit(2); });
