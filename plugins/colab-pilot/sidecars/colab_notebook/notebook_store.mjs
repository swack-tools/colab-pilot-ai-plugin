/**
 * Notebook store, session resolver, Jupyter REST client, and live IPython kernel
 * WebSocket runner for the Colab Notebook sidecar.
 *
 * Pure Node.js ESM with zero external npm dependencies.
 * Security invariant: runtime proxy tokens and secret values are NEVER returned
 * in any public snapshot or written into `.ipynb` files.
 */

import { randomUUID } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, readdirSync, realpathSync, renameSync, statSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { basename, dirname, join } from 'node:path';
import { pathToFileURL } from 'node:url';

const ID_RE = /^[0-9a-f-]{8,}$/i;
const TRANSCRIPT_TAIL_BYTES = 2 * 1024 * 1024;
const TELEMETRY_TTL_MS = 4000;
const JOB_TAIL_TTL_MS = 3000;
const REMOTE_NB_LIST_TTL_MS = 8000;
const EXEC_TIMEOUT_MS = 120000;
const MAX_PREVIEW_BYTES = 512 * 1024;
const MAX_IMAGE_PREVIEW_BYTES = 4 * 1024 * 1024;

// Mtime-keyed file caches
const jsonCache = new Map(); // path -> { key, data }
const transcriptCache = new Map(); // path -> { key, owned }

// Short-lived network caches (keyed by endpoint/session+job)
const telemetryCache = new Map(); // endpoint -> { at, data }
const jobTailCache = new Map(); // key -> { at, data }
const remoteNbCache = new Map(); // endpoint -> { at, list }

// Active interactive executions per session
const activeExecs = new Map(); // session -> execRecord
const execHistoryDone = new Map(); // session -> last completed execRecord

export function findAppDataDir(env = process.env) {
  const dataDir = env.ANTIGRAVITY_EXECUTABLE_DATA_DIR;
  if (dataDir) {
    for (let d = dataDir; d !== dirname(d); d = dirname(d)) {
      if (basename(d) === 'sidecar_data') {
        return dirname(d);
      }
    }
  }
  const home = env.HOME || homedir();
  return join(home, '.gemini', 'antigravity');
}

export function resolvePaths(env = process.env) {
  const home = env.HOME || homedir();
  const appData = findAppDataDir(env);
  const pluginDataDir =
    (env.COLAB_PILOT_DATA_DIR || env.PLUGIN_DATA || env.CLAUDE_PLUGIN_DATA || '').trim() ||
    join(appData, 'plugin_data', 'colab-pilot');
  const colabCliDir = (env.COLAB_CLI_DIR || '').trim() || join(home, '.config', 'colab-cli');
  return { appData, pluginDataDir, colabCliDir };
}

export function safeSessionFilename(session) {
  const cleaned = String(session || '')
    .trim()
    .replace(/[^A-Za-z0-9._-]+/g, '_')
    .replace(/^[._]+|[._]+$/g, '');
  return cleaned || 'session';
}

export function colabWebUrl(endpoint) {
  if (!endpoint) return '';
  const host = 'https://colab.research.google.com';
  const backendPath = `/tun/m/${endpoint}`;
  const dbu = encodeURIComponent(backendPath);
  return `${host}/notebooks/empty.ipynb?dbu=${dbu}#datalabBackendUrl=${host}${backendPath}`;
}

function statSafe(path) {
  try {
    const s = statSync(path);
    return { mtime: s.mtimeMs, size: s.size, ino: s.ino, isFile: s.isFile() };
  } catch {
    return null;
  }
}

function readJsonCached(path, fallback) {
  const st = statSafe(path);
  if (!st || !st.isFile) {
    jsonCache.delete(path);
    return fallback;
  }
  const key = `${st.mtime}:${st.size}:${st.ino}`;
  const hit = jsonCache.get(path);
  if (hit && hit.key === key) return hit.data;
  try {
    const data = JSON.parse(readFileSync(path, 'utf-8'));
    jsonCache.set(path, { key, data });
    if (jsonCache.size > 256) jsonCache.delete(jsonCache.keys().next().value);
    return data;
  } catch {
    return fallback;
  }
}

function writeJsonAtomic(path, obj) {
  const dir = dirname(path);
  mkdirSync(dir, { recursive: true });
  const tmp = join(dir, `.${basename(path)}.${process.pid}.${randomUUID().slice(0, 8)}.tmp`);
  writeFileSync(tmp, JSON.stringify(obj, null, 2), 'utf-8');
  renameSync(tmp, path);
}

function readJsonlCached(path) {
  const st = statSafe(path);
  if (!st || !st.isFile) {
    jsonCache.delete(path);
    return [];
  }
  const key = `${st.mtime}:${st.size}:${st.ino}`;
  const hit = jsonCache.get(path);
  if (hit && hit.key === key) return hit.data;
  try {
    const raw = readFileSync(path, 'utf-8');
    const items = [];
    for (const ln of raw.split('\n')) {
      const t = ln.trim();
      if (!t) continue;
      try {
        const obj = JSON.parse(t);
        if (obj && typeof obj === 'object') items.push(obj);
      } catch {
        // Ignore torn trailing line
      }
    }
    jsonCache.set(path, { key, data: items });
    if (jsonCache.size > 256) jsonCache.delete(jsonCache.keys().next().value);
    return items;
  } catch {
    return [];
  }
}

function unquoteJsonStr(val) {
  if (typeof val === 'string') {
    let cur = val.trim();
    for (let i = 0; i < 2; i++) {
      if (cur.length >= 2 && cur.startsWith('"') && cur.endsWith('"')) {
        try {
          const dec = JSON.parse(cur);
          if (typeof dec === 'string') {
            cur = dec.trim();
            continue;
          }
        } catch {
          break;
        }
      }
      break;
    }
    return cur;
  }
  return val == null ? '' : String(val).trim();
}

function parseJsonObj(val) {
  if (val && typeof val === 'object' && !Array.isArray(val)) return val;
  if (typeof val === 'string') {
    let cur = val.trim();
    for (let i = 0; i < 2; i++) {
      if (typeof cur === 'string' && cur) {
        try {
          cur = JSON.parse(cur);
        } catch {
          return {};
        }
      }
      if (cur && typeof cur === 'object' && !Array.isArray(cur)) return cur;
    }
  }
  return {};
}

function extractOwnedFromTranscript(appData, convId) {
  const empty = { sessions: new Set(), prefixes: new Set() };
  if (!appData || !convId || !ID_RE.test(convId)) return empty;
  const p = join(appData, 'brain', convId, '.system_generated', 'logs', 'transcript.jsonl');
  const st = statSafe(p);
  if (!st || !st.isFile) {
    transcriptCache.delete(p);
    return empty;
  }
  const key = `${st.mtime}:${st.size}:${st.ino}`;
  const hit = transcriptCache.get(p);
  if (hit && hit.key === key) return hit.owned;

  let raw = '';
  try {
    const buf = readFileSync(p);
    const slice = buf.length > TRANSCRIPT_TAIL_BYTES ? buf.subarray(buf.length - TRANSCRIPT_TAIL_BYTES) : buf;
    raw = slice.toString('utf-8');
    if (buf.length > TRANSCRIPT_TAIL_BYTES) {
      const nl = raw.indexOf('\n');
      if (nl >= 0) raw = raw.slice(nl + 1);
    }
  } catch {
    return empty;
  }

  const sessions = new Set();
  const prefixes = new Set();
  const addArgs = (tname, targs) => {
    if (!tname || !tname.startsWith('colab_')) return;
    if (tname === 'colab_shard_run') {
      const act = String(targs.action || 'start').toLowerCase();
      const pfx = String(targs.prefix || 'colab-shard').trim();
      if (act === 'stop') {
        if (pfx) prefixes.delete(pfx);
      } else if (pfx) {
        prefixes.add(pfx);
      }
      return;
    }
    if (tname === 'colab_stop_all') {
      const target = String(targs.session || '').trim();
      if (target) sessions.delete(target);
      else {
        sessions.clear();
        prefixes.clear();
      }
      return;
    }
    const single = String(targs.session || '').trim();
    if (single) sessions.add(single);
    if (Array.isArray(targs.sessions)) {
      for (const s of targs.sessions) {
        if (typeof s === 'string' && s.trim()) sessions.add(s.trim());
      }
    }
  };

  for (const ln of raw.split('\n')) {
    const t = ln.trim();
    if (!t) continue;
    let entry;
    try {
      entry = JSON.parse(t);
    } catch {
      continue;
    }
    if (!entry || typeof entry !== 'object') continue;
    const tcalls = entry.tool_calls;
    if (Array.isArray(tcalls)) {
      for (const tc of tcalls) {
        if (!tc || typeof tc !== 'object') continue;
        const cname = unquoteJsonStr(tc.name);
        const cargs = tc.args && typeof tc.args === 'object' ? tc.args : {};
        if (cname === 'call_mcp_tool') {
          const tname = unquoteJsonStr(cargs.ToolName);
          const targs = parseJsonObj(cargs.Arguments);
          addArgs(tname, targs);
        }
      }
    }
  }

  const owned = { sessions, prefixes };
  transcriptCache.set(p, { key, owned });
  if (transcriptCache.size > 64) transcriptCache.delete(transcriptCache.keys().next().value);
  return owned;
}

function normalizeWorkspacePath(uriOrPath) {
  let s = String(uriOrPath || '').trim();
  if (!s) return '';
  if (s.startsWith('file://')) {
    try {
      s = decodeURIComponent(new URL(s).pathname);
    } catch {
      s = s.slice('file://'.length);
    }
  }
  try {
    return realpathSync(s);
  } catch {
    return s.replace(/\/+$/, '');
  }
}

export function getRawSessionMeta(paths, session) {
  if (!session) return null;
  const raw = readJsonCached(join(paths.colabCliDir, 'sessions.json'), {});
  if (!raw || typeof raw !== 'object') return null;
  const meta = raw[session];
  return meta && typeof meta === 'object' ? { name: session, ...meta } : null;
}

function redactSessionMeta(name, meta, extras = {}) {
  const endpoint = String(meta?.endpoint || '');
  return {
    name,
    active: Boolean(meta),
    endpoint,
    accelerator: String(meta?.accelerator || 'NONE'),
    variant: String(meta?.variant || ''),
    machine_shape: String(meta?.machine_shape || 'STANDARD'),
    kernel_id: String(meta?.kernel_id || ''),
    running: meta?.running || null,
    last_execution: meta?.last_execution || null,
    web_url: colabWebUrl(endpoint),
    ...extras,
  };
}

function matchesOwned(name, ownedNames, ownedPrefixes) {
  if (ownedNames.has(name)) return true;
  for (const pfx of ownedPrefixes) {
    if (name === pfx || name.startsWith(`${pfx}-`)) return true;
  }
  return false;
}

export function resolveSessions(paths, convId = '', workspaceUris = []) {
  const rawSessions = readJsonCached(join(paths.colabCliDir, 'sessions.json'), {});
  const sessionsObj = rawSessions && typeof rawSessions === 'object' ? rawSessions : {};
  const ownership = readJsonCached(join(paths.pluginDataDir, 'conversation_sessions.json'), {});
  const convMap = ownership?.conversations && typeof ownership.conversations === 'object' ? ownership.conversations : {};
  const wsMap = ownership?.workspaces && typeof ownership.workspaces === 'object' ? ownership.workspaces : {};

  // Discover all known notebooks and history logs
  const artifactBySession = new Map(); // session -> { hasNotebook, hasHistory, mtime, nbPath, historyPath }
  const nbDir = join(paths.pluginDataDir, 'notebooks');
  try {
    for (const fn of readdirSync(nbDir)) {
      if (!fn.endsWith('.ipynb')) continue;
      const fp = join(nbDir, fn);
      const st = statSafe(fp);
      if (!st?.isFile) continue;
      const nb = readJsonCached(fp, null);
      const sName = String(nb?.metadata?.colab_pilot?.session || fn.slice(0, -6));
      const prev = artifactBySession.get(sName) || { hasNotebook: false, hasHistory: false, mtime: 0 };
      artifactBySession.set(sName, {
        ...prev,
        hasNotebook: true,
        nbPath: fp,
        mtime: Math.max(prev.mtime, st.mtime),
        nbMeta: nb?.metadata?.colab_pilot || null,
      });
    }
  } catch {
    // notebooks dir may not exist yet
  }

  const histDir = join(paths.colabCliDir, 'history');
  try {
    for (const fn of readdirSync(histDir)) {
      if (!fn.endsWith('.jsonl')) continue;
      const fp = join(histDir, fn);
      const st = statSafe(fp);
      if (!st?.isFile) continue;
      const sName = fn.slice(0, -6);
      const prev = artifactBySession.get(sName) || { hasNotebook: false, hasHistory: false, mtime: 0 };
      artifactBySession.set(sName, {
        ...prev,
        hasHistory: true,
        historyPath: fp,
        mtime: Math.max(prev.mtime, st.mtime),
      });
    }
  } catch {
    // history dir may not exist yet
  }

  const convNames = new Set();
  const convPrefixes = new Set();
  if (convId && convMap[convId] && typeof convMap[convId] === 'object') {
    for (const k of Object.keys(convMap[convId].sessions || {})) convNames.add(k);
    for (const k of Object.keys(convMap[convId].prefixes || {})) convPrefixes.add(k);
  } else if (convId) {
    const trOwned = extractOwnedFromTranscript(paths.appData, convId);
    for (const s of trOwned.sessions) convNames.add(s);
    for (const p of trOwned.prefixes) convPrefixes.add(p);
  }

  const wsNames = new Set();
  const wsPrefixes = new Set();
  for (const rawWs of workspaceUris || []) {
    const norm = normalizeWorkspacePath(rawWs);
    if (!norm) continue;
    const we = wsMap[norm];
    if (we && typeof we === 'object') {
      for (const k of Object.keys(we.sessions || {})) wsNames.add(k);
      for (const k of Object.keys(we.prefixes || {})) wsPrefixes.add(k);
    }
  }

  const allSessionNames = new Set([...Object.keys(sessionsObj), ...artifactBySession.keys()]);
  const conversationSessions = [];
  const workspaceSessions = [];
  const otherLiveSessions = [];
  const historySessions = [];

  for (const name of allSessionNames) {
    const meta = sessionsObj[name] && typeof sessionsObj[name] === 'object' ? sessionsObj[name] : null;
    const art = artifactBySession.get(name) || { hasNotebook: false, hasHistory: false, mtime: 0 };
    const isActive = Boolean(meta);
    const inConv = matchesOwned(name, convNames, convPrefixes);
    const inWs = matchesOwned(name, wsNames, wsPrefixes);
    const nbMeta = art.nbMeta || {};
    const info = meta
      ? redactSessionMeta(name, meta, {
          hasNotebook: art.hasNotebook,
          hasHistory: art.hasHistory,
          mtime: art.mtime,
          ownedBy: inConv ? 'conversation' : inWs ? 'workspace' : 'other',
        })
      : {
          name,
          active: false,
          endpoint: String(nbMeta.endpoint || ''),
          accelerator: String(nbMeta.accelerator || 'ENDED'),
          variant: '',
          machine_shape: String(nbMeta.machine_shape || ''),
          kernel_id: '',
          running: null,
          last_execution: null,
          web_url: '',
          hasNotebook: art.hasNotebook,
          hasHistory: art.hasHistory,
          mtime: art.mtime,
          ownedBy: inConv ? 'conversation' : inWs ? 'workspace' : 'history',
        };

    if (inConv) {
      conversationSessions.push(info);
    } else if (inWs) {
      workspaceSessions.push(info);
    } else if (isActive) {
      otherLiveSessions.push(info);
    } else if (art.hasNotebook || art.hasHistory) {
      historySessions.push(info);
    }
  }

  const sortSessions = (arr) =>
    arr.sort((a, b) => Number(b.active) - Number(a.active) || (b.mtime || 0) - (a.mtime || 0) || a.name.localeCompare(b.name));

  sortSessions(conversationSessions);
  sortSessions(workspaceSessions);
  sortSessions(otherLiveSessions);
  historySessions.sort((a, b) => (b.mtime || 0) - (a.mtime || 0) || a.name.localeCompare(b.name));

  const activeConv = conversationSessions.find((s) => s.active);
  const activeWs = workspaceSessions.find((s) => s.active);
  const endedConv = conversationSessions.find((s) => s.hasNotebook || s.hasHistory);
  const defaultSession = activeConv?.name || activeWs?.name || endedConv?.name || null;

  return {
    defaultSession,
    conversationSessions,
    workspaceSessions,
    otherLiveSessions,
    historySessions: historySessions.slice(0, 15),
  };
}

// ---------------------------------------------------------------------------
// Legacy Python wrapper unwrapping & notebook synthesis
// ---------------------------------------------------------------------------

function extractPythonStringAssign(code, varName) {
  const re = new RegExp(`^${varName}\\s*=\\s*(['"])([\\s\\S]*?)\\1\\s*$`, 'm');
  const m = re.exec(code);
  if (!m) return null;
  const quote = m[1];
  const body = m[2];
  // Decode basic Python escape sequences produced by repr(...)
  let out = '';
  for (let i = 0; i < body.length; i++) {
    const ch = body[i];
    if (ch !== '\\' || i + 1 >= body.length) {
      out += ch;
      continue;
    }
    const nxt = body[++i];
    if (nxt === 'n') out += '\n';
    else if (nxt === 'r') out += '\r';
    else if (nxt === 't') out += '\t';
    else if (nxt === '\\') out += '\\';
    else if (nxt === quote) out += quote;
    else if (nxt === "'" || nxt === '"') out += nxt;
    else if (nxt === 'x' && i + 2 < body.length) {
      const hex = body.slice(i + 1, i + 3);
      const cp = parseInt(hex, 16);
      if (Number.isFinite(cp)) {
        out += String.fromCharCode(cp);
        i += 2;
      } else {
        out += '\\x';
      }
    } else {
      out += '\\' + nxt;
    }
  }
  return out;
}

function normalizeSourceText(src) {
  if (Array.isArray(src)) return src.join('');
  return String(src ?? '');
}

function toSourceLines(text) {
  const s = String(text ?? '');
  if (!s) return [];
  const lines = s.match(/[^\n]*\n|[^\n]+/g);
  return lines || [];
}

function normalizeOutputs(rawOutputs) {
  if (!Array.isArray(rawOutputs)) return [];
  const out = [];
  for (const item of rawOutputs) {
    if (!item || typeof item !== 'object') continue;
    const otype = item.output_type || (item.data ? 'display_data' : item.text !== undefined ? 'stream' : 'unknown');
    if (otype === 'stream' || (!item.output_type && item.text !== undefined)) {
      out.push({
        output_type: 'stream',
        name: item.name || 'stdout',
        text: normalizeSourceText(item.text),
      });
    } else if (otype === 'display_data' || otype === 'execute_result' || item.data) {
      out.push({
        output_type: otype === 'execute_result' ? 'execute_result' : 'display_data',
        execution_count: item.execution_count ?? null,
        data: item.data && typeof item.data === 'object' ? item.data : {},
        metadata: item.metadata && typeof item.metadata === 'object' ? item.metadata : {},
      });
    } else if (otype === 'error') {
      out.push({
        output_type: 'error',
        ename: String(item.ename || 'Error'),
        evalue: String(item.evalue || ''),
        traceback: Array.isArray(item.traceback) ? item.traceback.map(String) : [],
      });
    }
  }
  return out;
}

function unwrapHistoryExecution(ev) {
  const rawCode = String(ev.code || '');
  const rawOutputs = normalizeOutputs(ev.outputs || []);
  const combinedOut = rawOutputs.map((o) => (o.output_type === 'stream' ? o.text : '')).join('');

  // Internal keepalive CPU probes
  if (combinedOut.includes('KA_CPU:') || (rawCode.includes("'/proc/stat'") && rawCode.includes('KA_CPU:'))) {
    return {
      cell_type: 'code',
      source: '# Internal keepalive CPU probe\n' + rawCode.trim(),
      outputs: rawOutputs,
      kind: 'keepalive_probe',
      internal: true,
    };
  }

  // Internal detached job launcher wrapper
  if (rawCode.includes('DETACHED_PID:') && rawCode.includes('wrapper_src')) {
    return {
      cell_type: 'code',
      source: '# Internal detached job launcher\n' + rawCode.slice(0, 600),
      outputs: rawOutputs,
      kind: 'detached_launcher',
      internal: true,
    };
  }

  // Internal directory creation or chdir helper
  if (rawCode.trim() === "import os; os.makedirs('/content', exist_ok=True); os.chdir('/content')") {
    return {
      cell_type: 'code',
      source: rawCode.trim(),
      outputs: rawOutputs,
      kind: 'init_cwd',
      internal: true,
    };
  }

  // Hardware probe
  const probeMatch = /PROBE_JSON:(\{[^\n]+\})/.exec(combinedOut);
  if (probeMatch) {
    let pretty = probeMatch[1];
    try {
      pretty = JSON.stringify(JSON.parse(probeMatch[1]), null, 2);
    } catch {
      // keep raw
    }
    return {
      cell_type: 'code',
      source: '# Hardware probe\n' + rawCode.trim(),
      outputs: [{ output_type: 'stream', name: 'stdout', text: pretty + '\n' }],
      kind: 'hardware_probe',
      internal: false,
    };
  }

  // Legacy colab_exec EXEC_META_JSON wrapper
  const metaMatch = /EXEC_META_JSON:(\{[^\n]+\})/.exec(combinedOut);
  if (metaMatch || rawCode.includes('EXEC_META_JSON:')) {
    const pyCode = extractPythonStringAssign(rawCode, 'py_code') || '';
    const cmd = extractPythonStringAssign(rawCode, 'cmd') || '';
    const workCwd = extractPythonStringAssign(rawCode, 'work_cwd') || '';
    let src = '';
    if (pyCode.trim()) {
      src = (workCwd ? `# cwd: ${workCwd}\n` : '') + pyCode;
    } else if (cmd.trim()) {
      src = `%%bash\n${workCwd ? `# cwd: ${workCwd}\n` : ''}${cmd}`;
    } else {
      src = rawCode;
    }

    let cleanOutputs = rawOutputs;
    let exitCode = 0;
    if (metaMatch) {
      try {
        const meta = JSON.parse(metaMatch[1]);
        cleanOutputs = [];
        if (meta.stdout) cleanOutputs.push({ output_type: 'stream', name: 'stdout', text: String(meta.stdout) });
        if (meta.stderr) cleanOutputs.push({ output_type: 'stream', name: 'stderr', text: String(meta.stderr) });
        exitCode = meta.exit_code ?? 0;
        if (exitCode !== 0 && exitCode != null) {
          cleanOutputs.push({
            output_type: 'error',
            ename: 'ExitCodeError',
            evalue: `Process exited with code ${exitCode}`,
            traceback: [`ExitCodeError: Process exited with code ${exitCode}`],
          });
        }
      } catch {
        // leave raw outputs
      }
    }
    return {
      cell_type: 'code',
      source: src,
      outputs: cleanOutputs,
      kind: 'exec',
      exit_code: exitCode,
      internal: false,
    };
  }

  // Standard IPython execution
  let src = rawCode;
  if (ev.source === 'piped' && !src.startsWith('!') && !src.startsWith('%%')) {
    src = '%%bash\n' + src;
  }
  return {
    cell_type: 'code',
    source: src,
    outputs: rawOutputs,
    kind: 'ipython',
    internal: false,
  };
}

function sourceFingerprint(text) {
  return String(text || '').replace(/\s+/g, ' ').trim().slice(0, 200);
}

export function notebookLocalPath(paths, session) {
  return join(paths.pluginDataDir, 'notebooks', `${safeSessionFilename(session)}.ipynb`);
}

export function buildNotebook(paths, session, { showInternal = false, runningExec = null, detachedJobs = null } = {}) {
  if (!session) {
    return { session: '', exists: false, metadata: {}, cells: [], localPath: '', localUri: '' };
  }

  const nbPath = notebookLocalPath(paths, session);
  const rawNb = readJsonCached(nbPath, null);
  const hasNbFile = Boolean(rawNb && typeof rawNb === 'object' && Array.isArray(rawNb.cells));
  const nbMeta = rawNb?.metadata && typeof rawNb.metadata === 'object' ? rawNb.metadata : {};

  const cells = [];
  const seenKinds = new Set();
  const seenFingerprints = new Set();
  const cellByJobId = new Map();
  let maxExecCount = 0;

  if (hasNbFile) {
    for (let i = 0; i < rawNb.cells.length; i++) {
      const c = rawNb.cells[i];
      if (!c || typeof c !== 'object') continue;
      const cellType = c.cell_type === 'markdown' ? 'markdown' : 'code';
      const src = normalizeSourceText(c.source);
      const cp = c.metadata?.colab_pilot && typeof c.metadata.colab_pilot === 'object' ? { ...c.metadata.colab_pilot } : {};
      const ec = cellType === 'code' && Number.isInteger(c.execution_count) ? c.execution_count : null;
      if (ec && ec > maxExecCount) maxExecCount = ec;
      if (cp.kind) seenKinds.add(cp.kind);
      seenFingerprints.add(sourceFingerprint(src));

      const normCell = {
        id: String(c.id || `nb-${i}`),
        cell_type: cellType,
        execution_count: ec,
        source: src,
        outputs: cellType === 'code' ? normalizeOutputs(c.outputs || []) : [],
        metadata: { colab_pilot: cp },
        internal: Boolean(cp.internal),
      };
      if (cp.job_id) {
        cellByJobId.set(String(cp.job_id), normCell);
      }
      cells.push(normCell);
    }
  }

  // Merge colab-cli history events not already present in .ipynb
  const histPath = join(paths.colabCliDir, 'history', `${session}.jsonl`);
  const histEvents = readJsonlCached(histPath);
  for (let i = 0; i < histEvents.length; i++) {
    const ev = histEvents[i];
    const etype = ev.event_type;
    if (etype === 'session_created' && !hasNbFile && cells.length === 0) {
      const md = [
        `# Colab Session: \`${session}\``,
        '',
        `- **Hardware:** \`${ev.accelerator || 'NONE'}\`${ev.machine_shape ? ` (${ev.machine_shape})` : ''}`,
        ev.endpoint ? `- **Endpoint:** \`${ev.endpoint}\`` : '',
        ev.timestamp ? `- **Created:** ${ev.timestamp}` : '',
      ]
        .filter(Boolean)
        .join('\n');
      cells.push({
        id: `hist-hdr-${i}`,
        cell_type: 'markdown',
        execution_count: null,
        source: md,
        outputs: [],
        metadata: { colab_pilot: { kind: 'session_header', timestamp: ev.timestamp || '', from_history: true } },
        internal: false,
      });
      continue;
    }
    if (etype !== 'execution') continue;
    const unwrapped = unwrapHistoryExecution(ev);
    if (unwrapped.kind === 'hardware_probe' && seenKinds.has('hardware_probe')) continue;
    const fp = sourceFingerprint(unwrapped.source);
    if (fp && seenFingerprints.has(fp)) continue;
    seenFingerprints.add(fp);
    maxExecCount += 1;
    cells.push({
      id: ev.cell_id ? String(ev.cell_id) : `hist-${i}`,
      cell_type: 'code',
      execution_count: maxExecCount,
      source: unwrapped.source,
      outputs: unwrapped.outputs,
      metadata: {
        colab_pilot: {
          kind: unwrapped.kind,
          exit_code: unwrapped.exit_code,
          timestamp: ev.timestamp || '',
          from_history: true,
        },
      },
      internal: unwrapped.internal,
    });
  }

  // Merge detached jobs (attach live status to matching cells or synthesize missing cells)
  const jobsList = Array.isArray(detachedJobs)
    ? detachedJobs
    : Object.values(readJsonCached(join(paths.pluginDataDir, 'detached_jobs.json'), {}) || {}).filter(
        (j) => j && typeof j === 'object' && j.session === session
      );
  jobsList.sort((a, b) => Number(a.started_at || 0) - Number(b.started_at || 0));

  for (const job of jobsList) {
    const jid = String(job.job_id || '');
    if (!jid) continue;
    const existing = cellByJobId.get(jid);
    const liveStatus = {
      job_id: jid,
      state: job.state || 'unknown',
      pid: job.pid ?? null,
      exit_code: job.exit_code ?? null,
      gpu_util: job.gpu_util ?? null,
      vram_used: job.vram_used ?? null,
      cpu_pct: job.cpu_pct ?? null,
      log_path: job.log_path || null,
      drive_sync_dest: job.drive_sync_dest || null,
      tail_line: job.tail_line || '',
      live_tail: job.live_tail || '',
    };
    if (existing) {
      existing.metadata.colab_pilot.jobStatus = liveStatus;
      if (job.live_tail) {
        existing.outputs = [{ output_type: 'stream', name: 'stdout', text: String(job.live_tail) }];
      }
    } else {
      maxExecCount += 1;
      const lines = [`# Detached job: ${jid} (${job.script_name || 'job'})`];
      if (job.cwd) lines.push(`# cwd: ${job.cwd}`);
      if (job.remote_script) lines.push(`# remote_script: ${job.remote_script}`);
      if (job.log_path) lines.push(`# log: ${job.log_path}`);
      if (job.drive_sync_dest) lines.push(`# drive_sync_dest: ${job.drive_sync_dest}`);
      const outText = job.live_tail || (job.tail_line ? `${job.tail_line}\n` : `State: ${job.state}\n`);
      cells.push({
        id: `job-${jid}`,
        cell_type: 'code',
        execution_count: maxExecCount,
        source: lines.join('\n') + '\n',
        outputs: [{ output_type: 'stream', name: 'stdout', text: outText }],
        metadata: {
          colab_pilot: {
            kind: 'detached_job',
            job_id: jid,
            state: job.state,
            jobStatus: liveStatus,
            timestamp: job.started_at ? new Date(Number(job.started_at) * 1000).toISOString() : '',
          },
        },
        internal: false,
      });
    }
  }

  // Merge active/recent interactive sidecar execution
  if (runningExec && runningExec.session === session) {
    const match = runningExec.cellId ? cells.find((c) => c.id === runningExec.cellId) : null;
    const isRunning = runningExec.status === 'running';
    if (match) {
      if (isRunning || runningExec.outputs.length > 0) {
        match.outputs = normalizeOutputs(runningExec.outputs);
      }
      if (isRunning) {
        match.execution_count = '*';
      }
      match.metadata.colab_pilot.liveStatus = runningExec.status;
    } else if (isRunning) {
      cells.push({
        id: runningExec.cellId || `exec-${runningExec.execId}`,
        cell_type: 'code',
        execution_count: '*',
        source: runningExec.code,
        outputs: normalizeOutputs(runningExec.outputs),
        metadata: {
          colab_pilot: {
            kind: 'ipython',
            liveStatus: 'running',
            execId: runningExec.execId,
            timestamp: runningExec.startedAt,
          },
        },
        internal: false,
      });
    }
  }

  const visibleCells = showInternal ? cells : cells.filter((c) => !c.internal);
  const localExists = existsSync(nbPath);

  return {
    session,
    exists: localExists || cells.length > 0,
    localExists,
    localPath: localExists ? nbPath : '',
    localUri: localExists ? pathToFileURL(nbPath).href : '',
    remotePath: nbMeta?.colab_pilot?.remote_path || `/content/${safeSessionFilename(session)}.ipynb`,
    metadata: nbMeta,
    totalCells: cells.length,
    internalCount: cells.filter((c) => c.internal).length,
    cells: visibleCells,
  };
}

function buildNbformatPayload(paths, session, opts = {}) {
  const built = buildNotebook(paths, session, { showInternal: Boolean(opts.showInternal) });
  const existing = readJsonCached(notebookLocalPath(paths, session), null);
  const meta = existing?.metadata && typeof existing.metadata === 'object'
    ? JSON.parse(JSON.stringify(existing.metadata))
    : {
        kernelspec: { display_name: 'Python 3 (Google Colab)', language: 'python', name: 'python3' },
        language_info: { name: 'python', version: '3' },
        colab_pilot: { session, remote_path: `/content/${safeSessionFilename(session)}.ipynb` },
      };

  const nbCells = built.cells.map((c) => {
    const out = {
      id: c.id || randomUUID().slice(0, 12),
      cell_type: c.cell_type === 'markdown' ? 'markdown' : 'code',
      metadata: c.metadata || {},
      source: toSourceLines(c.source),
    };
    if (out.cell_type === 'code') {
      out.execution_count = Number.isInteger(c.execution_count) ? c.execution_count : null;
      out.outputs = (c.outputs || []).map((o) => {
        if (o.output_type === 'stream') {
          return { output_type: 'stream', name: o.name || 'stdout', text: toSourceLines(o.text) };
        }
        return o;
      });
    }
    return out;
  });

  return {
    nbformat: 4,
    nbformat_minor: 5,
    metadata: meta,
    cells: nbCells,
  };
}

export function exportNotebookJson(paths, session, opts = {}) {
  return buildNbformatPayload(paths, session, opts);
}

function loadOrCreateDiskNotebook(paths, session) {
  const nbPath = notebookLocalPath(paths, session);
  const existing = readJsonCached(nbPath, null);
  if (existing && typeof existing === 'object' && Array.isArray(existing.cells)) {
    return existing;
  }
  const sessionMeta = getRawSessionMeta(paths, session);
  const nowIso = new Date().toISOString();
  return {
    nbformat: 4,
    nbformat_minor: 5,
    metadata: {
      kernelspec: { display_name: 'Python 3 (Google Colab)', language: 'python', name: 'python3' },
      language_info: { name: 'python', version: '3' },
      colab_pilot: {
        session,
        endpoint: String(sessionMeta?.endpoint || ''),
        accelerator: String(sessionMeta?.accelerator || ''),
        machine_shape: String(sessionMeta?.machine_shape || ''),
        remote_path: `/content/${safeSessionFilename(session)}.ipynb`,
        created_at: nowIso,
        updated_at: nowIso,
      },
    },
    cells: [],
  };
}

export async function mutateNotebookCell(paths, session, { action, cellId, cellType = 'code', source = '', index = -1 } = {}) {
  if (!session) throw new Error('session is required');
  const nbPath = notebookLocalPath(paths, session);
  const nb = loadOrCreateDiskNotebook(paths, session);
  const nowIso = new Date().toISOString();
  nb.metadata = nb.metadata || {};
  nb.metadata.colab_pilot = { ...(nb.metadata.colab_pilot || {}), session, updated_at: nowIso };

  if (action === 'add') {
    const ct = cellType === 'markdown' ? 'markdown' : 'code';
    const cell = {
      id: cellId || randomUUID().slice(0, 12),
      cell_type: ct,
      metadata: { colab_pilot: { kind: ct === 'markdown' ? 'markdown' : 'ipython', timestamp: nowIso } },
      source: toSourceLines(source),
    };
    if (ct === 'code') {
      cell.execution_count = null;
      cell.outputs = [];
    }
    if (Number.isInteger(index) && index >= 0 && index <= nb.cells.length) {
      nb.cells.splice(index, 0, cell);
    } else {
      nb.cells.push(cell);
    }
  } else if (action === 'update') {
    const idx = nb.cells.findIndex((c) => c && c.id === cellId);
    if (idx < 0) throw new Error(`Cell not found: ${cellId}`);
    nb.cells[idx].source = toSourceLines(source);
    if (cellType === 'markdown' || cellType === 'code') {
      nb.cells[idx].cell_type = cellType;
      if (cellType === 'code') {
        nb.cells[idx].execution_count ??= null;
        nb.cells[idx].outputs ??= [];
      } else {
        delete nb.cells[idx].execution_count;
        delete nb.cells[idx].outputs;
      }
    }
  } else if (action === 'delete') {
    const idx = nb.cells.findIndex((c) => c && c.id === cellId);
    if (idx >= 0) nb.cells.splice(idx, 1);
  } else if (action === 'clear_outputs') {
    for (const c of nb.cells) {
      if (c && c.cell_type === 'code' && (!cellId || c.id === cellId)) {
        c.outputs = [];
        c.execution_count = null;
      }
    }
  } else {
    throw new Error(`Unsupported notebook cell action: ${action}`);
  }

  writeJsonAtomic(nbPath, nb);
  const rawMeta = getRawSessionMeta(paths, session);
  if (rawMeta) {
    uploadRemoteNotebook(rawMeta, `/content/${safeSessionFilename(session)}.ipynb`, nb).catch(() => {});
  }
  return { ok: true, localPath: nbPath, localUri: pathToFileURL(nbPath).href, cellCount: nb.cells.length };
}

// ---------------------------------------------------------------------------
// Colab Runtime Proxy REST Client (token stays on server only)
// ---------------------------------------------------------------------------

function proxyHeaders(token, extra = {}) {
  return {
    'X-Colab-Runtime-Proxy-Token': String(token || ''),
    'X-Colab-Client-Agent': 'colab-cli',
    Accept: 'application/json',
    ...extra,
  };
}

async function fetchProxyJson(proxyUrl, token, pathAndQuery, { method = 'GET', body = undefined, timeoutMs = 2200 } = {}) {
  const url = `${String(proxyUrl || '').replace(/\/+$/, '')}${pathAndQuery}`;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const init = {
      method,
      headers: proxyHeaders(token, body !== undefined ? { 'Content-Type': 'application/json' } : {}),
      signal: controller.signal,
    };
    if (body !== undefined) init.body = JSON.stringify(body);
    const res = await fetch(url, init);
    const text = await res.text();
    if (!res.ok) {
      const err = new Error(`Proxy ${method} ${pathAndQuery} failed (${res.status})`);
      err.status = res.status;
      throw err;
    }
    const clean = text.trimStart().startsWith(")]}'") ? text.trimStart().slice(4).trimStart() : text;
    return clean.trim() ? JSON.parse(clean) : {};
  } finally {
    clearTimeout(timer);
  }
}

export function parseColabResources(data, kernels) {
  const out = {};
  if (data && typeof data === 'object') {
    const mem = data.memory && typeof data.memory === 'object' ? data.memory : {};
    const memTot = Number(mem.totalBytes || 0);
    const memFree = Number(mem.freeBytes || 0);
    if (memTot > 0) {
      const used = Math.max(0, memTot - memFree);
      out.ram_total_gb = Math.round((memTot / 1024 ** 3) * 10) / 10;
      out.ram_used_gb = Math.round((used / 1024 ** 3) * 10) / 10;
      out.ram_pct = Math.round(((used * 100) / memTot) * 10) / 10;
    }
    const gpus = Array.isArray(data.gpus) ? data.gpus : [];
    if (gpus.length && gpus[0] && typeof gpus[0] === 'object') {
      const g = gpus[0];
      const rawGu = Number(g.gpuUtilization || 0);
      const guPct = rawGu > 1.0 ? rawGu : rawGu * 100.0;
      const vUsed = Number(g.memoryUsedBytes || 0);
      const vTot = Number(g.memoryTotalBytes || 0);
      out.gpu_name = g.name || null;
      out.gpu_util_pct = Math.round(Math.min(100, Math.max(0, guPct)) * 10) / 10;
      if (vTot > 0) {
        out.vram_total_gb = Math.round((vTot / 1024 ** 3) * 10) / 10;
        out.vram_used_gb = Math.round((Math.max(0, vUsed) / 1024 ** 3) * 10) / 10;
        out.vram_pct = Math.round(((Math.max(0, vUsed) * 100) / vTot) * 10) / 10;
      }
    }
    const disks = Array.isArray(data.disks) ? data.disks : [];
    let fsObj = null;
    for (const d of disks) {
      if (d?.filesystem?.label === 'kernel') {
        fsObj = d.filesystem;
        break;
      }
    }
    if (!fsObj && disks[0]?.filesystem) fsObj = disks[0].filesystem;
    if (fsObj) {
      const dTot = Number(fsObj.totalBytes || 0);
      const dUsed = Number(fsObj.usedBytes || 0);
      if (dTot > 0) {
        out.disk_total_gb = Math.round((dTot / 1024 ** 3) * 10) / 10;
        out.disk_used_gb = Math.round((Math.max(0, dUsed) / 1024 ** 3) * 10) / 10;
        out.disk_pct = Math.round(((Math.max(0, dUsed) * 100) / dTot) * 10) / 10;
      }
    }
  }

  let kernel = { id: '', state: 'unknown', connections: 0, count: 0 };
  if (Array.isArray(kernels)) {
    const busy = kernels.some((k) => k && k.execution_state === 'busy');
    const first = kernels[0] || {};
    kernel = {
      id: String(first.id || ''),
      name: String(first.name || 'python3'),
      state: kernels.length ? (busy ? 'busy' : String(first.execution_state || 'idle')) : 'none',
      connections: Number(first.connections || 0),
      last_activity: first.last_activity || null,
      count: kernels.length,
    };
  }
  return { telemetry: out, kernel };
}

export async function fetchRuntimeTelemetry(sessionMeta, { force = false } = {}) {
  if (!sessionMeta?.url || !sessionMeta?.token) {
    return { telemetry: {}, kernel: { state: 'offline' }, reachable: false };
  }
  const cacheKey = sessionMeta.endpoint || sessionMeta.url;
  const hit = telemetryCache.get(cacheKey);
  if (!force && hit && Date.now() - hit.at < TELEMETRY_TTL_MS) {
    return hit.data;
  }
  const [resRes, kernRes] = await Promise.allSettled([
    fetchProxyJson(sessionMeta.url, sessionMeta.token, '/api/colab/resources', { timeoutMs: 2200 }),
    fetchProxyJson(sessionMeta.url, sessionMeta.token, '/api/kernels', { timeoutMs: 2200 }),
  ]);
  const reachable = resRes.status === 'fulfilled' || kernRes.status === 'fulfilled';
  const parsed = parseColabResources(
    resRes.status === 'fulfilled' ? resRes.value : null,
    kernRes.status === 'fulfilled' ? kernRes.value : null
  );
  if (!reachable) parsed.kernel.state = 'unreachable';
  const result = { ...parsed, reachable };
  telemetryCache.set(cacheKey, { at: Date.now(), data: result });
  return result;
}

function normalizeRelContentsPath(remotePath) {
  const p = String(remotePath || '').trim();
  if (!p || p === '/content' || p === '/content/' || p === 'content' || p === 'content/' || p === '.') {
    return 'content';
  }
  if (p.startsWith('/content/')) return 'content/' + p.slice('/content/'.length).replace(/^\/+|\/+$/g, '');
  if (p.startsWith('content/')) return p.replace(/\/+$/g, '');
  if (!p.startsWith('/')) return 'content/' + p.replace(/^\/+|\/+$/g, '');
  return null;
}

function encodeContentsUrlPath(rel) {
  return rel
    .split('/')
    .map((seg) => encodeURIComponent(seg))
    .join('/');
}

export async function listRemoteContents(sessionMeta, remotePath = 'content') {
  if (!sessionMeta?.url || !sessionMeta?.token) {
    throw new Error('Session proxy URL/token unavailable');
  }
  const rel = normalizeRelContentsPath(remotePath);
  if (!rel) throw new Error(`Only /content paths are accessible via Jupyter REST (got ${remotePath})`);
  const encoded = encodeContentsUrlPath(rel);
  const data = await fetchProxyJson(sessionMeta.url, sessionMeta.token, `/api/contents/${encoded}?content=1&authuser=0`, {
    timeoutMs: 4000,
  });

  if (data.type === 'directory') {
    const entries = Array.isArray(data.content)
      ? data.content
          .map((item) => ({
            name: String(item.name || ''),
            path: '/' + String(item.path || '').replace(/^\/+/, ''),
            type: String(item.type || 'file'),
            size: item.size ?? null,
            last_modified: item.last_modified || null,
          }))
          .sort((a, b) => {
            const ad = a.type === 'directory' ? 0 : 1;
            const bd = b.type === 'directory' ? 0 : 1;
            if (ad !== bd) return ad - bd;
            const an = a.name.endsWith('.ipynb') ? 0 : 1;
            const bn = b.name.endsWith('.ipynb') ? 0 : 1;
            if (an !== bn) return an - bn;
            return a.name.localeCompare(b.name);
          })
      : [];
    return { type: 'directory', path: '/' + rel, name: data.name || basename(rel), entries };
  }

  const fmt = data.format;
  const name = String(data.name || basename(rel));
  if (data.type === 'notebook' || (fmt === 'json' && name.endsWith('.ipynb'))) {
    const nb = data.content && typeof data.content === 'object' ? data.content : {};
    const cells = Array.isArray(nb.cells)
      ? nb.cells.map((c, idx) => ({
          id: String(c.id || `remote-${idx}`),
          cell_type: c.cell_type === 'markdown' ? 'markdown' : 'code',
          execution_count: c.execution_count ?? null,
          source: normalizeSourceText(c.source),
          outputs: c.cell_type === 'code' ? normalizeOutputs(c.outputs || []) : [],
          metadata: c.metadata || {},
        }))
      : [];
    return { type: 'notebook', path: '/' + rel, name, size: data.size ?? null, last_modified: data.last_modified || null, metadata: nb.metadata || {}, cells };
  }

  const ext = (name.match(/\.[a-z0-9]+$/i)?.[0] || '').toLowerCase();
  const imgMime = { '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp', '.gif': 'image/gif' }[ext];
  if (fmt === 'base64') {
    const b64 = String(data.content || '');
    const buf = Buffer.from(b64, 'base64');
    if (imgMime && buf.length <= MAX_IMAGE_PREVIEW_BYTES) {
      return { type: 'image', path: '/' + rel, name, mime: imgMime, size: buf.length, dataUri: `data:${imgMime};base64,${b64}` };
    }
    const textPreview = buf.subarray(0, MAX_PREVIEW_BYTES).toString('utf-8');
    return {
      type: 'file',
      path: '/' + rel,
      name,
      size: buf.length,
      truncated: buf.length > MAX_PREVIEW_BYTES,
      content: textPreview,
    };
  }

  const rawText = fmt === 'json' ? JSON.stringify(data.content, null, 2) : String(data.content ?? '');
  return {
    type: 'file',
    path: '/' + rel,
    name,
    size: data.size ?? rawText.length,
    truncated: rawText.length > MAX_PREVIEW_BYTES,
    content: rawText.slice(0, MAX_PREVIEW_BYTES),
  };
}

export async function listRemoteNotebooks(sessionMeta, { force = false } = {}) {
  if (!sessionMeta?.url || !sessionMeta?.token) return [];
  const key = sessionMeta.endpoint || sessionMeta.url;
  const hit = remoteNbCache.get(key);
  if (!force && hit && Date.now() - hit.at < REMOTE_NB_LIST_TTL_MS) {
    return hit.list;
  }
  try {
    const dir = await listRemoteContents(sessionMeta, 'content');
    const nbs = (dir.entries || []).filter((e) => e.type === 'notebook' || (e.type === 'file' && e.name.endsWith('.ipynb')));
    remoteNbCache.set(key, { at: Date.now(), list: nbs });
    return nbs;
  } catch {
    return hit?.list || [];
  }
}

export async function uploadRemoteNotebook(sessionMeta, remotePath, nbObj) {
  if (!sessionMeta?.url || !sessionMeta?.token) return false;
  const rel = normalizeRelContentsPath(remotePath);
  if (!rel) return false;
  const encoded = encodeContentsUrlPath(rel);
  const payload = {
    name: basename(rel),
    path: rel,
    type: 'notebook',
    format: 'json',
    content: nbObj,
  };
  await fetchProxyJson(sessionMeta.url, sessionMeta.token, `/api/contents/${encoded}?authuser=0`, {
    method: 'PUT',
    body: payload,
    timeoutMs: 4000,
  });
  return true;
}

export async function fetchDetachedJobTail(sessionMeta, job, { force = false } = {}) {
  if (!sessionMeta?.url || !sessionMeta?.token || !job?.job_id) return null;
  const jid = String(job.job_id);
  const key = `${sessionMeta.endpoint || sessionMeta.name}:${jid}`;
  const hit = jobTailCache.get(key);
  if (!force && hit && Date.now() - hit.at < JOB_TAIL_TTL_MS) {
    return hit.data;
  }
  const baseDir = String(job.remote_dir || `/content/.colab_jobs/${jid}`);
  const [stRes, tailRes] = await Promise.allSettled([
    listRemoteContents(sessionMeta, `${baseDir}/status.json`),
    listRemoteContents(sessionMeta, `${baseDir}/tail.txt`),
  ]);
  const out = {};
  if (stRes.status === 'fulfilled' && stRes.value?.content) {
    try {
      const parsed = JSON.parse(stRes.value.content);
      if (parsed && typeof parsed === 'object') Object.assign(out, parsed);
    } catch {
      // ignore
    }
  }
  if (tailRes.status === 'fulfilled' && typeof tailRes.value?.content === 'string') {
    out.live_tail = tailRes.value.content;
  }
  const result = Object.keys(out).length ? out : null;
  jobTailCache.set(key, { at: Date.now(), data: result });
  return result;
}

async function resolveKernelId(sessionMeta) {
  let kid = String(sessionMeta.kernel_id || '').trim();
  if (kid) return kid;
  const list = await fetchProxyJson(sessionMeta.url, sessionMeta.token, '/api/kernels', { timeoutMs: 3000 });
  if (Array.isArray(list) && list.length && list[0]?.id) {
    return String(list[0].id);
  }
  const created = await fetchProxyJson(sessionMeta.url, sessionMeta.token, '/api/kernels', {
    method: 'POST',
    body: { name: 'python3' },
    timeoutMs: 5000,
  });
  return String(created?.id || '');
}

export async function interruptKernel(sessionMeta) {
  if (!sessionMeta?.url || !sessionMeta?.token) throw new Error('Session proxy unavailable');
  const kid = await resolveKernelId(sessionMeta);
  if (!kid) throw new Error('No active kernel to interrupt');
  await fetchProxyJson(sessionMeta.url, sessionMeta.token, `/api/kernels/${encodeURIComponent(kid)}/interrupt`, {
    method: 'POST',
    body: {},
    timeoutMs: 4000,
  });
  telemetryCache.delete(sessionMeta.endpoint || sessionMeta.url);
  return { ok: true, kernel_id: kid, action: 'interrupt' };
}

export async function restartKernel(paths, session, sessionMeta) {
  if (!sessionMeta?.url || !sessionMeta?.token) throw new Error('Session proxy unavailable');
  const kid = await resolveKernelId(sessionMeta);
  if (!kid) throw new Error('No active kernel to restart');
  await fetchProxyJson(sessionMeta.url, sessionMeta.token, `/api/kernels/${encodeURIComponent(kid)}/restart`, {
    method: 'POST',
    body: {},
    timeoutMs: 10000,
  });
  telemetryCache.delete(sessionMeta.endpoint || sessionMeta.url);

  // Record restart event in notebook
  try {
    const nbPath = notebookLocalPath(paths, session);
    const nb = loadOrCreateDiskNotebook(paths, session);
    const nowIso = new Date().toISOString();
    nb.cells.push({
      id: randomUUID().slice(0, 12),
      cell_type: 'markdown',
      metadata: { colab_pilot: { kind: 'kernel_event', event: 'restart_kernel', timestamp: nowIso } },
      source: [`**Kernel Event (\`restart_kernel\`):** Kernel \`${kid.slice(0, 8)}\` restarted from Sidecar UI.\n`],
    });
    nb.metadata.colab_pilot.updated_at = nowIso;
    writeJsonAtomic(nbPath, nb);
  } catch {
    // non-fatal
  }

  return { ok: true, kernel_id: kid, action: 'restart' };
}

// ---------------------------------------------------------------------------
// Short-lived Interactive IPython Kernel Execution over Jupyter WebSocket
// ---------------------------------------------------------------------------

function decodeJupyterWsMessage(raw) {
  if (typeof raw === 'string') {
    return JSON.parse(raw);
  }
  const buf = raw instanceof ArrayBuffer ? Buffer.from(raw) : Buffer.isBuffer(raw) ? raw : Buffer.from(raw);
  if (buf.length < 8) return null;
  const nbufs = buf.readUInt32BE(0);
  if (nbufs < 2 || 4 * (nbufs + 1) > buf.length) return null;
  const offsets = [];
  for (let i = 0; i < nbufs; i++) {
    offsets.push(buf.readUInt32BE(4 * (i + 1)));
  }
  const jsonStart = offsets[0];
  const jsonStop = offsets[1];
  if (jsonStart < 0 || jsonStop < jsonStart || jsonStop > buf.length) return null;
  return JSON.parse(buf.subarray(jsonStart, jsonStop).toString('utf-8'));
}

function appendStreamOutput(outputs, streamName, textChunk) {
  const chunk = String(textChunk || '');
  if (!chunk) return;
  const last = outputs[outputs.length - 1];
  if (last && last.output_type === 'stream' && last.name === streamName) {
    let combined = last.text + chunk;
    // Handle carriage return progress bars cleanly
    if (combined.includes('\r')) {
      const lines = combined.split('\n');
      combined = lines
        .map((ln) => {
          if (!ln.includes('\r')) return ln;
          const parts = ln.split('\r');
          // Keep last non-empty segment unless trailing \r followed by nothing
          for (let i = parts.length - 1; i >= 0; i--) {
            if (parts[i].length > 0) return parts[i];
          }
          return '';
        })
        .join('\n');
    }
    last.text = combined;
  } else {
    outputs.push({ output_type: 'stream', name: streamName, text: chunk });
  }
}

function persistExecutedCell(paths, session, execRec) {
  try {
    const nbPath = notebookLocalPath(paths, session);
    const nb = loadOrCreateDiskNotebook(paths, session);
    const nowIso = new Date().toISOString();
    nb.metadata = nb.metadata || {};
    nb.metadata.colab_pilot = { ...(nb.metadata.colab_pilot || {}), session, updated_at: nowIso };

    let maxEc = 0;
    for (const c of nb.cells) {
      if (c && Number.isInteger(c.execution_count)) maxEc = Math.max(maxEc, c.execution_count);
    }
    const ec = Number.isInteger(execRec.executionCount) ? execRec.executionCount : maxEc + 1;

    const nbOutputs = normalizeOutputs(execRec.outputs).map((o) =>
      o.output_type === 'stream' ? { output_type: 'stream', name: o.name || 'stdout', text: toSourceLines(o.text) } : o
    );

    const existingIdx = execRec.cellId ? nb.cells.findIndex((c) => c && c.id === execRec.cellId) : -1;
    if (existingIdx >= 0) {
      nb.cells[existingIdx].cell_type = 'code';
      nb.cells[existingIdx].source = toSourceLines(execRec.code);
      nb.cells[existingIdx].execution_count = ec;
      nb.cells[existingIdx].outputs = nbOutputs;
      nb.cells[existingIdx].metadata = nb.cells[existingIdx].metadata || {};
      nb.cells[existingIdx].metadata.colab_pilot = {
        ...(nb.cells[existingIdx].metadata.colab_pilot || {}),
        kind: 'ipython',
        updated_at: nowIso,
      };
    } else {
      nb.cells.push({
        id: execRec.cellId || randomUUID().slice(0, 12),
        cell_type: 'code',
        execution_count: ec,
        metadata: { colab_pilot: { kind: 'ipython', timestamp: execRec.startedAt, updated_at: nowIso } },
        source: toSourceLines(execRec.code),
        outputs: nbOutputs,
      });
    }

    writeJsonAtomic(nbPath, nb);
    const rawMeta = getRawSessionMeta(paths, session);
    if (rawMeta) {
      uploadRemoteNotebook(rawMeta, `/content/${safeSessionFilename(session)}.ipynb`, nb).catch(() => {});
    }
  } catch {
    // non-fatal
  }
}

export function getRunningExecution(session) {
  if (!session) return null;
  const active = activeExecs.get(session);
  if (active) return active;
  const done = execHistoryDone.get(session);
  if (done && Date.now() - done.finishedAtMs < 5000) return done;
  return null;
}

export async function startKernelExecution(paths, session, code, { cellId = '' } = {}) {
  if (!session) throw new Error('session is required');
  const src = String(code ?? '');
  if (!src.trim()) throw new Error('code must not be empty');
  const existing = activeExecs.get(session);
  if (existing && existing.status === 'running') {
    throw new Error(`An interactive execution is already running on session "${session}"`);
  }

  const sessionMeta = getRawSessionMeta(paths, session);
  if (!sessionMeta?.url || !sessionMeta?.token) {
    throw new Error(`Session "${session}" is not active or missing proxy credentials`);
  }

  const kernelId = await resolveKernelId(sessionMeta);
  if (!kernelId) {
    throw new Error(`Could not resolve or start a kernel for session "${session}"`);
  }

  const execId = randomUUID().slice(0, 12);
  const resolvedCellId = cellId || `cell-${execId}`;
  const execRec = {
    execId,
    cellId: resolvedCellId,
    session,
    code: src,
    status: 'running',
    executionCount: null,
    outputs: [],
    error: '',
    startedAt: new Date().toISOString(),
    finishedAtMs: 0,
  };
  activeExecs.set(session, execRec);

  const wsBase = String(sessionMeta.url).replace(/\/+$/, '').replace(/^http:/i, 'ws:').replace(/^https:/i, 'wss:');
  const jupyterSid = String(sessionMeta.session_id || randomUUID());
  const msgId = randomUUID();
  const wsUrl =
    `${wsBase}/api/kernels/${encodeURIComponent(kernelId)}/channels` +
    `?session_id=${encodeURIComponent(jupyterSid)}` +
    `&colab-runtime-proxy-token=${encodeURIComponent(sessionMeta.token)}`;

  const donePromise = new Promise((resolve) => {
    let ws;
    let settled = false;
    let gotIdle = false;
    let gotReply = false;
    let idleGraceTimer = null;
    let hardTimer = null;

    const finish = (finalStatus, errText = '') => {
      if (settled) return;
      settled = true;
      if (idleGraceTimer) clearTimeout(idleGraceTimer);
      if (hardTimer) clearTimeout(hardTimer);
      execRec.status = finalStatus;
      execRec.error = errText;
      execRec.finishedAtMs = Date.now();
      if (errText && !execRec.outputs.some((o) => o.output_type === 'error')) {
        execRec.outputs.push({
          output_type: 'error',
          ename: 'ExecutionError',
          evalue: errText,
          traceback: [errText],
        });
      }
      persistExecutedCell(paths, session, execRec);
      activeExecs.delete(session);
      execHistoryDone.set(session, execRec);
      telemetryCache.delete(sessionMeta.endpoint || sessionMeta.url);
      try {
        if (ws && ws.readyState === WebSocket.OPEN) ws.close(1000, 'done');
        else if (ws && ws.readyState === WebSocket.CONNECTING) ws.close();
      } catch {
        // ignore close errors
      }
      resolve(execRec);
    };

    hardTimer = setTimeout(() => {
      finish('error', `Timed out after ${EXEC_TIMEOUT_MS / 1000}s waiting for kernel reply`);
    }, EXEC_TIMEOUT_MS);

    try {
      ws = new WebSocket(wsUrl, {
        headers: {
          'X-Colab-Runtime-Proxy-Token': String(sessionMeta.token),
          'X-Colab-Client-Agent': 'colab-cli',
        },
      });
    } catch {
      ws = new WebSocket(wsUrl);
    }
    ws.binaryType = 'arraybuffer';

    ws.addEventListener('open', () => {
      const req = {
        channel: 'shell',
        header: {
          msg_id: msgId,
          username: 'colab-pilot',
          session: jupyterSid,
          date: new Date().toISOString(),
          msg_type: 'execute_request',
          version: '5.3',
        },
        parent_header: {},
        metadata: {},
        content: {
          code: src,
          silent: false,
          store_history: true,
          user_expressions: {},
          allow_stdin: false,
          stop_on_error: true,
        },
      };
      ws.send(JSON.stringify(req));
    });

    ws.addEventListener('message', (event) => {
      let msg;
      try {
        const payload = event.data instanceof Blob ? null : event.data;
        if (!payload) return;
        msg = decodeJupyterWsMessage(payload);
      } catch {
        return;
      }
      if (!msg || typeof msg !== 'object') return;
      const parentId = msg.parent_header?.msg_id;
      const mtype = msg.msg_type || msg.header?.msg_type;
      const content = msg.content && typeof msg.content === 'object' ? msg.content : {};

      if (mtype === 'status' && (content.execution_state === 'dead' || content.execution_state === 'restarting')) {
        finish('error', `Kernel ${content.execution_state} during execution`);
        return;
      }

      if (parentId !== msgId) return;

      if (mtype === 'stream') {
        appendStreamOutput(execRec.outputs, content.name || 'stdout', content.text || '');
      } else if (mtype === 'display_data' || mtype === 'execute_result' || mtype === 'update_display_data') {
        if (Number.isInteger(content.execution_count)) {
          execRec.executionCount = content.execution_count;
        }
        const outObj = {
          output_type: mtype === 'execute_result' ? 'execute_result' : 'display_data',
          execution_count: content.execution_count ?? null,
          data: content.data || {},
          metadata: content.metadata || {},
        };
        if (mtype === 'update_display_data' && content.transient?.display_id) {
          const prevIdx = execRec.outputs.findIndex((o) => o.display_id === content.transient.display_id);
          outObj.display_id = content.transient.display_id;
          if (prevIdx >= 0) execRec.outputs[prevIdx] = outObj;
          else execRec.outputs.push(outObj);
        } else {
          if (content.transient?.display_id) outObj.display_id = content.transient.display_id;
          execRec.outputs.push(outObj);
        }
      } else if (mtype === 'clear_output') {
        execRec.outputs = [];
      } else if (mtype === 'error') {
        execRec.outputs.push({
          output_type: 'error',
          ename: String(content.ename || 'Error'),
          evalue: String(content.evalue || ''),
          traceback: Array.isArray(content.traceback) ? content.traceback.map(String) : [],
        });
      } else if (mtype === 'execute_input') {
        if (Number.isInteger(content.execution_count)) {
          execRec.executionCount = content.execution_count;
        }
      } else if (mtype === 'status' && content.execution_state === 'idle') {
        gotIdle = true;
        if (gotReply) finish('completed');
        else if (!idleGraceTimer) {
          idleGraceTimer = setTimeout(() => finish('completed'), 500);
        }
      } else if (mtype === 'execute_reply') {
        gotReply = true;
        if (Number.isInteger(content.execution_count)) {
          execRec.executionCount = content.execution_count;
        }
        const status = content.status === 'error' ? 'error' : 'completed';
        if (gotIdle) finish(status);
        else if (!idleGraceTimer) {
          idleGraceTimer = setTimeout(() => finish(status), 300);
        }
      }
    });

    ws.addEventListener('error', () => {
      finish('error', 'WebSocket connection to remote Jupyter kernel failed');
    });

    ws.addEventListener('close', () => {
      if (!settled) {
        finish(gotIdle || gotReply ? 'completed' : 'error', gotIdle || gotReply ? '' : 'Kernel WebSocket closed unexpectedly');
      }
    });
  });

  return { execId, cellId: resolvedCellId, donePromise, execRec };
}

// ---------------------------------------------------------------------------
// Fleet Summary
// ---------------------------------------------------------------------------

export function readFleetSummary(paths) {
  const usage = readJsonCached(join(paths.pluginDataDir, 'usage_cache.json'), {}) || {};
  const rawSessions = readJsonCached(join(paths.colabCliDir, 'sessions.json'), {}) || {};
  const leases = readJsonCached(join(paths.pluginDataDir, 'kept_sessions.json'), {}) || {};
  const detached = readJsonCached(join(paths.pluginDataDir, 'detached_jobs.json'), {}) || {};
  const vmTelemetry = readJsonCached(join(paths.pluginDataDir, 'vm_telemetry.json'), {}) || {};
  const transfers = readJsonCached(join(paths.pluginDataDir, 'transfer_jobs.json'), {}) || {};
  const allocs = readJsonCached(join(paths.pluginDataDir, 'alloc_jobs.json'), {}) || {};

  const nowSec = Date.now() / 1000;
  const sessions = Object.entries(rawSessions)
    .filter(([, v]) => v && typeof v === 'object')
    .map(([name, meta]) => {
      const lease = leases[name];
      const leaseMin = lease && Number(lease.expires_at) > nowSec ? Math.round((Number(lease.expires_at) - nowSec) / 60) : null;
      const cpuRec = vmTelemetry[name] && typeof vmTelemetry[name] === 'object' ? vmTelemetry[name] : null;
      return redactSessionMeta(name, meta, {
        lease_expires_in_min: leaseMin,
        cpu_pct: cpuRec?.cpu_pct ?? null,
        load_1m: cpuRec?.load_1m ?? null,
      });
    });

  const jobs = Object.values(detached)
    .filter((j) => j && typeof j === 'object')
    .sort((a, b) => Number(b.started_at || 0) - Number(a.started_at || 0))
    .slice(0, 20);

  const activeTransfers = Object.values(transfers)
    .filter((t) => t && typeof t === 'object' && (t.state === 'running' || t.state === 'starting'))
    .slice(0, 10);

  const activeAllocs = Object.values(allocs)
    .filter((a) => a && typeof a === 'object' && a.state === 'running')
    .slice(0, 10);

  return {
    usage: {
      balance: Number(usage.balance ?? 0),
      rate_hourly: Number(usage.rate_hourly ?? 0),
      active_assignments: Number(usage.active_assignments ?? sessions.length),
      stale: Boolean(usage.stale),
    },
    sessions,
    jobs,
    activeTransfers,
    activeAllocs,
  };
}
