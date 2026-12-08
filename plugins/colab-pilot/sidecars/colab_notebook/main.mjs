/**
 * Colab Notebook Sidecar Backend.
 *
 * Serves the interactive IPython notebook viewer & runner in Antigravity's
 * auxiliary (side) pane. Talks directly to local Colab Pilot state,
 * colab-cli history logs, and the active Colab VM's Jupyter REST/WebSocket
 * endpoints without spawning the `colab` CLI or leaking proxy tokens to the UI.
 */

import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { Response, SidecarApp } from 'sidecar_sdk';
import {
  buildNotebook,
  exportNotebookJson,
  fetchDetachedJobTail,
  fetchRuntimeTelemetry,
  getRawSessionMeta,
  getRunningExecution,
  interruptKernel,
  listRemoteContents,
  listRemoteNotebooks,
  mutateNotebookCell,
  notebookLocalPath,
  readFleetSummary,
  resolvePaths,
  resolveSessions,
  restartKernel,
  safeSessionFilename,
  startKernelExecution,
  uploadRemoteNotebook,
} from './notebook_store.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const STATIC = {
  '/styles.css': ['styles.css', 'text/css; charset=utf-8'],
  '/app.js': ['app.js', 'application/javascript; charset=utf-8'],
};

function parseWorkspacesParam(raw) {
  if (!raw) return [];
  if (Array.isArray(raw)) return raw.filter((x) => typeof x === 'string' && x.trim());
  const str = String(raw).trim();
  if (!str) return [];
  if (str.startsWith('[')) {
    try {
      const arr = JSON.parse(str);
      if (Array.isArray(arr)) return arr.filter((x) => typeof x === 'string' && x.trim());
    } catch {
      // fall through
    }
  }
  return str
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);
}

const app = new SidecarApp();

app.page('/', () => readFileSync(join(__dirname, 'index.html'), 'utf-8'));

for (const [route, [file, contentType]] of Object.entries(STATIC)) {
  app.api(
    route,
    () => new Response(readFileSync(join(__dirname, file), 'utf-8'), { contentType }),
    'GET'
  );
}

app.api(
  '/api/state',
  async (data) => {
    const paths = resolvePaths();
    const convId = String(data.conversationId || app.config.conversationId || '').trim();
    const workspaces = parseWorkspacesParam(data.workspaces);
    const showInternal = data.showInternal === '1' || data.showInternal === 'true';
    const remoteNotebook = String(data.remoteNotebook || '').trim();

    const resolved = resolveSessions(paths, convId, workspaces);
    const requestedSession = String(data.session || '').trim();
    const selectedSession = requestedSession || resolved.defaultSession || '';

    const fleet = readFleetSummary(paths);
    const rawMeta = selectedSession ? getRawSessionMeta(paths, selectedSession) : null;
    const allKnown = [
      ...resolved.conversationSessions,
      ...resolved.workspaceSessions,
      ...resolved.otherLiveSessions,
      ...resolved.historySessions,
    ];
    const selectedInfo = selectedSession
      ? allKnown.find((s) => s.name === selectedSession) ||
        (rawMeta
          ? {
              name: selectedSession,
              active: true,
              endpoint: String(rawMeta.endpoint || ''),
              accelerator: String(rawMeta.accelerator || 'NONE'),
              machine_shape: String(rawMeta.machine_shape || 'STANDARD'),
              web_url: '',
            }
          : null)
      : null;

    let runtimeInfo = { telemetry: {}, kernel: { state: rawMeta ? 'unknown' : 'offline' }, reachable: false };
    let remoteNotebooks = [];
    let sessionJobs = fleet.jobs.filter((j) => j.session === selectedSession);

    if (rawMeta) {
      const runningJobs = sessionJobs.filter((j) => j.state === 'running' || j.state === 'starting').slice(0, 2);
      const [rtRes, nbListRes, ...tailResults] = await Promise.all([
        fetchRuntimeTelemetry(rawMeta),
        listRemoteNotebooks(rawMeta),
        ...runningJobs.map((j) => fetchDetachedJobTail(rawMeta, j)),
      ]);
      runtimeInfo = rtRes;
      remoteNotebooks = nbListRes;
      if (tailResults.length) {
        const tailById = new Map();
        runningJobs.forEach((j, idx) => {
          if (tailResults[idx]) tailById.set(j.job_id, tailResults[idx]);
        });
        sessionJobs = sessionJobs.map((j) => {
          const live = tailById.get(j.job_id);
          return live ? { ...j, ...live } : j;
        });
      }
    }

    let notebook;
    if (remoteNotebook && rawMeta) {
      try {
        const remoteNb = await listRemoteContents(rawMeta, remoteNotebook);
        if (remoteNb.type === 'notebook') {
          notebook = {
            session: selectedSession,
            exists: true,
            isRemoteInspect: true,
            remotePath: remoteNb.path,
            localExists: false,
            localPath: '',
            localUri: '',
            metadata: remoteNb.metadata || {},
            totalCells: remoteNb.cells.length,
            internalCount: 0,
            cells: remoteNb.cells,
          };
        } else {
          notebook = buildNotebook(paths, selectedSession, {
            showInternal,
            runningExec: getRunningExecution(selectedSession),
            detachedJobs: sessionJobs,
          });
        }
      } catch (err) {
        notebook = {
          ...buildNotebook(paths, selectedSession, {
            showInternal,
            runningExec: getRunningExecution(selectedSession),
            detachedJobs: sessionJobs,
          }),
          remoteError: err.message,
        };
      }
    } else {
      notebook = buildNotebook(paths, selectedSession, {
        showInternal,
        runningExec: getRunningExecution(selectedSession),
        detachedJobs: sessionJobs,
      });
    }

    const payload = {
      conversationId: convId || null,
      session: selectedSession || null,
      selectedInfo,
      resolved,
      telemetry: runtimeInfo.telemetry || {},
      kernel: runtimeInfo.kernel || { state: rawMeta ? 'unknown' : 'offline' },
      reachable: runtimeInfo.reachable,
      notebook,
      remoteNotebooks,
      detachedJobs: sessionJobs,
      runningExec: getRunningExecution(selectedSession),
      fleet,
    };

    const etag = createHash('sha1').update(JSON.stringify(payload)).digest('hex').slice(0, 16);
    if (data.etag && data.etag === etag) {
      return { conversationId: convId || null, session: selectedSession || null, unchanged: true, etag };
    }

    return { ...payload, etag };
  },
  'GET'
);

app.api(
  '/api/files',
  async (data) => {
    const paths = resolvePaths();
    const session = String(data.session || '').trim();
    const remotePath = String(data.path || 'content').trim();
    if (!session) return new Response(JSON.stringify({ error: 'session is required' }), { status: 400, contentType: 'application/json' });
    const rawMeta = getRawSessionMeta(paths, session);
    if (!rawMeta) {
      return new Response(JSON.stringify({ error: `Session "${session}" is not active` }), {
        status: 404,
        contentType: 'application/json',
      });
    }
    try {
      return await listRemoteContents(rawMeta, remotePath);
    } catch (err) {
      return new Response(JSON.stringify({ error: err.message }), { status: 502, contentType: 'application/json' });
    }
  },
  'GET'
);

app.api(
  '/api/notebook/export',
  (data) => {
    const paths = resolvePaths();
    const session = String(data.session || '').trim();
    if (!session) return new Response(JSON.stringify({ error: 'session is required' }), { status: 400, contentType: 'application/json' });
    const showInternal = data.showInternal === '1' || data.showInternal === 'true';
    const nb = exportNotebookJson(paths, session, { showInternal });
    const safe = safeSessionFilename(session);
    return new Response(JSON.stringify(nb, null, 2), {
      contentType: 'application/x-ipynb+json; charset=utf-8',
      headers: {
        'Content-Disposition': `attachment; filename="${safe}.ipynb"`,
        'Cache-Control': 'no-store',
      },
    });
  },
  'GET'
);

app.api(
  '/api/notebook/execute',
  async (data) => {
    const paths = resolvePaths();
    const session = String(data.session || '').trim();
    const code = String(data.code ?? '');
    const cellId = String(data.cellId || '').trim();
    if (!session || !code.trim()) {
      return new Response(JSON.stringify({ error: 'session and non-empty code are required' }), {
        status: 400,
        contentType: 'application/json',
      });
    }
    try {
      const { execId, cellId: resolvedCellId, donePromise, execRec } = await startKernelExecution(paths, session, code, {
        cellId,
      });
      const winner = await Promise.race([
        donePromise.then((rec) => ({ done: true, rec })),
        new Promise((resolve) => setTimeout(() => resolve({ done: false }), 1200)),
      ]);
      if (winner.done) {
        return {
          execId,
          cellId: resolvedCellId,
          status: winner.rec.status,
          executionCount: winner.rec.executionCount,
          outputs: winner.rec.outputs,
          error: winner.rec.error || '',
        };
      }
      return {
        execId,
        cellId: resolvedCellId,
        status: execRec.status,
        outputs: execRec.outputs,
      };
    } catch (err) {
      return new Response(JSON.stringify({ error: err.message }), { status: 409, contentType: 'application/json' });
    }
  },
  'POST'
);

app.api(
  '/api/notebook/cell',
  async (data) => {
    const paths = resolvePaths();
    const session = String(data.session || '').trim();
    const action = String(data.action || '').trim();
    try {
      return await mutateNotebookCell(paths, session, {
        action,
        cellId: String(data.cellId || '').trim(),
        cellType: String(data.cellType || 'code').trim(),
        source: String(data.source ?? ''),
        index: Number.isInteger(data.index) ? data.index : -1,
      });
    } catch (err) {
      return new Response(JSON.stringify({ error: err.message }), { status: 400, contentType: 'application/json' });
    }
  },
  'POST'
);

app.api(
  '/api/notebook/sync',
  async (data) => {
    const paths = resolvePaths();
    const session = String(data.session || '').trim();
    if (!session) {
      return new Response(JSON.stringify({ error: 'session is required' }), { status: 400, contentType: 'application/json' });
    }
    const nb = exportNotebookJson(paths, session, { showInternal: false });
    const localPath = notebookLocalPath(paths, session);
    const remotePath = `/content/${safeSessionFilename(session)}.ipynb`;
    const rawMeta = getRawSessionMeta(paths, session);
    let syncedRemote = false;
    if (rawMeta) {
      try {
        syncedRemote = await uploadRemoteNotebook(rawMeta, remotePath, nb);
      } catch (err) {
        return new Response(JSON.stringify({ error: err.message }), { status: 502, contentType: 'application/json' });
      }
    }
    return {
      ok: true,
      syncedRemote,
      localPath,
      localUri: pathToFileURL(localPath).href,
      remotePath,
    };
  },
  'POST'
);

app.api(
  '/api/kernel/interrupt',
  async (data) => {
    const paths = resolvePaths();
    const session = String(data.session || '').trim();
    const rawMeta = getRawSessionMeta(paths, session);
    if (!rawMeta) {
      return new Response(JSON.stringify({ error: `Session "${session}" is not active` }), {
        status: 404,
        contentType: 'application/json',
      });
    }
    try {
      return await interruptKernel(rawMeta);
    } catch (err) {
      return new Response(JSON.stringify({ error: err.message }), { status: 502, contentType: 'application/json' });
    }
  },
  'POST'
);

app.api(
  '/api/kernel/restart',
  async (data) => {
    const paths = resolvePaths();
    const session = String(data.session || '').trim();
    const rawMeta = getRawSessionMeta(paths, session);
    if (!rawMeta) {
      return new Response(JSON.stringify({ error: `Session "${session}" is not active` }), {
        status: 404,
        contentType: 'application/json',
      });
    }
    try {
      return await restartKernel(paths, session, rawMeta);
    } catch (err) {
      return new Response(JSON.stringify({ error: err.message }), { status: 502, contentType: 'application/json' });
    }
  },
  'POST'
);

app.run();
