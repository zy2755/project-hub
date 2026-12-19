/* ═══════════════════════════════════════════════
   项目管家 · 前端逻辑
   数据全部来自本地服务 /api/*，无任何外网请求
   ═══════════════════════════════════════════════ */

const S = {
  projects: [],
  stats: { total: 0, dirty: 0, ahead: 0, missing: 0, mismatch: 0, linked: 0, unlinked: 0, missing_paths: 0 },
  scanRoots: [],
  filter: 'all',
  tag: '',
  q: '',
  qSlug: '',
  sort: 'recent',
  scanItems: [],
  vis: {},          // slug -> { private: bool }，GitHub 上的公开/私有，查不到就没有键
  cursor: '',       // 键盘操作时选中的卡片 id
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const icon = (id, cls = 'ico') => `<svg class="${cls}"><use href="#${id}"></use></svg>`;

/**
 * 把各种写法的仓库地址归一成 "host/owner/repo"（全小写），认不出来返回 ''。
 * 和后端 split_remote() 保持同样的口径，否则两边判断会打架：
 *   https://github.com/a/b.git / git@github.com:a/b / ssh://git@ssh.github.com:443/a/b
 * 都该归一成 github.com/a/b
 */
function slugOf(u) {
  if (!u) return '';
  let s = String(u).trim();
  s = s.replace(/^[a-z+]+:\/\//i, '');     // 去掉协议
  s = s.replace(/^[^@/\s]+@/, '');         // 去掉 user@
  const m = s.match(/^([^/:\s]+)(?::\d+)?[/:](.+?)\/?$/);
  if (!m) return '';
  const host = m[1].toLowerCase();
  if (!host.includes('.')) return '';      // 挡住 D:\xxx 这种盘符
  const segs = m[2].split('/').filter(Boolean);
  if (segs.length < 2) return '';
  let repo = segs[segs.length - 1];
  if (repo.toLowerCase().endsWith('.git')) repo = repo.slice(0, -4);
  return `${host}/${segs[segs.length - 2]}/${repo}`.toLowerCase();
}

/* ───────── 与后端通信 ───────── */

// 请求一律带超时。没有超时的话，只要服务端某一趟卡住（网络挂起、git 等凭据），
// 这个 Promise 就永远不落地 —— 按钮会一直停在「推送中…」，用户只能刷新页面。
// 普通接口 30 秒够用；git 推送/拉取可能真的要久，单独给 3 分钟。
const API_TIMEOUT = 30000;
const API_SLOW = 180000;

async function api(path, body, ms = API_TIMEOUT) {
  const opt = body === undefined
    ? { method: 'GET' }
    : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
  const ctl = new AbortController();
  opt.signal = ctl.signal;
  const timer = setTimeout(() => ctl.abort(), ms);
  let res;
  try {
    res = await fetch(path, opt);
  } catch (e) {
    if (e.name === 'AbortError') {
      throw new Error(`等了 ${Math.round(ms / 1000)} 秒没响应，网络可能卡住了，过一会儿再试`);
    }
    throw new Error('连不上后台服务，确认它还开着');
  } finally {
    clearTimeout(timer);
  }
  let json;
  try {
    json = await res.json();
  } catch {
    throw new Error(`服务返回异常（HTTP ${res.status}）`);
  }
  if (!json.ok) throw new Error(json.error || '操作失败');
  if (json.msg) toast(json.msg);
  return json.data;
}

/* ───────── 小工具 ───────── */

let toastTimer;
function toast(msg, isErr = false) {
  const el = $('#toast');
  el.textContent = msg;
  el.className = 'toast show' + (isErr ? ' err' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.className = 'toast'; }, 2400);
}

function relTime(iso) {
  if (!iso) return '';
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return '';
  const sec = (Date.now() - t) / 1000;
  if (sec < 60) return '刚刚';
  if (sec < 3600) return `${Math.floor(sec / 60)} 分钟前`;
  if (sec < 86400) return `${Math.floor(sec / 3600)} 小时前`;
  if (sec < 86400 * 30) return `${Math.floor(sec / 86400)} 天前`;
  if (sec < 86400 * 365) return `${Math.floor(sec / 86400 / 30)} 个月前`;
  return `${Math.floor(sec / 86400 / 365)} 年前`;
}

function avatarStyle(name) {
  let h = 0;
  for (const ch of String(name)) h = (h * 31 + ch.charCodeAt(0)) % 360;
  return `background: linear-gradient(135deg, hsl(${h} 64% 54%), hsl(${(h + 34) % 360} 66% 45%))`;
}

function firstChar(name) {
  const s = String(name || '?').trim();
  // 英文取首字母大写，中文取第一个字
  return /[a-z]/i.test(s[0]) ? s[0].toUpperCase() : s[0] || '?';
}

/* ───────── 数据加载 ───────── */

async function loadState({ probe = false } = {}) {
  const data = probe ? await api('/api/probe-all', {}) : await api('/api/state');
  S.projects = data.projects || [];
  S.stats = data.stats || S.stats;
  S.scanRoots = data.scan_roots || [];
  render();
}

let probing = false;
async function silentProbe() {
  if (probing) return;
  probing = true;
  const btn = $('#refreshBtn');
  btn.classList.add('spin');
  try {
    const data = await api('/api/probe-all', {});
    S.projects = data.projects || [];
    S.stats = data.stats || S.stats;
    render();
    loadVisibility();           // 顺手刷一下公开/私有，内部自带节流
  } catch (e) {
    toast(e.message, true);
  } finally {
    probing = false;
    btn.classList.remove('spin');
  }
}

/**
 * 拉一次「哪些库是公开的、哪些是私有的」。
 *
 * 这个信息只能问 GitHub，所以它是异步的、可能失败的 —— 失败就当作没有标记，
 * 绝不因此弹错误。卡片少一个小标签无所谓，为它打断人干活才叫糟糕。
 */
let _visAt = 0;
async function loadVisibility(force = false) {
  if (!force && Date.now() - _visAt < 60000) return;
  _visAt = Date.now();
  try {
    const d = await api('/api/visibility' + (force ? '?force=1' : ''));
    S.vis = d.map || {};
    render();
  } catch (e) {
    _visAt = 0;                 // 失败了别把节流计上，下次还能再试
  }
}

// 只实时探测一个项目，然后把它的状态合并进列表里重绘。
// 打开弹窗时用，让卡片的 ahead/behind 跟上最新的 git 状态。
async function probeOne(id) {
  try {
    const st = await api(`/api/projects/${id}/probe`);
    const p = S.projects.find((x) => x.id === id);
    if (p) {
      p.status = st;
      render();
    }
  } catch (e) {
    // 探测失败就保持原样，不打扰用户；但一定要留在控制台里 ——
    // 之前它静默吞掉了一个 404，害得「推完还显示待推送」查了好久
    console.warn('单独探测失败：', e.message);
  }
}

/* ───────── 推送：先看清楚，再出门 ───────── */

const PUSH = { id: null, data: null, busy: false };

// 卡片上的「推送」按钮只在「工作区干净、但有提交没推」时出现。
// 点了先开预览：到底哪几个提交要出门，看明白了再按确认。
// 推送是不可逆的对外动作，上一次改成「点一下就推」是为了让按钮名副其实，
// 但盲推一次代价太大 —— 现在补上这一步，按钮仍然只点一次就能推（多一次确认而已）。
async function openPushPreview(p) {
  PUSH.id = p.id;
  PUSH.data = null;
  PUSH.busy = false;
  $('#pushSub').textContent = p.name;
  $('#pushRoute').innerHTML = '<span>读取中…</span>';
  $('#pushSum').innerHTML = '';
  $('#pushNote').innerHTML = '';
  $('#pushInfo').textContent = '';
  $('#pushList').innerHTML = '<div class="push-loading">正在读取待推送的提交…</div>';
  const btn = $('#pushConfirm');
  btn.disabled = true;
  btn.textContent = '读取中…';
  $('#pushOverlay').hidden = false;

  try {
    const d = await api(`/api/projects/${p.id}/outgoing`);
    if (PUSH.id !== p.id) return;        // 期间又点了别的项目，丢掉这次结果
    PUSH.data = d;
    renderPushPreview();
  } catch (e) {
    $('#pushList').innerHTML = `<div class="push-empty">${esc(e.message)}</div>`;
    btn.textContent = '推送';
  }
}

function renderPushPreview() {
  const d = PUSH.data;
  if (!d) return;
  const btn = $('#pushConfirm');

  if (!d.ok) {
    $('#pushRoute').innerHTML = '';
    $('#pushList').innerHTML = `<div class="push-empty">${esc(d.error || '读不出来')}</div>`;
    btn.disabled = true;
    btn.textContent = '推送';
    return;
  }

  const n = d.count || 0;
  const branch = d.branch || 'HEAD';
  const up = d.upstream || (d.no_upstream ? `origin/${branch}（新建）` : '（无上游）');

  $('#pushRoute').innerHTML = `<b>${esc(branch)}</b><span class="arrow">→</span>`
    + `<b>${esc(up)}</b>`
    + (d.slug ? `<span class="arrow">·</span><span>${esc(d.slug)}</span>` : '');

  const st = d.stat || {};
  const sum = [`<span><span class="num">${n}</span> 个提交</span>`];
  if (st.files) {
    sum.push(`<span><span class="num">${st.files}</span> 个文件</span>`);
    sum.push(`<span class="add">+${st.add}</span>`);
    if (st.del) sum.push(`<span class="del">−${st.del}</span>`);   // 0 就别挂个 −0 了
  }
  $('#pushSum').innerHTML = sum.join('');

  let note = '';
  if (d.behind > 0) {
    note += `<div class="push-note push-warn">远程还有 <b>${d.behind}</b> 个你本地没有的提交，`
      + `现在推会被 GitHub 拒绝。先点「拉取」把远程的更新并进来，再推送。</div>`;
  }
  if (d.no_upstream) {
    note += `<div class="push-note">这条分支还没有上游，推送会新建 `
      + `<b>origin/${esc(branch)}</b> 并把它设为跟踪分支。</div>`;
  }
  if (d.access && d.access.foreign) {
    note += `<div class="push-note">这个仓库属于 <b>${esc(d.access.owner)}</b>，`
      + `当前登录的是 <b>${esc(d.access.login)}</b>。真推送时会再查一次写权限。</div>`;
  }
  $('#pushNote').innerHTML = note;

  if (!n) {
    $('#pushList').innerHTML = '<div class="push-empty">本地和远程已经一致，没有要推的提交</div>';
    btn.disabled = true;
    btn.textContent = '没有可推送的提交';
    return;
  }
  if (d.behind > 0) {
    // 远程领先时推送必被拒，直接把确认按钮关掉并说明原因，别让人白推一趟
    btn.disabled = true;
    btn.textContent = '先拉取再推送';
    return;
  }

  const rows = (d.commits || []).map((c) => `<div class="push-item">
      <span class="push-hash">${esc(c.hash)}</span>
      <span class="push-subj" title="${esc(c.subject)}">${esc(c.subject)}</span>
      <span class="push-when">${esc(relTime(c.when))}</span>
    </div>`).join('');

  // 后端最多列 80 条，多的就明说，别让人以为全在这儿了
  const rest = n - (d.commits || []).length;
  const more = rest > 0
    ? `<div class="push-item"><span class="push-subj" style="color:var(--text-3)">…还有 ${rest} 个提交没列出来</span></div>`
    : '';

  $('#pushList').innerHTML = rows + more;
  $('#pushInfo').textContent = d.slug ? `推送到 ${d.slug}` : '';
  btn.disabled = false;
  btn.textContent = `推送 ${n} 个提交`;
}

// 预览里点了确认，才真正开始推
async function confirmPush() {
  if (PUSH.busy || !PUSH.data || !PUSH.data.ok) return;
  const p = S.projects.find((x) => x.id === PUSH.id);
  if (!p) return;
  PUSH.busy = true;
  $('#pushConfirm').disabled = true;
  $('#pushConfirm').textContent = '推送中…';
  $('#pushOverlay').hidden = true;        // 进度交给卡片按钮和 toast 说
  await doPush(p);
}

async function doPush(p) {
  if (PUSHING.has(p.id)) return;
  const n = (p.status && p.status.ahead) || 0;
  PUSHING.add(p.id);
  // 先给一句「收到了」，不然点下去只是按钮变灰，像什么都没发生
  toast(n ? `正在推送 ${n} 个提交…` : '正在推送…');
  render();                       // 按钮立刻变「推送中…」防重复点
  try {
    const res = await api(`/api/projects/${p.id}/git`, { action: 'push' }, API_SLOW);
    // 后端把最新的探测结果一起回传了，直接拿来更新卡片，
    // 不用再跑一趟单独的探测（少一次往返，也少一个可能失败的点）
    const target = S.projects.find((x) => x.id === p.id);
    if (target && res && res.status) target.status = res.status;
    else await probeOne(p.id);
    if (n) toast(`${n} 个提交已推到 GitHub`);
    if (res && res.error) toast(res.error, true);   // 提交成功但推送失败时后端会带这句
  } catch (e) {
    toast(e.message, true);
  } finally {
    PUSHING.delete(p.id);
    render();
  }
}

/* ───────── 筛选与排序 ───────── */
const NAVS = [
  { id: 'all', label: '全部项目', icon: 'i-folder' },
  { id: 'fav', label: '收藏', icon: 'i-star' },
  { id: 'dirty', label: '有未提交改动', dot: 'var(--amber)' },
  { id: 'ahead', label: '待推送', dot: 'var(--blue)' },
  { id: 'missing', label: '路径缺失', dot: 'var(--red)' },
  { id: 'mismatch', label: '远程不一致', dot: 'var(--red)' },
  { id: 'unlinked', label: '未关联仓库', dot: 'var(--text-3)' },
];

// 一个过滤器只写一遍，侧栏、统计条、实际筛选三处共用
const MATCH_FN = {
  fav: (p) => !!p.favorite,
  dirty: (p) => !!p.status?.dirty,
  ahead: (p) => (p.status?.ahead || 0) > 0,
  missing: (p) => !!p.status && !p.status.exists,
  mismatch: (p) => p.status?.match === false,
  unlinked: (p) => !p.github,
};

function countOf(id) {
  if (id === 'all') return S.projects.length;
  const fn = MATCH_FN[id];
  return fn ? S.projects.filter(fn).length : 0;
}

function setFilter(id) {
  S.filter = id || 'all';
  S.tag = '';           // 换类别时把标签条件清掉，免得出现「两个条件叠加后什么都没有」
  render();
}

function statusRank(p) {
  const st = p.status;
  if (!st) return 3;
  if (!st.exists) return 0;
  if (!st.is_git) return 2;
  if (st.dirty) return 1;
  return 4;
}

function visibleList() {
  let list = S.projects.slice();

  const raw = S.q.trim();
  const q = raw.toLowerCase();
  S.qSlug = '';
  if (q) {
    // 粘整条仓库地址时按 slug 精确比对。
    // 直接做文本包含会因为写法差异漏掉：ssh 写法、大小写、结尾的 .git
    const qSlug = slugOf(raw);
    if (qSlug) {
      S.qSlug = qSlug;
      list = list.filter((p) => slugOf(p.github) === qSlug);
    } else {
      // 空格当「且」用：「zy git」能同时命中 zy2755 下的 git-practice。
      // 之前是整串包含匹配，中间差一个字就搜不出来，明明两个词都在。
      const words = q.split(/\s+/).filter(Boolean);
      list = list.filter((p) => {
        const hay = [
          p.name, p.path, p.github, p.description, p.language, (p.tags || []).join(' '),
        ].join(' ').toLowerCase();
        return words.every((w) => hay.includes(w));
      });
    }
  }

  if (S.tag) list = list.filter((p) => (p.tags || []).includes(S.tag));

  if (S.filter === 'fav') list = list.filter(MATCH_FN.fav);
  else if (MATCH_FN[S.filter]) list = list.filter(MATCH_FN[S.filter]);

  const cmp = {
    recent: (a, b) => (b.status?.last_commit_at || '').localeCompare(a.status?.last_commit_at || ''),
    opened: (a, b) => (b.last_opened || '').localeCompare(a.last_opened || ''),
    name: (a, b) => String(a.name).localeCompare(String(b.name), 'zh'),
    status: (a, b) => statusRank(a) - statusRank(b),
    added: (a, b) => (b.created_at || '').localeCompare(a.created_at || ''),
  }[S.sort] || (() => 0);

  // 收藏永远排前面，其余按选定规则
  list.sort((a, b) => (b.favorite ? 1 : 0) - (a.favorite ? 1 : 0) || cmp(a, b));
  return list;
}

/* ───────── 渲染 ───────── */

function render() {
  renderNav();
  renderTags();
  renderStats();
  renderCards();
}

function renderNav() {
  $('#nav').innerHTML = NAVS.map((n) => {
    const cnt = countOf(n.id);
    const lead = n.icon
      ? icon(n.icon)
      : `<span class="dot" style="background:${n.dot}"></span>`;
    return `<div class="nav-item ${S.filter === n.id ? 'on' : ''}" data-filter="${n.id}">
      ${lead}<span>${n.label}</span><span class="cnt">${cnt}</span>
    </div>`;
  }).join('');
}

function renderTags() {
  const map = new Map();
  S.projects.forEach((p) => (p.tags || []).forEach((t) => map.set(t, (map.get(t) || 0) + 1)));
  const tags = [...map.entries()].sort((a, b) => b[1] - a[1]);
  $('#tagCloud').innerHTML = tags.length
    ? tags.map(([t, c]) =>
        `<span class="tag-chip ${S.tag === t ? 'on' : ''}" data-tag="${esc(t)}">${esc(t)} ${c}</span>`).join('')
    : `<span style="font-size:12px;color:var(--text-3);padding:0 10px">还没有标签</span>`;
}

// 顶部统计条同时也是快捷筛选：点一下只看这一类，再点一下回到全部
const STAT_CELLS = [
  { id: 'all', icon: 'i-folder', key: 'total', label: '项目总数', tip: '显示全部项目' },
  { id: 'dirty', icon: 'i-edit', key: 'dirty', label: '有未提交改动', cls: 'a', tip: '只看工作区有改动、还没提交的项目' },
  { id: 'ahead', icon: 'i-refresh', key: 'ahead', label: '待推送', tip: '只看本地已有提交、还没推到 GitHub 的项目' },
  { id: 'missing', icon: 'i-close', key: 'missing', label: '路径缺失', cls: 'r', tip: '只看文件夹已被移动、改名或删掉的项目' },
  { id: 'mismatch', icon: 'i-alert', key: 'mismatch', label: '远程不一致', cls: 'r', tip: '只看仓库真实的 remote 与登记的 GitHub 地址对不上的项目' },
];

function renderStats() {
  const s = S.stats;
  $('#stats').innerHTML = STAT_CELLS.map((c) => {
    const n = s[c.key] || 0;
    return `<button class="stat ${S.filter === c.id ? 'on' : ''} ${n ? '' : 'zero'}"
      data-filter="${c.id}" title="${esc(c.tip)}">
      <span class="stat-i ${c.cls || ''}">${icon(c.icon)}</span>
      <span class="stat-body">
        <span class="stat-n">${n}</span>
        <span class="stat-l">${esc(c.label)}</span>
      </span>
    </button>`;
  }).join('');
  renderRepairTip();
}

// 正在推送的项目 id。按钮上写着「推送」，点了就该真的推送，
// 而不是弹个窗让人再找一次按钮 —— 推送期间按钮显示「推送中…」防重复点。
const PUSHING = new Set();

function badgesFor(p) {
  const st = p.status;
  const out = [];
  if (!st) {
    out.push(['', '检查中…']);
  } else if (!st.exists) {
    out.push(['danger', '路径缺失']);
  } else if (!st.is_git) {
    out.push(['', '非 Git 仓库']);
  } else {
    // 头一个徽章讲的是「同步状态」，不是「工作区有没有改动」。
    // 以前工作区干净就一口咬定写「干净」，可要是有提交没推上去，
    // 卡片就成了「干净 + 待推送 3」——两个徽章看着像在吵架，
    // 每次都得解释半天「干净指的是没未提交的改动」。现在只在真的全同步时才说干净。
    const ahead = st.ahead || 0;
    const behind = st.behind || 0;
    if (st.dirty) {
      out.push(['warn', `● 有改动 ${st.changed}`,
        '工作区有还没提交的改动']);
    } else if (!ahead && !behind) {
      out.push(['ok', '✓ 已同步',
        '工作区没有未提交的改动，本地和 GitHub 上的内容一致']);
    }
    if (ahead > 0) {
      // 第 5 个参数是 data-act：点这个徽章能直接看看是哪几个提交要走
      out.push(['info', `↑ 待推送 ${ahead}`,
        `${ahead} 个提交本地已经 commit 了，但还没推到 GitHub。工作区本身是干净的`
        + '\n点一下可以查看具体是哪些提交', null, 'push-preview']);
    }
    if (behind > 0) {
      out.push(['info', `↓ 待拉取 ${behind}`,
        `远程有 ${behind} 个提交本地还没有，点开卡片拉取一下`]);
    }
    if (st.match === false) {
      out.push(['danger', '远程不一致',
        `登记的是 ${p.github || '（空）'}\n实际 remote 是 ${st.remote || '（未设置）'}`]);
    }
  }
  // 公开/私有：只有问过 GitHub 才会有，查不到就干脆不标（宁缺勿错）
  const vis = S.vis[slugOf(p.github)];
  if (p.github && vis) {
    out.push(vis.private
      ? ['lock', '私有', 'GitHub 上这个仓库是私有的，只有被授权的人能看到代码', 'i-lock']
      : ['pub', '公开', 'GitHub 上这个仓库是公开的，任何人都能看到代码', 'i-globe']);
  }
  if (st && st.is_git && st.branch && st.branch !== 'HEAD') out.push(['', st.branch]);
  if (p.language) out.push(['tag', p.language]);
  (p.tags || []).slice(0, 3).forEach((t) => out.push(['tag', t]));
  return out.map(([cls, txt, tip, ico, act]) =>
    `<span class="badge ${cls}${act ? ' clickable' : ''}"`
    + `${act ? ` data-act="${act}"` : ''}${tip ? ` title="${esc(tip)}"` : ''}>${
      ico ? icon(ico) : ''}${esc(txt)}</span>`).join('');
}

function cardHtml(p) {
  const st = p.status || {};
  const commitLine = st.last_commit_msg
    ? `<div class="commit">${icon('i-code', 'ico')}<span>${esc(relTime(st.last_commit_at))} · ${esc(st.last_commit_msg)}</span></div>`
    : (p.description ? `<div class="commit">${esc(p.description)}</div>` : '');

  // 「提交」按钮只在真有事可做时出现 —— 干净的仓库多点一个按钮只会碍事
  const pushing = PUSHING.has(p.id);
  const needsCommit = st.dirty || (st.ahead || 0) > 0;
  const commitBtn = needsCommit || pushing
    ? `<button class="act commit-cta" data-act="commit"${pushing ? ' disabled' : ''} title="${
        pushing ? '正在推送，稍等' : (st.dirty ? '提交改动，或推送到 GitHub' : '看看哪几个提交要推，确认了再走')
      }">${icon('i-commit')}${pushing ? '推送中…' : (st.dirty ? '提交' : '推送')}</button>`
    : '';

  return `<article class="card" data-id="${p.id}">
    <div class="card-head">
      <div class="avatar" style="${avatarStyle(p.name)}">${esc(firstChar(p.name))}</div>
      <div class="title-wrap">
        <h3 class="card-title" title="${esc(p.name)}">${esc(p.name)}</h3>
        <div class="card-path" data-act="copy" title="${esc(p.path)}">${esc(p.path)}</div>
      </div>
      <button class="fav ${p.favorite ? 'on' : ''}" data-act="fav" title="${p.favorite ? '取消收藏' : '收藏'}">
        ${icon(p.favorite ? 'i-star-fill' : 'i-star')}
      </button>
    </div>
    <div class="badges">${badgesFor(p)}</div>
    ${commitLine}
    <div class="card-actions">
      ${commitBtn}
      <button class="act" data-act="folder" title="在资源管理器里打开">${icon('i-folder')}打开</button>
      <button class="act ${p.github ? '' : 'dim'}" data-act="github"
        title="${p.github ? '打开 GitHub 仓库' : '还没有关联 GitHub 仓库，点这里补上'}">${icon('i-github')}</button>
      <button class="act ghostly" data-act="release"
        title="发布 Release：把打包产物传到 GitHub">${icon('i-tag')}</button>
      <button class="act" data-act="vscode" title="用 VS Code 打开">${icon('i-code')}</button>
      <button class="act ghostly push" data-act="edit" title="编辑">${icon('i-edit')}</button>
      <button class="act ghostly danger" data-act="del" title="从列表移除">${icon('i-trash')}</button>
    </div>
  </article>`;
}

function renderCards() {
  const list = visibleList();
  const box = $('#content');

  if (!S.projects.length) {
    box.innerHTML = `<div class="empty">
      <div class="empty-ico">${icon('i-folder')}</div>
      <h3>还没有登记任何项目</h3>
      <p>最快的方式是让它自己找：选一个你放代码的目录，<br>它会把里面所有 Git 仓库连远程地址一起列出来。</p>
      <button class="btn primary" data-act="scan-top" style="margin:0 auto">
        ${icon('i-scan')}扫描本地目录</button>
    </div>`;
    return;
  }

  if (!list.length) {
    const filtering = S.filter !== 'all' || S.tag || S.q.trim();
    const label = (NAVS.find((n) => n.id === S.filter) || {}).label;
    box.innerHTML = `<div class="empty">
      <div class="empty-ico">${icon('i-search')}</div>
      <h3>这里没有符合条件的项目</h3>
      <p>${filtering && label && !S.qSlug ? `当前筛选：<b>${esc(label)}</b>（0 个）<br>` : ''}${
        S.qSlug
          ? `登记过的项目里没有 <b>${esc(S.qSlug)}</b>。<br>不过磁盘上可能还有没登记的克隆。`
          : '换个筛选条件，或者清空搜索框试试。'}</p>
      ${S.qSlug ? `<button class="btn" data-act="find-url" style="margin:0 auto 8px">
        ${icon('i-repo')}按这个链接找本机</button>` : ''}
      ${filtering ? `<button class="btn" data-act="clear-filter" style="margin:0 auto">
        ${icon('i-close')}清除所有筛选</button>` : ''}
    </div>`;
    return;
  }

  const ahead = S.projects.filter((p) => (p.status?.ahead || 0) > 0);
  // 搜东西的时候别插这条 —— 搜索结果上方突然冒出「全部推送」很跳戏
  const showBar = ahead.length && !S.q.trim() && (S.filter === 'all' || S.filter === 'ahead');
  const bar = showBar ? `<div class="pushbar">
      <span>还有 <b>${ahead.length}</b> 个项目、共 <b>${
        ahead.reduce((n, p) => n + p.status.ahead, 0)}</b> 个提交没推上去</span>
      <button class="btn sm primary" data-act="push-all">全部推送</button>
    </div>` : '';

  box.innerHTML = `${bar}<div class="grid">${list.map(cardHtml).join('')}</div>`;
  paintCursor();          // 重绘后把键盘选中框补回来
}

/* ───────── 键盘操作 ───────── */

/**
 * j/k 上下移动选中框，Enter 打开，C 提交。
 *
 * 用 id 记而不是索引：重绘、筛选、排序都会让索引错位，id 不会。
 * 不需要鼠标也能把这一屏走完，项目多的时候比摸鼠标快得多。
 */
function paintCursor() {
  const cards = $$('#content .card');
  cards.forEach((el) => el.classList.toggle('is-cursor', el.dataset.id === S.cursor));
  const cur = cards.find((el) => el.dataset.id === S.cursor);
  if (cur) cur.scrollIntoView({ block: 'nearest' });
}

function moveCursor(step) {
  const cards = $$('#content .card');
  if (!cards.length) return;
  let i = cards.findIndex((el) => el.dataset.id === S.cursor);
  if (i < 0) i = step > 0 ? -1 : cards.length;     // 还没选中过：往下从第一个开始
  i = Math.min(cards.length - 1, Math.max(0, i + step));
  S.cursor = cards[i].dataset.id;
  paintCursor();
}

function cursorProject() {
  return S.projects.find((x) => x.id === S.cursor) || null;
}

/**
 * 一次把「本地领先远程」的项目全推上去。
 *
 * 推之前把清单摊开给人看一眼 —— 批量操作最怕「不知道它到底动了什么」。
 * 只推已经提交的 commit，工作区里没提交的改动一概不碰，所以不存在「把半成品推上去」。
 */
async function pushAll() {
  const items = S.projects.filter((p) => (p.status?.ahead || 0) > 0);
  if (!items.length) return toast('没有待推送的项目');

  const lines = items.map((p) => `· ${p.name}（${p.status.ahead} 个提交）`).join('\n');
  if (!confirm(`即将推送 ${items.length} 个项目：\n\n${lines}\n\n`
    + '只推已经提交的 commit，不会碰工作区里没提交的改动。继续？')) return;

  const btn = document.querySelector('[data-act="push-all"]');
  const old = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = '推送中…'; }

  try {
    const d = await api('/api/push-all', {});
    const bad = (d.results || []).filter((r) => !r.ok);
    if (bad.length) {
      toast(`${d.msg}：${bad.map((b) => b.name).join('、')}`, true);
    } else {
      toast(d.msg || '已推送');
    }
    await loadState();
    silentProbe();
  } catch (e) {
    toast(e.message, true);
  } finally {
    // 重绘后这个按钮可能已经不在了，先确认它还活着再复位
    const cur = document.querySelector('[data-act="push-all"]');
    if (cur && cur === btn) { cur.disabled = false; cur.textContent = old; }
  }
}

/* ───────── 操作 ───────── */

async function doOpen(id, target) {
  try {
    await api('/api/open', { id, target });
    return true;
  } catch (e) {
    toast(e.message, true);
    return false;
  }
}

/** 和后端 now_iso() 同一个格式（本地时间、不带时区后缀），排序时才能按字符串比。 */
function nowIso() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
    + `T${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

/**
 * 打开项目（双击卡片走这里）。
 * 后端已经写了 last_opened，这里同步更新本地副本 —— 不然「最近打开」排序要等下次刷新才对。
 */
async function openCard(p) {
  if (!(await doOpen(p.id, 'folder'))) return;
  p.last_opened = nowIso();
  if (S.sort === 'opened') renderCards();
}

async function toggleFav(p) {
  try {
    await api('/api/projects', { ...p, favorite: !p.favorite, path: p.path });
    // 本地先更新，避免等一轮请求
    p.favorite = !p.favorite;
    render();
  } catch (e) {
    toast(e.message, true);
  }
}

async function removeProject(p) {
  if (!confirm(`把「${p.name}」从列表里移除？\n\n只是删掉这条记录，本地文件夹和 GitHub 仓库都不会动。`)) return;
  try {
    await fetch(`/api/projects/${p.id}`, { method: 'DELETE' })
      .then((r) => r.json())
      .then((j) => { if (!j.ok) throw new Error(j.error); });
    S.projects = S.projects.filter((x) => x.id !== p.id);
    toast('已移除');
    await loadState();
  } catch (e) {
    toast(e.message, true);
  }
}

async function copyPath(path) {
  try {
    await navigator.clipboard.writeText(path);
    toast('路径已复制');
  } catch {
    toast('复制失败，请手动选中', true);
  }
}

/* ───────── 新增 / 编辑弹窗 ───────── */

function openForm(p) {
  $('#formTitle').textContent = p ? '编辑项目' : '新增项目';
  $('#fId').value = p?.id || '';
  $('#fName').value = p?.name || '';
  $('#fPath').value = p?.path || '';
  $('#fGithub').value = p?.github || '';
  $('#fLang').value = p?.language || '';
  $('#fTags').value = (p?.tags || []).join(', ');
  $('#fDesc').value = p?.description || '';
  $('#fFav').checked = !!p?.favorite;
  $('#formOverlay').hidden = false;
  setTimeout(() => $('#fPath').focus(), 60);
}

async function submitForm(ev) {
  ev.preventDefault();
  const id = $('#fId').value;
  const payload = {
    name: $('#fName').value.trim(),
    path: $('#fPath').value.trim(),
    github: $('#fGithub').value.trim(),
    language: $('#fLang').value.trim(),
    tags: $('#fTags').value,
    description: $('#fDesc').value.trim(),
    favorite: $('#fFav').checked,
  };
  if (!payload.path) return toast('本地路径必填', true);

  try {
    if (id) await api(`/api/projects/${id}`, { ...payload, __patch: 1 });
    else await api('/api/projects', payload);
    $('#formOverlay').hidden = true;
    await loadState();
    silentProbe();
    loadVisibility(true);        // 刚填的仓库地址可能是新的，强制重查一次公开/私有
  } catch (e) {
    toast(e.message, true);
  }
}

/* ───────── 扫描弹窗 ───────── */

function openScan() {
  $('#scanOverlay').hidden = false;
  $('#rootHints').innerHTML = S.scanRoots.length
    ? S.scanRoots.slice(0, 5).map((r) => `<button data-root="${esc(r)}">${esc(r)}</button>`).join('')
    : '<span>还没有扫描记录</span>';
  if (!$('#sRoot').value && S.scanRoots.length) $('#sRoot').value = S.scanRoots[0];
  setTimeout(() => $('#sRoot').focus(), 60);
}

async function runScan() {
  const root = $('#sRoot').value.trim();
  if (!root) return toast('先填一个要扫描的目录', true);
  const btn = $('#scanRun');
  btn.disabled = true;
  btn.textContent = '扫描中…';
  $('#scanResult').innerHTML = '<div class="empty-sm">正在翻找 Git 仓库，目录大的话要等几秒…</div>';
  try {
    const data = await api('/api/scan', { root, depth: Number($('#sDepth').value) });
    S.scanItems = data.items || [];
    S.scanRoots = [data.root, ...S.scanRoots.filter((r) => r !== data.root)];
    renderScanResult();
    $('#rootHints').innerHTML = S.scanRoots.slice(0, 5)
      .map((r) => `<button data-root="${esc(r)}">${esc(r)}</button>`).join('');
  } catch (e) {
    $('#scanResult').innerHTML = `<div class="empty-sm">${esc(e.message)}</div>`;
  } finally {
    btn.disabled = false;
    btn.textContent = '开始扫描';
  }
}

function renderScanResult() {
  const items = S.scanItems;
  if (!items.length) {
    $('#scanResult').innerHTML = '<div class="empty-sm">这个目录里没找到 Git 仓库，换个目录或加大层数试试。</div>';
    $('#scanInfo').textContent = '';
    $('#scanImport').disabled = true;
    return;
  }
  $('#scanResult').innerHTML = items.map((it, i) => `
    <label class="scan-row">
      <input type="checkbox" data-idx="${i}" ${it.imported ? '' : 'checked'} ${it.imported ? 'disabled' : ''}>
      <span class="sr-main">
        <span class="sr-name">${esc(it.name)} ${it.imported ? '<span class="badge">已收录</span>' : ''}</span>
        <span class="sr-path">${esc(it.path)}</span>
      </span>
      ${it.github ? '<span class="badge info">GitHub</span>' : '<span class="badge">无远程</span>'}
    </label>`).join('');

  const fresh = items.filter((x) => !x.imported).length;
  $('#scanInfo').textContent = `找到 ${items.length} 个仓库，其中 ${fresh} 个可导入`;
  $('#scanImport').disabled = fresh === 0;
  updateImportLabel();
}

function updateImportLabel() {
  const n = $$('#scanResult input[type=checkbox]:checked').length;
  const btn = $('#scanImport');
  btn.textContent = n ? `导入 ${n} 个` : '导入选中';
  btn.disabled = n === 0;
}

async function importScan() {
  const pick = $$('#scanResult input[type=checkbox]:checked')
    .map((cb) => S.scanItems[Number(cb.dataset.idx)]);
  if (!pick.length) return;
  const btn = $('#scanImport');
  btn.disabled = true;
  btn.textContent = '导入中…';
  try {
    // 导入虽然是纯本机操作（毫秒级），但项目多时会顺带算语言、写清单，
    // 给足 60 秒；真超时了也要把按钮还原，不然界面会一直停在「导入中…」。
    await api('/api/scan/import', { items: pick }, 60000);
    $('#scanOverlay').hidden = true;
    await loadState();
    silentProbe();
  } catch (e) {
    toast(e.message, true);
    // 关键：无论什么原因失败，按钮都要回到可点的样子
    btn.disabled = false;
    updateImportLabel();
    svcCheckSoon();      // 顺手探一下服务还在不在，挂了就亮提示条
  }
}

/* ───────── 目录选择器（内置） ───────── */

const PICK = { onPick: null, data: null };

function openDirPicker(startPath, onPick) {
  PICK.onPick = onPick;
  PICK.data = null;
  $('#pickerOverlay').hidden = false;
  return browseTo(startPath || '');
}

async function browseTo(path) {
  try {
    const d = await api('/api/browse', { path });
    PICK.data = d;
    renderPicker();
  } catch (e) {
    toast(e.message, true);
  }
}

function renderPicker() {
  const d = PICK.data;
  if (!d) return;

  $('#pickPath').value = d.path || '';
  $('#pickUp').disabled = d.parent === null;

  $('#pickShort').innerHTML = (d.shortcuts || [])
    .map((s) => `<button data-jump="${esc(s.path)}" title="${esc(s.path)}">${esc(s.label)}</button>`)
    .join('');

  $('#dirList').innerHTML = d.dirs.length
    ? d.dirs.map((x) => `
      <div class="dir-row" data-enter="${esc(x.path)}">
        ${icon(x.is_repo ? 'i-github' : 'i-folder', 'ico di' + (x.is_repo ? ' repo' : ''))}
        <span class="dn">${esc(x.name)}</span>
        ${x.is_repo ? '<span class="repo-tag">Git</span>' : ''}
      </div>`).join('')
    : `<div class="empty-sm">${d.path ? '这个文件夹下没有子文件夹' : '没检测到可用磁盘'}</div>`;

  if (d.path && d.self_repo) {
    const extra = [d.self_language, d.self_github].filter(Boolean).join(' · ');
    $('#pickInfo').textContent = '当前就是 Git 仓库' + (extra ? '：' + extra : '');
  } else {
    $('#pickInfo').textContent = d.path ? '将选中当前这个文件夹' : '先挑一个磁盘';
  }

  $('#pickConfirm').disabled = !d.path;
  $('#dirList').scrollTop = 0;
}

/* ───────── 按链接反查本地 ───────── */

const FR = { busy: false, data: null };

function openFind(url = '', auto = false) {
  const roots = S.scanRoots || [];
  $('#frDeepNote').textContent = roots.length
    ? `翻 ${roots.map((r) => r).join('、')}`
    : '还没有扫描根，只能翻已登记的项目';
  $('#frDeep').disabled = !roots.length;
  $('#frUrl').value = url;
  $('#frHint').textContent = '';
  $('#frList').innerHTML = '';
  $('#findOverlay').hidden = false;
  if (auto && url) {
    // 从「搜索没结果」点进来时，直接开查，省一次点击
    setTimeout(runFind, 80);
  } else {
    setTimeout(() => $('#frUrl').focus(), 60);
  }
}

async function runFind() {
  const url = $('#frUrl').value.trim();
  if (!url) return toast('先粘一个仓库地址', true);
  if (FR.busy) return;
  FR.busy = true;
  const deep = $('#frDeep').checked;
  $('#frGo').disabled = true;
  $('#frGo').textContent = '查找中…';
  $('#frHint').textContent = deep ? '正在翻已登记项目和扫描根…' : '正在翻已登记项目…';
  $('#frList').innerHTML = '';
  try {
    const d = await api(`/api/find-repo?url=${encodeURIComponent(url)}&deep=${deep ? 1 : 0}`);
    FR.data = d;
    renderFind(d);
  } catch (e) {
    $('#frHint').textContent = '';
    $('#frList').innerHTML = `<div class="fr-none">${esc(e.message)}</div>`;
  } finally {
    FR.busy = false;
    $('#frGo').disabled = false;
    $('#frGo').textContent = '查一下';
  }
}

function renderFind(d) {
  $('#frHint').innerHTML = `要找的是 <b>${esc(d.pretty)}</b> <span class="fr-host">${esc(d.host)}</span>`;

  if (!d.hits.length) {
    const scope = d.deep
      ? `已登记的项目${d.roots.length ? ` + ${d.roots.length} 个扫描根（翻到 ${d.scanned} 个仓库）` : ''}`
      : '已登记的项目';
    $('#frList').innerHTML = `<div class="fr-none">
      <div class="fr-none-ico">${icon('i-repo')}</div>
      <p class="fr-none-t">本机没找到这个仓库</p>
      <p class="fr-sub">只在${esc(scope)}里翻过，别的地方可能还放着。</p>
      <div class="fr-none-act">
        ${d.deep ? '' : '<button class="btn sm" data-fr="deep">连扫描根再找一遍</button>'}
        <button class="btn sm" data-fr="add">手动登记一个已有文件夹</button>
      </div>
    </div>`;
    return;
  }

  $('#frList').innerHTML = d.hits.map((h) => `
    <div class="fr-item">
      <div class="fr-main">
        <div class="fr-name">
          ${esc(h.name)}
          ${h.registered
            ? '<span class="fr-tag ok">已登记</span>'
            : '<span class="fr-tag">没登记</span>'}
          ${h.exists ? '' : '<span class="fr-tag bad">文件夹不在了</span>'}
        </div>
        <div class="fr-path" title="${esc(h.path)}">${esc(h.path)}</div>
        ${h.why ? `<div class="fr-why">${esc(h.why)}</div>` : ''}
      </div>
      <div class="fr-acts">
        ${h.registered && h.exists
          ? `<button class="btn sm" data-fr="goto" data-id="${esc(h.id)}">看卡片</button>
             <button class="btn sm" data-fr="folder" data-id="${esc(h.id)}">打开</button>`
          : `<button class="btn sm" data-fr="reg" data-path="${esc(h.path)}">登记它</button>`}
      </div>
    </div>`).join('');
}

function gotoCard(id) {
  $('#findOverlay').hidden = true;
  S.q = ''; $('#q').value = '';
  S.filter = 'all'; S.tag = '';
  render();
  setTimeout(() => {
    const card = document.querySelector(`.card[data-id="${id}"]`);
    if (!card) return;
    card.scrollIntoView({ behavior: 'smooth', block: 'center' });
    card.classList.add('flash');
    setTimeout(() => card.classList.remove('flash'), 1600);
  }, 90);
}

/* ───────── 批量修路径 ───────── */

// 旧根 → 新根，一次改一批。
// 「新位置有没有这个文件夹」由后端算，因为只有它能真的去 stat 磁盘。
const RP = { data: null, picked: new Set(), busy: false };
let rpTimer;

const RP_STATE = {
  ok: ['ok', '可修复'],
  gone: ['danger', '新位置没有它'],
  skip: ['', '旧根下没有它'],
  wait: ['', '等新位置'],
};

function renderRepairTip() {
  const n = S.stats.missing_paths || 0;
  const tip = $('#repairTip');
  tip.hidden = n === 0;
  if (n === 0) return;
  $('#repairTipTxt').textContent =
    `${n} 个项目的文件夹找不到了 —— 可能是挪了位置、改了名，或者换了盘`;
}

async function openRepair() {
  RP.picked = new Set();
  RP.data = null;
  $('#rpOld').value = '';
  $('#rpNew').value = '';
  $('#rpList').innerHTML = '<div class="empty-sm">正在检查…</div>';
  $('#rpApply').textContent = '应用';
  $('#rpApply').disabled = true;
  $('#repairOverlay').hidden = false;
  await rpPlan({ fillOld: true });
}

async function rpPlan({ oldRoot, newRoot, fillOld = false } = {}) {
  const oldVal = oldRoot !== undefined ? oldRoot : $('#rpOld').value.trim();
  const newVal = newRoot !== undefined ? newRoot : $('#rpNew').value.trim();
  const qs = new URLSearchParams({ old_root: oldVal, new_root: newVal });
  try {
    const d = await api('/api/repair-paths?' + qs.toString());
    RP.data = d;
    // 只在这个弹窗刚打开、旧位置还空着时，把推断值填进去 ——
    // 之后用户自己清空就不该被抢回去
    if (fillOld && !oldVal) $('#rpOld').value = d.old_root || '';
    // 每次重算都默认勾上所有「能修的」，用户随后可以取消某几条
    RP.picked = new Set(d.items.filter((x) => x.state === 'ok').map((x) => x.id));
    renderRepair();
  } catch (e) {
    $('#rpList').innerHTML = `<div class="empty-sm">${esc(e.message)}</div>`;
  }
}

function renderRepair() {
  const d = RP.data;
  if (!d) return;
  const okCount = d.items.filter((x) => x.state === 'ok').length;

  $('#rpSub').textContent = d.items.length
    ? `${d.items.length} 个项目路径失效`
    : '没有路径失效的项目';
  $('#rpHint').textContent = !d.old_root
    ? '没能从这些失效项目里推断出共同的旧位置 —— 手动填一下「旧位置」；或者直接选好「新位置」，我会按文件夹名试着对号'
    : (d.new_root && !d.items.some((x) => x.state === 'ok')
      ? '填的新位置下没能对上号 —— 确认一下新旧目录的层级是否一致（比如都是 ...\\git克隆\\项目名）'
      : '');

  $('#rpList').innerHTML = d.items.length ? d.items.map((x) => {
    const [cls, label] = RP_STATE[x.state] || ['', ''];
    const can = x.state === 'ok';
    const on = RP.picked.has(x.id);
    return `<label class="rp-row ${can ? '' : 'off'}">
      <input type="checkbox" data-rp="${esc(x.id)}" ${on ? 'checked' : ''} ${can ? '' : 'disabled'}>
      <div class="rp-body">
        <div class="rp-top">
          <span class="rp-name">${esc(x.name)}</span>
          <span class="rp-badge ${cls}">${esc(label)}${x.note ? ' · ' + esc(x.note) : ''}</span>
        </div>
        <div class="rp-path" title="${esc(x.old_path)}">${esc(x.old_path)}</div>
        ${x.new_path ? `<div class="rp-path new" title="${esc(x.new_path)}">
          <svg class="ico"><use href="#i-down"></use></svg>${esc(x.new_path)}</div>` : ''}
      </div>
    </label>`;
  }).join('') : `<div class="empty-sm">${
    d.total ? '所有项目路径都在，没什么要修的 🌿' : '还没有登记任何项目'
  }</div>`;

  const pickedN = RP.picked.size;
  $('#rpInfo').textContent = okCount
    ? `可修复 ${okCount} 个 · 已选 ${pickedN} 个`
    : '';
  $('#rpApply').disabled = pickedN === 0 || RP.busy;
}

async function repairApply() {
  if (RP.busy || !RP.picked.size) return;
  const items = RP.data.items
    .filter((x) => RP.picked.has(x.id))
    .map((x) => ({ id: x.id, path: x.new_path }));
  RP.busy = true;
  const btn = $('#rpApply');
  btn.disabled = true;
  btn.textContent = '修复中…';
  try {
    // 成功的提示由 api() 统一弹（后端把「修好几个、跳过几个」写在 msg 里）
    await api('/api/repair-paths', { action: 'apply', items });
    $('#repairOverlay').hidden = true;
    await loadState();
    silentProbe();
  } catch (e) {
    toast(e.message, true);
    RP.busy = false;
    btn.textContent = '应用';
    renderRepair();
  }
}

/* ───────── 提交与推送面板 ───────── */

const CM = {
  id: null,
  detail: null,
  picked: new Set(),
  busy: null,
  open: new Set(),      // 哪些文件展开了 diff
  diffs: new Map(),     // path -> 已拉到的 diff，重复点开不用再请求
  err: '',              // 提交/推送失败的说明，常驻在弹窗里（toast 两秒就没了，不够看）
};

// 状态字母配色，跟 .cm-st.* 对应
const KIND_CLS = { M: 'm', A: 'a', D: 'd', R: 'r', C: 'c', T: 't', U: 'u', '?': 'q' };

async function openCommit(p) {
  CM.id = p.id;
  CM.detail = null;
  CM.picked = new Set();
  CM.busy = null;
  CM.open = new Set();
  CM.diffs = new Map();
  CM.err = '';
  $('#cmTitle').textContent = p.name;
  $('#cmSub').textContent = p.path || '';
  $('#cmMsg').value = '';
  $('#cmRecent').innerHTML = '';
  $('#cmSync').innerHTML = '<span class="cm-branch">读取中…</span>';
  $('#cmFilesHead').innerHTML = '';
  $('#cmFiles').innerHTML = '<div class="cm-empty">正在读取改动…</div>';
  $('#cmInfo').textContent = '';
  $('#commitOverlay').hidden = false;
  loadVisibility();              // 让弹窗里的公开/私有标记也别缺席（自带节流）

  try {
    const d = await api(`/api/projects/${p.id}/git`);
    CM.detail = d;
    // 默认全选：绝大多数时候就是「把改动都提交了」
    CM.picked = new Set((d.files || []).map((f) => f.path));
    renderCommit();
    setTimeout(() => $('#cmMsg').focus(), 80);
    // 顺手实时探测这个项目，把卡片的 ahead/behind 刷新到最新，
    // 免得点「推送」打开弹窗后，卡片还停在旧的「待推送 N」。
    probeOne(p.id);
  } catch (e) {
    $('#cmFiles').innerHTML = `<div class="cm-empty">${esc(e.message)}</div>`;
  }
}

function renderCommit() {
  const d = CM.detail;
  if (!d) return;

  const hasChanges = (d.files || []).length > 0;
  // edit=有东西可提交 / sync=只剩推送拉取可做 / error=不是仓库
  const modal = document.querySelector('.commit-modal');
  if (modal) modal.dataset.mode = !d.is_git ? 'error' : (hasChanges ? 'edit' : 'sync');
  const closeBtn = document.querySelector('.modal-foot [data-close-commit]');
  if (closeBtn) closeBtn.textContent = hasChanges ? '取消' : '关闭';

  // 提交/推送失败的说明（尤其是「提交成功但推送没成功」）要常驻在弹窗里，
  // 只弹 2 秒的 toast 很容易没看清就消失，让人以为按钮没反应。
  const errBox = $('#cmError');
  if (errBox) {
    errBox.hidden = !CM.err;
    errBox.textContent = CM.err || '';
  }

  if (!d.is_git) {
    $('#cmSync').innerHTML = '';
    $('#cmFilesHead').innerHTML = '';
    $('#cmFiles').innerHTML = `<div class="cm-empty">${icon('i-alert')}
      <div>${esc(d.error || '这个目录还不是 Git 仓库')}</div></div>`;
    $('#cmInfo').textContent = '';
    setCommitButtons(false);
    return;
  }

  renderSync(d);
  renderFiles(d);
  renderRecent(d);

  const n = CM.picked.size;
  $('#cmHint').textContent = n ? `将提交 ${n} 个文件` : '';
  // 没配用户名的话提交必定失败，提前说清楚，别让人写完一大段话才看到报错；
  // 非本账号的仓库也在这里带一句，配合上面那个 ⚠ 标签
  const acc = d.access || {};
  const tips = [];
  if (!d.identity || !d.identity.name) tips.push('没配置 Git 用户名，提交会失败');
  if (acc.foreign) tips.push(`登录的是 ${acc.login}，仓库属于 ${acc.owner}`);
  $('#cmInfo').textContent = tips.join(' · ');
  setCommitButtons(n > 0 && !CM.busy);
}

function renderSync(d) {
  const busy = CM.busy;
  const out = [`<span class="cm-branch" title="当前分支 / 上游：${esc(d.upstream || '未设置')}">
    ${icon('i-commit')}${esc(d.branch || '未知')}</span>`];

  if (d.detached) out.push('<span class="badge warn">游离 HEAD</span>');
  if (d.ahead > 0) out.push(`<span class="badge info">↑ 待推送 ${d.ahead}</span>`);
  if (d.behind > 0) out.push(`<span class="badge info">↓ 待拉取 ${d.behind}</span>`);
  if (!d.upstream && !d.detached) out.push('<span class="badge">还没有上游</span>');

  // 公开/私有跟分支状态并排放，点开弹窗就能确认「这库别人看不看得见」
  const v = S.vis[slugOf(d.remote)];
  if (v) {
    out.push(v.private
      ? `<span class="badge lock" title="私有仓库：只有被授权的人能看到">${icon('i-lock')}私有</span>`
      : `<span class="badge pub" title="公开仓库：任何人都能看到代码">${icon('i-globe')}公开</span>`);
  }

  // 仓库不属于当前登录的账号：先提一句，别等点了推送才发现没权限。
  // 真正的权限查询放在推送那一刻（那时才值得为它打一次 API）。
  const acc = d.access || {};
  if (acc.foreign) {
    out.push(`<span class="badge warn" title="当前登录 ${esc(acc.login)}，这个仓库属于 ${esc(acc.owner)}。若没有写权限，推送和发布会在这里被提前拦下。">⚠ 非本账号仓库</span>`);
  }

  // 没上游时也允许推 —— 那正是「首次推送，顺便建立跟踪」
  const canPull = d.has_upstream && !d.detached && !busy;
  const canPush = !d.detached && !busy && (d.ahead > 0 || !d.has_upstream);

  out.push('<span class="grow"></span>');
  out.push(`<button class="btn sm" id="cmPull" ${canPull ? '' : 'disabled'}>${icon('i-down')}${
    busy === 'pull' ? '拉取中…' : '拉取'}</button>`);
  out.push(`<button class="btn sm" id="cmPush" ${canPush ? '' : 'disabled'}>${icon('i-up')}${
    busy === 'push' ? '推送中…' : (d.ahead > 0 ? `推送 ${d.ahead}` : '推送')}</button>`);

  $('#cmSync').innerHTML = out.join('');
}

function renderFiles(d) {
  const box = $('#cmFiles');
  const sc = box.scrollTop;   // 勾选后会重画，把滚动位置接回来
  const files = d.files || [];

  if (!files.length) {
    $('#cmFilesHead').innerHTML = '';
    // 分开说清楚：下面这行指「没有还没提交的文件改动」，
    // 如果上面有「↑ 待推送 N」，那是「已提交但还没推到 GitHub」，两码事。
    const aheadNote = d.ahead > 0 ? `<br>另有 <b>${d.ahead}</b> 个提交待推送（点右上「推送」）` : '';
    box.innerHTML = `<div class="cm-empty">${icon('i-check')}
      <div>工作区是干净的<br>没有未提交的改动${aheadNote}</div></div>`;
    return;
  }

  const allOn = CM.picked.size === files.length;
  $('#cmFilesHead').innerHTML = `
    <label class="all"><input type="checkbox" id="cmAll" ${allOn ? 'checked' : ''}>全选</label>
    <span class="sum">${CM.picked.size}/${files.length} 个文件 ·
      <b class="add">+${d.stat.add}</b> <b class="del">−${d.stat.del}</b></span>`;

  box.innerHTML = files.map((f) => {
    const on = CM.picked.has(f.path);
    const cls = KIND_CLS[f.kind] || 'm';
    const num = [
      f.add ? `<i class="add">+${f.add}</i>` : (f.untracked ? '<i class="add">新增</i>' : ''),
      f.del ? `<i class="del">−${f.del}</i>` : '',
    ].filter(Boolean).join('');
    const opened = CM.open.has(f.path);
    return `<div class="cm-item">
      <div class="cm-line">
        <label class="cm-file ${on ? '' : 'off'}" title="${esc(f.label)}：${esc(f.path)}">
          <input type="checkbox" data-file="${esc(f.path)}" ${on ? 'checked' : ''}>
          <span class="cm-st ${cls}" title="${esc(f.label)}${f.staged ? '（已暂存）' : ''}">${esc(f.kind)}</span>
          <span class="cm-fp">${esc(f.path)}</span>
          <span class="cm-num">${num}</span>
        </label>
        <button class="cm-eye${opened ? ' on' : ''}" data-diff="${esc(f.path)}"
          title="${opened ? '收起改动' : '看这个文件改了什么'}">${icon('i-eye')}</button>
      </div>
      ${opened ? diffPanel(f.path) : ''}
    </div>`;
  }).join('');

  box.scrollTop = sc;
}

/* ── 单文件 diff：点眼睛图标才请求，看过的缓存住 ── */

function diffPanel(path) {
  const d = CM.diffs.get(path);
  if (!d) return '<div class="cm-patch"><div class="cm-dwait">正在读取改动…</div></div>';
  if (d.error) return `<div class="cm-patch"><div class="cm-derr">${esc(d.error)}</div></div>`;
  if (!(d.chunks || []).length) {
    return '<div class="cm-patch"><div class="cm-dwait">这个文件没有可显示的差异</div></div>';
  }
  const body = d.chunks.map((c) => {
    const label = c.stage === 'work' ? '未暂存' : (c.stage === 'index' ? '已暂存' : '新文件');
    const size = c.size ? ` · ${relSize(c.size)}` : '';
    return `<div class="cm-dhd">${label}${size}</div>
      <pre class="cm-dpre">${(c.lines || []).map(diffLine).join('')}</pre>`;
  }).join('');
  const tail = d.truncated ? '<div class="cm-dhd">内容太长，只显示前面一部分</div>' : '';
  return `<div class="cm-patch">${body}${tail}</div>`;
}

function diffLine(ln) {
  const s = String(ln ?? '');
  let cls = '';
  if (s.startsWith('@@')) cls = 'h';
  else if (s.startsWith('+++') || s.startsWith('---')
    || s.startsWith('diff ') || s.startsWith('index ') || s.startsWith('new file')) cls = 'meta';
  else if (s.startsWith('+')) cls = 'a';
  else if (s.startsWith('-')) cls = 'd';
  // 空行在 block 布局里会塌成 0 高，塞个空格撑住
  const body = s === '' ? ' ' : esc(s);
  return `<span class="dl${cls ? ' ' + cls : ''}">${body}</span>`;
}

async function toggleDiff(path) {
  if (!CM.detail) return;
  if (CM.open.has(path)) {
    CM.open.delete(path);
    renderFiles(CM.detail);
    return;
  }
  CM.open.add(path);
  renderFiles(CM.detail);
  if (CM.diffs.has(path)) return;      // 看过就不重复请求

  try {
    const d = await api(`/api/projects/${CM.id}/diff?file=${encodeURIComponent(path)}`);
    CM.diffs.set(path, d);
  } catch (e) {
    CM.diffs.set(path, { error: e.message, chunks: [] });
  }
  // 等请求这段时间里用户可能又收起了，收起就别重绘
  if (CM.open.has(path)) renderFiles(CM.detail);
}

function renderRecent(d) {
  // 最近几条提交只用来「照抄格式」，点一下填进输入框
  const rs = (d.recent || []).slice(0, 4);
  $('#cmRecent').innerHTML = rs.map((r) =>
    `<button data-msg="${esc(r.msg)}" title="点一下填入：${esc(r.msg)}">${esc(r.msg)}</button>`).join('');
}

function setCommitButtons(on) {
  const busy = CM.busy;
  $('#cmCommit').disabled = !on || !!busy;
  $('#cmCommitPush').disabled = !on || !!busy;
  $('#cmCommit').textContent = busy === 'commit' ? '提交中…' : '仅提交';
  $('#cmCommitPush').textContent = busy === 'commitpush' ? '提交并推送中…' : '提交并推送';
}

async function runCommit(push) {
  const d = CM.detail;
  if (!d || CM.busy) return;

  const msg = $('#cmMsg').value.trim();
  if (!msg) {
    $('#cmMsg').focus();
    return toast('先写一句提交信息', true);
  }
  if (!CM.picked.size) return toast('至少勾选一个文件', true);

  CM.busy = push ? 'commitpush' : 'commit';
  CM.err = '';
  renderCommit();   // 先把按钮置灰，免得手快连点两次提示「没有可提交的改动」

  try {
    const res = await api(`/api/projects/${CM.id}/git`, {
      action: 'commit',
      message: msg,
      files: [...CM.picked],
      push,
    });
    if (res.error) {
      // 提交成功了、只是推送失败：本地提交是留着的，得说清楚，别让人以为白干。
      // 弹窗保持打开，把原因常驻显示出来 —— 光靠 toast 两秒就没了。
      CM.err = res.error;
      CM.detail = res.detail;
      CM.picked = new Set((res.detail.files || []).map((f) => f.path));
      toast(res.error, true);
    } else {
      $('#commitOverlay').hidden = true;   // 成功提示由 api() 统一弹
    }
    await loadState();
    silentProbe();
  } catch (e) {
    CM.err = e.message;
    toast(e.message, true);
  } finally {
    CM.busy = null;
    if (!$('#commitOverlay').hidden) renderCommit();
  }
}

async function runSync(action) {
  if (CM.busy || !CM.detail) return;
  const before = CM.detail.files || [];
  const wasAll = CM.picked.size === before.length;   // 用户是全选状态吗

  CM.busy = action;
  CM.err = '';
  renderCommit();

  try {
    const res = await api(`/api/projects/${CM.id}/git`, { action }, API_SLOW);
    const next = res.detail.files || [];
    CM.detail = res.detail;
    // 拉取可能带来新文件：全选的继续保持全选，部分选择的按原样过滤
    CM.picked = wasAll
      ? new Set(next.map((f) => f.path))
      : new Set([...CM.picked].filter((p) => next.some((f) => f.path === p)));
    // 推/拉成功会改变 ahead/behind，得重新探测才会让卡片上的「待推送 N」归零；
    // 只 loadState() 读的是旧缓存，会出现「推完了还显示待推送」。
    await silentProbe();
  } catch (e) {
    CM.err = e.message;
    toast(e.message, true);
  } finally {
    CM.busy = null;
    renderCommit();
  }
}

/* ───────── 发布 Release ───────── */

const REL = {
  id: null,
  rec: null,
  state: null,
  files: [],                        // 用户额外挑的现成文件
  busy: false,
  picker: { path: '', data: null },
};

function relSize(n) {
  if (n === undefined || n === null || Number.isNaN(n)) return '';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 ** 3) return `${(n / 1024 / 1024).toFixed(1)} MB`;
  return `${(n / 1024 ** 3).toFixed(2)} GB`;
}

async function openRelease(p) {
  REL.id = p.id;
  REL.rec = p;
  REL.state = null;
  REL.files = [];
  REL.busy = false;
  REL.picker = { path: p.path || '', data: null };

  $('#relSub').textContent = p.path || '';
  $('#relTag').value = '';
  $('#relTitle').value = '';
  $('#relNotes').value = '';
  $('#relDraft').checked = true;
  $('#relPre').checked = false;
  $('#relAutoZip').checked = true;
  $('#relPicker').hidden = true;
  $('#relFiles').innerHTML = '';
  $('#relHistory').innerHTML = '';
  $('#relZipHint').textContent = '';
  $('#relInfo').textContent = '';
  $('#relNotice').innerHTML = '<div class="rel-notice">正在读取仓库信息…</div>';
  $('#relPublish').disabled = true;
  $('#relPublish').textContent = '发布';
  $('#relOverlay').hidden = false;

  try {
    const s = await api(`/api/projects/${p.id}/release`, { action: 'state' });
    REL.state = s;
    if (!$('#relTag').value) $('#relTag').value = s.suggest_tag || 'v1.0.0';
    renderRelease();
  } catch (e) {
    $('#relNotice').innerHTML = `<div class="rel-notice err">${icon('i-alert')}
      <div>${esc(e.message)}</div></div>`;
  }
}

function releaseNotices(s) {
  const out = [];
  if (!s.is_git) {
    out.push(['err', '这个目录不是 Git 仓库，发不了 Release']);
  } else if (!s.has_github) {
    out.push(['err', '还没有关联 GitHub 仓库。先在卡片上点铅笔填好地址，再回来发布']);
  } else if (!s.gh_ready) {
    out.push(['err', s.gh_error || '没检测到 gh 命令行工具，装一个才能发布：https://cli.github.com']);
  } else if (s.gh_error) {
    out.push(['err', s.gh_error]);
  } else if (s.ahead > 0) {
    // 这是最容易踩的坑：release 的 tag 打在**远端**提交上
    out.push(['err', `本地有 ${s.ahead} 个提交还没推送。发布前先推送，否则 tag 会打在远程的旧代码上`]);
  } else if (s.dirty) {
    out.push(['warn', '工作区有未提交的改动：源码包会包含这些改动，但仓库里的 tag 指向最后一次提交']);
  }
  if (s.behind > 0 && s.is_git) {
    out.push(['warn', `远程有 ${s.behind} 个新提交，建议先拉取再发布`]);
  }
  return out.map(([cls, txt]) => `<div class="rel-notice ${cls}">${icon('i-alert')}
    <div>${esc(txt)}</div></div>`).join('');
}

function renderRelease() {
  const s = REL.state;
  if (!s) return;

  $('#relNotice').innerHTML = releaseNotices(s);
  renderRelFiles();
  renderRelHistory(s);

  const blocked = !s.is_git || !s.has_github || !s.gh_ready || !!s.gh_error || s.ahead > 0;
  $('#relPublish').disabled = blocked || REL.busy;
  $('#relZipHint').textContent = $('#relAutoZip').checked
    ? '排除 .git 和 .gitignore 里的文件'
    : '';
}

/* GitHub 会把资产名里的非 ASCII 字符直接删掉（"预览.png" 会变成 default.png），
   所以上传前要换成 ASCII 名。这里跟后端的 safe_asset_name 保持同一套规则，
   好让用户在点发布之前就能看到实际会用哪个名字。 */
function safeAssetName(name, i = 1, fallback = '') {
  const s = String(name || '');
  const dot = s.lastIndexOf('.');
  let stem = dot > 0 ? s.slice(0, dot) : s;
  let ext = dot > 0 ? s.slice(dot) : '';
  ext = ext.replace(/[^A-Za-z0-9._-]+/g, '');
  stem = stem.replace(/[^A-Za-z0-9._-]+/g, '-')
    .replace(/^[-._]+/, '').replace(/[-._]+$/, '')
    .replace(/-{2,}/g, '-');
  if (!stem) {
    const hint = String(fallback || '').replace(/[^A-Za-z0-9._-]+/g, '-')
      .replace(/^[-._]+/, '').replace(/[-._]+$/, '').replace(/-{2,}/g, '-');
    stem = hint || `asset-${i}`;
  }
  return stem + ext;
}

/* 纯中文名的资产默认换成「仓库名-tag」，跟后端的 fallback 口径一致 */
function relNameHint() {
  const slug = (REL.state && REL.state.slug) || '';
  const repo = slug.split('/').pop() || '';
  const tag = ($('#relTag').value || '').trim() || 'release';
  return repo ? `${repo}-${tag}` : tag;
}

function renderRelFiles() {
  const box = $('#relFiles');
  if (!REL.files.length) {
    box.innerHTML = '';
    return;
  }
  let anyRenamed = false;
  const hint = relNameHint();
  const rows = REL.files.map((f, i) => {
    const auto = safeAssetName(f.name, i + 1, hint);
    const changed = auto !== f.name;
    const finalName = f.alias || auto;
    if (changed) anyRenamed = true;
    return `<div class="rel-file">
      ${icon('i-file')}
      <span class="nm" title="${esc(f.path)}"><span class="orig">${esc(f.name)}</span>${
        changed ? `<em>→</em><input class="rel-alias" data-alias="${i}" value="${
          esc(finalName)}" spellcheck="false" autocomplete="off"
          title="实际传到 GitHub 的名字，只能字母、数字、. _ -">` : ''}</span>
      <span class="sz">${relSize(f.size)}</span>
      <button class="rm" data-rm="${i}" title="移除">${icon('i-close')}</button>
    </div>`;
  });
  box.innerHTML = rows.join('') + (anyRenamed
    ? `<div class="rel-note">GitHub 不接受中文等非 ASCII 资产名，上面已换成 ASCII 名字；点名字可以改成你想要的（字母、数字、. _ -）</div>`
    : '');
}

function renderRelHistory(s) {
  const box = $('#relHistory');
  if (!s.releases || !s.releases.length) {
    box.innerHTML = '';
    return;
  }
  box.innerHTML = '<div class="hd">已有的 Release</div>' + s.releases.map((r) => {
    const cls = r.draft ? 'draft' : (r.pre ? 'pre' : 'pub');
    const label = r.draft ? '草稿' : (r.pre ? '预发布' : '已发布');
    // 草稿才给操作按钮：草稿是个没公开的壳子，需要单独「发布」或干脆删掉
    const acts = r.draft
      ? `<button class="rel-mini" data-rel="publish" data-tag="${esc(r.tag)}">发布</button>
         <button class="rel-mini danger" data-rel="delete" data-tag="${esc(r.tag)}">删除</button>`
      : '';
    return `<div class="rel-item">
      <span class="tg">${esc(r.tag)}</span>
      <span class="nm">${esc(r.name || '')}</span>
      <span class="stab ${cls}">${label}</span>
      <a href="${esc(r.url)}" target="_blank" rel="noreferrer">查看</a>
      ${acts}
    </div>`;
  }).join('');
}

/* 草稿转正式 / 删草稿 —— 不用再开 GitHub 网页 */
async function relEdit(tag, action) {
  if (REL.busy) return;
  const isPub = action === 'publish_draft';
  if (!isPub && !confirm(`删除草稿 ${tag}？删除后无法恢复。`)) return;

  REL.busy = true;
  try {
    const d = await api(`/api/projects/${REL.id}/release`, { action, tag });
    REL.state = d.state;
    $('#relNotice').innerHTML = `<div class="rel-notice info">${icon('i-check')}
      <div>${isPub
        ? `${esc(tag)} 已正式发布，tag 现在出现在仓库里了`
        : `草稿 ${esc(tag)} 已删除`}</div></div>`;
    renderRelHistory(REL.state);
    await loadState();
    silentProbe();
  } catch (e) {
    toast(e.message, true);
  } finally {
    REL.busy = false;
  }
}

/* 内置文件浏览器：直接列目录并勾选文件，不走系统对话框 */

async function relBrowse(path) {
  try {
    const d = await api('/api/browse', { path: path || '', files: true });
    REL.picker.data = d;
    REL.picker.path = d.path;
    renderRelPicker();
  } catch (e) {
    toast(e.message, true);
  }
}

function renderRelPicker() {
  const d = REL.picker.data;
  if (!d) return;
  $('#relPath').value = d.path || '';
  const picked = new Set(REL.files.map((f) => f.path.toLowerCase()));
  const rows = [];

  if (d.path && d.parent !== null) {
    rows.push(`<div class="rel-frow dir" data-up="${esc(d.parent)}">
      ${icon('i-up')}<span class="nm">返回上一级</span></div>`);
  }
  (d.dirs || []).forEach((x) => {
    rows.push(`<div class="rel-frow dir" data-dir="${esc(x.path)}">
      ${icon('i-folder')}<span class="nm">${esc(x.name)}</span></div>`);
  });
  (d.files || []).forEach((x) => {
    const on = picked.has(x.path.toLowerCase()) ? ' on' : '';
    rows.push(`<div class="rel-frow${on}" data-file="${esc(x.path)}"
      data-name="${esc(x.name)}" data-size="${x.size}">
      ${icon('i-file')}<span class="nm">${esc(x.name)}</span>
      <span class="sz">${relSize(x.size)}</span>
      <svg class="ico tick"><use href="#i-check"></use></svg></div>`);
  });

  $('#relFl').innerHTML = rows.join('')
    || `<div class="rel-fempty">这个目录是空的</div>`;
}

function toggleRelFile(path, name, size) {
  const i = REL.files.findIndex((f) => f.path.toLowerCase() === path.toLowerCase());
  if (i >= 0) REL.files.splice(i, 1);
  else REL.files.push({ path, name, size });
  renderRelFiles();
  renderRelPicker();
}

async function doPublish() {
  if (REL.busy || !REL.state) return;

  const tag = $('#relTag').value.trim();
  if (!tag) {
    $('#relTag').focus();
    return toast('先填个版本号', true);
  }
  const autoZip = $('#relAutoZip').checked;
  if (!autoZip && !REL.files.length) {
    return toast('没有可上传的资产：勾上自动打包，或添加几个文件', true);
  }

  REL.busy = true;
  const btn = $('#relPublish');
  btn.disabled = true;
  btn.textContent = '发布中…';
  $('#relInfo').textContent = autoZip ? '正在打包并上传，大文件要等一会儿…' : '正在上传…';

  try {
    const d = await api(`/api/projects/${REL.id}/release`, {
      action: 'publish',
      tag,
      title: $('#relTitle').value.trim(),
      notes: $('#relNotes').value,
      draft: $('#relDraft').checked,
      prerelease: $('#relPre').checked,
      auto_zip: autoZip,
      files: REL.files.map((f) => f.path),
      names: REL.files.map((f) => f.alias || ''),
    });

    REL.state = d.state;
    // 草稿发布后 GitHub 还没建 tag，得说清楚，不然去仓库里找不到会以为失败了
    const tail = d.state && d.state.releases.find((r) => r.tag === tag);
    const tip = (tail && tail.draft)
      ? '草稿已创建（别人暂时看不到）。在下面列表里点「发布」才会公开，tag 也才真正建到仓库里。'
      : '已发布，可以去 GitHub 看了。';
    $('#relNotice').innerHTML = `<div class="rel-notice info">${icon('i-check')}
      <div>${esc(tip)}${d.url ? ` <a href="${esc(d.url)}" target="_blank"
        rel="noreferrer" style="color:inherit;text-decoration:underline">打开页面</a>` : ''}</div></div>`;
    renderRelHistory(REL.state);
    REL.files = [];
    renderRelFiles();
    $('#relPicker').hidden = true;
    await loadState();
    silentProbe();
  } catch (e) {
    $('#relInfo').textContent = '';
    toast(e.message, true);
    // 失败后重拉一次状态：可能 gh 那边已经变了（比如 tag 已存在）
    try {
      REL.state = await api(`/api/projects/${REL.id}/release`, { action: 'state' });
      renderRelease();
    } catch { /* 拉不到就保持原样 */ }
  } finally {
    REL.busy = false;
    btn.textContent = '发布';
    if (REL.state) {
      const s = REL.state;
      const blocked = !s.is_git || !s.has_github || !s.gh_ready || !!s.gh_error || s.ahead > 0;
      btn.disabled = blocked;
    } else {
      btn.disabled = false;
    }
  }
}

/* ───────── 事件绑定 ───────── */

function bind() {
  // 侧栏筛选
  $('#nav').addEventListener('click', (e) => {
    const item = e.target.closest('[data-filter]');
    if (!item) return;
    setFilter(item.dataset.filter);
  });

  // 顶部统计条 = 快捷筛选，再点一次取消
  $('#stats').addEventListener('click', (e) => {
    const cell = e.target.closest('[data-filter]');
    if (!cell) return;
    const id = cell.dataset.filter;
    setFilter(S.filter === id && id !== 'all' ? 'all' : id);
  });

  // 标签
  $('#tagCloud').addEventListener('click', (e) => {
    const chip = e.target.closest('[data-tag]');
    if (!chip) return;
    S.tag = S.tag === chip.dataset.tag ? '' : chip.dataset.tag;
    render();
  });

  // 搜索
  $('#q').addEventListener('input', (e) => { S.q = e.target.value; renderCards(); });
  $('#sort').addEventListener('change', (e) => { S.sort = e.target.value; renderCards(); });

  // 卡片内所有操作（事件委托）
  $('#content').addEventListener('click', (e) => {
    if (e.target.closest('[data-act="push-all"]')) return pushAll();

    const scanTop = e.target.closest('[data-act="scan-top"]');
    if (scanTop) return openScan();

    if (e.target.closest('[data-act="find-url"]')) return openFind(S.q, true);

    if (e.target.closest('[data-act="clear-filter"]')) {
      S.q = '';
      $('#q').value = '';
      S.filter = 'all';
      S.tag = '';
      return render();
    }

    const btn = e.target.closest('[data-act]');
    if (!btn) {
      // 点卡片空白处也把键盘选中框挪过来，j/k 接着往下走才顺手
      const anyCard = e.target.closest('.card');
      if (anyCard && anyCard.dataset.id !== S.cursor) {
        S.cursor = anyCard.dataset.id;
        paintCursor();
      }
      return;
    }
    const act = btn.dataset.act;
    const card = btn.closest('.card');
    const p = card && S.projects.find((x) => x.id === card.dataset.id);
    if (!p) return;

    if (act === 'folder' || act === 'vscode') return doOpen(p.id, act);
    if (act === 'github') return p.github ? doOpen(p.id, 'github') : openForm(p);
    if (act === 'push-preview') return openPushPreview(p);
    if (act === 'commit') {
      // 有未提交的改动 → 进弹窗挑文件、写说明；
      // 只剩「待推送的提交」→ 先给预览，看清楚了再推。
      if (p.status && !p.status.dirty && (p.status.ahead || 0) > 0) return openPushPreview(p);
      return openCommit(p);
    }
    if (act === 'release') return openRelease(p);
    if (act === 'edit') return openForm(p);
    if (act === 'del') return removeProject(p);
    if (act === 'fav') return toggleFav(p);
    if (act === 'copy') return copyPath(p.path);
  });

  // 双击卡片 = 打开文件夹。
  // 整张卡是屏幕上最大的点击目标，鼠标停上去最自然的动作不该没反应；
  // 但要避开按钮和可点文字，否则双击「复制路径」会顺手把资源管理器也打开。
  $('#content').addEventListener('dblclick', (e) => {
    if (e.target.closest('[data-act], button, input, a, select')) return;
    const card = e.target.closest('.card');
    if (!card) return;
    const p = S.projects.find((x) => x.id === card.dataset.id);
    if (p) openCard(p);
  });

  // 顶栏
  $('#addBtn').addEventListener('click', () => openForm(null));
  $('#scanBtn').addEventListener('click', openScan);
  $('#findBtn').addEventListener('click', () => openFind());
  $('#refreshBtn').addEventListener('click', silentProbe);

  // 按链接反查弹窗
  $('#frGo').addEventListener('click', runFind);
  $('#frUrl').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); runFind(); }
  });
  $$('[data-close-find]').forEach((b) =>
    b.addEventListener('click', () => { $('#findOverlay').hidden = true; }));
  $('#frList').addEventListener('click', (e) => {
    const b = e.target.closest('[data-fr]');
    if (!b) return;
    const act = b.dataset.fr;
    if (act === 'goto') return gotoCard(b.dataset.id);
    if (act === 'folder') {
      $('#findOverlay').hidden = true;
      return doOpen(b.dataset.id, 'folder');
    }
    if (act === 'deep') {
      $('#frDeep').checked = true;
      return runFind();
    }
    if (act === 'add') {
      $('#findOverlay').hidden = true;
      return openForm(null);
    }
    if (act === 'reg') {
      $('#findOverlay').hidden = true;
      const path = b.dataset.path;
      const d = FR.data || {};
      openForm({
        path,
        name: path.split(/[\\/]/).filter(Boolean).pop() || '',
        github: d.host ? `https://${d.host}/${d.owner}/${d.repo}` : '',
      });
    }
  });

  // 表单
  $('#projForm').addEventListener('submit', submitForm);

  // 表单：选目录
  $('#pickBtn').addEventListener('click', () => {
    openDirPicker($('#fPath').value.trim(), (path, info) => {
      $('#fPath').value = path;
      if (!$('#fName').value) {
        $('#fName').value = path.split(/[\\/]/).filter(Boolean).pop() || '';
      }
      if (!$('#fGithub').value && info.self_github) $('#fGithub').value = info.self_github;
      if (!$('#fLang').value && info.self_language) $('#fLang').value = info.self_language;
    });
  });

  // 扫描弹窗：选根目录
  $('#sPick').addEventListener('click', () => {
    openDirPicker($('#sRoot').value.trim(), (path) => { $('#sRoot').value = path; });
  });

  // 目录选择器内部
  $('#dirList').addEventListener('click', (e) => {
    const row = e.target.closest('[data-enter]');
    if (row) browseTo(row.dataset.enter);
  });
  $('#pickShort').addEventListener('click', (e) => {
    const b = e.target.closest('[data-jump]');
    if (b) browseTo(b.dataset.jump);
  });
  $('#pickUp').addEventListener('click', () => {
    if (PICK.data && PICK.data.parent !== null) browseTo(PICK.data.parent);
  });
  $('#pickPath').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      browseTo(e.target.value.trim());
    }
  });
  $('#pickConfirm').addEventListener('click', () => {
    if (!PICK.data || !PICK.data.path) return;
    const { path } = PICK.data;
    const info = PICK.data;
    $('#pickerOverlay').hidden = true;
    if (PICK.onPick) PICK.onPick(path, info);
  });
  $$('[data-close-picker]').forEach((b) =>
    b.addEventListener('click', () => { $('#pickerOverlay').hidden = true; }));

  // ── 批量修路径 ──
  $('#repairOpen').addEventListener('click', openRepair);
  $$('[data-close-repair]').forEach((b) =>
    b.addEventListener('click', () => { $('#repairOverlay').hidden = true; }));

  // 两个输入框改动都重算方案，但打字时别每敲一下就请求一次
  const rpReplan = () => {
    clearTimeout(rpTimer);
    rpTimer = setTimeout(() => rpPlan(), 380);
  };
  $('#rpOld').addEventListener('input', rpReplan);
  $('#rpNew').addEventListener('input', rpReplan);

  $('#rpPick').addEventListener('click', () => {
    openDirPicker($('#rpNew').value.trim() || $('#rpOld').value.trim(), (path) => {
      $('#rpNew').value = path;
      rpPlan({ newRoot: path });
    });
  });

  // 列表是动态渲染的，用事件委托；禁用的 checkbox 不会触发 change
  $('#rpList').addEventListener('change', (e) => {
    const cb = e.target.closest('input[data-rp]');
    if (!cb) return;
    if (cb.checked) RP.picked.add(cb.dataset.rp);
    else RP.picked.delete(cb.dataset.rp);
    renderRepair();
  });

  $('#rpApply').addEventListener('click', repairApply);
  $('#rootHints').addEventListener('click', (e) => {
    const b = e.target.closest('[data-root]');
    if (b) $('#sRoot').value = b.dataset.root;
  });
  $('#scanRun').addEventListener('click', runScan);
  $('#scanImport').addEventListener('click', importScan);
  $('#scanResult').addEventListener('change', updateImportLabel);
  $('#sRoot').addEventListener('keydown', (e) => { if (e.key === 'Enter') runScan(); });

  // 弹窗关闭
  $$('[data-close]').forEach((b) => b.addEventListener('click', () => { $('#formOverlay').hidden = true; }));
  $$('[data-close-scan]').forEach((b) => b.addEventListener('click', () => { $('#scanOverlay').hidden = true; }));
  $$('[data-close-commit]').forEach((b) => b.addEventListener('click', () => { $('#commitOverlay').hidden = true; }));
  $$('[data-close-push]').forEach((b) => b.addEventListener('click', () => { $('#pushOverlay').hidden = true; }));
  $('#pushConfirm').addEventListener('click', confirmPush);
  // 点遮罩关弹窗：必须「在遮罩上按下、又在遮罩上松开」才算。
  // 以前用 click 判断，会被拖选坑到：在输入框里按住拖出弹窗，松开时落在遮罩上，
  // 浏览器把 click 派给二者的最近共同祖先（就是遮罩），e.target 正好等于遮罩，
  // 于是「鼠标滑出选区」就把窗口关了。改成按下/松开成对判定，拖选再也不误触。
  $$('.overlay').forEach((ov) => {
    let downOnBackdrop = false;
    ov.addEventListener('pointerdown', (e) => { downOnBackdrop = (e.target === ov); });
    ov.addEventListener('pointerup', (e) => {
      if (downOnBackdrop && e.target === ov) ov.hidden = true;
      downOnBackdrop = false;
    });
  });

  // 提交面板：勾选文件
  $('#cmFiles').addEventListener('change', (e) => {
    const cb = e.target.closest('input[data-file]');
    if (!cb) return;
    if (cb.checked) CM.picked.add(cb.dataset.file);
    else CM.picked.delete(cb.dataset.file);
    renderCommit();
  });
  // 点眼睛图标展开 / 收起这个文件的 diff（列表是重绘的，用委托）
  $('#cmFiles').addEventListener('click', (e) => {
    const eye = e.target.closest('[data-diff]');
    if (!eye) return;
    e.preventDefault();
    toggleDiff(eye.dataset.diff);
  });
  $('#cmFilesHead').addEventListener('change', (e) => {
    if (e.target.id !== 'cmAll') return;
    const files = CM.detail?.files || [];
    CM.picked = e.target.checked ? new Set(files.map((f) => f.path)) : new Set();
    renderCommit();
  });
  // 拉取 / 推送按钮是动态渲染的，用委托
  $('#cmSync').addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b || b.disabled) return;
    if (b.id === 'cmPull') return runSync('pull');
    if (b.id === 'cmPush') return runSync('push');
  });
  // 点最近提交 = 把那条信息填进输入框
  $('#cmRecent').addEventListener('click', (e) => {
    const b = e.target.closest('[data-msg]');
    if (!b) return;
    $('#cmMsg').value = b.dataset.msg;
    $('#cmMsg').focus();
  });
  $('#cmCommit').addEventListener('click', () => runCommit(false));
  $('#cmCommitPush').addEventListener('click', () => runCommit(true));
  $('#cmMsg').addEventListener('keydown', (e) => {
    // Ctrl/Cmd + Enter 一路提交并推送，写代码的人习惯这个手感
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      runCommit(true);
    }
  });

  // ── 发布 Release ──
  $$('[data-close-release]').forEach((b) =>
    b.addEventListener('click', () => { $('#relOverlay').hidden = true; }));

  $('#relAddFile').addEventListener('click', () => {
    const box = $('#relPicker');
    if (!box.hidden) {          // 再点一次收起来
      box.hidden = true;
      return;
    }
    box.hidden = false;
    relBrowse(REL.picker.path || REL.rec?.path || '');
  });
  $('#relPickDone').addEventListener('click', () => { $('#relPicker').hidden = true; });
  $('#relUp').addEventListener('click', () => {
    const d = REL.picker.data;
    if (!d) return;
    relBrowse(d.parent === null ? '' : d.parent);
  });
  $('#relPath').addEventListener('keydown', (e) => {
    if (e.key !== 'Enter') return;
    e.preventDefault();
    relBrowse(e.target.value.trim());
  });
  $('#relFl').addEventListener('click', (e) => {
    const up = e.target.closest('[data-up]');
    if (up) return relBrowse(up.dataset.up);
    const dir = e.target.closest('[data-dir]');
    if (dir) return relBrowse(dir.dataset.dir);
    const f = e.target.closest('[data-file]');
    if (f) return toggleRelFile(f.dataset.file, f.dataset.name, Number(f.dataset.size) || 0);
  });
  $('#relFiles').addEventListener('click', (e) => {
    const rm = e.target.closest('[data-rm]');
    if (!rm) return;
    REL.files.splice(Number(rm.dataset.rm), 1);
    renderRelFiles();
    if (!$('#relPicker').hidden) renderRelPicker();   // 勾选状态跟着变
  });
  // 被改写过的资产名可以手改：输入时随手记下，失焦时清洗成合法 ASCII
  $('#relFiles').addEventListener('input', (e) => {
    const inp = e.target.closest('.rel-alias');
    if (!inp) return;
    const i = Number(inp.dataset.alias);
    const f = REL.files[i];
    if (!f) return;
    const auto = safeAssetName(f.name, i + 1, relNameHint());
    const v = inp.value.trim();
    f.alias = (!v || v === auto) ? '' : v;
  });
  $('#relFiles').addEventListener('change', (e) => {
    const inp = e.target.closest('.rel-alias');
    if (!inp) return;
    const i = Number(inp.dataset.alias);
    const f = REL.files[i];
    if (!f) return;
    const hint = relNameHint();
    const auto = safeAssetName(f.name, i + 1, hint);
    const clean = safeAssetName(inp.value.trim() || auto, i + 1, hint);
    f.alias = (clean === auto) ? '' : clean;
    inp.value = clean;
  });
  // tag 改了，纯中文名的默认资产名也跟着变（仓库名-tag）
  $('#relTag').addEventListener('input', () => {
    if (!$('#relOverlay').hidden && REL.files.length) renderRelFiles();
  });
  // 已有 release 里的草稿操作（发布 / 删除），列表是动态渲染的所以用委托
  $('#relHistory').addEventListener('click', (e) => {
    const b = e.target.closest('[data-rel]');
    if (!b || b.disabled) return;
    const tag = b.dataset.tag;
    if (b.dataset.rel === 'publish') return relEdit(tag, 'publish_draft');
    if (b.dataset.rel === 'delete') return relEdit(tag, 'delete_draft');
  });
  $('#relAutoZip').addEventListener('change', () => {
    $('#relZipHint').textContent = $('#relAutoZip').checked
      ? '排除 .git 和 .gitignore 里的文件' : '';
  });
  $('#relPublish').addEventListener('click', doPublish);

  // 快捷键
  document.addEventListener('keydown', (e) => {
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName);
    if (e.key === 'Escape') {
      $('#formOverlay').hidden = true;
      $('#scanOverlay').hidden = true;
      $('#pickerOverlay').hidden = true;
      $('#commitOverlay').hidden = true;
      $('#pushOverlay').hidden = true;
      $('#relOverlay').hidden = true;
      $('#repairOverlay').hidden = true;
      $('#findOverlay').hidden = true;
      $('#dataOverlay').hidden = true;
    }
    if (typing) return;
    if (e.key === '/') { e.preventDefault(); $('#q').focus(); }
    if (e.key === 'n' || e.key === 'N') { e.preventDefault(); openForm(null); }
    if (e.key === 'r' || e.key === 'R') { e.preventDefault(); silentProbe(); }

    // 键盘走列表：j/k 上下，Enter 打开，C 提交
    if (e.key === 'j' || e.key === 'J') { e.preventDefault(); return moveCursor(1); }
    if (e.key === 'k' || e.key === 'K') { e.preventDefault(); return moveCursor(-1); }
    if (e.key === 'Enter') {
      // 焦点在按钮上时 Enter 是「按这个按钮」，别抢它的活
      if (document.activeElement?.tagName === 'BUTTON') return;
      const p = cursorProject();
      if (p) { e.preventDefault(); openCard(p); }
      return;
    }
    if (e.key === 'c' || e.key === 'C') {
      const p = cursorProject();
      if (p) { e.preventDefault(); openCommit(p); }
    }
  });

  // 环境提示条：内容是动态渲染的，用委托
  $('#envBar').addEventListener('click', (e) => {
    if (e.target.closest('#envClose')) {
      $('#envBar').hidden = true;
      return;
    }
    const cp = e.target.closest('[data-copy]');
    if (!cp) return;
    navigator.clipboard.writeText(cp.dataset.copy)
      .then(() => toast('已复制，到终端里粘一下'))
      .catch(() => toast('复制失败，手动输入这条命令', true));
  });

  // 数据与备份
  $('#dataBtn').addEventListener('click', openData);
  $('#dataExport').addEventListener('click', exportList);
  $('#dataImport').addEventListener('click', () => $('#dataFile').click());
  $('#dataFile').addEventListener('change', (e) => {
    const f = e.target.files && e.target.files[0];
    e.target.value = '';            // 清空，同一个文件才能连着导入第二次
    if (f) importList(f);
  });
  $('#dataOpenDir').addEventListener('click', () => {
    api('/api/open-folder', { which: 'backups' }).catch((e) => toast(e.message, true));
  });
  $('#bkList').addEventListener('click', (e) => {
    const b = e.target.closest('[data-bk]');
    if (b) restoreBackup(b.dataset.bk);
  });
  $$('[data-close-data]').forEach((b) =>
    b.addEventListener('click', () => { $('#dataOverlay').hidden = true; }));

  // 运行日志
  $('#logBtn').addEventListener('click', openLog);
  $('#logRefresh').addEventListener('click', loadLog);
  $('#logCopy').addEventListener('click', () => {
    const p = $('#logPath').textContent.split('（')[0].trim();
    if (p) copyPath(p);
  });
  $$('[data-close-log]').forEach((b) =>
    b.addEventListener('click', () => { $('#logOverlay').hidden = true; }));

  // 主题
  $('#themeBtn').addEventListener('click', () => {
    const cur = document.documentElement.dataset.theme;
    const next = cur === 'dark' ? 'light' : 'dark';
    applyTheme(next);
    localStorage.setItem('ph-theme', next);
  });
}

function applyTheme(mode) {
  document.documentElement.dataset.theme = mode;
  $('#themeTxt').textContent = mode === 'dark' ? '切换到浅色' : '切换到深色';
  $('#themeBtn').querySelector('use').setAttribute('href', mode === 'dark' ? '#i-sun' : '#i-moon');
}

/* ───────── 环境自检 ─────────
   换台新机器，git / gh / gh 登录状态都得自己装、自己登。
   缺了不会报错，只会静默失灵（卡片没分支、点了发布没反应），
   所以缺什么就在顶上直说，并给出该做的下一步。 */

function envItems(e) {
  const out = [];
  if (!e.git || !e.git.ok) {
    out.push({
      txt: '没检测到 git —— 读分支、提交、推送全都要它',
      link: { href: 'https://git-scm.com/download/win', label: '下载 Git' },
    });
  }
  if (!e.gh || !e.gh.ok) {
    out.push({
      txt: '没检测到 GitHub CLI（gh）—— 发布 Release 和推送时的凭据都靠它',
      link: { href: 'https://cli.github.com', label: '下载 gh' },
    });
  } else if (!e.gh.authed) {
    out.push({
      txt: 'gh 装了，但还没登录 GitHub —— 在终端跑一次下面这条，之后本机就一直有效',
      cmd: 'gh auth login',
    });
  }
  return out;
}

async function checkEnv() {
  const bar = $('#envBar');
  if (!bar) return;
  let e;
  try {
    e = await api('/api/env');
  } catch {
    return;                     // 自检失败不该干扰正常使用
  }
  const items = envItems(e);
  if (!items.length) {
    bar.hidden = true;
    return;
  }
  bar.innerHTML = `<div class="env-in">${items.map((it) => `
    <div class="env-row">
      ${icon('i-alert')}
      <span class="env-txt">${esc(it.txt)}</span>
      ${it.cmd ? `<code class="env-cmd">${esc(it.cmd)}</code>
        <button class="env-copy" data-copy="${esc(it.cmd)}">复制</button>` : ''}
      ${it.link ? `<a class="env-link" href="${esc(it.link.href)}"
        target="_blank" rel="noreferrer">${esc(it.link.label)}</a>` : ''}
    </div>`).join('')}
    <button class="env-x" id="envClose" title="这次先不看了">${icon('i-close')}</button>
  </div>`;
  bar.hidden = false;
}

/* ───────── 运行日志 ─────────
   data/app.log 的查看器。不是给日常看的，是出问题时把现场贴出来的地方。 */

async function openLog() {
  $('#logOverlay').hidden = false;
  await loadLog();
}

async function loadLog() {
  const body = $('#logBody');
  body.textContent = '读取中…';
  try {
    const d = await api('/api/log?lines=400');
    if (!d.exists) {
      $('#logPath').textContent = d.path || '';
      body.textContent = '还没有日志文件 —— 服务刚起来，或者一直没什么可记的。';
      return;
    }
    $('#logPath').textContent = `${d.path}（${relSize(d.size)}）`;
    body.textContent = (d.lines || []).join('\n') || '（空）';
    body.scrollTop = body.scrollHeight;      // 默认停在最新的那条
  } catch (e) {
    body.textContent = '读不到日志：' + e.message;
  }
}

/* ───────── 数据与备份 ───────── */

async function openData() {
  $('#dataOverlay').hidden = false;
  await loadBackups();
}

async function loadBackups() {
  const box = $('#bkList');
  box.innerHTML = '<div class="data-hint">读取中…</div>';
  try {
    const d = await api('/api/backups');
    renderBackups(d.items || []);
  } catch (e) {
    box.innerHTML = `<div class="data-hint">读不到备份列表：${esc(e.message)}</div>`;
  }
}

function renderBackups(items) {
  const box = $('#bkList');
  if (!items.length) {
    box.innerHTML = '<div class="data-hint">还没有备份 —— 改一次清单（新增/编辑/删除项目）就会自动留一份。</div>';
    return;
  }
  box.innerHTML = items.map((it) => `
    <div class="bk-item">
      <div class="bk-main">
        <div class="bk-time">${esc(it.at)}</div>
        <div class="bk-meta">${
          it.projects < 0 ? '文件读不出来（本身就是个信号）' : `${it.projects} 个项目`
        } · ${relSize(it.size)}</div>
      </div>
      <button class="btn sm" data-bk="${esc(it.name)}">恢复</button>
    </div>`).join('');
}

/** 导出成文件下载。不做「另存为」对话框 —— 浏览器默认的下载目录就够用了。 */
async function exportList() {
  try {
    const d = await api('/api/export');
    const blob = new Blob([JSON.stringify(d, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `项目管家清单-${nowIso().slice(0, 10)}.json`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 2000);
    toast(`已导出 ${d.projects.length} 个项目`);
  } catch (e) {
    toast(e.message, true);
  }
}

async function importList(file) {
  try {
    const text = await file.text();
    let data;
    try {
      data = JSON.parse(text);
    } catch {
      throw new Error('这个文件不是有效的 JSON');
    }
    const d = await api('/api/import', data);
    toast(d.msg || '导入完成');
    await loadState();
    silentProbe();
    loadBackups();
  } catch (e) {
    toast(e.message, true);
  }
}

async function restoreBackup(name) {
  if (!confirm(`用这份备份覆盖现在的清单？\n\n${name}\n\n当前这版会先自动存一份，恢复错了还能再回来。`)) return;
  try {
    const d = await api('/api/restore', { name });
    toast(d.msg || '已恢复');
    $('#dataOverlay').hidden = true;
    await loadState();
    silentProbe();
    loadVisibility(true);
  } catch (e) {
    toast(e.message, true);
  }
}

/* ───────── 启动 ───────── */

function initTheme() {
  const saved = localStorage.getItem('ph-theme');
  // 没存过就跟随系统（注意：浏览器若被固定成浅色，prefers-color-scheme 会一直报 light）
  const sys = window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  // 支持 ?theme=dark 直接指定，方便对比和截图
  const forced = new URLSearchParams(location.search).get('theme');
  applyTheme(forced === 'dark' || forced === 'light' ? forced : (saved || sys));
}

// 页面可能一开就是好几天：后台的静态文件早换过几轮了，而这一页还在跑老 JS。
// 表现特别迷惑 —— 「明明改了却还是老样子」，甚至弹出一句代码里早就删掉的提示。
// 每 60 秒对一次版本号，对不上就提醒刷新；只提示，不自动刷，免得打断正在写的东西。
let WEB_VER = '';
async function checkStale() {
  let v = '';
  try {
    const res = await fetch('/api/ping', { cache: 'no-store' });
    const j = await res.json();
    v = (j && j.data && j.data.web_version) || '';
  } catch {
    return;                    // 服务正好在重启，这种时候不值得再吓用户一跳
  }
  if (!v) return;
  if (!WEB_VER) { WEB_VER = v; return; }   // 第一次只记下基准
  if (v !== WEB_VER) $('#staleBar').hidden = false;
}

/* ───────── 服务还活着吗 ─────────
   后端进程被杀掉时（关掉那个黑窗口、或者它自己挂了），这一页还在，
   但所有请求都石沉大海 —— 最坑的表现就是按钮永远停在「导入中…」，
   让人以为是「慢」，其实是根本没人接。所以每 10 秒敲一次门。 */
let SVC_DOWN = false;

async function svcCheck() {
  let alive = false;
  try {
    const ctl = new AbortController();
    const t = setTimeout(() => ctl.abort(), 4000);
    const res = await fetch('/api/ping', { cache: 'no-store', signal: ctl.signal });
    clearTimeout(t);
    alive = res.ok;
  } catch {
    alive = false;
  }
  const bar = $('#svcBar');
  if (alive) {
    if (SVC_DOWN) {                 // 刚恢复：把提示收起来，顺手补一次数据
      SVC_DOWN = false;
      if (bar) bar.hidden = true;
      loadState().then(() => silentProbe()).catch(() => {});
    }
    return;
  }
  SVC_DOWN = true;
  if (bar) bar.hidden = false;
}

// 请求刚失败时立刻复核一次，别等下一个 10 秒周期
function svcCheckSoon() { setTimeout(svcCheck, 250); }

async function boot() {
  initTheme();
  bind();
  checkEnv();                 // 不 await：环境自检慢一点也不该拖住首屏
  $('#staleReload')?.addEventListener('click', () => location.reload());
  $('#svcRetry')?.addEventListener('click', svcCheck);
  checkStale();               // 记下打开时那一版
  setInterval(checkStale, 60000);
  setInterval(svcCheck, 10000);
  // 支持 ?filter=dirty 直达某个筛选（跟 ?theme= 一样，方便收藏和截图）
  const want = new URLSearchParams(location.search).get('filter');
  if (want && NAVS.some((n) => n.id === want)) S.filter = want;
  try {
    await loadState();
    // 首屏先出卡片，状态在后台补 —— 这样即使有几十个仓库也不会白屏等
    if (S.projects.some((p) => !p.status)) silentProbe();
    loadVisibility();            // 公开/私有要联网问，晚一点到也无所谓
  } catch (e) {
    $('#content').innerHTML = `<div class="empty">
      <div class="empty-ico">${icon('i-close')}</div>
      <h3>连不上本地服务</h3>
      <p>${esc(e.message)}</p></div>`;
    svcCheckSoon();            // 首屏就没连上，立刻亮提示条说明原因
  }
}

boot();
