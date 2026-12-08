# Colab Pilot Guardrails

- **MCP-only Colab & Drive orchestration**: Use the 17 `colab_*` MCP tools instead of raw `colab` CLI or Colab-scoped `rclone` shell commands (which `PreToolUse` denies by default; set `COLAB_ALLOW_RAW_CLI=1` only when explicitly debugging). Never invoke TTY-blocking `colab drivemount`, `colab auth`, `colab pay`, bare `colab repl`, or bare `colab ssh`.
- **Zero-waste Compute Unit (CU) discipline**: Never rent a GPU VM while running CPU-only extraction (`ffmpeg`) or slow multi-GB uploads. Validate archives and manifests locally first, and stage `>24 MiB` inputs to Google Drive at `0.00 CU` via `colab_smart_transfer(direction="upload", mode="drive_stage")` before calling `colab_allocate_cascade`.
- **Never rely on long-lived WebSockets**: Launch runs >2 minutes via `colab_launch_detached` and monitor via `colab_poll_job` (pure HTTP REST `/api/contents` + rolling `tail.txt` + post-teardown Drive fallback) or `colab_watch`.
- **Hardware & OOM safety**:
  - Verify `bf16_supported` before using `torch.bfloat16` (`T4` lacks native BF16).
  - Set `DataLoader(num_workers=0)` when datasets are preloaded in System RAM to avoid Linux fork OOM-killer crashes.
  - Call `colab_reset_vram` to clear `sys.last_traceback` and IPython `Out` references before retrying after a CUDA OOM or cell exception.
  - On short runs, guard EMA decay with warmup (`decay = min(0.9995, (1 + step) / (10 + step))`).
- **Zero-orphan guarantee**: Confirm `Active assignments: 0` (`0.00/hr`) via `colab_stop_all` or `colab_status` before finishing unless the session holds an explicit `colab_keep_warm` lease.
- **Live Session Notebook & Sidecar**: Every allocated Colab session maintains an nbformat v4.5 `.ipynb` notebook (`${PLUGIN_DATA}/notebooks/<session>.ipynb`, synced to `/content/<session>.ipynb`) visualized interactively in the **Colab Notebook** sidecar panel (`sidecar://colab-pilot/colab_notebook/`).

## MCP Parameter Cheat Sheet (Strict Schema — Unknown Keys Fail Loudly)

- `colab_status`: `include_telemetry`, `reconcile_orphans`, `unassign_orphans`, `adopt_orphan_as`, `refresh_tokens`, `force_refresh`
- `colab_dashboard`: `ultra_monthly_cu`, `budget_fraction`, `force_refresh` (interactive UI)
- `colab_allocate_cascade`: `session*`, `tiers` (or `prefer_gpus`), `high_mem`, `per_tier_timeout_seconds`, `require_bf16`, `keep_warm_minutes`, `max_wall_seconds` (`<=240`, auto-async past `150s`), `async_allocate`
- `colab_bootstrap`: `session*`, `apt_packages`, `pip_packages`, `rclone_config`, `forward_env_keys`, `drive_pulls` (`[{source, dest, extract, extract_dir, exclude}]`), `post_commands`, `verify_bins`, `detached`
- `colab_mount_rclone`: `session*`, `mode` (`config_only` default | `random_seek` | `streaming`), `remote_name`, `mount_point`, `rclone_conf`, `forward_env_keys`
- `colab_smart_transfer`: `direction*` (`upload` | `download` | `drive_to_vm` | `vm_to_drive` | `drive_to_local` | `drive_ls`), `session`, `sessions`, `local_path`, `remote_path`, `paths`, `py_compile`, `files`, `remote_glob`, `mode` (`auto` | `drive_stage` | `drive_pull` | `chunked` | `direct` | `code_bundle`), `drive_source`, `drive_dest`, `drive_cache_path`, `include`, `exclude`, `extract_archives`, `extract_dir`, `async_transfer`
- `colab_fs`: `session*`, `action*` (`ls` | `stat` | `read_text` | `read_tail` | `read_json` | `mkdir` | `rm` | `glob`), `path`, `pattern`, `tail_lines`, `max_bytes`, `recursive`
- `colab_launch_detached`: `session*`, `script_path` | `remote_script_path` | `inline_script` | `watch_drive`, `script_type` (`python` | `bash`), `setup_commands`, `cwd`, `log_path`, `args`, `env`, `job_id`, `kill_existing_pattern`, `kill_pids`, `clean_globs`, `auto_stop_vm`, `sync_dir`, `drive_sync_dest`, `sync_include`, `sync_interval_sec`
- `colab_poll_job`: `job_id`, `session`, `log_path`, `pid`, `process_pattern`, `artifacts_dir`, `tail_lines`
- `colab_exec`: `session*`, `command` | `python_code`, `cwd`, `env`, `kill_pids`, `kill_pattern`, `clean_globs`, `runner` (`auto` | `ssh` | `kernel`), `timeout_seconds` (`<=120`)
- `colab_watch`: `action*` (`start` | `status` | `stop`), `watch_id`, `session`, `job_id`, `log_path`, `drive_watch_path`, `drive_expected_glob`, `done_marker`, `poll_sec`, `max_stall_sec`, `max_runtime_sec`, `auto_stop_vm`, `alarm_on_finish`, `alarm_on_error`
- `colab_shard_run`: `action` (`start` | `status` | `stop`), `shard_job_id`, `script_path`, `workers`, `prefix`, `gpu`, `rclone_conf`, `env`, `remote_output`, `out_dir`, `merge_tar`, `timeout_sec`, `keep`
- `colab_session_control`: `action*` (`restart_kernel` | `get_web_url` | `adopt_orphan` | `refresh_tokens`), `session`, `endpoint`, `accelerator`, `machine_shape`
- `colab_reset_vram`: `session*`, `drop_globals` | `colab_keep_warm`: `session*`, `minutes`, `clear`, `reason` | `colab_stop_all`: `session` | `colab_wakeup_alarm`: `action*`, `phrase`, `ramp_seconds`
