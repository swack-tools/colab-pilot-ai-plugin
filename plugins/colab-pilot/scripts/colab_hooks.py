#!/usr/bin/env python3
"""Lifecycle hooks for Colab Pilot.

Handles:
  - session-start: Injects compact Colab session/CU status only for Colab-relevant
                   prompts or workspaces owning an active session.
  - pre-tool-use:  Tracks per-conversation/workspace Colab session ownership on MCP
                   and CLI tool calls, and blocks TTY-hanging `colab` commands, raw
                   `colab` / Colab-scoped `rclone` CLI calls, invalid `--gpu` tiers,
                   and >30 MiB `colab upload`.
  - stop:          Prevents ending a turn when unleased live Colab VMs owned by
                   THIS conversation remain running with no detached job or lease.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Iterable

VALID_GPU_TIERS = {"T4", "L4", "G4", "A100", "H100", "V5E1", "V6E1"}
VALID_CLIENTS = {"antigravity", "claude", "codex", "claude-codex"}
TTY_SUBCOMMANDS = {"drivemount", "auth", "pay"}
MAX_DIRECT_UPLOAD_BYTES = 30 * 1024 * 1024
RCLONE_INTERCEPT_SUBCMDS = {"copy", "copyto", "sync", "ls", "lsf", "lsl", "lsjson", "mkdir"}
RCLONE_ALWAYS_ALLOW_SUBCMDS = {"config", "version", "listremotes", "about", "help"}
OWNERSHIP_TTL_SEC = 86400.0
TRANSCRIPT_TAIL_BYTES = 2 * 1024 * 1024
MUTATING_COLAB_TOOLS = {
    "colab_allocate_cascade",
    "colab_launch_detached",
    "colab_bootstrap",
    "colab_mount_rclone",
    "colab_exec",
    "colab_shard_run",
    "colab_smart_transfer",
    "colab_session_control",
}

RAW_COLAB_MCP_HINTS: dict[str, str] = {
    "usage": "Use MCP tool `colab_status()` (fast JSON) or `colab_dashboard()` (interactive UI).",
    "sessions": "Use MCP tool `colab_status()` (or `colab_status(reconcile_orphans=True)`).",
    "status": "Use MCP tool `colab_status()`.",
    "new": "Use MCP tool `colab_allocate_cascade(session=..., tiers=[...], high_mem=...)`.",
    "run": "Use MCP tool `colab_allocate_cascade(...)` + `colab_launch_detached(...)`.",
    "stop": "Use MCP tool `colab_stop_all(session=...)`.",
    "exec": "Use MCP tool `colab_exec(session=..., command=... | python_code=...)` or `colab_launch_detached(...)`.",
    "ssh": "Use MCP tool `colab_exec(session=..., command=..., runner='ssh')`.",
    "upload": "Use MCP tool `colab_smart_transfer(direction='upload', session=..., local_path=..., remote_path=...)`.",
    "download": "Use MCP tool `colab_smart_transfer(direction='download', session=..., remote_path=..., local_path=...)` or `colab_fs(action='read_text'|'read_tail'|'read_json')`.",
    "ls": "Use MCP tool `colab_fs(session=..., action='ls', path=...)`.",
    "rm": "Use MCP tool `colab_fs(session=..., action='rm', path=...)`.",
    "restart-kernel": "Use MCP tool `colab_session_control(action='restart_kernel', session=...)`.",
    "url": "Use MCP tool `colab_session_control(action='get_web_url', session=...)`.",
    "install": "Use MCP tool `colab_bootstrap(session=..., pip_packages=[...], apt_packages=[...])`.",
}


def _data_dir() -> Path:
    raw = (os.environ.get("CLAUDE_PLUGIN_DATA") or os.environ.get("PLUGIN_DATA") or "").strip()
    if raw:
        return Path(raw)
    return Path.home() / ".cache" / "colab-pilot"


def _sessions_file() -> Path:
    return Path.home() / ".config" / "colab-cli" / "sessions.json"


def _resolve_colab_bin() -> str | None:
    for cand in (
        os.environ.get("COLAB_BIN", ""),
        "/Users/allen/.local/bin/colab",
        shutil.which("colab") or "",
    ):
        if cand and os.path.exists(cand):
            return cand
    return None


def _read_json(path: Path, default: object) -> object:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json_atomic(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(obj, indent=2) + "\n"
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


def _extract_conv_id(payload: dict) -> str:
    for key in ("conversationId", "conversation_id", "session_id", "sessionId", "thread_id"):
        val = payload.get(key)
        if val is not None:
            s = str(val).strip()
            if s:
                return s
    return ""


def _extract_workspaces(payload: dict) -> list[str]:
    candidates: list[str] = []
    wp = payload.get("workspacePaths")
    if isinstance(wp, list):
        for item in wp:
            if isinstance(item, str) and item.strip():
                candidates.append(item.strip())
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        candidates.append(cwd.strip())
    seen: set[str] = set()
    out: list[str] = []
    for cand in candidates:
        norm = os.path.realpath(os.path.expanduser(cand))
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _extract_transcript_path(payload: dict) -> Path | None:
    raw = str(payload.get("transcriptPath") or payload.get("transcript_path") or "").strip()
    if not raw:
        return None
    p = Path(os.path.expanduser(raw))
    return p if p.is_file() else None


def _unquote_json_str(val: object) -> str:
    if isinstance(val, str):
        cur = val.strip()
        for _ in range(2):
            if len(cur) >= 2 and cur[0] == '"' and cur[-1] == '"':
                try:
                    decoded = json.loads(cur)
                except Exception:
                    break
                if isinstance(decoded, str):
                    cur = decoded.strip()
                    continue
            break
        return cur
    return "" if val is None else str(val).strip()


def _parse_json_obj(val: object) -> dict:
    if isinstance(val, dict):
        return val
    if isinstance(val, str):
        cur: object = val.strip()
        for _ in range(2):
            if isinstance(cur, str) and cur:
                try:
                    cur = json.loads(cur)
                except Exception:
                    return {}
            if isinstance(cur, dict):
                return cur
    return {}


def _prune_ownership(raw: object, now: float) -> dict[str, dict[str, dict]]:
    cutoff = now - OWNERSHIP_TTL_SEC
    cleaned: dict[str, dict[str, dict]] = {"conversations": {}, "workspaces": {}}
    if not isinstance(raw, dict):
        return cleaned
    for bucket in ("conversations", "workspaces"):
        src = raw.get(bucket)
        if not isinstance(src, dict):
            continue
        dst: dict[str, dict] = {}
        for key, entry in src.items():
            if not isinstance(entry, dict) or not str(key).strip():
                continue
            sess_out = {
                str(s): float(ts)
                for s, ts in (entry.get("sessions") or {}).items()
                if str(s).strip() and isinstance(ts, (int, float)) and float(ts) >= cutoff
            } if isinstance(entry.get("sessions"), dict) else {}
            pfx_out = {
                str(p): float(ts)
                for p, ts in (entry.get("prefixes") or {}).items()
                if str(p).strip() and isinstance(ts, (int, float)) and float(ts) >= cutoff
            } if isinstance(entry.get("prefixes"), dict) else {}
            if sess_out or pfx_out:
                dst[str(key)] = {"sessions": sess_out, "prefixes": pfx_out, "updated_at": float(entry.get("updated_at") or now)}
        cleaned[bucket] = dst
    return cleaned


def _apply_ownership_event(
    conv_entry: dict,
    ws_entries: list[dict],
    tool_name: str,
    tool_args: dict,
    ts: float,
    all_ws_entries: list[dict] | None = None,
) -> bool:
    if not tool_name or not isinstance(tool_args, dict):
        return False

    sessions_map = conv_entry.setdefault("sessions", {})
    prefixes_map = conv_entry.setdefault("prefixes", {})

    if tool_name == "colab_stop_all":
        target = str(tool_args.get("session") or "").strip()
        if target:
            sessions_map.pop(target, None)
            for we in (all_ws_entries if all_ws_entries is not None else ws_entries):
                if isinstance(we.get("sessions"), dict):
                    we["sessions"].pop(target, None)
        else:
            sessions_map.clear()
            prefixes_map.clear()
        conv_entry["updated_at"] = ts
        return True

    if tool_name not in MUTATING_COLAB_TOOLS:
        return False

    if tool_name == "colab_shard_run":
        action = str(tool_args.get("action") or "start").strip().lower()
        prefix = str(tool_args.get("prefix") or "colab-shard").strip()
        if action == "stop":
            explicit_prefix = str(tool_args.get("prefix") or "").strip()
            if explicit_prefix:
                prefixes_map.pop(explicit_prefix, None)
                for we in (all_ws_entries if all_ws_entries is not None else ws_entries):
                    if isinstance(we.get("prefixes"), dict):
                        we["prefixes"].pop(explicit_prefix, None)
            else:
                prefixes_map.clear()
            conv_entry["updated_at"] = ts
            return True
        if prefix:
            prefixes_map[prefix] = ts
            for we in ws_entries:
                we.setdefault("prefixes", {})[prefix] = ts
                we["updated_at"] = ts
            conv_entry["updated_at"] = ts
            return True
        return False

    if tool_name == "colab_session_control":
        if str(tool_args.get("action") or "").strip().lower() != "adopt_orphan":
            return False

    if tool_name == "colab_smart_transfer":
        has_sess = bool(str(tool_args.get("session") or "").strip())
        sess_list = tool_args.get("sessions")
        has_list = isinstance(sess_list, list) and any(isinstance(x, str) and x.strip() for x in sess_list)
        if not has_sess and not has_list:
            return False

    names: list[str] = []
    single = str(tool_args.get("session") or "").strip()
    if single:
        names.append(single)
    multi = tool_args.get("sessions")
    if isinstance(multi, list):
        for item in multi:
            if isinstance(item, str) and item.strip() and item.strip() not in names:
                names.append(item.strip())

    if not names:
        return False

    for name in names:
        sessions_map[name] = ts
        for we in ws_entries:
            we.setdefault("sessions", {})[name] = ts
            we["updated_at"] = ts
    conv_entry["updated_at"] = ts
    return True


def _load_ownership(now: float | None = None) -> dict[str, dict[str, dict]]:
    ts = time.time() if now is None else now
    path = _data_dir() / "conversation_sessions.json"
    return _prune_ownership(_read_json(path, {}), ts)


def _record_colab_tool_ownership(conv_id: str, workspaces: list[str], tool_name: str, tool_args: dict) -> None:
    if not conv_id and not workspaces:
        return
    now = time.time()
    path = _data_dir() / "conversation_sessions.json"
    data = _prune_ownership(_read_json(path, {}), now)
    convs = data["conversations"]
    ws_map = data["workspaces"]

    conv_entry = convs.setdefault(conv_id, {"sessions": {}, "prefixes": {}, "updated_at": now}) if conv_id else {}
    ws_entries = [ws_map.setdefault(ws, {"sessions": {}, "prefixes": {}, "updated_at": now}) for ws in workspaces]
    all_ws_entries = list(ws_map.values())

    changed = _apply_ownership_event(conv_entry, ws_entries, tool_name, tool_args, now, all_ws_entries=all_ws_entries)
    if not changed:
        return

    for bucket in (convs, ws_map):
        empty_keys = [k for k, v in bucket.items() if not v.get("sessions") and not v.get("prefixes")]
        for k in empty_keys:
            bucket.pop(k, None)

    _write_json_atomic(path, data)


def _parse_colab_subcmd_and_session(args: list[str]) -> tuple[str, str]:
    i = 0
    subcmd = ""
    sub_args: list[str] = []
    while i < len(args):
        a = args[i]
        if a in {"--client-oauth-config", "-c", "--config", "--auth"}:
            i += 2
            continue
        if a.startswith("--auth=") or a.startswith("--config=") or a.startswith("-c="):
            i += 1
            continue
        if a.startswith("-"):
            i += 1
            continue
        subcmd = a
        sub_args = args[i + 1 :]
        break

    sess = ""
    j = 0
    while j < len(sub_args):
        tok = sub_args[j]
        if tok in {"-s", "--session"} and j + 1 < len(sub_args):
            sess = sub_args[j + 1].strip()
            break
        if tok.startswith("--session="):
            sess = tok.split("=", 1)[1].strip()
            break
        if tok.startswith("-s=") and len(tok) > 3:
            sess = tok.split("=", 1)[1].strip()
            break
        j += 1
    return subcmd, sess


def _apply_shell_cli_ownership(conv_entry: dict, ws_entries: list[dict], cmd: str, ts: float, all_ws_entries: list[dict] | None = None) -> None:
    if "colab" not in cmd:
        return
    for seg in _split_shell_segments(cmd):
        parsed = _parse_cli_invocation(seg)
        if not parsed:
            continue
        exe, args, _env_prefix, _raw_seg = parsed
        if exe != "colab":
            continue
        subcmd, sess = _parse_colab_subcmd_and_session(args)
        if subcmd in {"new", "run"} and sess:
            _apply_ownership_event(conv_entry, ws_entries, "colab_allocate_cascade", {"session": sess}, ts, all_ws_entries=all_ws_entries)
        elif subcmd == "stop":
            stop_args = {"session": sess} if sess else {}
            _apply_ownership_event(conv_entry, ws_entries, "colab_stop_all", stop_args, ts, all_ws_entries=all_ws_entries)


def _sessions_from_transcript(transcript_path: Path | None) -> tuple[set[str], set[str]]:
    if not transcript_path or not transcript_path.is_file():
        return set(), set()
    try:
        size = transcript_path.stat().st_size
        with open(transcript_path, "rb") as f:
            if size > TRANSCRIPT_TAIL_BYTES:
                f.seek(size - TRANSCRIPT_TAIL_BYTES)
                f.readline()  # discard partial leading line
            raw_text = f.read().decode("utf-8", errors="replace")
    except Exception:
        return set(), set()

    conv_entry: dict = {"sessions": {}, "prefixes": {}}
    now = time.time()
    for ln in raw_text.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            entry = json.loads(ln)
        except Exception:
            continue
        if not isinstance(entry, dict):
            continue

        # Antigravity transcript tool_calls schema
        tcalls = entry.get("tool_calls")
        if isinstance(tcalls, list):
            for tc in tcalls:
                if not isinstance(tc, dict):
                    continue
                cname = _unquote_json_str(tc.get("name"))
                cargs = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                if cname == "call_mcp_tool":
                    tname = _unquote_json_str(cargs.get("ToolName"))
                    targs = _parse_json_obj(cargs.get("Arguments"))
                    if tname.startswith("colab_"):
                        _apply_ownership_event(conv_entry, [], tname, targs, now)
                elif cname in {"run_command", "Bash"}:
                    cmd = str(cargs.get("CommandLine") or cargs.get("command") or "")
                    _apply_shell_cli_ownership(conv_entry, [], cmd, now)

        # Claude Code / Codex transcript content blocks schema
        msg_obj = entry.get("message")
        content_blocks = msg_obj.get("content") if isinstance(msg_obj, dict) else entry.get("content")
        if isinstance(content_blocks, list):
            for blk in content_blocks:
                if not isinstance(blk, dict) or blk.get("type") != "tool_use":
                    continue
                bname = str(blk.get("name") or "")
                binput = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                if "colab_" in bname:
                    tname = bname.rsplit("__", 1)[-1] if "__" in bname else bname
                    _apply_ownership_event(conv_entry, [], tname, binput, now)
                elif bname == "Bash":
                    cmd = str(binput.get("command") or "")
                    _apply_shell_cli_ownership(conv_entry, [], cmd, now)

    return set(conv_entry["sessions"].keys()), set(conv_entry["prefixes"].keys())


def _match_owned_sessions(active_names: Iterable[str], owned_names: set[str], owned_prefixes: set[str]) -> list[str]:
    if not owned_names and not owned_prefixes:
        return []
    matched: list[str] = []
    for name in active_names:
        if name in owned_names or any(name == pfx or name.startswith(f"{pfx}-") for pfx in owned_prefixes):
            matched.append(name)
    return matched


def _active_leases() -> dict[str, dict]:
    raw = _read_json(_data_dir() / "kept_sessions.json", {})
    if not isinstance(raw, dict):
        return {}
    now = time.time()
    return {k: v for k, v in raw.items() if isinstance(v, dict) and float(v.get("expires_at", 0)) > now}


def _active_detached_sessions() -> set[str]:
    out: set[str] = set()
    for fname in ("detached_jobs.json", "transfer_jobs.json"):
        raw = _read_json(_data_dir() / fname, {})
        if not isinstance(raw, dict):
            continue
        for job in raw.values():
            if isinstance(job, dict) and job.get("state") in {"running", "starting"} and job.get("session"):
                out.add(str(job["session"]))
    return out


def handle_session_start(payload: dict) -> dict:
    sessions = _read_json(_sessions_file(), {})
    if not isinstance(sessions, dict) or not sessions:
        return {}

    ownership = _load_ownership()
    ws_map = ownership.get("workspaces") or {}
    ws_owned_names: set[str] = set()
    ws_owned_prefixes: set[str] = set()
    for ws in _extract_workspaces(payload):
        we = ws_map.get(ws)
        if isinstance(we, dict):
            ws_owned_names.update((we.get("sessions") or {}).keys())
            ws_owned_prefixes.update((we.get("prefixes") or {}).keys())

    ws_owned_active = _match_owned_sessions(sessions.keys(), ws_owned_names, ws_owned_prefixes)
    last_input = str(payload.get("lastUserInput") or payload.get("prompt") or "")
    mentions_colab = bool(re.search(r"(?i)(?:^|[\s/$-])colab(?:[-_]|\b)|\.ipynb\b", last_input))

    if not ws_owned_active and not mentions_colab:
        return {}

    colab_bin = _resolve_colab_bin()
    usage_line = ""
    if colab_bin:
        try:
            res = subprocess.run([colab_bin, "usage"], capture_output=True, text=True, timeout=4)
            if res.returncode == 0 and res.stdout.strip():
                usage_line = " | ".join(ln.strip() for ln in res.stdout.strip().splitlines())
        except Exception:
            pass

    names = list(sessions.keys()) if mentions_colab else ws_owned_active
    msg = (
        f"Colab Pilot active: local sessions={names or 'none'}"
        + (f" ({usage_line})" if usage_line else "")
        + ". Commands: /colab-pilot, /colab-train, /colab-shard-cpu, /colab-watch."
    )
    return {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}


def _split_shell_segments(cmd: str) -> list[str]:
    return [seg.strip() for seg in re.split(r"(?:&&|\|\||;|\||\n)", cmd) if seg.strip()]


def _raw_cli_allowed(segment_env: dict[str, str]) -> bool:
    for key in ("COLAB_ALLOW_RAW_CLI", "COLAB_PILOT_ALLOW_RAW_CLI"):
        if str(segment_env.get(key) or os.environ.get(key) or "").strip().lower() in {"1", "true", "yes"}:
            return True
    return False


def _parse_cli_invocation(segment: str) -> tuple[str, list[str], dict[str, str], str] | None:
    try:
        tokens = shlex.split(segment)
    except ValueError:
        tokens = segment.split()
    if not tokens:
        return None

    env_prefix: dict[str, str] = {}
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if "=" in tok and not tok.startswith("-") and tok.split("=", 1)[0].isidentifier():
            k, v = tok.split("=", 1)
            env_prefix[k] = v
            idx += 1
            continue
        if tok in {"env", "nohup", "time", "nice"}:
            idx += 1
            continue
        break

    if idx >= len(tokens):
        return None
    exe = os.path.basename(tokens[idx])
    if exe not in {"colab", "rclone"}:
        return None
    return exe, tokens[idx + 1 :], env_prefix, segment


def _check_colab_args(args: list[str], raw_segment: str, full_cmd: str, allow_raw_cli: bool) -> str | None:
    # Skip global options before subcommand
    i = 0
    subcmd = ""
    sub_args: list[str] = []
    while i < len(args):
        a = args[i]
        if a in {"--client-oauth-config", "-c", "--config", "--auth"}:
            i += 2
            continue
        if a.startswith("--auth=") or a.startswith("--config=") or a.startswith("-c="):
            i += 1
            continue
        if a.startswith("-"):
            i += 1
            continue
        subcmd = a
        sub_args = args[i + 1 :]
        break
    else:
        return None

    # Hard TTY-hang guards (always enforced even when COLAB_ALLOW_RAW_CLI=1)
    if subcmd in TTY_SUBCOMMANDS:
        return (
            f"Blocked interactive TTY command `colab {subcmd}` which hangs headless agents. "
            "Use MCP tool `colab_mount_rclone` for headless Drive access."
        )

    if subcmd == "repl":
        seg_idx = full_cmd.find(raw_segment)
        preceded_by_pipe = seg_idx > 0 and "|" in full_cmd[:seg_idx]
        has_redir = "<" in raw_segment
        if not preceded_by_pipe and not has_redir:
            return (
                "Blocked bare `colab repl` which waits on an interactive TTY. "
                "Use MCP tool `colab_exec` or `colab_launch_detached`."
            )

    if subcmd == "ssh":
        if "--" not in sub_args or sub_args.index("--") == len(sub_args) - 1:
            return (
                "Blocked bare `colab ssh` without `-- '<command>'`. "
                "Use MCP tool `colab_exec(session=..., command=..., runner='ssh')`."
            )

    if subcmd in {"new", "run"}:
        for j, tok in enumerate(sub_args):
            tier = ""
            if tok == "--gpu" and j + 1 < len(sub_args):
                tier = sub_args[j + 1]
            elif tok.startswith("--gpu="):
                tier = tok.split("=", 1)[1]
            if tier and tier.upper() not in VALID_GPU_TIERS:
                return (
                    f"Blocked invalid `--gpu {tier}` (google-colab-cli silently falls back to A100). "
                    f"Valid tiers: {sorted(VALID_GPU_TIERS)} — use MCP tool `colab_allocate_cascade`."
                )

    if subcmd == "upload":
        filtered: list[str] = []
        skip = False
        for t in sub_args:
            if skip:
                skip = False
                continue
            if t in {"-s", "--session"}:
                skip = True
                continue
            if t.startswith("-"):
                continue
            filtered.append(t)
        if filtered:
            local_p = Path(filtered[0]).expanduser()
            if local_p.is_file() and local_p.stat().st_size > MAX_DIRECT_UPLOAD_BYTES:
                mb = local_p.stat().st_size / (1024 * 1024)
                return (
                    f"Blocked direct `colab upload` of {mb:.1f} MiB file (>30 MiB triggers Jupyter "
                    "`/api/contents` 500 errors and wastes GPU CUs). Use MCP tool `colab_smart_transfer`."
                )

    if not allow_raw_cli and subcmd in RAW_COLAB_MCP_HINTS:
        return (
            f"Blocked raw `colab {subcmd}` CLI call in MCP-only mode. "
            f"{RAW_COLAB_MCP_HINTS[subcmd]} "
            "(Set `COLAB_ALLOW_RAW_CLI=1` only when explicitly debugging the raw CLI.)"
        )

    return None


def _check_rclone_args(args: list[str], raw_segment: str, allow_raw_cli: bool, conv_owns_colab: bool = False) -> str | None:
    if allow_raw_cli:
        return None
    subcmd = ""
    for a in args:
        if a.startswith("-"):
            continue
        subcmd = a
        break
    if not subcmd or subcmd in RCLONE_ALWAYS_ALLOW_SUBCMDS or subcmd not in RCLONE_INTERCEPT_SUBCMDS:
        return None

    low = raw_segment.lower()
    is_colab_path = (
        ("colab notebooks" in low)
        or ("colab_pilot_cache" in low)
        or ("gdrive_root:" in low)
        or ("colab_gdrive_root.conf" in low)
        or bool(re.search(r"--config(?:=|\s+)\S*colab", low))
    )
    if not is_colab_path and not (conv_owns_colab and "gdrive" in low):
        return None

    if subcmd in {"ls", "lsf", "lsl", "lsjson"}:
        hint = "Use MCP tool `colab_smart_transfer(direction='drive_ls', drive_source=...)`."
    else:
        hint = (
            "Use MCP tool `colab_smart_transfer` with `direction='upload'` (`mode='drive_stage'`), "
            "`direction='drive_to_local'`, `direction='drive_to_vm'`, or `direction='vm_to_drive'`."
        )
    return (
        f"Blocked Colab-scoped raw `rclone {subcmd}` call in MCP-only mode. {hint} "
        "(Set `COLAB_ALLOW_RAW_CLI=1` only when explicitly debugging.)"
    )


def _conv_owns_active_colab(conv_id: str, workspaces: list[str]) -> bool:
    sessions = _read_json(_sessions_file(), {})
    if not isinstance(sessions, dict) or not sessions:
        return False
    ownership = _load_ownership()
    owned_names: set[str] = set()
    owned_prefixes: set[str] = set()
    convs = ownership.get("conversations") or {}
    if conv_id and isinstance(convs.get(conv_id), dict):
        owned_names.update((convs[conv_id].get("sessions") or {}).keys())
        owned_prefixes.update((convs[conv_id].get("prefixes") or {}).keys())
    ws_map = ownership.get("workspaces") or {}
    for ws in workspaces:
        if isinstance(ws_map.get(ws), dict):
            owned_names.update((ws_map[ws].get("sessions") or {}).keys())
            owned_prefixes.update((ws_map[ws].get("prefixes") or {}).keys())
    return bool(_match_owned_sessions(sessions.keys(), owned_names, owned_prefixes))


def handle_pre_tool_use(payload: dict) -> dict:
    conv_id = _extract_conv_id(payload)
    workspaces = _extract_workspaces(payload)
    tool_call = payload.get("toolCall") or {}

    # Track Antigravity MCP tool ownership (always allow)
    if tool_call:
        tc_name = str(tool_call.get("name") or "")
        if tc_name == "call_mcp_tool":
            tc_args = tool_call.get("args") or {}
            if isinstance(tc_args, dict):
                srv = _unquote_json_str(tc_args.get("ServerName"))
                tname = _unquote_json_str(tc_args.get("ToolName"))
                targs = _parse_json_obj(tc_args.get("Arguments"))
                if tname.startswith("colab_") or "colab-pilot" in srv:
                    _record_colab_tool_ownership(conv_id, workspaces, tname, targs)
            return {"decision": "allow"}
        if tc_name != "run_command":
            return {"decision": "allow"}
        cmd = str((tool_call.get("args") or {}).get("CommandLine") or "")
    else:
        tool_name = str(payload.get("tool_name") or "")
        tool_input = _parse_json_obj(payload.get("tool_input"))
        if tool_name.startswith("mcp__") and "colab_" in tool_name:
            tname = tool_name.rsplit("__", 1)[-1]
            _record_colab_tool_ownership(conv_id, workspaces, tname, tool_input)
            return {"decision": "allow"}
        if tool_name != "Bash":
            return {"decision": "allow"}
        cmd = str(tool_input.get("command") or "")

    if "colab" not in cmd and "rclone" not in cmd:
        return {"decision": "allow"}

    conv_owns_colab = _conv_owns_active_colab(conv_id, workspaces)
    for seg in _split_shell_segments(cmd):
        parsed = _parse_cli_invocation(seg)
        if not parsed:
            continue
        exe, args, env_prefix, raw_seg = parsed
        allow_raw = _raw_cli_allowed(env_prefix)
        if exe == "colab":
            reason = _check_colab_args(args, raw_seg, cmd, allow_raw)
            if reason:
                return {"decision": "deny", "reason": reason}
            subcmd, sess = _parse_colab_subcmd_and_session(args)
            if subcmd in {"new", "run"} and sess:
                _record_colab_tool_ownership(conv_id, workspaces, "colab_allocate_cascade", {"session": sess})
            elif subcmd == "stop":
                _record_colab_tool_ownership(conv_id, workspaces, "colab_stop_all", {"session": sess} if sess else {})
        else:
            reason = _check_rclone_args(args, raw_seg, allow_raw, conv_owns_colab=conv_owns_colab)
            if reason:
                return {"decision": "deny", "reason": reason}

    return {"decision": "allow"}


def handle_stop(payload: dict) -> dict:
    if payload.get("terminationReason") and payload.get("terminationReason") != "NO_TOOL_CALL":
        return {"decision": "stop"}
    if (
        not payload.get("fullyIdle", True)
        or payload.get("continuationActive", False)
        or payload.get("stop_hook_active", False)
        or payload.get("stopHookActive", False)
    ):
        return {"decision": "stop"}

    sessions = _read_json(_sessions_file(), {})
    if not isinstance(sessions, dict) or not sessions:
        return {"decision": "stop"}

    conv_id = _extract_conv_id(payload)
    ownership = _load_ownership()
    convs = ownership.get("conversations") or {}
    if conv_id and isinstance(convs.get(conv_id), dict):
        c_entry = convs[conv_id]
        owned_names = set((c_entry.get("sessions") or {}).keys())
        owned_prefixes = set((c_entry.get("prefixes") or {}).keys())
    else:
        owned_names, owned_prefixes = _sessions_from_transcript(_extract_transcript_path(payload))

    conv_active = _match_owned_sessions(sessions.keys(), owned_names, owned_prefixes)
    if not conv_active:
        return {"decision": "stop"}

    leases = _active_leases()
    job_sessions = _active_detached_sessions()
    unleased = [s for s in conv_active if s not in leases and s not in job_sessions]
    if not unleased:
        return {"decision": "stop"}

    colab_bin = _resolve_colab_bin()
    if not colab_bin:
        return {"decision": "stop"}

    try:
        res_u = subprocess.run([colab_bin, "usage"], capture_output=True, text=True, timeout=5)
        txt = res_u.stdout
        m_cnt = re.search(r"Active assignments:\s*(\d+)", txt)
        m_rate = re.search(r"Usage rate:\s*([0-9.]+/hr)", txt)
        active_cnt = int(m_cnt.group(1)) if m_cnt else 0
        rate = m_rate.group(1) if m_rate else "unknown"
        if active_cnt > 0:
            return {
                "decision": "continue",
                "reason": (
                    f"Colab Pilot CU Guardrail: Active Colab session(s) {unleased} allocated/used by this "
                    f"conversation remain running (Active assignments: {active_cnt}, burn rate: {rate}) with no "
                    "detached job or keep-warm lease. Stop only your session(s) via `colab_stop_all(session=...)` "
                    "or register a lease via `colab_keep_warm`; do not stop sessions belonging to other workflows."
                ),
            }
    except Exception:
        pass

    return {"decision": "stop"}


def _parse_cli_args(argv: list[str]) -> tuple[str, str]:
    """Parse the hook event positional argument and optional --client flag."""
    event = ""
    client = "antigravity"
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--client" and i + 1 < len(argv):
            cand = argv[i + 1].strip().lower()
            if cand in VALID_CLIENTS:
                client = cand
            i += 2
            continue
        if arg.startswith("--client="):
            cand = arg.split("=", 1)[1].strip().lower()
            if cand in VALID_CLIENTS:
                client = cand
            i += 1
            continue
        if arg.startswith("-"):
            i += 1
            continue
        if not event:
            event = arg.strip()
        i += 1
    return event, client


def _format_output(event: str, out: dict, client: str) -> dict:
    """Adapt hook response payloads to the target client wire schema."""
    if client == "antigravity":
        return out
    if not isinstance(out, dict):
        out = {}

    if event == "session-start":
        inject_steps = out.get("injectSteps")
        msg = ""
        if isinstance(inject_steps, list) and inject_steps:
            first = inject_steps[0]
            if isinstance(first, dict):
                sys_msg = first.get("systemMessage")
                if isinstance(sys_msg, dict):
                    msg = str(sys_msg.get("systemMessage") or "").strip()
        if msg:
            return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": msg}}
        return {}

    if event == "pre-tool-use":
        if out.get("decision") == "deny":
            reason = str(out.get("reason") or "Blocked by Colab Pilot policy.").strip() or "Blocked by Colab Pilot policy."
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }
        return {}

    if event == "stop":
        if out.get("decision") == "continue":
            reason = (
                str(out.get("reason") or "Active Colab session requires cleanup or keep-warm lease.").strip()
                or "Active Colab session requires cleanup or keep-warm lease."
            )
            return {"decision": "block", "reason": reason}
        return {}

    return {}


def main() -> int:
    event, client = _parse_cli_args(sys.argv[1:])
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}

    try:
        if event == "session-start":
            out = handle_session_start(payload)
        elif event == "pre-tool-use":
            out = handle_pre_tool_use(payload)
        elif event == "stop":
            out = handle_stop(payload)
        else:
            out = {}
    except Exception:
        if event == "pre-tool-use":
            out = {"decision": "allow"}
        elif event == "stop":
            out = {"decision": "stop"}
        else:
            out = {}

    out = _format_output(event, out, client)
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
