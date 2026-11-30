import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from './mcp-app-client.js';

const app = new App({ name: 'Colab Pilot', version: '1.5.1' }, {});
let currentState = null;
let activeMutation = '';
let autoRefreshInFlight = false;
let mutationSeq = 0;
let inFlightCount = 0;
let isConnected = false;
let receivedInitialResult = false;
let bannerState = { msg: '', isError: false };
let pendingConfirm = null;

function esc(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function setBanner(msg, isError = false) {
  bannerState = { msg: msg || '', isError: Boolean(isError) };
  const el = document.getElementById('banner');
  if (!el) return;
  if (!bannerState.msg) {
    el.style.display = 'none';
    el.textContent = '';
    return;
  }
  el.style.display = 'block';
  el.className = bannerState.isError ? 'banner banner-err' : 'banner banner-info';
  el.textContent = bannerState.msg;
}

function clearPendingConfirm() {
  if (pendingConfirm?.timerId) {
    window.clearTimeout(pendingConfirm.timerId);
  }
  pendingConfirm = null;
}

function armConfirm(key) {
  clearPendingConfirm();
  const timerId = window.setTimeout(() => {
    pendingConfirm = null;
    render(currentState);
  }, 4000);
  pendingConfirm = { key, timerId };
  render(currentState);
}

function applyHostContext(ctx) {
  if (!ctx) return;
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  if (ctx.containerDimensions?.maxHeight != null) {
    document.documentElement.style.setProperty('--host-max-height', `${Number(ctx.containerDimensions.maxHeight)}px`);
  } else if ('containerDimensions' in ctx) {
    document.documentElement.style.removeProperty('--host-max-height');
  }
}

function formatToolBanner(name, args, res) {
  const sc = res?.structuredContent;
  if (sc && typeof sc === 'object') {
    if (name === 'colab_wakeup_alarm' && args?.action === 'test_chirp') {
      return sc.played_audio
        ? `Played test chirp (${sc.voice || 'macOS voice'}).`
        : 'Synthesized chirp (audio playback unavailable on host).';
    }
    if (name === 'colab_wakeup_alarm') {
      return `Wakeup alarm ${args?.action || 'updated'}: ${sc.running ? 'active' : 'idle'}.`;
    }
    if (name === 'colab_poll_job') {
      const id = sc.job_id || sc.transfer_id || sc.watch_id || sc.shard_job_id || args?.job_id || 'job';
      const parts = [`${id}: ${sc.state || 'updated'}`];
      if (sc.gpu_util) parts.push(`GPU ${sc.gpu_util}`);
      if (sc.vram_used) parts.push(`VRAM ${sc.vram_used}`);
      if (sc.percent != null) parts.push(`${Number(sc.percent).toFixed(1)}%`);
      return parts.join(' · ');
    }
    if (name === 'colab_reset_vram') {
      const before = sc.vram_before_gb != null ? `${sc.vram_before_gb} GB` : '—';
      const after = sc.vram_after_gb != null ? `${sc.vram_after_gb} GB` : '—';
      return `VRAM flushed on ${sc.session || args?.session || 'VM'}: ${before} → ${after}`;
    }
    if (name === 'colab_keep_warm') {
      return sc.leased
        ? `Keep-warm lease set for ${sc.session} (${sc.minutes}m).`
        : `Keep-warm lease cleared for ${sc.session}.`;
    }
    if (name === 'colab_stop_all') {
      const stopped = Array.isArray(sc.stopped) && sc.stopped.length ? sc.stopped.join(', ') : 'none';
      const rate = sc.usage?.rate_hourly != null ? `${Number(sc.usage.rate_hourly).toFixed(2)} CU/hr` : '0.00 CU/hr';
      return `Stopped: ${stopped} · Usage: ${rate}`;
    }
    if (name === 'colab_session_control') {
      if (sc.action === 'restart_kernel') return `Kernel restarted on ${sc.session}.`;
      if (sc.action === 'adopt_orphan') return `Adopted orphan endpoint as ${sc.session}.`;
      return `Session control ${sc.action || 'completed'}.`;
    }
    if (name === 'colab_shard_run') {
      const stopped = Array.isArray(sc.stopped) ? sc.stopped.join(', ') : '';
      return stopped ? `Stopped shard(s): ${stopped}` : `Shard ${sc.shard_job_id || ''}: ${sc.state || sc.action || 'updated'}`;
    }
    if (name === 'colab_watch') {
      const stopped = Array.isArray(sc.stopped) ? sc.stopped.join(', ') : '';
      return stopped ? `Stopped watchdog(s): ${stopped}` : `Watchdog ${sc.watch_id || ''}: ${sc.state || sc.action || 'updated'}`;
    }
  }
  const txt = (res?.content || []).map((c) => c.text || '').join(' ').trim();
  if (!txt) return `${name} completed`;
  return txt.startsWith('{') || txt.startsWith('[') ? `${name} completed.` : txt.slice(0, 220);
}

async function runTool(name, args = {}, label = '') {
  const isAuto = name === 'colab_dashboard' && label === 'Auto-refresh';
  const caps = app.getHostCapabilities() || {};

  if (isAuto) {
    if (autoRefreshInFlight || activeMutation || pendingConfirm || inFlightCount >= 3 || !isConnected || !caps.serverTools) {
      return;
    }
    autoRefreshInFlight = true;
    inFlightCount += 1;
    const startSeq = mutationSeq;
    try {
      const res = await app.callServerTool({ name, arguments: args });
      if (!res?.isError && res?.structuredContent && startSeq === mutationSeq && !activeMutation && !pendingConfirm) {
        currentState = res.structuredContent;
        render(currentState);
      }
    } catch (_) {
      // Silent ignore for background auto-refresh failures; manual Refresh surfaces errors.
    } finally {
      inFlightCount = Math.max(0, inFlightCount - 1);
      autoRefreshInFlight = false;
    }
    return;
  }

  if (activeMutation || inFlightCount >= 3) {
    setBanner('Another dashboard operation is already in progress.', true);
    return;
  }
  if (!isConnected || !caps.serverTools) {
    setBanner('Server tools are unavailable on this host surface.', true);
    return;
  }

  mutationSeq += 1;
  activeMutation = label || name;
  inFlightCount += 1;
  setBanner(`Running ${activeMutation}...`);
  render(currentState);

  try {
    const res = await app.callServerTool({ name, arguments: args });
    if (res?.isError) {
      const txt = (res.content || []).map((c) => c.text || '').join(' ');
      setBanner(txt || `${name} failed`, true);
      return;
    }
    if (name === 'colab_dashboard' && res?.structuredContent) {
      currentState = res.structuredContent;
      bannerState = { msg: '', isError: false };
    } else {
      setBanner(formatToolBanner(name, args, res));
      if (inFlightCount < 4) {
        const dash = await app.callServerTool({ name: 'colab_dashboard', arguments: { force_refresh: true } });
        if (!dash?.isError && dash?.structuredContent) {
          currentState = dash.structuredContent;
        }
      }
    }
  } catch (err) {
    setBanner(`Error: ${err?.message || err}`, true);
  } finally {
    inFlightCount = Math.max(0, inFlightCount - 1);
    activeMutation = '';
    render(currentState);
  }
}

async function handleOpenLink(url) {
  try {
    await app.openLink({ url });
  } catch (err) {
    setBanner(`Failed to open link: ${err?.message || err}`, true);
  }
}

async function handleAttachSnapshot() {
  if (!currentState) return;
  const u = currentState.usage || {};
  const sessions = Array.isArray(currentState.sessions) ? currentState.sessions : [];
  const jobs = Array.isArray(currentState.jobs) ? currentState.jobs : [];
  const lines = [
    `Colab Pilot snapshot: balance=${Number(u.balance ?? 0).toFixed(2)} CU, rate=${Number(u.rate_hourly ?? 0).toFixed(2)}/hr, active_assignments=${Number(u.active_assignments ?? 0)}`,
    `Sessions (${sessions.length}): ${sessions.map((s) => `${s.name} [${s.accelerator}, ${s.status}]`).join(', ') || 'none'}`,
    `Recent jobs (${jobs.length}): ${jobs.slice(0, 5).map((j) => `${j.job_id}:${j.state}`).join(', ') || 'none'}`,
  ];
  try {
    await app.updateModelContext({
      content: [{ type: 'text', text: lines.join('\n') }],
      structuredContent: currentState,
    });
    setBanner('Attached Colab Pilot snapshot to your next message.');
  } catch (err) {
    setBanner(`Failed to attach context: ${err?.message || err}`, true);
  }
}

async function handleDebugJob(jobId, session) {
  const jobs = Array.isArray(currentState?.jobs) ? currentState.jobs : [];
  const job = jobs.find((j) => String(j.job_id) === String(jobId));
  const tail = job?.tail_line ? `\nLast log line: ${job.tail_line}` : '';
  const text = `Please inspect failed Colab job \`${jobId}\` on session \`${session}\` using \`colab_poll_job\` or \`colab_fs\` and diagnose the root cause.${tail}`;
  try {
    await app.sendMessage({
      role: 'user',
      content: [{ type: 'text', text }],
    });
    setBanner(`Sent debug request for ${jobId} to the conversation.`);
  } catch (err) {
    setBanner(`Failed to send message: ${err?.message || err}`, true);
  }
}

function render(data) {
  const root = document.getElementById('app');
  if (!root) return;

  const prevWrapScroll = root.querySelector('.wrap')?.scrollTop ?? 0;
  const logScrolls = {};
  root.querySelectorAll('.log-line[data-job-log]').forEach((el) => {
    logScrolls[el.getAttribute('data-job-log')] = el.scrollLeft;
  });
  const activeEl = document.activeElement;
  const focusKey =
    activeEl && root.contains(activeEl) && activeEl.getAttribute('data-action')
      ? {
          act: activeEl.getAttribute('data-action') || '',
          sess: activeEl.getAttribute('data-session') || '',
          job: activeEl.getAttribute('data-job') || '',
        }
      : null;

  const isLoading = !data;
  const usage = data?.usage || {};
  const balance = Number(usage.balance ?? 0);
  const rate = Number(usage.rate_hourly ?? 0);
  const activeCount = Number(usage.active_assignments ?? 0);
  const monthlyCu = Number(data?.ultra_monthly_cu ?? 25000);
  const budgetFrac = Number(data?.budget_fraction ?? 0.2);
  const budgetCap = monthlyCu * budgetFrac;
  const pctRemainingOfCap = budgetCap > 0 ? Math.min(100, Math.max(0, (balance / budgetCap) * 100)) : 100;

  const sessions = Array.isArray(data?.sessions) ? data.sessions : [];
  const jobs = Array.isArray(data?.jobs) ? data.jobs : [];
  const transfers = Array.isArray(data?.transfers) ? data.transfers : [];
  const allocations = Array.isArray(data?.allocations) ? data.allocations : [];
  const shards = Array.isArray(data?.shards) ? data.shards : [];
  const watches = Array.isArray(data?.watches) ? data.watches : [];
  const keepalive = data?.keepalive || {};
  const activeOps = Array.isArray(data?.active_operations) ? data.active_operations : [];
  const alarm = data?.alarm || {};

  const caps = app.getHostCapabilities() || {};
  const canCallTools = isConnected && Boolean(caps.serverTools);
  const canOpenLinks = Boolean(caps.openLinks);
  const canMessage = Boolean(caps.message);
  const canUpdateContext = Boolean(caps.updateModelContext);
  const isMutating = Boolean(activeMutation);
  const toolDisabledAttr = !canCallTools || isMutating ? ' disabled' : '';

  const rateClass = rate > 0 ? 'pill pill-warn' : 'pill pill-ok';
  const rateText = isLoading ? 'Syncing…' : rate > 0 ? `${rate.toFixed(2)} CU/hr` : '0.00 CU/hr (Idle)';
  const staleBadge = usage.stale ? ' <span class="pill pill-muted">cached</span>' : '';

  const opsSection = activeOps.length
    ? `
      <section class="sec">
        <div class="sec-hdr">
          <h2>In-Flight MCP Operations (${activeOps.length})</h2>
        </div>
        ${activeOps
          .map(
            (op) => `
          <div class="card">
            <div class="card-head">
              <div>
                <div class="card-title">${esc(op.tool)}${op.session ? ` <span class="muted">on ${esc(op.session)}</span>` : ''}</div>
                <div class="card-sub">Running for ${esc(op.elapsed_sec)}s</div>
              </div>
              <span class="pill pill-info">running</span>
            </div>
          </div>
        `
          )
          .join('')}
      </section>
    `
    : '';

  const allocSection = allocations.length
    ? `
      <section class="sec">
        <div class="sec-hdr">
          <h2>GPU/TPU Allocations (${allocations.length})</h2>
        </div>
        ${allocations
          .map((a) => {
            const st = String(a.state || 'unknown');
            const pillCls = st === 'completed' ? 'pill-ok' : st === 'failed' ? 'pill-err' : 'pill-info';
            const tierDesc = a.assigned_tier || (Array.isArray(a.tiers) ? a.tiers.join(' -> ') : '');
            return `
              <div class="card">
                <div class="card-head">
                  <div>
                    <div class="card-title">${esc(a.job_id)} <span class="muted">for ${esc(a.session)}</span></div>
                    <div class="card-sub">${esc(tierDesc)}</div>
                  </div>
                  <span class="pill ${pillCls}">${esc(st)}</span>
                </div>
                <div class="btn-row">
                  <button class="btn"${toolDisabledAttr} data-action="poll-job" data-session="${esc(a.session || '')}" data-job="${esc(a.job_id)}">Poll Allocation</button>
                </div>
              </div>
            `;
          })
          .join('')}
      </section>
    `
    : '';

  const shardSection = shards.length
    ? `
      <section class="sec">
        <div class="sec-hdr">
          <h2>Parallel Shards (${shards.length})</h2>
        </div>
        ${shards
          .map((sh) => {
            const sid = sh.shard_job_id || sh.job_id;
            const st = String(sh.state || 'unknown');
            const pillCls = st === 'completed' || st === 'finished' ? 'pill-ok' : st === 'failed' || st === 'stopped' ? 'pill-err' : 'pill-info';
            const isStopShardArmed = pendingConfirm?.key === `stop-shard:${sid}`;
            return `
              <div class="card">
                <div class="card-head">
                  <div>
                    <div class="card-title">${esc(sid)} <span class="muted">${esc(sh.workers ?? '?')} workers · ${esc(sh.gpu || 'NONE')}</span></div>
                    <div class="card-sub">${esc(sh.prefix || 'colab-shard')}${sh.merge_tar ? ` → ${esc(sh.merge_tar)}` : ''}</div>
                  </div>
                  <span class="pill ${pillCls}">${esc(st)}</span>
                </div>
                <div class="btn-row">
                  <button class="btn"${toolDisabledAttr} data-action="poll-job" data-session="" data-job="${esc(sid)}">Poll Shard</button>
                  ${st === 'running' ? `<button class="btn ${isStopShardArmed ? 'btn-danger-confirm' : 'btn-danger'}"${toolDisabledAttr} data-action="stop-shard" data-job="${esc(sid)}">${isStopShardArmed ? 'Confirm Stop?' : 'Stop Shard'}</button>` : ''}
                </div>
              </div>
            `;
          })
          .join('')}
      </section>
    `
    : '';

  const watchSection = watches.length
    ? `
      <section class="sec">
        <div class="sec-hdr">
          <h2>Watchdogs (${watches.length})</h2>
        </div>
        ${watches
          .map((w) => {
            const wid = w.watch_id || w.job_id;
            const st = String(w.state || 'unknown');
            const pillCls = st === 'finished' ? 'pill-ok' : st === 'stopped' ? 'pill-muted' : 'pill-info';
            const target = w.target_job_id || w.drive_watch_path || w.log_path || '';
            const isStopWatchArmed = pendingConfirm?.key === `stop-watch:${wid}`;
            return `
              <div class="card">
                <div class="card-head">
                  <div>
                    <div class="card-title">${esc(wid)}${w.session ? ` <span class="muted">on ${esc(w.session)}</span>` : ''}</div>
                    <div class="card-sub">${esc(target)}</div>
                  </div>
                  <span class="pill ${pillCls}">${esc(st)}</span>
                </div>
                <div class="btn-row">
                  <button class="btn"${toolDisabledAttr} data-action="poll-job" data-session="" data-job="${esc(wid)}">Poll Watchdog</button>
                  ${st === 'running' ? `<button class="btn ${isStopWatchArmed ? 'btn-danger-confirm' : 'btn-danger'}"${toolDisabledAttr} data-action="stop-watch" data-job="${esc(wid)}">${isStopWatchArmed ? 'Confirm Stop?' : 'Stop Watchdog'}</button>` : ''}
                </div>
              </div>
            `;
          })
          .join('')}
      </section>
    `
    : '';

  const sessionCards = sessions.length
    ? sessions
        .map((s) => {
          const leaseBadge = s.lease_expires_in_min
            ? `<span class="pill pill-info">Warm ${Math.round(s.lease_expires_in_min)}m</span>`
            : `<span class="pill pill-muted">${s.untracked ? 'Untracked' : 'No Lease'}</span>`;
          const t = s.telemetry || null;
          const kBadge = t?.kernel_state
            ? `<span class="pill ${t.kernel_state === 'busy' ? 'pill-warn' : 'pill-ok'}">Kernel ${esc(t.kernel_state)}</span>`
            : '';
          const barCls = (pct) => (pct >= 90 ? 'fill-err' : pct >= 75 ? 'fill-warn' : 'fill-info');
          const resItems = [];
          if (t && t.gpu_util_pct != null) {
            const pct = Math.min(100, Math.max(0, Number(t.gpu_util_pct)));
            resItems.push(`
              <div class="res-item">
                <div class="res-top"><span class="res-lbl">GPU</span><span>${pct.toFixed(0)}%</span></div>
                <div class="meter-sm"><div class="${barCls(pct)}" style="width:${pct.toFixed(1)}%"></div></div>
              </div>
            `);
          }
          if (t && t.vram_total_gb > 0) {
            const pct = Math.min(100, Math.max(0, Number(t.vram_pct ?? 0)));
            resItems.push(`
              <div class="res-item">
                <div class="res-top"><span class="res-lbl">VRAM</span><span>${Number(t.vram_used_gb ?? 0).toFixed(1)} / ${Number(t.vram_total_gb).toFixed(0)} GiB</span></div>
                <div class="meter-sm"><div class="${barCls(pct)}" style="width:${pct.toFixed(1)}%"></div></div>
              </div>
            `);
          }
          if (t && t.ram_total_gb > 0) {
            const pct = Math.min(100, Math.max(0, Number(t.ram_pct ?? 0)));
            resItems.push(`
              <div class="res-item">
                <div class="res-top"><span class="res-lbl">RAM</span><span>${Number(t.ram_used_gb ?? 0).toFixed(1)} / ${Number(t.ram_total_gb).toFixed(0)} GiB</span></div>
                <div class="meter-sm"><div class="${barCls(pct)}" style="width:${pct.toFixed(1)}%"></div></div>
              </div>
            `);
          }
          if (t && t.cpu_pct != null) {
            const pct = Math.min(100, Math.max(0, Number(t.cpu_pct)));
            const cpuLbl = t.cpu_count ? `CPU (${t.cpu_count}c)` : 'CPU';
            const loadTxt = t.load_1m != null ? ` · L${Number(t.load_1m).toFixed(2)}` : '';
            resItems.push(`
              <div class="res-item">
                <div class="res-top"><span class="res-lbl">${esc(cpuLbl)}</span><span>${pct.toFixed(1)}%${esc(loadTxt)}</span></div>
                <div class="meter-sm"><div class="${barCls(pct)}" style="width:${pct.toFixed(1)}%"></div></div>
              </div>
            `);
          }
          if (t && t.disk_total_gb > 0) {
            const pct = Math.min(100, Math.max(0, Number(t.disk_pct ?? 0)));
            resItems.push(`
              <div class="res-item">
                <div class="res-top"><span class="res-lbl">Disk</span><span>${Number(t.disk_used_gb ?? 0).toFixed(1)} / ${Number(t.disk_total_gb).toFixed(0)} GiB</span></div>
                <div class="meter-sm"><div class="${barCls(pct)}" style="width:${pct.toFixed(1)}%"></div></div>
              </div>
            `);
          }
          const resGrid = resItems.length ? `<div class="res-grid">${resItems.join('')}</div>` : '';
          const hw = `${s.accelerator || 'CPU'} · ${s.machine_shape || 'STANDARD'}`;
          const openBtn =
            canOpenLinks && s.web_url
              ? `<button class="btn btn-ghost" data-action="open-url" data-url="${esc(s.web_url)}">Open Web UI</button>`
              : '';
          const namedActions = s.untracked
            ? s.endpoint
              ? `<button class="btn"${toolDisabledAttr} data-action="adopt-orphan" data-session="${esc(s.name)}" data-endpoint="${esc(s.endpoint)}" data-accel="${esc(s.accelerator || 'NONE')}" data-shape="${esc(s.machine_shape || 'STANDARD')}">Adopt Orphan</button>`
              : ''
            : `
                <button class="btn"${toolDisabledAttr} data-action="reset-vram" data-session="${esc(s.name)}">Flush Zombie VRAM</button>
                <button class="btn"${toolDisabledAttr} data-action="restart-kernel" data-session="${esc(s.name)}">Restart Kernel</button>
                <button class="btn"${toolDisabledAttr} data-action="keep-warm" data-session="${esc(s.name)}">Keep Warm 30m</button>
              `;
          const isStopArmed = pendingConfirm?.key === `stop-one:${s.name}`;
          return `
            <div class="card session-card">
              <div class="card-head">
                <div>
                  <div class="card-title">${esc(s.display_name || s.name)}</div>
                  <div class="card-sub">${esc(hw)} · ${esc(s.status || 'unknown')}</div>
                </div>
                <div class="badges">
                  ${kBadge}
                  ${leaseBadge}
                </div>
              </div>
              ${resGrid}
              <div class="btn-row">
                ${namedActions}
                ${openBtn}
                <button class="btn ${isStopArmed ? 'btn-danger-confirm' : 'btn-danger'}"${toolDisabledAttr} data-action="stop-one" data-session="${esc(s.name)}">${isStopArmed ? 'Confirm Stop?' : 'Stop VM'}</button>
              </div>
            </div>
          `;
        })
        .join('')
    : `<div class="empty">${isLoading ? 'Loading active Colab sessions...' : 'No active Colab VMs allocated (0.00 CU/hr).'}</div>`;

  const jobCards = jobs.length
    ? jobs
        .map((j) => {
          const st = String(j.state || 'unknown');
          const pillCls =
            st === 'completed'
              ? 'pill-ok'
              : st === 'failed' || st === 'vm_unreachable'
                ? 'pill-err'
                : 'pill-warn';
          const debugBtn =
            canMessage && (st === 'failed' || st === 'vm_unreachable')
              ? `<button class="btn btn-ghost" data-action="debug-job" data-session="${esc(j.session)}" data-job="${esc(j.job_id)}">Ask Agent to Debug</button>`
              : '';
          return `
            <div class="card job-card">
              <div class="card-head">
                <div>
                  <div class="card-title">${esc(j.job_id)} <span class="muted">on ${esc(j.session)}</span></div>
                  <div class="card-sub">${esc(j.script_name || '')} · GPU ${esc(j.gpu_util ?? '—')} · VRAM ${esc(j.vram_used ?? '—')} · CPU ${j.cpu_pct != null ? `${Number(j.cpu_pct).toFixed(1)}%` : '—'}</div>
                </div>
                <span class="pill ${pillCls}">${esc(st)}</span>
              </div>
              ${j.tail_line ? `<pre class="log-line" data-job-log="${esc(j.job_id)}">${esc(j.tail_line)}</pre>` : ''}
              <div class="btn-row">
                <button class="btn"${toolDisabledAttr} data-action="poll-job" data-session="${esc(j.session)}" data-job="${esc(j.job_id)}">Poll Status</button>
                ${debugBtn}
              </div>
            </div>
          `;
        })
        .join('')
    : `<div class="empty">No detached jobs tracked yet.</div>`;

  const transferSection = transfers.length
    ? `
      <section class="sec">
        <div class="sec-hdr">
          <h2>Background Transfers (${transfers.length})</h2>
        </div>
        ${transfers
          .map((t) => {
            const st = String(t.state || 'unknown');
            const pct = t.percent != null ? `${Number(t.percent).toFixed(1)}%` : '—';
            const pillCls = st === 'completed' ? 'pill-ok' : st === 'failed' ? 'pill-err' : 'pill-info';
            const targetDesc = t.drive_target || t.drive_dest || t.drive_source || t.remote_path || t.local_path || '';
            return `
              <div class="card">
                <div class="card-head">
                  <div>
                    <div class="card-title">${esc(t.transfer_id || t.job_id)} <span class="muted">${esc(t.phase || t.direction || '')}</span></div>
                    <div class="card-sub">${esc(targetDesc)}${targetDesc ? ' · ' : ''}${pct}</div>
                  </div>
                  <span class="pill ${pillCls}">${esc(st)}</span>
                </div>
                <div class="btn-row">
                  <button class="btn"${toolDisabledAttr} data-action="poll-job" data-session="${esc(t.session || '')}" data-job="${esc(t.transfer_id || t.job_id)}">Poll Transfer</button>
                </div>
              </div>
            `;
          })
          .join('')}
      </section>
    `
    : '';

  const keepaliveBadge = keepalive.running
    ? `<span class="pill pill-info">Keepalive PID ${esc(keepalive.pid)}</span>`
    : `<span class="pill pill-muted">Keepalive Idle</span>`;

  const isStopAllArmed = pendingConfirm?.key === 'stop-all';
  const attachBtn =
    canUpdateContext && currentState
      ? `<button class="btn btn-ghost" data-action="attach-snapshot">Attach Snapshot</button>`
      : '';

  root.innerHTML = `
    <div class="wrap">
      <header class="hdr">
        <div>
          <h1>Colab Pilot</h1>
          <div class="sub">Zero-Waste Compute &amp; Detached Job Control</div>
        </div>
        <div class="btn-row">
          ${attachBtn}
          <button class="btn btn-primary"${toolDisabledAttr} data-action="refresh">Refresh</button>
        </div>
      </header>

      <div id="banner" class="banner ${bannerState.isError ? 'banner-err' : 'banner-info'}" style="display:${bannerState.msg || isLoading ? 'block' : 'none'}">${esc(bannerState.msg || (isLoading ? 'Syncing live Colab telemetry...' : ''))}</div>

      <section class="kpi-grid">
        <div class="kpi">
          <div class="kpi-label">CU Balance</div>
          <div class="kpi-val">${isLoading ? '—' : `${balance.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} CU`}${staleBadge}</div>
        </div>
        <div class="kpi">
          <div class="kpi-label">Live Burn Rate</div>
          <div class="kpi-val"><span class="${isLoading ? 'pill pill-muted' : rateClass}">${esc(rateText)}</span></div>
        </div>
        <div class="kpi">
          <div class="kpi-label">Active Assignments</div>
          <div class="kpi-val">${isLoading ? '—' : activeCount}</div>
        </div>
        <div class="kpi">
          <div class="kpi-label">One-Fifth Monthly Cap (${Math.round(budgetCap).toLocaleString()} CU)</div>
          <div class="meter"><div class="meter-fill" style="width:${isLoading ? 0 : pctRemainingOfCap.toFixed(1)}%"></div></div>
        </div>
      </section>

      ${opsSection}
      ${allocSection}
      ${shardSection}
      ${watchSection}
      ${transferSection}

      <section class="sec">
        <div class="sec-hdr">
          <h2>Active Sessions (${sessions.length})</h2>
          ${sessions.length ? `<button class="btn ${isStopAllArmed ? 'btn-danger-confirm' : 'btn-danger'}"${toolDisabledAttr} data-action="stop-all">${isStopAllArmed ? 'Confirm Stop All?' : 'Stop All VMs'}</button>` : ''}
        </div>
        ${sessionCards}
      </section>

      <section class="sec">
        <div class="sec-hdr">
          <h2>Detached Jobs (${jobs.length})</h2>
        </div>
        ${jobCards}
      </section>

      <section class="sec alarm-bar">
        <div>
          <strong>Wakeup Alarm:</strong>
          <span class="pill ${alarm.running ? 'pill-warn' : 'pill-muted'}">${alarm.running ? 'ACTIVE' : 'Idle'}</span>
          ${keepaliveBadge}
        </div>
        <div class="btn-row">
          <button class="btn"${toolDisabledAttr} data-action="alarm-test">Test Chirp</button>
          <button class="btn btn-danger"${toolDisabledAttr} data-action="alarm-stop">Silence Alarm</button>
        </div>
      </section>
    </div>
  `;

  root.querySelectorAll('button[data-action]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const act = btn.getAttribute('data-action');
      const sess = btn.getAttribute('data-session') || '';
      const job = btn.getAttribute('data-job') || '';
      const url = btn.getAttribute('data-url') || '';

      if (!['stop-all', 'stop-one', 'stop-shard', 'stop-watch'].includes(act || '') && pendingConfirm) {
        clearPendingConfirm();
        if (['attach-snapshot', 'debug-job', 'open-url'].includes(act || '')) {
          render(currentState);
        }
      }

      if (act === 'refresh') runTool('colab_dashboard', { force_refresh: true }, 'Refresh');
      else if (act === 'attach-snapshot') handleAttachSnapshot();
      else if (act === 'debug-job') handleDebugJob(job, sess);
      else if (act === 'stop-all') {
        if (pendingConfirm?.key === 'stop-all') {
          clearPendingConfirm();
          runTool('colab_stop_all', {}, 'Stop All VMs');
        } else {
          armConfirm('stop-all');
        }
      } else if (act === 'stop-one') {
        const key = `stop-one:${sess}`;
        if (pendingConfirm?.key === key) {
          clearPendingConfirm();
          runTool('colab_stop_all', { session: sess }, `Stop ${sess}`);
        } else {
          armConfirm(key);
        }
      } else if (act === 'stop-shard') {
        const key = `stop-shard:${job}`;
        if (pendingConfirm?.key === key) {
          clearPendingConfirm();
          runTool('colab_shard_run', { action: 'stop', shard_job_id: job }, `Stop ${job}`);
        } else {
          armConfirm(key);
        }
      } else if (act === 'stop-watch') {
        const key = `stop-watch:${job}`;
        if (pendingConfirm?.key === key) {
          clearPendingConfirm();
          runTool('colab_watch', { action: 'stop', watch_id: job }, `Stop ${job}`);
        } else {
          armConfirm(key);
        }
      } else if (act === 'reset-vram') runTool('colab_reset_vram', { session: sess }, `Flush VRAM (${sess})`);
      else if (act === 'restart-kernel') runTool('colab_session_control', { action: 'restart_kernel', session: sess }, `Restart Kernel (${sess})`);
      else if (act === 'adopt-orphan') {
        const ep = btn.getAttribute('data-endpoint') || '';
        const accel = btn.getAttribute('data-accel') || 'NONE';
        const shape = btn.getAttribute('data-shape') || 'STANDARD';
        const slug = ep.slice(-6).replace(/[^a-zA-Z0-9_-]/g, '') || 'vm';
        runTool('colab_session_control', { action: 'adopt_orphan', session: `adopted-${slug}`, endpoint: ep, accelerator: accel, machine_shape: shape }, `Adopt ${slug}`);
      } else if (act === 'keep-warm') runTool('colab_keep_warm', { session: sess, minutes: 30, reason: 'Dashboard lease' }, `Keep Warm ${sess}`);
      else if (act === 'poll-job') runTool('colab_poll_job', { ...(sess ? { session: sess } : {}), job_id: job }, `Poll ${job}`);
      else if (act === 'alarm-test') runTool('colab_wakeup_alarm', { action: 'test_chirp' }, 'Test Chirp');
      else if (act === 'alarm-stop') runTool('colab_wakeup_alarm', { action: 'stop' }, 'Silence Alarm');
      else if (act === 'open-url' && url) handleOpenLink(url);
    });
  });

  const newWrap = root.querySelector('.wrap');
  if (newWrap && prevWrapScroll > 0) newWrap.scrollTop = prevWrapScroll;
  root.querySelectorAll('.log-line[data-job-log]').forEach((el) => {
    const k = el.getAttribute('data-job-log');
    if (k && logScrolls[k]) el.scrollLeft = logScrolls[k];
  });
  if (focusKey) {
    const match = Array.from(root.querySelectorAll('button[data-action]')).find(
      (b) =>
        (b.getAttribute('data-action') || '') === focusKey.act &&
        (b.getAttribute('data-session') || '') === focusKey.sess &&
        (b.getAttribute('data-job') || '') === focusKey.job
    );
    if (match && !match.disabled) match.focus({ preventScroll: true });
  }
}

// Register handlers BEFORE connect()
app.ontoolinput = () => {
  render(currentState);
};

app.ontoolresult = (result) => {
  receivedInitialResult = true;
  if (result?.isError) {
    const txt = (result.content || []).map((c) => c.text || '').join(' ');
    render(currentState);
    setBanner(txt || 'Dashboard telemetry query returned an error.', true);
    return;
  }
  if (result?.structuredContent) {
    currentState = result.structuredContent;
    render(currentState);
    setBanner('');
  }
};

app.ontoolcancelled = (params) => {
  receivedInitialResult = true;
  const reason = params?.reason ? `Tool call cancelled: ${params.reason}` : 'Dashboard query was cancelled.';
  setBanner(reason, true);
  render(currentState);
};

app.onhostcontextchanged = (ctx) => {
  applyHostContext(ctx);
};

async function init() {
  render(currentState);
  try {
    await app.connect();
    isConnected = true;
    applyHostContext(app.getHostContext());
  } catch (err) {
    isConnected = false;
    setBanner(`Failed to connect to MCP host: ${err?.message || err}`, true);
    render(currentState);
    return;
  }
  render(currentState);

  window.setTimeout(() => {
    if (!receivedInitialResult && !currentState && !activeMutation && app.getHostCapabilities()?.serverTools) {
      runTool('colab_dashboard', { force_refresh: true }, 'Sync');
    }
  }, 1500);

  window.setInterval(() => {
    if (
      document.visibilityState !== 'visible' ||
      activeMutation ||
      autoRefreshInFlight ||
      pendingConfirm ||
      !currentState ||
      !app.getHostCapabilities()?.serverTools
    ) {
      return;
    }
    const hasActivity =
      (currentState.active_operations || []).length > 0 ||
      Number(currentState.usage?.active_assignments || 0) > 0 ||
      (currentState.jobs || []).some((j) => j.state === 'running') ||
      (currentState.transfers || []).some((t) => t.state === 'running') ||
      (currentState.allocations || []).some((a) => a.state === 'allocating') ||
      (currentState.shards || []).some((s) => s.state === 'running') ||
      (currentState.watches || []).some((w) => w.state === 'running');
    if (hasActivity) {
      runTool('colab_dashboard', {}, 'Auto-refresh');
    }
  }, 12000);
}

init();
