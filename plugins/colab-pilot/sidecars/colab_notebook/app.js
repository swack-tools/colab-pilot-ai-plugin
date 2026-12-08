/*
 * Colab Notebook Sidecar Frontend.
 *
 * Polls /api/state (scoped by conversationId + workspaceUris, or explicit
 * session picker), renders nbformat cells & rich Jupyter outputs, and runs
 * interactive code cells directly on the remote IPython kernel.
 */
(() => {
  const POLL_ACTIVE_MS = 1500;
  const POLL_RUNNING_MS = 500;
  const POLL_EMPTY_MS = 3000;
  const POLL_HIDDEN_MS = 60000;
  const COLLAPSE_LINE_LIMIT = 30;
  const $ = (id) => document.getElementById(id);

  const params = new URLSearchParams(location.search);
  const currentConv = () => window.sidecar?.conversationId || params.get('conversationId') || '';

  const state = {
    workspaceUris: [],
    selectedSession: params.get('session') || '',
    remoteNotebook: '',
    showInternal: false,
    follow: true,
    tab: 'notebook',
    composerMode: 'code',
    etag: '',
    snap: null,
    lastCellsSig: '',
    expandedCells: new Set(),
    editingCellId: null,
    editingDraft: '',
    filesPath: 'content',
    filesData: null,
    filesError: '',
    pollTimer: null,
    pollInFlight: false,
    toastTimer: null,
  };

  // ---------- Theme Sync ----------
  function syncScheme() {
    const probe = document.createElement('span');
    probe.style.cssText = 'position:absolute;visibility:hidden;color:var(--background, #f7f7f8)';
    document.documentElement.appendChild(probe);
    const c = getComputedStyle(probe).color;
    probe.remove();
    const nums = (c.match(/[\d.]+/g) || []).map(Number);
    if (nums.length < 3) return;
    const scale = c.startsWith('color(') ? 1 : 255;
    const [r, g, b] = nums.slice(0, 3).map((v) => v / scale);
    const lum = 0.2126 * r + 0.7152 * g + 0.0722 * b;
    const theme = lum < 0.5 ? 'dark' : 'light';
    if (document.documentElement.dataset.theme !== theme) {
      document.documentElement.dataset.theme = theme;
    }
  }
  syncScheme();
  new MutationObserver(syncScheme).observe(document.documentElement, {
    attributes: true,
    attributeFilter: ['style'],
  });

  // ---------- Network Helpers ----------
  async function apiFetch(path, options = {}) {
    const f = window.sidecar?.fetch ? window.sidecar.fetch.bind(window.sidecar) : fetch;
    const res = await f(path, options);
    if (!res.ok) {
      let msg = `${path}: ${res.status}`;
      try {
        const body = await res.json();
        if (body?.error) msg = body.error;
      } catch {
        // ignore
      }
      throw new Error(msg);
    }
    return res;
  }

  async function getJson(path) {
    const res = await apiFetch(path, { method: 'GET' });
    return res.json();
  }

  async function postJson(path, body) {
    const res = await apiFetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    });
    return res.json();
  }

  function showToast(msg) {
    const el = $('toast');
    if (!el) return;
    el.textContent = msg;
    el.classList.remove('hidden');
    if (state.toastTimer) clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => el.classList.add('hidden'), 2800);
  }

  // ---------- Escaping & Formatting ----------
  const esc = (s) =>
    String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  function fmtBytes(n) {
    if (n == null || !Number.isFinite(Number(n))) return '';
    const v = Number(n);
    if (v < 1024) return `${v} B`;
    if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB`;
    if (v < 1024 ** 3) return `${(v / (1024 * 1024)).toFixed(1)} MB`;
    return `${(v / 1024 ** 3).toFixed(2)} GB`;
  }

  const PY_KW = new Set([
    'False', 'None', 'True', 'and', 'as', 'assert', 'async', 'await', 'break', 'class',
    'continue', 'def', 'del', 'elif', 'else', 'except', 'finally', 'for', 'from', 'global',
    'if', 'import', 'in', 'is', 'lambda', 'nonlocal', 'not', 'or', 'pass', 'raise', 'return',
    'try', 'while', 'with', 'yield',
  ]);

  function highlightLine(line) {
    // Tokenize single line into comments, strings, numbers, identifiers, and other text
    let out = '';
    let i = 0;
    const n = line.length;
    while (i < n) {
      const ch = line[i];
      if (ch === '#') {
        out += `<span class="syn-com">${esc(line.slice(i))}</span>`;
        break;
      }
      if (ch === "'" || ch === '"') {
        const q = ch;
        let j = i + 1;
        while (j < n) {
          if (line[j] === '\\') {
            j += 2;
            continue;
          }
          if (line[j] === q) {
            j += 1;
            break;
          }
          j += 1;
        }
        out += `<span class="syn-str">${esc(line.slice(i, j))}</span>`;
        i = j;
        continue;
      }
      if (/[0-9]/.test(ch) && (i === 0 || !/[A-Za-z0-9_]/.test(line[i - 1]))) {
        let j = i + 1;
        while (j < n && /[0-9._eExXbBoOa-fA-F]/.test(line[j])) j += 1;
        out += `<span class="syn-num">${esc(line.slice(i, j))}</span>`;
        i = j;
        continue;
      }
      if (/[A-Za-z_]/.test(ch)) {
        let j = i + 1;
        while (j < n && /[A-Za-z0-9_]/.test(line[j])) j += 1;
        const word = line.slice(i, j);
        if (PY_KW.has(word)) {
          out += `<span class="syn-kw">${esc(word)}</span>`;
        } else if (line[j] === '(') {
          out += `<span class="syn-fn">${esc(word)}</span>`;
        } else {
          out += esc(word);
        }
        i = j;
        continue;
      }
      out += esc(ch);
      i += 1;
    }
    return out;
  }

  function highlightCode(src) {
    return String(src ?? '')
      .split('\n')
      .map(highlightLine)
      .join('\n');
  }

  function renderAnsi(text) {
    const str = String(text ?? '');
    const re = /\x1b\[([0-9;]*)m/g;
    let out = '';
    let last = 0;
    let openSpan = false;
    let match;
    while ((match = re.exec(str)) !== null) {
      if (match.index > last) out += esc(str.slice(last, match.index));
      if (openSpan) {
        out += '</span>';
        openSpan = false;
      }
      const codes = match[1].split(';').map((x) => parseInt(x, 10)).filter(Number.isFinite);
      const cls = [];
      for (const c of codes) {
        if (c === 1) cls.push('ansi-bold');
        else if ((c >= 31 && c <= 37) || (c >= 90 && c <= 97)) cls.push(`ansi-${c}`);
      }
      if (cls.length && !codes.includes(0)) {
        out += `<span class="${cls.join(' ')}">`;
        openSpan = true;
      }
      last = re.lastIndex;
    }
    if (last < str.length) out += esc(str.slice(last));
    if (openSpan) out += '</span>';
    return out;
  }

  function renderInlineMd(txt) {
    let s = esc(txt);
    s = s.replace(/`([^`\n]+)`/g, '<code>$1</code>');
    s = s.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
    s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>');
    s = s.replace(/\[([^\]]+)\]\((https:\/\/[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
    return s;
  }

  function renderMarkdown(md) {
    const lines = String(md ?? '').split('\n');
    const out = [];
    let inFence = false;
    let fenceBuf = [];
    let inList = false;

    const closeList = () => {
      if (inList) {
        out.push('</ul>');
        inList = false;
      }
    };

    for (const raw of lines) {
      if (raw.trimStart().startsWith('```')) {
        closeList();
        if (inFence) {
          out.push(`<pre><code>${esc(fenceBuf.join('\n'))}</code></pre>`);
          fenceBuf = [];
          inFence = false;
        } else {
          inFence = true;
        }
        continue;
      }
      if (inFence) {
        fenceBuf.push(raw);
        continue;
      }
      const trimmed = raw.trim();
      if (!trimmed) {
        closeList();
        continue;
      }
      const h = /^(#{1,3})\s+(.*)$/.exec(trimmed);
      if (h) {
        closeList();
        const lvl = h[1].length;
        out.push(`<h${lvl}>${renderInlineMd(h[2])}</h${lvl}>`);
        continue;
      }
      const li = /^[-*]\s+(.*)$/.exec(trimmed);
      if (li) {
        if (!inList) {
          out.push('<ul>');
          inList = true;
        }
        out.push(`<li>${renderInlineMd(li[1])}</li>`);
        continue;
      }
      closeList();
      out.push(`<p>${renderInlineMd(trimmed)}</p>`);
    }
    closeList();
    if (inFence && fenceBuf.length) {
      out.push(`<pre><code>${esc(fenceBuf.join('\n'))}</code></pre>`);
    }
    return out.join('');
  }

  const ALLOWED_HTML_TAGS = new Set([
    'TABLE', 'THEAD', 'TBODY', 'TFOOT', 'TR', 'TH', 'TD', 'CAPTION',
    'DIV', 'SPAN', 'P', 'B', 'STRONG', 'I', 'EM', 'CODE', 'PRE', 'BR',
    'UL', 'OL', 'LI', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'A', 'HR',
  ]);

  function sanitizeHtmlOutput(rawHtml) {
    const tpl = document.createElement('template');
    tpl.innerHTML = String(rawHtml ?? '');

    const cleanNode = (node) => {
      if (node.nodeType === Node.TEXT_NODE) return document.createTextNode(node.textContent || '');
      if (node.nodeType !== Node.ELEMENT_NODE) return null;
      const tag = node.tagName.toUpperCase();
      if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'IFRAME' || tag === 'OBJECT' || tag === 'EMBED') {
        return null;
      }
      if (!ALLOWED_HTML_TAGS.has(tag)) {
        const frag = document.createDocumentFragment();
        for (const child of node.childNodes) {
          const cleaned = cleanNode(child);
          if (cleaned) frag.appendChild(cleaned);
        }
        return frag;
      }
      const el = document.createElement(tag.toLowerCase());
      if (tag === 'A') {
        const href = node.getAttribute('href') || '';
        if (/^https:\/\//i.test(href)) {
          el.setAttribute('href', href);
          el.setAttribute('target', '_blank');
          el.setAttribute('rel', 'noopener noreferrer');
        }
      }
      if (tag === 'TH' || tag === 'TD') {
        for (const attr of ['colspan', 'rowspan']) {
          const v = parseInt(node.getAttribute(attr) || '', 10);
          if (Number.isInteger(v) && v > 0 && v <= 50) el.setAttribute(attr, String(v));
        }
      }
      for (const child of node.childNodes) {
        const cleaned = cleanNode(child);
        if (cleaned) el.appendChild(cleaned);
      }
      return el;
    };

    const holder = document.createElement('div');
    holder.className = 'out-html';
    for (const child of tpl.content.childNodes) {
      const cleaned = cleanNode(child);
      if (cleaned) holder.appendChild(cleaned);
    }
    return holder.outerHTML;
  }

  function renderOutputsHtml(outputs, cellId) {
    if (!Array.isArray(outputs) || !outputs.length) return '';
    const parts = [];
    for (const out of outputs) {
      if (!out || typeof out !== 'object') continue;
      if (out.output_type === 'stream') {
        const cls = out.name === 'stderr' ? 'out-stream stderr' : 'out-stream';
        parts.push(`<pre class="${cls}">${renderAnsi(out.text || '')}</pre>`);
      } else if (out.output_type === 'error') {
        const tb = Array.isArray(out.traceback) && out.traceback.length
          ? out.traceback.join('\n')
          : `${out.ename || 'Error'}: ${out.evalue || ''}`;
        parts.push(
          `<div class="out-err">` +
            `<div class="out-err-head">` +
              `<span>${esc(out.ename || 'Error')}: ${esc(out.evalue || '')}</span>` +
              `<button type="button" class="ghost-btn sm" data-action="debug-cell" data-cell="${esc(cellId)}">Debug in Chat</button>` +
            `</div>` +
            `<pre>${renderAnsi(tb)}</pre>` +
          `</div>`
        );
      } else if (out.data && typeof out.data === 'object') {
        const d = out.data;
        if (d['image/png']) {
          const src = `data:image/png;base64,${String(d['image/png']).replace(/\s+/g, '')}`;
          parts.push(`<img class="out-img" src="${src}" alt="Plot output" data-action="zoom-img">`);
        } else if (d['image/jpeg']) {
          const src = `data:image/jpeg;base64,${String(d['image/jpeg']).replace(/\s+/g, '')}`;
          parts.push(`<img class="out-img" src="${src}" alt="Plot output" data-action="zoom-img">`);
        } else if (d['image/svg+xml']) {
          const svgRaw = Array.isArray(d['image/svg+xml']) ? d['image/svg+xml'].join('') : String(d['image/svg+xml']);
          const src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svgRaw)}`;
          parts.push(`<img class="out-img" src="${src}" alt="SVG output" data-action="zoom-img">`);
        } else if (d['text/html']) {
          const htmlRaw = Array.isArray(d['text/html']) ? d['text/html'].join('') : String(d['text/html']);
          parts.push(sanitizeHtmlOutput(htmlRaw));
        } else if (d['text/plain'] != null) {
          const txt = Array.isArray(d['text/plain']) ? d['text/plain'].join('') : String(d['text/plain']);
          parts.push(`<pre class="out-stream">${renderAnsi(txt)}</pre>`);
        }
      }
    }
    return parts.length ? `<div class="cell-outputs">${parts.join('')}</div>` : '';
  }

  const KIND_LABELS = {
    ipython: 'IPython',
    exec: 'Exec',
    detached_job: 'Detached',
    hardware_probe: 'Probe',
    bootstrap: 'Bootstrap',
    kernel_event: 'Kernel',
    keepalive_probe: 'Keepalive',
    detached_launcher: 'Launcher',
    init_cwd: 'Init',
    session_header: 'Session',
  };

  function renderCell(cell, { isLiveSession, isRemoteInspect }) {
    const cp = cell.metadata?.colab_pilot || {};
    const kind = cp.kind || (cell.cell_type === 'markdown' ? 'markdown' : 'ipython');
    const kindLabel = KIND_LABELS[kind] || kind;
    const isRunning = cp.liveStatus === 'running' || cp.jobStatus?.state === 'running';
    const hasErr = Array.isArray(cell.outputs) && cell.outputs.some((o) => o.output_type === 'error');
    const cls = ['cell', isRunning ? 'running' : '', hasErr ? 'has-error' : ''].filter(Boolean).join(' ');

    if (cell.cell_type === 'markdown' && state.editingCellId !== cell.id) {
      const actions = !isRemoteInspect
        ? `<div class="cell-actions">` +
            `<button type="button" class="cell-btn" data-action="edit-cell" data-cell="${esc(cell.id)}">Edit</button>` +
            `<button type="button" class="cell-btn" data-action="delete-cell" data-cell="${esc(cell.id)}">Delete</button>` +
          `</div>`
        : '';
      return (
        `<article class="${cls}" data-cell-id="${esc(cell.id)}">` +
          `<div class="cell-head">` +
            `<span class="cell-kind">${esc(kindLabel)}</span>` +
            actions +
          `</div>` +
          `<div class="cell-md">${renderMarkdown(cell.source)}</div>` +
        `</article>`
      );
    }

    const gutter = cell.execution_count != null ? `In [${cell.execution_count}]:` : 'In [ ]:';
    const metaBits = [];
    if (cp.duration_sec != null) metaBits.push(`${cp.duration_sec}s`);
    if (cp.runner) metaBits.push(cp.runner);
    if (cp.jobStatus) {
      const j = cp.jobStatus;
      metaBits.push(`state=${j.state}`);
      if (j.gpu_util) metaBits.push(`GPU ${j.gpu_util}`);
      if (j.vram_used) metaBits.push(`VRAM ${j.vram_used}`);
    }

    const isEditing = state.editingCellId === cell.id;
    let sourceBody = '';
    if (isEditing) {
      sourceBody =
        `<div class="cell-edit-box">` +
          `<textarea class="cell-edit-area" data-edit-area="${esc(cell.id)}" spellcheck="false">${esc(state.editingDraft)}</textarea>` +
          `<div class="cell-edit-bar">` +
            `<button type="button" class="ghost-btn sm" data-action="cancel-edit">Cancel</button>` +
            `<button type="button" class="ghost-btn sm" data-action="save-edit" data-cell="${esc(cell.id)}">Save</button>` +
            (cell.cell_type === 'code' && isLiveSession
              ? `<button type="button" class="primary-btn sm" data-action="run-edit" data-cell="${esc(cell.id)}">Save & Run</button>`
              : '') +
          `</div>` +
        `</div>`;
    } else {
      const lines = String(cell.source || '').split('\n');
      const isLong = lines.length > COLLAPSE_LINE_LIMIT;
      const expanded = state.expandedCells.has(cell.id);
      const codeHtml = highlightCode(cell.source || '');
      sourceBody =
        `<div class="cell-source-wrap">` +
          `<pre class="cell-source${isLong && !expanded ? ' collapsed' : ''}"><code>${codeHtml}</code></pre>` +
          (isLong
            ? `<button type="button" class="cell-expand" data-action="toggle-expand" data-cell="${esc(cell.id)}">${expanded ? 'Collapse' : `Show all ${lines.length} lines`}</button>`
            : '') +
        `</div>`;
    }

    const actionBtns = [];
    if (isLiveSession && !isRemoteInspect) {
      actionBtns.push(`<button type="button" class="cell-btn primary" data-action="run-cell" data-cell="${esc(cell.id)}">Run</button>`);
    }
    if (!isRemoteInspect) {
      actionBtns.push(`<button type="button" class="cell-btn" data-action="edit-cell" data-cell="${esc(cell.id)}">Edit</button>`);
    }
    actionBtns.push(`<button type="button" class="cell-btn" data-action="copy-cell" data-cell="${esc(cell.id)}">Copy</button>`);
    if (hasErr) {
      actionBtns.push(`<button type="button" class="cell-btn" data-action="ask-cell" data-cell="${esc(cell.id)}">Ask Agent</button>`);
    }
    if (!isRemoteInspect) {
      actionBtns.push(`<button type="button" class="cell-btn" data-action="delete-cell" data-cell="${esc(cell.id)}">Delete</button>`);
    }

    return (
      `<article class="${cls}" data-cell-id="${esc(cell.id)}">` +
        `<div class="cell-head">` +
          `<span class="cell-gutter">${esc(gutter)}</span>` +
          `<span class="cell-kind">${esc(kindLabel)}</span>` +
          (metaBits.length ? `<span class="cell-meta-txt">${esc(metaBits.join(' · '))}</span>` : '') +
          `<div class="cell-actions">${actionBtns.join('')}</div>` +
        `</div>` +
        sourceBody +
        renderOutputsHtml(cell.outputs, cell.id) +
      `</article>`
    );
  }

  // ---------- Rendering ----------
  function renderSessionOptions(snap) {
    const sel = $('session-select');
    if (!sel || !snap?.resolved) return;
    const r = snap.resolved;
    const groups = [
      ['This Conversation', r.conversationSessions || []],
      ['Workspace', r.workspaceSessions || []],
      ['Other Live VMs', r.otherLiveSessions || []],
      ['Recent History', r.historySessions || []],
    ];
    const parts = [];
    for (const [label, list] of groups) {
      if (!list.length) continue;
      parts.push(`<optgroup label="${esc(label)}">`);
      for (const s of list) {
        const tag = s.active ? `${s.accelerator || 'CPU'}` : 'ended';
        const selected = s.name === snap.session ? ' selected' : '';
        parts.push(`<option value="${esc(s.name)}"${selected}>${esc(s.name)} (${esc(tag)})</option>`);
      }
      parts.push('</optgroup>');
    }
    sel.innerHTML = parts.join('');
    if (snap.session) sel.value = snap.session;
  }

  function renderHeader(snap) {
    const info = snap.selectedInfo;
    const isActive = Boolean(info?.active);
    const kState = String(snap.kernel?.state || (isActive ? 'unknown' : 'offline')).toLowerCase();

    const dot = $('kernel-dot');
    dot.className = `status-dot ${kState === 'busy' ? 'busy' : kState === 'idle' ? 'idle' : 'offline'}`;

    const hwBadge = $('hw-badge');
    if (info?.accelerator) {
      hwBadge.textContent = info.machine_shape === 'HIGH_RAM' ? `${info.accelerator} · High-RAM` : info.accelerator;
      hwBadge.classList.remove('hidden');
    } else {
      hwBadge.classList.add('hidden');
    }

    const kBadge = $('kernel-badge');
    const kLabels = { idle: 'Kernel Idle', busy: 'Kernel Busy', offline: 'Offline', unreachable: 'Unreachable', none: 'No Kernel' };
    kBadge.textContent = kLabels[kState] || kState;
    kBadge.className = `badge kernel-badge ${kState === 'idle' ? 'ok' : kState === 'busy' ? 'warn' : ''}`;

    $('btn-interrupt').classList.toggle('hidden', !isActive);
    $('btn-restart').classList.toggle('hidden', !isActive);
    $('btn-open-colab').classList.toggle('hidden', !info?.web_url);
    $('btn-open-ipynb').classList.toggle('hidden', !snap.notebook?.localUri);

    // Telemetry strip
    const t = snap.telemetry || {};
    const u = snap.fleet?.usage || {};
    const items = [];
    if (t.gpu_util_pct != null) items.push(['GPU', `${t.gpu_util_pct}%`]);
    if (t.vram_used_gb != null && t.vram_total_gb != null) items.push(['VRAM', `${t.vram_used_gb}/${t.vram_total_gb} GB`]);
    if (t.ram_used_gb != null && t.ram_total_gb != null) items.push(['RAM', `${t.ram_used_gb}/${t.ram_total_gb} GB`]);
    if (t.disk_used_gb != null && t.disk_total_gb != null) items.push(['Disk', `${t.disk_used_gb}/${t.disk_total_gb} GB`]);
    if (u.rate_hourly != null) items.push(['Burn', `${Number(u.rate_hourly).toFixed(2)} CU/hr`]);
    if (u.balance != null) items.push(['Balance', `${Number(u.balance).toFixed(1)} CU`]);

    const strip = $('telem-strip');
    if (items.length) {
      strip.innerHTML = items.map(([k, v]) => `<span class="telem-item">${esc(k)} <span class="telem-val">${esc(v)}</span></span>`).join('');
      strip.classList.remove('hidden');
    } else {
      strip.classList.add('hidden');
    }

    $('tab-count-notebook').textContent = snap.notebook?.cells ? String(snap.notebook.cells.length) : '0';
    const jobs = snap.detachedJobs || [];
    const runJobs = jobs.filter((j) => j.state === 'running' || j.state === 'starting').length;
    $('tab-count-jobs').textContent = runJobs ? `${runJobs}/${jobs.length}` : String(jobs.length);
    $('tab-count-fleet').textContent = String((snap.fleet?.sessions || []).length);
  }

  function renderNotebookTab(snap) {
    const nb = snap.notebook || { cells: [] };
    const isLiveSession = Boolean(snap.selectedInfo?.active);
    const isRemoteInspect = Boolean(nb.isRemoteInspect);

    // Source selector
    const srcSel = $('nb-source-select');
    const opts = [`<option value="">Session Notebook${isLiveSession ? ' (live)' : ' (saved)'}</option>`];
    for (const r of snap.remoteNotebooks || []) {
      const sel = state.remoteNotebook === r.path ? ' selected' : '';
      opts.push(`<option value="${esc(r.path)}"${sel}>VM: ${esc(r.name)}</option>`);
    }
    srcSel.innerHTML = opts.join('');
    srcSel.value = state.remoteNotebook || '';
    $('nb-back-live').classList.toggle('hidden', !isRemoteInspect);
    $('btn-sync').classList.toggle('hidden', !isLiveSession || isRemoteInspect);

    const notice = $('nb-notice');
    if (nb.remoteError) {
      notice.textContent = `Could not load remote notebook: ${nb.remoteError}`;
      notice.classList.remove('hidden');
    } else if (isRemoteInspect) {
      notice.textContent = `Inspecting VM notebook: ${nb.remotePath}`;
      notice.classList.remove('hidden');
    } else {
      notice.classList.add('hidden');
    }

    $('composer').classList.toggle('hidden', !isLiveSession || isRemoteInspect);

    // Avoid blowing away active editor or active text selection inside #cells
    const selText = window.getSelection()?.toString() || '';
    const cellsEl = $('cells');
    if (state.editingCellId && cellsEl.contains(document.activeElement)) {
      return;
    }
    if (selText && cellsEl.contains(window.getSelection()?.anchorNode)) {
      return;
    }

    const sig = JSON.stringify({
      session: snap.session,
      remote: state.remoteNotebook,
      editing: state.editingCellId,
      expanded: [...state.expandedCells],
      cells: nb.cells,
      isLiveSession,
    });
    if (sig === state.lastCellsSig) return;
    state.lastCellsSig = sig;

    if (!nb.cells || !nb.cells.length) {
      cellsEl.innerHTML = `<div class="notice">No cells recorded yet for <code>${esc(snap.session)}</code>. Run Python below or execute tools in chat.</div>`;
      return;
    }

    cellsEl.innerHTML = nb.cells.map((c) => renderCell(c, { isLiveSession, isRemoteInspect })).join('');

    if (state.follow && state.tab === 'notebook') {
      requestAnimationFrame(() => {
        const last = cellsEl.lastElementChild;
        if (last && typeof last.scrollIntoView === 'function') {
          last.scrollIntoView({ block: 'nearest' });
        }
      });
    }
  }

  function renderJobsTab(snap) {
    const el = $('jobs-list');
    const jobs = snap.detachedJobs || [];
    if (!jobs.length) {
      el.innerHTML = `<div class="notice">No detached jobs recorded for <code>${esc(snap.session || '')}</code>.</div>`;
      return;
    }
    el.innerHTML = jobs
      .map((j) => {
        const st = String(j.state || 'unknown');
        const pillCls = st === 'completed' ? 'ok' : st === 'failed' ? 'err' : 'warn';
        const metrics = [];
        if (j.pid) metrics.push(`PID ${j.pid}`);
        if (j.gpu_util) metrics.push(`GPU ${j.gpu_util}`);
        if (j.vram_used) metrics.push(`VRAM ${j.vram_used}`);
        if (j.cpu_pct != null) metrics.push(`CPU ${j.cpu_pct}%`);
        if (j.exit_code != null) metrics.push(`exit ${j.exit_code}`);
        const tailText = j.live_tail || j.tail_line || '';
        return (
          `<div class="card">` +
            `<div class="card-head">` +
              `<div>` +
                `<div class="card-title">${esc(j.job_id)} <span class="card-sub">(${esc(j.script_name || 'job')})</span></div>` +
                `<div class="card-sub mono">${esc(j.log_path || '')}</div>` +
              `</div>` +
              `<span class="badge ${pillCls}">${esc(st)}</span>` +
            `</div>` +
            (metrics.length ? `<div class="card-sub">${esc(metrics.join(' · '))}</div>` : '') +
            (j.drive_sync_dest ? `<div class="card-sub mono">Drive: ${esc(j.drive_sync_dest)}</div>` : '') +
            (tailText ? `<pre class="out-stream">${renderAnsi(tailText)}</pre>` : '') +
            `<div class="header-actions">` +
              `<button type="button" class="ghost-btn sm" data-action="inspect-job" data-job="${esc(j.job_id)}">Ask Agent to Inspect</button>` +
            `</div>` +
          `</div>`
        );
      })
      .join('');
  }

  async function loadFiles(remotePath) {
    const session = state.snap?.session;
    if (!session || !state.snap?.selectedInfo?.active) {
      state.filesData = null;
      state.filesError = 'Session is offline';
      renderFilesTab();
      return;
    }
    state.filesPath = remotePath || 'content';
    state.filesError = '';
    try {
      state.filesData = await getJson(`/api/files?session=${encodeURIComponent(session)}&path=${encodeURIComponent(state.filesPath)}`);
    } catch (err) {
      state.filesData = null;
      state.filesError = err.message;
    }
    renderFilesTab();
  }

  function renderFilesTab() {
    const crumbsEl = $('files-crumbs');
    const bodyEl = $('files-body');
    if (!state.snap?.selectedInfo?.active) {
      crumbsEl.innerHTML = '';
      bodyEl.innerHTML = `<div class="notice">Files browser is available while the Colab VM is active.</div>`;
      return;
    }

    const parts = String(state.filesPath || 'content').replace(/^\/+/, '').split('/').filter(Boolean);
    const crumbHtml = parts.map((seg, idx) => {
      const target = parts.slice(0, idx + 1).join('/');
      return `<button type="button" class="crumb-btn" data-action="open-path" data-path="${esc(target)}">${esc(seg)}</button>`;
    });
    crumbsEl.innerHTML = crumbHtml.join(' / ');

    if (state.filesError) {
      bodyEl.innerHTML = `<div class="notice">${esc(state.filesError)}</div>`;
      return;
    }
    const d = state.filesData;
    if (!d) {
      bodyEl.innerHTML = `<div class="notice">Loading <code>/${esc(state.filesPath)}</code>…</div>`;
      return;
    }
    if (d.type === 'directory') {
      if (!d.entries.length) {
        bodyEl.innerHTML = `<div class="notice">Empty directory.</div>`;
        return;
      }
      bodyEl.innerHTML =
        `<div class="file-list">` +
          d.entries
            .map((e) => {
              const icon = e.type === 'directory' ? '📁' : e.name.endsWith('.ipynb') ? '📓' : '📄';
              return (
                `<div class="file-row" data-action="open-entry" data-type="${esc(e.type)}" data-path="${esc(e.path)}" data-name="${esc(e.name)}">` +
                  `<span>${icon} <span class="mono">${esc(e.name)}</span></span>` +
                  `<span class="card-sub">${esc(e.type === 'directory' ? 'dir' : fmtBytes(e.size))}</span>` +
                `</div>`
              );
            })
            .join('') +
        `</div>`;
      return;
    }
    if (d.type === 'image') {
      bodyEl.innerHTML =
        `<div class="file-preview">` +
          `<div class="card-title mono">${esc(d.path)} (${esc(fmtBytes(d.size))})</div>` +
          `<img class="out-img" src="${d.dataUri}" alt="${esc(d.name)}" data-action="zoom-img">` +
        `</div>`;
      return;
    }
    bodyEl.innerHTML =
      `<div class="file-preview">` +
        `<div class="card-title mono">${esc(d.path)}${d.truncated ? ' (truncated preview)' : ''}</div>` +
        `<pre>${esc(d.content || '')}</pre>` +
      `</div>`;
  }

  function renderFleetTab(snap) {
    const el = $('fleet-body');
    const fleet = snap.fleet || {};
    const u = fleet.usage || {};
    const sessions = fleet.sessions || [];
    const cards = [
      `<div class="card">` +
        `<div class="card-head">` +
          `<div class="card-title">Account Compute Units</div>` +
          `<span class="badge ${Number(u.rate_hourly || 0) > 0 ? 'warn' : 'ok'}">${Number(u.rate_hourly || 0).toFixed(2)} CU/hr</span>` +
        `</div>` +
        `<div class="card-sub">Balance: <strong>${Number(u.balance || 0).toFixed(2)} CU</strong> · Active assignments: <strong>${Number(u.active_assignments || 0)}</strong></div>` +
      `</div>`,
    ];
    for (const s of sessions) {
      const isCur = s.name === snap.session;
      cards.push(
        `<div class="card">` +
          `<div class="card-head">` +
            `<div>` +
              `<div class="card-title">${esc(s.name)} ${isCur ? '<span class="badge ok">viewing</span>' : ''}</div>` +
              `<div class="card-sub">${esc(s.accelerator)} · ${esc(s.machine_shape)} · ${esc(s.endpoint)}</div>` +
            `</div>` +
            `<button type="button" class="ghost-btn sm" data-action="switch-session" data-session="${esc(s.name)}">Open Notebook</button>` +
          `</div>` +
        `</div>`
      );
    }
    el.innerHTML = cards.join('');
  }

  function renderEmptyState(snap) {
    const picker = $('empty-picker');
    const r = snap?.resolved || {};
    const choices = [
      ...(r.otherLiveSessions || []),
      ...(r.workspaceSessions || []),
      ...(r.historySessions || []).slice(0, 5),
    ];
    if (!choices.length) {
      picker.classList.add('hidden');
      picker.innerHTML = '';
      return;
    }
    picker.classList.remove('hidden');
    picker.innerHTML =
      `<div class="empty-picker-lbl">Inspect another session</div>` +
      choices
        .map((s) => {
          const badge = s.active ? `<span class="badge ok">${esc(s.accelerator || 'LIVE')}</span>` : `<span class="badge">history</span>`;
          return (
            `<button type="button" class="pick-btn" data-action="switch-session" data-session="${esc(s.name)}">` +
              `<span class="mono">${esc(s.name)}</span>` +
              badge +
            `</button>`
          );
        })
        .join('');
  }

  function render(snap) {
    $('loading').classList.add('hidden');
    if (!snap?.session) {
      $('shell').classList.add('hidden');
      $('empty').classList.remove('hidden');
      renderEmptyState(snap);
      return;
    }
    $('empty').classList.add('hidden');
    $('shell').classList.remove('hidden');
    renderSessionOptions(snap);
    renderHeader(snap);
    renderNotebookTab(snap);
    renderJobsTab(snap);
    if (state.tab === 'files' && !state.filesData && !state.filesError) {
      loadFiles(state.filesPath);
    }
    renderFleetTab(snap);
  }

  // ---------- Polling ----------
  async function pollOnce({ force = false } = {}) {
    if (state.pollInFlight) return;
    state.pollInFlight = true;
    try {
      const qs = new URLSearchParams();
      const conv = currentConv();
      if (conv) qs.set('conversationId', conv);
      if (state.workspaceUris.length) qs.set('workspaces', state.workspaceUris.join(','));
      if (state.selectedSession) qs.set('session', state.selectedSession);
      if (state.remoteNotebook) qs.set('remoteNotebook', state.remoteNotebook);
      if (state.showInternal) qs.set('showInternal', '1');
      if (!force && state.etag) qs.set('etag', state.etag);

      const data = await getJson(`/api/state?${qs.toString()}`);
      if (data.unchanged) return;
      state.etag = data.etag || '';
      state.snap = data;
      render(data);
    } catch {
      // Keep last good state; retry on next cadence
    } finally {
      state.pollInFlight = false;
      scheduleNextPoll();
    }
  }

  function scheduleNextPoll() {
    if (state.pollTimer) clearTimeout(state.pollTimer);
    let delay = POLL_EMPTY_MS;
    if (document.hidden) delay = POLL_HIDDEN_MS;
    else if (state.snap?.runningExec?.status === 'running') delay = POLL_RUNNING_MS;
    else if (state.snap?.session) delay = POLL_ACTIVE_MS;
    state.pollTimer = setTimeout(() => pollOnce(), delay);
  }

  // ---------- Actions ----------
  function setTab(tabName) {
    state.tab = tabName;
    document.querySelectorAll('.tab').forEach((btn) => {
      const on = btn.dataset.tab === tabName;
      btn.classList.toggle('active', on);
      btn.setAttribute('aria-selected', on ? 'true' : 'false');
      btn.tabIndex = on ? 0 : -1;
    });
    document.querySelectorAll('.tab-body').forEach((sec) => {
      sec.classList.toggle('active', sec.id === `tab-${tabName}`);
    });
    if (tabName === 'files' && state.snap?.selectedInfo?.active && !state.filesData) {
      loadFiles(state.filesPath);
    }
  }

  async function executeCodeCell(code, cellId = '') {
    const session = state.snap?.session;
    if (!session || !code.trim()) return;
    $('btn-run-cell').disabled = true;
    try {
      const res = await postJson('/api/notebook/execute', { session, code, cellId });
      showToast(res.status === 'running' ? 'Cell running on IPython kernel…' : 'Cell executed');
      state.etag = '';
      await pollOnce({ force: true });
    } catch (err) {
      showToast(`Execute failed: ${err.message}`);
    } finally {
      $('btn-run-cell').disabled = false;
    }
  }

  async function handleComposerSubmit() {
    const input = $('composer-input');
    const txt = input.value;
    if (!txt.trim()) return;
    const session = state.snap?.session;
    if (!session) return;

    if (state.composerMode === 'markdown') {
      try {
        await postJson('/api/notebook/cell', { session, action: 'add', cellType: 'markdown', source: txt });
        input.value = '';
        state.etag = '';
        await pollOnce({ force: true });
      } catch (err) {
        showToast(`Add markdown failed: ${err.message}`);
      }
      return;
    }

    input.value = '';
    await executeCodeCell(txt);
  }

  // ---------- Event Wiring ----------
  document.querySelectorAll('.tab').forEach((btn) => {
    btn.addEventListener('click', () => setTab(btn.dataset.tab));
    btn.addEventListener('keydown', (e) => {
      const tabs = [...document.querySelectorAll('.tab')];
      const idx = tabs.indexOf(btn);
      if (idx < 0) return;
      let nxt = -1;
      if (e.key === 'ArrowRight') nxt = (idx + 1) % tabs.length;
      else if (e.key === 'ArrowLeft') nxt = (idx - 1 + tabs.length) % tabs.length;
      else if (e.key === 'Home') nxt = 0;
      else if (e.key === 'End') nxt = tabs.length - 1;
      if (nxt >= 0) {
        e.preventDefault();
        tabs[nxt].focus();
        setTab(tabs[nxt].dataset.tab);
      }
    });
  });

  $('session-select').addEventListener('change', (e) => {
    state.selectedSession = e.target.value;
    state.remoteNotebook = '';
    state.filesPath = 'content';
    state.filesData = null;
    state.lastCellsSig = '';
    state.etag = '';
    pollOnce({ force: true });
  });

  $('nb-source-select').addEventListener('change', (e) => {
    state.remoteNotebook = e.target.value;
    state.lastCellsSig = '';
    state.etag = '';
    pollOnce({ force: true });
  });

  $('nb-back-live').addEventListener('click', () => {
    state.remoteNotebook = '';
    state.lastCellsSig = '';
    state.etag = '';
    pollOnce({ force: true });
  });

  $('chk-follow').addEventListener('change', (e) => {
    state.follow = e.target.checked;
  });

  $('chk-internal').addEventListener('change', (e) => {
    state.showInternal = e.target.checked;
    state.lastCellsSig = '';
    state.etag = '';
    pollOnce({ force: true });
  });

  $('btn-sync').addEventListener('click', async () => {
    const session = state.snap?.session;
    if (!session) return;
    try {
      const res = await postJson('/api/notebook/sync', { session });
      showToast(res.syncedRemote ? `Synced to ${res.remotePath}` : 'Saved locally');
    } catch (err) {
      showToast(`Sync failed: ${err.message}`);
    }
  });

  $('btn-export').addEventListener('click', async () => {
    const session = state.snap?.session;
    if (!session) return;
    try {
      const res = await apiFetch(`/api/notebook/export?session=${encodeURIComponent(session)}&showInternal=${state.showInternal ? '1' : '0'}`);
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `${session}.ipynb`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (err) {
      showToast(`Export failed: ${err.message}`);
    }
  });

  $('btn-interrupt').addEventListener('click', async () => {
    const session = state.snap?.session;
    if (!session) return;
    try {
      await postJson('/api/kernel/interrupt', { session });
      showToast('Sent kernel interrupt');
      pollOnce({ force: true });
    } catch (err) {
      showToast(`Interrupt failed: ${err.message}`);
    }
  });

  $('btn-restart').addEventListener('click', async () => {
    const session = state.snap?.session;
    if (!session) return;
    try {
      await postJson('/api/kernel/restart', { session });
      showToast('Kernel restarted');
      state.etag = '';
      pollOnce({ force: true });
    } catch (err) {
      showToast(`Restart failed: ${err.message}`);
    }
  });

  $('btn-open-colab').addEventListener('click', () => {
    const url = state.snap?.selectedInfo?.web_url;
    if (url) window.open(url, '_blank', 'noopener,noreferrer');
  });

  $('btn-open-ipynb').addEventListener('click', () => {
    const uri = state.snap?.notebook?.localUri;
    if (!uri) return;
    if (window.sidecar?.ui?.toggleAuxPane) {
      window.sidecar.ui.toggleAuxPane({ tabType: 'fileView', uri });
    } else {
      showToast(uri);
    }
  });

  $('comp-mode-code').addEventListener('click', () => {
    state.composerMode = 'code';
    $('comp-mode-code').classList.add('on');
    $('comp-mode-md').classList.remove('on');
    $('composer-hint').textContent = 'Shift+Enter to run on live IPython kernel';
    $('btn-run-cell').textContent = 'Run';
  });

  $('comp-mode-md').addEventListener('click', () => {
    state.composerMode = 'markdown';
    $('comp-mode-md').classList.add('on');
    $('comp-mode-code').classList.remove('on');
    $('composer-hint').textContent = 'Shift+Enter to add Markdown cell';
    $('btn-run-cell').textContent = 'Add';
  });

  $('btn-run-cell').addEventListener('click', handleComposerSubmit);

  $('composer-input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && e.shiftKey) {
      e.preventDefault();
      handleComposerSubmit();
    } else if (e.key === 'Tab') {
      e.preventDefault();
      const ta = e.target;
      const start = ta.selectionStart;
      const end = ta.selectionEnd;
      ta.value = ta.value.slice(0, start) + '  ' + ta.value.slice(end);
      ta.selectionStart = ta.selectionEnd = start + 2;
    }
  });

  $('files-refresh').addEventListener('click', () => loadFiles(state.filesPath));

  document.body.addEventListener('click', async (e) => {
    const target = e.target.closest('[data-action]');
    if (!target) return;
    const action = target.dataset.action;
    const cellId = target.dataset.cell || '';
    const session = state.snap?.session;
    const cell = (state.snap?.notebook?.cells || []).find((c) => c.id === cellId);

    if (action === 'zoom-img') {
      $('img-modal-pic').src = target.getAttribute('src') || '';
      $('img-modal').classList.remove('hidden');
      return;
    }

    if (action === 'switch-session') {
      state.selectedSession = target.dataset.session || '';
      state.remoteNotebook = '';
      state.filesPath = 'content';
      state.filesData = null;
      state.lastCellsSig = '';
      state.etag = '';
      setTab('notebook');
      pollOnce({ force: true });
      return;
    }

    if (action === 'open-path') {
      loadFiles(target.dataset.path || 'content');
      return;
    }

    if (action === 'open-entry') {
      const p = target.dataset.path || 'content';
      const typ = target.dataset.type;
      const name = target.dataset.name || '';
      if (typ === 'notebook' || name.endsWith('.ipynb')) {
        state.remoteNotebook = p;
        state.lastCellsSig = '';
        state.etag = '';
        setTab('notebook');
        pollOnce({ force: true });
      } else {
        loadFiles(p);
      }
      return;
    }

    if (action === 'inspect-job') {
      const jid = target.dataset.job || '';
      if (window.sidecar?.agent?.sendMessage && session && jid) {
        try {
          await window.sidecar.agent.sendMessage(
            `Please inspect Colab detached job \`${jid}\` on session \`${session}\` using \`colab_poll_job\`.`
          );
          showToast(`Sent inspect request for ${jid}`);
        } catch (err) {
          showToast(`Message failed: ${err.message}`);
        }
      }
      return;
    }

    if (!cell) return;

    if (action === 'toggle-expand') {
      if (state.expandedCells.has(cellId)) state.expandedCells.delete(cellId);
      else state.expandedCells.add(cellId);
      state.lastCellsSig = '';
      renderNotebookTab(state.snap);
    } else if (action === 'copy-cell') {
      try {
        await navigator.clipboard.writeText(cell.source || '');
        showToast('Copied cell source');
      } catch {
        showToast('Clipboard unavailable');
      }
    } else if (action === 'run-cell') {
      await executeCodeCell(cell.source || '', cellId);
    } else if (action === 'edit-cell') {
      state.editingCellId = cellId;
      state.editingDraft = cell.source || '';
      state.lastCellsSig = '';
      renderNotebookTab(state.snap);
    } else if (action === 'cancel-edit') {
      state.editingCellId = null;
      state.editingDraft = '';
      state.lastCellsSig = '';
      renderNotebookTab(state.snap);
    } else if (action === 'save-edit' || action === 'run-edit') {
      const ta = document.querySelector(`textarea[data-edit-area="${CSS.escape(cellId)}"]`);
      const nextSrc = ta ? ta.value : state.editingDraft;
      state.editingCellId = null;
      state.editingDraft = '';
      if (action === 'run-edit') {
        await executeCodeCell(nextSrc, cellId);
      } else {
        await postJson('/api/notebook/cell', { session, action: 'update', cellId, source: nextSrc });
        state.lastCellsSig = '';
        state.etag = '';
        await pollOnce({ force: true });
      }
    } else if (action === 'delete-cell') {
      await postJson('/api/notebook/cell', { session, action: 'delete', cellId });
      state.lastCellsSig = '';
      state.etag = '';
      await pollOnce({ force: true });
    } else if (action === 'debug-cell' || action === 'ask-cell') {
      const errOut = (cell.outputs || []).find((o) => o.output_type === 'error');
      const errMsg = errOut ? `${errOut.ename}: ${errOut.evalue}` : '';
      const msg =
        `Please diagnose this error in Colab session \`${session}\`:\n` +
        `\`\`\`python\n${(cell.source || '').slice(0, 1200)}\n\`\`\`\n` +
        (errMsg ? `Error: \`${errMsg}\`` : '');
      if (window.sidecar?.agent?.sendMessage) {
        try {
          await window.sidecar.agent.sendMessage(msg);
          showToast('Sent error context to conversation');
        } catch (err) {
          showToast(`Message failed: ${err.message}`);
        }
      }
    }
  });

  $('img-modal-close').addEventListener('click', () => $('img-modal').classList.add('hidden'));
  $('img-modal').addEventListener('click', (e) => {
    if (e.target === $('img-modal')) $('img-modal').classList.add('hidden');
  });

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) pollOnce({ force: true });
    else scheduleNextPoll();
  });

  // ---------- Boot ----------
  (async () => {
    if (window.sidecar?.onWorkspaceChange) {
      window.sidecar.onWorkspaceChange((uris) => {
        state.workspaceUris = Array.isArray(uris) ? uris : [];
        state.etag = '';
        pollOnce({ force: true });
      });
    }
    if (window.sidecar?.getWorkspaceUris) {
      try {
        state.workspaceUris = await window.sidecar.getWorkspaceUris();
      } catch {
        // ignore
      }
    }
    pollOnce({ force: true });
  })();
})();
