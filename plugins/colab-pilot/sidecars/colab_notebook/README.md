# `colab_notebook` — Colab Notebook Sidecar

Live IPython notebook viewer and interactive runner for **Colab Pilot** inside Antigravity's auxiliary (side) pane.

## What it shows

1. **Notebook** (default tab) — renders the nbformat v4.5 `.ipynb` maintained for the conversation's Colab session (`${PLUGIN_DATA}/notebooks/<session>.ipynb`, synced to `/content/<session>.ipynb`), merged with `colab-cli` history logs and live `detached_jobs.json` streams. Includes an interactive bottom composer (`Shift+Enter`) that runs code cells directly on the remote IPython kernel over Jupyter's WebSocket channel and streams `stdout`, `stderr`, `image/png`/`image/jpeg`/`image/svg+xml`, `text/html` tables, and tracebacks back into the notebook.
2. **Jobs** — detached training/eval jobs for the active session with live `tail.txt` output, GPU/VRAM/CPU metrics, Drive sync paths, and one-click agent inspection.
3. **Files** — live `/content` file browser over Jupyter `/api/contents`, with inline previews and one-click inspection of any `.ipynb` on the VM.
4. **Fleet** — multi-VM Compute Unit balance, hourly burn rate, and quick session switcher.

## HTTP API

- `GET /api/state` — conversation/workspace-scoped session resolution, redacted metadata, telemetry, kernel status, notebook cells, detached jobs, and fleet summary (`etag`-supported; proxy tokens are never returned).
- `GET /api/files` — `/api/contents` directory listing and file/notebook preview.
- `GET /api/notebook/export` — downloads an nbformat v4.5 `.ipynb` file.
- `POST /api/notebook/execute` — executes a code cell on the remote IPython kernel and persists outputs to disk + `/content/<session>.ipynb`.
- `POST /api/notebook/cell` — `add`, `update`, `delete`, or `clear_outputs` on local `.ipynb`.
- `POST /api/notebook/sync` — uploads local `.ipynb` to `/content/<session>.ipynb`.
- `POST /api/kernel/interrupt` / `POST /api/kernel/restart` — kernel lifecycle controls.

## Standalone Development

```sh
ANTIGRAVITY_LS_ADDRESS=127.0.0.1:0 \
ANTIGRAVITY_CSRF_TOKEN=dev \
ANTIGRAVITY_SIDECAR_WEB_PORT=8765 \
node --import ~/.gemini/antigravity/lib/node_modules/sidecar_sdk/register_loader.js \
  plugins/colab-pilot/sidecars/colab_notebook/main.mjs
```
