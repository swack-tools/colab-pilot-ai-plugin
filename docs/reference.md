# Colab Pilot reference

## MCP tools

The bundled `pilot` MCP server exposes 17 tools with strict parameter validation. See the [complete technical reference](https://colab.ai.swacktech.com/reference.html) for input parameters, return schemas, and architecture details.

| Tool | Title | Description |
| :--- | :--- | :--- |
| `colab_dashboard` | Open Colab Pilot dashboard | Open the interactive dashboard showing Compute Unit balance, burn rate, one-fifth monthly budget guardrail, active sessions, live GPU, VRAM, system RAM, disk, and CPU telemetry, and detached jobs. |
| `colab_status` | Check lightweight Colab status | Return text-only Compute Unit balance, active sessions, orphan reconciliation, detached jobs, transfers, leases, and optional telemetry without opening the dashboard UI. |
| `colab_allocate_cascade` | Allocate GPU or TPU cascade | Try GPU or TPU tiers in priority order with orphan cleanup, BF16 verification, hardware probing, and up to a 240-second budget through automatic 150-second asynchronous handoff. |
| `colab_mount_rclone` | Configure or mount rclone Drive | Configure rclone headlessly on a Colab VM (`config_only` default, or optional `random_seek` and `streaming` mounts with `fusermount3` support) and forward environment secrets. |
| `colab_smart_transfer` | Transfer files across workstation, Drive, and VMs | Move single or batch files across workstation, Google Drive, and Colab VMs using `upload`, `download`, `drive_to_vm`, `vm_to_drive`, `drive_to_local`, `drive_ls`, `remote_glob`, and multi-VM `code_bundle`. |
| `colab_fs` | Run REST filesystem operations | Perform fast HTTP REST filesystem actions (`ls`, `stat`, `read_text`, `read_tail`, `read_json`, `mkdir`, `rm`, and `glob`) on a Colab VM without WebSockets. |
| `colab_bootstrap` | Bootstrap Colab VM environment | Provision a Colab VM declaratively with apt and pip packages, rclone configuration, forwarded secrets, Drive archive pulls, post commands, and binary verification. |
| `colab_launch_detached` | Launch detached job or Drive watcher | Launch a local, remote, or inline Python or Bash script (or a `watch_drive` consumer daemon) detached with nohup, `setup_commands`, rolling `tail.txt` logs, Drive checkpoint mirroring, and runtime keepalive. |
| `colab_poll_job` | Poll detached job or background task | Poll a detached Colab job (REST status JSON, rolling `tail.txt`, and post-teardown Drive fallback), transfer, allocation, shard run, watchdog, or ad-hoc process and log path. |
| `colab_exec` | Run bounded remote command | Execute a bounded one-shot shell command or Python snippet on a Colab VM with smart SSH routing, automatic WebSocket-drop failover, and safe process or glob cleanup. |
| `colab_watch` | Control background job watchdog | Start, inspect, or stop an active stall, error, VM-reachability, or Drive-artifact watchdog with optional wakeup alarm and automatic session stop. |
| `colab_shard_run` | Run parallel Colab shards | Launch, inspect, or stop isolated parallel CPU or GPU Colab shard workers with automatic output download, tar and manifest merge, and guaranteed VM teardown. |
| `colab_session_control` | Control Colab session lifecycle | Restart a Jupyter kernel over REST, resolve a session web URL, adopt an untracked server orphan, or refresh runtime proxy tokens. |
| `colab_reset_vram` | Reset zombie VRAM | Clear tracebacks, IPython caches, and CUDA memory inside the Jupyter kernel after a failed cell. |
| `colab_keep_warm` | Register keep-warm lease | Register or clear a timed keep-warm lease for an active Colab session. |
| `colab_stop_all` | Stop Colab sessions | Stop one named session or all active sessions and return verified Compute Unit usage. |
| `colab_wakeup_alarm` | Control wakeup alarm | Start, stop, inspect, or test the escalating macOS wakeup alarm. |

## Lifecycle hooks

- **SessionStart**: Summarizes active Colab sessions and Compute Unit burn rate only when the initial prompt mentions Colab or the current workspace owns an active session.
- **PreToolUse**: Tracks per-conversation Colab session ownership and blocks interactive TTY `colab` commands, raw `colab` command-line calls, and Colab-scoped `rclone` transfers or listings by default (with `COLAB_ALLOW_RAW_CLI=1` opt-out), redirecting each call to the matching MCP tool.
- **Stop**: Prevents ending a turn while an unleased Colab VM owned by the current conversation remains allocated with no running detached job.
