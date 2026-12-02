<p align="center">
  <img src="assets/logo.png" alt="Antigravity to Codex Logo" width="96" height="96" />
</p>

# Antigravity to Codex

English | [简体中文](README.zh-CN.md)

An Antigravity plugin that sends tasks to your open Codex Desktop sessions and brings the results back.

- Reuse the thread’s context and working directory, and watch progress live in Codex Desktop.
- Steer, approve, or stop a task from the desktop window.
- Continue waiting for long tasks and sync manual desktop turns back to Antigravity.

```mermaid
flowchart LR
    A[Antigravity] -->|MCP| B[Local bridge]
    B -->|codex queue| C[Codex Desktop]
    C --> D[Session log]
    D -->|Read-only| B
    B -->|Status and reply| A
```

## Requirements

- macOS with Antigravity and Codex Desktop
- A Codex CLI with `codex queue` support. Check with `codex queue --help`.
- Python 3.10+ with no third-party packages

## Install

```bash
git clone https://github.com/Yuufang/antigravity-to-codex.git
cd antigravity-to-codex
python3 install.py install
```

Ask Antigravity to “List my recent Codex Desktop threads.” After an upgrade, reload the plugin by toggling it off and on in **Customizations → Plugins**.

```bash
python3 install.py status
python3 install.py uninstall
```

Upgrades keep your custom environment settings. Uninstall removes the managed plugin files and preserves files you added.

Tasks use the target Codex Desktop thread’s permissions and model, so for code edits choose a writable permission profile in that thread’s bottom bar (where you can also switch models) or set `sandbox_mode = "workspace-write"` under **Settings → Configuration → Open config.toml**.

## MCP tools

| Tool | What it does | Full name length |
| --- | --- | ---: |
| `list_codex_threads` | Lists recent local Codex threads | 50 |
| `dispatch_to_codex_desktop` | Queues a task in a thread and returns its result or a receipt | 57 |
| `read_codex_thread_status` | Continues from a receipt or syncs recent turns | 56 |

The full names use `mcp_antigravity-to-codex_bridge_` and fit within the 64-character limit. Tool responses can carry session content and activity summaries into Antigravity.

## Configuration

Edit `mcpServers.bridge.env` in `~/.gemini/config/plugins/antigravity-to-codex/mcp_config.json`.

- `ANTIGRAVITY_TO_CODEX_WAIT_SECONDS` defaults to `180`. Each call has a 170-second budget. Use the receipt to continue waiting. Pass `wait_seconds=0` to return after submission.
- `ANTIGRAVITY_TO_CODEX_PREFIX` defaults to `【AGY】`. Set it to an empty string to omit the prefix.
- Set `CODEX_CLI_PATH` or `CODEX_HOME` for a custom CLI or session directory.

## Tests

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -v
```
