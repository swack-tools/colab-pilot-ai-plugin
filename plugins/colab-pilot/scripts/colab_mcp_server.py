#!/usr/bin/env python3
"""Colab Pilot MCP Server (stdio JSON-RPC 2.0 + MCP Apps UI).

Provides 17 tools for zero-waste Google Colab orchestration and serves the
interactive `ui://colab-pilot/dashboard.html` MCP App resource.
"""

from __future__ import annotations

import argparse
import base64
import fnmatch
import hashlib
import json
import os
import py_compile
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SERVER_VERSION = "1.6.0"
APP_URI = "ui://colab-pilot/dashboard.html"
VALID_TIERS = {
    "H100-highmem",
    "H100",
    "A100-highmem",
    "A100",
    "G4-highmem",
    "G4",
    "L4-highmem",
    "L4",
    "T4-highmem",
    "T4",
    "V5E1-highmem",
    "V5E1",
    "V6E1-highmem",
    "V6E1",
    "NONE-highmem",
    "NONE",
}
RESOURCES_TTL_SEC = 8.0
STATUS_CACHE_TTL_SEC = 8.0
_SEND_LOCK = threading.Lock()
_STATE_FILE_LOCK = threading.Lock()
_ACTIVE_OPS_LOCK = threading.Lock()
_ACTIVE_OPS: dict[str, dict[str, Any]] = {}
_RESOURCES_CACHE_LOCK = threading.Lock()
_RESOURCES_MEM_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_STATUS_CACHE_LOCK = threading.Lock()
_STATUS_CACHE: dict[str, tuple[float, Any]] = {}


def _plugin_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _resolve_colab_bin() -> str:
    for cand in (
        os.environ.get("COLAB_BIN", ""),
        "/Users/allen/.local/bin/colab",
        shutil.which("colab") or "",
    ):
        if cand and os.path.exists(cand):
            return cand
    raise FileNotFoundError("Could not locate `colab` CLI binary")


def _sessions_file() -> Path:
    return Path.home() / ".config" / "colab-cli" / "sessions.json"


def _read_json(path: Path, default: Any) -> Any:
    with _STATE_FILE_LOCK:
        if not path.is_file():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default


def _write_json(path: Path, data: Any) -> None:
    payload = json.dumps(data, indent=2)
    with _STATE_FILE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


_NOTEBOOK_LOCK = threading.Lock()


def _safe_session_filename(session: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(session or "").strip()).strip("._")
    return cleaned or "session"


def _notebook_local_path(data_dir: Path, session: str) -> Path:
    return data_dir / "notebooks" / f"{_safe_session_filename(session)}.ipynb"


def _nb_source_lines(text: str) -> list[str]:
    if not text:
        return []
    return text.splitlines(keepends=True)


def _truncate_nb_text(text: str, limit: int = 128 * 1024) -> str:
    if len(text) <= limit:
        return text
    head = limit // 2
    tail = limit - head
    omitted = len(text) - limit
    return f"{text[:head]}\n... [truncated {omitted} chars] ...\n{text[-tail:]}"


def _rest_sync_notebook(data_dir: Path, session: str, nb: dict[str, Any], timeout: float = 4.0) -> bool:
    """Best-effort REST upload of the session notebook to `/content/<safe_session>.ipynb`."""
    try:
        safe = _safe_session_filename(session)
        rel_path = f"content/{safe}.ipynb"
        payload = {
            "name": f"{safe}.ipynb",
            "path": rel_path,
            "type": "notebook",
            "format": "json",
            "content": nb,
        }
        res = _rest_contents_request(
            data_dir,
            session,
            rel_path,
            method="PUT",
            body=payload,
            timeout=timeout,
        )
        return res is not None
    except Exception:
        return False


def _now_iso_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _init_session_notebook(
    data_dir: Path,
    session: str,
    *,
    endpoint: str = "",
    accelerator: str = "",
    machine_shape: str = "",
    assigned_tier: str = "",
    hardware: dict[str, Any] | None = None,
    sync_remote: bool = True,
) -> Path:
    """Create or refresh a valid nbformat v4.5 `.ipynb` file for a Colab session."""
    safe = _safe_session_filename(session)
    nb_path = _notebook_local_path(data_dir, session)
    now_iso = _now_iso_utc()
    remote_path = f"/content/{safe}.ipynb"
    hw = dict(hardware) if isinstance(hardware, dict) else {}

    with _NOTEBOOK_LOCK:
        existing = _read_json(nb_path, None)
        if not isinstance(existing, dict) or not isinstance(existing.get("cells"), list):
            existing = {
                "nbformat": 4,
                "nbformat_minor": 5,
                "metadata": {
                    "kernelspec": {
                        "display_name": "Python 3 (Google Colab)",
                        "language": "python",
                        "name": "python3",
                    },
                    "language_info": {"name": "python", "version": "3"},
                    "colab_pilot": {
                        "session": session,
                        "created_at": now_iso,
                    },
                },
                "cells": [],
            }

        meta = existing.setdefault("metadata", {})
        meta.setdefault(
            "kernelspec",
            {"display_name": "Python 3 (Google Colab)", "language": "python", "name": "python3"},
        )
        meta.setdefault("language_info", {"name": "python", "version": "3"})
        cp = meta.setdefault("colab_pilot", {})
        cp["session"] = session
        cp.setdefault("created_at", now_iso)
        cp["updated_at"] = now_iso
        cp["remote_path"] = remote_path
        if endpoint:
            cp["endpoint"] = endpoint
            cp["web_url"] = _colab_web_url(endpoint)
        if accelerator:
            cp["accelerator"] = accelerator
        if machine_shape:
            cp["machine_shape"] = machine_shape
        if assigned_tier:
            cp["assigned_tier"] = assigned_tier
        if hw:
            cp["hardware"] = hw

        if not existing["cells"]:
            bullets = [f"# Colab Session: `{session}`\n", "\n"]
            if assigned_tier or accelerator:
                bullets.append(
                    f"- **Hardware:** `{assigned_tier or accelerator}`"
                    + (f" ({machine_shape})" if machine_shape else "")
                    + "\n"
                )
            if hw.get("gpu_name"):
                bullets.append(
                    f"- **GPU:** `{hw['gpu_name']}` ({hw.get('vram_gb', '?')} GB VRAM, "
                    f"BF16={'yes' if hw.get('bf16_supported') else 'no'})\n"
                )
            if hw.get("sys_ram_gb") or hw.get("cpu_count"):
                bullets.append(
                    f"- **Host:** {hw.get('cpu_count', '?')} CPUs, {hw.get('sys_ram_gb', '?')} GB RAM"
                    + (f", NVENC={'yes' if hw.get('hevc_nvenc') else 'no'}" if "hevc_nvenc" in hw else "")
                    + "\n"
                )
            if endpoint:
                bullets.append(f"- **Endpoint:** `{endpoint}`\n")
            bullets.append(f"- **Remote Notebook:** `{remote_path}`\n")
            existing["cells"].append(
                {
                    "id": uuid.uuid4().hex[:12],
                    "cell_type": "markdown",
                    "metadata": {"colab_pilot": {"kind": "session_header", "timestamp": now_iso}},
                    "source": bullets,
                }
            )
            if hw:
                probe_src = (
                    "# Hardware probe captured on session allocation\n"
                    f"hardware = {json.dumps(hw, indent=2)}\n"
                    "print(hardware)\n"
                )
                existing["cells"].append(
                    {
                        "id": uuid.uuid4().hex[:12],
                        "cell_type": "code",
                        "execution_count": 1,
                        "metadata": {"colab_pilot": {"kind": "hardware_probe", "timestamp": now_iso}},
                        "source": _nb_source_lines(probe_src),
                        "outputs": [
                            {
                                "output_type": "stream",
                                "name": "stdout",
                                "text": _nb_source_lines(json.dumps(hw, indent=2) + "\n"),
                            }
                        ],
                    }
                )

        _write_json(nb_path, existing)
        nb_copy = json.loads(json.dumps(existing))

    if sync_remote:
        _rest_sync_notebook(data_dir, session, nb_copy)
    return nb_path


def _record_notebook_cell(
    data_dir: Path,
    session: str,
    *,
    cell_type: str = "code",
    source: str,
    outputs: list[dict[str, Any]] | None = None,
    meta: dict[str, Any] | None = None,
    execution_count: int | None = None,
    upsert_job_id: str | None = None,
    sync_remote: bool = True,
) -> Path:
    """Append or upsert a cell in the session's nbformat v4.5 `.ipynb` file."""
    nb_path = _notebook_local_path(data_dir, session)
    if not nb_path.is_file():
        local_sessions = _read_json(_sessions_file(), {})
        s_rec = local_sessions.get(session) if isinstance(local_sessions, dict) else {}
        if not isinstance(s_rec, dict):
            s_rec = {}
        _init_session_notebook(
            data_dir,
            session,
            endpoint=str(s_rec.get("endpoint") or ""),
            accelerator=str(s_rec.get("accelerator") or ""),
            machine_shape=str(s_rec.get("machine_shape") or ""),
            sync_remote=False,
        )

    now_iso = _now_iso_utc()
    cell_meta = dict(meta) if isinstance(meta, dict) else {}
    cell_meta.setdefault("timestamp", now_iso)

    with _NOTEBOOK_LOCK:
        nb = _read_json(nb_path, None)
        if not isinstance(nb, dict) or not isinstance(nb.get("cells"), list):
            nb = {
                "nbformat": 4,
                "nbformat_minor": 5,
                "metadata": {
                    "kernelspec": {
                        "display_name": "Python 3 (Google Colab)",
                        "language": "python",
                        "name": "python3",
                    },
                    "language_info": {"name": "python", "version": "3"},
                    "colab_pilot": {"session": session, "created_at": now_iso},
                },
                "cells": [],
            }

        nb.setdefault("metadata", {}).setdefault("colab_pilot", {})["updated_at"] = now_iso
        cells = nb["cells"]

        updated = False
        if upsert_job_id:
            for c in cells:
                if not isinstance(c, dict):
                    continue
                cp_m = c.get("metadata", {}).get("colab_pilot", {})
                if isinstance(cp_m, dict) and cp_m.get("job_id") == upsert_job_id:
                    cp_m.update(cell_meta)
                    if outputs is not None and c.get("cell_type") == "code":
                        c["outputs"] = outputs
                    updated = True
                    break

        if not updated:
            next_exec = execution_count
            if cell_type == "code" and next_exec is None:
                max_ec = 0
                for c in cells:
                    if isinstance(c, dict) and isinstance(c.get("execution_count"), int):
                        max_ec = max(max_ec, c["execution_count"])
                next_exec = max_ec + 1

            cell_obj: dict[str, Any] = {
                "id": uuid.uuid4().hex[:12],
                "cell_type": cell_type,
                "metadata": {"colab_pilot": cell_meta},
                "source": _nb_source_lines(source),
            }
            if cell_type == "code":
                cell_obj["execution_count"] = next_exec
                cell_obj["outputs"] = outputs if outputs is not None else []
            cells.append(cell_obj)

        _write_json(nb_path, nb)
        nb_copy = json.loads(json.dumps(nb))

    if sync_remote:
        _rest_sync_notebook(data_dir, session, nb_copy)
    return nb_path


def _run_colab(args: list[str], timeout: float = 120) -> subprocess.CompletedProcess[str]:
    colab_bin = _resolve_colab_bin()
    return subprocess.run(
        [colab_bin, *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _session_is_kernel_busy(session: str) -> bool:
    if not session:
        return False
    local_sessions = _read_json(_sessions_file(), {})
    if not isinstance(local_sessions, dict):
        return False
    meta = local_sessions.get(session)
    if not isinstance(meta, dict):
        return False
    if meta.get("running"):
        return True
    url = str(meta.get("url") or "")
    tok = str(meta.get("token") or "")
    if url and tok and _token_looks_valid(meta.get("token_expires_at")):
        try:
            raw_k = _http_get_runtime_proxy(url, tok, "/api/kernels", timeout=1.5)
            klist = json.loads(raw_k)
            if isinstance(klist, list) and any(isinstance(k, dict) and k.get("execution_state") == "busy" for k in klist):
                return True
        except Exception:
            pass
    return False


def _invalidate_status_cache() -> None:
    with _STATUS_CACHE_LOCK:
        _STATUS_CACHE.clear()
    with _RESOURCES_CACHE_LOCK:
        _RESOURCES_MEM_CACHE.clear()


def _session_has_active_detached_job(data_dir: Path | None, session: str) -> bool:
    if not data_dir or not session:
        return False
    jobs = _read_json(data_dir / "detached_jobs.json", {})
    if not isinstance(jobs, dict):
        return False
    return any(
        isinstance(j, dict) and j.get("session") == session and j.get("state") in {"running", "starting"}
        for j in jobs.values()
    )


def _looks_like_ws_disconnect(res: subprocess.CompletedProcess[str]) -> bool:
    if res.returncode == 0:
        return False
    combined = ((res.stderr or "") + "\n" + (res.stdout or "")).lower()
    return any(
        needle in combined
        for needle in (
            "connection was lost",
            "websocket",
            "connection closed",
            "broken pipe",
            "connection reset",
            "timed out",
            "handshake",
            "closed unexpectedly",
        )
    )


def _run_remote_python_ssh(
    session: str,
    py_code: str,
    env_dict: dict[str, str],
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    code_b64 = base64.b64encode(py_code.encode("utf-8")).decode("ascii")
    env_b64 = base64.b64encode(json.dumps(env_dict).encode("utf-8")).decode("ascii")
    remote_cmd = (
        "python3 -B -u -c "
        f"\"import base64,json,os; os.environ.update(json.loads(base64.b64decode('{env_b64}').decode())); "
        f"exec(compile(base64.b64decode('{code_b64}').decode(), '<colab_pilot>', 'exec'))\""
    )
    return _run_colab(["ssh", "-s", session, "--", remote_cmd], timeout=timeout)


def _run_remote_python(
    session: str,
    py_code: str,
    env_map: dict[str, str] | None = None,
    timeout: float = 60.0,
    prefer_ssh: bool = False,
    data_dir: Path | None = None,
    kernel_only: bool = False,
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Execute Python on a Colab VM with smart SSH routing and automatic WebSocket-drop failover."""
    colab_bin = _resolve_colab_bin()
    env_dict = {str(k): str(v) for k, v in (env_map or {}).items()}

    if kernel_only:
        env_flags: list[str] = []
        for k, v in env_dict.items():
            env_flags.extend(["--env", f"{k}={v}"])
        res = subprocess.run(
            [colab_bin, "exec", "-s", session, *env_flags],
            input=py_code,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return res, "kernel"

    use_ssh = prefer_ssh or _session_is_kernel_busy(session) or _session_has_active_detached_job(data_dir, session)
    if use_ssh:
        try:
            res = _run_remote_python_ssh(session, py_code, env_dict, timeout=timeout)
            if res.returncode == 0 or prefer_ssh:
                return res, "ssh"
        except subprocess.TimeoutExpired:
            if prefer_ssh:
                raise
        # Fall back to colab exec if ssh is unavailable on this runtime

    env_flags = []
    for k, v in env_dict.items():
        env_flags.extend(["--env", f"{k}={v}"])
    try:
        res = subprocess.run(
            [colab_bin, "exec", "-s", session, *env_flags],
            input=py_code,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        if not use_ssh:
            ssh_res = _run_remote_python_ssh(session, py_code, env_dict, timeout=min(timeout, 45.0))
            return ssh_res, "ssh_failover"
        raise

    if not use_ssh and _looks_like_ws_disconnect(res):
        try:
            ssh_res = _run_remote_python_ssh(session, py_code, env_dict, timeout=timeout)
            if ssh_res.returncode == 0:
                return ssh_res, "ssh_failover"
        except Exception:
            pass
    return res, "kernel"


def _ensure_remote_dirs(session: str, dirs: list[str], timeout: float = 25.0) -> None:
    targets = sorted({d.rstrip("/") for d in dirs if d and d.rstrip("/") not in {"", "/", "/content"}})
    if not targets:
        return
    py = "import os\nfor d in " + repr(targets) + ":\n    os.makedirs(d, exist_ok=True)\n"
    res, _ = _run_remote_python(session, py, timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(f"Failed to create remote directories {targets}: {(res.stderr or res.stdout).strip()[:200]}")


def _parse_usage(data_dir: Path) -> dict[str, Any]:
    prev = _read_json(data_dir / "usage_cache.json", None)
    txt = ""
    err_detail = ""
    cli_installed = True
    ok = False
    try:
        res = _run_colab(["usage"], timeout=12)
        txt = res.stdout or ""
        ok = res.returncode == 0
        if not ok:
            err_detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()[:200]
    except FileNotFoundError:
        cli_installed = False
        err_detail = "colab CLI not found"
    except subprocess.TimeoutExpired:
        err_detail = "colab usage timed out"

    m_bal = re.search(r"Current balance:\s*([0-9.]+)", txt)
    m_rate = re.search(r"Usage rate:\s*([0-9.]+)/hr", txt)
    m_cnt = re.search(r"Active assignments:\s*(\d+)", txt)
    if (not ok or m_bal is None) and isinstance(prev, dict) and "balance" in prev:
        stale = dict(prev)
        stale["cli_installed"] = cli_installed
        stale["stale"] = True
        if err_detail:
            stale["raw_error"] = err_detail
        return stale

    parsed = {
        "cli_installed": cli_installed,
        "balance": float(m_bal.group(1)) if m_bal else 0.0,
        "rate_hourly": float(m_rate.group(1)) if m_rate else 0.0,
        "active_assignments": int(m_cnt.group(1)) if m_cnt else 0,
        "raw": txt.strip(),
        "stale": False,
        "updated_at": time.time(),
    }
    if err_detail:
        parsed["raw_error"] = err_detail
    _write_json(data_dir / "usage_cache.json", parsed)
    return parsed


def _colab_web_url(endpoint: str) -> str:
    if not endpoint:
        return ""
    host = "https://colab.research.google.com"
    dbu = urllib.parse.quote(f"/tun/m/{endpoint}", safe="")
    return f"{host}/notebooks/empty.ipynb?dbu={dbu}#datalabBackendUrl={host}/tun/m/{endpoint}"


_SESSION_LINE_RE = re.compile(
    r"^\s*\[([^\]]+)\]\s+(\S+)\s*\|\s*Hardware:\s*([^|]+?)\s*\|\s*Shape:\s*([^|]+?)\s*\|\s*Variant:\s*([^|\n]+?)(?:\s*\|\s*Status:\s*(.+))?$"
)


def _parse_sessions_output(txt: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for ln in txt.splitlines():
        m = _SESSION_LINE_RE.match(ln)
        if not m:
            continue
        out.append(
            {
                "name": m.group(1).strip(),
                "endpoint": m.group(2).strip(),
                "hardware": m.group(3).strip(),
                "shape": m.group(4).strip(),
                "variant": m.group(5).strip(),
                "status": (m.group(6) or "").strip(),
            }
        )
    return out


def _list_active_ops() -> list[dict[str, Any]]:
    now = time.time()
    with _ACTIVE_OPS_LOCK:
        items = list(_ACTIVE_OPS.values())
    return [
        {
            "tool": op["tool"],
            "session": op.get("session") or "",
            "elapsed_sec": round(max(0.0, now - float(op["started_at"])), 1),
        }
        for op in items
    ]


def _colab_python_bin() -> str:
    try:
        colab_bin = _resolve_colab_bin()
        with open(colab_bin, "r", encoding="utf-8", errors="ignore") as f:
            first = f.readline().strip()
        if first.startswith("#!"):
            interp = first[2:].strip().split()[0]
            if interp and os.path.exists(interp):
                return interp
    except Exception:
        pass
    return sys.executable


def _unassign_endpoint(endpoint: str) -> None:
    py_bin = _colab_python_bin()
    res = subprocess.run(
        [
            py_bin,
            "-B",
            "-c",
            "import sys; from colab_cli.common import state; state.client.unassign(sys.argv[1])",
            endpoint,
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if res.returncode != 0:
        raise RuntimeError((res.stderr or res.stdout or f"unassign failed ({res.returncode})").strip())


def _parse_colab_resources_payload(raw_resources: str, raw_kernels: str = "") -> dict[str, Any]:
    txt = (raw_resources or "").lstrip()
    if txt.startswith(")]}'"):
        txt = txt[4:].lstrip()
    data = json.loads(txt) if txt else {}
    out: dict[str, Any] = {}

    mem = data.get("memory") if isinstance(data.get("memory"), dict) else {}
    mem_tot = int(mem.get("totalBytes") or 0)
    mem_free = int(mem.get("freeBytes") or 0)
    if mem_tot > 0:
        mem_used = max(0, mem_tot - mem_free)
        out["ram_total_gb"] = round(mem_tot / (1024**3), 1)
        out["ram_used_gb"] = round(mem_used / (1024**3), 1)
        out["ram_pct"] = round((mem_used * 100.0) / mem_tot, 1)

    gpus = data.get("gpus") if isinstance(data.get("gpus"), list) else []
    if gpus and isinstance(gpus[0], dict):
        g = gpus[0]
        raw_gu = float(g.get("gpuUtilization", 0.0) or 0.0)
        raw_mu = float(g.get("memoryUtilization", 0.0) or 0.0)
        gu_pct = raw_gu if raw_gu > 1.0 else raw_gu * 100.0
        mu_pct = raw_mu if raw_mu > 1.0 else raw_mu * 100.0
        v_used = int(g.get("memoryUsedBytes") or 0)
        v_tot = int(g.get("memoryTotalBytes") or 0)
        out["gpu_name"] = g.get("name")
        out["gpu_util_pct"] = round(min(100.0, max(0.0, gu_pct)), 1)
        out["gpu_mem_util_pct"] = round(min(100.0, max(0.0, mu_pct)), 1)
        if v_tot > 0:
            out["vram_total_gb"] = round(v_tot / (1024**3), 1)
            out["vram_used_gb"] = round(max(0, v_used) / (1024**3), 1)
            out["vram_pct"] = round((max(0, v_used) * 100.0) / v_tot, 1)
        out["gpu_ever_used"] = bool(g.get("everUsed", False))

    disks = data.get("disks") if isinstance(data.get("disks"), list) else []
    chosen_disk = None
    for d in disks:
        if isinstance(d, dict) and isinstance(d.get("filesystem"), dict):
            if d["filesystem"].get("label") == "kernel":
                chosen_disk = d["filesystem"]
                break
    if chosen_disk is None and disks and isinstance(disks[0], dict) and isinstance(disks[0].get("filesystem"), dict):
        chosen_disk = disks[0]["filesystem"]
    if chosen_disk:
        d_tot = int(chosen_disk.get("totalBytes") or 0)
        d_used = int(chosen_disk.get("usedBytes") or 0)
        if d_tot > 0:
            out["disk_total_gb"] = round(d_tot / (1024**3), 1)
            out["disk_used_gb"] = round(max(0, d_used) / (1024**3), 1)
            out["disk_pct"] = round((max(0, d_used) * 100.0) / d_tot, 1)

    if raw_kernels:
        try:
            klist = json.loads(raw_kernels)
            if isinstance(klist, list):
                out["kernel_count"] = len(klist)
                if klist:
                    is_busy = any(isinstance(k, dict) and k.get("execution_state") == "busy" for k in klist)
                    out["kernel_state"] = "busy" if is_busy else "idle"
        except Exception:
            pass

    return out


def _http_get_runtime_proxy(proxy_url: str, token: str, subpath: str, timeout: float = 2.2) -> str:
    req = urllib.request.Request(
        f"{proxy_url.rstrip('/')}{subpath}",
        headers={
            "X-Colab-Runtime-Proxy-Token": token,
            "X-Colab-Client-Agent": "colab-cli",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _fetch_single_vm_http_resources(endpoint: str, proxy_url: str, token: str) -> dict[str, Any] | None:
    if not endpoint or not proxy_url or not token:
        return None
    now = time.monotonic()
    with _RESOURCES_CACHE_LOCK:
        cached = _RESOURCES_MEM_CACHE.get(endpoint)
        if cached and (now - cached[0]) < RESOURCES_TTL_SEC:
            return dict(cached[1])
    try:
        raw_res = _http_get_runtime_proxy(proxy_url, token, "/api/colab/resources", timeout=2.2)
    except Exception:
        return None
    raw_kernels = ""
    try:
        raw_kernels = _http_get_runtime_proxy(proxy_url, token, "/api/kernels", timeout=1.5)
    except Exception:
        pass
    try:
        parsed = _parse_colab_resources_payload(raw_res, raw_kernels)
    except Exception:
        return None
    with _RESOURCES_CACHE_LOCK:
        _RESOURCES_MEM_CACHE[endpoint] = (time.monotonic(), dict(parsed))
    return parsed


def _token_looks_valid(expires_at_iso: Any) -> bool:
    if not expires_at_iso:
        return True
    try:
        dt = datetime.fromisoformat(str(expires_at_iso).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (dt - datetime.now(timezone.utc)).total_seconds() > 120.0
    except Exception:
        return True


def _fetch_proxy_tokens_fallback(data_dir: Path, force_refresh: bool = False) -> dict[str, dict[str, str]]:
    cache_path = data_dir / "proxy_tokens_cache.json"
    cached = _read_json(cache_path, {})
    now = time.time()
    if not force_refresh and isinstance(cached, dict) and (now - float(cached.get("updated_at") or 0)) < 300.0:
        tokens = cached.get("tokens")
        if isinstance(tokens, dict):
            return tokens
    try:
        colab_bin = Path(_resolve_colab_bin())
        if "colab_cli" not in colab_bin.read_text(encoding="utf-8", errors="ignore"):
            return {}
        py_bin = _colab_python_bin()
        res = subprocess.run(
            [
                py_bin,
                "-B",
                "-c",
                "import json; from colab_cli.common import state; "
                "print(json.dumps({a.endpoint: {'url': a.runtime_proxy_info.url, 'token': a.runtime_proxy_info.token, "
                "'token_expires_at': getattr(a.runtime_proxy_info, 'token_expires_in_seconds', None)} "
                "for a in state.client.list_assignments() if a.runtime_proxy_info}))",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5.0,
        )
        if res.returncode == 0 and res.stdout.strip():
            tokens = json.loads(res.stdout.strip())
            if isinstance(tokens, dict):
                _write_json(cache_path, {"updated_at": now, "tokens": tokens})
                # Also refresh stale tokens in local sessions.json if matching endpoints exist
                local_sessions = _read_json(_sessions_file(), {})
                if isinstance(local_sessions, dict) and local_sessions:
                    dirty = False
                    for _sname, smeta in local_sessions.items():
                        if not isinstance(smeta, dict):
                            continue
                        ep = str(smeta.get("endpoint") or "")
                        if ep and ep in tokens and isinstance(tokens[ep], dict):
                            if tokens[ep].get("url"):
                                smeta["url"] = tokens[ep]["url"]
                            if tokens[ep].get("token"):
                                smeta["token"] = tokens[ep]["token"]
                            exp_sec = tokens[ep].get("token_expires_at")
                            if isinstance(exp_sec, (int, float)) and exp_sec > 0:
                                smeta["token_expires_at"] = datetime.fromtimestamp(
                                    now + float(exp_sec), tz=timezone.utc
                                ).isoformat()
                            dirty = True
                    if dirty:
                        try:
                            _write_json(_sessions_file(), local_sessions)
                        except Exception:
                            pass
                return tokens
    except Exception:
        pass
    return {}


def _get_session_proxy(data_dir: Path, session: str, force_refresh: bool = False) -> tuple[str, str, str] | None:
    """Return (endpoint, proxy_url, token) for a session, refreshing stale proxy tokens when needed."""
    local_sessions = _read_json(_sessions_file(), {})
    meta = local_sessions.get(session) if isinstance(local_sessions, dict) else None
    ep = str(meta.get("endpoint") or "") if isinstance(meta, dict) else ""
    url = str(meta.get("url") or "") if isinstance(meta, dict) else ""
    tok = str(meta.get("token") or "") if isinstance(meta, dict) else ""
    exp = meta.get("token_expires_at") if isinstance(meta, dict) else None

    if not force_refresh and url and tok and _token_looks_valid(exp):
        return (ep, url, tok)

    if ep or force_refresh:
        refreshed = _fetch_proxy_tokens_fallback(data_dir, force_refresh=True)
        if ep and ep in refreshed and isinstance(refreshed[ep], dict):
            r_url = str(refreshed[ep].get("url") or url)
            r_tok = str(refreshed[ep].get("token") or tok)
            if r_url and r_tok:
                return (ep, r_url, r_tok)

    if url and tok:
        return (ep, url, tok)
    return None


def _normalize_contents_relpath(remote_path: str) -> str | None:
    """Map `/content/...` to a Jupyter `/api/contents` relative path, or None if outside `/content`."""
    p = (remote_path or "").strip()
    if not p or p in {"/content", "/content/", "content", "content/", "."}:
        return ""
    if p.startswith("/content/"):
        return p[len("/content/"):].strip("/")
    if not p.startswith("/"):
        return p.strip("/")
    return None


def _rest_contents_request(
    data_dir: Path,
    session: str,
    remote_path: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    content: int = 1,
    timeout: float = 10.0,
) -> dict[str, Any] | None:
    """Direct HTTP REST call to Jupyter `/api/contents/<path>` (zero WebSockets)."""
    rel = _normalize_contents_relpath(remote_path)
    if rel is None:
        return None
    proxy = _get_session_proxy(data_dir, session, force_refresh=False)
    if not proxy:
        return None

    for attempt in range(2):
        _ep, proxy_url, token = proxy
        quoted = urllib.parse.quote(rel, safe="/")
        q = f"?content={content}&authuser=0" if method == "GET" else "?authuser=0"
        full_url = f"{proxy_url.rstrip('/')}/api/contents/{quoted}{q}"
        data_bytes = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "X-Colab-Runtime-Proxy-Token": token,
            "X-Colab-Client-Agent": "colab-cli",
            "Accept": "application/json",
        }
        if data_bytes is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(full_url, data=data_bytes, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                if not raw.strip():
                    return {"ok": True, "status": resp.status}
                return json.loads(raw)
        except urllib.error.HTTPError as he:
            if he.code in (401, 403) and attempt == 0:
                refreshed = _get_session_proxy(data_dir, session, force_refresh=True)
                if refreshed:
                    proxy = refreshed
                    continue
            if he.code == 404:
                raise FileNotFoundError(f"Remote path not found: {remote_path}")
            raise
    return None


def _rest_download_bytes(data_dir: Path, session: str, remote_path: str, timeout: float = 15.0) -> bytes | None:
    """Download a file under `/content/...` via HTTP REST `/api/contents`, or return None if unavailable."""
    try:
        obj = _rest_contents_request(data_dir, session, remote_path, method="GET", content=1, timeout=timeout)
    except FileNotFoundError:
        return None
    except Exception:
        return None
    if not isinstance(obj, dict) or obj.get("type") == "directory":
        return None
    fmt = obj.get("format")
    content_val = obj.get("content")
    if content_val is None:
        return None
    if fmt == "base64":
        return base64.b64decode(str(content_val))
    if fmt == "json":
        return json.dumps(content_val).encode("utf-8")
    return str(content_val).encode("utf-8")


def _rest_restart_kernel(data_dir: Path, session: str, timeout: float = 15.0) -> dict[str, Any] | None:
    proxy = _get_session_proxy(data_dir, session, force_refresh=False)
    if not proxy:
        return None
    _ep, proxy_url, token = proxy
    local_sessions = _read_json(_sessions_file(), {})
    meta = local_sessions.get(session) if isinstance(local_sessions, dict) else {}
    kernel_id = str(meta.get("kernel_id") or "") if isinstance(meta, dict) else ""
    if not kernel_id:
        try:
            klist = json.loads(_http_get_runtime_proxy(proxy_url, token, "/api/kernels", timeout=4.0))
            if isinstance(klist, list) and klist and isinstance(klist[0], dict):
                kernel_id = str(klist[0].get("id") or "")
        except Exception:
            return None
    if not kernel_id:
        return None
    req = urllib.request.Request(
        f"{proxy_url.rstrip('/')}/api/kernels/{urllib.parse.quote(kernel_id)}/restart",
        data=b"{}",
        headers={
            "X-Colab-Runtime-Proxy-Token": token,
            "X-Colab-Client-Agent": "colab-cli",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {"kernel_id": kernel_id, "restarted": True}


def _record_vm_cpu_telemetry(data_dir: Path, session: str, payload: dict[str, Any]) -> None:
    if not session or payload.get("cpu_pct") is None:
        return
    path = data_dir / "vm_telemetry.json"
    cur = _read_json(path, {})
    if not isinstance(cur, dict):
        cur = {}
    cur[session] = {
        "cpu_pct": payload.get("cpu_pct"),
        "cpu_count": payload.get("cpu_count"),
        "load_1m": payload.get("load_1m"),
        "sampled_at": float(payload.get("sampled_at") or time.time()),
        "source": str(payload.get("source") or "probe"),
    }
    _write_json(path, cur)


def _get_leases(data_dir: Path) -> dict[str, dict[str, Any]]:
    raw = _read_json(data_dir / "kept_sessions.json", {})
    if not isinstance(raw, dict):
        return {}
    now = time.time()
    active = {k: v for k, v in raw.items() if isinstance(v, dict) and float(v.get("expires_at", 0)) > now}
    if len(active) != len(raw):
        _write_json(data_dir / "kept_sessions.json", active)
    return active


def _find_rclone_conf(explicit: str = "") -> Path | None:
    cands = [
        explicit,
        str(Path.home() / ".config" / "rclone" / "colab_gdrive_root.conf"),
        str(Path.home() / ".config" / "rclone" / "rclone.conf"),
    ]
    for c in cands:
        if c:
            p = Path(c).expanduser()
            if p.is_file():
                return p
    return None


def _detect_rclone_remote(conf_path: Path) -> str:
    txt = conf_path.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"^\[([^\]]+)\]", txt, flags=re.MULTILINE)
    return m.group(1).strip() if m else "gdrive_root"


def _get_keepalive_status(data_dir: Path) -> dict[str, Any]:
    st = _read_json(data_dir / "keepalive_daemon.json", {})
    if not isinstance(st, dict):
        return {"running": False}
    pid = int(st.get("pid") or 0)
    alive = False
    if pid > 0:
        try:
            os.kill(pid, 0)
            alive = True
        except OSError:
            alive = False
    if not alive:
        return {"running": False, "pid": None, "last_tick_at": st.get("last_tick_at")}
    out = dict(st)
    out["running"] = True
    return out


def _ensure_keepalive_daemon(data_dir: Path) -> dict[str, Any]:
    st = _get_keepalive_status(data_dir)
    if st.get("running") and st.get("pid"):
        return st
    interval = float(os.environ.get("COLAB_KEEPALIVE_INTERVAL_SEC", "150") or 150)
    log_path = data_dir / "keepalive_daemon.log"
    data_dir.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as lf:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-B",
                os.path.abspath(__file__),
                "--data-dir",
                str(data_dir),
                "--keepalive-daemon",
                "--interval",
                str(interval),
            ],
            stdin=subprocess.DEVNULL,
            stdout=lf,
            stderr=lf,
            start_new_session=True,
        )
    rec = {
        "pid": proc.pid,
        "started_at": time.time(),
        "last_tick_at": None,
        "interval_sec": interval,
        "pings": {},
    }
    _write_json(data_dir / "keepalive_daemon.json", rec)
    rec["running"] = True
    return rec


def _run_keepalive_tick(data_dir: Path) -> bool:
    leases = _get_leases(data_dir)
    jobs = _read_json(data_dir / "detached_jobs.json", {})
    if not isinstance(jobs, dict):
        jobs = {}

    jobs_dirty = False
    for job_id, job in list(jobs.items()):
        if not isinstance(job, dict):
            continue
        if job.get("state") == "running" and job.get("session"):
            sess = str(job["session"])
            tmp_dir = Path(tempfile.mkdtemp(prefix="colab_ka_"))
            try:
                st_local = tmp_dir / "status.json"
                r_st = _run_colab(
                    ["download", "-s", sess, f"/content/.colab_jobs/{job_id}/status.json", str(st_local)],
                    timeout=20,
                )
                if r_st.returncode == 0 and st_local.is_file():
                    st_obj = json.loads(st_local.read_text(encoding="utf-8"))
                    job.update(
                        {
                            "state": st_obj.get("state", "running"),
                            "gpu_util": st_obj.get("gpu_util"),
                            "vram_used": st_obj.get("vram_used"),
                            "cpu_pct": st_obj.get("cpu_pct"),
                            "cpu_count": st_obj.get("cpu_count"),
                            "load_1m": st_obj.get("load_1m"),
                            "exit_code": st_obj.get("exit_code"),
                            "last_drive_sync_ts": st_obj.get("last_drive_sync_ts"),
                            "synced_file_count": st_obj.get("synced_file_count"),
                        }
                    )
                    if st_obj.get("cpu_pct") is not None:
                        _record_vm_cpu_telemetry(
                            data_dir,
                            sess,
                            {
                                "cpu_pct": st_obj.get("cpu_pct"),
                                "cpu_count": st_obj.get("cpu_count"),
                                "load_1m": st_obj.get("load_1m"),
                                "sampled_at": st_obj.get("heartbeat_ts") or time.time(),
                                "source": "detached_job",
                            },
                        )
                    jobs_dirty = True
            except Exception:
                pass
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

    # Auto-stop reaper for completed/failed detached jobs with auto_stop_vm=True
    for job_id, job in list(jobs.items()):
        if not isinstance(job, dict):
            continue
        if job.get("state") in {"completed", "failed"} and job.get("auto_stop_vm") and not job.get("vm_auto_stopped"):
            sess = str(job.get("session") or "")
            if not sess:
                continue
            still_running = any(
                isinstance(o, dict) and o.get("session") == sess and o.get("state") == "running"
                for o in jobs.values()
            )
            if not still_running and sess not in leases:
                try:
                    r_stop = _run_colab(["stop", "-s", sess], timeout=45)
                    if r_stop.returncode == 0:
                        job["vm_auto_stopped"] = True
                        job["vm_auto_stopped_at"] = time.time()
                        jobs_dirty = True
                except Exception:
                    pass

    if jobs_dirty:
        _write_json(data_dir / "detached_jobs.json", jobs)

    keepalive_sessions = set(leases.keys()) | {
        str(j["session"])
        for j in jobs.values()
        if isinstance(j, dict) and j.get("state") == "running" and j.get("session")
    }
    state_path = data_dir / "keepalive_daemon.json"
    if not keepalive_sessions:
        try:
            if state_path.exists():
                state_path.unlink()
        except OSError:
            pass
        return False

    cur = _read_json(state_path, {})
    if not isinstance(cur, dict):
        cur = {}
    pings = cur.get("pings") if isinstance(cur.get("pings"), dict) else {}
    local_sessions = _read_json(_sessions_file(), {})
    if not isinstance(local_sessions, dict):
        local_sessions = {}

    for sess in sorted(keepalive_sessions):
        try:
            _run_colab(["ls", "-s", sess, "content"], timeout=20)
        except Exception:
            pass
        sess_meta = local_sessions.get(sess) if isinstance(local_sessions.get(sess), dict) else {}
        is_busy = bool(sess_meta.get("running"))
        if not is_busy and sess_meta.get("url") and sess_meta.get("token"):
            try:
                raw_k = _http_get_runtime_proxy(str(sess_meta["url"]), str(sess_meta["token"]), "/api/kernels", timeout=1.5)
                klist = json.loads(raw_k)
                if isinstance(klist, list) and any(isinstance(k, dict) and k.get("execution_state") == "busy" for k in klist):
                    is_busy = True
            except Exception:
                pass
        if not is_busy:
            cpu_probe = (
                "import json, os, time\n"
                "def _rd():\n"
                "    p = [int(x) for x in open('/proc/stat').readline().split()[1:]]\n"
                "    return sum(p), p[3] + (p[4] if len(p) > 4 else 0)\n"
                "t0, i0 = _rd(); time.sleep(0.2); t1, i1 = _rd()\n"
                "print('KA_CPU:' + json.dumps({'cpu_pct': round(100.0 * (1.0 - (i1 - i0) / max(1, t1 - t0)), 1), "
                "'cpu_count': os.cpu_count(), 'load_1m': round(os.getloadavg()[0], 2)}))\n"
            )
            try:
                ex_res, _ = _run_remote_python(sess, cpu_probe, timeout=20, data_dir=data_dir)
                if ex_res.returncode == 0 and ex_res.stdout:
                    for ln in ex_res.stdout.splitlines():
                        if ln.startswith("KA_CPU:"):
                            cpu_obj = json.loads(ln.split("KA_CPU:", 1)[1])
                            cpu_obj["sampled_at"] = time.time()
                            cpu_obj["source"] = "keepalive"
                            _record_vm_cpu_telemetry(data_dir, sess, cpu_obj)
                            break
            except Exception:
                pass
        prev_p = pings.get(sess) if isinstance(pings.get(sess), dict) else {}
        pings[sess] = {
            "ping_count": int(prev_p.get("ping_count", 0)) + 1,
            "last_ping_at": time.time(),
        }

    cur.update(
        {
            "pid": os.getpid(),
            "started_at": cur.get("started_at") or time.time(),
            "last_tick_at": time.time(),
            "pings": pings,
        }
    )
    _write_json(state_path, cur)
    return True


def _run_keepalive_daemon(data_dir: Path, interval: float) -> int:
    interval = max(0.1, float(interval))
    initial_wait = min(interval, 0.25 if interval < 5.0 else 1.5)
    time.sleep(initial_wait)
    while True:
        try:
            keep_going = _run_keepalive_tick(data_dir)
            if not keep_going:
                return 0
        except Exception:
            pass
        time.sleep(interval)


def _run_transfer_worker(data_dir: Path, spec_path: Path) -> int:
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    transfer_id = str(spec["transfer_id"])
    kind = str(spec.get("kind") or "drive_stage")
    conf_path = Path(str(spec["conf_path"]))
    session = str(spec.get("session") or "")
    remote_path = str(spec.get("remote_path") or "")
    log_file = Path(str(spec["log_file"]))
    log_file.parent.mkdir(parents=True, exist_ok=True)

    def _update(patch: dict[str, Any]) -> None:
        jobs = _read_json(data_dir / "transfer_jobs.json", {})
        if not isinstance(jobs, dict):
            jobs = {}
        rec = jobs.get(transfer_id) if isinstance(jobs.get(transfer_id), dict) else {}
        rec.update(patch)
        jobs[transfer_id] = rec
        _write_json(data_dir / "transfer_jobs.json", jobs)

    try:
        if kind == "drive_pull":
            drive_source = str(spec["drive_source"])
            extract_archives = bool(spec.get("extract_archives", False))
            extract_dir = str(spec.get("extract_dir") or remote_path)
            include_pats = list(spec.get("include") or [])
            exclude_pats = list(spec.get("exclude") or [])
            conf_b64 = base64.b64encode(conf_path.read_bytes()).decode("ascii")
            remote_xfer_dir = f"/content/.colab_transfers/{transfer_id}"
            remote_status = f"{remote_xfer_dir}/status.json"
            worker_src = (
                "import json, os, shutil, subprocess, sys, time\n"
                "from pathlib import Path\n"
                f"xfer_dir = {remote_xfer_dir!r}\n"
                f"status_p = {remote_status!r}\n"
                f"src = {drive_source!r}\n"
                f"dst = {remote_path!r}\n"
                f"ext = {extract_archives!r}\n"
                f"ext_dir = {extract_dir!r} or dst\n"
                f"inc = {include_pats!r}\n"
                f"exc = {exclude_pats!r}\n"
                "rc = '/root/.config/rclone/rclone.conf'\n"
                "def _wst(d):\n"
                "    tmp = status_p + '.tmp'\n"
                "    with open(tmp, 'w', encoding='utf-8') as f: json.dump(d, f)\n"
                "    os.replace(tmp, status_p)\n"
                "t0 = time.time()\n"
                "_wst({'state': 'running', 'phase': 'vm_pull', 'started_at': t0, 'heartbeat_ts': t0})\n"
                "try:\n"
                "    if not shutil.which('rclone'):\n"
                "        subprocess.run(['bash', '-c', 'apt-get update -qq && apt-get install -y -qq rclone >/dev/null'], check=True)\n"
                "    src_leaf = src.rstrip('/').rsplit('/', 1)[-1]\n"
                "    dst_leaf = dst.rstrip('/').rsplit('/', 1)[-1]\n"
                "    is_single = (not dst.endswith('/')) and ('.' in src_leaf) and (src_leaf == dst_leaf or '.' in dst_leaf)\n"
                "    if is_single:\n"
                "        os.makedirs(os.path.dirname(dst) or '/content', exist_ok=True)\n"
                "        cmd = ['rclone', 'copyto', src, dst, '--config', rc, '--drive-chunk-size', '128M']\n"
                "        subprocess.run(cmd, check=True)\n"
                "        targets = [dst]\n"
                "    else:\n"
                "        os.makedirs(dst, exist_ok=True)\n"
                "        cmd = ['rclone', 'copy', src, dst, '--config', rc, '--transfers', '8', '--drive-chunk-size', '128M']\n"
                "        for p in inc: cmd.extend(['--include', p])\n"
                "        for p in exc: cmd.extend(['--exclude', p])\n"
                "        subprocess.run(cmd, check=True)\n"
                "        targets = []\n"
                "        for r, _d, fs in os.walk(dst):\n"
                "            for fn in fs: targets.append(os.path.join(r, fn))\n"
                "    extracted = []\n"
                "    if ext:\n"
                "        os.makedirs(ext_dir, exist_ok=True)\n"
                "        for tp in targets:\n"
                "            if tp.lower().endswith(('.tar', '.tar.gz', '.tgz')):\n"
                "                subprocess.run(['tar', '-xf', tp, '-C', ext_dir], check=True)\n"
                "                extracted.append(tp)\n"
                "    _wst({'state': 'completed', 'phase': 'done', 'files': len(targets), 'extracted': extracted, 'finished_at': time.time()})\n"
                "except Exception as e:\n"
                "    _wst({'state': 'failed', 'error': str(e)[:400], 'finished_at': time.time()})\n"
                "    sys.exit(1)\n"
            )
            launch_py = (
                "import base64, os, subprocess, sys\n"
                "from pathlib import Path\n"
                "for p_str in ('/root/.config/rclone/rclone.conf', '/content/rclone.conf'):\n"
                "    rc = Path(p_str)\n"
                "    rc.parent.mkdir(parents=True, exist_ok=True)\n"
                "    rc.write_bytes(base64.b64decode(os.environ['RCLONE_CONF_B64']))\n"
                "    os.chmod(rc, 0o600)\n"
                f"xd = {remote_xfer_dir!r}\n"
                "os.makedirs(xd, exist_ok=True)\n"
                f"ws = {worker_src!r}\n"
                "wp = xd + '/_xfer.py'\n"
                "open(wp, 'w', encoding='utf-8').write(ws)\n"
                "p = subprocess.Popen(['nohup', sys.executable, '-u', wp], stdin=subprocess.DEVNULL, "
                "stdout=open(xd + '/rclone.log', 'w'), stderr=subprocess.STDOUT, start_new_session=True)\n"
                "print('REMOTE_XFER_LAUNCHED:' + str(p.pid))\n"
            )
            p_res, _ = _run_remote_python(
                session,
                launch_py,
                env_map={
                    "RCLONE_CONF_B64": conf_b64,
                    "SRC_DRIVE": drive_source,
                    "DST_PATH": remote_path,
                    "EXTRACT_ARCHIVES": "1" if extract_archives else "0",
                    "EXTRACT_DIR": extract_dir,
                },
                timeout=90,
                data_dir=data_dir,
            )
            with open(log_file, "a", encoding="utf-8") as lf:
                lf.write((p_res.stdout or "") + (p_res.stderr or ""))
            if p_res.returncode != 0:
                _update(
                    {
                        "state": "failed",
                        "error": f"drive_pull launch failed: {(p_res.stderr or p_res.stdout).strip()[:240]}",
                        "finished_at": time.time(),
                    }
                )
                return 1
            # Backward-compatible synchronous mock shortcut (if mock returned DRIVE_PULL_JSON directly)
            sync_info: dict[str, Any] | None = None
            for ln in (p_res.stdout or "").splitlines():
                if ln.startswith("DRIVE_PULL_JSON:"):
                    sync_info = json.loads(ln.split("DRIVE_PULL_JSON:", 1)[1])
                    break
            if sync_info is not None:
                _update(
                    {
                        "state": "completed",
                        "phase": "done",
                        "percent": 100.0,
                        "pulled_to_vm": True,
                        "remote_path": remote_path,
                        "file_count": sync_info.get("files"),
                        "extracted": sync_info.get("extracted", []),
                        "finished_at": time.time(),
                    }
                )
                return 0
            # Poll detached VM transfer status over REST /api/contents (zero WebSocket)
            poll_deadline = time.monotonic() + 3600.0
            while time.monotonic() < poll_deadline:
                st_bytes = _rest_download_bytes(data_dir, session, remote_status, timeout=15.0)
                if st_bytes is None:
                    tmp_st = Path(tempfile.mkdtemp(prefix="colab_xp_"))
                    try:
                        lp = tmp_st / "status.json"
                        r_dl = _run_colab(["download", "-s", session, remote_status, str(lp)], timeout=20)
                        if r_dl.returncode == 0 and lp.is_file():
                            st_bytes = lp.read_bytes()
                    finally:
                        shutil.rmtree(tmp_st, ignore_errors=True)
                if st_bytes:
                    try:
                        st_obj = json.loads(st_bytes.decode("utf-8", errors="replace"))
                    except Exception:
                        st_obj = {}
                    if st_obj.get("state") == "completed":
                        _update(
                            {
                                "state": "completed",
                                "phase": "done",
                                "percent": 100.0,
                                "pulled_to_vm": True,
                                "remote_path": remote_path,
                                "file_count": st_obj.get("files"),
                                "extracted": st_obj.get("extracted", []),
                                "finished_at": time.time(),
                            }
                        )
                        return 0
                    if st_obj.get("state") == "failed":
                        _update(
                            {
                                "state": "failed",
                                "error": str(st_obj.get("error") or "drive_pull failed on VM"),
                                "finished_at": time.time(),
                            }
                        )
                        return 1
                time.sleep(2.0)
            _update({"state": "failed", "error": "drive_pull timed out waiting for VM completion", "finished_at": time.time()})
            return 1

        if kind == "vm_to_drive":
            drive_dest = str(spec["drive_dest"])
            include_pats = list(spec.get("include") or [])
            exclude_pats = list(spec.get("exclude") or [])
            conf_b64 = base64.b64encode(conf_path.read_bytes()).decode("ascii")
            remote_xfer_dir = f"/content/.colab_transfers/{transfer_id}"
            remote_status = f"{remote_xfer_dir}/status.json"
            worker_src = (
                "import json, os, shutil, subprocess, sys, time\n"
                f"status_p = {remote_status!r}\n"
                f"src = {remote_path!r}\n"
                f"dst = {drive_dest!r}\n"
                f"inc = {include_pats!r}\n"
                f"exc = {exclude_pats!r}\n"
                "rc = '/root/.config/rclone/rclone.conf'\n"
                "def _wst(d):\n"
                "    tmp = status_p + '.tmp'\n"
                "    with open(tmp, 'w', encoding='utf-8') as f: json.dump(d, f)\n"
                "    os.replace(tmp, status_p)\n"
                "t0 = time.time()\n"
                "_wst({'state': 'running', 'phase': 'vm_to_drive', 'started_at': t0, 'heartbeat_ts': t0})\n"
                "try:\n"
                "    if not shutil.which('rclone'):\n"
                "        subprocess.run(['bash', '-c', 'apt-get update -qq && apt-get install -y -qq rclone >/dev/null'], check=True)\n"
                "    if os.path.isfile(src):\n"
                "        dst_target = dst if ('.' in dst.rstrip('/').rsplit('/', 1)[-1] and not dst.endswith('/')) else dst.rstrip('/') + '/' + os.path.basename(src)\n"
                "        subprocess.run(['rclone', 'copyto', src, dst_target, '--config', rc, '--drive-chunk-size', '128M'], check=True)\n"
                "        file_count = 1\n"
                "        total_bytes = os.path.getsize(src)\n"
                "    elif os.path.isdir(src):\n"
                "        cmd = ['rclone', 'copy', src, dst, '--config', rc, '--transfers', '8', '--drive-chunk-size', '128M']\n"
                "        for p in inc: cmd.extend(['--include', p])\n"
                "        for p in exc: cmd.extend(['--exclude', p])\n"
                "        subprocess.run(cmd, check=True)\n"
                "        file_count, total_bytes = 0, 0\n"
                "        for r, _d, fs in os.walk(src):\n"
                "            for fn in fs:\n"
                "                file_count += 1\n"
                "                try: total_bytes += os.path.getsize(os.path.join(r, fn))\n"
                "                except OSError: pass\n"
                "    else:\n"
                "        raise FileNotFoundError(f'Remote path not found: {src}')\n"
                "    _wst({'state': 'completed', 'phase': 'done', 'files': file_count, 'bytes': total_bytes, 'finished_at': time.time()})\n"
                "except Exception as e:\n"
                "    _wst({'state': 'failed', 'error': str(e)[:400], 'finished_at': time.time()})\n"
                "    sys.exit(1)\n"
            )
            launch_py = (
                "import base64, os, subprocess, sys\n"
                "from pathlib import Path\n"
                "for p_str in ('/root/.config/rclone/rclone.conf', '/content/rclone.conf'):\n"
                "    rc = Path(p_str)\n"
                "    rc.parent.mkdir(parents=True, exist_ok=True)\n"
                "    rc.write_bytes(base64.b64decode(os.environ['RCLONE_CONF_B64']))\n"
                "    os.chmod(rc, 0o600)\n"
                f"xd = {remote_xfer_dir!r}\n"
                "os.makedirs(xd, exist_ok=True)\n"
                f"ws = {worker_src!r}\n"
                "wp = xd + '/_xfer.py'\n"
                "open(wp, 'w', encoding='utf-8').write(ws)\n"
                "p = subprocess.Popen(['nohup', sys.executable, '-u', wp], stdin=subprocess.DEVNULL, "
                "stdout=open(xd + '/rclone.log', 'w'), stderr=subprocess.STDOUT, start_new_session=True)\n"
                "print('REMOTE_XFER_LAUNCHED:' + str(p.pid))\n"
            )
            p_res, _ = _run_remote_python(
                session,
                launch_py,
                env_map={"RCLONE_CONF_B64": conf_b64},
                timeout=90,
                data_dir=data_dir,
            )
            with open(log_file, "a", encoding="utf-8") as lf:
                lf.write((p_res.stdout or "") + (p_res.stderr or ""))
            if p_res.returncode != 0:
                _update({"state": "failed", "error": f"vm_to_drive launch failed: {(p_res.stderr or p_res.stdout).strip()[:240]}", "finished_at": time.time()})
                return 1
            for ln in (p_res.stdout or "").splitlines():
                if ln.startswith("VM_TO_DRIVE_JSON:"):
                    info = json.loads(ln.split("VM_TO_DRIVE_JSON:", 1)[1])
                    _update({"state": "completed", "phase": "done", "percent": 100.0, "drive_dest": drive_dest, "file_count": info.get("files"), "bytes": info.get("bytes"), "finished_at": time.time()})
                    return 0
            poll_deadline = time.monotonic() + 3600.0
            while time.monotonic() < poll_deadline:
                st_bytes = _rest_download_bytes(data_dir, session, remote_status, timeout=15.0)
                if st_bytes is None:
                    tmp_st = Path(tempfile.mkdtemp(prefix="colab_xp_"))
                    try:
                        lp = tmp_st / "status.json"
                        r_dl = _run_colab(["download", "-s", session, remote_status, str(lp)], timeout=20)
                        if r_dl.returncode == 0 and lp.is_file():
                            st_bytes = lp.read_bytes()
                    finally:
                        shutil.rmtree(tmp_st, ignore_errors=True)
                if st_bytes:
                    try:
                        st_obj = json.loads(st_bytes.decode("utf-8", errors="replace"))
                    except Exception:
                        st_obj = {}
                    if st_obj.get("state") == "completed":
                        _update({"state": "completed", "phase": "done", "percent": 100.0, "drive_dest": drive_dest, "file_count": st_obj.get("files"), "bytes": st_obj.get("bytes"), "finished_at": time.time()})
                        return 0
                    if st_obj.get("state") == "failed":
                        _update({"state": "failed", "error": str(st_obj.get("error") or "vm_to_drive failed"), "finished_at": time.time()})
                        return 1
                time.sleep(2.0)
            _update({"state": "failed", "error": "vm_to_drive timed out", "finished_at": time.time()})
            return 1

        if kind == "drive_to_local":
            drive_source = str(spec["drive_source"])
            local_path = Path(str(spec["local_path"])).expanduser()
            include_pats = list(spec.get("include") or [])
            exclude_pats = list(spec.get("exclude") or [])
            src_leaf = drive_source.rstrip("/").rsplit("/", 1)[-1]
            dst_leaf = local_path.name
            is_single = (not str(spec["local_path"]).endswith("/")) and ("." in src_leaf) and (src_leaf == dst_leaf or "." in dst_leaf)
            if is_single:
                local_path.parent.mkdir(parents=True, exist_ok=True)
                cmd = ["rclone", "copyto", drive_source, str(local_path), "--config", str(conf_path), "--stats", "2s", "--use-json-log"]
            else:
                local_path.mkdir(parents=True, exist_ok=True)
                cmd = ["rclone", "copy", drive_source, str(local_path), "--config", str(conf_path), "--transfers", "4", "--stats", "2s", "--use-json-log"]
                for p in include_pats:
                    cmd.extend(["--include", p])
                for p in exclude_pats:
                    cmd.extend(["--exclude", p])
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
            with open(log_file, "a", encoding="utf-8", buffering=1) as lf:
                assert proc.stdout is not None
                for line in proc.stdout:
                    lf.write(line)
                    try:
                        obj = json.loads(line)
                        stats = obj.get("stats") if isinstance(obj, dict) else None
                        if isinstance(stats, dict):
                            transferred = int(stats.get("bytes", 0) or 0)
                            total = int(stats.get("totalBytes", 0) or 0)
                            pct = round((transferred * 100.0 / total), 1) if total > 0 else None
                            _update({"bytes_transferred": transferred, "percent": pct, "speed_bps": stats.get("speed"), "eta_sec": stats.get("eta"), "updated_at": time.time()})
                    except Exception:
                        pass
            rc = proc.wait()
            if rc != 0:
                _update({"state": "failed", "error": f"rclone drive_to_local exited with code {rc}", "finished_at": time.time()})
                return 1
            patch: dict[str, Any] = {"state": "completed", "phase": "done", "percent": 100.0, "local_path": str(local_path), "finished_at": time.time()}
            if is_single and local_path.is_file():
                patch["bytes"] = local_path.stat().st_size
                patch["sha256"] = _sha256_file(local_path)
            _update(patch)
            return 0

        local_path = str(spec["local_path"])
        drive_cache = str(spec["drive_cache"])
        drive_target = str(spec["drive_target"])
        size_bytes = int(spec.get("bytes", 0))
        cmd = [
            "rclone",
            "copy",
            local_path,
            drive_cache,
            "--config",
            str(conf_path),
            "--drive-chunk-size",
            "128M",
            "--transfers",
            "4",
            "--stats",
            "2s",
            "--use-json-log",
        ]
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        with open(log_file, "a", encoding="utf-8", buffering=1) as lf:
            assert proc.stdout is not None
            for line in proc.stdout:
                lf.write(line)
                try:
                    obj = json.loads(line)
                    stats = obj.get("stats") if isinstance(obj, dict) else None
                    if isinstance(stats, dict):
                        transferred = int(stats.get("bytes", 0) or 0)
                        total = int(stats.get("totalBytes", size_bytes) or size_bytes or 0)
                        pct = round((transferred * 100.0 / total), 1) if total > 0 else None
                        _update(
                            {
                                "bytes_transferred": transferred,
                                "percent": pct,
                                "speed_bps": stats.get("speed"),
                                "eta_sec": stats.get("eta"),
                                "updated_at": time.time(),
                            }
                        )
                except Exception:
                    pass
        rc = proc.wait()
        if rc != 0:
            _update({"state": "failed", "error": f"rclone copy exited with code {rc}", "finished_at": time.time()})
            return 1

        pulled_to_vm = False
        if session:
            _update({"phase": "vm_pull", "updated_at": time.time()})
            conf_b64 = base64.b64encode(conf_path.read_bytes()).decode("ascii")
            pull_py = (
                "import base64, os, shutil, subprocess\n"
                "from pathlib import Path\n"
                "rc = Path('/root/.config/rclone/rclone.conf')\n"
                "rc.parent.mkdir(parents=True, exist_ok=True)\n"
                "rc.write_bytes(base64.b64decode(os.environ['RCLONE_CONF_B64']))\n"
                "os.chmod(rc, 0o600)\n"
                "if not shutil.which('rclone'):\n"
                "    subprocess.run(['bash', '-c', 'apt-get update -qq && apt-get install -y -qq rclone >/dev/null'], check=True)\n"
                "dst = os.environ['DST_PATH']\n"
                "os.makedirs(os.path.dirname(dst), exist_ok=True)\n"
                "subprocess.run(['rclone', 'copyto', os.environ['SRC_DRIVE'], dst, '--config', str(rc)], check=True)\n"
                "print('PULLED_BYTES:' + str(os.path.getsize(dst)))\n"
            )
            p_res, _ = _run_remote_python(
                session,
                pull_py,
                env_map={
                    "RCLONE_CONF_B64": conf_b64,
                    "SRC_DRIVE": drive_target,
                    "DST_PATH": remote_path,
                },
                timeout=1800,
                data_dir=data_dir,
            )
            with open(log_file, "a", encoding="utf-8") as lf:
                lf.write((p_res.stdout or "") + (p_res.stderr or ""))
            if p_res.returncode != 0:
                _update(
                    {
                        "state": "failed",
                        "error": f"VM rclone pull failed: {(p_res.stderr or p_res.stdout).strip()[:200]}",
                        "finished_at": time.time(),
                    }
                )
                return 1
            pulled_to_vm = True

        _update(
            {
                "state": "completed",
                "phase": "done",
                "percent": 100.0,
                "bytes_transferred": size_bytes,
                "pulled_to_vm": pulled_to_vm,
                "remote_path": remote_path if pulled_to_vm else None,
                "finished_at": time.time(),
            }
        )
        return 0
    except Exception as exc:
        _update({"state": "failed", "error": str(exc)[:300], "finished_at": time.time()})
        return 1
    finally:
        try:
            spec_path.unlink(missing_ok=True)
        except OSError:
            pass


def _read_env_secret(key: str) -> str:
    val = os.environ.get(key, "").strip()
    if val:
        return val
    for env_p in (Path.cwd() / ".env", Path("/Users/allen/git/lg_g5_calibration/.env")):
        if env_p.is_file():
            for line in env_p.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip() == key:
                    return v.strip().strip('"').strip("'")
    return ""


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------

def _fetch_sessions_safe() -> list[dict[str, str]]:
    try:
        res = _run_colab(["sessions"], timeout=12)
        if res.returncode == 0:
            return _parse_sessions_output(res.stdout or "")
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return []


def _fetch_alarm_status() -> dict[str, Any]:
    alarm_script = _plugin_root() / "scripts" / "colab_wakeup_alarm.py"
    if alarm_script.is_file():
        try:
            ares = subprocess.run(
                [sys.executable, "-B", str(alarm_script), "--action", "status"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if ares.returncode == 0 and ares.stdout.strip():
                return json.loads(ares.stdout)
        except Exception:
            pass
    return {"running": False}


def _get_cached_usage_and_sessions(
    data_dir: Path,
    force_refresh: bool = False,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    now_m = time.monotonic()
    if not force_refresh:
        with _STATUS_CACHE_LOCK:
            u_hit = _STATUS_CACHE.get("usage")
            s_hit = _STATUS_CACHE.get("server_sessions")
            if (
                u_hit
                and s_hit
                and (now_m - u_hit[0]) < STATUS_CACHE_TTL_SEC
                and (now_m - s_hit[0]) < STATUS_CACHE_TTL_SEC
            ):
                return dict(u_hit[1]), list(s_hit[1])

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_u = pool.submit(_parse_usage, data_dir)
        f_s = pool.submit(_fetch_sessions_safe)
        usage = f_u.result()
        server_sessions = f_s.result()

    ts = time.monotonic()
    with _STATUS_CACHE_LOCK:
        _STATUS_CACHE["usage"] = (ts, dict(usage))
        _STATUS_CACHE["server_sessions"] = (ts, list(server_sessions))
    return usage, server_sessions


def _collect_status_snapshot(
    data_dir: Path,
    *,
    include_telemetry: bool = True,
    include_alarm: bool = True,
    force_refresh: bool = False,
    refresh_tokens: bool = False,
) -> dict[str, Any]:
    if refresh_tokens:
        _fetch_proxy_tokens_fallback(data_dir, force_refresh=True)
        force_refresh = True

    local_sessions = _read_json(_sessions_file(), {})
    if not isinstance(local_sessions, dict):
        local_sessions = {}

    http_futures: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        f_us = pool.submit(_get_cached_usage_and_sessions, data_dir, force_refresh)
        f_alarm = pool.submit(_fetch_alarm_status) if include_alarm else None
        if include_telemetry:
            for name, meta in local_sessions.items():
                if not isinstance(meta, dict):
                    continue
                ep = str(meta.get("endpoint") or "")
                url = str(meta.get("url") or "")
                tok = str(meta.get("token") or "")
                if ep and url and tok and _token_looks_valid(meta.get("token_expires_at")):
                    http_futures[ep] = pool.submit(_fetch_single_vm_http_resources, ep, url, tok)
        usage, server_sessions = f_us.result()
        alarm_status = f_alarm.result() if f_alarm else {"running": False}
        http_resources_by_ep: dict[str, dict[str, Any] | None] = {
            ep: fut.result() for ep, fut in http_futures.items()
        }

    server_by_name = {s["name"]: s for s in server_sessions if s["name"] != "?"}
    leases = _get_leases(data_dir)
    now = time.time()
    session_list: list[dict[str, Any]] = []
    orphans: list[dict[str, Any]] = []
    seen_endpoints: set[str] = set()
    min_token_exp_min: float | None = None

    for name, meta in local_sessions.items():
        if not isinstance(meta, dict):
            continue
        srv = server_by_name.get(name, {})
        endpoint = str(meta.get("endpoint") or srv.get("endpoint") or "")
        if endpoint:
            seen_endpoints.add(endpoint)
        lease = leases.get(name)
        lease_min = ((float(lease["expires_at"]) - now) / 60.0) if lease else 0.0
        running_job = meta.get("running")
        status = f"busy ({running_job})" if running_job else "active"
        exp_iso = meta.get("token_expires_at")
        tok_min = None
        if exp_iso:
            try:
                dt = datetime.fromisoformat(str(exp_iso).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                tok_min = round((dt - datetime.now(timezone.utc)).total_seconds() / 60.0, 1)
                if min_token_exp_min is None or tok_min < min_token_exp_min:
                    min_token_exp_min = tok_min
            except Exception:
                pass
        session_list.append(
            {
                "name": name,
                "display_name": name,
                "endpoint": endpoint,
                "untracked": False,
                "accelerator": meta.get("accelerator") or srv.get("hardware") or "NONE",
                "machine_shape": meta.get("machine_shape") or srv.get("shape") or "STANDARD",
                "status": status,
                "lease_expires_in_min": round(lease_min, 1) if lease_min > 0 else None,
                "token_expires_in_min": tok_min,
                "web_url": _colab_web_url(endpoint),
            }
        )

    for srv in server_sessions:
        ep = srv["endpoint"]
        if ep in seen_endpoints:
            continue
        seen_endpoints.add(ep)
        is_orphan = srv["name"] == "?"
        sess_key = f"untracked:{ep}" if is_orphan else srv["name"]
        display_name = f"Untracked ({ep[:16]}…)" if is_orphan else srv["name"]
        rec = {
            "name": sess_key,
            "display_name": display_name,
            "endpoint": ep,
            "untracked": is_orphan,
            "accelerator": srv["hardware"] or "NONE",
            "machine_shape": srv["shape"] or "STANDARD",
            "status": "orphaned (server)" if is_orphan else (srv["status"] or "active"),
            "lease_expires_in_min": None,
            "web_url": _colab_web_url(ep),
        }
        session_list.append(rec)
        if is_orphan:
            orphans.append(rec)

    if include_telemetry:
        missing_eps = [s["endpoint"] for s in session_list if s.get("endpoint") and not http_resources_by_ep.get(s["endpoint"])]
        if missing_eps:
            fallback_tokens = _fetch_proxy_tokens_fallback(data_dir)
            fb_targets = [(ep, fallback_tokens[ep]) for ep in missing_eps if ep in fallback_tokens]
            if fb_targets:
                with ThreadPoolExecutor(max_workers=min(4, len(fb_targets))) as fb_pool:
                    fb_futs = {
                        ep: fb_pool.submit(_fetch_single_vm_http_resources, ep, info.get("url", ""), info.get("token", ""))
                        for ep, info in fb_targets
                    }
                    for ep, fut in fb_futs.items():
                        res_fb = fut.result()
                        if res_fb:
                            http_resources_by_ep[ep] = res_fb

    jobs_raw = _read_json(data_dir / "detached_jobs.json", {})
    job_list = list(jobs_raw.values()) if isinstance(jobs_raw, dict) else []
    job_list.sort(key=lambda j: float(j.get("started_at", 0) or 0), reverse=True)
    vm_telemetry = _read_json(data_dir / "vm_telemetry.json", {})
    if not isinstance(vm_telemetry, dict):
        vm_telemetry = {}

    for s in session_list:
        telem: dict[str, Any] = {}
        ep = s.get("endpoint") or ""
        if include_telemetry and ep and isinstance(http_resources_by_ep.get(ep), dict):
            telem.update(http_resources_by_ep[ep])  # type: ignore[arg-type]
        cpu_rec = vm_telemetry.get(s["name"]) if isinstance(vm_telemetry.get(s["name"]), dict) else None
        if cpu_rec and (now - float(cpu_rec.get("sampled_at") or 0)) <= 600.0:
            for k in ("cpu_pct", "cpu_count", "load_1m", "sampled_at", "source"):
                if cpu_rec.get(k) is not None:
                    telem[k] = cpu_rec[k]
        else:
            for j in job_list:
                if (
                    isinstance(j, dict)
                    and j.get("session") == s["name"]
                    and j.get("state") == "running"
                    and j.get("cpu_pct") is not None
                ):
                    telem["cpu_pct"] = j.get("cpu_pct")
                    if j.get("cpu_count") is not None:
                        telem["cpu_count"] = j.get("cpu_count")
                    if j.get("load_1m") is not None:
                        telem["load_1m"] = j.get("load_1m")
                    break
        s["telemetry"] = telem or None

    transfers_raw = _read_json(data_dir / "transfer_jobs.json", {})
    transfer_list = list(transfers_raw.values()) if isinstance(transfers_raw, dict) else []
    transfer_list.sort(key=lambda j: float(j.get("started_at", 0) or 0), reverse=True)

    allocs_raw = _read_json(data_dir / "alloc_jobs.json", {})
    alloc_list = list(allocs_raw.values()) if isinstance(allocs_raw, dict) else []
    alloc_list.sort(key=lambda j: float(j.get("started_at", 0) or 0), reverse=True)

    shards_raw = _read_json(data_dir / "shard_jobs.json", {})
    shard_list = list(shards_raw.values()) if isinstance(shards_raw, dict) else []
    shard_list.sort(key=lambda j: float(j.get("started_at", 0) or 0), reverse=True)

    watches_raw = _read_json(data_dir / "watch_jobs.json", {})
    watch_list = list(watches_raw.values()) if isinstance(watches_raw, dict) else []
    watch_list.sort(key=lambda j: float(j.get("started_at", 0) or 0), reverse=True)

    return {
        "usage": usage,
        "token_expires_in_min": min_token_exp_min,
        "sessions": session_list,
        "orphans": orphans,
        "jobs": job_list[:10],
        "transfers": transfer_list[:10],
        "allocations": alloc_list[:10],
        "shards": shard_list[:10],
        "watches": watch_list[:10],
        "leases": list(leases.values()),
        "keepalive": _get_keepalive_status(data_dir),
        "alarm": alarm_status,
        "active_operations": _list_active_ops(),
    }


def tool_colab_dashboard(data_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
    ultra_monthly_cu = float(args.get("ultra_monthly_cu", 25000.0) or 25000.0)
    budget_fraction = float(args.get("budget_fraction", 0.20) or 0.20)
    force_refresh = bool(args.get("force_refresh", False))
    if force_refresh:
        _invalidate_status_cache()
    snap = _collect_status_snapshot(data_dir, include_telemetry=True, include_alarm=True, force_refresh=force_refresh)
    usage = snap["usage"]
    session_list = snap["sessions"]
    job_list = snap["jobs"]
    transfer_list = snap["transfers"]
    active_ops = snap["active_operations"]

    structured = {
        "usage": usage,
        "ultra_monthly_cu": ultra_monthly_cu,
        "budget_fraction": budget_fraction,
        "sessions": session_list,
        "jobs": job_list,
        "transfers": transfer_list,
        "allocations": snap["allocations"],
        "shards": snap["shards"],
        "watches": snap["watches"],
        "keepalive": snap["keepalive"],
        "alarm": snap["alarm"],
        "active_operations": active_ops,
    }
    summary_lines = [
        (
            f"Colab Pilot — Balance: {usage['balance']:.2f} CU | "
            f"Rate: {usage['rate_hourly']:.2f}/hr | "
            f"Active assignments: {usage['active_assignments']} | "
            f"Tracked sessions: {len(session_list)} | Tracked jobs: {len(job_list)}"
            + (f" | In-flight ops: {len(active_ops)}" if active_ops else "")
        )
    ]
    for s in session_list:
        parts = [f"{s['accelerator']} ({s['machine_shape']})", str(s["status"])]
        t = s.get("telemetry")
        if isinstance(t, dict):
            if t.get("gpu_util_pct") is not None:
                parts.append(f"GPU {t['gpu_util_pct']}%")
            if t.get("vram_used_gb") is not None and t.get("vram_total_gb") is not None:
                parts.append(f"VRAM {t['vram_used_gb']}/{t['vram_total_gb']} GB")
            if t.get("ram_used_gb") is not None and t.get("ram_total_gb") is not None:
                parts.append(f"RAM {t['ram_used_gb']}/{t['ram_total_gb']} GB")
            if t.get("cpu_pct") is not None:
                parts.append(f"CPU {t['cpu_pct']}%")
        lease_m = s.get("lease_expires_in_min")
        parts.append(f"lease {lease_m}m" if lease_m else "unleased")
        summary_lines.append(f"  - [{s['display_name']}] " + " | ".join(parts))
    for j in job_list[:5]:
        if isinstance(j, dict) and j.get("state") in {"running", "failed"}:
            summary_lines.append(
                f"  - Job {j.get('job_id')} ({j.get('session')}): {j.get('state')}"
                + (f" | GPU {j['gpu_util']}" if j.get("gpu_util") else "")
                + (f" | VRAM {j['vram_used']}" if j.get("vram_used") else "")
            )
    for tr in transfer_list[:5]:
        if isinstance(tr, dict) and tr.get("state") == "running":
            summary_lines.append(
                f"  - Transfer {tr.get('transfer_id')}: {tr.get('phase') or tr.get('state')} ({tr.get('percent')}%)"
            )
    return {
        "content": [{"type": "text", "text": "\n".join(summary_lines)}],
        "structuredContent": structured,
    }


MAX_CASCADE_BUDGET_SEC = 240.0
MAX_SYNC_CASCADE_WAIT_SEC = 150.0
DEFAULT_CASCADE_TIER_TIMEOUT_SEC = 45.0
DEFAULT_CASCADE_PROBE_TIMEOUT_SEC = 25.0


def _is_unsupported_accelerator_error(detail: str) -> bool:
    low = detail.lower()
    return (
        "backend rejected accelerator" in low
        or "not entitled" in low
        or "unsupported value" in low
        or "http 400" in low
    )


def _normalize_cascade_tiers(raw_tiers: list[Any], high_mem: bool) -> list[str]:
    out: list[str] = []
    for item in raw_tiers:
        t = str(item).strip()
        if not t:
            continue
        if high_mem and not t.endswith("-highmem") and f"{t}-highmem" in VALID_TIERS:
            t = f"{t}-highmem"
        if t not in VALID_TIERS:
            raise ValueError(f"Invalid tier {t!r}; valid: {sorted(VALID_TIERS)}")
        if t not in out:
            out.append(t)
    return out


def _adopt_endpoint_into_sessions(
    data_dir: Path,
    session: str,
    endpoint: str,
    accelerator: str = "NONE",
    machine_shape: str = "STANDARD",
) -> dict[str, Any]:
    """Adopt an untracked server endpoint into local `~/.config/colab-cli/sessions.json`."""
    tokens = _fetch_proxy_tokens_fallback(data_dir, force_refresh=True)
    tok_info = tokens.get(endpoint) if isinstance(tokens, dict) else None
    local = _read_json(_sessions_file(), {})
    if not isinstance(local, dict):
        local = {}
    rec: dict[str, Any] = {
        "name": session,
        "endpoint": endpoint,
        "accelerator": accelerator or "NONE",
        "machine_shape": machine_shape or "STANDARD",
    }
    if isinstance(tok_info, dict):
        if tok_info.get("url"):
            rec["url"] = tok_info["url"]
        if tok_info.get("token"):
            rec["token"] = tok_info["token"]
        exp_sec = tok_info.get("token_expires_at")
        if isinstance(exp_sec, (int, float)) and exp_sec > 0:
            rec["token_expires_at"] = datetime.fromtimestamp(time.time() + float(exp_sec), tz=timezone.utc).isoformat()
    local[session] = rec
    _write_json(_sessions_file(), local)
    _invalidate_status_cache()
    return rec


def _reconcile_timeout_orphans(
    data_dir: Path,
    session: str,
    before_endpoints: set[str],
    expected_gpu: str,
    expected_high_mem: bool,
) -> tuple[bool, list[str]]:
    """After a `colab new` timeout, adopt a matching newly-appeared orphan or unassign mismatched ones."""
    time.sleep(1.0)
    after = _fetch_sessions_safe()
    cleaned: list[str] = []
    adopted = False
    for srv in after:
        ep = srv.get("endpoint") or ""
        if not ep or ep in before_endpoints:
            continue
        if srv.get("name") == session:
            adopted = True
            continue
        if srv.get("name") != "?":
            continue
        hw = (srv.get("hardware") or "NONE").upper()
        shape = (srv.get("shape") or "STANDARD").upper()
        gpu_ok = hw == expected_gpu.upper()
        hm_ok = (not expected_high_mem) or ("HIGH" in shape)
        if not adopted and gpu_ok and hm_ok:
            _adopt_endpoint_into_sessions(data_dir, session, ep, accelerator=hw, machine_shape=shape)
            adopted = True
        else:
            try:
                _unassign_endpoint(ep)
                cleaned.append(ep)
            except Exception:
                pass
    return adopted, cleaned


def _execute_cascade_worker(
    data_dir: Path,
    alloc_id: str,
    session: str,
    tiers: list[str],
    high_mem: bool,
    require_bf16: bool,
    keep_warm_minutes: float,
    max_wall: float,
    per_tier_cap: float,
    probe_cap: float,
    done_event: threading.Event,
    result_box: dict[str, Any],
) -> None:
    def _save_alloc(patch: dict[str, Any]) -> None:
        jobs = _read_json(data_dir / "alloc_jobs.json", {})
        if not isinstance(jobs, dict):
            jobs = {}
        rec = jobs.get(alloc_id) if isinstance(jobs.get(alloc_id), dict) else {}
        rec.update(patch)
        jobs[alloc_id] = rec
        _write_json(data_dir / "alloc_jobs.json", jobs)

    start_t = time.monotonic()
    deadline = start_t + max_wall
    attempts: list[dict[str, Any]] = []
    assigned_tier = None
    had_timeout = False

    try:
        for tier in tiers:
            rem = deadline - time.monotonic()
            if rem <= 4.0:
                attempts.append({"tier": tier, "ok": False, "skipped": True, "detail": "Cascade wall-clock budget exhausted"})
                break

            local_sessions = _read_json(_sessions_file(), {})
            if (isinstance(local_sessions, dict) and session in local_sessions) or had_timeout:
                if deadline - time.monotonic() > 2.0:
                    try:
                        _run_colab(["stop", "-s", session], timeout=min(8.0, deadline - time.monotonic() - 1.0))
                    except Exception:
                        pass

            rem = deadline - time.monotonic()
            if rem <= 2.0:
                attempts.append({"tier": tier, "ok": False, "skipped": True, "detail": "Cascade wall-clock budget exhausted"})
                break

            before_eps = {s["endpoint"] for s in _fetch_sessions_safe() if s.get("endpoint")}
            base_gpu = tier[:-8] if tier.endswith("-highmem") else tier
            is_hm = tier.endswith("-highmem") or high_mem
            cmd = ["new", "-s", session]
            if base_gpu != "NONE":
                cmd.extend(["--gpu", base_gpu])
            if is_hm:
                cmd.append("--high-mem")

            step_timeout = max(1.0, min(per_tier_cap, rem))
            try:
                res = _run_colab(cmd, timeout=step_timeout)
            except subprocess.TimeoutExpired:
                had_timeout = True
                adopted, cleaned = _reconcile_timeout_orphans(data_dir, session, before_eps, base_gpu, is_hm)
                if adopted:
                    assigned_tier = tier
                    attempts.append({"tier": tier, "ok": True, "adopted_after_timeout": True, "cleaned_orphans": cleaned})
                    break
                attempts.append(
                    {
                        "tier": tier,
                        "ok": False,
                        "timed_out": True,
                        "cleaned_orphans": cleaned,
                        "detail": f"Timed out after {step_timeout:.1f}s",
                    }
                )
                continue

            if res.returncode == 0:
                assigned_tier = tier
                attempts.append({"tier": tier, "ok": True})
                break

            detail = (res.stderr or res.stdout).strip()[:200]
            rejected = _is_unsupported_accelerator_error(detail)
            attempts.append({"tier": tier, "ok": False, "rejected": rejected, "detail": detail})
            if not rejected:
                sleep_sec = min(1.5, max(0.0, deadline - time.monotonic() - 1.0))
                if sleep_sec > 0:
                    time.sleep(sleep_sec)

        if not assigned_tier:
            raise RuntimeError(f"All tiers failed within {round(time.monotonic() - start_t, 1)}s: {json.dumps(attempts)}")

        probe_code = (
            "import json, os, shutil, subprocess\n"
            "info = {'cpu_count': os.cpu_count(), 'gpu_name': None, 'vram_gb': 0.0, 'bf16_supported': False, 'sys_ram_gb': 0.0, 'hevc_nvenc': False}\n"
            "try:\n"
            "    with open('/proc/meminfo') as f:\n"
            "        for ln in f:\n"
            "            if ln.startswith('MemTotal:'):\n"
            "                info['sys_ram_gb'] = round(int(ln.split()[1]) / (1024*1024), 2)\n"
            "except Exception: pass\n"
            "try:\n"
            "    import torch\n"
            "    if torch.cuda.is_available():\n"
            "        p = torch.cuda.get_device_properties(0)\n"
            "        info['gpu_name'] = p.name\n"
            "        info['vram_gb'] = round(p.total_memory / (1024**3), 2)\n"
            "        info['bf16_supported'] = bool(torch.cuda.is_bf16_supported())\n"
            "except Exception as e:\n"
            "    info['torch_err'] = str(e)\n"
            "if shutil.which('ffmpeg'):\n"
            "    r = subprocess.run(['ffmpeg', '-hide_banner', '-encoders'], capture_output=True, text=True)\n"
            "    info['hevc_nvenc'] = 'hevc_nvenc' in r.stdout\n"
            "print('PROBE_JSON:' + json.dumps(info))\n"
        )
        probe_timeout = max(5.0, min(probe_cap, max(5.0, deadline - time.monotonic())))
        p_res, _ = _run_remote_python(session, probe_code, timeout=probe_timeout, data_dir=data_dir)
        probe: dict[str, Any] = {}
        for ln in (p_res.stdout or "").splitlines():
            if ln.startswith("PROBE_JSON:"):
                probe = json.loads(ln.split("PROBE_JSON:", 1)[1])
                break

        base_assigned = assigned_tier[:-8] if assigned_tier.endswith("-highmem") else assigned_tier
        if require_bf16 and base_assigned not in {"NONE", "V5E1", "V6E1"} and not probe.get("bf16_supported", False):
            _run_colab(["stop", "-s", session], timeout=30)
            _invalidate_status_cache()
            raise RuntimeError(f"Assigned {assigned_tier} ({probe.get('gpu_name')}) does not support BF16; stopped VM.")

        if keep_warm_minutes > 0:
            tool_colab_keep_warm(data_dir, {"session": session, "minutes": keep_warm_minutes, "reason": "Cascade allocation"})

        _invalidate_status_cache()
        vram = float(probe.get("vram_gb", 0) or 0)
        guidance = {
            "dataloader_num_workers": 0,
            "recommended_precision": "bfloat16" if probe.get("bf16_supported") else "float16",
            "suggested_crop": 768 if vram >= 75 else (640 if vram >= 38 else 512),
            "suggested_batch": 12 if vram >= 75 else (6 if vram >= 38 else 2),
        }
        nb_path_str = ""
        remote_nb_path = f"/content/{_safe_session_filename(session)}.ipynb"
        try:
            sess_map = _read_json(_sessions_file(), {})
            s_rec = sess_map.get(session) if isinstance(sess_map, dict) else {}
            if not isinstance(s_rec, dict):
                s_rec = {}
            nb_path = _init_session_notebook(
                data_dir,
                session,
                endpoint=str(s_rec.get("endpoint") or ""),
                accelerator=str(s_rec.get("accelerator") or base_assigned),
                machine_shape=str(s_rec.get("machine_shape") or ("HIGH_RAM" if is_hm else "STANDARD")),
                assigned_tier=assigned_tier,
                hardware=probe,
                sync_remote=True,
            )
            nb_path_str = str(nb_path)
        except Exception:
            pass
        out = {
            "job_id": alloc_id,
            "state": "completed",
            "session": session,
            "assigned_tier": assigned_tier,
            "attempts": attempts,
            "hardware": probe,
            "guidance": guidance,
            "elapsed_sec": round(time.monotonic() - start_t, 1),
        }
        if nb_path_str:
            out["notebook_path"] = nb_path_str
            out["remote_notebook_path"] = remote_nb_path
        _save_alloc({**out, "finished_at": time.time()})
        result_box["out"] = out
    except Exception as exc:
        _save_alloc({"state": "failed", "error": str(exc), "attempts": attempts, "finished_at": time.time()})
        result_box["error"] = exc
    finally:
        done_event.set()


def tool_colab_allocate_cascade(data_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
    session = str(args["session"])
    high_mem = bool(args.get("high_mem", False))
    raw_tiers = args.get("tiers") or args.get("prefer_gpus") or ["A100-highmem", "A100", "G4", "L4"]
    tiers = _normalize_cascade_tiers(list(raw_tiers), high_mem)
    require_bf16 = bool(args.get("require_bf16", True))
    keep_warm_minutes = float(args.get("keep_warm_minutes", 0) or 0)
    async_allocate = bool(args.get("async_allocate", False))
    max_wall = min(
        MAX_CASCADE_BUDGET_SEC,
        max(5.0, float(args.get("max_wall_seconds", 140.0) or 140.0)),
    )
    if args.get("per_tier_timeout_seconds") is not None:
        per_tier_cap = max(2.0, min(max_wall, float(args["per_tier_timeout_seconds"])))
    elif os.environ.get("COLAB_CASCADE_TIER_TIMEOUT_SEC"):
        per_tier_cap = float(os.environ["COLAB_CASCADE_TIER_TIMEOUT_SEC"])
    else:
        per_tier_cap = min(55.0, max(32.0, (max_wall - 18.0) / max(1, len(tiers))))
    probe_cap = float(os.environ.get("COLAB_CASCADE_PROBE_TIMEOUT_SEC", str(DEFAULT_CASCADE_PROBE_TIMEOUT_SEC)))
    sync_wait_cap = min(
        max_wall,
        float(os.environ.get("COLAB_CASCADE_SYNC_WAIT_SEC", str(MAX_SYNC_CASCADE_WAIT_SEC)) or MAX_SYNC_CASCADE_WAIT_SEC),
    )

    alloc_id = f"alloc-{session}-{uuid.uuid4().hex[:6]}"
    jobs = _read_json(data_dir / "alloc_jobs.json", {})
    if not isinstance(jobs, dict):
        jobs = {}
    jobs[alloc_id] = {
        "job_id": alloc_id,
        "session": session,
        "tiers": tiers,
        "state": "allocating",
        "max_wall_seconds": max_wall,
        "started_at": time.time(),
    }
    _write_json(data_dir / "alloc_jobs.json", jobs)

    done_ev = threading.Event()
    result_box: dict[str, Any] = {}
    worker = threading.Thread(
        target=_execute_cascade_worker,
        args=(
            data_dir,
            alloc_id,
            session,
            tiers,
            high_mem,
            require_bf16,
            keep_warm_minutes,
            max_wall,
            per_tier_cap,
            probe_cap,
            done_ev,
            result_box,
        ),
        daemon=True,
    )
    worker.start()

    if not async_allocate and done_ev.wait(timeout=sync_wait_cap):
        if "error" in result_box:
            raise result_box["error"]
        out = result_box["out"]
        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

    pending = {
        "job_id": alloc_id,
        "session": session,
        "state": "allocating",
        "async": True,
        "tiers": tiers,
        "max_wall_seconds": max_wall,
        "poll_hint": f"Call colab_poll_job(job_id='{alloc_id}') or colab_status() to check completion.",
    }
    return {"content": [{"type": "text", "text": json.dumps(pending, indent=2)}], "structuredContent": pending}


def tool_colab_mount_rclone(data_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
    session = str(args["session"])
    mode = str(args.get("mode", "config_only"))
    mount_point = str(args.get("mount_point", "/content/drive"))
    conf_path = _find_rclone_conf(str(args.get("rclone_conf", "")))
    if not conf_path:
        raise FileNotFoundError("No rclone.conf found at ~/.config/rclone/colab_gdrive_root.conf or ~/.config/rclone/rclone.conf")

    remote_name = str(args.get("remote_name") or _detect_rclone_remote(conf_path))
    conf_b64 = base64.b64encode(conf_path.read_bytes()).decode("ascii")

    forward_keys = args.get("forward_env_keys") or ["HF_TOKEN"]
    env_map: dict[str, str] = {
        "RCLONE_CONF_B64": conf_b64,
        "RCLONE_REMOTE": remote_name,
        "MOUNT_POINT": mount_point,
        "MOUNT_MODE": mode,
    }
    forwarded: list[str] = []
    for k in forward_keys:
        val = _read_env_secret(str(k))
        if val:
            env_map[f"FWD_{k}"] = val
            forwarded.append(str(k))

    setup_py = (
        "import base64, os, shutil, subprocess, time\n"
        "from pathlib import Path\n"
        "for rc_str in ('/root/.config/rclone/rclone.conf', '/content/rclone.conf'):\n"
        "    rc_path = Path(rc_str)\n"
        "    rc_path.parent.mkdir(parents=True, exist_ok=True)\n"
        "    rc_path.write_bytes(base64.b64decode(os.environ['RCLONE_CONF_B64']))\n"
        "    os.chmod(rc_path, 0o600)\n"
        "for k, v in os.environ.items():\n"
        "    if k.startswith('FWD_'):\n"
        "        os.environ[k[4:]] = v\n"
        "mode = os.environ.get('MOUNT_MODE', 'config_only')\n"
        "mp = os.environ.get('MOUNT_POINT', '/content/drive')\n"
        "remote = os.environ.get('RCLONE_REMOTE', 'gdrive_root')\n"
        "if not shutil.which('rclone'):\n"
        "    pkgs = 'rclone' if mode == 'config_only' else 'fuse3 rclone'\n"
        "    subprocess.run(['bash', '-c', f'apt-get update -qq && apt-get install -y -qq {pkgs} >/dev/null'], check=True)\n"
        "elif mode != 'config_only' and not (shutil.which('fusermount3') or shutil.which('fusermount')):\n"
        "    subprocess.run(['bash', '-c', 'apt-get update -qq && apt-get install -y -qq fuse3 >/dev/null'], check=True)\n"
        "if mode != 'config_only':\n"
        "    os.makedirs(mp, exist_ok=True)\n"
        "    fm = shutil.which('fusermount3') or shutil.which('fusermount')\n"
        "    if fm:\n"
        "        subprocess.run([fm, '-u', mp], capture_output=True)\n"
        "    cmd = ['rclone', 'mount', f'{remote}:', mp, '--read-only', '--daemon', '--allow-other']\n"
        "    if mode == 'streaming':\n"
        "        cmd += ['--vfs-cache-mode', 'full', '--vfs-read-chunk-size', '256M', '--vfs-read-ahead', '256M', '--buffer-size', '256M', '--vfs-cache-max-size', '16G']\n"
        "    else:\n"
        "        cmd += ['--vfs-cache-mode', 'off', '--vfs-read-chunk-size', '8M', '--vfs-read-chunk-size-limit', '256M', '--buffer-size', '16M']\n"
        "    subprocess.run(cmd, check=True)\n"
        "    time.sleep(2)\n"
        "    ls = subprocess.run(['ls', mp], capture_output=True, text=True, check=True)\n"
        "    print('MOUNT_OK:' + str(len(ls.stdout.splitlines())) + ' entries')\n"
        "else:\n"
        "    ls = subprocess.run(['rclone', 'lsd', f'{remote}:', '--max-depth', '1'], capture_output=True, text=True, check=True)\n"
        "    print('RCLONE_OK:' + str(len(ls.stdout.splitlines())) + ' roots')\n"
    )
    res, runner_used = _run_remote_python(session, setup_py, env_map=env_map, timeout=90, data_dir=data_dir)
    if res.returncode != 0:
        raise RuntimeError(f"rclone mount failed: {(res.stderr or res.stdout).strip()}")

    out = {
        "session": session,
        "mode": mode,
        "remote": remote_name,
        "mount_point": mount_point if mode != "config_only" else None,
        "rclone_conf_paths": ["/root/.config/rclone/rclone.conf", "/content/rclone.conf"],
        "forwarded_env_keys": forwarded,
        "runner_used": runner_used,
        "output": res.stdout.strip(),
    }
    return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(4 * 1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _launch_transfer_worker(
    data_dir: Path,
    transfer_id: str,
    spec: dict[str, Any],
    init_rec: dict[str, Any],
    async_requested: bool,
) -> dict[str, Any]:
    sync_wait_cap = float(os.environ.get("COLAB_SYNC_TRANSFER_WAIT_SEC", "115") or 115)
    transfers_dir = data_dir / "transfers"
    transfers_dir.mkdir(parents=True, exist_ok=True)
    log_file = transfers_dir / f"{transfer_id}.log"
    spec_file = transfers_dir / f"{transfer_id}.spec.json"
    spec = {**spec, "transfer_id": transfer_id, "log_file": str(log_file)}
    spec_file.write_text(json.dumps(spec), encoding="utf-8")

    init_rec = {**init_rec, "transfer_id": transfer_id, "job_id": transfer_id, "log_file": str(log_file), "started_at": time.time()}
    jobs = _read_json(data_dir / "transfer_jobs.json", {})
    if not isinstance(jobs, dict):
        jobs = {}
    jobs[transfer_id] = init_rec
    _write_json(data_dir / "transfer_jobs.json", jobs)

    subprocess.Popen(
        [
            sys.executable,
            "-B",
            os.path.abspath(__file__),
            "--data-dir",
            str(data_dir),
            "--transfer-worker",
            str(spec_file),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    if async_requested:
        out = dict(init_rec)
        out["async"] = True
        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

    wait_deadline = time.monotonic() + max(1.0, sync_wait_cap)
    while time.monotonic() < wait_deadline:
        cur_jobs = _read_json(data_dir / "transfer_jobs.json", {})
        cur = cur_jobs.get(transfer_id) if isinstance(cur_jobs, dict) else None
        if isinstance(cur, dict):
            if cur.get("state") == "completed":
                out = dict(cur)
                out["async"] = False
                return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}
            if cur.get("state") == "failed":
                raise RuntimeError(str(cur.get("error") or f"{init_rec.get('mode') or 'transfer'} failed"))
        time.sleep(0.25)

    cur_jobs = _read_json(data_dir / "transfer_jobs.json", {})
    cur = cur_jobs.get(transfer_id) if isinstance(cur_jobs, dict) else init_rec
    out = dict(cur if isinstance(cur, dict) else init_rec)
    out["async"] = True
    return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}


def _rest_glob_content(data_dir: Path, session: str, remote_glob: str) -> list[str] | None:
    """List matching files under `/content/...` via pure HTTP REST `/api/contents`."""
    if not remote_glob.startswith("/content/"):
        return None
    # Split base directory before first glob wildcard
    parts = remote_glob.split("/")
    base_parts: list[str] = []
    for p in parts:
        if any(ch in p for ch in "*?["):
            break
        base_parts.append(p)
    base_dir = "/".join(base_parts) or "/content"
    recursive = "**" in remote_glob

    matched: list[str] = []
    queue: list[str] = [base_dir]
    visited: set[str] = set()
    while queue:
        cur_dir = queue.pop(0)
        if cur_dir in visited:
            continue
        visited.add(cur_dir)
        obj = _rest_contents_request(data_dir, session, cur_dir, method="GET", content=1, timeout=10.0)
        if not isinstance(obj, dict) or obj.get("type") != "directory":
            return None
        for entry in obj.get("content") or []:
            if not isinstance(entry, dict):
                continue
            rel_p = str(entry.get("path") or "").lstrip("/")
            full_p = f"/content/{rel_p}" if rel_p else "/content"
            if entry.get("type") == "directory":
                if recursive or len(full_p.split("/")) < len(parts):
                    queue.append(full_p)
            else:
                if fnmatch.fnmatch(full_p, remote_glob):
                    matched.append(full_p)
    return sorted(matched)


def tool_colab_smart_transfer(data_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
    direction = str(args["direction"])
    session = str(args.get("session") or "")
    mode = str(args.get("mode", "auto"))
    drive_cache = str(args.get("drive_cache_path", "gdrive_root:Colab Notebooks/colab_pilot_cache"))
    conf_path = _find_rclone_conf()
    include_pats = [str(x) for x in (args.get("include") or [])]
    exclude_pats = [str(x) for x in (args.get("exclude") or [])]

    # 1. Google Drive listing (zero CU, local rclone)
    if direction == "drive_ls":
        if not conf_path:
            raise FileNotFoundError("No rclone.conf found for drive_ls")
        drive_source = str(args.get("drive_source") or args.get("drive_dest") or drive_cache).strip()
        max_depth = int(args.get("max_depth", 1) or 1)
        cmd = ["rclone", "lsjson", drive_source, "--config", str(conf_path)]
        if max_depth > 1:
            cmd.extend(["--recursive", "--max-depth", str(max_depth)])
        for p in include_pats:
            cmd.extend(["--include", p])
        for p in exclude_pats:
            cmd.extend(["--exclude", p])
        res = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=45)
        if res.returncode != 0:
            raise RuntimeError(f"drive_ls failed: {(res.stderr or res.stdout).strip()[:240]}")
        raw_items = json.loads(res.stdout) if res.stdout.strip() else []
        entries = [
            {
                "path": it.get("Path"),
                "name": it.get("Name"),
                "size": it.get("Size"),
                "mod_time": it.get("ModTime"),
                "is_dir": bool(it.get("IsDir", False)),
            }
            for it in (raw_items if isinstance(raw_items, list) else [])
            if isinstance(it, dict)
        ]
        out = {
            "direction": "drive_ls",
            "drive_source": drive_source,
            "count": len(entries),
            "entries": entries,
        }
        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

    # 2. Google Drive -> Local workstation pull (zero CU)
    if direction == "drive_to_local":
        if not conf_path:
            raise FileNotFoundError("No rclone.conf found for drive_to_local")
        drive_source = str(args.get("drive_source") or "").strip()
        local_path = str(args.get("local_path") or "").strip()
        if not drive_source or not local_path:
            raise ValueError("`drive_source` and `local_path` are required for direction='drive_to_local'")
        transfer_id = str(args.get("transfer_id") or f"d2l-{uuid.uuid4().hex[:8]}")
        return _launch_transfer_worker(
            data_dir,
            transfer_id,
            spec={
                "kind": "drive_to_local",
                "drive_source": drive_source,
                "local_path": local_path,
                "conf_path": str(conf_path),
                "include": include_pats,
                "exclude": exclude_pats,
            },
            init_rec={
                "mode": "drive_to_local",
                "direction": "drive_to_local",
                "drive_source": drive_source,
                "local_path": local_path,
                "state": "running",
                "phase": "drive_to_local",
                "percent": 0.0,
            },
            async_requested=bool(args.get("async_transfer", False)),
        )

    # 3. Colab VM -> Google Drive push (detached on VM, zero workstation bounce)
    if direction == "vm_to_drive":
        if not session:
            raise ValueError("`session` is required for direction='vm_to_drive'")
        if not conf_path:
            raise FileNotFoundError("No rclone.conf found for vm_to_drive")
        remote_path = str(args.get("remote_path") or "").strip()
        drive_dest = str(args.get("drive_dest") or args.get("drive_cache_path") or "").strip()
        if not remote_path or not drive_dest:
            raise ValueError("`remote_path` and `drive_dest` are required for direction='vm_to_drive'")
        transfer_id = str(args.get("transfer_id") or f"v2d-{uuid.uuid4().hex[:8]}")
        return _launch_transfer_worker(
            data_dir,
            transfer_id,
            spec={
                "kind": "vm_to_drive",
                "session": session,
                "remote_path": remote_path,
                "drive_dest": drive_dest,
                "conf_path": str(conf_path),
                "include": include_pats,
                "exclude": exclude_pats,
            },
            init_rec={
                "mode": "vm_to_drive",
                "direction": "vm_to_drive",
                "session": session,
                "remote_path": remote_path,
                "drive_dest": drive_dest,
                "state": "running",
                "phase": "vm_to_drive",
                "percent": 0.0,
            },
            async_requested=bool(args.get("async_transfer", False)),
        )

    # 4. Clean code bundle pack (optional 0-CU py_compile) -> multi-VM parallel deploy
    if mode == "code_bundle":
        raw_paths = args.get("paths") or ([args["local_path"]] if args.get("local_path") else [])
        if not raw_paths:
            raise ValueError("`paths` (or `local_path`) is required for mode='code_bundle'")
        target_sessions = [str(s).strip() for s in (args.get("sessions") or ([session] if session else [])) if str(s).strip()]
        if not target_sessions:
            raise ValueError("`sessions` (or `session`) is required for mode='code_bundle'")
        remote_dir = str(args.get("remote_path") or "/content/work").strip()
        run_py_compile = bool(args.get("py_compile", True))
        skip_names = {"__pycache__", ".git", ".DS_Store", ".mypy_cache", ".pytest_cache", "node_modules"}

        compiled_count = 0
        packed_files = 0
        tmp_dir = Path(tempfile.mkdtemp(prefix="colab_bundle_"))
        bundle_tar = tmp_dir / f"code_bundle_{uuid.uuid4().hex[:8]}.tar.gz"
        try:
            with tarfile.open(bundle_tar, "w:gz") as tf:
                for raw_p in raw_paths:
                    p = Path(str(raw_p)).expanduser().resolve()
                    if not p.exists():
                        raise FileNotFoundError(f"code_bundle path not found: {p}")
                    if p.is_file():
                        if run_py_compile and p.suffix == ".py":
                            py_compile.compile(str(p), doraise=True)
                            compiled_count += 1
                        tf.add(str(p), arcname=p.name)
                        packed_files += 1
                    else:
                        base_parent = p.parent
                        for root_d, dirnames, filenames in os.walk(p):
                            dirnames[:] = [d for d in dirnames if d not in skip_names]
                            for fn in filenames:
                                if fn in skip_names or fn.endswith((".pyc", ".pyo")):
                                    continue
                                fp = Path(root_d) / fn
                                if run_py_compile and fp.suffix == ".py":
                                    py_compile.compile(str(fp), doraise=True)
                                    compiled_count += 1
                                tf.add(str(fp), arcname=str(fp.relative_to(base_parent)))
                                packed_files += 1
            bundle_bytes = bundle_tar.stat().st_size

            def _deploy_one(sess_name: str) -> dict[str, Any]:
                remote_tar = f"/content/.colab_bundle_{bundle_tar.name}"
                if bundle_bytes <= 24 * 1024 * 1024:
                    res_up = _run_colab(["upload", "-s", sess_name, str(bundle_tar), remote_tar], timeout=120)
                    if res_up.returncode != 0:
                        raise RuntimeError(f"Upload bundle to {sess_name} failed: {(res_up.stderr or res_up.stdout).strip()[:200]}")
                    ext_py = (
                        f"import os, subprocess\n"
                        f"os.makedirs({remote_dir!r}, exist_ok=True)\n"
                        f"subprocess.run(['tar', '-xzf', {remote_tar!r}, '-C', {remote_dir!r}], check=True)\n"
                        f"os.remove({remote_tar!r})\n"
                        f"print('BUNDLE_OK')\n"
                    )
                    r_ex, runner_u = _run_remote_python(sess_name, ext_py, timeout=60, data_dir=data_dir)
                    if r_ex.returncode != 0:
                        raise RuntimeError(f"Extract bundle on {sess_name} failed: {(r_ex.stderr or r_ex.stdout).strip()[:200]}")
                    return {"session": sess_name, "ok": True, "transport": "direct", "runner": runner_u, "remote_dir": remote_dir}
                if not conf_path:
                    raise FileNotFoundError("Bundle >24 MiB requires rclone.conf for Drive staging")
                drive_dst = f"{drive_cache.rstrip('/')}/{bundle_tar.name}"
                r_pull = tool_colab_smart_transfer(
                    data_dir,
                    {
                        "session": sess_name,
                        "direction": "drive_to_vm",
                        "drive_source": drive_dst,
                        "remote_path": remote_tar,
                        "extract_archives": True,
                        "extract_dir": remote_dir,
                    },
                )["structuredContent"]
                return {"session": sess_name, "ok": True, "transport": "drive_pull", "remote_dir": remote_dir, "detail": r_pull}

            if bundle_bytes > 24 * 1024 * 1024:
                if not conf_path:
                    raise FileNotFoundError("Bundle >24 MiB requires rclone.conf for Drive staging")
                r_stage = subprocess.run(
                    ["rclone", "copy", str(bundle_tar), drive_cache, "--config", str(conf_path)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                if r_stage.returncode != 0:
                    raise RuntimeError(f"Stage code_bundle to Drive failed: {(r_stage.stderr or r_stage.stdout).strip()[:200]}")

            with ThreadPoolExecutor(max_workers=min(4, len(target_sessions))) as pool:
                deployed = list(pool.map(_deploy_one, target_sessions))
            out = {
                "mode": "code_bundle",
                "direction": direction,
                "remote_dir": remote_dir,
                "packed_files": packed_files,
                "py_compiled": compiled_count,
                "bundle_bytes": bundle_bytes,
                "sessions": deployed,
            }
            return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    # Batch multi-file upload or download
    files_arg = args.get("files")
    if isinstance(files_arg, list) and files_arg:
        if not session:
            raise ValueError("`session` is required for batch `files` transfer")
        if direction == "upload":
            items: list[tuple[Path, str, int]] = []
            for entry in files_arg:
                lp = Path(str(entry["local_path"])).expanduser()
                rp = str(entry["remote_path"])
                if not lp.is_file():
                    raise FileNotFoundError(f"Local file not found: {lp}")
                items.append((lp, rp, lp.stat().st_size))
            _ensure_remote_dirs(session, [os.path.dirname(rp) for _lp, rp, _sz in items])
            results: list[dict[str, Any]] = []
            small_items = [(lp, rp, sz) for lp, rp, sz in items if sz <= 24 * 1024 * 1024]
            large_items = [(lp, rp, sz) for lp, rp, sz in items if sz > 24 * 1024 * 1024]

            def _up_small(item: tuple[Path, str, int]) -> dict[str, Any]:
                lp, rp, sz = item
                res = _run_colab(["upload", "-s", session, str(lp), rp], timeout=120)
                if res.returncode != 0:
                    raise RuntimeError(f"Upload failed for {lp}: {(res.stderr or res.stdout).strip()[:200]}")
                return {"local_path": str(lp), "remote_path": rp, "bytes": sz, "mode": "direct"}

            if small_items:
                with ThreadPoolExecutor(max_workers=min(3, len(small_items))) as pool:
                    results.extend(list(pool.map(_up_small, small_items)))
            for lp, rp, sz in large_items:
                sub = tool_colab_smart_transfer(
                    data_dir,
                    {
                        "session": session,
                        "direction": "upload",
                        "local_path": str(lp),
                        "remote_path": rp,
                        "mode": mode,
                        "drive_cache_path": drive_cache,
                        "async_transfer": bool(args.get("async_transfer", False)),
                    },
                )["structuredContent"]
                results.append(sub)
            out = {
                "mode": "batch",
                "direction": "upload",
                "session": session,
                "count": len(results),
                "bytes": sum(sz for _lp, _rp, sz in items),
                "files": results,
            }
            return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

        if direction == "download":
            dl_results: list[dict[str, Any]] = []
            total_bytes = 0
            for entry in files_arg:
                lp = Path(str(entry["local_path"])).expanduser()
                rp = str(entry["remote_path"])
                lp.parent.mkdir(parents=True, exist_ok=True)
                res = _run_colab(["download", "-s", session, rp, str(lp)], timeout=300)
                if res.returncode != 0 or not lp.is_file():
                    raise RuntimeError(f"Download failed for {rp}: {(res.stderr or res.stdout).strip()[:200]}")
                sz = lp.stat().st_size
                total_bytes += sz
                dl_results.append({"local_path": str(lp), "remote_path": rp, "bytes": sz, "sha256": _sha256_file(lp)})
            out = {
                "mode": "batch",
                "direction": "download",
                "session": session,
                "count": len(dl_results),
                "bytes": total_bytes,
                "files": dl_results,
            }
            return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}
        raise ValueError(f"Batch `files` is not supported for direction={direction!r}")

    # Direct headless Google Drive -> Colab VM pull (bypasses stale FUSE mounts)
    if direction == "drive_to_vm" or mode == "drive_pull":
        if not session:
            raise ValueError("`session` is required for drive_to_vm / drive_pull")
        if not conf_path:
            raise FileNotFoundError("No rclone.conf found for drive_pull")
        drive_source = str(args.get("drive_source") or drive_cache).strip()
        remote_path = str(args.get("remote_path") or "/content/work").strip()
        extract_archives = bool(args.get("extract_archives", False))
        extract_dir = str(args.get("extract_dir") or remote_path).strip()
        transfer_id = str(args.get("transfer_id") or f"pull-{uuid.uuid4().hex[:8]}")
        return _launch_transfer_worker(
            data_dir,
            transfer_id,
            spec={
                "kind": "drive_pull",
                "drive_source": drive_source,
                "conf_path": str(conf_path),
                "session": session,
                "remote_path": remote_path,
                "extract_archives": extract_archives,
                "extract_dir": extract_dir,
                "include": include_pats,
                "exclude": exclude_pats,
            },
            init_rec={
                "mode": "drive_pull",
                "direction": "drive_to_vm",
                "session": session,
                "drive_source": drive_source,
                "remote_path": remote_path,
                "state": "running",
                "phase": "vm_pull",
                "percent": 0.0,
            },
            async_requested=bool(args.get("async_transfer", False)),
        )

    if direction == "upload":
        if not args.get("local_path") or not args.get("remote_path"):
            raise ValueError("`local_path` and `remote_path` are required for upload")
        local_path = Path(str(args["local_path"])).expanduser()
        remote_path = str(args["remote_path"])
        if not local_path.is_file():
            raise FileNotFoundError(f"Local file not found: {local_path}")
        size_bytes = local_path.stat().st_size
        chosen = mode
        if chosen == "auto":
            if size_bytes <= 24 * 1024 * 1024 and session:
                chosen = "direct"
            elif conf_path and not session:
                chosen = "drive_stage"
            elif conf_path:
                chosen = "drive_stage"
            else:
                chosen = "chunked"

        if chosen == "direct":
            if not session:
                raise ValueError("`session` is required for direct upload")
            _ensure_remote_dirs(session, [os.path.dirname(remote_path)])
            res = _run_colab(["upload", "-s", session, str(local_path), remote_path], timeout=300)
            if res.returncode != 0:
                raise RuntimeError(res.stderr or res.stdout)
            out = {"mode": "direct", "direction": "upload", "bytes": size_bytes, "remote_path": remote_path}
            return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

        if chosen == "drive_stage":
            if not conf_path:
                raise FileNotFoundError("No rclone.conf found for 0-CU Drive staging")
            drive_target = f"{drive_cache.rstrip('/')}/{local_path.name}"
            transfer_id = str(args.get("transfer_id") or f"xfer-{uuid.uuid4().hex[:8]}")
            async_requested = bool(args.get("async_transfer", False)) or size_bytes > 100 * 1024 * 1024
            sync_wait_cap = float(os.environ.get("COLAB_SYNC_TRANSFER_WAIT_SEC", "115") or 115)

            transfers_dir = data_dir / "transfers"
            transfers_dir.mkdir(parents=True, exist_ok=True)
            log_file = transfers_dir / f"{transfer_id}.log"
            spec_file = transfers_dir / f"{transfer_id}.spec.json"
            spec_file.write_text(
                json.dumps(
                    {
                        "transfer_id": transfer_id,
                        "local_path": str(local_path),
                        "drive_cache": drive_cache,
                        "drive_target": drive_target,
                        "conf_path": str(conf_path),
                        "session": session,
                        "remote_path": remote_path,
                        "bytes": size_bytes,
                        "log_file": str(log_file),
                    }
                ),
                encoding="utf-8",
            )

            jobs = _read_json(data_dir / "transfer_jobs.json", {})
            if not isinstance(jobs, dict):
                jobs = {}
            init_rec = {
                "transfer_id": transfer_id,
                "job_id": transfer_id,
                "mode": "drive_stage",
                "direction": "upload",
                "session": session,
                "local_path": str(local_path),
                "drive_target": drive_target,
                "remote_path": remote_path if session else None,
                "bytes": size_bytes,
                "bytes_transferred": 0,
                "percent": 0.0,
                "state": "running",
                "phase": "drive_upload",
                "log_file": str(log_file),
                "started_at": time.time(),
            }
            jobs[transfer_id] = init_rec
            _write_json(data_dir / "transfer_jobs.json", jobs)

            subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    os.path.abspath(__file__),
                    "--data-dir",
                    str(data_dir),
                    "--transfer-worker",
                    str(spec_file),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

            if async_requested:
                out = dict(init_rec)
                out["async"] = True
                return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

            wait_deadline = time.monotonic() + max(1.0, sync_wait_cap)
            while time.monotonic() < wait_deadline:
                cur_jobs = _read_json(data_dir / "transfer_jobs.json", {})
                cur = cur_jobs.get(transfer_id) if isinstance(cur_jobs, dict) else None
                if isinstance(cur, dict):
                    if cur.get("state") == "completed":
                        out = dict(cur)
                        out["async"] = False
                        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}
                    if cur.get("state") == "failed":
                        raise RuntimeError(str(cur.get("error") or "drive_stage transfer failed"))
                time.sleep(0.25)

            cur_jobs = _read_json(data_dir / "transfer_jobs.json", {})
            cur = cur_jobs.get(transfer_id) if isinstance(cur_jobs, dict) else init_rec
            out = dict(cur if isinstance(cur, dict) else init_rec)
            out["async"] = True
            return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

        # Chunked <=24 MiB non-dot upload
        if not session:
            raise ValueError("`session` is required for chunked upload")
        chunk_bytes = 24 * 1024 * 1024
        tag = uuid.uuid4().hex[:8]
        tmp_dir = Path(tempfile.mkdtemp(prefix="colab_chunk_"))
        colab_bin = _resolve_colab_bin()
        expected_sha = _sha256_file(local_path)
        try:
            parts: list[tuple[int, Path, str]] = []
            with open(local_path, "rb") as src:
                idx = 0
                while True:
                    buf = src.read(chunk_bytes)
                    if not buf:
                        break
                    lp = tmp_dir / f"part_{idx:04d}"
                    lp.write_bytes(buf)
                    parts.append((idx, lp, f"/content/colab_up_{tag}_{idx:04d}"))
                    idx += 1

            def _up(item: tuple[int, Path, str]) -> int:
                i, lp, rp = item
                for attempt in range(3):
                    r = subprocess.run([colab_bin, "upload", "-s", session, str(lp), rp], capture_output=True, text=True, timeout=180)
                    if r.returncode == 0:
                        return i
                    time.sleep(1.5 * (attempt + 1))
                raise RuntimeError(f"Chunk {i} failed")

            with ThreadPoolExecutor(max_workers=2) as ex:
                list(ex.map(_up, parts))

            reasm = (
                "import hashlib, os\n"
                f"rp = {remote_path!r}\n"
                f"tag = {tag!r}\n"
                f"n = {len(parts)}\n"
                f"exp = {expected_sha!r}\n"
                "os.makedirs(os.path.dirname(rp), exist_ok=True)\n"
                "h = hashlib.sha256()\n"
                "with open(rp, 'wb') as dst:\n"
                "    for i in range(n):\n"
                "        cp = f'/content/colab_up_{tag}_{i:04d}'\n"
                "        with open(cp, 'rb') as s:\n"
                "            while True:\n"
                "                b = s.read(4*1024*1024)\n"
                "                if not b: break\n"
                "                dst.write(b); h.update(b)\n"
                "        os.remove(cp)\n"
                "assert h.hexdigest() == exp, 'SHA256 mismatch'\n"
                "print('CHUNK_OK:' + str(os.path.getsize(rp)))\n"
            )
            r_res, _ = _run_remote_python(session, reasm, timeout=300, data_dir=data_dir)
            if r_res.returncode != 0:
                raise RuntimeError(r_res.stderr or r_res.stdout)
            out = {"mode": "chunked", "direction": "upload", "bytes": size_bytes, "chunks": len(parts), "sha256": expected_sha, "remote_path": remote_path}
            return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    # Download (single file or remote_glob into local directory)
    if not session:
        raise ValueError("`session` is required for download")
    remote_glob = str(args.get("remote_glob") or "").strip()
    if remote_glob:
        if not args.get("local_path"):
            raise ValueError("`local_path` (destination directory) is required for remote_glob download")
        local_dir = Path(str(args["local_path"])).expanduser()
        local_dir.mkdir(parents=True, exist_ok=True)
        matched = _rest_glob_content(data_dir, session, remote_glob)
        if matched is None:
            g_py = f"import glob, json, os\nprint('GLOB_JSON:' + json.dumps(sorted(p for p in glob.glob({remote_glob!r}) if os.path.isfile(p))))\n"
            g_res, _ = _run_remote_python(session, g_py, timeout=30, data_dir=data_dir)
            if g_res.returncode != 0:
                raise RuntimeError(f"remote_glob failed: {(g_res.stderr or g_res.stdout).strip()[:200]}")
            matched = []
            for ln in (g_res.stdout or "").splitlines():
                if ln.startswith("GLOB_JSON:"):
                    matched = json.loads(ln.split("GLOB_JSON:", 1)[1])
                    break
        if not matched:
            raise FileNotFoundError(f"No remote files matched {remote_glob!r} on {session}")
        dl_files: list[dict[str, Any]] = []
        total_b = 0
        for rp in matched:
            dst = local_dir / Path(rp).name
            r_dl = _run_colab(["download", "-s", session, rp, str(dst)], timeout=300)
            if r_dl.returncode != 0 or not dst.is_file():
                raise RuntimeError(f"Download failed for {rp}: {(r_dl.stderr or r_dl.stdout).strip()[:200]}")
            sz = dst.stat().st_size
            total_b += sz
            dl_files.append({"local_path": str(dst), "remote_path": rp, "bytes": sz, "sha256": _sha256_file(dst)})
        out = {"mode": "glob", "direction": "download", "session": session, "count": len(dl_files), "bytes": total_b, "files": dl_files}
        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

    if not args.get("local_path") or not args.get("remote_path"):
        raise ValueError("`local_path` and `remote_path` are required for download")
    local_path = Path(str(args["local_path"])).expanduser()
    remote_path = str(args["remote_path"])
    local_path.parent.mkdir(parents=True, exist_ok=True)
    res = _run_colab(["download", "-s", session, remote_path, str(local_path)], timeout=600)
    if res.returncode != 0 or not local_path.is_file():
        raise RuntimeError(f"Download failed: {res.stderr or res.stdout}")
    out = {
        "mode": "direct",
        "direction": "download",
        "local_path": str(local_path),
        "bytes": local_path.stat().st_size,
        "sha256": _sha256_file(local_path),
    }
    return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}


def build_detached_wrapper_source() -> str:
    """Return the standalone _wrapper.py source executed via nohup on Colab VMs."""
    return '''import collections, fnmatch, json, os, shutil, subprocess, sys, threading, time
job_dir, script, s_args, job_id = sys.argv[1], sys.argv[2], json.loads(sys.argv[3]), sys.argv[4]
sync_dir = sys.argv[5] if len(sys.argv) > 5 else ""
drive_sync_dest = sys.argv[6] if len(sys.argv) > 6 else ""
sync_include = json.loads(sys.argv[7]) if len(sys.argv) > 7 and sys.argv[7] else []
work_cwd = sys.argv[8] if len(sys.argv) > 8 else ""
custom_log_p = sys.argv[9] if len(sys.argv) > 9 else ""
sync_interval_sec = max(5.0, float(sys.argv[10])) if len(sys.argv) > 10 and sys.argv[10] else 30.0
setup_commands = json.loads(sys.argv[11]) if len(sys.argv) > 11 and sys.argv[11] else []
script_type = sys.argv[12] if len(sys.argv) > 12 and sys.argv[12] else "python"
watch_drive = json.loads(sys.argv[13]) if len(sys.argv) > 13 and sys.argv[13] else None

status_p = f"{job_dir}/status.json"
tail_p = f"{job_dir}/tail.txt"
log_p = f"{job_dir}/job.log"
if custom_log_p:
    os.makedirs(os.path.dirname(custom_log_p) or ".", exist_ok=True)

tail_buf = collections.deque(maxlen=200)
tail_lock = threading.Lock()
tail_partial = [""]

def _append_log_text(lf, extra_lf, text):
    norm = text.replace("\\r", "\\n")
    lf.write(norm)
    if extra_lf is not None:
        extra_lf.write(norm)
    with tail_lock:
        combined = tail_partial[0] + norm
        parts = combined.split("\\n")
        tail_partial[0] = parts[-1]
        for ln in parts[:-1]:
            tail_buf.append(ln)

def write_tail():
    with tail_lock:
        lines = list(tail_buf)
        if tail_partial[0]:
            lines.append(tail_partial[0])
    tmp = tail_p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\\n".join(lines[-200:]) + ("\\n" if lines else ""))
    os.replace(tmp, tail_p)

def write_st(st):
    write_tail()
    tmp = status_p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(tmp, status_p)

def gpu_stats():
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
        )
        if r.returncode == 0 and r.stdout.strip():
            u, used, tot = [x.strip() for x in r.stdout.strip().splitlines()[0].split(",")]
            return f"{u}%", f"{round(float(used)/1024, 1)}/{round(float(tot)/1024, 1)} GB"
    except Exception:
        pass
    return None, None

def _read_proc_stat():
    try:
        with open("/proc/stat", "r", encoding="utf-8") as f:
            parts = [int(x) for x in f.readline().split()[1:]]
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
        return sum(parts), idle
    except Exception:
        return None, None

_cpu_prev = [None, None]
_t_a, _i_a = _read_proc_stat()
if _t_a is not None:
    time.sleep(0.15)
    _t_b, _i_b = _read_proc_stat()
    _cpu_prev = [_t_a, _i_a] if _t_b is None else [_t_a, _i_a]

def cpu_stats():
    t_now, i_now = _read_proc_stat()
    cpu_pct = None
    if t_now is not None and _cpu_prev[0] is not None and t_now > _cpu_prev[0]:
        dt = t_now - _cpu_prev[0]
        di = i_now - _cpu_prev[1]
        cpu_pct = round(max(0.0, min(100.0, 100.0 * (1.0 - di / dt))), 1)
        _cpu_prev[0], _cpu_prev[1] = t_now, i_now
    elif t_now is not None:
        _cpu_prev[0], _cpu_prev[1] = t_now, i_now
    try:
        load_1m = round(os.getloadavg()[0], 2)
    except Exception:
        load_1m = None
    return cpu_pct, os.cpu_count(), load_1m

synced_files = {}
sync_state = {"last_drive_sync_ts": None, "synced_file_count": 0, "last_sync_attempt_ts": 0.0}
rclone_conf_vm = os.environ.get("RCLONE_CONFIG", "/root/.config/rclone/rclone.conf")
if not os.path.isfile(rclone_conf_vm) and os.path.isfile("/content/rclone.conf"):
    rclone_conf_vm = "/content/rclone.conf"

def _matches_include(name):
    if not sync_include:
        return True
    return any(fnmatch.fnmatch(name, pat) for pat in sync_include)

def mirror_job_meta_to_drive():
    if not drive_sync_dest or not shutil.which("rclone") or not os.path.isfile(rclone_conf_vm):
        return
    meta_dest = drive_sync_dest.rstrip("/") + f"/_colab_job/{job_id}"
    for local_f, name in ((status_p, "status.json"), (tail_p, "tail.txt")):
        if os.path.isfile(local_f):
            try:
                subprocess.run(
                    ["rclone", "copyto", local_f, f"{meta_dest}/{name}", "--config", rclone_conf_vm],
                    capture_output=True, text=True, timeout=45,
                )
            except Exception:
                pass

def sync_checkpoints(final=False):
    if not drive_sync_dest:
        return
    if not shutil.which("rclone") or not os.path.isfile(rclone_conf_vm):
        return
    now = time.time()
    if not final and (now - sync_state["last_sync_attempt_ts"]) < sync_interval_sec:
        return
    sync_state["last_sync_attempt_ts"] = now
    if sync_dir and os.path.isdir(sync_dir):
        changed = False
        matched = []
        for root_dir, _dirs, files in os.walk(sync_dir):
            for fn in files:
                if not _matches_include(fn):
                    continue
                fp = os.path.join(root_dir, fn)
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                sig = (st.st_mtime_ns, st.st_size)
                matched.append((fp, sig))
                if synced_files.get(fp) != sig:
                    changed = True
        if changed or final:
            cmd = ["rclone", "copy", sync_dir, drive_sync_dest, "--config", rclone_conf_vm]
            for pat in sync_include:
                cmd.extend(["--include", pat])
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
                if r.returncode == 0:
                    for fp, sig in matched:
                        synced_files[fp] = sig
                    sync_state["last_drive_sync_ts"] = time.time()
                    sync_state["synced_file_count"] = len(synced_files)
            except Exception:
                pass
    mirror_job_meta_to_drive()

t0 = time.time()
proc_env = os.environ.copy()
if work_cwd:
    cur_pp = proc_env.get("PYTHONPATH", "")
    proc_env["PYTHONPATH"] = f"{work_cwd}:{cur_pp}" if cur_pp else work_cwd

cur_pid = [os.getpid()]
done_ev = threading.Event()

def hb():
    while not done_ev.is_set():
        gu, vr = gpu_stats()
        cp, cc, l1 = cpu_stats()
        write_st({
            "job_id": job_id,
            "state": "running",
            "pid": cur_pid[0],
            "cwd": work_cwd or None,
            "log_path": custom_log_p or log_p,
            "started_at": t0,
            "heartbeat_ts": time.time(),
            "elapsed_sec": round(time.time() - t0, 1),
            "gpu_util": gu,
            "vram_used": vr,
            "cpu_pct": cp,
            "cpu_count": cc,
            "load_1m": l1,
            "exit_code": None,
            "last_drive_sync_ts": sync_state["last_drive_sync_ts"],
            "synced_file_count": sync_state["synced_file_count"],
        })
        sync_checkpoints(final=False)
        done_ev.wait(10.0)

th = threading.Thread(target=hb, daemon=True)
th.start()
extra_lf = open(custom_log_p, "w", encoding="utf-8", buffering=1) if custom_log_p else None
rc = 0
try:
    with open(log_p, "w", encoding="utf-8", buffering=1) as lf:
        for idx, scmd in enumerate(setup_commands):
            _append_log_text(lf, extra_lf, f"[setup {idx + 1}/{len(setup_commands)}] $ {scmd}\\n")
            sp = subprocess.Popen(
                ["bash", "-lc", scmd],
                cwd=work_cwd or None,
                env=proc_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            cur_pid[0] = sp.pid
            for ch in iter(lambda: sp.stdout.read(256), ""):
                _append_log_text(lf, extra_lf, ch)
            src = sp.wait()
            if src != 0:
                _append_log_text(lf, extra_lf, f"[setup] command failed with exit code {src}\\n")
                rc = src
                break

        if rc == 0 and isinstance(watch_drive, dict):
            w_dir = str(watch_drive.get("watch_drive_dir") or "")
            w_glob = str(watch_drive.get("match_glob") or "*")
            w_cmd_tpl = str(watch_drive.get("on_file_command") or "")
            w_res_dir = str(watch_drive.get("result_dir") or f"{job_dir}/results")
            w_res_dst = str(watch_drive.get("result_drive_dest") or "")
            w_poll = max(5.0, float(watch_drive.get("poll_interval_sec", 20.0) or 20.0))
            w_idle_min = float(watch_drive.get("idle_exit_minutes", 15.0) or 15.0)
            os.makedirs(w_res_dir, exist_ok=True)
            inbox = f"{job_dir}/inbox"
            os.makedirs(inbox, exist_ok=True)
            seen = set()
            last_work_ts = time.time()
            _append_log_text(lf, extra_lf, f"[watch_drive] watching {w_dir} ({w_glob}) idle_exit={w_idle_min}m\\n")
            while True:
                lsr = subprocess.run(
                    ["rclone", "lsf", w_dir, "--files-only", "--config", rclone_conf_vm],
                    capture_output=True, text=True, timeout=60,
                )
                names = [ln.strip() for ln in (lsr.stdout or "").splitlines() if ln.strip() and fnmatch.fnmatch(ln.strip(), w_glob)]
                new_names = [n for n in sorted(names) if n not in seen]
                if new_names:
                    last_work_ts = time.time()
                    for name in new_names:
                        seen.add(name)
                        local_f = os.path.join(inbox, os.path.basename(name))
                        stem = os.path.splitext(os.path.basename(name))[0]
                        _append_log_text(lf, extra_lf, f"[watch_drive] pulling {name} -> {local_f}\\n")
                        subprocess.run(
                            ["rclone", "copyto", w_dir.rstrip("/") + "/" + name, local_f, "--config", rclone_conf_vm],
                            check=True, timeout=300,
                        )
                        run_cmd = w_cmd_tpl.format(local_file=local_f, stem=stem, filename=os.path.basename(name))
                        _append_log_text(lf, extra_lf, f"[watch_drive] running: {run_cmd}\\n")
                        wp = subprocess.Popen(
                            ["bash", "-lc", run_cmd],
                            cwd=work_cwd or None,
                            env=proc_env,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            text=True,
                            bufsize=1,
                        )
                        cur_pid[0] = wp.pid
                        for ch in iter(lambda: wp.stdout.read(256), ""):
                            _append_log_text(lf, extra_lf, ch)
                        wrc = wp.wait()
                        _append_log_text(lf, extra_lf, f"[watch_drive] finished {name} rc={wrc}\\n")
                        if w_res_dst and os.path.isdir(w_res_dir):
                            subprocess.run(
                                ["rclone", "copy", w_res_dir, w_res_dst, "--config", rclone_conf_vm],
                                capture_output=True, text=True, timeout=180,
                            )
                elif (time.time() - last_work_ts) >= (w_idle_min * 60.0):
                    _append_log_text(lf, extra_lf, f"[watch_drive] idle for {w_idle_min}m, exiting cleanly\\n")
                    break
                time.sleep(w_poll)
        elif rc == 0 and script:
            run_argv = ["bash", script, *s_args] if script_type == "bash" else [sys.executable, "-u", script, *s_args]
            proc = subprocess.Popen(
                run_argv,
                cwd=work_cwd or None,
                env=proc_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            cur_pid[0] = proc.pid
            for ch in iter(lambda: proc.stdout.read(256), ""):
                _append_log_text(lf, extra_lf, ch)
            rc = proc.wait()
finally:
    if extra_lf is not None:
        extra_lf.close()

done_ev.set()
th.join(timeout=2.0)
sync_checkpoints(final=True)
gu, vr = gpu_stats()
cp, cc, l1 = cpu_stats()
write_st({
    "job_id": job_id,
    "state": "completed" if rc == 0 else "failed",
    "pid": cur_pid[0],
    "cwd": work_cwd or None,
    "log_path": custom_log_p or log_p,
    "started_at": t0,
    "heartbeat_ts": time.time(),
    "elapsed_sec": round(time.time() - t0, 1),
    "gpu_util": gu,
    "vram_used": vr,
    "cpu_pct": cp,
    "cpu_count": cc,
    "load_1m": l1,
    "exit_code": rc,
    "last_drive_sync_ts": sync_state["last_drive_sync_ts"],
    "synced_file_count": sync_state["synced_file_count"],
})
mirror_job_meta_to_drive()
'''


def tool_colab_launch_detached(data_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
    session = str(args["session"])
    raw_script = str(args.get("remote_script_path") or args.get("script_path") or "").strip()
    inline_script = str(args.get("inline_script") or "")
    script_type = str(args.get("script_type") or "python").strip().lower()
    setup_commands = [str(c) for c in (args.get("setup_commands") or []) if str(c).strip()]
    sync_interval_sec = max(5.0, float(args.get("sync_interval_sec", 30.0) or 30.0))
    watch_drive = args.get("watch_drive") if isinstance(args.get("watch_drive"), dict) else None

    if not raw_script and not inline_script.strip() and not watch_drive:
        raise ValueError("Provide at least one of `script_path`, `remote_script_path`, `inline_script`, or `watch_drive`")

    job_id = str(args.get("job_id") or f"job-{uuid.uuid4().hex[:8]}")
    script_args = [str(x) for x in (args.get("args") or [])]
    extra_env = {str(k): str(v) for k, v in (args.get("env") or {}).items()}
    auto_stop_vm = bool(args.get("auto_stop_vm", False))
    sync_dir = str(args.get("sync_dir") or "").strip()
    drive_sync_dest = str(args.get("drive_sync_dest") or "").strip()
    sync_include = [str(x) for x in (args.get("sync_include") or [])]
    cwd = str(args.get("cwd") or "").strip()
    custom_log_path = str(args.get("log_path") or "").strip()
    kill_existing_pattern = str(args.get("kill_existing_pattern") or "").strip()
    kill_pids = [int(p) for p in (args.get("kill_pids") or [])]
    clean_globs = [str(g) for g in (args.get("clean_globs") or [])]

    remote_dir = f"/content/.colab_jobs/{job_id}"
    script_b64 = ""
    is_remote_script = False

    if inline_script.strip():
        ext = ".sh" if script_type == "bash" else ".py"
        script_name = f"inline_script{ext}"
        remote_script = f"{remote_dir}/{script_name}"
        script_b64 = base64.b64encode(inline_script.encode("utf-8")).decode("ascii")
    elif raw_script:
        local_candidate = Path(raw_script).expanduser()
        is_remote_script = bool(args.get("remote_script_path")) or (
            not local_candidate.is_file() and raw_script.startswith("/content/")
        )
        if is_remote_script:
            remote_script = raw_script
            script_name = Path(raw_script).name
        else:
            if not local_candidate.is_file():
                raise FileNotFoundError(f"Script not found: {local_candidate}")
            script_name = local_candidate.name
            remote_script = f"{remote_dir}/{script_name}"
            if local_candidate.stat().st_size <= 512 * 1024:
                script_b64 = base64.b64encode(local_candidate.read_bytes()).decode("ascii")
            else:
                _ensure_remote_dirs(session, [remote_dir])
                res_up = _run_colab(["upload", "-s", session, str(local_candidate), remote_script], timeout=120)
                if res_up.returncode != 0:
                    raise RuntimeError(f"Failed to upload script: {res_up.stderr or res_up.stdout}")
    else:
        script_name = "watch_drive"
        remote_script = ""

    wrapper_src = build_detached_wrapper_source()
    env_map: dict[str, str] = {}
    if (sync_dir and drive_sync_dest) or drive_sync_dest or watch_drive:
        conf_path = _find_rclone_conf()
        if conf_path:
            env_map["RCLONE_CONF_B64"] = base64.b64encode(conf_path.read_bytes()).decode("ascii")

    runner_code = (
        "import base64, glob, json, os, shutil, signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        f"job_dir = {remote_dir!r}\n"
        f"script = {remote_script!r}\n"
        f"script_b64 = {script_b64!r}\n"
        f"is_remote = {is_remote_script!r}\n"
        f"s_args = {script_args!r}\n"
        f"extra_env = {extra_env!r}\n"
        f"job_id = {job_id!r}\n"
        f"sync_dir = {sync_dir!r}\n"
        f"drive_sync_dest = {drive_sync_dest!r}\n"
        f"sync_include = {sync_include!r}\n"
        f"work_cwd = {cwd!r}\n"
        f"custom_log_path = {custom_log_path!r}\n"
        f"sync_interval_sec = {str(sync_interval_sec)!r}\n"
        f"setup_commands = {setup_commands!r}\n"
        f"script_type = {script_type!r}\n"
        f"watch_drive = {watch_drive!r}\n"
        f"kill_pattern = {kill_existing_pattern!r}\n"
        f"kill_pids = {kill_pids!r}\n"
        f"clean_globs = {clean_globs!r}\n"
        f"wrapper_src = {wrapper_src!r}\n"
        "os.makedirs(job_dir, exist_ok=True)\n"
        "if script_b64:\n"
        "    with open(script, 'wb') as sf:\n"
        "        sf.write(base64.b64decode(script_b64))\n"
        "elif is_remote and script and not os.path.isfile(script):\n"
        "    sys.stderr.write(f'Remote script not found: {script}\\n')\n"
        "    sys.exit(2)\n"
        "killed = []\n"
        "self_pids = {os.getpid(), os.getppid()}\n"
        "for pid in kill_pids:\n"
        "    if pid not in self_pids:\n"
        "        try:\n"
        "            os.kill(pid, signal.SIGKILL)\n"
        "            killed.append(pid)\n"
        "        except ProcessLookupError:\n"
        "            pass\n"
        "if kill_pattern:\n"
        "    for entry in os.listdir('/proc'):\n"
        "        if not entry.isdigit(): continue\n"
        "        pid = int(entry)\n"
        "        if pid in self_pids or pid <= 1: continue\n"
        "        try:\n"
        "            cmd_raw = open(f'/proc/{pid}/cmdline', 'rb').read().replace(b'\\x00', b' ').decode('utf-8', 'replace')\n"
        "        except Exception:\n"
        "            continue\n"
        "        if kill_pattern in cmd_raw and 'colab_pilot' not in cmd_raw and 'jupyter' not in cmd_raw:\n"
        "            try:\n"
        "                os.kill(pid, signal.SIGKILL)\n"
        "                killed.append(pid)\n"
        "            except ProcessLookupError:\n"
        "                pass\n"
        "if killed:\n"
        "    time.sleep(0.5)\n"
        "for g in clean_globs:\n"
        "    for fp in glob.glob(g):\n"
        "        try:\n"
        "            if os.path.isfile(fp) or os.path.islink(fp): os.unlink(fp)\n"
        "        except OSError:\n"
        "            pass\n"
        "if os.environ.get('RCLONE_CONF_B64'):\n"
        "    for rc_str in ('/root/.config/rclone/rclone.conf', '/content/rclone.conf'):\n"
        "        rc = Path(rc_str)\n"
        "        rc.parent.mkdir(parents=True, exist_ok=True)\n"
        "        rc.write_bytes(base64.b64decode(os.environ['RCLONE_CONF_B64']))\n"
        "        os.chmod(rc, 0o600)\n"
        "    if not shutil.which('rclone'):\n"
        "        subprocess.run(['bash', '-c', 'apt-get update -qq && apt-get install -y -qq rclone >/dev/null'], check=False)\n"
        "wrapper = f'{job_dir}/_wrapper.py'\n"
        "with open(wrapper, 'w', encoding='utf-8') as f: f.write(wrapper_src)\n"
        "env = os.environ.copy()\n"
        "env['PYTHONUNBUFFERED'] = '1'\n"
        "env['TQDM_MININTERVAL'] = '5'\n"
        "env.update(extra_env)\n"
        "cmd = ['nohup', sys.executable, '-u', wrapper, job_dir, script, json.dumps(s_args), job_id, sync_dir, drive_sync_dest, json.dumps(sync_include), work_cwd, custom_log_path, sync_interval_sec, json.dumps(setup_commands), script_type, json.dumps(watch_drive) if watch_drive else '']\n"
        "p = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=open(f'{job_dir}/nohup.out', 'w'), stderr=subprocess.STDOUT, start_new_session=True)\n"
        "print('DETACHED_PID:' + str(p.pid))\n"
        "if killed: print('KILLED_PIDS:' + json.dumps(killed))\n"
    )
    res_ex, runner_used = _run_remote_python(session, runner_code, env_map=env_map, timeout=60, data_dir=data_dir)
    if res_ex.returncode != 0:
        raise RuntimeError(f"Detached launch failed: {res_ex.stderr or res_ex.stdout}")

    detached_pid = None
    killed_out: list[int] = []
    for ln in (res_ex.stdout or "").splitlines():
        if ln.startswith("DETACHED_PID:"):
            try:
                detached_pid = int(ln.split("DETACHED_PID:", 1)[1].strip())
            except ValueError:
                pass
        elif ln.startswith("KILLED_PIDS:"):
            try:
                killed_out = json.loads(ln.split("KILLED_PIDS:", 1)[1])
            except Exception:
                pass

    jobs = _read_json(data_dir / "detached_jobs.json", {})
    if not isinstance(jobs, dict):
        jobs = {}
    job_rec = {
        "job_id": job_id,
        "session": session,
        "script_name": script_name,
        "script_type": script_type,
        "remote_script": remote_script or None,
        "remote_dir": remote_dir,
        "cwd": cwd or None,
        "log_path": custom_log_path or f"{remote_dir}/job.log",
        "pid": detached_pid,
        "killed_pids": killed_out,
        "runner_used": runner_used,
        "state": "running",
        "auto_stop_vm": auto_stop_vm,
        "sync_dir": sync_dir or None,
        "drive_sync_dest": drive_sync_dest or None,
        "sync_interval_sec": sync_interval_sec,
        "watch_drive": bool(watch_drive),
        "started_at": time.time(),
    }
    jobs[job_id] = job_rec
    _write_json(data_dir / "detached_jobs.json", jobs)
    keepalive = _ensure_keepalive_daemon(data_dir)
    job_rec["keepalive_pid"] = keepalive.get("pid")
    try:
        header_lines = [f"# Detached job: {job_id} ({script_name})"]
        if cwd:
            header_lines.append(f"# cwd: {cwd}")
        if extra_env:
            header_lines.append(f"# env keys: {', '.join(sorted(extra_env))}")
        if drive_sync_dest:
            header_lines.append(f"# drive_sync_dest: {drive_sync_dest}")
        if inline_script.strip():
            body = _truncate_nb_text(inline_script.strip(), 64 * 1024)
            if script_type == "bash" and not body.startswith("%%bash"):
                body = "%%bash\n" + body
        elif raw_script and not is_remote_script:
            lp = Path(raw_script).expanduser()
            if lp.is_file() and lp.stat().st_size <= 64 * 1024:
                body = lp.read_text(encoding="utf-8", errors="replace").strip()
            else:
                body = f"# script: {raw_script}\n# args: {' '.join(script_args)}"
        elif watch_drive:
            body = f"# watch_drive: {json.dumps(watch_drive)}"
        else:
            body = f"# remote script: {remote_script}\n# args: {' '.join(script_args)}"
        nb_src = "\n".join(header_lines) + "\n" + body + "\n"
        nb_out = [
            {
                "output_type": "stream",
                "name": "stdout",
                "text": [f"Launched detached job {job_id} (PID {detached_pid}) on {session}\nLog: {job_rec['log_path']}\n"],
            }
        ]
        _record_notebook_cell(
            data_dir,
            session,
            cell_type="code",
            source=nb_src,
            outputs=nb_out,
            meta={
                "kind": "detached_job",
                "job_id": job_id,
                "script_name": script_name,
                "remote_script": remote_script or None,
                "log_path": job_rec["log_path"],
                "state": "running",
                "pid": detached_pid,
                "started_at": job_rec["started_at"],
            },
            upsert_job_id=job_id,
            sync_remote=True,
        )
    except Exception:
        pass
    return {"content": [{"type": "text", "text": json.dumps(job_rec, indent=2)}], "structuredContent": job_rec}


def _fetch_session_telemetry(session: str) -> dict[str, Any] | None:
    local_sessions = _read_json(_sessions_file(), {})
    if not isinstance(local_sessions, dict):
        return None
    meta = local_sessions.get(session)
    if not isinstance(meta, dict):
        return None
    ep = str(meta.get("endpoint") or "")
    url = str(meta.get("url") or "")
    tok = str(meta.get("token") or "")
    if ep and url and tok and _token_looks_valid(meta.get("token_expires_at")):
        return _fetch_single_vm_http_resources(ep, url, tok)
    return None


def _poll_drive_fallback(drive_sync_dest: str, job_id: str, tail_lines: int) -> dict[str, Any] | None:
    """When a VM is stopped/unreachable, pull final status.json + tail.txt from Drive."""
    conf_path = _find_rclone_conf()
    if not conf_path or not drive_sync_dest:
        return None
    meta_base = drive_sync_dest.rstrip("/") + f"/_colab_job/{job_id}"
    try:
        r_st = subprocess.run(
            ["rclone", "cat", f"{meta_base}/status.json", "--config", str(conf_path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=25,
        )
        if r_st.returncode != 0 or not r_st.stdout.strip():
            return None
        st_obj = json.loads(r_st.stdout)
        tail: list[str] = []
        r_tl = subprocess.run(
            ["rclone", "cat", f"{meta_base}/tail.txt", "--config", str(conf_path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=25,
        )
        if r_tl.returncode == 0 and r_tl.stdout:
            lines = r_tl.stdout.splitlines()
            tail = lines[-tail_lines:] if tail_lines > 0 else []
        st_obj["tail_lines"] = tail
        st_obj["tail_line"] = tail[-1] if tail else ""
        st_obj["source"] = "drive_fallback"
        st_obj["drive_meta_path"] = meta_base
        return st_obj
    except Exception:
        return None


def tool_colab_poll_job(data_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
    job_id = str(args.get("job_id") or "").strip()
    session = str(args.get("session") or "").strip()
    tail_lines = int(args.get("tail_lines", 30) or 30)
    log_path = str(args.get("log_path") or "").strip()
    pid_arg = args.get("pid")
    process_pattern = str(args.get("process_pattern") or "").strip()
    artifacts_dir = str(args.get("artifacts_dir") or "").strip()

    if job_id:
        for fname in ("transfer_jobs.json", "alloc_jobs.json", "shard_jobs.json", "watch_jobs.json"):
            store = _read_json(data_dir / fname, {})
            if isinstance(store, dict) and job_id in store and isinstance(store[job_id], dict):
                rec = dict(store[job_id])
                lp = Path(str(rec.get("log_file") or ""))
                if lp.is_file() and tail_lines > 0:
                    rec["tail_lines"] = lp.read_text(encoding="utf-8", errors="replace").splitlines()[-tail_lines:]
                elif "tail_lines" not in rec:
                    rec["tail_lines"] = []
                # Refresh alive state for watch/shard background PIDs
                bg_pid = rec.get("pid")
                if fname in {"shard_jobs.json", "watch_jobs.json"} and isinstance(bg_pid, int) and rec.get("state") == "running":
                    try:
                        os.kill(bg_pid, 0)
                    except OSError:
                        rec["state"] = "finished"
                        store[job_id] = rec
                        _write_json(data_dir / fname, store)
                return {"content": [{"type": "text", "text": json.dumps(rec, indent=2)}], "structuredContent": rec}

    # Auto-resolve latest detached job if neither job_id nor ad-hoc inspection args were passed
    if not job_id and session and not (log_path or pid_arg is not None or process_pattern or artifacts_dir):
        jobs = _read_json(data_dir / "detached_jobs.json", {})
        if isinstance(jobs, dict):
            cand = [j for j in jobs.values() if isinstance(j, dict) and j.get("session") == session]
            cand.sort(key=lambda j: float(j.get("started_at", 0) or 0), reverse=True)
            if cand:
                job_id = str(cand[0].get("job_id") or "")

    # Ad-hoc log / PID / process_pattern / artifacts_dir inspection mode
    if not job_id:
        if not session:
            raise ValueError("Provide `job_id` or `session` (with optional `log_path`, `pid`, `process_pattern`, `artifacts_dir`)")
        if not (log_path or pid_arg is not None or process_pattern or artifacts_dir):
            raise ValueError("No tracked job found for session; pass `job_id`, `log_path`, `pid`, `process_pattern`, or `artifacts_dir`")

        # Pure HTTP REST fast-path when no process inspection is requested and paths are under /content
        if pid_arg is None and not process_pattern:
            rest_ok = True
            rest_out: dict[str, Any] = {"session": session, "mode": "adhoc", "transport": "rest", "log_path": log_path or None, "tail_lines": [], "artifacts": [], "matched_processes": []}
            if log_path:
                raw_b = _rest_download_bytes(data_dir, session, log_path, timeout=12.0)
                if raw_b is None:
                    rest_ok = False
                else:
                    lines = raw_b.decode("utf-8", errors="replace").replace("\r", "\n").splitlines()
                    rest_out["tail_lines"] = lines[-tail_lines:] if tail_lines > 0 else []
                    rest_out["tail_line"] = rest_out["tail_lines"][-1] if rest_out["tail_lines"] else ""
                    rest_out["log_size_bytes"] = len(raw_b)
            if rest_ok and artifacts_dir:
                try:
                    dir_obj = _rest_contents_request(data_dir, session, artifacts_dir, method="GET", content=1, timeout=10.0)
                except Exception:
                    dir_obj = None
                if isinstance(dir_obj, dict) and dir_obj.get("type") == "directory":
                    items = []
                    for ent in dir_obj.get("content") or []:
                        if isinstance(ent, dict) and ent.get("type") != "directory":
                            rel_p = str(ent.get("path") or "").lstrip("/")
                            items.append({"name": ent.get("name"), "path": f"/content/{rel_p}", "size_bytes": ent.get("size"), "last_modified": ent.get("last_modified")})
                    rest_out["artifacts"] = items[:50]
                else:
                    rest_ok = False
            if rest_ok:
                telem = _fetch_session_telemetry(session)
                if telem:
                    rest_out["telemetry"] = telem
                rest_out["state"] = "idle"
                return {"content": [{"type": "text", "text": json.dumps(rest_out, indent=2)}], "structuredContent": rest_out}

        inspect_py = (
            "import json, os, subprocess, time\n"
            f"log_path = {log_path!r}\n"
            f"tail_n = {tail_lines!r}\n"
            f"pid_arg = {int(pid_arg) if pid_arg is not None else None!r}\n"
            f"pat = {process_pattern!r}\n"
            f"art_dir = {artifacts_dir!r}\n"
            "out = {'matched_processes': [], 'artifacts': [], 'tail_lines': []}\n"
            "self_pids = {os.getpid(), os.getppid()}\n"
            "for entry in os.listdir('/proc'):\n"
            "    if not entry.isdigit(): continue\n"
            "    p = int(entry)\n"
            "    if p in self_pids or p <= 1: continue\n"
            "    try:\n"
            "        cmd = open(f'/proc/{p}/cmdline', 'rb').read().replace(b'\\x00', b' ').decode('utf-8', 'replace').strip()\n"
            "    except Exception:\n"
            "        continue\n"
            "    if not cmd or 'colab_pilot' in cmd: continue\n"
            "    hit = (pid_arg is not None and p == pid_arg) or (pat and pat in cmd)\n"
            "    if hit:\n"
            "        rss_mb = None\n"
            "        try:\n"
            "            for ln in open(f'/proc/{p}/status', encoding='utf-8'):\n"
            "                if ln.startswith('VmRSS:'):\n"
            "                    rss_mb = round(int(ln.split()[1]) / 1024.0, 1)\n"
            "                    break\n"
            "        except Exception: pass\n"
            "        out['matched_processes'].append({'pid': p, 'cmdline': cmd[:240], 'rss_mb': rss_mb})\n"
            "if log_path and os.path.isfile(log_path):\n"
            "    st = os.stat(log_path)\n"
            "    out['log_size_bytes'] = st.st_size\n"
            "    out['log_mtime'] = st.st_mtime\n"
            "    with open(log_path, 'rb') as f:\n"
            "        if st.st_size > 262144: f.seek(-262144, os.SEEK_END)\n"
            "        txt = f.read().decode('utf-8', 'replace').replace('\\r', '\\n')\n"
            "    lines = txt.splitlines()\n"
            "    out['tail_lines'] = lines[-tail_n:] if tail_n > 0 else []\n"
            "elif log_path:\n"
            "    out['log_missing'] = True\n"
            "if art_dir and os.path.isdir(art_dir):\n"
            "    items = []\n"
            "    for fn in os.listdir(art_dir):\n"
            "        fp = os.path.join(art_dir, fn)\n"
            "        if os.path.isfile(fp):\n"
            "            st = os.stat(fp)\n"
            "            items.append({'name': fn, 'path': fp, 'size_bytes': st.st_size, 'mtime': st.st_mtime})\n"
            "    items.sort(key=lambda x: x['mtime'], reverse=True)\n"
            "    out['artifacts'] = items[:50]\n"
            "try:\n"
            "    r = subprocess.run(['nvidia-smi', '--query-gpu=utilization.gpu,memory.used,memory.total', '--format=csv,noheader,nounits'], capture_output=True, text=True, timeout=4)\n"
            "    if r.returncode == 0 and r.stdout.strip():\n"
            "        u, used, tot = [x.strip() for x in r.stdout.strip().splitlines()[0].split(',')]\n"
            "        out['gpu_util'] = f'{u}%'\n"
            "        out['vram_used'] = f'{round(float(used)/1024, 1)}/{round(float(tot)/1024, 1)} GB'\n"
            "except Exception: pass\n"
            "print('POLL_ADHOC_JSON:' + json.dumps(out))\n"
        )
        res, _ = _run_remote_python(session, inspect_py, timeout=25, data_dir=data_dir)
        if res.returncode != 0:
            out = {"session": session, "state": "vm_unreachable", "detail": (res.stderr or res.stdout).strip()[:240]}
            return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}
        parsed: dict[str, Any] = {}
        for ln in (res.stdout or "").splitlines():
            if ln.startswith("POLL_ADHOC_JSON:"):
                parsed = json.loads(ln.split("POLL_ADHOC_JSON:", 1)[1])
                break
        parsed["session"] = session
        parsed["mode"] = "adhoc"
        parsed["log_path"] = log_path or None
        parsed["state"] = "running" if parsed.get("matched_processes") else "idle"
        parsed["tail_line"] = parsed["tail_lines"][-1] if parsed.get("tail_lines") else ""
        telem = _fetch_session_telemetry(session)
        if telem:
            parsed["telemetry"] = telem
        return {"content": [{"type": "text", "text": json.dumps(parsed, indent=2)}], "structuredContent": parsed}

    jobs = _read_json(data_dir / "detached_jobs.json", {})
    tracked_rec = jobs.get(job_id) if isinstance(jobs, dict) and isinstance(jobs.get(job_id), dict) else {}
    if not session and tracked_rec:
        session = str(tracked_rec.get("session") or "")
    drive_sync_dest = str(tracked_rec.get("drive_sync_dest") or "") if tracked_rec else ""
    if not session and not drive_sync_dest:
        raise ValueError("`session` is required when polling a remote Colab job")

    remote_st = f"/content/.colab_jobs/{job_id}/status.json"
    remote_tail = f"/content/.colab_jobs/{job_id}/tail.txt"
    remote_log = f"/content/.colab_jobs/{job_id}/job.log"

    st_obj: dict[str, Any] | None = None
    tail: list[str] = []
    transport = "rest"

    # 1. Pure HTTP REST fast-path (zero WebSocket, O(1) tail.txt)
    if session:
        st_bytes = _rest_download_bytes(data_dir, session, remote_st, timeout=12.0)
        if st_bytes:
            try:
                st_obj = json.loads(st_bytes.decode("utf-8", errors="replace"))
                tl_bytes = _rest_download_bytes(data_dir, session, remote_tail, timeout=10.0)
                if tl_bytes is None:
                    tl_bytes = _rest_download_bytes(data_dir, session, remote_log, timeout=15.0)
                if tl_bytes:
                    lines = tl_bytes.decode("utf-8", errors="replace").splitlines()
                    tail = lines[-tail_lines:] if tail_lines > 0 else []
            except Exception:
                st_obj = None

    # 2. Fallback to `colab download` (prefers tail.txt over full job.log)
    if st_obj is None and session:
        transport = "colab_download"
        tmp_dir = Path(tempfile.mkdtemp(prefix="colab_poll_"))
        try:
            st_local = tmp_dir / "status.json"
            tail_local = tmp_dir / "tail.txt"
            log_local = tmp_dir / "job.log"
            r_st = _run_colab(["download", "-s", session, remote_st, str(st_local)], timeout=30)
            if r_st.returncode == 0 and st_local.is_file():
                st_obj = json.loads(st_local.read_text(encoding="utf-8"))
                r_tl = _run_colab(["download", "-s", session, remote_tail, str(tail_local)], timeout=20)
                if r_tl.returncode == 0 and tail_local.is_file():
                    lines = tail_local.read_text(encoding="utf-8", errors="replace").splitlines()
                    tail = lines[-tail_lines:] if tail_lines > 0 else []
                else:
                    r_lg = _run_colab(["download", "-s", session, remote_log, str(log_local)], timeout=30)
                    if r_lg.returncode == 0 and log_local.is_file():
                        lines = log_local.read_text(encoding="utf-8", errors="replace").splitlines()
                        tail = lines[-tail_lines:] if tail_lines > 0 else []
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    # 3. Post-teardown Drive fallback if VM is stopped/unreachable
    if st_obj is None and drive_sync_dest:
        fb = _poll_drive_fallback(drive_sync_dest, job_id, tail_lines)
        if fb is not None:
            fb["session"] = session
            if isinstance(jobs, dict) and job_id in jobs:
                jobs[job_id].update({"state": fb.get("state", "completed"), "exit_code": fb.get("exit_code"), "tail_line": fb.get("tail_line", "")})
                _write_json(data_dir / "detached_jobs.json", jobs)
            return {"content": [{"type": "text", "text": json.dumps(fb, indent=2)}], "structuredContent": fb}

    if st_obj is None:
        out = {"job_id": job_id, "session": session, "state": "vm_unreachable", "detail": "Unable to read status.json from VM or Drive"}
        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

    st_obj["session"] = session
    st_obj["transport"] = transport
    st_obj["tail_lines"] = tail
    st_obj["tail_line"] = tail[-1] if tail else ""
    telem = _fetch_session_telemetry(session)
    if telem:
        st_obj["telemetry"] = telem

    if isinstance(jobs, dict) and job_id in jobs:
        jobs[job_id].update(
            {
                "state": st_obj.get("state", "running"),
                "gpu_util": st_obj.get("gpu_util"),
                "vram_used": st_obj.get("vram_used"),
                "cpu_pct": st_obj.get("cpu_pct"),
                "cpu_count": st_obj.get("cpu_count"),
                "load_1m": st_obj.get("load_1m"),
                "exit_code": st_obj.get("exit_code"),
                "tail_line": st_obj.get("tail_line", ""),
            }
        )
        _write_json(data_dir / "detached_jobs.json", jobs)
    if st_obj.get("cpu_pct") is not None:
        _record_vm_cpu_telemetry(
            data_dir,
            session,
            {
                "cpu_pct": st_obj.get("cpu_pct"),
                "cpu_count": st_obj.get("cpu_count"),
                "load_1m": st_obj.get("load_1m"),
                "sampled_at": st_obj.get("heartbeat_ts") or time.time(),
                "source": "detached_job",
            },
        )

    if job_id and session:
        try:
            tail_txt = _truncate_nb_text("\n".join(tail) + ("\n" if tail else ""), 64 * 1024)
            poll_outputs = [{"output_type": "stream", "name": "stdout", "text": _nb_source_lines(tail_txt)}] if tail_txt else None
            _record_notebook_cell(
                data_dir,
                session,
                cell_type="code",
                source=f"# Detached job: {job_id}\n# log: {remote_log}\n",
                outputs=poll_outputs,
                meta={
                    "kind": "detached_job",
                    "job_id": job_id,
                    "state": st_obj.get("state", "running"),
                    "exit_code": st_obj.get("exit_code"),
                    "gpu_util": st_obj.get("gpu_util"),
                    "vram_used": st_obj.get("vram_used"),
                    "cpu_pct": st_obj.get("cpu_pct"),
                },
                upsert_job_id=job_id,
                sync_remote=False,
            )
        except Exception:
            pass

    return {"content": [{"type": "text", "text": json.dumps(st_obj, indent=2)}], "structuredContent": st_obj}


def tool_colab_exec(data_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
    session = str(args["session"]).strip()
    command = str(args.get("command") or "").strip()
    python_code = str(args.get("python_code") or "")
    cwd = str(args.get("cwd") or "").strip()
    extra_env = {str(k): str(v) for k, v in (args.get("env") or {}).items()}
    kill_pids = [int(p) for p in (args.get("kill_pids") or [])]
    kill_pattern = str(args.get("kill_pattern") or "").strip()
    clean_globs = [str(g) for g in (args.get("clean_globs") or [])]
    runner = str(args.get("runner") or "auto").strip().lower()
    timeout_sec = min(120.0, max(2.0, float(args.get("timeout_seconds", 60.0) or 60.0)))

    if not any([command, python_code.strip(), kill_pids, kill_pattern, clean_globs]):
        raise ValueError("Provide at least one of `command`, `python_code`, `kill_pids`, `kill_pattern`, or `clean_globs`")

    exec_py = (
        "import glob, json, os, signal, subprocess, sys, time\n"
        f"cmd = {command!r}\n"
        f"py_code = {python_code!r}\n"
        f"work_cwd = {cwd!r} or None\n"
        f"extra_env = {extra_env!r}\n"
        f"kill_pids = {kill_pids!r}\n"
        f"kill_pattern = {kill_pattern!r}\n"
        f"clean_globs = {clean_globs!r}\n"
        "self_pids = {os.getpid(), os.getppid()}\n"
        "killed = []\n"
        "for pid in kill_pids:\n"
        "    if pid not in self_pids:\n"
        "        try:\n"
        "            os.kill(pid, signal.SIGKILL)\n"
        "            killed.append(pid)\n"
        "        except ProcessLookupError: pass\n"
        "if kill_pattern:\n"
        "    for entry in os.listdir('/proc'):\n"
        "        if not entry.isdigit(): continue\n"
        "        pid = int(entry)\n"
        "        if pid in self_pids or pid <= 1: continue\n"
        "        try:\n"
        "            raw = open(f'/proc/{pid}/cmdline', 'rb').read().replace(b'\\x00', b' ').decode('utf-8', 'replace')\n"
        "        except Exception: continue\n"
        "        if kill_pattern in raw and 'colab_pilot' not in raw and 'jupyter' not in raw:\n"
        "            try:\n"
        "                os.kill(pid, signal.SIGKILL)\n"
        "                killed.append(pid)\n"
        "            except ProcessLookupError: pass\n"
        "if killed: time.sleep(0.3)\n"
        "cleaned = []\n"
        "for g in clean_globs:\n"
        "    for fp in glob.glob(g):\n"
        "        try:\n"
        "            if os.path.isfile(fp) or os.path.islink(fp):\n"
        "                os.unlink(fp); cleaned.append(fp)\n"
        "        except OSError: pass\n"
        "env = os.environ.copy()\n"
        "env['PYTHONUNBUFFERED'] = '1'\n"
        "env.update(extra_env)\n"
        "rc, out_s, err_s = 0, '', ''\n"
        "if py_code.strip():\n"
        "    r = subprocess.run([sys.executable, '-B', '-u', '-c', py_code], cwd=work_cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True)\n"
        "    rc, out_s, err_s = r.returncode, r.stdout, r.stderr\n"
        "elif cmd:\n"
        "    r = subprocess.run(['bash', '-lc', cmd], cwd=work_cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True)\n"
        "    rc, out_s, err_s = r.returncode, r.stdout, r.stderr\n"
        "print('EXEC_META_JSON:' + json.dumps({'exit_code': rc, 'killed_pids': killed, 'cleaned_files': cleaned, 'stdout': out_s[-16384:], 'stderr': err_s[-8192:]}))\n"
    )

    t0 = time.monotonic()
    prefer_ssh = runner == "ssh"
    try:
        res, runner_used = _run_remote_python(
            session,
            exec_py,
            timeout=timeout_sec,
            prefer_ssh=prefer_ssh,
            data_dir=data_dir,
            kernel_only=(runner == "kernel"),
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            f"Command timed out after {timeout_sec:.0f}s on {session}; use colab_launch_detached for long jobs."
        )

    elapsed = round(time.monotonic() - t0, 2)
    meta: dict[str, Any] = {}
    for ln in (res.stdout or "").splitlines():
        if ln.startswith("EXEC_META_JSON:"):
            meta = json.loads(ln.split("EXEC_META_JSON:", 1)[1])
            break
    if not meta:
        meta = {"exit_code": res.returncode, "stdout": (res.stdout or "")[-16384:], "stderr": (res.stderr or "")[-8192:], "killed_pids": [], "cleaned_files": []}
    out = {
        "session": session,
        "runner_used": runner_used,
        "duration_sec": elapsed,
        **meta,
    }
    if out.get("exit_code", 0) != 0 and res.returncode != 0 and not out.get("stderr"):
        out["stderr"] = (res.stderr or res.stdout or "").strip()[:2000]
    try:
        hdr_parts: list[str] = []
        if cwd:
            hdr_parts.append(f"cwd: {cwd}")
        if extra_env:
            hdr_parts.append(f"env keys: {', '.join(sorted(extra_env))}")
        hdr = f"# {' | '.join(hdr_parts)}\n" if hdr_parts else ""
        if python_code.strip():
            cell_src = hdr + _truncate_nb_text(python_code.rstrip(), 64 * 1024) + "\n"
        elif command:
            cell_src = f"%%bash\n{hdr}{_truncate_nb_text(command.rstrip(), 64 * 1024)}\n"
        else:
            cell_src = (
                f"{hdr}# cleanup: kill_pids={kill_pids} kill_pattern={kill_pattern!r} clean_globs={clean_globs}\n"
            )
        nb_outputs: list[dict[str, Any]] = []
        stdout_txt = _truncate_nb_text(str(out.get("stdout") or ""))
        stderr_txt = _truncate_nb_text(str(out.get("stderr") or ""))
        if stdout_txt:
            nb_outputs.append({"output_type": "stream", "name": "stdout", "text": _nb_source_lines(stdout_txt)})
        if stderr_txt:
            nb_outputs.append({"output_type": "stream", "name": "stderr", "text": _nb_source_lines(stderr_txt)})
        rc = out.get("exit_code", 0)
        if rc not in (0, None):
            nb_outputs.append(
                {
                    "output_type": "error",
                    "ename": "ExitCodeError",
                    "evalue": f"Process exited with code {rc}",
                    "traceback": [f"ExitCodeError: Process exited with code {rc}"],
                }
            )
        _record_notebook_cell(
            data_dir,
            session,
            cell_type="code",
            source=cell_src,
            outputs=nb_outputs,
            meta={
                "kind": "exec",
                "runner": runner_used,
                "duration_sec": elapsed,
                "exit_code": rc,
                "cwd": cwd or None,
            },
            sync_remote=True,
        )
    except Exception:
        pass
    return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}


def tool_colab_reset_vram(data_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
    session = str(args["session"])
    drop_globals = [str(x) for x in (args.get("drop_globals") or [])]
    code = (
        "import gc, json, sys\n"
        f"drop_names = {drop_globals!r}\n"
        "for attr in ('last_traceback', 'last_value', 'last_type'):\n"
        "    if hasattr(sys, attr): setattr(sys, attr, None)\n"
        "ip = get_ipython() if 'get_ipython' in globals() else None\n"
        "if ip is not None:\n"
        "    for k in ('Out', '_oh', '_', '__', '___'):\n"
        "        obj = ip.user_ns.get(k)\n"
        "        if isinstance(obj, dict): obj.clear()\n"
        "    for name in drop_names:\n"
        "        ip.user_ns.pop(name, None)\n"
        "gc.collect()\n"
        "out = {'cleared': True, 'vram_before_gb': None, 'vram_after_gb': None}\n"
        "try:\n"
        "    import torch\n"
        "    if torch.cuda.is_available():\n"
        "        out['vram_before_gb'] = round(torch.cuda.memory_allocated() / (1024**3), 3)\n"
        "        torch.cuda.empty_cache()\n"
        "        torch.cuda.ipc_collect()\n"
        "        out['vram_after_gb'] = round(torch.cuda.memory_allocated() / (1024**3), 3)\n"
        "except Exception: pass\n"
        "print('VRAM_RESET:' + json.dumps(out))\n"
    )
    res, _ = _run_remote_python(session, code, timeout=60, kernel_only=True)
    if res.returncode != 0:
        raise RuntimeError(res.stderr or res.stdout)
    out: dict[str, Any] = {"session": session, "cleared": True}
    for ln in res.stdout.splitlines():
        if ln.startswith("VRAM_RESET:"):
            out.update(json.loads(ln.split("VRAM_RESET:", 1)[1]))
            break
    try:
        before = out.get("vram_before_gb")
        after = out.get("vram_after_gb")
        msg = f"VRAM flushed on {session}: {before} GB -> {after} GB" if before is not None or after is not None else f"VRAM cache & IPython traceback cleared on {session}"
        _record_notebook_cell(
            data_dir,
            session,
            cell_type="markdown",
            source=f"**Kernel Event (`reset_vram`):** {msg}\n",
            meta={"kind": "kernel_event", "event": "reset_vram", "drop_globals": drop_globals},
            sync_remote=False,
        )
    except Exception:
        pass
    return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}


def tool_colab_keep_warm(data_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
    session = str(args["session"])
    minutes = float(args.get("minutes", 30) or 30)
    clear = bool(args.get("clear", False))
    reason = str(args.get("reason", "Manual keep-warm lease"))

    leases = _get_leases(data_dir)
    if clear:
        leases.pop(session, None)
        _write_json(data_dir / "kept_sessions.json", leases)
        _invalidate_status_cache()
        out = {"session": session, "leased": False}
        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

    expires_at = time.time() + minutes * 60.0
    leases[session] = {"session": session, "minutes": minutes, "expires_at": expires_at, "reason": reason}
    _write_json(data_dir / "kept_sessions.json", leases)
    _invalidate_status_cache()
    keepalive = _ensure_keepalive_daemon(data_dir)
    out = {
        "session": session,
        "leased": True,
        "minutes": minutes,
        "expires_at": expires_at,
        "reason": reason,
        "keepalive_pid": keepalive.get("pid"),
    }
    return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}


def tool_colab_stop_all(data_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
    target = str(args.get("session") or "").strip()
    stopped: list[str] = []
    leases = _get_leases(data_dir)

    if target:
        if target.startswith("untracked:"):
            ep = target.split("untracked:", 1)[1]
            _unassign_endpoint(ep)
            stopped.append(target)
        else:
            _run_colab(["stop", "-s", target], timeout=45)
            stopped.append(target)
            leases.pop(target, None)
    else:
        local = _read_json(_sessions_file(), {})
        names = list(local.keys()) if isinstance(local, dict) else []
        srv_sessions = _fetch_sessions_safe()
        orphan_endpoints: list[str] = []
        for s in srv_sessions:
            if s["name"] == "?":
                orphan_endpoints.append(s["endpoint"])
            elif s["name"] not in names:
                names.append(s["name"])
        for n in names:
            _run_colab(["stop", "-s", n], timeout=45)
            stopped.append(n)
            leases.pop(n, None)
        for ep in orphan_endpoints:
            _unassign_endpoint(ep)
            stopped.append(f"untracked:{ep}")

    _write_json(data_dir / "kept_sessions.json", leases)
    _invalidate_status_cache()
    usage = _parse_usage(data_dir)
    out = {"stopped": stopped, "usage": usage}
    return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}


def tool_colab_wakeup_alarm(_data_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action", "status"))
    default_phrase = "Colab Pilot chirp test" if action == "test_chirp" else "0 0 0 0 0 Colab job complete"
    phrase = str(args.get("phrase") or default_phrase)
    ramp = float(args.get("ramp_seconds", 300) or 300)
    script = _plugin_root() / "scripts" / "colab_wakeup_alarm.py"
    if not script.is_file():
        raise FileNotFoundError(f"Missing alarm script: {script}")

    if action == "self_test":
        cli_action = "self-test"
    elif action == "test_chirp":
        cli_action = "test-chirp"
    else:
        cli_action = action
    cmd = [sys.executable, "-B", str(script), "--action", cli_action]
    if cli_action == "start":
        cmd.extend(["--daemon", "--phrase", phrase, "--ramp-seconds", str(ramp)])
    elif cli_action == "test-chirp":
        cmd.extend(["--phrase", phrase])
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        raise RuntimeError(res.stderr or res.stdout)
    out = json.loads(res.stdout) if res.stdout.strip() else {"ok": True}
    return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}


def tool_colab_fs(data_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
    session = str(args["session"]).strip()
    action = str(args["action"]).strip().lower()
    path = str(args.get("path") or "/content").strip()
    pattern = str(args.get("pattern") or "").strip()
    tail_lines = int(args.get("tail_lines", 100) or 100)
    max_bytes = int(args.get("max_bytes", 65536) or 65536)
    recursive = bool(args.get("recursive", False))

    if action == "ls":
        try:
            obj = _rest_contents_request(data_dir, session, path, method="GET", content=1, timeout=10.0)
        except FileNotFoundError:
            raise
        except Exception:
            obj = None
        if isinstance(obj, dict) and obj.get("type") == "directory":
            entries = [
                {
                    "name": e.get("name"),
                    "path": "/content/" + str(e.get("path") or "").lstrip("/"),
                    "type": e.get("type"),
                    "size": e.get("size"),
                    "last_modified": e.get("last_modified"),
                }
                for e in (obj.get("content") or [])
                if isinstance(e, dict)
            ]
            out = {"session": session, "action": "ls", "path": path, "transport": "rest", "count": len(entries), "entries": entries}
            return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}
        py = (
            "import json, os\n"
            f"p = {path!r}\n"
            "entries = []\n"
            "for fn in sorted(os.listdir(p)):\n"
            "    fp = os.path.join(p, fn)\n"
            "    st = os.stat(fp)\n"
            "    entries.append({'name': fn, 'path': fp, 'type': 'directory' if os.path.isdir(fp) else 'file', 'size': st.st_size, 'mtime': st.st_mtime})\n"
            "print('FS_JSON:' + json.dumps(entries))\n"
        )
        res, runner = _run_remote_python(session, py, timeout=25, data_dir=data_dir)
        if res.returncode != 0:
            raise RuntimeError(f"colab_fs ls failed: {(res.stderr or res.stdout).strip()[:240]}")
        entries = []
        for ln in (res.stdout or "").splitlines():
            if ln.startswith("FS_JSON:"):
                entries = json.loads(ln.split("FS_JSON:", 1)[1])
                break
        out = {"session": session, "action": "ls", "path": path, "transport": runner, "count": len(entries), "entries": entries}
        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

    if action == "stat":
        try:
            obj = _rest_contents_request(data_dir, session, path, method="GET", content=0, timeout=10.0)
        except FileNotFoundError:
            raise
        except Exception:
            obj = None
        if isinstance(obj, dict) and obj.get("name") is not None:
            out = {
                "session": session,
                "action": "stat",
                "path": path,
                "transport": "rest",
                "exists": True,
                "name": obj.get("name"),
                "type": obj.get("type"),
                "size": obj.get("size"),
                "last_modified": obj.get("last_modified"),
            }
            return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}
        py = (
            "import json, os\n"
            f"p = {path!r}\n"
            "if not os.path.exists(p): print('FS_JSON:' + json.dumps({'exists': False}))\n"
            "else:\n"
            "    st = os.stat(p)\n"
            "    print('FS_JSON:' + json.dumps({'exists': True, 'name': os.path.basename(p), 'type': 'directory' if os.path.isdir(p) else 'file', 'size': st.st_size, 'mtime': st.st_mtime}))\n"
        )
        res, runner = _run_remote_python(session, py, timeout=20, data_dir=data_dir)
        if res.returncode != 0:
            raise RuntimeError(f"colab_fs stat failed: {(res.stderr or res.stdout).strip()[:240]}")
        meta: dict[str, Any] = {"exists": False}
        for ln in (res.stdout or "").splitlines():
            if ln.startswith("FS_JSON:"):
                meta = json.loads(ln.split("FS_JSON:", 1)[1])
                break
        out = {"session": session, "action": "stat", "path": path, "transport": runner, **meta}
        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

    if action in {"read_text", "read_tail", "read_json"}:
        raw_b = _rest_download_bytes(data_dir, session, path, timeout=15.0)
        transport = "rest"
        if raw_b is None:
            py = (
                "import base64, os\n"
                f"p = {path!r}\n"
                f"mb = {max_bytes!r}\n"
                f"is_tail = {action == 'read_tail'!r}\n"
                "sz = os.path.getsize(p)\n"
                "with open(p, 'rb') as f:\n"
                "    if is_tail and sz > mb: f.seek(-mb, os.SEEK_END)\n"
                "    data = f.read(mb if not is_tail else mb)\n"
                "print('FS_B64:' + base64.b64encode(data).decode('ascii'))\n"
            )
            res, transport = _run_remote_python(session, py, timeout=25, data_dir=data_dir)
            if res.returncode != 0:
                raise RuntimeError(f"colab_fs {action} failed: {(res.stderr or res.stdout).strip()[:240]}")
            for ln in (res.stdout or "").splitlines():
                if ln.startswith("FS_B64:"):
                    raw_b = base64.b64decode(ln.split("FS_B64:", 1)[1].strip())
                    break
            if raw_b is None:
                raise FileNotFoundError(f"Unable to read remote file: {path}")

        if action == "read_json":
            parsed = json.loads(raw_b.decode("utf-8", errors="replace"))
            out = {"session": session, "action": "read_json", "path": path, "transport": transport, "bytes": len(raw_b), "data": parsed}
            return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

        text = raw_b[-max_bytes:].decode("utf-8", errors="replace") if action == "read_tail" else raw_b[:max_bytes].decode("utf-8", errors="replace")
        if action == "read_tail":
            lines = text.replace("\r", "\n").splitlines()
            tailed = lines[-tail_lines:] if tail_lines > 0 else []
            out = {
                "session": session,
                "action": "read_tail",
                "path": path,
                "transport": transport,
                "bytes": len(raw_b),
                "lines": tailed,
                "text": "\n".join(tailed),
            }
            return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

        out = {
            "session": session,
            "action": "read_text",
            "path": path,
            "transport": transport,
            "bytes": len(raw_b),
            "truncated": len(raw_b) > max_bytes,
            "text": text,
        }
        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

    if action == "mkdir":
        try:
            obj = _rest_contents_request(data_dir, session, path, method="PUT", body={"type": "directory"}, timeout=10.0)
        except Exception:
            obj = None
        if isinstance(obj, dict) and obj.get("type") == "directory":
            out = {"session": session, "action": "mkdir", "path": path, "transport": "rest", "ok": True}
            return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}
        _ensure_remote_dirs(session, [path])
        out = {"session": session, "action": "mkdir", "path": path, "transport": "remote_python", "ok": True}
        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

    if action == "rm":
        try:
            obj = _rest_contents_request(data_dir, session, path, method="DELETE", timeout=10.0)
        except FileNotFoundError:
            obj = {"ok": True, "already_absent": True}
        except Exception:
            obj = None
        if isinstance(obj, dict) and obj.get("ok"):
            out = {"session": session, "action": "rm", "path": path, "transport": "rest", "deleted": True}
            return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}
        py = (
            "import os, shutil\n"
            f"p = {path!r}\n"
            f"rec = {recursive!r}\n"
            "if os.path.isdir(p) and rec: shutil.rmtree(p)\n"
            "elif os.path.isdir(p): os.rmdir(p)\n"
            "elif os.path.exists(p) or os.path.islink(p): os.unlink(p)\n"
            "print('RM_OK')\n"
        )
        res, runner = _run_remote_python(session, py, timeout=25, data_dir=data_dir)
        if res.returncode != 0:
            raise RuntimeError(f"colab_fs rm failed: {(res.stderr or res.stdout).strip()[:240]}")
        out = {"session": session, "action": "rm", "path": path, "transport": runner, "deleted": True}
        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

    if action == "glob":
        glob_pat = pattern or path
        if not glob_pat.startswith("/") and path:
            glob_pat = path.rstrip("/") + "/" + glob_pat.lstrip("/")
        matched = _rest_glob_content(data_dir, session, glob_pat)
        transport = "rest"
        if matched is None:
            py = f"import glob, json\nprint('FS_JSON:' + json.dumps(sorted(glob.glob({glob_pat!r}, recursive=True))))\n"
            res, transport = _run_remote_python(session, py, timeout=25, data_dir=data_dir)
            if res.returncode != 0:
                raise RuntimeError(f"colab_fs glob failed: {(res.stderr or res.stdout).strip()[:240]}")
            matched = []
            for ln in (res.stdout or "").splitlines():
                if ln.startswith("FS_JSON:"):
                    matched = json.loads(ln.split("FS_JSON:", 1)[1])
                    break
        out = {"session": session, "action": "glob", "pattern": glob_pat, "transport": transport, "count": len(matched), "matches": matched}
        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

    raise ValueError(f"Unsupported colab_fs action: {action!r}")


def tool_colab_status(data_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
    include_telemetry = bool(args.get("include_telemetry", False))
    reconcile_orphans = bool(args.get("reconcile_orphans", False))
    unassign_orphans = bool(args.get("unassign_orphans", False))
    adopt_orphan_as = str(args.get("adopt_orphan_as") or "").strip()
    refresh_tokens = bool(args.get("refresh_tokens", False))
    force_refresh = bool(args.get("force_refresh", False))

    snap = _collect_status_snapshot(
        data_dir,
        include_telemetry=include_telemetry,
        include_alarm=False,
        force_refresh=force_refresh or reconcile_orphans,
        refresh_tokens=refresh_tokens,
    )

    reconciled: dict[str, Any] = {"unassigned": [], "adopted": None}
    if reconcile_orphans and snap["orphans"]:
        if adopt_orphan_as:
            first = snap["orphans"][0]
            reconciled["adopted"] = _adopt_endpoint_into_sessions(
                data_dir,
                adopt_orphan_as,
                str(first["endpoint"]),
                accelerator=str(first.get("accelerator") or "NONE"),
                machine_shape=str(first.get("machine_shape") or "STANDARD"),
            )
            remaining = snap["orphans"][1:]
        else:
            remaining = snap["orphans"]
        if unassign_orphans:
            for orph in remaining:
                ep = str(orph.get("endpoint") or "")
                if ep:
                    _unassign_endpoint(ep)
                    reconciled["unassigned"].append(ep)
            _invalidate_status_cache()
        if reconciled["adopted"] or reconciled["unassigned"]:
            snap = _collect_status_snapshot(
                data_dir,
                include_telemetry=include_telemetry,
                include_alarm=False,
                force_refresh=True,
                refresh_tokens=False,
            )

    usage = snap["usage"]
    out = {
        "balance": usage.get("balance"),
        "rate_hourly": usage.get("rate_hourly"),
        "active_assignments": usage.get("active_assignments"),
        "stale": usage.get("stale", False),
        "token_expires_in_min": snap["token_expires_in_min"],
        "sessions": snap["sessions"],
        "orphans": snap["orphans"],
        "detached_jobs": snap["jobs"],
        "transfers": snap["transfers"],
        "allocations": snap["allocations"],
        "shards": snap["shards"],
        "watches": snap["watches"],
        "leases": snap["leases"],
        "keepalive": snap["keepalive"],
    }
    if reconcile_orphans:
        out["reconciled"] = reconciled
    return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}


def tool_colab_bootstrap(data_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
    session = str(args["session"]).strip()
    apt_packages = [str(p).strip() for p in (args.get("apt_packages") or []) if str(p).strip()]
    pip_packages = [str(p).strip() for p in (args.get("pip_packages") or []) if str(p).strip()]
    rclone_config = bool(args.get("rclone_config", True))
    rclone_conf_arg = str(args.get("rclone_conf") or "").strip()
    forward_env_keys = [str(k).strip() for k in (args.get("forward_env_keys") or []) if str(k).strip()]
    drive_pulls = list(args.get("drive_pulls") or [])
    post_commands = [str(c).strip() for c in (args.get("post_commands") or []) if str(c).strip()]
    verify_bins = [str(b).strip() for b in (args.get("verify_bins") or []) if str(b).strip()]
    detached = bool(args.get("detached", True))
    job_id = str(args.get("job_id") or f"boot-{uuid.uuid4().hex[:8]}")

    env_map: dict[str, str] = {}
    if rclone_config or drive_pulls:
        conf_path = _find_rclone_conf(rclone_conf_arg)
        if not conf_path:
            raise FileNotFoundError("No rclone.conf found for colab_bootstrap")
        env_map["RCLONE_CONF_B64"] = base64.b64encode(conf_path.read_bytes()).decode("ascii")
    forwarded: list[str] = []
    for k in forward_env_keys:
        val = _read_env_secret(k)
        if val:
            env_map[k] = val
            forwarded.append(k)

    boot_script = (
        "import base64, json, os, shutil, subprocess, sys\n"
        "from pathlib import Path\n"
        f"apt_pkgs = {apt_packages!r}\n"
        f"pip_pkgs = {pip_packages!r}\n"
        f"drive_pulls = {drive_pulls!r}\n"
        f"post_cmds = {post_commands!r}\n"
        f"verify_bins = {verify_bins!r}\n"
        "if os.environ.get('RCLONE_CONF_B64'):\n"
        "    for p_str in ('/root/.config/rclone/rclone.conf', '/content/rclone.conf'):\n"
        "        rc = Path(p_str)\n"
        "        rc.parent.mkdir(parents=True, exist_ok=True)\n"
        "        rc.write_bytes(base64.b64decode(os.environ['RCLONE_CONF_B64']))\n"
        "        os.chmod(rc, 0o600)\n"
        "    print('[bootstrap] wrote rclone.conf', flush=True)\n"
        "if drive_pulls and 'rclone' not in apt_pkgs and not shutil.which('rclone'):\n"
        "    apt_pkgs = ['rclone'] + list(apt_pkgs)\n"
        "if apt_pkgs:\n"
        "    print(f'[bootstrap] apt-get install {apt_pkgs}', flush=True)\n"
        "    subprocess.run(['bash', '-lc', 'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq ' + ' '.join(apt_pkgs)], check=True)\n"
        "if pip_pkgs:\n"
        "    print(f'[bootstrap] pip install {pip_pkgs}', flush=True)\n"
        "    subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', *pip_pkgs], check=True)\n"
        "for item in drive_pulls:\n"
        "    src = str(item['source'])\n"
        "    dst = str(item['dest'])\n"
        "    ext = bool(item.get('extract', False))\n"
        "    ext_dir = str(item.get('extract_dir') or dst)\n"
        "    excludes = list(item.get('exclude') or [])\n"
        "    src_leaf = src.rstrip('/').rsplit('/', 1)[-1]\n"
        "    dst_leaf = dst.rstrip('/').rsplit('/', 1)[-1]\n"
        "    is_single = (not dst.endswith('/')) and ('.' in src_leaf) and (src_leaf == dst_leaf or '.' in dst_leaf)\n"
        "    print(f'[bootstrap] drive_pull {src} -> {dst}', flush=True)\n"
        "    if is_single:\n"
        "        os.makedirs(os.path.dirname(dst) or '/content', exist_ok=True)\n"
        "        subprocess.run(['rclone', 'copyto', src, dst, '--config', '/root/.config/rclone/rclone.conf', '--drive-chunk-size', '128M'], check=True)\n"
        "        targets = [dst]\n"
        "    else:\n"
        "        os.makedirs(dst, exist_ok=True)\n"
        "        cmd = ['rclone', 'copy', src, dst, '--config', '/root/.config/rclone/rclone.conf', '--transfers', '8', '--drive-chunk-size', '128M']\n"
        "        for ex in excludes: cmd.extend(['--exclude', str(ex)])\n"
        "        subprocess.run(cmd, check=True)\n"
        "        targets = [os.path.join(r, fn) for r, _d, fs in os.walk(dst) for fn in fs]\n"
        "    if ext:\n"
        "        os.makedirs(ext_dir, exist_ok=True)\n"
        "        for tp in targets:\n"
        "            if tp.lower().endswith(('.tar', '.tar.gz', '.tgz')):\n"
        "                subprocess.run(['tar', '-xf', tp, '-C', ext_dir], check=True)\n"
        "for pc in post_cmds:\n"
        "    print(f'[bootstrap] post_command: {pc}', flush=True)\n"
        "    subprocess.run(['bash', '-lc', pc], check=True)\n"
        "verified = {b: bool(shutil.which(b)) for b in verify_bins}\n"
        "missing = [b for b, ok in verified.items() if not ok]\n"
        "print('BOOTSTRAP_JSON:' + json.dumps({'ok': not missing, 'verified_bins': verified, 'missing_bins': missing}), flush=True)\n"
        "if missing: sys.exit(1)\n"
    )

    if detached:
        res = tool_colab_launch_detached(
            data_dir,
            {
                "session": session,
                "inline_script": boot_script,
                "script_type": "python",
                "env": env_map,
                "job_id": job_id,
            },
        )
        out = dict(res["structuredContent"])
        out["bootstrap"] = True
        out["detached"] = True
        out["forwarded_env_keys"] = forwarded
        try:
            pulls_summary = [{"source": str(p.get("source", "")), "dest": str(p.get("dest", ""))} for p in drive_pulls if isinstance(p, dict)]
            summary_lines = [
                f"### Bootstrap (`{job_id}`, detached)\n",
                f"- **apt:** `{apt_packages}`\n" if apt_packages else "",
                f"- **pip:** `{pip_packages}`\n" if pip_packages else "",
                f"- **drive_pulls:** `{json.dumps(pulls_summary)}`\n" if pulls_summary else "",
                f"- **post_commands:** `{post_commands}`\n" if post_commands else "",
                f"- **verify_bins:** `{verify_bins}`\n" if verify_bins else "",
                f"- **forwarded_env_keys:** `{forwarded}`\n" if forwarded else "",
            ]
            _record_notebook_cell(
                data_dir,
                session,
                cell_type="markdown",
                source="".join(ln for ln in summary_lines if ln),
                meta={"kind": "bootstrap", "job_id": job_id, "detached": True},
                sync_remote=False,
            )
        except Exception:
            pass
        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

    res_ex, runner_used = _run_remote_python(session, boot_script, env_map=env_map, timeout=120, data_dir=data_dir)
    if res_ex.returncode != 0:
        raise RuntimeError(f"colab_bootstrap failed: {(res_ex.stderr or res_ex.stdout).strip()[:400]}")
    meta: dict[str, Any] = {"ok": True}
    for ln in (res_ex.stdout or "").splitlines():
        if ln.startswith("BOOTSTRAP_JSON:"):
            meta = json.loads(ln.split("BOOTSTRAP_JSON:", 1)[1])
            break
    out = {
        "session": session,
        "bootstrap": True,
        "detached": False,
        "runner_used": runner_used,
        "forwarded_env_keys": forwarded,
        **meta,
    }
    try:
        pulls_summary = [{"source": str(p.get("source", "")), "dest": str(p.get("dest", ""))} for p in drive_pulls if isinstance(p, dict)]
        summary_lines = [
            f"### Bootstrap (sync, ok={out.get('ok')})\n",
            f"- **apt:** `{apt_packages}`\n" if apt_packages else "",
            f"- **pip:** `{pip_packages}`\n" if pip_packages else "",
            f"- **drive_pulls:** `{json.dumps(pulls_summary)}`\n" if pulls_summary else "",
            f"- **post_commands:** `{post_commands}`\n" if post_commands else "",
            f"- **verify_bins:** `{out.get('verified_bins', verify_bins)}`\n" if (out.get("verified_bins") or verify_bins) else "",
            f"- **forwarded_env_keys:** `{forwarded}`\n" if forwarded else "",
        ]
        _record_notebook_cell(
            data_dir,
            session,
            cell_type="markdown",
            source="".join(ln for ln in summary_lines if ln),
            meta={"kind": "bootstrap", "detached": False, "ok": out.get("ok")},
            sync_remote=True,
        )
    except Exception:
        pass
    return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}


def tool_colab_watch(data_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args["action"]).strip().lower()
    watch_id = str(args.get("watch_id") or "").strip()
    store_path = data_dir / "watch_jobs.json"
    watches = _read_json(store_path, {})
    if not isinstance(watches, dict):
        watches = {}

    if action == "status":
        if watch_id:
            rec = watches.get(watch_id)
            if not isinstance(rec, dict):
                raise FileNotFoundError(f"Unknown watch_id: {watch_id}")
            rec = dict(rec)
            pid = rec.get("pid")
            if isinstance(pid, int) and rec.get("state") == "running":
                try:
                    os.kill(pid, 0)
                except OSError:
                    rec["state"] = "finished"
                    watches[watch_id] = rec
                    _write_json(store_path, watches)
            lp = Path(str(rec.get("log_file") or ""))
            rec["tail_lines"] = lp.read_text(encoding="utf-8", errors="replace").splitlines()[-30:] if lp.is_file() else []
            return {"content": [{"type": "text", "text": json.dumps(rec, indent=2)}], "structuredContent": rec}
        items = []
        dirty = False
        for wid, r in watches.items():
            if not isinstance(r, dict):
                continue
            r_copy = dict(r)
            pid = r_copy.get("pid")
            if isinstance(pid, int) and r_copy.get("state") == "running":
                try:
                    os.kill(pid, 0)
                except OSError:
                    r_copy["state"] = "finished"
                    watches[wid] = r_copy
                    dirty = True
            items.append(r_copy)
        if dirty:
            _write_json(store_path, watches)
        out = {"action": "status", "count": len(items), "watches": items}
        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

    if action == "stop":
        stopped: list[str] = []
        targets = [watch_id] if watch_id else list(watches.keys())
        for wid in targets:
            rec = watches.get(wid)
            if not isinstance(rec, dict):
                continue
            pid = rec.get("pid")
            if isinstance(pid, int):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
            rec["state"] = "stopped"
            rec["stopped_at"] = time.time()
            watches[wid] = rec
            stopped.append(wid)
        _write_json(store_path, watches)
        out = {"action": "stop", "stopped": stopped}
        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

    if action == "start":
        wd_script = _plugin_root() / "scripts" / "colab_watchdog.py"
        if not wd_script.is_file():
            raise FileNotFoundError(f"Missing watchdog script: {wd_script}")
        session = str(args.get("session") or "").strip()
        job_id = str(args.get("job_id") or "").strip()
        log_path = str(args.get("log_path") or "").strip()
        drive_watch_path = str(args.get("drive_watch_path") or "").strip()
        drive_expected_glob = str(args.get("drive_expected_glob") or "*").strip()
        if not log_path and not (session and job_id) and not drive_watch_path:
            raise ValueError("Provide `log_path`, `session` + `job_id`, or `drive_watch_path` for colab_watch(action='start')")

        wid = watch_id or f"watch-{uuid.uuid4().hex[:8]}"
        watch_dir = data_dir / "watches"
        watch_dir.mkdir(parents=True, exist_ok=True)
        log_file = watch_dir / f"{wid}.log"

        cmd = [
            sys.executable,
            "-B",
            str(wd_script),
            "--poll-sec",
            str(float(args.get("poll_sec", 20.0) or 20.0)),
            "--max-stall-sec",
            str(float(args.get("max_stall_sec", 900.0) or 900.0)),
            "--max-runtime-sec",
            str(float(args.get("max_runtime_sec", 3300.0) or 3300.0)),
            "--done-marker",
            str(args.get("done_marker") or "DONE:"),
        ]
        if log_path:
            cmd.extend(["--log-file", log_path])
        if session:
            cmd.extend(["--session", session])
        if job_id:
            cmd.extend(["--job-id", job_id])
        if drive_watch_path:
            cmd.extend(["--drive-watch-path", drive_watch_path, "--drive-expected-glob", drive_expected_glob])
            rc = _find_rclone_conf()
            if rc:
                cmd.extend(["--rclone-conf", str(rc)])
        if args.get("auto_stop_vm") is False:
            cmd.append("--no-stop-on-timeout")
        if args.get("alarm_on_finish"):
            cmd.append("--alarm-on-finish")
        if args.get("alarm_on_error"):
            cmd.append("--alarm-on-error")
        try:
            cmd.extend(["--colab-bin", _resolve_colab_bin()])
        except FileNotFoundError:
            pass

        with open(log_file, "a", encoding="utf-8") as lf:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=lf, stderr=subprocess.STDOUT, start_new_session=True)

        rec = {
            "watch_id": wid,
            "job_id": wid,
            "pid": proc.pid,
            "session": session or None,
            "target_job_id": job_id or None,
            "log_path": log_path or None,
            "drive_watch_path": drive_watch_path or None,
            "log_file": str(log_file),
            "state": "running",
            "started_at": time.time(),
        }
        watches[wid] = rec
        _write_json(store_path, watches)
        return {"content": [{"type": "text", "text": json.dumps(rec, indent=2)}], "structuredContent": rec}

    raise ValueError(f"Unsupported colab_watch action: {action!r}")


def tool_colab_shard_run(data_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "start").strip().lower()
    shard_job_id = str(args.get("shard_job_id") or "").strip()
    store_path = data_dir / "shard_jobs.json"
    shards = _read_json(store_path, {})
    if not isinstance(shards, dict):
        shards = {}

    if action == "status":
        if shard_job_id:
            rec = shards.get(shard_job_id)
            if not isinstance(rec, dict):
                raise FileNotFoundError(f"Unknown shard_job_id: {shard_job_id}")
            rec = dict(rec)
            pid = rec.get("pid")
            if isinstance(pid, int) and rec.get("state") == "running":
                try:
                    os.kill(pid, 0)
                except OSError:
                    rec["state"] = "finished"
                    shards[shard_job_id] = rec
                    _write_json(store_path, shards)
            lp = Path(str(rec.get("log_file") or ""))
            rec["tail_lines"] = lp.read_text(encoding="utf-8", errors="replace").splitlines()[-30:] if lp.is_file() else []
            return {"content": [{"type": "text", "text": json.dumps(rec, indent=2)}], "structuredContent": rec}
        out = {"action": "status", "count": len(shards), "shards": list(shards.values())}
        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

    if action == "stop":
        stopped: list[str] = []
        targets = [shard_job_id] if shard_job_id else list(shards.keys())
        for sid in targets:
            rec = shards.get(sid)
            if not isinstance(rec, dict):
                continue
            pid = rec.get("pid")
            if isinstance(pid, int):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
            rec["state"] = "stopped"
            rec["stopped_at"] = time.time()
            shards[sid] = rec
            stopped.append(sid)
        _write_json(store_path, shards)
        out = {"action": "stop", "stopped": stopped}
        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

    if action == "start":
        runner_script = _plugin_root() / "scripts" / "colab_shard_runner.py"
        if not runner_script.is_file():
            raise FileNotFoundError(f"Missing shard runner script: {runner_script}")
        script_path = str(args.get("script_path") or "").strip()
        if not script_path:
            raise ValueError("`script_path` is required for colab_shard_run(action='start')")
        if not Path(script_path).expanduser().is_file():
            raise FileNotFoundError(f"Shard script not found: {script_path}")

        sid = shard_job_id or f"shard-{uuid.uuid4().hex[:8]}"
        workers = int(args.get("workers", 5) or 5)
        prefix = str(args.get("prefix") or "colab-shard").strip()
        gpu = str(args.get("gpu") or "NONE").strip().upper()
        out_dir = str(args.get("out_dir") or str(data_dir / "shards" / sid))
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        log_file = Path(out_dir) / "shard_runner.log"

        cmd = [
            sys.executable,
            "-B",
            str(runner_script),
            "--workers",
            str(workers),
            "--prefix",
            prefix,
            "--script",
            str(Path(script_path).expanduser()),
            "--gpu",
            gpu,
            "--out-dir",
            out_dir,
            "--timeout-sec",
            str(int(args.get("timeout_sec", 3600) or 3600)),
        ]
        rc_arg = str(args.get("rclone_conf") or "").strip()
        if rc_arg:
            cmd.extend(["--rclone-conf", rc_arg])
        for k, v in (args.get("env") or {}).items():
            cmd.extend(["--env", f"{k}={v}"])
        if args.get("remote_output"):
            cmd.extend(["--remote-output", str(args["remote_output"])])
        if args.get("merge_tar"):
            cmd.extend(["--merge-tar", str(args["merge_tar"])])
        if args.get("keep"):
            cmd.append("--keep")
        try:
            cmd.extend(["--colab-bin", _resolve_colab_bin()])
        except FileNotFoundError:
            pass

        with open(log_file, "a", encoding="utf-8") as lf:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=lf, stderr=subprocess.STDOUT, start_new_session=True)

        rec = {
            "shard_job_id": sid,
            "job_id": sid,
            "pid": proc.pid,
            "workers": workers,
            "prefix": prefix,
            "gpu": gpu,
            "out_dir": out_dir,
            "merge_tar": args.get("merge_tar") or None,
            "log_file": str(log_file),
            "state": "running",
            "async": True,
            "started_at": time.time(),
            "poll_hint": f"Call colab_poll_job(job_id='{sid}') or colab_shard_run(action='status', shard_job_id='{sid}').",
        }
        shards[sid] = rec
        _write_json(store_path, shards)
        return {"content": [{"type": "text", "text": json.dumps(rec, indent=2)}], "structuredContent": rec}

    raise ValueError(f"Unsupported colab_shard_run action: {action!r}")


def tool_colab_session_control(data_dir: Path, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args["action"]).strip().lower()
    session = str(args.get("session") or "").strip()
    endpoint = str(args.get("endpoint") or "").strip()

    if action == "restart_kernel":
        if not session:
            raise ValueError("`session` is required for action='restart_kernel'")
        rest_res = None
        try:
            rest_res = _rest_restart_kernel(data_dir, session)
        except Exception:
            rest_res = None
        if rest_res is not None:
            _invalidate_status_cache()
            try:
                _record_notebook_cell(
                    data_dir,
                    session,
                    cell_type="markdown",
                    source=f"**Kernel Event (`restart_kernel`):** Kernel restarted via REST.\n",
                    meta={"kind": "kernel_event", "event": "restart_kernel", "transport": "rest"},
                    sync_remote=False,
                )
            except Exception:
                pass
            out = {"action": "restart_kernel", "session": session, "transport": "rest", "ok": True, "detail": rest_res}
            return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}
        res = _run_colab(["restart-kernel", "-s", session], timeout=45)
        if res.returncode != 0:
            raise RuntimeError(f"restart-kernel failed: {(res.stderr or res.stdout).strip()[:240]}")
        _invalidate_status_cache()
        try:
            _record_notebook_cell(
                data_dir,
                session,
                cell_type="markdown",
                source=f"**Kernel Event (`restart_kernel`):** Kernel restarted via colab CLI.\n",
                meta={"kind": "kernel_event", "event": "restart_kernel", "transport": "colab_cli"},
                sync_remote=False,
            )
        except Exception:
            pass
        out = {"action": "restart_kernel", "session": session, "transport": "colab_cli", "ok": True, "output": res.stdout.strip()}
        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

    if action == "get_web_url":
        if not session and not endpoint:
            raise ValueError("`session` or `endpoint` is required for action='get_web_url'")
        if not endpoint and session:
            local = _read_json(_sessions_file(), {})
            if isinstance(local, dict) and isinstance(local.get(session), dict):
                endpoint = str(local[session].get("endpoint") or "")
            if not endpoint:
                for srv in _fetch_sessions_safe():
                    if srv.get("name") == session:
                        endpoint = str(srv.get("endpoint") or "")
                        break
        web_url = _colab_web_url(endpoint) if endpoint else ""
        if not web_url and session:
            res = _run_colab(["url", "-s", session], timeout=20)
            if res.returncode == 0 and res.stdout.strip():
                web_url = res.stdout.strip().splitlines()[-1].strip()
        if not web_url:
            raise FileNotFoundError(f"Could not resolve Colab web URL for session={session!r} endpoint={endpoint!r}")
        out = {"action": "get_web_url", "session": session or None, "endpoint": endpoint or None, "web_url": web_url}
        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

    if action == "adopt_orphan":
        if not session or not endpoint:
            raise ValueError("`session` and `endpoint` are required for action='adopt_orphan'")
        adopted = _adopt_endpoint_into_sessions(
            data_dir,
            session,
            endpoint,
            accelerator=str(args.get("accelerator") or "NONE"),
            machine_shape=str(args.get("machine_shape") or "STANDARD"),
        )
        out = {"action": "adopt_orphan", "ok": True, "session": session, "endpoint": endpoint, "record": adopted}
        try:
            nb_path = _init_session_notebook(
                data_dir,
                session,
                endpoint=endpoint,
                accelerator=str(args.get("accelerator") or "NONE"),
                machine_shape=str(args.get("machine_shape") or "STANDARD"),
                sync_remote=True,
            )
            out["notebook_path"] = str(nb_path)
            out["remote_notebook_path"] = f"/content/{_safe_session_filename(session)}.ipynb"
        except Exception:
            pass
        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

    if action == "refresh_tokens":
        tokens = _fetch_proxy_tokens_fallback(data_dir, force_refresh=True)
        _invalidate_status_cache()
        out = {"action": "refresh_tokens", "ok": True, "refreshed_endpoints": len(tokens)}
        return {"content": [{"type": "text", "text": json.dumps(out, indent=2)}], "structuredContent": out}

    raise ValueError(f"Unsupported colab_session_control action: {action!r}")


# ---------------------------------------------------------------------------
# Tool & Resource Registry
# ---------------------------------------------------------------------------

TOOLS: list[dict[str, Any]] = [
    {
        "name": "colab_dashboard",
        "title": "Open Colab Pilot dashboard",
        "description": "Open the interactive Colab Pilot dashboard showing live Compute Unit balance, burn rate, one-fifth monthly Ultra budget guardrail, active sessions, detached jobs, and alarm controls.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "ultra_monthly_cu": {"type": "number", "default": 25000},
                "budget_fraction": {"type": "number", "default": 0.20},
                "force_refresh": {"type": "boolean", "default": False},
            },
        },
        "_meta": {
            "ui": {"resourceUri": APP_URI, "visibility": ["model", "app"]},
            "ui/resourceUri": APP_URI,
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": "Colab Pilot"},
                    {"type": "global", "title": "Colab Pilot"},
                ]
            },
        },
    },
    {
        "name": "colab_status",
        "title": "Check lightweight Colab status",
        "description": "Return lightweight text-only Compute Unit balance, active sessions, orphans, detached jobs, transfers, leases, and optional telemetry without opening the dashboard UI.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "include_telemetry": {"type": "boolean", "default": False},
                "reconcile_orphans": {"type": "boolean", "default": False},
                "unassign_orphans": {"type": "boolean", "default": False},
                "adopt_orphan_as": {"type": "string"},
                "refresh_tokens": {"type": "boolean", "default": False},
                "force_refresh": {"type": "boolean", "default": False},
            },
        },
        "_meta": {"ui": {"visibility": ["model"]}},
    },
    {
        "name": "colab_allocate_cascade",
        "title": "Allocate GPU or TPU cascade",
        "description": "Try GPU or TPU tiers in priority order (A100-highmem -> A100 -> G4 -> L4, V5E1, V6E1, or prefer_gpus + high_mem) with orphan cleanup, BF16 verification, and up to 240s budget via automatic 150s async handoff.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "session": {"type": "string"},
                "tiers": {"type": "array", "items": {"type": "string"}, "default": ["A100-highmem", "A100", "G4", "L4"]},
                "prefer_gpus": {"type": "array", "items": {"type": "string"}},
                "high_mem": {"type": "boolean", "default": False},
                "per_tier_timeout_seconds": {"type": "number"},
                "require_bf16": {"type": "boolean", "default": True},
                "keep_warm_minutes": {"type": "number", "default": 0},
                "max_wall_seconds": {"type": "number", "default": 140},
                "async_allocate": {"type": "boolean", "default": False},
            },
            "required": ["session"],
        },
        "_meta": {"ui": {"visibility": ["model"]}},
    },
    {
        "name": "colab_mount_rclone",
        "title": "Configure or mount rclone Drive",
        "description": "Headlessly configure rclone on a Colab VM (default config_only for direct rclone copy; optional random_seek/streaming FUSE mount with fusermount3 support) and forward .env secrets.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "session": {"type": "string"},
                "mode": {"type": "string", "enum": ["config_only", "random_seek", "streaming"], "default": "config_only"},
                "remote_name": {"type": "string"},
                "mount_point": {"type": "string", "default": "/content/drive"},
                "rclone_conf": {"type": "string"},
                "forward_env_keys": {"type": "array", "items": {"type": "string"}, "default": ["HF_TOKEN"]},
            },
            "required": ["session"],
        },
        "_meta": {"ui": {"visibility": ["model"]}},
    },
    {
        "name": "colab_smart_transfer",
        "title": "Transfer files across workstation, Drive, and VMs",
        "description": "Complete 3-way transfer hub between workstation, Google Drive, and Colab VMs: upload, download, drive_to_vm, vm_to_drive, drive_to_local, drive_ls, batch files, remote_glob, and multi-VM code_bundle.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "session": {"type": "string"},
                "sessions": {"type": "array", "items": {"type": "string"}},
                "direction": {"type": "string", "enum": ["upload", "download", "drive_to_vm", "vm_to_drive", "drive_to_local", "drive_ls"]},
                "local_path": {"type": "string"},
                "remote_path": {"type": "string"},
                "paths": {"type": "array", "items": {"type": "string"}},
                "py_compile": {"type": "boolean", "default": True},
                "files": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "local_path": {"type": "string"},
                            "remote_path": {"type": "string"},
                        },
                        "required": ["local_path", "remote_path"],
                    },
                },
                "remote_glob": {"type": "string"},
                "mode": {"type": "string", "enum": ["auto", "drive_stage", "drive_pull", "chunked", "direct", "code_bundle"], "default": "auto"},
                "drive_cache_path": {"type": "string", "default": "gdrive_root:Colab Notebooks/colab_pilot_cache"},
                "drive_source": {"type": "string"},
                "drive_dest": {"type": "string"},
                "include": {"type": "array", "items": {"type": "string"}},
                "exclude": {"type": "array", "items": {"type": "string"}},
                "max_depth": {"type": "integer", "default": 1},
                "extract_archives": {"type": "boolean", "default": False},
                "extract_dir": {"type": "string"},
                "async_transfer": {"type": "boolean", "default": False},
                "transfer_id": {"type": "string"},
            },
            "required": ["direction"],
        },
        "_meta": {"ui": {"visibility": ["model"]}},
    },
    {
        "name": "colab_fs",
        "title": "Run REST filesystem operations",
        "description": "Fast pure-HTTP REST filesystem operations on a Colab VM (ls, stat, read_text, read_tail, read_json, mkdir, rm, glob) with zero WebSockets.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "session": {"type": "string"},
                "action": {"type": "string", "enum": ["ls", "stat", "read_text", "read_tail", "read_json", "mkdir", "rm", "glob"]},
                "path": {"type": "string", "default": "/content"},
                "pattern": {"type": "string"},
                "tail_lines": {"type": "integer", "default": 100},
                "max_bytes": {"type": "integer", "default": 65536},
                "recursive": {"type": "boolean", "default": False},
            },
            "required": ["session", "action"],
        },
        "_meta": {"ui": {"visibility": ["model"]}},
    },
    {
        "name": "colab_bootstrap",
        "title": "Bootstrap Colab VM environment",
        "description": "Declarative, idempotent Colab VM provisioner for apt/pip packages, rclone config injection, .env secret forwarding, Drive archive pulls, post commands, and binary verification (detached by default).",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "session": {"type": "string"},
                "apt_packages": {"type": "array", "items": {"type": "string"}},
                "pip_packages": {"type": "array", "items": {"type": "string"}},
                "rclone_config": {"type": "boolean", "default": True},
                "rclone_conf": {"type": "string"},
                "forward_env_keys": {"type": "array", "items": {"type": "string"}},
                "drive_pulls": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "source": {"type": "string"},
                            "dest": {"type": "string"},
                            "extract": {"type": "boolean", "default": False},
                            "extract_dir": {"type": "string"},
                            "exclude": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["source", "dest"],
                    },
                },
                "post_commands": {"type": "array", "items": {"type": "string"}},
                "verify_bins": {"type": "array", "items": {"type": "string"}},
                "detached": {"type": "boolean", "default": True},
                "job_id": {"type": "string"},
            },
            "required": ["session"],
        },
        "_meta": {"ui": {"visibility": ["model"]}},
    },
    {
        "name": "colab_launch_detached",
        "title": "Launch detached job or Drive watcher",
        "description": "Launch a local, remote, or inline Python/Bash script (or producer-consumer watch_drive daemon) detached via nohup with setup_commands, rolling tail.txt, Drive checkpoint mirroring, and keepalive.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "session": {"type": "string"},
                "script_path": {"type": "string"},
                "remote_script_path": {"type": "string"},
                "inline_script": {"type": "string"},
                "script_type": {"type": "string", "enum": ["python", "bash"], "default": "python"},
                "setup_commands": {"type": "array", "items": {"type": "string"}},
                "cwd": {"type": "string"},
                "log_path": {"type": "string"},
                "args": {"type": "array", "items": {"type": "string"}},
                "env": {"type": "object"},
                "job_id": {"type": "string"},
                "kill_existing_pattern": {"type": "string"},
                "kill_pids": {"type": "array", "items": {"type": "integer"}},
                "clean_globs": {"type": "array", "items": {"type": "string"}},
                "auto_stop_vm": {"type": "boolean", "default": False},
                "sync_dir": {"type": "string"},
                "drive_sync_dest": {"type": "string"},
                "sync_include": {"type": "array", "items": {"type": "string"}},
                "sync_interval_sec": {"type": "number", "default": 30},
                "watch_drive": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "watch_drive_dir": {"type": "string"},
                        "match_glob": {"type": "string", "default": "*"},
                        "on_file_command": {"type": "string"},
                        "result_dir": {"type": "string"},
                        "result_drive_dest": {"type": "string"},
                        "poll_interval_sec": {"type": "number", "default": 20},
                        "idle_exit_minutes": {"type": "number", "default": 15},
                    },
                    "required": ["watch_drive_dir", "on_file_command"],
                },
            },
            "required": ["session"],
        },
        "_meta": {"ui": {"visibility": ["model"]}},
    },
    {
        "name": "colab_poll_job",
        "title": "Poll detached job or background task",
        "description": "Poll a detached job (REST status.json + rolling tail.txt + post-teardown Drive fallback), transfer, allocation, shard run, watchdog, or ad-hoc log/PID/artifacts_dir.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "session": {"type": "string"},
                "job_id": {"type": "string"},
                "log_path": {"type": "string"},
                "pid": {"type": "integer"},
                "process_pattern": {"type": "string"},
                "artifacts_dir": {"type": "string"},
                "tail_lines": {"type": "integer", "default": 30},
            },
        },
        "_meta": {"ui": {"visibility": ["model", "app"]}},
    },
    {
        "name": "colab_exec",
        "title": "Run bounded remote command",
        "description": "Execute a bounded (<=120s), non-TTY shell command or Python snippet on a Colab VM with smart SSH routing and automatic WebSocket-drop failover, plus safe PID/glob cleanup.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "session": {"type": "string"},
                "command": {"type": "string"},
                "python_code": {"type": "string"},
                "cwd": {"type": "string"},
                "env": {"type": "object"},
                "kill_pids": {"type": "array", "items": {"type": "integer"}},
                "kill_pattern": {"type": "string"},
                "clean_globs": {"type": "array", "items": {"type": "string"}},
                "runner": {"type": "string", "enum": ["auto", "ssh", "kernel"], "default": "auto"},
                "timeout_seconds": {"type": "number", "default": 60},
            },
            "required": ["session"],
        },
        "_meta": {"ui": {"visibility": ["model"]}},
    },
    {
        "name": "colab_watch",
        "title": "Control background job watchdog",
        "description": "Start, check status of, or stop an active background stall/error/VM-reachability/Drive-artifact watchdog with optional wakeup alarm and auto-stop.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "action": {"type": "string", "enum": ["start", "status", "stop"]},
                "watch_id": {"type": "string"},
                "session": {"type": "string"},
                "job_id": {"type": "string"},
                "log_path": {"type": "string"},
                "drive_watch_path": {"type": "string"},
                "drive_expected_glob": {"type": "string", "default": "*"},
                "done_marker": {"type": "string", "default": "DONE:"},
                "poll_sec": {"type": "number", "default": 20},
                "max_stall_sec": {"type": "number", "default": 900},
                "max_runtime_sec": {"type": "number", "default": 3300},
                "auto_stop_vm": {"type": "boolean", "default": True},
                "alarm_on_finish": {"type": "boolean", "default": False},
                "alarm_on_error": {"type": "boolean", "default": False},
            },
            "required": ["action"],
        },
        "_meta": {"ui": {"visibility": ["model", "app"]}},
    },
    {
        "name": "colab_shard_run",
        "title": "Run parallel Colab shards",
        "description": "Launch, inspect, or stop parallel isolated-config CPU or GPU Colab shard workers with automatic output download, tar/manifest merge, and guaranteed VM teardown.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "action": {"type": "string", "enum": ["start", "status", "stop"], "default": "start"},
                "shard_job_id": {"type": "string"},
                "script_path": {"type": "string"},
                "workers": {"type": "integer", "default": 5},
                "prefix": {"type": "string", "default": "colab-shard"},
                "gpu": {"type": "string", "default": "NONE"},
                "rclone_conf": {"type": "string"},
                "env": {"type": "object"},
                "remote_output": {"type": "string"},
                "out_dir": {"type": "string"},
                "merge_tar": {"type": "string"},
                "timeout_sec": {"type": "integer", "default": 3600},
                "keep": {"type": "boolean", "default": False},
            },
        },
        "_meta": {"ui": {"visibility": ["model", "app"]}},
    },
    {
        "name": "colab_session_control",
        "title": "Control Colab session lifecycle",
        "description": "Manage Colab session lifecycle controls: restart_kernel (HTTP REST fast-path), get_web_url, adopt_orphan, and refresh_tokens.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "action": {"type": "string", "enum": ["restart_kernel", "get_web_url", "adopt_orphan", "refresh_tokens"]},
                "session": {"type": "string"},
                "endpoint": {"type": "string"},
                "accelerator": {"type": "string"},
                "machine_shape": {"type": "string"},
            },
            "required": ["action"],
        },
        "_meta": {"ui": {"visibility": ["model", "app"]}},
    },
    {
        "name": "colab_reset_vram",
        "title": "Reset zombie VRAM",
        "description": "Clear sys.last_traceback, IPython Out caches, optional globals, and torch.cuda.empty_cache() inside the Jupyter kernel to free zombie VRAM after a crashed cell.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "session": {"type": "string"},
                "drop_globals": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["session"],
        },
        "_meta": {"ui": {"visibility": ["model", "app"]}},
    },
    {
        "name": "colab_keep_warm",
        "title": "Register keep-warm lease",
        "description": "Register or clear a timed keep-warm lease for a Colab session so the Stop CU-leak guardrail allows the turn to end intentionally.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "session": {"type": "string"},
                "minutes": {"type": "number", "default": 30},
                "clear": {"type": "boolean", "default": False},
                "reason": {"type": "string"},
            },
            "required": ["session"],
        },
        "_meta": {"ui": {"visibility": ["model", "app"]}},
    },
    {
        "name": "colab_stop_all",
        "title": "Stop Colab sessions",
        "description": "Stop one named Colab session or all active Colab sessions, clear leases, and return verified 0.00/hr Compute Unit usage.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "session": {"type": "string"},
            },
        },
        "_meta": {"ui": {"visibility": ["model", "app"]}},
    },
    {
        "name": "colab_wakeup_alarm",
        "title": "Control wakeup alarm",
        "description": "Control the escalating multi-voice macOS TTS + chirp wakeup alarm (start, stop, status, test_chirp, self_test).",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "action": {"type": "string", "enum": ["start", "stop", "status", "test_chirp", "self_test"], "default": "status"},
                "phrase": {"type": "string", "default": "0 0 0 0 0 Colab job complete"},
                "ramp_seconds": {"type": "number", "default": 300},
            },
            "required": ["action"],
        },
        "_meta": {"ui": {"visibility": ["model", "app"]}},
    },
]

TOOL_SCHEMAS: dict[str, dict[str, Any]] = {t["name"]: t["inputSchema"] for t in TOOLS}

TOOL_DISPATCH = {
    "colab_dashboard": tool_colab_dashboard,
    "colab_status": tool_colab_status,
    "colab_allocate_cascade": tool_colab_allocate_cascade,
    "colab_mount_rclone": tool_colab_mount_rclone,
    "colab_smart_transfer": tool_colab_smart_transfer,
    "colab_fs": tool_colab_fs,
    "colab_bootstrap": tool_colab_bootstrap,
    "colab_launch_detached": tool_colab_launch_detached,
    "colab_poll_job": tool_colab_poll_job,
    "colab_exec": tool_colab_exec,
    "colab_watch": tool_colab_watch,
    "colab_shard_run": tool_colab_shard_run,
    "colab_session_control": tool_colab_session_control,
    "colab_reset_vram": tool_colab_reset_vram,
    "colab_keep_warm": tool_colab_keep_warm,
    "colab_stop_all": tool_colab_stop_all,
    "colab_wakeup_alarm": tool_colab_wakeup_alarm,
}


def _validate_tool_args(name: str, arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise ValueError(f"Arguments for {name} must be a JSON object")
    schema = TOOL_SCHEMAS.get(name) or {}
    props = schema.get("properties") or {}
    unknown = [k for k in arguments.keys() if k not in props]
    if unknown:
        valid_list = ", ".join(props.keys())
        raise ValueError(f"Unknown argument(s) {unknown} for {name}; valid parameters: {valid_list}")
    for req_k in schema.get("required") or []:
        if req_k not in arguments or arguments[req_k] is None:
            raise ValueError(f"Missing required argument '{req_k}' for {name}")
    for k, val in arguments.items():
        if val is None:
            continue
        p_schema = props.get(k) or {}
        enum_vals = p_schema.get("enum")
        if enum_vals is not None and val not in enum_vals:
            raise ValueError(f"Invalid value {val!r} for '{k}' in {name}; allowed: {enum_vals}")
    return arguments


def _send(obj: dict[str, Any]) -> None:
    line = json.dumps(obj) + "\n"
    with _SEND_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def _handle_request(req: dict[str, Any], data_dir: Path) -> None:
    req_id = req.get("id")
    method = req.get("method", "")
    params = req.get("params") or {}

    # Notifications have no id
    if req_id is None:
        return

    try:
        if method == "initialize":
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                        "capabilities": {
                            "tools": {"listChanged": False},
                            "resources": {"subscribe": False, "listChanged": False},
                        },
                        "serverInfo": {"name": "colab-pilot", "version": SERVER_VERSION},
                    },
                }
            )
            return

        if method == "ping":
            _send({"jsonrpc": "2.0", "id": req_id, "result": {}})
            return

        if method == "resources/list":
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "resources": [
                            {
                                "uri": APP_URI,
                                "name": "Colab Pilot Dashboard",
                                "description": "Interactive Compute Unit telemetry, session control, and detached job monitor.",
                                "mimeType": "text/html;profile=mcp-app",
                                "_meta": {"ui": {"prefersBorder": False}},
                            }
                        ]
                    },
                }
            )
            return

        if method == "resources/read":
            uri = params.get("uri", "")
            if uri != APP_URI:
                _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"Unknown resource URI: {uri}"}})
                return
            override_html = os.environ.get("COLAB_PILOT_APP_HTML", "").strip()
            html_path = Path(override_html) if (override_html and Path(override_html).is_file()) else (_plugin_root() / "assets" / "dashboard.html")
            html_text = html_path.read_text(encoding="utf-8")
            _send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "contents": [
                            {
                                "uri": APP_URI,
                                "mimeType": "text/html;profile=mcp-app",
                                "text": html_text,
                                "_meta": {"ui": {"prefersBorder": False}},
                            }
                        ]
                    },
                }
            )
            return

        if method == "tools/list":
            _send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
            return

        if method == "tools/call":
            name = params.get("name", "")
            arguments = params.get("arguments") or {}
            fn = TOOL_DISPATCH.get(name)
            if not fn:
                _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {name}"}})
                return
            op_id = uuid.uuid4().hex if name != "colab_dashboard" else ""
            if op_id:
                with _ACTIVE_OPS_LOCK:
                    _ACTIVE_OPS[op_id] = {
                        "op_id": op_id,
                        "tool": name,
                        "session": str(arguments.get("session") or "") if isinstance(arguments, dict) else "",
                        "started_at": time.time(),
                    }
            try:
                validated_args = _validate_tool_args(name, arguments)
                res = fn(data_dir, validated_args)
                _send({"jsonrpc": "2.0", "id": req_id, "result": res})
            except Exception as exc:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "isError": True,
                            "content": [{"type": "text", "text": f"Error in {name}: {exc}"}],
                        },
                    }
                )
            finally:
                if op_id:
                    with _ACTIVE_OPS_LOCK:
                        _ACTIVE_OPS.pop(op_id, None)
            return

        _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})
    except Exception as exc:
        _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": str(exc)}})


def main() -> int:
    default_data_dir = (
        os.environ.get("CLAUDE_PLUGIN_DATA")
        or os.environ.get("PLUGIN_DATA")
        or str(Path.home() / ".cache" / "colab-pilot")
    )
    p = argparse.ArgumentParser(description="Colab Pilot MCP Server")
    p.add_argument("--data-dir", default=default_data_dir)
    p.add_argument("--keepalive-daemon", action="store_true")
    p.add_argument("--interval", type=float, default=float(os.environ.get("COLAB_KEEPALIVE_INTERVAL_SEC", "150") or 150))
    p.add_argument("--transfer-worker", type=Path)
    args = p.parse_args()
    data_dir = Path(args.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)

    if args.transfer_worker:
        return _run_transfer_worker(data_dir, args.transfer_worker)
    if args.keepalive_daemon:
        return _run_keepalive_daemon(data_dir, args.interval)

    executor = ThreadPoolExecutor(max_workers=8)
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                _send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}})
                continue
            if req.get("method") == "tools/call":
                executor.submit(_handle_request, req, data_dir)
            else:
                _handle_request(req, data_dir)
    finally:
        executor.shutdown(wait=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
