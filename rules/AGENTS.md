# Antigravity to Codex Collaboration

Use the `antigravity-to-codex_bridge` MCP tools to delegate work to a live Codex Desktop session or sync its progress.

- If no thread ID is given, use `list_codex_threads` and check the selected thread’s `cwd` and `sandbox_policy`. Tell the user if a write task targets a read-only thread.
- Use `dispatch_to_codex_desktop` to submit the task. Keep the default prefix and wait unless the user asks to change them.
- For `queued`, `running`, `queued_waiting`, `submission_unknown`, or `already_dispatched`, continue the existing dispatch with `read_codex_thread_status`. Pass the receipt’s `replay_from`, `file_dev`, `file_ino`, `dispatch_id`, and any known `target_turn_id`. Each call has a 170-second budget.
- Report manual steering, separate desktop turns, and aborted turns. To catch up on manual chat, call `read_codex_thread_status` with `thread_id` and `last_turns=3`.
- If the user asks for a new desktop thread, follow the `antigravity-to-codex` skill.
