---
name: antigravity-to-codex
description: Dispatch tasks to live Codex Desktop sessions from Antigravity and sync progress, replies, and manual updates.
---

# Antigravity to Codex

1. Use `list_codex_threads` to find the requested thread. Pass `cwd_filter` when helpful. Check `cwd` and `sandbox_policy` before sending a write task, and tell the user if the selected thread is read-only.
2. Call `dispatch_to_codex_desktop` with `thread_id` and `message`. The default prefix is `【AGY】`. Use `wait_seconds=0` to return after CLI submission, which has a 30-second timeout.
3. Continue `queued`, `running`, `queued_waiting`, `submission_unknown`, and `already_dispatched` receipts with `read_codex_thread_status`. Pass `thread_id`, `replay_from`, `file_dev`, `file_ino`, `dispatch_id`, and any known `target_turn_id` (from `turn.turn_id` if available). Use positive `wait_seconds` to keep waiting in segments of up to 170 seconds.
   - For `unobserved`, check from `replay_from=0`. For `missing_rollout`, wait briefly and confirm the thread still exists.
   - Report `turn.final_message`, relevant tool activity, manual steering, separate desktop turns, and any aborted status or resume warning. Confirm before resubmitting an aborted task.
   - To sync manual desktop turns, call `read_codex_thread_status` with `thread_id` and `last_turns=3`.

## Open a new desktop thread

Create a local thread with `--thread-source vscode`. Set `CODEX_BIN` to a CLI that passes `codex queue --help`. Check `CODEX_CLI_PATH`, `/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex`, `${CODEX_HOME:-~/.codex}/packages/app-server-daemon/current/bin/codex`, or `PATH`. Set `CODEX_SANDBOX` to `workspace-write` for authorized project edits.

```bash
CODEX_BIN="<path to Codex CLI>"
CODEX_SANDBOX=read-only
"$CODEX_BIN" exec --thread-source vscode -C "<workdir>" -s "$CODEX_SANDBOX" \
  -c model_reasoning_effort=low --skip-git-repo-check --json \
  "【AGY】 初始化会话：请简短确认已就绪。"
```

Run `open "codex://threads/<thread_id>"` with the thread ID from the JSON output, then dispatch through MCP. A managed desktop profile can apply its own permissions, so check the active profile before dispatching edits.
