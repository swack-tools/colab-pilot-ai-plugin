#!/usr/bin/env python3
"""Cross-platform hermetic unit & MCP protocol test suite for colab-pilot."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "colab-pilot"
SCRIPTS_DIR = PLUGIN_DIR / "scripts"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_mock_colab(bin_dir: Path, active_count: int = 1) -> Path:
    mock = bin_dir / "colab"
    mock.write_text(
        f"""#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
if "--config" in args:
    i = args.index("--config")
    args = args[:i] + args[i+2:]
cmd = args[0] if args else ""
if cmd == "usage":
    print("Current balance: 5163.47 compute units")
    print("Usage rate: {'6.73/hr' if active_count else '0.00/hr'}")
    print("Active assignments: {active_count}")
elif cmd == "sessions":
    if {active_count} > 0:
        print("test-vm | A100 | HIGH_MEM | IDLE")
    else:
        print("[colab] No active sessions found on server.")
elif cmd == "url":
    print("https://colab.research.google.com/drive/mock-session")
elif cmd == "stop":
    print("[colab] Stopped session.")
elif cmd == "download":
    remote_p, local_p = args[-2], args[-1]
    if remote_p.endswith("status.json"):
        open(local_p, "w").write(json.dumps({{"job_id": "job-1", "state": "completed", "exit_code": 0, "gpu_util": "94%", "vram_used": "41.2/79.3 GB"}}))
    else:
        open(local_p, "w").write("Epoch 1/1 done\\nDONE: finished\\n")
elif cmd == "ls":
    print("sample_data")
else:
    print("ok")
""",
        encoding="utf-8",
    )
    mock.chmod(mock.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return mock


class ColabPilotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="colab_pilot_test_", ignore_cleanup_errors=True)
        self.tmp_path = Path(self.tmp.name)
        self.home_dir = self.tmp_path / "home"
        self.data_dir = self.tmp_path / "data"
        self.bin_dir = self.tmp_path / "bin"
        self.home_dir.mkdir(parents=True)
        self.data_dir.mkdir(parents=True)
        self.bin_dir.mkdir(parents=True)
        self.mock_colab = _make_mock_colab(self.bin_dir, active_count=1)

        self.env = os.environ.copy()
        self.env["HOME"] = str(self.home_dir)
        self.env["PLUGIN_DATA"] = str(self.data_dir)
        self.env["COLAB_BIN"] = str(self.mock_colab)
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"

    def tearDown(self) -> None:
        for fname in ("keepalive_daemon.json", "watch_jobs.json", "shard_jobs.json"):
            p = self.data_dir / fname
            if not p.is_file():
                continue
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    pids = []
                    if isinstance(raw.get("pid"), int):
                        pids.append(raw["pid"])
                    for v in raw.values():
                        if isinstance(v, dict) and isinstance(v.get("pid"), int):
                            pids.append(v["pid"])
                    for pid in pids:
                        if pid > 0:
                            try:
                                os.kill(pid, 15)
                            except OSError:
                                pass
            except Exception:
                pass
        self.tmp.cleanup()

    def _run_hook(self, event: str, payload: dict) -> dict:
        res = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS_DIR / "colab_hooks.py"), event],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=self.env,
            timeout=10,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)

    def test_pre_tool_use_guards(self) -> None:
        for cmd in (
            "colab drivemount -s vm1",
            "colab auth -s vm1",
            "colab pay",
            "colab repl -s vm1",
            "colab ssh -s vm1",
            "colab new -s vm1 --gpu V100",
        ):
            out = self._run_hook("pre-tool-use", {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
            self.assertEqual(out.get("decision"), "deny", f"Expected deny for {cmd!r}")

        big = self.tmp_path / "big.tar"
        with open(big, "wb") as f:
            f.truncate(31 * 1024 * 1024)
        out = self._run_hook(
            "pre-tool-use",
            {"toolCall": {"name": "run_command", "args": {"CommandLine": f"colab upload -s vm1 {big} /content/big.tar"}}},
        )
        self.assertEqual(out.get("decision"), "deny")

        # Raw colab CLI subcommands are denied by default in v1.5.0 with MCP tool hints
        for cmd in (
            "colab usage",
            "colab sessions",
            "colab ls -s vm1 /content",
            "colab ssh -s vm1 -- 'nvidia-smi' </dev/null",
            "colab new -s vm1 --gpu A100 --high-mem",
            "rclone copy /tmp/a.tar 'gdrive_root:Colab Notebooks/cache/'",
        ):
            out = self._run_hook("pre-tool-use", {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
            self.assertEqual(out.get("decision"), "deny", f"Expected deny for {cmd!r}")
            self.assertIn("colab_", out.get("reason", ""))

        # Unrelated rclone (e.g. s3:) stays allowed even when another workflow has active sessions
        sess_file = self.home_dir / ".config" / "colab-cli" / "sessions.json"
        sess_file.parent.mkdir(parents=True, exist_ok=True)
        sess_file.write_text(json.dumps({"glm53-g4": {"name": "glm53-g4", "accelerator": "G4"}}))
        for cmd in (
            "COLAB_ALLOW_RAW_CLI=1 colab usage",
            "COLAB_ALLOW_RAW_CLI=1 colab ssh -s vm1 -- 'nvidia-smi' </dev/null",
            "COLAB_ALLOW_RAW_CLI=1 colab new -s vm1 --gpu A100 --high-mem",
            "echo 'colab drivemount'",
            "echo 'x' | colab repl -s vm1",
            "rclone version",
            "rclone copy /tmp/photos s3:personal-backup/",
        ):
            out = self._run_hook("pre-tool-use", {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}})
            self.assertEqual(out.get("decision"), "allow", f"Expected allow for {cmd!r}")

        out_colab_rclone = self._run_hook(
            "pre-tool-use",
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "rclone copy /tmp/a.tar 'gdrive_root:Colab Notebooks/cache/'"}}},
        )
        self.assertEqual(out_colab_rclone.get("decision"), "deny")

        # TTY hangs stay denied even with COLAB_ALLOW_RAW_CLI=1
        out_tty = self._run_hook(
            "pre-tool-use",
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "COLAB_ALLOW_RAW_CLI=1 colab drivemount -s vm1"}}},
        )
        self.assertEqual(out_tty.get("decision"), "deny")

    def test_session_start_and_stop_cu_guardrail(self) -> None:
        # Empty sessions -> silent
        self.assertEqual(self._run_hook("session-start", {}), {})
        self.assertEqual(
            self._run_hook("stop", {"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False}).get("decision"),
            "stop",
        )

        # Active unleased session from another workflow (glm53-g4) must NEVER inject into or block unrelated conversations
        sess_file = self.home_dir / ".config" / "colab-cli" / "sessions.json"
        sess_file.parent.mkdir(parents=True)
        sess_file.write_text(
            json.dumps(
                {
                    "glm53-g4": {"name": "glm53-g4", "accelerator": "G4", "machine_shape": "STANDARD"},
                    "my-vm": {"name": "my-vm", "accelerator": "A100", "machine_shape": "HIGH_MEM"},
                    "claude-vm": {"name": "claude-vm", "accelerator": "L4", "machine_shape": "STANDARD"},
                    "tx-vm": {"name": "tx-vm", "accelerator": "A100", "machine_shape": "HIGH_MEM"},
                }
            )
        )

        ws_unrelated = str(self.tmp_path / "RustyGet-release-failover")
        Path(ws_unrelated).mkdir(parents=True)
        self.assertEqual(
            self._run_hook(
                "session-start",
                {"conversationId": "conv-unrelated", "workspacePaths": [ws_unrelated], "lastUserInput": "what is in this folder"},
            ),
            {},
        )
        self.assertEqual(
            self._run_hook(
                "stop",
                {
                    "conversationId": "conv-unrelated",
                    "workspacePaths": [ws_unrelated],
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                    "continuationActive": False,
                },
            ).get("decision"),
            "stop",
        )

        # Read-only Colab audit (colab_status / colab_dashboard) must not claim ownership or block stop on someone else's VM
        for ro_tool in ("colab_status", "colab_dashboard"):
            self._run_hook(
                "pre-tool-use",
                {
                    "conversationId": "conv-audit",
                    "workspacePaths": [ws_unrelated],
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {"ServerName": '"colab-pilot_pilot"', "ToolName": json.dumps(ro_tool), "Arguments": "{}"},
                    },
                },
            )
        self.assertEqual(
            self._run_hook(
                "stop",
                {"conversationId": "conv-audit", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False},
            ).get("decision"),
            "stop",
        )

        # Conversation allocating my-vm via Antigravity JSON-quoted call_mcp_tool -> Stop blocks ONLY on my-vm
        ws_colab = str(self.tmp_path / "colab-train-repo")
        Path(ws_colab).mkdir(parents=True)
        self._run_hook(
            "pre-tool-use",
            {
                "conversationId": "conv-agy",
                "workspacePaths": [ws_colab],
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": '"colab-pilot_pilot"',
                        "ToolName": '"colab_allocate_cascade"',
                        "Arguments": json.dumps({"session": "my-vm"}),
                    },
                },
            },
        )
        st_agy = self._run_hook(
            "stop",
            {"conversationId": "conv-agy", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False},
        )
        self.assertEqual(st_agy.get("decision"), "continue")
        self.assertIn("my-vm", st_agy.get("reason", ""))
        self.assertNotIn("glm53-g4", st_agy.get("reason", ""))

        # SessionStart in the owning workspace injects ONLY my-vm
        ss_owned = self._run_hook(
            "session-start",
            {"conversationId": "conv-agy-2", "workspacePaths": [ws_colab], "lastUserInput": "continue training"},
        )
        self.assertIn("injectSteps", ss_owned)
        sys_msg_owned = ss_owned["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("my-vm", sys_msg_owned)
        self.assertNotIn("glm53-g4", sys_msg_owned)

        # Stopping my-vm clears conv-agy ownership -> Stop allows ending even while glm53-g4 stays active
        self._run_hook(
            "pre-tool-use",
            {
                "conversationId": "conv-agy",
                "workspacePaths": [ws_colab],
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": '"colab-pilot_pilot"',
                        "ToolName": '"colab_stop_all"',
                        "Arguments": json.dumps({"session": "my-vm"}),
                    },
                },
            },
        )
        self.assertEqual(
            self._run_hook(
                "stop",
                {"conversationId": "conv-agy", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False},
            ).get("decision"),
            "stop",
        )

        # Claude / Codex mcp__* format tracking + keep_warm exemption
        self._run_hook(
            "pre-tool-use",
            {
                "session_id": "conv-claude",
                "cwd": ws_unrelated,
                "tool_name": "mcp__plugin_colab-pilot_pilot__colab_allocate_cascade",
                "tool_input": {"session": "claude-vm"},
            },
        )
        st_cc = self._run_hook(
            "stop",
            {"session_id": "conv-claude", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False},
        )
        self.assertEqual(st_cc.get("decision"), "continue")
        self.assertIn("claude-vm", st_cc.get("reason", ""))
        self.assertNotIn("glm53-g4", st_cc.get("reason", ""))

        mcp = _load_module("colab_mcp_server", SCRIPTS_DIR / "colab_mcp_server.py")
        mcp.tool_colab_keep_warm(self.data_dir, {"session": "claude-vm", "minutes": 15, "reason": "test lease"})
        self.assertEqual(
            self._run_hook(
                "stop",
                {"session_id": "conv-claude", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False},
            ).get("decision"),
            "stop",
        )

        # Explicit Colab prompt triggers SessionStart injection
        ss_prompt = self._run_hook(
            "session-start",
            {"conversationId": "conv-prompt", "workspacePaths": [ws_unrelated], "lastUserInput": "check my colab run"},
        )
        self.assertIn("injectSteps", ss_prompt)

        # Transcript fallback: prose mentions must NOT trigger Stop; structured tool_calls DO trigger until colab_stop_all
        tx_prose = self.tmp_path / "prose_transcript.jsonl"
        tx_prose.write_text(
            json.dumps({"type": "PLANNER_RESPONSE", "content": "Reading colab_allocate_cascade(session='tx-vm') docs in README"}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(
            self._run_hook(
                "stop",
                {
                    "conversationId": "conv-tx-prose",
                    "transcriptPath": str(tx_prose),
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                    "continuationActive": False,
                },
            ).get("decision"),
            "stop",
        )

        tx_exec = self.tmp_path / "exec_transcript.jsonl"
        tx_exec.write_text(
            json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {
                            "name": "call_mcp_tool",
                            "args": {
                                "ServerName": '"colab-pilot_pilot"',
                                "ToolName": '"colab_allocate_cascade"',
                                "Arguments": json.dumps({"session": "tx-vm"}),
                            },
                        }
                    ],
                }
            )
            + "\n",
            encoding="utf-8",
        )
        st_tx = self._run_hook(
            "stop",
            {
                "conversationId": "conv-tx-only",
                "transcriptPath": str(tx_exec),
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "continuationActive": False,
            },
        )
        self.assertEqual(st_tx.get("decision"), "continue")
        self.assertIn("tx-vm", st_tx.get("reason", ""))
        self.assertNotIn("glm53-g4", st_tx.get("reason", ""))

        with open(tx_exec, "a", encoding="utf-8") as tf:
            tf.write(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [
                            {
                                "name": "call_mcp_tool",
                                "args": {
                                    "ServerName": '"colab-pilot_pilot"',
                                    "ToolName": '"colab_stop_all"',
                                    "Arguments": json.dumps({"session": "tx-vm"}),
                                },
                            }
                        ],
                    }
                )
                + "\n"
            )
        self.assertEqual(
            self._run_hook(
                "stop",
                {
                    "conversationId": "conv-tx-only",
                    "transcriptPath": str(tx_exec),
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                    "continuationActive": False,
                },
            ).get("decision"),
            "stop",
        )

    def test_mcp_server_protocol_and_tools(self) -> None:
        sess_file = self.home_dir / ".config" / "colab-cli" / "sessions.json"
        sess_file.parent.mkdir(parents=True)
        sess_file.write_text(json.dumps({"test-vm": {"name": "test-vm", "accelerator": "A100", "machine_shape": "HIGH_MEM"}}))

        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "ui://colab-pilot/dashboard.html"}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "colab_dashboard", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "colab_keep_warm", "arguments": {"session": "test-vm", "minutes": 20}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "colab_poll_job", "arguments": {"session": "test-vm", "job_id": "job-1"}}},
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "colab_stop_all", "arguments": {"session": "test-vm"}}},
            {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "colab_wakeup_alarm", "arguments": {"action": "self_test"}}},
        ]
        res = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS_DIR / "colab_mcp_server.py"), "--data-dir", str(self.data_dir)],
            input="\n".join(json.dumps(r) for r in reqs) + "\n",
            capture_output=True,
            text=True,
            env=self.env,
            timeout=60,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        by_id = {m["id"]: m for m in (json.loads(ln) for ln in res.stdout.splitlines() if ln.strip())}

        self.assertEqual(len(by_id[2]["result"]["tools"]), 17)
        self.assertEqual(by_id[3]["result"]["contents"][0]["mimeType"], "text/html;profile=mcp-app")
        dash = by_id[4]["result"]["structuredContent"]
        self.assertEqual(dash["usage"]["balance"], 5163.47)
        self.assertEqual(len(dash["sessions"]), 1)
        self.assertTrue(by_id[5]["result"]["structuredContent"]["leased"])
        self.assertEqual(by_id[6]["result"]["structuredContent"]["state"], "completed")
        self.assertIn("test-vm", by_id[7]["result"]["structuredContent"]["stopped"])
        self.assertTrue(by_id[8]["result"]["structuredContent"]["ok"])

    def test_dashboard_nonblocking_while_tool_runs_and_parses_sessions(self) -> None:
        mcp = _load_module("colab_mcp_server", SCRIPTS_DIR / "colab_mcp_server.py")
        parsed = mcp._parse_sessions_output(
            "[train-1] m-s-abc123 | Hardware: A100 | Shape: High-RAM | Variant: GPU\n"
            "[?] m-s-orphan99 | Hardware: H100 | Shape: High-RAM | Variant: GPU\n"
        )
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["name"], "train-1")
        self.assertEqual(parsed[1]["name"], "?")
        self.assertIn("m-s-orphan99", mcp._colab_web_url("m-s-orphan99"))

        # Make fake `colab` sleep on `new` to simulate an active GPU allocation
        slow_bin = self.tmp_path / "slow_colab"
        slow_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import sys, time\n"
            "cmd = sys.argv[1] if len(sys.argv) > 1 else ''\n"
            "if cmd == 'new':\n"
            "    time.sleep(2.5)\n"
            "    print('READY')\n"
            "elif cmd == 'usage':\n"
            "    print('Current balance: 5000.00\\nUsage rate: 12.50/hr\\nActive assignments: 2')\n"
            "elif cmd == 'sessions':\n"
            "    print('[train-1] m-s-abc123 | Hardware: A100 | Shape: High-RAM | Variant: GPU')\n"
            "    print('[?] m-s-orphan99 | Hardware: H100 | Shape: High-RAM | Variant: GPU')\n"
            "elif cmd == 'stop':\n"
            "    print('stopped')\n"
        )
        slow_bin.chmod(0o755)
        env = dict(self.env)
        env["COLAB_BIN"] = str(slow_bin)

        proc = subprocess.Popen(
            [sys.executable, "-B", str(SCRIPTS_DIR / "colab_mcp_server.py"), "--data-dir", str(self.data_dir)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}) + "\n")
            proc.stdin.flush()
            init_resp = json.loads(proc.stdout.readline())
            self.assertEqual(init_resp["id"], 1)

            # Start slow allocation in background
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "colab_allocate_cascade", "arguments": {"session": "slow-vm", "tiers": ["A100"], "require_bf16": False}}}) + "\n")
            proc.stdin.flush()

            # Immediately request dashboard HTML + dashboard telemetry while id=2 is sleeping 2.5s
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "ui://colab-pilot/dashboard.html"}}) + "\n")
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "colab_dashboard", "arguments": {}}}) + "\n")
            proc.stdin.flush()

            first = json.loads(proc.stdout.readline())
            second = json.loads(proc.stdout.readline())
            got = {first["id"]: first, second["id"]: second}
            self.assertEqual(set(got.keys()), {3, 4}, f"Dashboard blocked behind slow tool! got={got}")
            dash = got[4]["result"]["structuredContent"]
            self.assertEqual(len(dash["sessions"]), 2)
            self.assertTrue(any(s["untracked"] and s["name"] == "untracked:m-s-orphan99" for s in dash["sessions"]))
            self.assertTrue(any(op["tool"] == "colab_allocate_cascade" for op in dash["active_operations"]))
        finally:
            proc.kill()
            proc.wait(timeout=5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

    def test_watchdog_and_shard_merge(self) -> None:
        wd = _load_module("colab_watchdog", SCRIPTS_DIR / "colab_watchdog.py")
        self.assertEqual(wd.scan_log_state("epoch 1\nDONE: ok", "DONE:")[0], "done")
        self.assertEqual(wd.scan_log_state("CUDA out of memory", "DONE:")[0], "error")
        self.assertEqual(wd.scan_log_state("CUDA out of memory\n[retry] Retrying\nDONE: ok", "DONE:")[0], "done")

        alarm = _load_module("colab_wakeup_alarm", SCRIPTS_DIR / "colab_wakeup_alarm.py")
        chirp = alarm.run_test_chirp("Colab Pilot chirp test", play_audio=False)
        self.assertTrue(chirp["ok"])
        self.assertFalse(chirp["played_audio"])
        self.assertEqual(chirp["phrase"], "Colab Pilot chirp test")
        if sys.platform == "darwin":
            self.assertEqual(chirp["voice"], "Samantha (English (US))")

    def test_deterministic_packaging(self) -> None:
        import zipfile
        pkg = _load_module("package_release", ROOT / "scripts" / "package_release.py")
        d1 = self.tmp_path / "dist1"
        d2 = self.tmp_path / "dist2"
        c1 = pkg.build_release(d1)
        c2 = pkg.build_release(d2)
        self.assertEqual(c1, c2)
        self.assertEqual((d1 / "SHA256SUMS").read_text(), (d2 / "SHA256SUMS").read_text())
        self.assertLess((PLUGIN_DIR / "assets" / "dashboard.html").stat().st_size, 256 * 1024)
        for zname in ("colab-pilot-1.6.1.zip", "colab-pilot-claude.zip", "colab-pilot-codex.zip"):
            with zipfile.ZipFile(d1 / zname) as zf:
                self.assertIn(".mcp.json", zf.namelist(), f".mcp.json missing in {zname}")
                if zname == "colab-pilot-codex.zip":
                    self.assertIn("hooks/codex-hooks.json", zf.namelist(), f"hooks/codex-hooks.json missing in {zname}")

    def test_async_drive_stage_transfer_and_concurrent_dashboard(self) -> None:
        rclone_conf = self.home_dir / ".config" / "rclone" / "colab_gdrive_root.conf"
        rclone_conf.parent.mkdir(parents=True, exist_ok=True)
        rclone_conf.write_text("[gdrive_root]\ntype = drive\n", encoding="utf-8")

        fake_bin = self.tmp_path / "fake_rclone_bin"
        fake_bin.mkdir()
        rclone_bin = fake_bin / "rclone"
        rclone_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys, time\n"
            "print(json.dumps({'stats': {'bytes': 512, 'totalBytes': 1024, 'speed': 512}}), flush=True)\n"
            "time.sleep(1.2)\n"
            "print(json.dumps({'stats': {'bytes': 1024, 'totalBytes': 1024, 'speed': 1024}}), flush=True)\n",
            encoding="utf-8",
        )
        rclone_bin.chmod(0o755)

        payload_file = self.tmp_path / "dataset.tar"
        payload_file.write_bytes(b"x" * 1024)

        env = dict(self.env)
        env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"

        proc = subprocess.Popen(
            [sys.executable, "-B", str(SCRIPTS_DIR / "colab_mcp_server.py"), "--data-dir", str(self.data_dir)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}) + "\n")
            proc.stdin.flush()
            self.assertEqual(json.loads(proc.stdout.readline())["id"], 1)

            t0 = time.monotonic()
            proc.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "colab_smart_transfer",
                            "arguments": {
                                "direction": "upload",
                                "mode": "drive_stage",
                                "local_path": str(payload_file),
                                "remote_path": "/content/dataset.tar",
                                "async_transfer": True,
                            },
                        },
                    }
                )
                + "\n"
            )
            proc.stdin.flush()
            xfer_resp = json.loads(proc.stdout.readline())["result"]["structuredContent"]
            self.assertLess(time.monotonic() - t0, 1.0)
            self.assertEqual(xfer_resp["state"], "running")
            xfer_id = xfer_resp["transfer_id"]

            t_dash = time.monotonic()
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "colab_dashboard", "arguments": {}}}) + "\n")
            proc.stdin.flush()
            dash_resp = json.loads(proc.stdout.readline())["result"]["structuredContent"]
            self.assertLess(time.monotonic() - t_dash, 2.0)
            self.assertTrue(any(t["transfer_id"] == xfer_id for t in dash_resp["transfers"]))

            deadline = time.monotonic() + 5.0
            final_state = "running"
            while time.monotonic() < deadline:
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "colab_poll_job", "arguments": {"job_id": xfer_id}}}) + "\n")
                proc.stdin.flush()
                poll_resp = json.loads(proc.stdout.readline())["result"]["structuredContent"]
                final_state = poll_resp.get("state", "running")
                if final_state == "completed":
                    break
                time.sleep(0.25)
            self.assertEqual(final_state, "completed")
        finally:
            proc.kill()
            proc.wait(timeout=5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

    def test_allocate_cascade_wall_clock_budget_and_400_fast_skip(self) -> None:
        mcp = _load_module("colab_mcp_server", SCRIPTS_DIR / "colab_mcp_server.py")
        self.assertLessEqual(mcp.MAX_SYNC_CASCADE_WAIT_SEC, 150.0)
        self.assertLessEqual(mcp.MAX_CASCADE_BUDGET_SEC, 240.0)
        self.assertLessEqual(mcp.DEFAULT_CASCADE_TIER_TIMEOUT_SEC, 45.0)

        fake_colab = self.tmp_path / "cascade_colab"
        fake_colab.write_text(
            "#!/usr/bin/env python3\n"
            "import sys, time\n"
            "args = sys.argv[1:]\n"
            "if 'new' in args:\n"
            "    if 'H100' in args:\n"
            "        sys.stderr.write(\"[colab] Backend rejected accelerator 'H100' (HTTP 400)\\n\")\n"
            "        sys.exit(1)\n"
            "    time.sleep(20)\n"
            "elif 'stop' in args:\n"
            "    print('stopped')\n",
            encoding="utf-8",
        )
        fake_colab.chmod(0o755)
        old_env = {k: os.environ.get(k) for k in ("COLAB_BIN", "COLAB_CASCADE_TIER_TIMEOUT_SEC")}
        os.environ["COLAB_BIN"] = str(fake_colab)
        os.environ["COLAB_CASCADE_TIER_TIMEOUT_SEC"] = "1.5"
        try:
            t0 = time.monotonic()
            with self.assertRaises(RuntimeError) as ctx:
                mcp.tool_colab_allocate_cascade(
                    self.data_dir,
                    {"session": "s1", "tiers": ["H100", "A100", "L4"], "max_wall_seconds": 5.0},
                )
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 6.5)
            msg = str(ctx.exception)
            self.assertIn('"rejected": true', msg)
            self.assertIn('"timed_out": true', msg)
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_keepalive_daemon_idempotent_pings_autostop_and_exit(self) -> None:
        mcp = _load_module("colab_mcp_server", SCRIPTS_DIR / "colab_mcp_server.py")
        log_path = self.tmp_path / "ka_calls.log"
        fake_colab = self.tmp_path / "ka_colab"
        status_src = self.tmp_path / "remote_status.json"
        status_src.write_text(json.dumps({"job_id": "job-ka", "state": "completed", "exit_code": 0}), encoding="utf-8")

        fake_colab.write_text(
            f"""#!/usr/bin/env python3
import shutil, sys
args = sys.argv[1:]
with open({str(log_path)!r}, "a") as f:
    f.write(" ".join(args) + "\\n")
if args and args[0] == "download":
    shutil.copyfile({str(status_src)!r}, args[-1])
elif args and args[0] == "exec":
    print('KA_CPU:{{"cpu_pct": 12.5, "cpu_count": 12, "load_1m": 0.42}}')
""",
            encoding="utf-8",
        )
        fake_colab.chmod(0o755)

        sess_file = self.home_dir / ".config" / "colab-cli" / "sessions.json"
        sess_file.parent.mkdir(parents=True, exist_ok=True)
        sess_file.write_text(json.dumps({"ka-vm": {"name": "ka-vm"}}), encoding="utf-8")

        old_env = {k: os.environ.get(k) for k in ("HOME", "COLAB_BIN", "COLAB_KEEPALIVE_INTERVAL_SEC")}
        os.environ["HOME"] = str(self.home_dir)
        os.environ["COLAB_BIN"] = str(fake_colab)
        os.environ["COLAB_KEEPALIVE_INTERVAL_SEC"] = "0.2"
        pid = 0
        try:
            r1 = mcp.tool_colab_keep_warm(self.data_dir, {"session": "ka-vm", "minutes": 0.5})["structuredContent"]
            r2 = mcp.tool_colab_keep_warm(self.data_dir, {"session": "ka-vm", "minutes": 0.5})["structuredContent"]
            pid = int(r1["keepalive_pid"])
            self.assertEqual(pid, int(r2["keepalive_pid"]))

            # Register a completed detached job with auto_stop_vm=True, then clear lease so reaper triggers stop
            mcp._write_json(
                self.data_dir / "detached_jobs.json",
                {"job-ka": {"job_id": "job-ka", "session": "ka-vm", "state": "running", "auto_stop_vm": True, "started_at": time.time()}},
            )
            ping_deadline = time.monotonic() + 5.0
            while time.monotonic() < ping_deadline:
                cur_calls = log_path.read_text(encoding="utf-8") if log_path.is_file() else ""
                if "ls -s ka-vm content" in cur_calls and "exec -s ka-vm" in cur_calls:
                    break
                time.sleep(0.1)
            mcp.tool_colab_keep_warm(self.data_dir, {"session": "ka-vm", "clear": True})

            deadline = time.monotonic() + 5.0
            stopped_ok = False
            exited_ok = False
            while time.monotonic() < deadline:
                calls = log_path.read_text(encoding="utf-8") if log_path.is_file() else ""
                jobs = mcp._read_json(self.data_dir / "detached_jobs.json", {})
                if "stop -s ka-vm" in calls and jobs.get("job-ka", {}).get("vm_auto_stopped"):
                    stopped_ok = True
                if not (self.data_dir / "keepalive_daemon.json").exists():
                    exited_ok = True
                if stopped_ok and exited_ok:
                    break
                time.sleep(0.15)

            calls = log_path.read_text(encoding="utf-8")
            self.assertIn("ls -s ka-vm content", calls)
            self.assertIn("exec -s ka-vm", calls)
            self.assertTrue(stopped_ok, f"Expected auto_stop_vm to run stop; calls={calls!r}")
            self.assertTrue(exited_ok, "Expected keepalive daemon to self-terminate after leases & jobs cleared")
            vm_telem = mcp._read_json(self.data_dir / "vm_telemetry.json", {})
            self.assertEqual(vm_telem.get("ka-vm", {}).get("cpu_pct"), 12.5)
            self.assertEqual(vm_telem.get("ka-vm", {}).get("cpu_count"), 12)
        finally:
            if pid > 0:
                try:
                    os.kill(pid, 15)
                except OSError:
                    pass
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_detached_wrapper_incremental_drive_checkpoint_mirroring(self) -> None:
        mcp = _load_module("colab_mcp_server", SCRIPTS_DIR / "colab_mcp_server.py")
        wrapper_path = self.tmp_path / "_wrapper.py"
        wrapper_path.write_text(mcp.build_detached_wrapper_source(), encoding="utf-8")

        sync_dir = self.tmp_path / "out"
        sync_dir.mkdir()
        job_dir = self.tmp_path / "job"
        job_dir.mkdir()

        fake_bin = self.tmp_path / "rclone_wrap_bin"
        fake_bin.mkdir()
        rclone_log = self.tmp_path / "rclone_sync.log"
        rclone_bin = fake_bin / "rclone"
        rclone_bin.write_text(
            f"""#!/usr/bin/env python3
import sys
with open({str(rclone_log)!r}, "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
""",
            encoding="utf-8",
        )
        rclone_bin.chmod(0o755)

        rclone_conf = self.tmp_path / "rclone.conf"
        rclone_conf.write_text("[gdrive_root]\ntype = drive\n", encoding="utf-8")
        train_script = self.tmp_path / "train.py"
        train_script.write_text(
            f"from pathlib import Path\n"
            f"(Path({str(sync_dir)!r}) / 'best.pt').write_bytes(b'weights')\n"
            f"(Path({str(sync_dir)!r}) / 'skip.bin').write_bytes(b'ignored')\n"
            f"print('done')\n",
            encoding="utf-8",
        )
        wrap_env = dict(self.env)
        wrap_env["PATH"] = f"{fake_bin}:{wrap_env.get('PATH', '')}"
        wrap_env["RCLONE_CONFIG"] = str(rclone_conf)
        res = subprocess.run(
            [
                sys.executable,
                "-B",
                str(wrapper_path),
                str(job_dir),
                str(train_script),
                "[]",
                "job-sync",
                str(sync_dir),
                "gdrive_root:ckpts/run1",
                json.dumps(["*.pt", "*.json"]),
            ],
            capture_output=True,
            text=True,
            env=wrap_env,
            timeout=20,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        st = json.loads((job_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(st["state"], "completed")
        self.assertEqual(st["exit_code"], 0)
        self.assertIsNotNone(st["last_drive_sync_ts"])
        self.assertEqual(st["synced_file_count"], 1)
        self.assertIn("cpu_count", st)
        self.assertIn("cpu_pct", st)
        rc_calls = rclone_log.read_text(encoding="utf-8")
        self.assertIn("copy ", rc_calls)
        self.assertIn("--include *.pt", rc_calls)
        self.assertIn("copyto ", rc_calls)

    def test_dashboard_http_resources_telemetry_zero_kernel_exec(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        mcp = _load_module("colab_mcp_server", SCRIPTS_DIR / "colab_mcp_server.py")
        mcp._RESOURCES_MEM_CACHE.clear()
        hits = {"resources": 0, "kernels": 0}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                if self.path == "/api/colab/resources":
                    hits["resources"] += 1
                    payload = {
                        "memory": {"totalBytes": 16 * 1024**3, "freeBytes": 12 * 1024**3},
                        "disks": [{"filesystem": {"label": "kernel", "totalBytes": 100 * 1024**3, "usedBytes": 25 * 1024**3}}],
                        "gpus": [{"name": "NVIDIA A100-SXM4-80GB", "memoryUsedBytes": 20 * 1024**3, "memoryTotalBytes": 80 * 1024**3, "gpuUtilization": 0.72, "memoryUtilization": 0.45, "everUsed": True}],
                    }
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write((")]}'\n" + json.dumps(payload)).encode("utf-8"))
                elif self.path == "/api/kernels":
                    hits["kernels"] += 1
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps([{"id": "k1", "execution_state": "idle"}]).encode("utf-8"))
                else:
                    self.send_response(404)
                    self.end_headers()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        srv_th = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_th.start()

        exec_log = self.tmp_path / "dash_colab_calls.log"
        dash_colab = self.tmp_path / "dash_colab"
        dash_colab.write_text(
            f"""#!/usr/bin/env python3
import sys
args = sys.argv[1:]
with open({str(exec_log)!r}, "a") as f:
    f.write(" ".join(args) + "\\n")
cmd = args[0] if args else ""
if cmd == "usage":
    print("Current balance: 5000.00 compute units\\nUsage rate: 10.99/hr\\nActive assignments: 2")
elif cmd == "sessions":
    print("[vm-live] ep-live | Hardware: A100 | Shape: High-RAM | Variant: GPU")
    print("[vm-down] ep-down | Hardware: T4 | Shape: Standard | Variant: GPU")
""",
            encoding="utf-8",
        )
        dash_colab.chmod(0o755)

        sess_file = self.home_dir / ".config" / "colab-cli" / "sessions.json"
        sess_file.parent.mkdir(parents=True, exist_ok=True)
        sess_file.write_text(
            json.dumps(
                {
                    "vm-live": {"name": "vm-live", "endpoint": "ep-live", "url": f"http://127.0.0.1:{srv.server_address[1]}", "token": "tok-1", "accelerator": "A100", "machine_shape": "HIGH_RAM"},
                    "vm-down": {"name": "vm-down", "endpoint": "ep-down", "url": "http://127.0.0.1:9", "token": "tok-2", "accelerator": "T4", "machine_shape": "STANDARD"},
                }
            ),
            encoding="utf-8",
        )
        mcp._write_json(self.data_dir / "vm_telemetry.json", {"vm-live": {"cpu_pct": 23.4, "cpu_count": 12, "load_1m": 1.15, "sampled_at": time.time(), "source": "keepalive"}})

        old_env = {k: os.environ.get(k) for k in ("HOME", "COLAB_BIN")}
        os.environ["HOME"] = str(self.home_dir)
        os.environ["COLAB_BIN"] = str(dash_colab)
        try:
            t0 = time.monotonic()
            dash1 = mcp.tool_colab_dashboard(self.data_dir, {})["structuredContent"]
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 3.0)
            by_name = {s["name"]: s for s in dash1["sessions"]}
            telem = by_name["vm-live"]["telemetry"]
            self.assertIsNotNone(telem)
            self.assertEqual(telem["ram_used_gb"], 4.0)
            self.assertEqual(telem["ram_total_gb"], 16.0)
            self.assertEqual(telem["vram_total_gb"], 80.0)
            self.assertEqual(telem["gpu_util_pct"], 72.0)
            self.assertEqual(telem["disk_used_gb"], 25.0)
            self.assertEqual(telem["kernel_state"], "idle")
            self.assertEqual(telem["cpu_pct"], 23.4)
            self.assertIsNone(by_name["vm-down"]["telemetry"])
            self.assertEqual(hits["resources"], 1)

            # Second immediate call hits 8s memory cache
            dash2 = mcp.tool_colab_dashboard(self.data_dir, {})["structuredContent"]
            self.assertEqual(hits["resources"], 1)
            self.assertEqual({s["name"]: s for s in dash2["sessions"]}["vm-live"]["telemetry"]["gpu_util_pct"], 72.0)

            calls = exec_log.read_text(encoding="utf-8")
            self.assertNotIn("exec", calls)
            self.assertNotIn("ssh", calls)
        finally:
            srv.shutdown()
            srv.server_close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_mcp_json_and_hooks_work_for_both_claude_and_codex_roots(self) -> None:
        mcp_cfg = json.loads((PLUGIN_DIR / ".mcp.json").read_text(encoding="utf-8"))
        hooks_cfg = json.loads((PLUGIN_DIR / "hooks" / "hooks.json").read_text(encoding="utf-8"))
        codex_manifest = json.loads((PLUGIN_DIR / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(codex_manifest.get("hooks"), "./hooks/codex-hooks.json")
        codex_hooks_cfg = json.loads((PLUGIN_DIR / "hooks" / "codex-hooks.json").read_text(encoding="utf-8"))
        pilot = mcp_cfg["mcpServers"]["pilot"]
        raw_cmd = pilot["args"][1]
        self.assertNotIn("${CLAUDE_PLUGIN_ROOT:-${", raw_cmd)
        self.assertNotIn("${CLAUDE_PLUGIN_ROOT:-${", json.dumps(hooks_cfg))
        self.assertNotIn("${CLAUDE_PLUGIN_ROOT:-${", json.dumps(codex_hooks_cfg))

        # Verify Claude hook launcher still works with CLAUDE_PLUGIN_ROOT and preserves Claude format
        claude_hook_env = {
            k: v
            for k, v in self.env.items()
            if k not in ("CLAUDE_PLUGIN_ROOT", "PLUGIN_ROOT", "CLAUDE_PLUGIN_DATA", "PLUGIN_DATA")
        }
        claude_hook_env["CLAUDE_PLUGIN_ROOT"] = str(PLUGIN_DIR)
        claude_hook_env["CLAUDE_PLUGIN_DATA"] = str(self.data_dir)
        claude_pre_cmd = hooks_cfg["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        claude_pre_res = subprocess.run(
            claude_pre_cmd,
            shell=True,
            input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "pwd"}}),
            capture_output=True,
            text=True,
            env=claude_hook_env,
            timeout=10,
        )
        self.assertEqual(claude_pre_res.returncode, 0, claude_pre_res.stderr)
        self.assertEqual(json.loads(claude_pre_res.stdout), {})
        claude_stop_cmd = hooks_cfg["hooks"]["Stop"][0]["hooks"][0]["command"]
        claude_stop_res = subprocess.run(
            claude_stop_cmd,
            shell=True,
            input=json.dumps({"hook_event_name": "Stop", "session_id": "claude-conv-1"}),
            capture_output=True,
            text=True,
            env=claude_hook_env,
            timeout=10,
        )
        self.assertEqual(claude_stop_res.returncode, 0, claude_stop_res.stderr)
        self.assertEqual(json.loads(claude_stop_res.stdout), {})

        for mode in ("codex_subst", "claude_env"):
            env = {k: v for k, v in self.env.items() if k not in ("CLAUDE_PLUGIN_ROOT", "PLUGIN_ROOT", "CLAUDE_PLUGIN_DATA", "PLUGIN_DATA")}
            args = list(pilot["args"])
            if mode == "codex_subst":
                args = [
                    a.replace("${PLUGIN_ROOT}", str(PLUGIN_DIR)).replace("${PLUGIN_DATA}", str(self.data_dir))
                    for a in args
                ]
            else:
                env["CLAUDE_PLUGIN_ROOT"] = str(PLUGIN_DIR)
                env["CLAUDE_PLUGIN_DATA"] = str(self.data_dir)

            reqs = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            ]
            res = subprocess.run(
                [pilot["command"], *args],
                input="\n".join(json.dumps(r) for r in reqs) + "\n",
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(res.returncode, 0, f"{mode}: {res.stderr}")
            by_id = {m["id"]: m for m in (json.loads(ln) for ln in res.stdout.splitlines() if ln.strip())}
            self.assertEqual(by_id[1]["result"]["serverInfo"]["version"], "1.6.1")
            tool_names = [t["name"] for t in by_id[2]["result"]["tools"]]
            self.assertEqual(len(tool_names), 17)
            self.assertIn("colab_dashboard", tool_names)
            self.assertIn("colab_fs", tool_names)
            self.assertIn("colab_status", tool_names)
            self.assertIn("colab_bootstrap", tool_names)
            self.assertIn("colab_exec", tool_names)

    def test_launch_detached_inline_script_remote_script_cwd_log_and_warm_chain(self) -> None:
        mcp = _load_module("colab_mcp_server", SCRIPTS_DIR / "colab_mcp_server.py")
        calls_log = self.tmp_path / "launch_calls.log"
        captured_inputs: list[str] = []
        fake_colab = self.tmp_path / "launch_colab"
        fake_colab.write_text(
            f"""#!/usr/bin/env python3
import sys
args = sys.argv[1:]
with open({str(calls_log)!r}, "a") as f:
    f.write(" ".join(args) + "\\n")
if args and args[0] == "exec":
    sys.stdin.read()
    print("DETACHED_PID:43210")
elif args and args[0] == "upload":
    sys.stderr.write("SHOULD_NOT_UPLOAD_SMALL_SCRIPT\\n")
    sys.exit(1)
""",
            encoding="utf-8",
        )
        fake_colab.chmod(0o755)
        local_script = self.tmp_path / "train_local.py"
        local_script.write_text("print('hi')\n", encoding="utf-8")

        old_env = {k: os.environ.get(k) for k in ("HOME", "COLAB_BIN", "COLAB_KEEPALIVE_INTERVAL_SEC")}
        os.environ["HOME"] = str(self.home_dir)
        os.environ["COLAB_BIN"] = str(fake_colab)
        os.environ["COLAB_KEEPALIVE_INTERVAL_SEC"] = "60"
        try:
            # 1. Local small script uses inline base64 write after mkdir (zero colab upload 500 error)
            r1 = mcp.tool_colab_launch_detached(
                self.data_dir,
                {"session": "vm1", "script_path": str(local_script), "job_id": "j-local"},
            )["structuredContent"]
            self.assertEqual(r1["pid"], 43210)
            self.assertNotIn("upload ", calls_log.read_text(encoding="utf-8"))

            # 2. Remote /content/work script + cwd + log_path + warm-chain args
            r2 = mcp.tool_colab_launch_detached(
                self.data_dir,
                {
                    "session": "vm1",
                    "script_path": "/content/work/scripts/run_v12.py",
                    "cwd": "/content/work",
                    "log_path": "/content/out/v12.log",
                    "kill_existing_pattern": "run_v11.py",
                    "clean_globs": ["/content/out/*.tmp"],
                    "job_id": "j-remote",
                },
            )["structuredContent"]
            self.assertEqual(r2["remote_script"], "/content/work/scripts/run_v12.py")
            self.assertEqual(r2["cwd"], "/content/work")
            self.assertEqual(r2["log_path"], "/content/out/v12.log")
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_poll_job_adhoc_log_process_and_artifacts(self) -> None:
        mcp = _load_module("colab_mcp_server", SCRIPTS_DIR / "colab_mcp_server.py")
        fake_colab = self.tmp_path / "poll_adhoc_colab"
        fake_colab.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            "if args and args[0] == 'exec':\n"
            "    _ = sys.stdin.read()\n"
            "    payload = {\n"
            "        'matched_processes': [{'pid': 999, 'cmdline': 'python3 train.py', 'rss_mb': 2048.0}],\n"
            "        'artifacts': [{'name': 'ckpt.pt', 'path': '/content/out/ckpt.pt', 'size_bytes': 1234, 'mtime': 1700000000.0}],\n"
            "        'tail_lines': ['epoch 1', 'epoch 2'],\n"
            "        'log_size_bytes': 120,\n"
            "        'gpu_util': '91%',\n"
            "        'vram_used': '40.0/80.0 GB',\n"
            "    }\n"
            "    print('POLL_ADHOC_JSON:' + json.dumps(payload))\n",
            encoding="utf-8",
        )
        fake_colab.chmod(0o755)
        old_env = {k: os.environ.get(k) for k in ("HOME", "COLAB_BIN")}
        os.environ["HOME"] = str(self.home_dir)
        os.environ["COLAB_BIN"] = str(fake_colab)
        try:
            res = mcp.tool_colab_poll_job(
                self.data_dir,
                {
                    "session": "vm-adhoc",
                    "log_path": "/content/out/train.log",
                    "process_pattern": "train.py",
                    "artifacts_dir": "/content/out",
                },
            )["structuredContent"]
            self.assertEqual(res["mode"], "adhoc")
            self.assertEqual(res["state"], "running")
            self.assertEqual(res["tail_line"], "epoch 2")
            self.assertEqual(len(res["artifacts"]), 1)
            self.assertEqual(res["gpu_util"], "91%")
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_allocate_cascade_prefer_gpus_high_mem_and_tier_timeout(self) -> None:
        mcp = _load_module("colab_mcp_server", SCRIPTS_DIR / "colab_mcp_server.py")
        calls_log = self.tmp_path / "cascade_hm_calls.log"
        fake_colab = self.tmp_path / "cascade_hm_colab"
        fake_colab.write_text(
            f"""#!/usr/bin/env python3
import sys
args = sys.argv[1:]
with open({str(calls_log)!r}, "a") as f:
    f.write(" ".join(args) + "\\n")
if args and args[0] == "new":
    if "A100" in args:
        sys.stderr.write("503\\n")
        sys.exit(1)
    print("READY")
elif args and args[0] == "exec":
    print('PROBE_JSON:{{"cpu_count": 12, "gpu_name": "NVIDIA L4", "vram_gb": 22.5, "bf16_supported": true, "sys_ram_gb": 53.0, "hevc_nvenc": true}}')
""",
            encoding="utf-8",
        )
        fake_colab.chmod(0o755)
        old_env = {k: os.environ.get(k) for k in ("HOME", "COLAB_BIN")}
        os.environ["HOME"] = str(self.home_dir)
        os.environ["COLAB_BIN"] = str(fake_colab)
        try:
            out = mcp.tool_colab_allocate_cascade(
                self.data_dir,
                {
                    "session": "hm-vm",
                    "prefer_gpus": ["A100", "L4"],
                    "high_mem": True,
                    "per_tier_timeout_seconds": 5.0,
                },
            )["structuredContent"]
            self.assertEqual(out["assigned_tier"], "L4-highmem")
            logged = calls_log.read_text(encoding="utf-8")
            self.assertIn("new -s hm-vm --gpu A100 --high-mem", logged)
            self.assertIn("new -s hm-vm --gpu L4 --high-mem", logged)
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_smart_transfer_mkdir_batch_files_glob_download_and_drive_pull(self) -> None:
        mcp = _load_module("colab_mcp_server", SCRIPTS_DIR / "colab_mcp_server.py")
        rclone_conf = self.home_dir / ".config" / "rclone" / "colab_gdrive_root.conf"
        rclone_conf.parent.mkdir(parents=True, exist_ok=True)
        rclone_conf.write_text("[gdrive_root]\ntype = drive\n", encoding="utf-8")

        calls_log = self.tmp_path / "xfer_calls.log"
        fake_colab = self.tmp_path / "xfer_colab"
        fake_colab.write_text(
            f"""#!/usr/bin/env python3
import sys
args = sys.argv[1:]
with open({str(calls_log)!r}, "a") as f:
    f.write(" ".join(args) + "\\n")
if args and args[0] == "exec":
    body = sys.stdin.read()
    if "GLOB_JSON:" in body:
        print('GLOB_JSON:["/content/out/a.pt", "/content/out/b.pt"]')
    elif "REMOTE_XFER_LAUNCHED:" in body or "DRIVE_PULL_JSON:" in body:
        print('DRIVE_PULL_JSON:{{"files": 2, "extracted": ["/content/work/bundle.tar"]}}')
    else:
        print("OK")
elif args and args[0] == "download":
    with open(args[-1], "wb") as f:
        f.write(b"ckpt")
""",
            encoding="utf-8",
        )
        fake_colab.chmod(0o755)
        f1 = self.tmp_path / "m1.py"
        f2 = self.tmp_path / "m2.py"
        f1.write_text("x=1\n", encoding="utf-8")
        f2.write_text("y=2\n", encoding="utf-8")
        dl_dir = self.tmp_path / "weights"

        old_env = {k: os.environ.get(k) for k in ("HOME", "COLAB_BIN")}
        os.environ["HOME"] = str(self.home_dir)
        os.environ["COLAB_BIN"] = str(fake_colab)
        try:
            up = mcp.tool_colab_smart_transfer(
                self.data_dir,
                {
                    "session": "vm-x",
                    "direction": "upload",
                    "files": [
                        {"local_path": str(f1), "remote_path": "/content/work/pkg/m1.py"},
                        {"local_path": str(f2), "remote_path": "/content/work/pkg/m2.py"},
                    ],
                },
            )["structuredContent"]
            self.assertEqual(up["mode"], "batch")
            self.assertEqual(up["count"], 2)

            dl = mcp.tool_colab_smart_transfer(
                self.data_dir,
                {
                    "session": "vm-x",
                    "direction": "download",
                    "remote_glob": "/content/out/*.pt",
                    "local_path": str(dl_dir),
                },
            )["structuredContent"]
            self.assertEqual(dl["mode"], "glob")
            self.assertEqual(dl["count"], 2)
            self.assertTrue((dl_dir / "a.pt").is_file())

            pull = mcp.tool_colab_smart_transfer(
                self.data_dir,
                {
                    "session": "vm-x",
                    "direction": "drive_to_vm",
                    "mode": "drive_pull",
                    "drive_source": "gdrive_root:Colab Notebooks/bundle",
                    "remote_path": "/content/work",
                    "extract_archives": True,
                },
            )["structuredContent"]
            self.assertEqual(pull["state"], "completed")
            self.assertEqual(pull["extracted"], ["/content/work/bundle.tar"])
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_colab_exec_python_shell_and_busy_kernel_ssh_routing(self) -> None:
        mcp = _load_module("colab_mcp_server", SCRIPTS_DIR / "colab_mcp_server.py")
        calls_log = self.tmp_path / "exec_calls.log"
        fake_colab = self.tmp_path / "exec_colab"
        fake_colab.write_text(
            f"""#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
with open({str(calls_log)!r}, "a") as f:
    f.write(" ".join(args) + "\\n")
if args and args[0] == "ssh":
    print('EXEC_META_JSON:' + json.dumps({{"exit_code": 0, "killed_pids": [], "cleaned_files": [], "stdout": "from-ssh\\n", "stderr": ""}}))
elif args and args[0] == "exec":
    _ = sys.stdin.read()
    print('EXEC_META_JSON:' + json.dumps({{"exit_code": 0, "killed_pids": [], "cleaned_files": ["/content/out/old.tmp"], "stdout": "from-kernel\\n", "stderr": ""}}))
""",
            encoding="utf-8",
        )
        fake_colab.chmod(0o755)
        sess_file = self.home_dir / ".config" / "colab-cli" / "sessions.json"
        sess_file.parent.mkdir(parents=True, exist_ok=True)
        sess_file.write_text(
            json.dumps(
                {
                    "busy-vm": {"name": "busy-vm", "running": "cell-1"},
                    "idle-vm": {"name": "idle-vm", "running": None},
                }
            ),
            encoding="utf-8",
        )
        old_env = {k: os.environ.get(k) for k in ("HOME", "COLAB_BIN")}
        os.environ["HOME"] = str(self.home_dir)
        os.environ["COLAB_BIN"] = str(fake_colab)
        try:
            r_ssh = mcp.tool_colab_exec(self.data_dir, {"session": "busy-vm", "command": "nvidia-smi"})["structuredContent"]
            self.assertEqual(r_ssh["runner_used"], "ssh")
            self.assertIn("from-ssh", r_ssh["stdout"])

            r_kern = mcp.tool_colab_exec(
                self.data_dir,
                {"session": "idle-vm", "python_code": "print('ok')", "clean_globs": ["/content/out/*.tmp"]},
            )["structuredContent"]
            self.assertEqual(r_kern["runner_used"], "kernel")
            self.assertEqual(r_kern["cleaned_files"], ["/content/out/old.tmp"])
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_dashboard_text_summary_includes_session_telemetry(self) -> None:
        mcp = _load_module("colab_mcp_server", SCRIPTS_DIR / "colab_mcp_server.py")
        mcp._RESOURCES_MEM_CACHE.clear()
        sess_file = self.home_dir / ".config" / "colab-cli" / "sessions.json"
        sess_file.parent.mkdir(parents=True, exist_ok=True)
        sess_file.write_text(json.dumps({"test-vm": {"name": "test-vm", "accelerator": "A100", "machine_shape": "HIGH_MEM"}}), encoding="utf-8")
        mcp._write_json(self.data_dir / "vm_telemetry.json", {"test-vm": {"cpu_pct": 18.2, "cpu_count": 12, "load_1m": 0.5, "sampled_at": time.time(), "source": "keepalive"}})
        old_env = {k: os.environ.get(k) for k in ("HOME", "COLAB_BIN")}
        os.environ["HOME"] = str(self.home_dir)
        os.environ["COLAB_BIN"] = str(self.mock_colab)
        try:
            res = mcp.tool_colab_dashboard(self.data_dir, {})
            text = res["content"][0]["text"]
            self.assertIn("[test-vm]", text)
            self.assertIn("A100", text)
            self.assertIn("CPU 18.2%", text)
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_v15_strict_schema_rejects_unknown_args_loudly(self) -> None:
        mcp = _load_module("colab_mcp_server", SCRIPTS_DIR / "colab_mcp_server.py")
        self.assertEqual(len(mcp.TOOLS), 17)
        for t in mcp.TOOLS:
            self.assertIs(t["inputSchema"].get("additionalProperties"), False, f"{t['name']} missing additionalProperties:false")
        # Verify colab_launch_detached no longer requires script_path
        ld_schema = next(t["inputSchema"] for t in mcp.TOOLS if t["name"] == "colab_launch_detached")
        self.assertEqual(ld_schema.get("required"), ["session"])

        # Calling colab_allocate_cascade with unknown arg `gpu_cascade` must fail loudly naming tiers/prefer_gpus
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "colab_allocate_cascade", "arguments": {"session": "vm1", "gpu_cascade": ["A100"]}},
            },
        ]
        res = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS_DIR / "colab_mcp_server.py"), "--data-dir", str(self.data_dir)],
            input="\n".join(json.dumps(r) for r in reqs) + "\n",
            capture_output=True,
            text=True,
            env=self.env,
            timeout=15,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        by_id = {m["id"]: m for m in (json.loads(ln) for ln in res.stdout.splitlines() if ln.strip())}
        err_res = by_id[2]["result"]
        self.assertTrue(err_res.get("isError"))
        err_txt = err_res["content"][0]["text"]
        self.assertIn("gpu_cascade", err_txt)
        self.assertIn("tiers", err_txt)
        self.assertIn("prefer_gpus", err_txt)

    def test_v15_colab_fs_rest_operations_zero_websocket(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        mcp = _load_module("colab_mcp_server", SCRIPTS_DIR / "colab_mcp_server.py")
        deleted_paths: list[str] = []
        created_dirs: list[str] = []

        class ContentsHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                p = self.path.split("?", 1)[0]
                if p in ("/api/contents/", "/api/contents/out"):
                    body = {
                        "name": "out",
                        "path": "out",
                        "type": "directory",
                        "content": [
                            {"name": "metrics.json", "path": "out/metrics.json", "type": "file", "size": 24, "last_modified": "2026-11-28T00:00:00Z"},
                            {"name": "train.log", "path": "out/train.log", "type": "file", "size": 40, "last_modified": "2026-11-28T00:00:00Z"},
                        ],
                    }
                elif p == "/api/contents/out/metrics.json":
                    body = {"name": "metrics.json", "path": "out/metrics.json", "type": "file", "format": "text", "size": 24, "content": '{"psnr": 42.5, "ok": true}'}
                elif p == "/api/contents/out/train.log":
                    body = {"name": "train.log", "path": "out/train.log", "type": "file", "format": "text", "size": 40, "content": "line1\nline2\nline3\nline4\n"}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                payload = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_PUT(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length > 0:
                    self.rfile.read(length)
                created_dirs.append(self.path.split("?", 1)[0])
                payload = json.dumps({"name": "newdir", "type": "directory"}).encode("utf-8")
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_DELETE(self):
                deleted_paths.append(self.path.split("?", 1)[0])
                self.send_response(204)
                self.end_headers()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), ContentsHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        sess_file = self.home_dir / ".config" / "colab-cli" / "sessions.json"
        sess_file.parent.mkdir(parents=True, exist_ok=True)
        sess_file.write_text(
            json.dumps({"rest-vm": {"name": "rest-vm", "endpoint": "ep-r", "url": f"http://127.0.0.1:{srv.server_address[1]}", "token": "tok-r"}}),
            encoding="utf-8",
        )
        fail_colab = self.tmp_path / "fail_colab"
        fail_colab.write_text("#!/usr/bin/env python3\nimport sys\nsys.stderr.write('UNEXPECTED_COLAB_CLI_CALL\\n')\nsys.exit(1)\n", encoding="utf-8")
        fail_colab.chmod(0o755)
        old_env = {k: os.environ.get(k) for k in ("HOME", "COLAB_BIN")}
        os.environ["HOME"] = str(self.home_dir)
        os.environ["COLAB_BIN"] = str(fail_colab)
        try:
            ls_res = mcp.tool_colab_fs(self.data_dir, {"session": "rest-vm", "action": "ls", "path": "/content/out"})["structuredContent"]
            self.assertEqual(ls_res["transport"], "rest")
            self.assertEqual(ls_res["count"], 2)

            st_res = mcp.tool_colab_fs(self.data_dir, {"session": "rest-vm", "action": "stat", "path": "/content/out/metrics.json"})["structuredContent"]
            self.assertEqual(st_res["transport"], "rest")
            self.assertEqual(st_res["size"], 24)

            js_res = mcp.tool_colab_fs(self.data_dir, {"session": "rest-vm", "action": "read_json", "path": "/content/out/metrics.json"})["structuredContent"]
            self.assertEqual(js_res["data"]["psnr"], 42.5)

            tl_res = mcp.tool_colab_fs(self.data_dir, {"session": "rest-vm", "action": "read_tail", "path": "/content/out/train.log", "tail_lines": 2})["structuredContent"]
            self.assertEqual(tl_res["lines"], ["line3", "line4"])

            gl_res = mcp.tool_colab_fs(self.data_dir, {"session": "rest-vm", "action": "glob", "pattern": "/content/out/*.json"})["structuredContent"]
            self.assertEqual(gl_res["matches"], ["/content/out/metrics.json"])

            mk_res = mcp.tool_colab_fs(self.data_dir, {"session": "rest-vm", "action": "mkdir", "path": "/content/newdir"})["structuredContent"]
            self.assertTrue(mk_res["ok"])
            self.assertIn("/api/contents/newdir", created_dirs)

            rm_res = mcp.tool_colab_fs(self.data_dir, {"session": "rest-vm", "action": "rm", "path": "/content/out/train.log"})["structuredContent"]
            self.assertTrue(rm_res["deleted"])
            self.assertIn("/api/contents/out/train.log", deleted_paths)
        finally:
            srv.shutdown()
            srv.server_close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_v15_mount_rclone_fusermount3_and_ws_drop_ssh_failover(self) -> None:
        mcp = _load_module("colab_mcp_server", SCRIPTS_DIR / "colab_mcp_server.py")
        rclone_conf = self.home_dir / ".config" / "rclone" / "colab_gdrive_root.conf"
        rclone_conf.parent.mkdir(parents=True, exist_ok=True)
        rclone_conf.write_text("[gdrive_root]\ntype = drive\n", encoding="utf-8")

        calls_log = self.tmp_path / "failover_calls.log"
        captured_code = self.tmp_path / "captured_mount.py"
        fake_colab = self.tmp_path / "failover_colab"
        fake_colab.write_text(
            f"""#!/usr/bin/env python3
import base64, sys
args = sys.argv[1:]
with open({str(calls_log)!r}, "a") as f:
    f.write(" ".join(args[:3]) + "\\n")
if args and args[0] == "exec":
    body = sys.stdin.read()
    open({str(captured_code)!r}, "w").write(body)
    sys.stderr.write("RuntimeError: Connection was lost.\\n")
    sys.exit(1)
elif args and args[0] == "ssh":
    print("RCLONE_OK:3 roots")
    sys.exit(0)
""",
            encoding="utf-8",
        )
        fake_colab.chmod(0o755)
        old_env = {k: os.environ.get(k) for k in ("HOME", "COLAB_BIN")}
        os.environ["HOME"] = str(self.home_dir)
        os.environ["COLAB_BIN"] = str(fake_colab)
        try:
            res = mcp.tool_colab_mount_rclone(self.data_dir, {"session": "vm-f3"})["structuredContent"]
            self.assertEqual(res["mode"], "config_only")
            self.assertEqual(res["runner_used"], "ssh_failover")
            src = captured_code.read_text(encoding="utf-8")
            self.assertIn("fusermount3", src)
            self.assertIn("/content/rclone.conf", src)
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_v15_wrapper_setup_commands_tail_txt_and_drive_poll_fallback(self) -> None:
        mcp = _load_module("colab_mcp_server", SCRIPTS_DIR / "colab_mcp_server.py")
        wrapper_path = self.tmp_path / "_wrapper.py"
        wrapper_path.write_text(mcp.build_detached_wrapper_source(), encoding="utf-8")
        job_dir = self.tmp_path / "job_tail"
        job_dir.mkdir()
        script = self.tmp_path / "hello.py"
        script.write_text("print('step 1\\rstep 2\\nDONE: ok')\n", encoding="utf-8")

        res = subprocess.run(
            [
                sys.executable,
                "-B",
                str(wrapper_path),
                str(job_dir),
                str(script),
                "[]",
                "job-tail-1",
                "",
                "",
                "[]",
                "",
                "",
                "15",
                json.dumps(["echo setup-step-ok"]),
                "python",
                "",
            ],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=20,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue((job_dir / "tail.txt").is_file())
        tail_txt = (job_dir / "tail.txt").read_text(encoding="utf-8")
        self.assertIn("setup-step-ok", tail_txt)
        self.assertIn("DONE: ok", tail_txt)

        # Now test post-teardown Drive fallback in colab_poll_job when VM is unreachable
        rclone_conf = self.home_dir / ".config" / "rclone" / "colab_gdrive_root.conf"
        rclone_conf.parent.mkdir(parents=True, exist_ok=True)
        rclone_conf.write_text("[gdrive_root]\ntype = drive\n", encoding="utf-8")
        fake_bin = self.tmp_path / "fb_rclone_bin"
        fake_bin.mkdir()
        (fake_bin / "rclone").write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "if sys.argv[1] == 'cat' and sys.argv[2].endswith('status.json'):\n"
            "    print(json.dumps({'job_id': 'job-dead', 'state': 'completed', 'exit_code': 0}))\n"
            "elif sys.argv[1] == 'cat' and sys.argv[2].endswith('tail.txt'):\n"
            "    print('final epoch done\\nDONE: ok')\n",
            encoding="utf-8",
        )
        (fake_bin / "rclone").chmod(0o755)
        dead_colab = self.tmp_path / "dead_colab"
        dead_colab.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(1)\n", encoding="utf-8")
        dead_colab.chmod(0o755)
        mcp._write_json(
            self.data_dir / "detached_jobs.json",
            {"job-dead": {"job_id": "job-dead", "session": "stopped-vm", "state": "running", "drive_sync_dest": "gdrive_root:runs/r1"}},
        )
        old_env = {k: os.environ.get(k) for k in ("HOME", "COLAB_BIN", "PATH")}
        os.environ["HOME"] = str(self.home_dir)
        os.environ["COLAB_BIN"] = str(dead_colab)
        os.environ["PATH"] = f"{fake_bin}:{os.environ.get('PATH', '')}"
        try:
            polled = mcp.tool_colab_poll_job(self.data_dir, {"job_id": "job-dead"})["structuredContent"]
            self.assertEqual(polled["source"], "drive_fallback")
            self.assertEqual(polled["state"], "completed")
            self.assertIn("DONE: ok", polled["tail_line"])
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_v15_status_drive_hub_bootstrap_watch_shard_session_control_and_async_cascade(self) -> None:
        mcp = _load_module("colab_mcp_server", SCRIPTS_DIR / "colab_mcp_server.py")
        mcp._invalidate_status_cache()
        rclone_conf = self.home_dir / ".config" / "rclone" / "colab_gdrive_root.conf"
        rclone_conf.parent.mkdir(parents=True, exist_ok=True)
        rclone_conf.write_text("[gdrive_root]\ntype = drive\n", encoding="utf-8")

        fake_bin = self.tmp_path / "v15_bin"
        fake_bin.mkdir()
        (fake_bin / "rclone").write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            "sub = sys.argv[1]\n"
            "if sub == 'lsjson':\n"
            "    print(json.dumps([{'Path': 'score.json', 'Name': 'score.json', 'Size': 42, 'ModTime': '2026-11-28T00:00:00Z', 'IsDir': False}]))\n"
            "elif sub == 'copyto':\n"
            "    dst = Path(sys.argv[3]); dst.parent.mkdir(parents=True, exist_ok=True); dst.write_text('{\"ok\":true}')\n"
            "else:\n"
            "    print('ok')\n",
            encoding="utf-8",
        )
        (fake_bin / "rclone").chmod(0o755)

        calls_log = self.tmp_path / "v15_colab.log"
        fake_colab = self.tmp_path / "v15_colab"
        fake_colab.write_text(
            f"""#!/usr/bin/env python3
import json, sys, time
args = sys.argv[1:]
with open({str(calls_log)!r}, "a") as f:
    f.write(" ".join(args[:3]) + "\\n")
cmd = args[0] if args else ""
if cmd == "usage":
    print("Current balance: 4200.00 compute units\\nUsage rate: 6.73/hr\\nActive assignments: 1")
elif cmd == "sessions":
    print("[?] ep-orphan1 | Hardware: L4 | Shape: Standard | Variant: GPU")
elif cmd == "restart-kernel":
    print("Kernel restarted")
elif cmd == "new":
    time.sleep(0.4)
    print("Assigned")
elif cmd == "exec":
    body = sys.stdin.read()
    if "PROBE_JSON:" in body:
        print('PROBE_JSON:' + json.dumps({{"gpu_name": "L4", "vram_gb": 24.0, "bf16_supported": True}}))
    elif "BOOTSTRAP_JSON:" in body:
        print('BOOTSTRAP_JSON:' + json.dumps({{"ok": True, "verified_bins": {{"rclone": True}}, "missing_bins": []}}))
    elif "DETACHED_PID:" in body:
        print("DETACHED_PID:4321")
    elif "REMOTE_XFER_LAUNCHED:" in body:
        print('VM_TO_DRIVE_JSON:' + json.dumps({{"files": 1, "bytes": 128}}))
    else:
        print("OK")
else:
    print("OK")
""",
            encoding="utf-8",
        )
        fake_colab.chmod(0o755)

        old_env = {k: os.environ.get(k) for k in ("HOME", "COLAB_BIN", "PATH")}
        os.environ["HOME"] = str(self.home_dir)
        os.environ["COLAB_BIN"] = str(fake_colab)
        os.environ["PATH"] = f"{fake_bin}:{os.environ.get('PATH', '')}"
        try:
            # 1. colab_status + orphan adoption + shared cache
            st1 = mcp.tool_colab_status(self.data_dir, {"reconcile_orphans": True, "adopt_orphan_as": "adopted-l4"})["structuredContent"]
            self.assertEqual(st1["balance"], 4200.0)
            self.assertEqual(st1["reconciled"]["adopted"]["endpoint"], "ep-orphan1")

            # 2. colab_session_control (get_web_url + restart_kernel)
            url_res = mcp.tool_colab_session_control(self.data_dir, {"action": "get_web_url", "session": "adopted-l4"})["structuredContent"]
            self.assertIn("ep-orphan1", url_res["web_url"])
            rk_res = mcp.tool_colab_session_control(self.data_dir, {"action": "restart_kernel", "session": "adopted-l4"})["structuredContent"]
            self.assertTrue(rk_res["ok"])

            # 3. colab_smart_transfer: drive_ls, drive_to_local, vm_to_drive, code_bundle
            ls_d = mcp.tool_colab_smart_transfer(self.data_dir, {"direction": "drive_ls", "drive_source": "gdrive_root:runs"})["structuredContent"]
            self.assertEqual(ls_d["count"], 1)
            local_score = self.tmp_path / "pulled" / "score.json"
            d2l = mcp.tool_colab_smart_transfer(self.data_dir, {"direction": "drive_to_local", "drive_source": "gdrive_root:runs/score.json", "local_path": str(local_score)})["structuredContent"]
            self.assertEqual(d2l["state"], "completed")
            self.assertTrue(local_score.is_file())
            v2d = mcp.tool_colab_smart_transfer(self.data_dir, {"direction": "vm_to_drive", "session": "adopted-l4", "remote_path": "/content/out", "drive_dest": "gdrive_root:out"})["structuredContent"]
            self.assertEqual(v2d["state"], "completed")
            pkg_file = self.tmp_path / "mod_ok.py"
            pkg_file.write_text("x = 1\n", encoding="utf-8")
            cb = mcp.tool_colab_smart_transfer(self.data_dir, {"direction": "upload", "mode": "code_bundle", "paths": [str(pkg_file)], "sessions": ["adopted-l4"], "remote_path": "/content/work"})["structuredContent"]
            self.assertEqual(cb["py_compiled"], 1)
            self.assertEqual(cb["packed_files"], 1)

            # 4. colab_bootstrap (sync mode)
            boot = mcp.tool_colab_bootstrap(self.data_dir, {"session": "adopted-l4", "verify_bins": ["rclone"], "detached": False})["structuredContent"]
            self.assertTrue(boot["ok"])

            # 5. colab_watch (start / status / stop)
            wlog = self.tmp_path / "w.log"
            wlog.write_text("epoch 1\n", encoding="utf-8")
            ws = mcp.tool_colab_watch(self.data_dir, {"action": "start", "log_path": str(wlog), "poll_sec": 0.5})["structuredContent"]
            self.assertEqual(ws["state"], "running")
            wst = mcp.tool_colab_watch(self.data_dir, {"action": "status", "watch_id": ws["watch_id"]})["structuredContent"]
            self.assertEqual(wst["watch_id"], ws["watch_id"])
            mcp.tool_colab_watch(self.data_dir, {"action": "stop", "watch_id": ws["watch_id"]})

            # 6. colab_shard_run (start / status / stop)
            sh_res = mcp.tool_colab_shard_run(self.data_dir, {"action": "start", "script_path": str(pkg_file), "workers": 1})["structuredContent"]
            self.assertEqual(sh_res["state"], "running")
            mcp.tool_colab_shard_run(self.data_dir, {"action": "stop", "shard_job_id": sh_res["shard_job_id"]})

            # 7. colab_allocate_cascade async_allocate=True + colab_poll_job
            alloc_pending = mcp.tool_colab_allocate_cascade(self.data_dir, {"session": "async-vm", "tiers": ["L4"], "async_allocate": True})["structuredContent"]
            self.assertEqual(alloc_pending["state"], "allocating")
            self.assertTrue(alloc_pending["async"])
            deadline = time.monotonic() + 5.0
            final_alloc = alloc_pending
            while time.monotonic() < deadline:
                final_alloc = mcp.tool_colab_poll_job(self.data_dir, {"job_id": alloc_pending["job_id"]})["structuredContent"]
                if final_alloc.get("state") == "completed":
                    break
                time.sleep(0.1)
            self.assertEqual(final_alloc.get("state"), "completed")
            self.assertEqual(final_alloc.get("assigned_tier"), "L4")
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_v151_mcp_app_contract_visibility_force_refresh_and_html_override(self) -> None:
        mcp = _load_module("colab_mcp_server", SCRIPTS_DIR / "colab_mcp_server.py")
        mcp._invalidate_status_cache()

        # 1. Every tool must declare non-empty title and explicit _meta.ui.visibility
        app_tools: list[str] = []
        model_only_tools: list[str] = []
        for t in mcp.TOOLS:
            self.assertTrue(str(t.get("title") or "").strip(), f"{t['name']} missing title")
            vis = ((t.get("_meta") or {}).get("ui") or {}).get("visibility")
            self.assertIsInstance(vis, list, f"{t['name']} missing explicit _meta.ui.visibility")
            self.assertIn("model", vis)
            if "app" in vis:
                app_tools.append(t["name"])
            else:
                model_only_tools.append(t["name"])
        self.assertEqual(
            set(app_tools),
            {
                "colab_dashboard",
                "colab_poll_job",
                "colab_watch",
                "colab_shard_run",
                "colab_session_control",
                "colab_reset_vram",
                "colab_keep_warm",
                "colab_stop_all",
                "colab_wakeup_alarm",
            },
        )
        self.assertEqual(len(model_only_tools), 8)

        # 2. ui/package.json must not depend on @modelcontextprotocol/ext-apps and dashboard.html < 256 KiB
        ui_pkg = json.loads((ROOT / "ui" / "package.json").read_text(encoding="utf-8"))
        self.assertNotIn("@modelcontextprotocol/ext-apps", ui_pkg.get("dependencies") or {})
        self.assertLess((PLUGIN_DIR / "assets" / "dashboard.html").stat().st_size, 256 * 1024)

        # 3. colab_dashboard(force_refresh=True) bypasses 8s cache while {} hits it
        usage_calls_log = self.tmp_path / "dash_usage_calls.log"
        fake_colab = self.tmp_path / "dash_refresh_colab"
        fake_colab.write_text(
            f"""#!/usr/bin/env python3
import sys
args = sys.argv[1:]
with open({str(usage_calls_log)!r}, "a") as f:
    f.write(" ".join(args) + "\\n")
if args and args[0] == "usage":
    print("Current balance: 4000.00 compute units\\nUsage rate: 0.00/hr\\nActive assignments: 0")
elif args and args[0] == "sessions":
    print("[colab] No active sessions found on server.")
""",
            encoding="utf-8",
        )
        fake_colab.chmod(0o755)
        old_env = {k: os.environ.get(k) for k in ("HOME", "COLAB_BIN")}
        os.environ["HOME"] = str(self.home_dir)
        os.environ["COLAB_BIN"] = str(fake_colab)
        try:
            mcp.tool_colab_dashboard(self.data_dir, {})
            mcp.tool_colab_dashboard(self.data_dir, {})
            first_count = sum(1 for ln in usage_calls_log.read_text(encoding="utf-8").splitlines() if ln == "usage")
            self.assertEqual(first_count, 1)

            mcp.tool_colab_dashboard(self.data_dir, {"force_refresh": True})
            second_count = sum(1 for ln in usage_calls_log.read_text(encoding="utf-8").splitlines() if ln == "usage")
            self.assertEqual(second_count, 2)
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        # 4. COLAB_PILOT_APP_HTML overrides resources/read HTML and non-object arguments return isError cleanly
        custom_html = self.tmp_path / "custom_dash.html"
        custom_html.write_text("<!doctype html><html><body>CUSTOM_OVERRIDE</body></html>", encoding="utf-8")
        ov_env = dict(self.env)
        ov_env["COLAB_PILOT_APP_HTML"] = str(custom_html)
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": "ui://colab-pilot/dashboard.html"}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "colab_status", "arguments": ["bad"]}},
        ]
        res = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS_DIR / "colab_mcp_server.py"), "--data-dir", str(self.data_dir)],
            input="\n".join(json.dumps(r) for r in reqs) + "\n",
            capture_output=True,
            text=True,
            env=ov_env,
            timeout=15,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        by_id = {m["id"]: m for m in (json.loads(ln) for ln in res.stdout.splitlines() if ln.strip())}
        self.assertIn("CUSTOM_OVERRIDE", by_id[2]["result"]["contents"][0]["text"])
        self.assertTrue(by_id[3]["result"].get("isError"))
        self.assertIn("JSON object", by_id[3]["result"]["content"][0]["text"])

        # 5. Bundled dashboard.html includes CSS polish (.muted, inverse primary button, zero body padding)
        dash_html = (PLUGIN_DIR / "assets" / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn(".muted", dash_html)
        self.assertIn("--color-background-inverse", dash_html)
        self.assertIn("body { margin: 0; padding: 0;", dash_html)

        # 6. mcp-app-client.js protocol hardening check via Node ESM (copy as .mjs in tmp_path so ui/package.json type=commonjs doesn't block ESM import)
        client_mjs = self.tmp_path / "mcp_app_client_test.mjs"
        client_mjs.write_text((ROOT / "ui" / "mcp-app-client.js").read_text(encoding="utf-8"), encoding="utf-8")
        node_check = f"""
import assert from 'node:assert/strict';
const posted = [];
const listeners = new Map();
let roDisconnected = 0;
const parentWin = {{ postMessage(p) {{ posted.push(p); }} }};
globalThis.ResizeObserver = class {{
  observe() {{}}
  disconnect() {{ roDisconnected += 1; }}
}};
globalThis.window = {{
  parent: parentWin,
  innerWidth: 800,
  addEventListener(ev, fn) {{ listeners.set(ev, fn); }},
  removeEventListener(ev, fn) {{ listeners.delete(ev); }},
}};
globalThis.document = {{
  documentElement: {{ style: {{ setProperty() {{}}, removeProperty() {{}} }}, setAttribute() {{}}, getBoundingClientRect() {{ return {{ height: 200 }}; }} }},
  body: {{}},
}};
globalThis.requestAnimationFrame = (fn) => fn();
const {{ App }} = await import({client_mjs.as_uri()!r});
const app = new App({{ name: 'Test', version: '1.0.0' }}, {{}});
const ctxUpdates = [];
app.onhostcontextchanged = (p) => ctxUpdates.push(p);
const connP = app.connect();
const initReq = posted.shift();
assert.equal(initReq.method, 'ui/initialize');
const onMsg = listeners.get('message');
// Ignore messages from foreign or null sources
onMsg({{ source: null, data: {{ jsonrpc: '2.0', id: initReq.id, result: {{ hostCapabilities: {{ serverTools: {{}} }} }} }} }});
onMsg({{ source: {{}}, data: {{ jsonrpc: '2.0', id: initReq.id, result: {{ hostCapabilities: {{ serverTools: {{}} }}, hostContext: {{ styles: {{ variables: {{ '--a': '1' }} }} }} }} }} }});
assert.equal(app.getHostCapabilities(), undefined);
// Accept message from window.parent
onMsg({{ source: parentWin, data: {{ jsonrpc: '2.0', id: initReq.id, result: {{ hostCapabilities: {{ serverTools: {{}} }}, hostContext: {{ styles: {{ variables: {{ '--a': '1' }} }} }} }} }} }});
await connP;
posted.length = 0;
// Unknown host request gets JSON-RPC -32601
onMsg({{ source: parentWin, data: {{ jsonrpc: '2.0', id: 99, method: 'unknown/method', params: {{}} }} }});
assert.equal(posted[0].id, 99);
assert.equal(posted[0].error.code, -32601);
posted.length = 0;
// host-context-changed preserves existing CSS variables
onMsg({{ source: parentWin, data: {{ jsonrpc: '2.0', method: 'ui/notifications/host-context-changed', params: {{ theme: 'light', styles: {{ variables: {{ '--b': '2' }} }} }} }} }});
assert.equal(app.getHostContext().styles.variables['--a'], '1');
assert.equal(app.getHostContext().styles.variables['--b'], '2');
// sendMessage & updateModelContext post expected methods
const mP = app.sendMessage({{ content: [{{ type: 'text', text: 'hi' }}] }});
assert.equal(posted.at(-1).method, 'ui/message');
onMsg({{ source: parentWin, data: {{ jsonrpc: '2.0', id: posted.at(-1).id, result: {{}} }} }});
await mP;
const cP = app.updateModelContext({{ content: [{{ type: 'text', text: 'ctx' }}] }});
assert.equal(posted.at(-1).method, 'ui/update-model-context');
onMsg({{ source: parentWin, data: {{ jsonrpc: '2.0', id: posted.at(-1).id, result: {{}} }} }});
await cP;
app.disconnect();
assert.equal(roDisconnected, 1);
"""
        node_res = subprocess.run(
            ["node", "--input-type=module", "-e", node_check],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(node_res.returncode, 0, node_res.stderr or node_res.stdout)

    def test_codex_packaged_hooks_wire_contract(self) -> None:
        codex_manifest = json.loads((PLUGIN_DIR / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
        hooks_rel = codex_manifest["hooks"]
        hooks_cfg = json.loads((PLUGIN_DIR / hooks_rel).read_text(encoding="utf-8"))
        claude_hooks_cfg = json.loads((PLUGIN_DIR / "hooks" / "hooks.json").read_text(encoding="utf-8"))

        pre_cmd = hooks_cfg["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        stop_cmd = hooks_cfg["hooks"]["Stop"][0]["hooks"][0]["command"]
        claude_pre_cmd = claude_hooks_cfg["hooks"]["PreToolUse"][0]["hooks"][0]["command"]

        codex_env = {
            k: v
            for k, v in self.env.items()
            if k not in ("CLAUDE_PLUGIN_ROOT", "PLUGIN_ROOT", "CLAUDE_PLUGIN_DATA", "PLUGIN_DATA")
        }
        codex_env["CLAUDE_PLUGIN_ROOT"] = str(PLUGIN_DIR)
        codex_env["PLUGIN_ROOT"] = str(PLUGIN_DIR)
        codex_env["CLAUDE_PLUGIN_DATA"] = str(self.data_dir)
        codex_env["PLUGIN_DATA"] = str(self.data_dir)

        def run_packaged(cmd_str: str, raw_stdin: str) -> dict:
            res = subprocess.run(
                cmd_str,
                shell=True,
                input=raw_stdin,
                capture_output=True,
                text=True,
                env=codex_env,
                timeout=10,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            return json.loads(res.stdout)

        # PreToolUse: ordinary Bash -> {}
        self.assertEqual(
            run_packaged(
                pre_cmd,
                json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "pwd"}}),
            ),
            {},
        )

        # PreToolUse: permitted Colab CLI command -> {}
        self.assertEqual(
            run_packaged(
                pre_cmd,
                json.dumps(
                    {
                        "hook_event_name": "PreToolUse",
                        "tool_name": "Bash",
                        "tool_input": {"command": "COLAB_ALLOW_RAW_CLI=1 colab usage"},
                    }
                ),
            ),
            {},
        )

        # PreToolUse: denied Bash -> hookSpecificOutput deny with existing guardrail reason
        denied_raw = run_packaged(
            pre_cmd,
            json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "colab usage"}}),
        )
        self.assertEqual(set(denied_raw), {"hookSpecificOutput"})
        self.assertEqual(
            set(denied_raw["hookSpecificOutput"]),
            {"hookEventName", "permissionDecision", "permissionDecisionReason"},
        )
        self.assertEqual(denied_raw["hookSpecificOutput"]["hookEventName"], "PreToolUse")
        self.assertEqual(denied_raw["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("Blocked raw `colab usage`", denied_raw["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertIn("colab_status()", denied_raw["hookSpecificOutput"]["permissionDecisionReason"])

        denied_tty = run_packaged(
            pre_cmd,
            json.dumps(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Bash",
                    "tool_input": {"command": "colab drivemount -s vm1"},
                }
            ),
        )
        self.assertEqual(denied_tty["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("colab drivemount", denied_tty["hookSpecificOutput"]["permissionDecisionReason"])

        # PreToolUse: Colab MCP ownership tracking -> {} and persists session ownership
        ws_dir = self.tmp_path / "codex_ws"
        ws_dir.mkdir(parents=True, exist_ok=True)
        mcp_out = run_packaged(
            pre_cmd,
            json.dumps(
                {
                    "hook_event_name": "PreToolUse",
                    "session_id": "codex-conv-1",
                    "cwd": str(ws_dir),
                    "tool_name": "mcp__colab-pilot__colab_allocate_cascade",
                    "tool_input": {"session": "codex-vm"},
                }
            ),
        )
        self.assertEqual(mcp_out, {})
        ownership = json.loads((self.data_dir / "conversation_sessions.json").read_text(encoding="utf-8"))
        self.assertIn("codex-vm", ownership["conversations"]["codex-conv-1"]["sessions"])

        # PreToolUse: exception fallback (valid non-dict JSON "[]") -> {} for Codex and Claude
        self.assertEqual(run_packaged(pre_cmd, "[]"), {})
        self.assertEqual(run_packaged(claude_pre_cmd, "[]"), {})

        # Stop checks with fixture sessions.json and stubbed colab usage
        sess_file = self.home_dir / ".config" / "colab-cli" / "sessions.json"
        sess_file.parent.mkdir(parents=True, exist_ok=True)
        sess_file.write_text(
            json.dumps(
                {
                    "codex-vm": {"name": "codex-vm", "accelerator": "A100", "machine_shape": "HIGH_MEM"},
                    "other-vm": {"name": "other-vm", "accelerator": "T4", "machine_shape": "STANDARD"},
                }
            ),
            encoding="utf-8",
        )

        # Ordinary Stop (unrelated conversation) -> {}
        self.assertEqual(
            run_packaged(stop_cmd, json.dumps({"hook_event_name": "Stop", "session_id": "unrelated-conv"})),
            {},
        )

        # Another conversation's session -> {}
        mcp_other = run_packaged(
            pre_cmd,
            json.dumps(
                {
                    "hook_event_name": "PreToolUse",
                    "session_id": "other-conv",
                    "cwd": str(ws_dir),
                    "tool_name": "mcp__colab-pilot__colab_allocate_cascade",
                    "tool_input": {"session": "other-vm"},
                }
            ),
        )
        self.assertEqual(mcp_other, {})
        # Remove other-vm from active sessions.json so other-conv has no active owned session even though codex-vm is active
        sess_file.write_text(
            json.dumps({"codex-vm": {"name": "codex-vm", "accelerator": "A100", "machine_shape": "HIGH_MEM"}}),
            encoding="utf-8",
        )
        self.assertEqual(
            run_packaged(stop_cmd, json.dumps({"hook_event_name": "Stop", "session_id": "other-conv"})),
            {},
        )

        # Owned unleased non-detached session -> {"decision": "block", "reason": ...}
        stop_block = run_packaged(stop_cmd, json.dumps({"hook_event_name": "Stop", "session_id": "codex-conv-1"}))
        self.assertEqual(set(stop_block), {"decision", "reason"})
        self.assertEqual(stop_block["decision"], "block")
        self.assertIn("Colab Pilot CU Guardrail", stop_block["reason"])
        self.assertIn("codex-vm", stop_block["reason"])

        # Follow-up Stop with stop_hook_active: true -> {}
        self.assertEqual(
            run_packaged(
                stop_cmd,
                json.dumps({"hook_event_name": "Stop", "session_id": "codex-conv-1", "stop_hook_active": True}),
            ),
            {},
        )

        # Leased session -> {}
        kept_path = self.data_dir / "kept_sessions.json"
        kept_path.write_text(json.dumps({"codex-vm": {"expires_at": time.time() + 600}}), encoding="utf-8")
        self.assertEqual(
            run_packaged(stop_cmd, json.dumps({"hook_event_name": "Stop", "session_id": "codex-conv-1"})),
            {},
        )
        kept_path.unlink()

        # Detached session -> {}
        detached_path = self.data_dir / "detached_jobs.json"
        detached_path.write_text(
            json.dumps({"job-1": {"session": "codex-vm", "state": "running"}}),
            encoding="utf-8",
        )
        self.assertEqual(
            run_packaged(stop_cmd, json.dumps({"hook_event_name": "Stop", "session_id": "codex-conv-1"})),
            {},
        )


    def test_notebook_materialization_and_secret_hygiene(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        mcp = _load_module("colab_mcp_server_nb", SCRIPTS_DIR / "colab_mcp_server.py")
        uploaded_notebooks: dict[str, dict] = {}
        secret_token = "tok-super-secret-proxy-value"

        class MockProxyHandler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_GET(self):
                clean = self.path.split("?", 1)[0]
                if clean == "/api/kernels":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps([{"id": "k-1", "name": "python3", "execution_state": "idle"}]).encode())
                elif clean in (
                    "/api/contents/content/.colab_jobs/job-nb-1/status.json",
                    "/api/contents/.colab_jobs/job-nb-1/status.json",
                ):
                    st_bytes = json.dumps({"job_id": "job-nb-1", "state": "completed", "exit_code": 0, "gpu_util": "88%", "vram_used": "12.1/16.0 GB"}).encode()
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps({"type": "file", "format": "base64", "content": base64.b64encode(st_bytes).decode()}).encode())
                elif clean in (
                    "/api/contents/content/.colab_jobs/job-nb-1/tail.txt",
                    "/api/contents/.colab_jobs/job-nb-1/tail.txt",
                ):
                    tl_bytes = b"step 10 loss=0.123\nDONE: job finished\n"
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps({"type": "file", "format": "base64", "content": base64.b64encode(tl_bytes).decode()}).encode())
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_PUT(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                clean = self.path.split("?", 1)[0]
                uploaded_notebooks[clean] = body
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True, "path": body.get("path")}).encode())

        import base64

        srv = ThreadingHTTPServer(("127.0.0.1", 0), MockProxyHandler)
        srv_t = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_t.start()
        proxy_url = f"http://127.0.0.1:{srv.server_port}"

        sess_file = self.home_dir / ".config" / "colab-cli" / "sessions.json"
        sess_file.parent.mkdir(parents=True, exist_ok=True)

        fake_colab = self.tmp_path / "nb_colab"
        fake_colab.write_text(
            f"""#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
cmd = args[0] if args else ""
sf = pathlib.Path({str(sess_file)!r})
if cmd == "new":
    data = json.loads(sf.read_text()) if sf.exists() else {{}}
    data["nb-vm"] = {{
        "name": "nb-vm",
        "endpoint": "ep-nb-1",
        "url": {proxy_url!r},
        "token": {secret_token!r},
        "token_expires_at": "2099-01-01T00:00:00+00:00",
        "accelerator": "L4",
        "machine_shape": "STANDARD",
        "kernel_id": "k-1",
    }}
    sf.write_text(json.dumps(data))
    print("[colab] Session READY.")
elif cmd == "sessions":
    print("[nb-vm] ep-nb-1 | Hardware: L4 | Shape: STANDARD | Variant: GPU")
elif cmd == "usage":
    print("Current balance: 5000.00 compute units\\nUsage rate: 1.98/hr\\nActive assignments: 1")
elif cmd == "exec":
    code = sys.stdin.read()
    if "PROBE_JSON:" in code:
        print('PROBE_JSON:{{"cpu_count": 12, "gpu_name": "NVIDIA L4", "vram_gb": 22.5, "bf16_supported": true, "sys_ram_gb": 53.0, "hevc_nvenc": true}}')
    elif "DETACHED_PID:" in code:
        print("DETACHED_PID:4242")
    elif "VRAM_RESET:" in code:
        print('VRAM_RESET:{{"cleared": true, "vram_before_gb": 4.2, "vram_after_gb": 0.1}}')
    elif "BOOTSTRAP_JSON:" in code:
        print('BOOTSTRAP_JSON:{{"ok": true, "verified_bins": {{"rclone": true}}, "missing_bins": []}}')
    elif "EXEC_META_JSON:" in code:
        if "boom" in code:
            print("EXEC_META_JSON:" + json.dumps({{"exit_code": 2, "killed_pids": [], "cleaned_files": [], "stdout": "", "stderr": "boom failed\\n"}}))
        else:
            print("EXEC_META_JSON:" + json.dumps({{"exit_code": 0, "killed_pids": [], "cleaned_files": [], "stdout": "hello from vm\\n", "stderr": ""}}))
elif cmd == "ssh":
    print("EXEC_META_JSON:" + json.dumps({{"exit_code": 0, "killed_pids": [], "cleaned_files": [], "stdout": "ssh bash ok\\n", "stderr": ""}}))
""",
            encoding="utf-8",
        )
        fake_colab.chmod(0o755)

        rclone_conf = self.home_dir / ".config" / "rclone" / "rclone.conf"
        rclone_conf.parent.mkdir(parents=True, exist_ok=True)
        rclone_conf.write_text("[gdrive_root]\ntype = drive\ntoken = super_secret_rclone_token\n", encoding="utf-8")

        old_env = {k: os.environ.get(k) for k in ("HOME", "COLAB_BIN", "SECRET_FWD")}
        os.environ["HOME"] = str(self.home_dir)
        os.environ["COLAB_BIN"] = str(fake_colab)
        os.environ["SECRET_FWD"] = "super_secret_forwarded_env_val"
        try:
            alloc_res = mcp.tool_colab_allocate_cascade(
                self.data_dir,
                {"session": "nb-vm", "tiers": ["L4"], "require_bf16": True, "keep_warm_minutes": 0},
            )
            alloc_sc = alloc_res["structuredContent"]
            nb_path = Path(alloc_sc["notebook_path"])
            self.assertTrue(nb_path.is_file())
            self.assertEqual(alloc_sc["remote_notebook_path"], "/content/nb-vm.ipynb")
            self.assertIn("/api/contents/content/nb-vm.ipynb", uploaded_notebooks)

            # Python exec + secret env key hygiene
            mcp.tool_colab_exec(
                self.data_dir,
                {"session": "nb-vm", "python_code": "print('hi')", "env": {"SECRET_KEY": "supersecret_exec_val"}},
            )
            # Bash failing exec
            mcp.tool_colab_exec(
                self.data_dir,
                {"session": "nb-vm", "command": "echo boom && exit 2", "runner": "kernel"},
            )
            # Detached launch + poll upsert
            mcp.tool_colab_launch_detached(
                self.data_dir,
                {
                    "session": "nb-vm",
                    "inline_script": "print('training...')",
                    "job_id": "job-nb-1",
                    "env": {"API_SECRET": "supersecret_detached_val"},
                },
            )
            mcp.tool_colab_poll_job(self.data_dir, {"job_id": "job-nb-1", "session": "nb-vm"})
            # Sync bootstrap + reset_vram
            mcp.tool_colab_bootstrap(
                self.data_dir,
                {
                    "session": "nb-vm",
                    "apt_packages": ["rclone"],
                    "forward_env_keys": ["SECRET_FWD"],
                    "verify_bins": ["rclone"],
                    "detached": False,
                },
            )
            mcp.tool_colab_reset_vram(self.data_dir, {"session": "nb-vm", "drop_globals": ["tmp_tensor"]})

            nb_raw = nb_path.read_text(encoding="utf-8")
            nb = json.loads(nb_raw)
            self.assertEqual(nb["nbformat"], 4)
            self.assertEqual(nb["nbformat_minor"], 5)
            self.assertEqual(nb["metadata"]["kernelspec"]["name"], "python3")
            self.assertGreaterEqual(len(nb["cells"]), 7)
            self.assertNotIn("EXEC_META_JSON", nb_raw)
            for forbidden in (
                secret_token,
                "supersecret_exec_val",
                "supersecret_detached_val",
                "super_secret_rclone_token",
                "super_secret_forwarded_env_val",
            ):
                self.assertNotIn(forbidden, nb_raw)

            # Verify detached cell was upserted in place (only one cell with job_id=job-nb-1)
            job_cells = [
                c for c in nb["cells"] if (c.get("metadata", {}).get("colab_pilot", {}) or {}).get("job_id") == "job-nb-1"
            ]
            self.assertEqual(len(job_cells), 1)
            self.assertEqual(job_cells[0]["metadata"]["colab_pilot"]["state"], "completed")
            self.assertIn("DONE: job finished", "".join(job_cells[0]["outputs"][0]["text"]))
        finally:
            srv.shutdown()
            srv.server_close()
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_sidecar_store_and_mock_ws_execution(self) -> None:
        import shutil
        if not shutil.which("node"):
            self.skipTest("node not installed")

        store_uri = (PLUGIN_DIR / "sidecars" / "colab_notebook" / "notebook_store.mjs").as_uri()
        app_data = self.tmp_path / "app_data"
        conv_tr = app_data / "brain" / "11111111-2222-3333-4444-555555555555" / ".system_generated" / "logs" / "transcript.jsonl"
        conv_tr.parent.mkdir(parents=True, exist_ok=True)
        conv_tr.write_text(
            json.dumps(
                {
                    "tool_calls": [
                        {
                            "name": "call_mcp_tool",
                            "args": {
                                "ServerName": "colab-pilot_pilot",
                                "ToolName": "colab_exec",
                                "Arguments": json.dumps({"session": "tr-vm", "python_code": "print(1)"}),
                            },
                        }
                    ]
                }
            )
            + "\n",
            encoding="utf-8",
        )

        node_script = f"""
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import {{
  resolvePaths,
  resolveSessions,
  buildNotebook,
  fetchRuntimeTelemetry,
  listRemoteContents,
  startKernelExecution,
  getRawSessionMeta,
}} from {store_uri!r};

const tmpRoot = {str(self.tmp_path)!r};
const pluginDataDir = path.join(tmpRoot, 'sidecar_plugin_data');
const colabCliDir = path.join(tmpRoot, 'sidecar_cli');
const appData = {str(app_data)!r};
fs.mkdirSync(path.join(pluginDataDir, 'notebooks'), {{ recursive: true }});
fs.mkdirSync(path.join(colabCliDir, 'history'), {{ recursive: true }});

const PROXY_TOKEN = 'secret-proxy-tok-xyz';

// Mock Jupyter HTTP + RFC 6455 WebSocket server
function makeWsFrame(text) {{
  const payload = Buffer.from(text, 'utf-8');
  const len = payload.length;
  if (len < 126) {{
    return Buffer.concat([Buffer.from([0x81, len]), payload]);
  }}
  const hdr = Buffer.alloc(4);
  hdr[0] = 0x81;
  hdr[1] = 126;
  hdr.writeUInt16BE(len, 2);
  return Buffer.concat([hdr, payload]);
}}

function parseClientFrames(buf, onText, onClose) {{
  let off = 0;
  while (off + 2 <= buf.length) {{
    const opcode = buf[off] & 0x0f;
    const b1 = buf[off + 1];
    const masked = (b1 & 0x80) !== 0;
    let plen = b1 & 0x7f;
    let pos = off + 2;
    if (plen === 126) {{
      if (pos + 2 > buf.length) break;
      plen = buf.readUInt16BE(pos);
      pos += 2;
    }}
    const maskKey = masked ? buf.subarray(pos, pos + 4) : null;
    if (masked) pos += 4;
    if (pos + plen > buf.length) break;
    const data = Buffer.from(buf.subarray(pos, pos + plen));
    if (masked) {{
      for (let i = 0; i < data.length; i++) data[i] ^= maskKey[i % 4];
    }}
    if (opcode === 0x01) {{
      onText(data.toString('utf-8'));
    }} else if (opcode === 0x08 && onClose) {{
      onClose();
    }}
    off = pos + plen;
  }}
  return buf.subarray(off);
}}

const srv = http.createServer((req, res) => {{
  const u = new URL(req.url, 'http://127.0.0.1');
  if (u.pathname === '/api/colab/resources') {{
    res.writeHead(200, {{ 'Content-Type': 'application/json' }});
    res.end(")]}}'\\n" + JSON.stringify({{
      memory: {{ totalBytes: 16 * 1024 ** 3, freeBytes: 8 * 1024 ** 3 }},
      gpus: [{{ name: 'T4', gpuUtilization: 0.42, memoryUsedBytes: 4 * 1024 ** 3, memoryTotalBytes: 16 * 1024 ** 3 }}],
      disks: [{{ filesystem: {{ label: 'kernel', totalBytes: 100 * 1024 ** 3, usedBytes: 25 * 1024 ** 3 }} }}],
    }}));
    return;
  }}
  if (u.pathname === '/api/kernels') {{
    res.writeHead(200, {{ 'Content-Type': 'application/json' }});
    res.end(JSON.stringify([{{ id: 'kern-1', name: 'python3', execution_state: 'idle', connections: 1 }}]));
    return;
  }}
  if (u.pathname === '/api/contents/content' && req.method === 'GET') {{
    res.writeHead(200, {{ 'Content-Type': 'application/json' }});
    res.end(JSON.stringify({{
      name: 'content',
      path: 'content',
      type: 'directory',
      content: [
        {{ name: 'demo.ipynb', path: 'content/demo.ipynb', type: 'notebook', size: 512 }},
        {{ name: 'train.log', path: 'content/train.log', type: 'file', size: 120 }},
      ],
    }}));
    return;
  }}
  if (u.pathname.startsWith('/api/contents/content/') && req.method === 'PUT') {{
    res.writeHead(200, {{ 'Content-Type': 'application/json' }});
    res.end(JSON.stringify({{ ok: true }}));
    return;
  }}
  res.writeHead(404);
  res.end('not found');
}});

const wsSockets = new Set();
srv.on('upgrade', (req, socket) => {{
  wsSockets.add(socket);
  socket.on('close', () => wsSockets.delete(socket));
  const key = req.headers['sec-websocket-key'];
  const accept = crypto.createHash('sha1').update(key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest('base64');
  socket.write(
    'HTTP/1.1 101 Switching Protocols\\r\\n' +
    'Upgrade: websocket\\r\\n' +
    'Connection: Upgrade\\r\\n' +
    `Sec-WebSocket-Accept: ${{accept}}\\r\\n\\r\\n`
  );
  let pending = Buffer.alloc(0);
  socket.on('data', (chunk) => {{
    pending = parseClientFrames(Buffer.concat([pending, chunk]), (text) => {{
      const msg = JSON.parse(text);
      if (msg.header?.msg_type === 'execute_request') {{
        const pid = msg.header.msg_id;
        socket.write(makeWsFrame(JSON.stringify({{
          msg_type: 'stream',
          parent_header: {{ msg_id: pid }},
          content: {{ name: 'stdout', text: 'hello plot\\n' }},
        }})));
        socket.write(makeWsFrame(JSON.stringify({{
          msg_type: 'display_data',
          parent_header: {{ msg_id: pid }},
          content: {{ data: {{ 'image/png': 'iVBORw0KGgo=' }}, metadata: {{}} }},
        }})));
        socket.write(makeWsFrame(JSON.stringify({{
          msg_type: 'execute_result',
          parent_header: {{ msg_id: pid }},
          content: {{ execution_count: 7, data: {{ 'text/plain': '42' }}, metadata: {{}} }},
        }})));
        socket.write(makeWsFrame(JSON.stringify({{
          msg_type: 'status',
          parent_header: {{ msg_id: pid }},
          content: {{ execution_state: 'idle' }},
        }})));
        socket.write(makeWsFrame(JSON.stringify({{
          msg_type: 'execute_reply',
          parent_header: {{ msg_id: pid }},
          content: {{ status: 'ok', execution_count: 7 }},
        }})));
      }}
    }}, () => {{
      try {{
        socket.write(Buffer.from([0x88, 0x00]));
        socket.end();
      }} catch {{
        // ignore
      }}
    }});
  }});
}});

await new Promise((resolve) => srv.listen(0, '127.0.0.1', resolve));
const port = srv.address().port;
const proxyUrl = `http://127.0.0.1:${{port}}`;

fs.writeFileSync(path.join(colabCliDir, 'sessions.json'), JSON.stringify({{
  'conv-vm': {{ name: 'conv-vm', endpoint: 'ep-c', url: proxyUrl, token: PROXY_TOKEN, accelerator: 'T4', machine_shape: 'STANDARD', kernel_id: 'kern-1' }},
  'ws-vm': {{ name: 'ws-vm', endpoint: 'ep-w', url: proxyUrl, token: PROXY_TOKEN, accelerator: 'A100', machine_shape: 'HIGH_RAM' }},
  'tr-vm': {{ name: 'tr-vm', endpoint: 'ep-t', url: proxyUrl, token: PROXY_TOKEN, accelerator: 'L4', machine_shape: 'STANDARD' }},
}}));

fs.writeFileSync(path.join(pluginDataDir, 'conversation_sessions.json'), JSON.stringify({{
  conversations: {{ 'conv-1234-5678': {{ sessions: {{ 'conv-vm': Date.now() / 1000 }}, prefixes: {{}} }} }},
  workspaces: {{ '/tmp/ws_proj': {{ sessions: {{ 'ws-vm': Date.now() / 1000 }}, prefixes: {{}} }} }},
}}));

// Legacy history with KA_CPU probe and EXEC_META_JSON wrapper
fs.writeFileSync(path.join(colabCliDir, 'history', 'conv-vm.jsonl'), [
  JSON.stringify({{ timestamp: '2026-12-02T10:00:00Z', event_type: 'session_created', endpoint: 'ep-c', accelerator: 'T4', machine_shape: 'STANDARD' }}),
  JSON.stringify({{ timestamp: '2026-12-02T10:00:05Z', event_type: 'execution', code: "import os\\nopen('/proc/stat')\\nprint('KA_CPU:{{}}')", outputs: [{{ output_type: 'stream', text: 'KA_CPU:{{"cpu_pct": 5.0}}\\n' }}] }}),
  JSON.stringify({{ timestamp: '2026-12-02T10:00:10Z', event_type: 'execution', code: "cmd = ''\\npy_code = 'print(123)'\\nwork_cwd = ''\\nprint('EXEC_META_JSON:' + json.dumps({{}}))", outputs: [{{ output_type: 'stream', text: 'EXEC_META_JSON:{{"exit_code": 0, "stdout": "123\\\\n", "stderr": ""}}\\n' }}] }}),
].join('\\n') + '\\n');

const paths = {{ appData, pluginDataDir, colabCliDir }};
const resConv = resolveSessions(paths, 'conv-1234-5678', ['/tmp/ws_proj']);
assert.equal(resConv.defaultSession, 'conv-vm');
assert.equal(resConv.workspaceSessions[0].name, 'ws-vm');
assert.ok(!JSON.stringify(resConv).includes(PROXY_TOKEN));

const resTr = resolveSessions(paths, '11111111-2222-3333-4444-555555555555', []);
assert.equal(resTr.defaultSession, 'tr-vm');

const nbHidden = buildNotebook(paths, 'conv-vm', {{ showInternal: false }});
assert.equal(nbHidden.internalCount, 1);
assert.ok(nbHidden.cells.some((c) => c.source.includes('print(123)')));
assert.ok(!nbHidden.cells.some((c) => c.source.includes('KA_CPU:')));

const nbAll = buildNotebook(paths, 'conv-vm', {{ showInternal: true }});
assert.ok(nbAll.cells.some((c) => c.source.includes('KA_CPU:')));

const meta = getRawSessionMeta(paths, 'conv-vm');
const telem = await fetchRuntimeTelemetry(meta, {{ force: true }});
assert.equal(telem.reachable, true);
assert.equal(telem.telemetry.gpu_util_pct, 42);
assert.equal(telem.kernel.state, 'idle');

const dir = await listRemoteContents(meta, '/content');
assert.equal(dir.type, 'directory');
assert.equal(dir.entries[0].name, 'demo.ipynb');

if (typeof globalThis.WebSocket === 'function') {{
  const {{ donePromise }} = await startKernelExecution(paths, 'conv-vm', 'print("hello plot")\\n42');
  const rec = await donePromise;
  assert.equal(rec.status, 'completed');
  assert.equal(rec.executionCount, 7);
  assert.equal(rec.outputs.length, 3);
  assert.equal(rec.outputs[1].data['image/png'], 'iVBORw0KGgo=');

  const savedNb = JSON.parse(fs.readFileSync(path.join(pluginDataDir, 'notebooks', 'conv-vm.ipynb'), 'utf-8'));
  assert.equal(savedNb.nbformat, 4);
  assert.ok(savedNb.cells.some((c) => c.execution_count === 7 && c.outputs.length === 3));
  assert.ok(!JSON.stringify(savedNb).includes(PROXY_TOKEN));
}}

for (const s of wsSockets) s.destroy();
srv.closeAllConnections?.();
srv.close();
console.log('SIDECAR_STORE_OK');
"""
        res = subprocess.run(
            ["node", "--input-type=module", "-e", node_script],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("SIDECAR_STORE_OK", res.stdout)

    def test_sidecar_http_server_routes_and_auth(self) -> None:
        import shutil
        if not shutil.which("node"):
            self.skipTest("node not installed")
        loader = Path.home() / ".gemini" / "antigravity" / "lib" / "node_modules" / "sidecar_sdk" / "register_loader.js"
        if not loader.is_file():
            self.skipTest("Antigravity sidecar_sdk not installed")

        import urllib.error
        import urllib.request

        cli_dir = self.tmp_path / "srv_cli"
        data_dir = self.tmp_path / "srv_data"
        (cli_dir / "history").mkdir(parents=True, exist_ok=True)
        (data_dir / "notebooks").mkdir(parents=True, exist_ok=True)
        secret_tok = "tok-never-leak-to-browser"
        (cli_dir / "sessions.json").write_text(
            json.dumps(
                {
                    "srv-vm": {
                        "name": "srv-vm",
                        "endpoint": "ep-srv",
                        "url": "http://127.0.0.1:9",
                        "token": secret_tok,
                        "accelerator": "T4",
                        "machine_shape": "STANDARD",
                    }
                }
            ),
            encoding="utf-8",
        )
        (data_dir / "conversation_sessions.json").write_text(
            json.dumps({"conversations": {"conv-http-1": {"sessions": {"srv-vm": time.time()}, "prefixes": {}}}}),
            encoding="utf-8",
        )

        env = dict(self.env)
        env["ANTIGRAVITY_LS_ADDRESS"] = "127.0.0.1:0"
        env["ANTIGRAVITY_CSRF_TOKEN"] = "test-csrf"
        env["ANTIGRAVITY_SIDECAR_WEB_PORT"] = "0"
        env["ANTIGRAVITY_SIDECAR_UI_TOKEN"] = "ui-secret-token"
        env["ANTIGRAVITY_CONVERSATION_ID"] = "conv-http-1"
        env["COLAB_PILOT_DATA_DIR"] = str(data_dir)
        env["COLAB_CLI_DIR"] = str(cli_dir)

        proc = subprocess.Popen(
            ["node", "--import", str(loader), str(PLUGIN_DIR / "sidecars" / "colab_notebook" / "main.mjs")],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            import select

            port = None
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and proc.stdout:
                ready, _, _ = select.select([proc.stdout], [], [], 0.2)
                if not ready:
                    if proc.poll() is not None:
                        break
                    continue
                ln = proc.stdout.readline()
                if not ln:
                    if proc.poll() is not None:
                        break
                    continue
                if "listening on 127.0.0.1:" in ln:
                    port = int(ln.rsplit(":", 1)[1].strip())
                    break
            if port is None:
                proc.terminate()
                try:
                    _out, err = proc.communicate(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    _out, err = proc.communicate()
                self.fail(f"Sidecar server did not start; stderr={err}")
            base = f"http://127.0.0.1:{port}"

            for route in ("/", "/styles.css", "/app.js"):
                with urllib.request.urlopen(base + route, timeout=5) as r:
                    self.assertEqual(r.status, 200)
                    self.assertTrue(len(r.read()) > 100)

            with urllib.request.urlopen(base + "/api/state", timeout=5) as r:
                body = r.read().decode("utf-8")
                self.assertNotIn(secret_tok, body)
                st1 = json.loads(body)
                self.assertEqual(st1["session"], "srv-vm")
                etag = st1["etag"]

            with urllib.request.urlopen(base + f"/api/state?etag={etag}", timeout=5) as r:
                st2 = json.loads(r.read().decode("utf-8"))
                self.assertTrue(st2.get("unchanged"))

            with urllib.request.urlopen(base + "/api/notebook/export?session=srv-vm", timeout=5) as r:
                nb_exp = json.loads(r.read().decode("utf-8"))
                self.assertEqual(nb_exp["nbformat"], 4)

            # POST without token -> 401
            req_no_tok = urllib.request.Request(
                base + "/api/notebook/cell",
                data=json.dumps({"session": "srv-vm", "action": "add", "cellType": "code", "source": "x = 1"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_no_tok, timeout=5)
            self.assertEqual(ctx.exception.code, 401)

            # POST with X-Sidecar-Token -> 200
            req_ok = urllib.request.Request(
                base + "/api/notebook/cell",
                data=json.dumps({"session": "srv-vm", "action": "add", "cellType": "code", "source": "x = 1"}).encode(),
                headers={"Content-Type": "application/json", "X-Sidecar-Token": "ui-secret-token"},
                method="POST",
            )
            with urllib.request.urlopen(req_ok, timeout=5) as r:
                res_cell = json.loads(r.read().decode("utf-8"))
                self.assertTrue(res_cell.get("ok"))
                self.assertEqual(res_cell.get("cellCount"), 1)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

    def test_package_release_sidecar_rules(self) -> None:
        import tarfile
        import zipfile

        pkg_mod = _load_module("package_release", ROOT / "scripts" / "package_release.py")
        out_dir = self.tmp_path / "dist"
        pkg_mod.build_release(out_dir)

        ver = json.loads((PLUGIN_DIR / ".antigravity-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"]
        agy_zip = out_dir / f"colab-pilot-{ver}.zip"
        agy_tgz = out_dir / f"colab-pilot-{ver}.tar.gz"
        claude_zip = out_dir / "colab-pilot-claude.zip"
        codex_zip = out_dir / "colab-pilot-codex.zip"

        with zipfile.ZipFile(agy_zip) as zf:
            names = set(zf.namelist())
            self.assertIn("sidecars/colab_notebook/sidecar.json", names)
            self.assertIn("sidecars/colab_notebook/main.mjs", names)

        with tarfile.open(agy_tgz, "r:gz") as tf:
            names = set(tf.getnames())
            self.assertIn("colab-pilot/sidecars/colab_notebook/sidecar.json", names)

        for other_zip in (claude_zip, codex_zip):
            with zipfile.ZipFile(other_zip) as zf:
                self.assertFalse(any(n.startswith("sidecars/") for n in zf.namelist()), f"Unexpected sidecars in {other_zip.name}")

    def test_claude_and_antigravity_packaged_hook_wire_contracts(self) -> None:
        import contextlib
        import io
        import shlex
        from unittest import mock

        claude_cfg = json.loads((PLUGIN_DIR / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
        codex_cfg = json.loads((PLUGIN_DIR / "hooks" / "codex-hooks.json").read_text(encoding="utf-8"))["hooks"]
        agy_cfg = json.loads((PLUGIN_DIR / "hooks.json").read_text(encoding="utf-8"))["colab-pilot"]

        cmds_claude = {
            "SessionStart": claude_cfg["SessionStart"][0]["hooks"][0]["command"],
            "PreToolUse": claude_cfg["PreToolUse"][0]["hooks"][0]["command"],
            "Stop": claude_cfg["Stop"][0]["hooks"][0]["command"],
        }
        cmds_agy = {
            "SessionStart": agy_cfg["SessionStart"][0]["command"],
            "PreToolUse": agy_cfg["PreToolUse"][0]["hooks"][0]["command"],
            "Stop": agy_cfg["Stop"][0]["command"],
        }

        def run_packaged(cmd: str, payload: dict, env_override: dict[str, str], cwd: Path) -> dict:
            res = subprocess.run(
                shlex.split(cmd),
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env=env_override,
                cwd=str(cwd),
                timeout=10,
            )
            self.assertEqual(res.returncode, 0, f"cmd={cmd!r} stderr={res.stderr}")
            return json.loads(res.stdout)

        # 1. Packaged Claude hooks/hooks.json (--client claude)
        sub_root = self.tmp_path / "wire_claude"
        home_dir = sub_root / "home"
        data_dir = sub_root / "data"
        ws_colab = sub_root / "ws-colab"
        ws_unrelated = sub_root / "ws-unrelated"
        for d in (home_dir, data_dir, ws_colab, ws_unrelated):
            d.mkdir(parents=True, exist_ok=True)

        claude_env = {
            k: v
            for k, v in self.env.items()
            if k not in ("CLAUDE_PLUGIN_ROOT", "PLUGIN_ROOT", "CLAUDE_PLUGIN_DATA", "PLUGIN_DATA")
        }
        claude_env["HOME"] = str(home_dir)
        claude_env["PLUGIN_DATA"] = str(data_dir)
        claude_env["CLAUDE_PLUGIN_ROOT"] = str(PLUGIN_DIR)

        sess_file = home_dir / ".config" / "colab-cli" / "sessions.json"
        sess_file.parent.mkdir(parents=True, exist_ok=True)
        sess_file.write_text(
            json.dumps(
                {
                    "other-vm": {"name": "other-vm", "accelerator": "L4", "machine_shape": "STANDARD"},
                    "cc-vm": {"name": "cc-vm", "accelerator": "A100", "machine_shape": "HIGH_MEM"},
                }
            ),
            encoding="utf-8",
        )

        # PreToolUse ordinary Bash -> {}
        self.assertEqual(
            run_packaged(
                cmds_claude["PreToolUse"],
                {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "pwd"}},
                claude_env,
                ws_unrelated,
            ),
            {},
        )

        # PreToolUse denied Bash -> hookSpecificOutput deny
        out_deny = run_packaged(
            cmds_claude["PreToolUse"],
            {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "colab usage"}},
            claude_env,
            ws_unrelated,
        )
        self.assertEqual(set(out_deny.keys()), {"hookSpecificOutput"})
        self.assertEqual(out_deny["hookSpecificOutput"]["hookEventName"], "PreToolUse")
        self.assertEqual(out_deny["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("colab_status", out_deny["hookSpecificOutput"]["permissionDecisionReason"])

        # PreToolUse MCP ownership tracking -> {} and persists ownership
        sid = "sess-claude-1"
        self.assertEqual(
            run_packaged(
                cmds_claude["PreToolUse"],
                {
                    "hook_event_name": "PreToolUse",
                    "session_id": sid,
                    "cwd": str(ws_colab),
                    "tool_name": "mcp__plugin_colab-pilot_pilot__colab_allocate_cascade",
                    "tool_input": {"session": "cc-vm"},
                },
                claude_env,
                ws_colab,
            ),
            {},
        )
        ownership = json.loads((data_dir / "conversation_sessions.json").read_text(encoding="utf-8"))
        self.assertIn("cc-vm", ownership["conversations"][sid]["sessions"])

        # SessionStart silent in unrelated workspace, additionalContext in owning workspace
        self.assertEqual(
            run_packaged(
                cmds_claude["SessionStart"],
                {"hook_event_name": "SessionStart", "session_id": "sess-other", "cwd": str(ws_unrelated), "prompt": "list files"},
                claude_env,
                ws_unrelated,
            ),
            {},
        )
        out_ss_owned = run_packaged(
            cmds_claude["SessionStart"],
            {"hook_event_name": "SessionStart", "session_id": f"{sid}-followup", "cwd": str(ws_colab), "prompt": "resume"},
            claude_env,
            ws_colab,
        )
        self.assertNotIn("injectSteps", out_ss_owned)
        self.assertEqual(out_ss_owned["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("cc-vm", out_ss_owned["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("other-vm", out_ss_owned["hookSpecificOutput"]["additionalContext"])

        # Codex SessionStart in owning workspace also emits additionalContext (no injectSteps)
        codex_ss_cmd = codex_cfg["SessionStart"][0]["hooks"][0]["command"]
        codex_ss_env = dict(claude_env)
        codex_ss_env.pop("CLAUDE_PLUGIN_ROOT", None)
        codex_ss_env["PLUGIN_ROOT"] = str(PLUGIN_DIR)
        out_codex_ss = run_packaged(
            codex_ss_cmd,
            {"hook_event_name": "SessionStart", "session_id": "sess-cx-ss", "cwd": str(ws_colab), "prompt": "resume"},
            codex_ss_env,
            ws_colab,
        )
        self.assertNotIn("injectSteps", out_codex_ss)
        self.assertEqual(out_codex_ss["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("cc-vm", out_codex_ss["hookSpecificOutput"]["additionalContext"])

        # Stop: ordinary / unrelated -> {}
        self.assertEqual(
            run_packaged(
                cmds_claude["Stop"],
                {"hook_event_name": "Stop", "session_id": "sess-other", "cwd": str(ws_unrelated)},
                claude_env,
                ws_unrelated,
            ),
            {},
        )

        # Stop: owned, unleased, non-detached -> {"decision": "block", "reason": ...}
        out_stop_block = run_packaged(
            cmds_claude["Stop"],
            {"hook_event_name": "Stop", "session_id": sid},
            claude_env,
            ws_colab,
        )
        self.assertEqual(set(out_stop_block.keys()), {"decision", "reason"})
        self.assertEqual(out_stop_block["decision"], "block")
        self.assertIn("cc-vm", out_stop_block["reason"])
        self.assertNotIn("other-vm", out_stop_block["reason"])

        # Stop: stop_hook_active=True -> {}
        self.assertEqual(
            run_packaged(
                cmds_claude["Stop"],
                {"hook_event_name": "Stop", "session_id": sid, "stop_hook_active": True},
                claude_env,
                ws_colab,
            ),
            {},
        )

        # Stop: detached job exempts session -> {}
        det_path = data_dir / "detached_jobs.json"
        det_path.write_text(json.dumps({"job-1": {"session": "cc-vm", "state": "running"}}), encoding="utf-8")
        self.assertEqual(
            run_packaged(cmds_claude["Stop"], {"hook_event_name": "Stop", "session_id": sid}, claude_env, ws_colab),
            {},
        )
        det_path.unlink()

        # Stop: active keep-warm lease exempts session -> {}
        mcp = _load_module("colab_mcp_server_hook_test", SCRIPTS_DIR / "colab_mcp_server.py")
        mcp.tool_colab_keep_warm(data_dir, {"session": "cc-vm", "minutes": 15, "reason": "test lease"})

        def _cleanup_sub_daemon(dd: Path = data_dir) -> None:
            kd = dd / "keepalive_daemon.json"
            if not kd.is_file():
                return
            try:
                pid = json.loads(kd.read_text(encoding="utf-8")).get("pid")
                if isinstance(pid, int) and pid > 0:
                    os.kill(pid, 15)
            except Exception:
                pass

        self.addCleanup(_cleanup_sub_daemon)
        self.assertEqual(
            run_packaged(cmds_claude["Stop"], {"hook_event_name": "Stop", "session_id": sid}, claude_env, ws_colab),
            {},
        )

        # 2. Packaged Antigravity hooks.json (--client antigravity)
        agy_sess = self.home_dir / ".config" / "colab-cli" / "sessions.json"
        agy_sess.parent.mkdir(parents=True, exist_ok=True)
        agy_sess.write_text(json.dumps({"agy-vm": {"name": "agy-vm", "accelerator": "A100", "machine_shape": "HIGH_MEM"}}))
        ws_agy = self.tmp_path / "ws_agy"
        ws_agy.mkdir(parents=True, exist_ok=True)
        self.assertEqual(
            run_packaged(cmds_agy["PreToolUse"], {"toolCall": {"name": "run_command", "args": {"CommandLine": "pwd"}}}, self.env, PLUGIN_DIR),
            {"decision": "allow"},
        )
        agy_deny = run_packaged(
            cmds_agy["PreToolUse"],
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "colab usage"}}},
            self.env,
            PLUGIN_DIR,
        )
        self.assertEqual(agy_deny.get("decision"), "deny")
        self.assertIn("colab_status", agy_deny.get("reason", ""))
        self.assertEqual(
            run_packaged(
                cmds_agy["PreToolUse"],
                {
                    "conversationId": "conv-agy-pkg",
                    "workspacePaths": [str(ws_agy)],
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {"ServerName": '"colab-pilot_pilot"', "ToolName": '"colab_allocate_cascade"', "Arguments": json.dumps({"session": "agy-vm"})},
                    },
                },
                self.env,
                PLUGIN_DIR,
            ),
            {"decision": "allow"},
        )
        agy_ss = run_packaged(
            cmds_agy["SessionStart"],
            {"conversationId": "conv-agy-pkg2", "workspacePaths": [str(ws_agy)], "lastUserInput": "continue"},
            self.env,
            PLUGIN_DIR,
        )
        self.assertIn("injectSteps", agy_ss)
        self.assertEqual(
            run_packaged(
                cmds_agy["Stop"],
                {"conversationId": "conv-agy-pkg", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False},
                self.env,
                PLUGIN_DIR,
            ).get("decision"),
            "continue",
        )
        self.assertEqual(
            run_packaged(
                cmds_agy["Stop"],
                {"conversationId": "conv-agy-unrelated", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "continuationActive": False},
                self.env,
                PLUGIN_DIR,
            ),
            {"decision": "stop"},
        )

        # 3. main() exception fallback for claude, codex, and antigravity
        hooks_mod = _load_module("colab_hooks_fallback_test", SCRIPTS_DIR / "colab_hooks.py")
        with mock.patch.object(hooks_mod, "handle_pre_tool_use", side_effect=RuntimeError("boom")), mock.patch.object(
            hooks_mod, "handle_stop", side_effect=RuntimeError("boom")
        ):
            for argv, expected in (
                (["colab_hooks.py", "pre-tool-use", "--client", "codex"], {}),
                (["colab_hooks.py", "stop", "--client", "codex"], {}),
                (["colab_hooks.py", "pre-tool-use", "--client", "claude"], {}),
                (["colab_hooks.py", "stop", "--client", "claude"], {}),
                (["colab_hooks.py", "pre-tool-use", "--client", "antigravity"], {"decision": "allow"}),
                (["colab_hooks.py", "stop", "--client", "antigravity"], {"decision": "stop"}),
            ):
                buf = io.StringIO()
                with mock.patch.object(sys, "argv", argv), mock.patch.object(sys, "stdin", io.StringIO("{}")), contextlib.redirect_stdout(buf):
                    rc = hooks_mod.main()
                self.assertEqual(rc, 0)
                self.assertEqual(json.loads(buf.getvalue()), expected, f"argv={argv!r}")


if __name__ == "__main__":
    unittest.main()
