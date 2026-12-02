#!/usr/bin/env python3
"""Zero-dependency stdio MCP server bridging Antigravity to live Codex Desktop threads."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from typing import Any
from uuid import UUID, uuid4


SERVER_NAME = "antigravity-to-codex"
SERVER_VERSION = "1.0.0"
POLL_INTERVAL_SECONDS = 0.25
MAX_WAIT_SECONDS = 900
# Leave time to return a receipt before Antigravity's 180s MCP timeout.
HOST_SAFE_SINGLE_CALL_SECONDS = 170
CLI_SUBMIT_TIMEOUT_SECONDS = 30
QUEUED_RE = re.compile(r"Queued message\s+(\S+)\s+for thread\s+(\S+?)\.?(?:\s|$)")
DISPATCH_MARKER_PREFIX = "[agy-dispatch:"
DISPATCH_MARKER_RE = re.compile(
    r"\[agy-dispatch:([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\]"
)
MAX_RECENT_DISPATCHES = 200
_CODEX_QUEUE_CAPABILITY_CACHE: dict[tuple[str, int, int], bool] = {}
_RECENT_DISPATCHES: dict[tuple[str, str], dict[str, Any]] = {}


def _load_default_wait_seconds() -> int:
    raw = (os.environ.get("ANTIGRAVITY_TO_CODEX_WAIT_SECONDS") or "180").strip()
    try:
        val = int(raw)
    except ValueError:
        sys.stderr.write(
            f"[{SERVER_NAME}] invalid wait_seconds env value {raw!r}; falling back to 180.\n"
        )
        sys.stderr.flush()
        return 180
    return max(0, min(MAX_WAIT_SECONDS, val))


CODEX_HOME = Path(os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex")).resolve()
DEFAULT_WAIT_SECONDS = _load_default_wait_seconds()
DEFAULT_PREFIX = os.environ.get("ANTIGRAVITY_TO_CODEX_PREFIX", "【AGY】")


def _parse_bool(value: Any, default: bool, field_name: str) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise ValueError(f"{field_name} must be a boolean.")


def _parse_int(value: Any, default: int, field_name: str, *, minimum: int | None = None, maximum: int | None = None) -> int:
    if value is None:
        result = default
    elif isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer.")
    else:
        result = value
    if minimum is not None:
        result = max(minimum, result)
    if maximum is not None:
        result = min(maximum, result)
    return result


def _parse_optional_int(value: Any, field_name: str, *, minimum: int | None = None) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer.")
    if minimum is not None and value < minimum:
        raise ValueError(f"{field_name} must be >= {minimum}.")
    return value


def _parse_str(value: Any, default: str, field_name: str) -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string.")
    return value


def _effective_wait_budget(wait_seconds: int) -> int:
    return max(0, min(wait_seconds, HOST_SAFE_SINGLE_CALL_SECONDS))


def _codex_supports_queue(binary_path: str) -> bool:
    try:
        st = Path(binary_path).stat()
        cache_key = (binary_path, st.st_mtime_ns, st.st_size)
    except OSError:
        return False
    cached = _CODEX_QUEUE_CAPABILITY_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        proc = subprocess.run(
            [binary_path, "queue", "--help"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        supported = proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        supported = False
    _CODEX_QUEUE_CAPABILITY_CACHE[cache_key] = supported
    return supported


def _find_codex_bin() -> str:
    raw_candidates = [
        os.environ.get("CODEX_CLI_PATH", "").strip(),
        "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
        str(CODEX_HOME / "packages/app-server-daemon/current/bin/codex"),
        shutil.which("codex") or "",
    ]
    seen: set[str] = set()
    executables_without_queue: list[str] = []
    for path in raw_candidates:
        if not path or path in seen:
            continue
        seen.add(path)
        if Path(path).is_file() and os.access(path, os.X_OK):
            if _codex_supports_queue(path):
                return path
            executables_without_queue.append(path)
    if executables_without_queue:
        found = ", ".join(executables_without_queue)
        raise RuntimeError(
            f"Found codex CLI ({found}), but none support `codex queue`. "
            "Update ChatGPT/Codex Desktop or point CODEX_CLI_PATH to a build with `codex queue` support."
        )
    raise FileNotFoundError(
        f"Could not locate codex CLI binary. Checked CODEX_CLI_PATH, ChatGPT.app, {CODEX_HOME}/packages/app-server-daemon, and PATH."
    )


def _db_has_threads_table(db_path: Path) -> bool:
    try:
        with closing(_connect_ro(db_path)) as con:
            cols = {row[1] for row in con.execute("PRAGMA table_info(threads)").fetchall()}
            return "id" in cols
    except sqlite3.Error:
        return False


def _find_state_db() -> Path | None:
    dbs = []
    for p in CODEX_HOME.glob("state_*.sqlite"):
        if not p.is_file():
            continue
        try:
            st = p.stat()
            dbs.append((st.st_mtime, p))
        except OSError:
            continue
    if not dbs:
        return None
    dbs.sort(key=lambda item: item[0], reverse=True)
    for _, candidate in dbs:
        if _db_has_threads_table(candidate):
            return candidate
    return None


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    uri = db_path.as_uri()
    return sqlite3.connect(f"{uri}?mode=ro", uri=True, timeout=5.0)


def _format_ts(ts: Any) -> str:
    if ts is None or ts == 0:
        return ""
    try:
        val = float(ts)
        if val > 1e12:
            val /= 1000.0
        return datetime.fromtimestamp(val, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts)


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def _safe_json(value: Any) -> Any:
    if isinstance(value, str):
        s = value.strip()
        if (s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]")):
            try:
                return json.loads(s)
            except ValueError:
                return value
    return value


def _extract_sandbox_from_row(raw_policy: Any) -> str:
    parsed = _safe_json(raw_policy)
    if isinstance(parsed, dict):
        return str(parsed.get("type") or parsed.get("mode") or json.dumps(parsed, ensure_ascii=False))
    return str(raw_policy or "")


def _build_thread_record(item: dict[str, Any]) -> dict[str, Any]:
    rollout_path = str(item.get("rollout_path") or "")
    rollout_file = Path(rollout_path) if rollout_path else None
    mtime = None
    if rollout_file and rollout_file.is_file():
        try:
            mtime = rollout_file.stat().st_mtime
        except OSError:
            mtime = None
    updated_raw = max(
        [
            v
            for v in (mtime, item.get("updated_at"), item.get("recency_at"), item.get("created_at"))
            if isinstance(v, (int, float))
        ],
        default=item.get("updated_at") or item.get("created_at"),
    )
    preview = (
        str(item.get("title") or "").strip()
        or str(item.get("name") or "").strip()
        or str(item.get("preview") or "").strip()
        or str(item.get("first_user_message") or "").strip()
    )
    return {
        "thread_id": item.get("id", ""),
        "name": item.get("name", "") or "",
        "title": preview[:160],
        "cwd": item.get("cwd", ""),
        "model": item.get("model", "") or "",
        "reasoning_effort": item.get("reasoning_effort", "") or "",
        "source": item.get("source", "") or "",
        "thread_source": item.get("thread_source", "") or "",
        "sandbox_policy": _extract_sandbox_from_row(item.get("sandbox_policy")),
        "sandbox_source": "thread_db",
        "approval_mode": item.get("approval_mode", "") or "",
        "archived": bool(item.get("archived", 0)),
        "updated_at": _format_ts(updated_raw),
        "rollout_path": rollout_path,
    }


def _query_threads(
    db_path: Path,
    *,
    limit: int = 10,
    cwd_filter: str = "",
    include_archived: bool = False,
    exact_id: str = "",
    exact_name: str = "",
) -> list[dict[str, Any]]:
    wanted = [
        "id",
        "rollout_path",
        "created_at",
        "updated_at",
        "recency_at",
        "source",
        "thread_source",
        "cwd",
        "title",
        "name",
        "preview",
        "first_user_message",
        "sandbox_policy",
        "approval_mode",
        "model",
        "reasoning_effort",
        "archived",
    ]
    with closing(_connect_ro(db_path)) as con:
        cols = {row[1] for row in con.execute("PRAGMA table_info(threads)").fetchall()}
        selected = [c for c in wanted if c in cols]
        if "id" not in selected:
            return []

        where_clauses = []
        params: list[Any] = []
        if exact_id:
            where_clauses.append("id = ?")
            params.append(exact_id)
        elif exact_name:
            if "name" not in cols:
                return []
            where_clauses.append("name = ?")
            params.append(exact_name)
        else:
            if "source" in cols:
                where_clauses.append("source NOT LIKE '{\"subagent\"%'")
            if not include_archived and "archived" in cols:
                where_clauses.append("COALESCE(archived, 0) = 0")
            if cwd_filter and "cwd" in cols:
                where_clauses.append("LOWER(cwd) LIKE ?")
                params.append(f"%{cwd_filter.lower()}%")

        order_candidates = [c for c in ("recency_at", "updated_at", "created_at") if c in cols]
        if len(order_candidates) > 1:
            order_col = f"COALESCE({', '.join(order_candidates)})"
        elif len(order_candidates) == 1:
            order_col = order_candidates[0]
        else:
            order_col = "rowid"
        sql = f"SELECT {', '.join(selected)} FROM threads"
        if where_clauses:
            sql += " WHERE " + " AND ".join(where_clauses)
        sql += f" ORDER BY {order_col} DESC LIMIT ?"
        params.append(max(1, min(50, limit)))

        rows = con.execute(sql, params).fetchall()

    return [_build_thread_record(dict(zip(selected, row))) for row in rows]


def _resolve_thread(thread_ref: str, *, allow_archived: bool = True) -> dict[str, Any]:
    """Resolve a thread reference uniquely: exact UUID/id first, then unique exact name."""
    db_path = _find_state_db()
    if db_path is None:
        raise FileNotFoundError(
            f"No readable Codex state database (state_*.sqlite with a threads table) found under {CODEX_HOME}. "
            "Verify CODEX_HOME or open Codex Desktop at least once."
        )
    by_id = _query_threads(db_path, limit=2, exact_id=thread_ref)
    if by_id:
        thread = by_id[0]
    else:
        by_name = _query_threads(db_path, limit=10, exact_name=thread_ref)
        if not allow_archived:
            active = [t for t in by_name if not t["archived"]]
            if active:
                by_name = active
        if not by_name:
            raise ValueError(f"Thread not found in local Codex state database: {thread_ref}")
        if len(by_name) > 1:
            candidates = ", ".join(f"{t['thread_id']} ({t['cwd']})" for t in by_name[:5])
            raise ValueError(f"Ambiguous thread name {thread_ref!r}; specify an exact thread UUID. Candidates: {candidates}")
        thread = by_name[0]

    if not allow_archived and thread.get("archived"):
        raise ValueError(
            f"Target thread {thread['thread_id']} is archived. Unarchive it in Codex Desktop or pick an active thread before dispatching."
        )
    return thread


def _attach_dispatch_marker(message: str, dispatch_id: str) -> tuple[str, str]:
    normalized_uuid = str(UUID(dispatch_id))
    marker = f"{DISPATCH_MARKER_PREFIX}{normalized_uuid}]"
    lines = _normalize_newlines(message).splitlines()
    if lines and lines[-1].strip() == marker:
        return message, marker
    return f"{message}\n\n{marker}", marker


def _extract_user_text(payload: dict[str, Any]) -> str:
    content = payload.get("content")
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                txt = block.get("text")
                if isinstance(txt, str) and txt:
                    parts.append(txt)
        if parts:
            return "\n".join(parts)
    item = payload.get("item")
    if isinstance(item, dict) and item.get("type") == "UserMessage":
        parts = [
            b.get("text", "")
            for b in (item.get("content") or [])
            if isinstance(b, dict) and isinstance(b.get("text"), str)
        ]
        if parts:
            return "\n".join(parts)
    return ""


def _extract_agent_text(payload: dict[str, Any]) -> tuple[str, str]:
    item = payload.get("item")
    if isinstance(item, dict) and item.get("type") == "AgentMessage":
        phase = str(item.get("phase") or "")
        parts = [
            b.get("text", "")
            for b in (item.get("content") or [])
            if isinstance(b, dict) and isinstance(b.get("text"), str)
        ]
        return "\n".join(parts), phase
    return "", ""


def _format_duration_obj(dur: Any) -> int | None:
    if isinstance(dur, dict):
        secs = dur.get("secs")
        nanos = dur.get("nanos", 0)
        if isinstance(secs, (int, float)) and isinstance(nanos, (int, float)):
            return int(secs * 1000 + nanos / 1_000_000)
    return None


def _summarize_command_item(item: dict[str, Any]) -> dict[str, Any]:
    cmd = item.get("command")
    if isinstance(cmd, list):
        cmd_str = " ".join(str(x) for x in cmd)
    else:
        cmd_str = str(cmd or "")
    parsed = item.get("parsed_cmd")
    if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict) and parsed[0].get("cmd"):
        cmd_str = str(parsed[0]["cmd"])
    return {
        "kind": "command",
        "id": str(item.get("id") or ""),
        "command": cmd_str[:160],
        "status": str(item.get("status") or ""),
        "exit_code": item.get("exit_code"),
        "duration_ms": _format_duration_obj(item.get("duration")),
    }


def _summarize_mcp_item(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": "mcp",
        "id": str(item.get("id") or ""),
        "server": str(item.get("server") or ""),
        "tool": str(item.get("tool") or ""),
        "status": str(item.get("status") or ""),
        "duration_ms": _format_duration_obj(item.get("duration")),
    }


def _summarize_file_change_item(item: dict[str, Any]) -> dict[str, Any]:
    changes = item.get("changes")
    paths = []
    if isinstance(changes, list):
        for ch in changes[:10]:
            if isinstance(ch, dict):
                p = ch.get("path") or ch.get("file_path") or ""
                if p:
                    paths.append(str(p))
    return {
        "kind": "file_change",
        "id": str(item.get("id") or ""),
        "status": str(item.get("status") or ""),
        "paths": paths,
    }


class RolloutTracker:
    """Incrementally parses Codex rollout JSONL lines into per-turn state with byte offsets."""

    def __init__(self, *, fallback_context: dict[str, Any] | None = None) -> None:
        self.turns: dict[str, dict[str, Any]] = {}
        self.turn_order: list[str] = []
        self.current_turn_id: str = ""
        self.latest_context: dict[str, Any] = dict(fallback_context or {})

    def _ensure_turn(self, turn_id: str, ts: str = "", line_offset: int | None = None) -> dict[str, Any]:
        tid = turn_id or self.current_turn_id or f"turn-{len(self.turn_order) + 1}"
        self.current_turn_id = tid
        if tid not in self.turns:
            self.turn_order.append(tid)
            self.turns[tid] = {
                "turn_id": tid,
                "status": "running",
                "trigger": "",
                "started_at": ts,
                "ended_at": "",
                "last_activity_at": ts,
                "start_offset": line_offset,
                "duration_ms": None,
                "cwd": self.latest_context.get("cwd", ""),
                "model": self.latest_context.get("model", ""),
                "effort": self.latest_context.get("effort", ""),
                "sandbox_policy": self.latest_context.get("sandbox_policy", ""),
                "fs_sandbox_kind": self.latest_context.get("fs_sandbox_kind", ""),
                "approval_policy": self.latest_context.get("approval_policy", ""),
                "permission_profile_id": self.latest_context.get("permission_profile_id", ""),
                "sandbox_source": self.latest_context.get("sandbox_source", "thread_db"),
                "initial_user_message": "",
                "user_updates": [],
                "commentary": [],
                "last_visible_message": "",
                "final_message": "",
                "tool_events": [],
                "_seen_item_ids": {},
                "abort_reason": "",
            }
        tr = self.turns[tid]
        if ts:
            tr["last_activity_at"] = ts
        if tr["start_offset"] is None and line_offset is not None:
            tr["start_offset"] = line_offset
        return tr

    def _is_system_context_injection(self, text: str) -> bool:
        stripped = text.lstrip()
        return stripped.startswith("<environment_context>") or stripped.startswith("# AGENTS.md instructions")

    def _record_user_message(self, tr: dict[str, Any], text: str, *, from_response_item: bool = False) -> None:
        norm = _normalize_newlines(text)
        if not norm:
            return
        if from_response_item and self._is_system_context_injection(norm):
            return
        if not tr["initial_user_message"]:
            tr["initial_user_message"] = text
            return
        # Deduplicate response_item + UserMessage pair for the same prompt,
        # while preserving distinct mid-turn human steering inputs.
        if _normalize_newlines(tr["initial_user_message"]) == norm:
            return
        if tr["user_updates"] and _normalize_newlines(tr["user_updates"][-1]) == norm:
            return
        if len(tr["user_updates"]) < 20:
            tr["user_updates"].append(text)

    def _upsert_tool_event(self, tr: dict[str, Any], entry: dict[str, Any]) -> None:
        item_id = entry.get("id") or ""
        seen = tr["_seen_item_ids"]
        if item_id and item_id in seen:
            tr["tool_events"][seen[item_id]] = entry
            return
        if len(tr["tool_events"]) < 40:
            if item_id:
                seen[item_id] = len(tr["tool_events"])
            tr["tool_events"].append(entry)

    def feed_line(self, raw_line: str, line_offset: int | None = None) -> None:
        raw_line = raw_line.strip()
        if not raw_line:
            return
        try:
            obj = json.loads(raw_line)
        except ValueError:
            return
        if not isinstance(obj, dict):
            return

        rec_type = obj.get("type")
        ts = str(obj.get("timestamp") or "")
        pl = obj.get("payload")
        if not isinstance(pl, dict):
            return

        if rec_type == "turn_context":
            tid = str(pl.get("turn_id") or "")
            sandbox = _extract_sandbox_from_row(pl.get("sandbox_policy"))
            fs_policy = pl.get("file_system_sandbox_policy")
            fs_kind = str(fs_policy.get("kind") or "") if isinstance(fs_policy, dict) else ""
            active_prof = pl.get("active_permission_profile")
            prof_id = str(active_prof.get("id") or "") if isinstance(active_prof, dict) else ""
            self.latest_context = {
                "cwd": str(pl.get("cwd") or self.latest_context.get("cwd", "")),
                "model": str(pl.get("model") or self.latest_context.get("model", "")),
                "effort": str(pl.get("effort") or self.latest_context.get("effort", "")),
                "sandbox_policy": sandbox or self.latest_context.get("sandbox_policy", ""),
                "fs_sandbox_kind": fs_kind or self.latest_context.get("fs_sandbox_kind", ""),
                "approval_policy": str(pl.get("approval_policy") or self.latest_context.get("approval_policy", "")),
                "permission_profile_id": prof_id or self.latest_context.get("permission_profile_id", ""),
                "sandbox_source": "turn_context",
            }
            tr = self._ensure_turn(tid, ts, line_offset)
            tr.update(self.latest_context)
            return

        if rec_type == "response_item":
            ptype = pl.get("type")
            meta = pl.get("internal_chat_message_metadata_passthrough") or {}
            tid = str((meta.get("turn_id") if isinstance(meta, dict) else "") or self.current_turn_id)
            if ptype == "message" and pl.get("role") == "user":
                text = _extract_user_text(pl)
                if text:
                    tr = self._ensure_turn(tid, ts, line_offset)
                    self._record_user_message(tr, text, from_response_item=True)
            elif ptype == "message" and pl.get("role") == "assistant":
                content = pl.get("content") or []
                parts = [
                    b.get("text", "")
                    for b in content
                    if isinstance(b, dict) and isinstance(b.get("text"), str)
                ]
                text = "\n".join(parts).strip()
                if text:
                    tr = self._ensure_turn(tid, ts, line_offset)
                    tr["last_visible_message"] = text
                    if pl.get("phase") == "final_answer":
                        tr["final_message"] = text
            elif ptype in ("function_call", "custom_tool_call"):
                call_id = str(pl.get("call_id") or pl.get("id") or "")
                name = str(pl.get("name") or ptype)
                tr = self._ensure_turn(tid, ts, line_offset)
                self._upsert_tool_event(tr, {"kind": "tool_call", "id": call_id, "name": name, "status": str(pl.get("status") or "called")})
            return

        if rec_type != "event_msg":
            return

        etype = pl.get("type")
        tid = str(pl.get("turn_id") or pl.get("root_turn_id") or self.current_turn_id)

        if etype == "task_started":
            tr = self._ensure_turn(tid, ts, line_offset)
            attr = pl.get("turn_attribution") or {}
            if isinstance(attr, dict) and attr.get("turn_trigger"):
                tr["trigger"] = str(attr["turn_trigger"])
        elif etype == "item_completed":
            item = pl.get("item") or {}
            itype = item.get("type") if isinstance(item, dict) else ""
            if itype == "UserMessage":
                text = _extract_user_text(pl)
                if text:
                    tr = self._ensure_turn(tid, ts, line_offset)
                    self._record_user_message(tr, text)
            elif itype == "AgentMessage":
                text, phase = _extract_agent_text(pl)
                if text:
                    tr = self._ensure_turn(tid, ts, line_offset)
                    tr["last_visible_message"] = text
                    if phase == "final_answer":
                        tr["final_message"] = text
                    elif len(tr["commentary"]) < 10:
                        tr["commentary"].append(text[:500])
            elif itype == "CommandExecution":
                tr = self._ensure_turn(tid, ts, line_offset)
                self._upsert_tool_event(tr, _summarize_command_item(item))
            elif itype == "McpToolCall":
                tr = self._ensure_turn(tid, ts, line_offset)
                self._upsert_tool_event(tr, _summarize_mcp_item(item))
            elif itype == "FileChange":
                tr = self._ensure_turn(tid, ts, line_offset)
                self._upsert_tool_event(tr, _summarize_file_change_item(item))
        elif etype == "task_complete":
            tr = self._ensure_turn(tid, ts, line_offset)
            tr["status"] = "completed"
            tr["ended_at"] = ts
            if pl.get("duration_ms") is not None:
                tr["duration_ms"] = pl.get("duration_ms")
            last_msg = pl.get("last_agent_message")
            if isinstance(last_msg, str) and last_msg.strip():
                tr["final_message"] = last_msg
                tr["last_visible_message"] = last_msg
        elif etype == "turn_aborted":
            tr = self._ensure_turn(tid, ts, line_offset)
            tr["status"] = "aborted"
            tr["ended_at"] = ts
            tr["abort_reason"] = str(pl.get("reason") or "aborted")


def _safe_complete_end_offset(rollout_file: Path) -> tuple[int, int | None, int | None]:
    """Return (offset_after_last_complete_line, st_dev, st_ino) for replay boundary safety."""
    if not rollout_file.is_file():
        return 0, None, None
    with rollout_file.open("rb") as fh:
        st = os.fstat(fh.fileno())
        size = st.st_size
        if size == 0:
            return 0, st.st_dev, st.st_ino
        # Scan backward a small window to ensure we land on a complete newline boundary.
        window = min(size, 65536)
        fh.seek(size - window)
        tail = fh.read(window)
        nl = tail.rfind(b"\n")
        if nl == -1:
            return 0, st.st_dev, st.st_ino
        return (size - window) + nl + 1, st.st_dev, st.st_ino


def _read_new_lines_with_offsets(
    rollout_file: Path,
    offset: int,
    *,
    expected_dev: int | None = None,
    expected_ino: int | None = None,
) -> tuple[list[tuple[int, str]], int, bool, int | None, int | None]:
    """Read complete newline-terminated lines from offset; detects truncation/replacement."""
    if not rollout_file.is_file():
        return [], offset, False, expected_dev, expected_ino

    restarted = False
    with rollout_file.open("rb") as fh:
        st = os.fstat(fh.fileno())
        cur_dev, cur_ino, size = st.st_dev, st.st_ino, st.st_size
        if (
            (expected_dev is not None and expected_ino is not None and (cur_dev, cur_ino) != (expected_dev, expected_ino))
            or size < offset
        ):
            offset = 0
            restarted = True

        if size <= offset:
            return [], offset, restarted, cur_dev, cur_ino

        fh.seek(offset)
        items: list[tuple[int, str]] = []
        new_offset = offset
        while True:
            line_start = new_offset
            chunk = fh.readline()
            if not chunk:
                break
            if not chunk.endswith(b"\n"):
                break
            new_offset += len(chunk)
            items.append((line_start, chunk.decode("utf-8", errors="replace")))
    return items, new_offset, restarted, cur_dev, cur_ino


def _extract_dispatch_markers_from_turn(tr: dict[str, Any]) -> set[str]:
    found: set[str] = set()
    candidates = [tr.get("initial_user_message") or "", *(tr.get("user_updates") or [])]
    for msg in candidates:
        lines = _normalize_newlines(msg).splitlines()
        if lines:
            last_line = lines[-1].strip()
            m = DISPATCH_MARKER_RE.fullmatch(last_line)
            if m:
                try:
                    found.add(f"{DISPATCH_MARKER_PREFIX}{str(UUID(m.group(1)))}]")
                except ValueError:
                    continue
    return found


def _matches_dispatch_marker(tr: dict[str, Any], marker: str) -> bool:
    if tr.get("trigger") not in ("queue", ""):
        return False
    return marker in _extract_dispatch_markers_from_turn(tr)


def _remember_dispatch(thread_id: str, dispatch_id: str, entry: dict[str, Any]) -> None:
    key = (thread_id, dispatch_id)
    _RECENT_DISPATCHES[key] = dict(entry)
    while len(_RECENT_DISPATCHES) > MAX_RECENT_DISPATCHES:
        oldest_key = next(iter(_RECENT_DISPATCHES))
        _RECENT_DISPATCHES.pop(oldest_key, None)


def _rollout_tail_has_dispatched_marker(rollout_file: Path | None, marker: str, max_bytes: int = 262144) -> bool:
    """Parse recent rollout JSONL lines and return True only if a queued user message carries marker."""
    if rollout_file is None or not rollout_file.is_file():
        return False
    try:
        with rollout_file.open("rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            start = max(0, size - max_bytes)
            fh.seek(start)
            if start > 0:
                # Discard partial first line when seeking mid-file.
                fh.readline()
            raw_bytes = fh.read()
    except OSError:
        return False

    tracker = RolloutTracker()
    for raw_line in raw_bytes.splitlines():
        tracker.feed_line(raw_line.decode("utf-8", errors="replace"))
    return any(_matches_dispatch_marker(tr, marker) for tr in tracker.turns.values())


def _summarize_turn(tr: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "turn_id": tr["turn_id"],
        "status": tr["status"],
        "trigger": tr["trigger"],
        "started_at": tr["started_at"],
        "last_activity_at": tr["last_activity_at"],
        "cwd": tr["cwd"],
        "model": tr["model"],
        "effort": tr["effort"],
        "sandbox_policy": tr["sandbox_policy"],
        "fs_sandbox_kind": tr["fs_sandbox_kind"],
        "approval_policy": tr["approval_policy"],
        "sandbox_source": tr["sandbox_source"],
        "user_message": tr["initial_user_message"][:1000],
        "final_message": tr["final_message"],
        "duration_ms": tr["duration_ms"],
    }
    if tr["permission_profile_id"]:
        out["permission_profile_id"] = tr["permission_profile_id"]
    if tr["user_updates"]:
        out["user_updates"] = [u[:500] for u in tr["user_updates"]]
    if tr["last_visible_message"] and tr["last_visible_message"] != tr["final_message"]:
        out["last_visible_message"] = tr["last_visible_message"][:1500]
    if tr["tool_events"]:
        out["tools_used"] = tr["tool_events"][-20:]
    if tr["commentary"]:
        out["commentary"] = tr["commentary"][-3:]
    if tr["abort_reason"]:
        out["abort_reason"] = tr["abort_reason"]
    return out


def _thread_fallback_context(thread: dict[str, Any]) -> dict[str, Any]:
    return {
        "cwd": thread.get("cwd", ""),
        "model": thread.get("model", ""),
        "effort": thread.get("reasoning_effort", ""),
        "sandbox_policy": thread.get("sandbox_policy", ""),
        "approval_policy": thread.get("approval_mode", ""),
        "sandbox_source": "thread_db",
    }


def _tool_list_codex_threads(args: dict[str, Any]) -> dict[str, Any]:
    limit = _parse_int(args.get("limit"), 10, "limit", minimum=1, maximum=50)
    cwd_filter = _parse_str(args.get("cwd_filter"), "", "cwd_filter").strip()
    include_archived = _parse_bool(args.get("include_archived"), False, "include_archived")
    db_path = _find_state_db()
    threads = (
        _query_threads(db_path, limit=limit, cwd_filter=cwd_filter, include_archived=include_archived)
        if db_path is not None else []
    )
    res: dict[str, Any] = {
        "codex_home": str(CODEX_HOME),
        "default_wait_seconds": DEFAULT_WAIT_SECONDS,
        "max_single_call_wait_seconds": HOST_SAFE_SINGLE_CALL_SECONDS,
        "default_prefix": DEFAULT_PREFIX,
        "count": len(threads),
        "threads": threads,
    }
    if db_path is None:
        res["warning"] = (
            f"No readable Codex state database (state_*.sqlite with a threads table) found under {CODEX_HOME}."
        )
    return res


def _tool_dispatch_to_codex_desktop(args: dict[str, Any]) -> dict[str, Any]:
    call_started = time.monotonic()
    thread_ref = _parse_str(args.get("thread_id"), "", "thread_id").strip()
    raw_message = _parse_str(args.get("message"), "", "message").strip()
    if not thread_ref:
        raise ValueError("thread_id is required.")
    if not raw_message:
        raise ValueError("message is required.")

    raw_wait = args.get("wait_seconds")
    using_default_wait = raw_wait is None or (isinstance(raw_wait, int) and not isinstance(raw_wait, bool) and raw_wait < 0)
    if using_default_wait:
        wait_seconds = DEFAULT_WAIT_SECONDS
    else:
        wait_seconds = _parse_int(raw_wait, DEFAULT_WAIT_SECONDS, "wait_seconds", minimum=0, maximum=MAX_WAIT_SECONDS)

    prefix = _parse_str(args.get("prefix"), DEFAULT_PREFIX, "prefix")
    resume = _parse_bool(args.get("resume"), True, "resume")
    raw_dispatch_id = _parse_str(args.get("dispatch_id"), "", "dispatch_id").strip()
    dispatch_id = str(UUID(raw_dispatch_id)) if raw_dispatch_id else str(uuid4())

    prefixed = raw_message
    if prefix and not raw_message.startswith(prefix):
        prefixed = f"{prefix} {raw_message}" if not prefix.endswith(" ") else f"{prefix}{raw_message}"
    sent_message, marker = _attach_dispatch_marker(prefixed, dispatch_id)

    thread = _resolve_thread(thread_ref, allow_archived=False)
    resolved_id = thread["thread_id"]
    rollout_path = Path(thread["rollout_path"]) if thread.get("rollout_path") else None
    replay_from, file_dev, file_ino = (
        _safe_complete_end_offset(rollout_path) if rollout_path else (0, None, None)
    )

    prior = _RECENT_DISPATCHES.get((resolved_id, dispatch_id))
    if prior is not None:
        return {
            "status": "already_dispatched",
            "prior_submission_state": prior.get("state", "queued"),
            "thread_id": resolved_id,
            "dispatch_id": dispatch_id,
            "queued_message_id": prior.get("queued_message_id", ""),
            "replay_from": prior.get("replay_from", replay_from),
            "file_dev": prior.get("file_dev", file_dev),
            "file_ino": prior.get("file_ino", file_ino),
            "note": (
                "This dispatch_id was already submitted (or timed out during submission) in the current server session. "
                "Refusing to run codex queue a second time; call read_codex_thread_status with "
                "dispatch_id, replay_from, file_dev, and file_ino instead."
            ),
        }

    if raw_dispatch_id and _rollout_tail_has_dispatched_marker(rollout_path, marker):
        return {
            "status": "already_dispatched",
            "prior_submission_state": "observed_in_rollout",
            "thread_id": resolved_id,
            "dispatch_id": dispatch_id,
            "replay_from": 0,
            "file_dev": file_dev,
            "file_ino": file_ino,
            "note": (
                "A dispatched user message with this dispatch_id already appears in the recent rollout log. "
                "Refusing to run codex queue a second time; call read_codex_thread_status with "
                "dispatch_id and replay_from=0 to inspect its turn."
            ),
        }

    codex_bin = _find_codex_bin()
    cmd = [codex_bin, "queue", "--thread", resolved_id]
    if resume:
        cmd.append("--resume")
    cmd += ["--message", sent_message]

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=CLI_SUBMIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        _remember_dispatch(
            resolved_id,
            dispatch_id,
            {
                "state": "submission_unknown",
                "replay_from": replay_from,
                "file_dev": file_dev,
                "file_ino": file_ino,
                "queued_message_id": "",
            },
        )
        return {
            "status": "submission_unknown",
            "thread_id": resolved_id,
            "dispatch_id": dispatch_id,
            "replay_from": replay_from,
            "file_dev": file_dev,
            "file_ino": file_ino,
            "note": (
                f"codex queue timed out after {CLI_SUBMIT_TIMEOUT_SECONDS}s; the message may still have been enqueued. "
                "Call read_codex_thread_status with dispatch_id, replay_from, file_dev, and file_ino before deciding whether to retry."
            ),
        }

    combined_out = (proc.stdout or "").strip()
    combined_err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        raise RuntimeError(f"codex queue exited with code {proc.returncode}: {combined_err or combined_out}")

    match = QUEUED_RE.search(combined_out)
    queued_message_id = match.group(1) if match else ""
    cli_thread_id = match.group(2) if match else ""
    if cli_thread_id and cli_thread_id != resolved_id:
        raise RuntimeError(f"CLI queued into unexpected thread {cli_thread_id} (expected {resolved_id}).")

    _remember_dispatch(
        resolved_id,
        dispatch_id,
        {
            "state": "queued",
            "replay_from": replay_from,
            "file_dev": file_dev,
            "file_ino": file_ino,
            "queued_message_id": queued_message_id,
        },
    )

    resume_warning = ""
    if combined_err:
        warn_lines = [ln for ln in combined_err.splitlines() if "PATH aliases" not in ln]
        resume_warning = "\n".join(warn_lines).strip()

    if wait_seconds == 0 or rollout_path is None:
        res = {
            "status": "queued",
            "thread_id": resolved_id,
            "dispatch_id": dispatch_id,
            "queued_message_id": queued_message_id,
            "sent_message": sent_message,
            "cwd": thread["cwd"],
            "model": thread["model"],
            "sandbox_policy": thread["sandbox_policy"],
            "sandbox_source": "thread_db",
            "replay_from": replay_from,
            "next_offset": replay_from,
            "file_dev": file_dev,
            "file_ino": file_ino,
            "note": (
                "Submitted via codex queue without polling for turn completion (wait_seconds=0). "
                "Call read_codex_thread_status with dispatch_id, replay_from, file_dev, and file_ino to collect the reply."
            ),
        }
        if resume_warning:
            res["resume_warning"] = resume_warning
        return res

    # Cap total single-call wall-time safely inside Antigravity's 180s default MCP timeout.
    effective_budget = _effective_wait_budget(wait_seconds)
    deadline = call_started + effective_budget

    tracker = RolloutTracker(fallback_context=_thread_fallback_context(thread))
    cursor = replay_from
    cur_dev, cur_ino = file_dev, file_ino
    target_turn_id = ""
    bound_replay_from = replay_from

    while True:
        new_items, cursor, restarted, cur_dev, cur_ino = _read_new_lines_with_offsets(
            rollout_path, cursor, expected_dev=cur_dev, expected_ino=cur_ino
        )
        if restarted:
            tracker = RolloutTracker(fallback_context=_thread_fallback_context(thread))
            bound_replay_from = 0
            target_turn_id = ""
        for line_off, line in new_items:
            tracker.feed_line(line, line_off)

        if not target_turn_id:
            for tid in tracker.turn_order:
                if _matches_dispatch_marker(tracker.turns[tid], marker):
                    target_turn_id = tid
                    turn_start = tracker.turns[tid].get("start_offset")
                    if isinstance(turn_start, int):
                        bound_replay_from = turn_start
                    break

        if target_turn_id:
            tr = tracker.turns[target_turn_id]
            if tr["status"] in ("completed", "aborted"):
                intervened = [
                    _summarize_turn(tracker.turns[tid])
                    for tid in tracker.turn_order
                    if tid != target_turn_id
                ]
                res = {
                    "status": tr["status"],
                    "thread_id": resolved_id,
                    "dispatch_id": dispatch_id,
                    "queued_message_id": queued_message_id,
                    "sent_message": sent_message,
                    "replay_from": bound_replay_from,
                    "next_offset": cursor,
                    "file_dev": cur_dev,
                    "file_ino": cur_ino,
                    "turn": _summarize_turn(tr),
                    "intervened_turns": intervened,
                }
                if resume_warning:
                    res["resume_warning"] = resume_warning
                return res

        if time.monotonic() >= deadline:
            break
        time.sleep(POLL_INTERVAL_SECONDS)

    cap_note = (
        f" Single-call waits are capped at {HOST_SAFE_SINGLE_CALL_SECONDS}s to stay safely under Antigravity's 180s MCP timeout."
        if wait_seconds > effective_budget
        else ""
    )

    if target_turn_id:
        tr = tracker.turns[target_turn_id]
        intervened = [_summarize_turn(tracker.turns[tid]) for tid in tracker.turn_order if tid != target_turn_id]
        res = {
            "status": "running",
            "thread_id": resolved_id,
            "dispatch_id": dispatch_id,
            "queued_message_id": queued_message_id,
            "sent_message": sent_message,
            "wait_seconds": wait_seconds,
            "effective_wait_seconds": effective_budget,
            "replay_from": bound_replay_from,
            "next_offset": cursor,
            "file_dev": cur_dev,
            "file_ino": cur_ino,
            "turn": _summarize_turn(tr),
            "intervened_turns": intervened,
            "note": (
                "Turn is still running in Codex Desktop. Call read_codex_thread_status with "
                "thread_id, target_turn_id, dispatch_id, replay_from, file_dev, and file_ino to continue waiting without re-dispatching."
                + cap_note
            ),
        }
        if resume_warning:
            res["resume_warning"] = resume_warning
        return res

    res = {
        "status": "queued_waiting",
        "thread_id": resolved_id,
        "dispatch_id": dispatch_id,
        "queued_message_id": queued_message_id,
        "sent_message": sent_message,
        "wait_seconds": wait_seconds,
        "effective_wait_seconds": effective_budget,
        "replay_from": bound_replay_from,
        "next_offset": cursor,
        "file_dev": cur_dev,
        "file_ino": cur_ino,
        "observed_turns": [_summarize_turn(tracker.turns[tid]) for tid in tracker.turn_order],
        "note": (
            "Message was queued, but the matching turn has not appeared in the rollout yet "
            "(thread may be busy with a prior turn or waiting for Codex Desktop). "
            "Call read_codex_thread_status with dispatch_id, replay_from, file_dev, and file_ino to keep checking."
            + cap_note
        ),
    }
    if resume_warning:
        res["resume_warning"] = resume_warning
    return res


def _tool_read_codex_thread_status(args: dict[str, Any]) -> dict[str, Any]:
    call_started = time.monotonic()
    thread_ref = _parse_str(args.get("thread_id"), "", "thread_id").strip()
    if not thread_ref:
        raise ValueError("thread_id is required.")

    replay_from = _parse_int(args.get("replay_from"), 0, "replay_from", minimum=0)
    expected_dev = _parse_optional_int(args.get("file_dev"), "file_dev")
    expected_ino = _parse_optional_int(args.get("file_ino"), "file_ino")
    target_turn_id = _parse_str(args.get("target_turn_id"), "", "target_turn_id").strip()
    raw_dispatch_id = _parse_str(args.get("dispatch_id"), "", "dispatch_id").strip()
    normalized_dispatch_id = str(UUID(raw_dispatch_id)) if raw_dispatch_id else ""
    marker = f"{DISPATCH_MARKER_PREFIX}{normalized_dispatch_id}]" if normalized_dispatch_id else ""
    wait_seconds = _parse_int(args.get("wait_seconds"), 0, "wait_seconds", minimum=0, maximum=MAX_WAIT_SECONDS)
    last_turns = _parse_int(args.get("last_turns"), 3, "last_turns", minimum=1, maximum=20)

    thread = _resolve_thread(thread_ref, allow_archived=True)
    resolved_id = thread["thread_id"]
    rollout_path = Path(thread["rollout_path"]) if thread.get("rollout_path") else None
    if rollout_path is None or not rollout_path.is_file():
        return {
            "status": "missing_rollout",
            "thread_id": resolved_id,
            "thread": thread,
        }

    # Replay from replay_from first so full turn context/user_message/sandbox are preserved.
    tracker = RolloutTracker(fallback_context=_thread_fallback_context(thread))
    cursor = replay_from
    cur_dev = expected_dev
    cur_ino = expected_ino
    replayed_from_start = False
    effective_budget = _effective_wait_budget(wait_seconds)
    deadline = call_started + effective_budget

    def _find_marker_turn() -> str:
        if not marker:
            return ""
        for tid in tracker.turn_order:
            if _matches_dispatch_marker(tracker.turns[tid], marker):
                return tid
        return ""

    def _verify_target_and_marker(marker_turn_id: str) -> bool:
        """Return True if target_turn_id + marker pairing is verified (or only one ID was passed)."""
        if not (target_turn_id and marker):
            return True
        if marker_turn_id and marker_turn_id != target_turn_id:
            raise ValueError(
                f"target_turn_id {target_turn_id!r} conflicts with dispatch_id {normalized_dispatch_id!r} "
                f"(which matched turn {marker_turn_id!r})."
            )
        if marker_turn_id == target_turn_id:
            return True
        tr = tracker.turns.get(target_turn_id)
        if tr is None:
            return False
        turn_markers = _extract_dispatch_markers_from_turn(tr)
        if turn_markers and marker not in turn_markers:
            raise ValueError(
                f"target_turn_id {target_turn_id!r} does not match dispatch_id {normalized_dispatch_id!r}."
            )
        if replay_from == 0 and (tr["initial_user_message"] or tr["status"] in ("completed", "aborted")):
            raise ValueError(
                f"target_turn_id {target_turn_id!r} was found in rollout, but does not carry dispatch_id {normalized_dispatch_id!r}."
            )
        return False

    while True:
        new_items, cursor, restarted, cur_dev, cur_ino = _read_new_lines_with_offsets(
            rollout_path, cursor, expected_dev=cur_dev, expected_ino=cur_ino
        )
        if restarted:
            tracker = RolloutTracker(fallback_context=_thread_fallback_context(thread))
            replayed_from_start = True
            replay_from = 0
        for line_off, line in new_items:
            tracker.feed_line(line, line_off)

        marker_turn_id = _find_marker_turn()
        pair_verified = _verify_target_and_marker(marker_turn_id)
        if not pair_verified and replay_from > 0 and target_turn_id in tracker.turns:
            # The cursor may have skipped the dispatch marker. Re-read from byte zero.
            cursor = replay_from = 0
            replayed_from_start = True
            tracker = RolloutTracker(fallback_context=_thread_fallback_context(thread))
            continue

        resolved_target = target_turn_id or marker_turn_id
        target = tracker.turns.get(resolved_target) if pair_verified else None
        if target and target["status"] in ("completed", "aborted"):
            break
        if not resolved_target and not marker and wait_seconds > 0 and tracker.turn_order:
            latest = tracker.turns[tracker.turn_order[-1]]
            if latest["status"] in ("completed", "aborted"):
                break

        if wait_seconds == 0 or time.monotonic() >= deadline:
            break
        time.sleep(POLL_INTERVAL_SECONDS)

    receipt: dict[str, Any] = {
        "thread_id": resolved_id,
        "replay_from": replay_from,
        "next_offset": cursor,
        "file_dev": cur_dev,
        "file_ino": cur_ino,
    }
    if replayed_from_start:
        receipt["replayed_from_start"] = True
    if normalized_dispatch_id:
        receipt["dispatch_id"] = normalized_dispatch_id
    if (resolved_target or marker) and wait_seconds > effective_budget:
        receipt["effective_wait_seconds"] = effective_budget

    if target:
        turn_start = target["start_offset"]
        next_replay = turn_start if turn_start is not None else replay_from
        other_ids = [tid for tid in tracker.turn_order if tid != resolved_target]
        if replayed_from_start:
            other_ids = [tid for tid in other_ids if (tracker.turns[tid].get("start_offset") or 0) >= next_replay]
        return {
            **receipt,
            "status": target["status"],
            "replay_from": next_replay,
            "turn": _summarize_turn(target),
            "other_turns_since_replay": [_summarize_turn(tracker.turns[tid]) for tid in other_ids[-5:]],
        }

    if target_turn_id:
        return {
            **receipt,
            "status": "unobserved",
            "target_turn_id": target_turn_id,
            "note": (
                "The target turn has not been observed or its dispatch marker is still pending. "
                "Pass replay_from=0 to check the full log."
            ),
        }

    if marker:
        return {
            **receipt,
            "status": "queued_waiting",
            "observed_turns": [_summarize_turn(tracker.turns[tid]) for tid in tracker.turn_order],
            "note": "Dispatched message marker has not appeared in the rollout yet.",
        }

    turns_out = [_summarize_turn(tracker.turns[tid]) for tid in tracker.turn_order[-last_turns:]]
    return {
        **receipt,
        "status": turns_out[-1]["status"] if turns_out else "idle",
        "cwd": thread["cwd"],
        "model": thread["model"],
        "sandbox_policy": tracker.latest_context.get("sandbox_policy") or thread["sandbox_policy"],
        "sandbox_source": tracker.latest_context.get("sandbox_source") or "thread_db",
        "turns": turns_out,
    }


TOOLS = [
    {
        "name": "list_codex_threads",
        "description": (
            "List recent local Codex threads (including live Codex Desktop sessions) from ~/.codex/state_*.sqlite "
            "in read-only mode, returning thread_id, title, cwd, model, sandbox_policy, and last updated time."
        ),
        "inputSchema": {
            "type": "object",
            "title": "list_codex_threadsArguments",
            "properties": {
                "limit": {
                    "type": "integer",
                    "title": "Limit",
                    "description": "Maximum number of recent threads to return (1-50, default 10).",
                    "default": 10,
                },
                "cwd_filter": {
                    "type": "string",
                    "title": "Cwd Filter",
                    "description": "Optional case-insensitive substring filter matched against thread cwd.",
                    "default": "",
                },
                "include_archived": {
                    "type": "boolean",
                    "title": "Include Archived",
                    "description": "Whether to include archived threads (default false).",
                    "default": False,
                },
            },
        },
    },
    {
        "name": "dispatch_to_codex_desktop",
        "description": (
            "Queue a message directly into an existing live Codex Desktop thread via codex queue, then watch its "
            "rollout log until the turn finishes (or returns a running/queued receipt) so Antigravity receives "
            "the final answer, tool progress, and manual takeover updates while the user watches live in Codex Desktop."
        ),
        "inputSchema": {
            "type": "object",
            "title": "dispatch_to_codex_desktopArguments",
            "properties": {
                "thread_id": {
                    "type": "string",
                    "title": "Thread Id",
                    "description": "Target Codex thread UUID (preferred) or unique exact thread name.",
                },
                "message": {
                    "type": "string",
                    "title": "Message",
                    "description": "Task prompt to queue into the Codex Desktop thread.",
                },
                "wait_seconds": {
                    "type": "integer",
                    "title": "Wait Seconds",
                    "description": (
                        f"Max seconds to wait for completion (0-900). Omit or pass -1 for configured default "
                        f"({DEFAULT_WAIT_SECONDS}s). Single-call waits are capped at {HOST_SAFE_SINGLE_CALL_SECONDS}s "
                        "to stay safely under Antigravity's 180s MCP timeout; pass 0 to return right after CLI submission."
                    ),
                    "default": -1,
                },
                "prefix": {
                    "type": "string",
                    "title": "Prefix",
                    "description": (
                        f"Prefix prepended to the message in Codex Desktop (default {DEFAULT_PREFIX!r}); "
                        "pass empty string '' to disable."
                    ),
                    "default": DEFAULT_PREFIX,
                },
                "resume": {
                    "type": "boolean",
                    "title": "Resume",
                    "description": "Pass --resume to codex queue so an idle thread wakes up automatically (default true).",
                    "default": True,
                },
                "dispatch_id": {
                    "type": "string",
                    "title": "Dispatch Id",
                    "description": "Optional caller-supplied UUID for deterministic turn correlation.",
                    "default": "",
                },
            },
            "required": ["thread_id", "message"],
        },
    },
    {
        "name": "read_codex_thread_status",
        "description": (
            "Read recent turns or continue waiting for an in-progress turn in a Codex Desktop thread without "
            "re-dispatching. Pass replay_from, file_dev, file_ino, and dispatch_id/target_turn_id from a running "
            "or queued receipt, or omit them to sync recent turns after manual Codex Desktop interaction."
        ),
        "inputSchema": {
            "type": "object",
            "title": "read_codex_thread_statusArguments",
            "properties": {
                "thread_id": {
                    "type": "string",
                    "title": "Thread Id",
                    "description": "Target Codex thread UUID (preferred) or unique exact thread name.",
                },
                "replay_from": {
                    "type": "integer",
                    "title": "Replay From",
                    "description": "Byte offset returned as replay_from by a prior dispatch/status receipt (default 0).",
                    "default": 0,
                },
                "file_dev": {
                    "type": "integer",
                    "title": "File Dev",
                    "description": "Optional rollout st_dev from a prior receipt to detect log file replacement across calls.",
                },
                "file_ino": {
                    "type": "integer",
                    "title": "File Ino",
                    "description": "Optional rollout st_ino from a prior receipt to detect log file replacement across calls.",
                },
                "dispatch_id": {
                    "type": "string",
                    "title": "Dispatch Id",
                    "description": "Optional dispatch UUID from a prior dispatch receipt to locate the exact turn.",
                    "default": "",
                },
                "target_turn_id": {
                    "type": "string",
                    "title": "Target Turn Id",
                    "description": "Optional specific turn_id to track/wait for.",
                    "default": "",
                },
                "wait_seconds": {
                    "type": "integer",
                    "title": "Wait Seconds",
                    "description": (
                        f"Optional seconds to wait for completion (0-900, default 0 returns immediately). "
                        f"Single-call waits are capped at {HOST_SAFE_SINGLE_CALL_SECONDS}s."
                    ),
                    "default": 0,
                },
                "last_turns": {
                    "type": "integer",
                    "title": "Last Turns",
                    "description": "Number of latest turns to return when syncing general status (1-20, default 3).",
                    "default": 3,
                },
            },
            "required": ["thread_id"],
        },
    },
]


TOOL_HANDLERS = {
    "list_codex_threads": _tool_list_codex_threads,
    "dispatch_to_codex_desktop": _tool_dispatch_to_codex_desktop,
    "read_codex_thread_status": _tool_read_codex_thread_status,
}


def _read_message() -> tuple[Any, str]:
    """Read one JSON-RPC message supporting both newline-delimited JSON and Content-Length framing."""
    while True:
        raw = sys.stdin.buffer.readline()
        if not raw:
            return None, "jsonl"
        stripped = raw.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = sys.stdin.buffer.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = sys.stdin.buffer.read(length)
            return json.loads(body.decode("utf-8")), "lsp"
        return json.loads(stripped.decode("utf-8")), "jsonl"


def _write_message(payload: dict[str, Any], mode: str) -> None:
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if mode == "lsp":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        sys.stdout.buffer.write(header + encoded)
    else:
        sys.stdout.buffer.write(encoded + b"\n")
    sys.stdout.buffer.flush()


def _handle_request(msg: Any) -> dict[str, Any] | None:
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: expected JSON object."}}

    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params")

    # Notifications have no id and must not receive a response.
    if req_id is None:
        return None

    if not isinstance(method, str):
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "Invalid Request: method must be a string."}}

    if params is None:
        params = {}
    elif not isinstance(params, dict):
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Invalid params: expected JSON object."}}

    if method == "initialize":
        proto = params.get("protocolVersion") if isinstance(params.get("protocolVersion"), str) else "2025-03-26"
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments")
        if not isinstance(name, str) or name not in TOOL_HANDLERS:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": f"Unknown tool: {name!r}"}],
                },
            }
        if arguments is None:
            arguments = {}
        elif not isinstance(arguments, dict):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": "ValueError: tool arguments must be a JSON object."}],
                },
            }
        try:
            data = TOOL_HANDLERS[name](arguments)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": False,
                    "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}],
                    "structuredContent": data,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> int:
    while True:
        try:
            msg, mode = _read_message()
        except Exception as exc:
            sys.stderr.write(f"[{SERVER_NAME}] read error: {exc}\n")
            sys.stderr.flush()
            continue
        if msg is None:
            return 0
        resp = _handle_request(msg)
        if resp is not None:
            _write_message(resp, mode)


if __name__ == "__main__":
    raise SystemExit(main())
