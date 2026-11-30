# Colab Pilot

Zero-waste Google Colab orchestration for Antigravity, Claude Code, and Codex: 17 MCP tools, BF16 GPU and TPU cascade provisioning, 0-CU Google Drive pre-staging, WebSocket-proof detached jobs, scoped Compute Unit leak guardrails, parallel CPU/GPU sharding, and a live SEP-1865 MCP App dashboard.

## Install

- **Antigravity**:
  ```sh
  agy plugin install https://github.com/swack-tools/colab-pilot-ai-plugin/tree/main/plugins/colab-pilot
  ```
- **Claude Code / Claude Desktop**:
  ```sh
  /plugin install colab-pilot --marketplace swack-tools/ai-plugin-marketplace
  ```
- **Codex**: Add `https://github.com/swack-tools/ai-plugin-marketplace.git` and install `colab-pilot@swack-tools-community`.

## Components

- **MCP Server (`pilot`, 17 tools)**:
  - `colab_dashboard` & `colab_status`: Interactive SEP-1865 MCP App UI (`ui://colab-pilot/dashboard.html`) and lightweight text status showing live CU balance, burn rate, one-fifth monthly Ultra budget guardrail, HTTP REST telemetry, allocations, shards, watchdogs, detached jobs, and alarm state.
  - `colab_allocate_cascade`: Negotiates GPU or TPU tiers (`A100-highmem -> A100 -> G4 -> L4`, `V5E1`, `V6E1`), verifies BF16 support, probes VRAM/System RAM/NVENC, and hands off asynchronously past 150s up to 240s.
  - `colab_bootstrap` & `colab_mount_rclone`: Declarative VM provisioning (`apt`/`pip`, Drive pulls, binary verification) and headless `rclone` setup (`config_only` default or `random_seek`/`streaming` FUSE mounts with `fusermount3`).
  - `colab_smart_transfer` & `colab_fs`: 3-way workstation/Drive/VM transfer hub (`upload`, `download`, `drive_to_vm`, `vm_to_drive`, `drive_to_local`, `drive_ls`, `code_bundle`) and pure HTTP REST `/api/contents` filesystem operations with zero WebSockets.
  - `colab_launch_detached`, `colab_poll_job`, `colab_exec`, `colab_watch`, `colab_shard_run`: `nohup` detached execution with rolling `tail.txt` logs, Drive fallback polling, bounded commands with smart SSH failover, background stall/artifact watchdogs, and parallel worker sharding.
  - `colab_session_control`, `colab_reset_vram`, `colab_keep_warm`, `colab_stop_all`, `colab_wakeup_alarm`: Kernel restarts, orphan adoption, token refresh, zombie VRAM cleanup, timed keep-warm leases, `0.00/hr` teardown verification, and escalating macOS speech + chirp wakeup alarm.
- **Custom Agent (`colab-operator`)**: Autonomous Colab SRE executing the 6-phase zero-waste protocol.
- **Scoped Lifecycle Hooks (`hooks.json` & `hooks/hooks.json`)**:
  - `SessionStart`: Injects active session summary only when the prompt mentions Colab or the workspace owns an active session.
  - `PreToolUse`: Tracks per-conversation Colab session ownership and blocks TTY-hanging `colab` commands, raw `colab` command-line calls, Colab-scoped `rclone` calls, invalid `--gpu` tiers, and `>30 MiB` direct `colab upload`.
  - `Stop`: Blocks turn end only when an unleased Colab VM owned by the current conversation remains active with no detached job.
- **Slash Commands / Skills**: `/colab-pilot`, `/colab-train`, `/colab-shard-cpu`, `/colab-watch`.
- **Always-On Rules (`rules/AGENTS.md`)**: Enforces MCP-only orchestration, 0-CU staging, `num_workers=0` for RAM-cached datasets, BF16 checks, and zero-orphan teardown.
