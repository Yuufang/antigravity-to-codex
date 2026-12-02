"""Unit and regression tests for Antigravity to Codex MCP server and installer."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_PATH = REPO_ROOT / "server.py"
INSTALLER_PATH = REPO_ROOT / "install.py"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def make_line(rec_type: str, **payload) -> str:
    return json.dumps(
        {"type": rec_type, "timestamp": "2026-12-02T06:00:00Z", "payload": payload},
        ensure_ascii=False,
    )


def make_evt(etype: str, turn_id: str, **kw) -> str:
    return make_line("event_msg", type=etype, turn_id=turn_id, **kw)


def make_user_evt(turn_id: str, text: str) -> str:
    return make_evt(
        "item_completed",
        turn_id,
        item={"type": "UserMessage", "content": [{"type": "text", "text": text}]},
    )


class TestAntigravityToCodex(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.m = load_module("antigravity_to_codex_server", SERVER_PATH)
        cls.inst = load_module("antigravity_to_codex_installer", INSTALLER_PATH)

    def setUp(self) -> None:
        self.m._RECENT_DISPATCHES.clear()
        self.m._CODEX_QUEUE_CAPABILITY_CACHE.clear()

    def test_combined_tool_names_within_64_chars(self) -> None:
        mcp_cfg = json.loads((REPO_ROOT / "mcp_config.json").read_text(encoding="utf-8"))
        plugin_name = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))["name"]
        self.assertEqual(plugin_name, "antigravity-to-codex")
        server_keys = list(mcp_cfg["mcpServers"].keys())
        self.assertEqual(server_keys, ["bridge"])
        lengths = []
        for tool in self.m.TOOLS:
            full_name = f"mcp_{plugin_name}_{server_keys[0]}_{tool['name']}"
            self.assertLessEqual(len(full_name), 64, f"Tool name exceeds 64 chars: {full_name}")
            lengths.append(len(full_name))
        self.assertEqual(lengths, [50, 57, 56])

    def test_effective_wait_budget_unified_cap(self) -> None:
        self.assertEqual(self.m._effective_wait_budget(0), 0)
        self.assertEqual(self.m._effective_wait_budget(45), 45)
        self.assertEqual(self.m._effective_wait_budget(170), 170)
        self.assertEqual(self.m._effective_wait_budget(179), 170)
        self.assertEqual(self.m._effective_wait_budget(180), 170)
        self.assertEqual(self.m._effective_wait_budget(300), 170)

    def test_dispatch_marker_and_mid_turn_manual_steer(self) -> None:
        d1 = "11111111-1111-4111-8111-111111111111"
        d2 = "22222222-2222-4222-8222-222222222222"
        msg1, mk1 = self.m._attach_dispatch_marker("【AGY】 same prompt", d1)
        _, mk2 = self.m._attach_dispatch_marker("【AGY】 same prompt", d2)

        tracker = self.m.RolloutTracker()
        lines = [
            make_evt("task_started", "t1", turn_attribution={"turn_trigger": "queue"}),
            make_line(
                "turn_context",
                turn_id="t1",
                model="gpt-6.2-sol",
                sandbox_policy={"type": "workspace-write"},
                file_system_sandbox_policy={"kind": "restricted"},
                approval_policy="on-request",
            ),
            make_user_evt("t1", msg1),
            make_user_evt("t1", "human steer in desktop"),
            make_evt(
                "item_completed",
                "t1",
                item={
                    "type": "AgentMessage",
                    "phase": "commentary",
                    "content": [{"type": "Text", "text": "still working..."}],
                },
            ),
            make_evt(
                "item_completed",
                "t1",
                item={
                    "type": "CommandExecution",
                    "id": "cmd-1",
                    "command": ["ls", "-la"],
                    "status": "completed",
                    "exit_code": 0,
                    "duration": {"secs": 0, "nanos": 15_000_000},
                },
            ),
            make_evt(
                "item_completed",
                "t1",
                item={
                    "type": "FileChange",
                    "id": "fc-1",
                    "status": "completed",
                    "changes": [{"path": "demo.py"}],
                },
            ),
        ]
        for ln in lines:
            tracker.feed_line(ln, 0)

        turn = tracker.turns["t1"]
        self.assertTrue(self.m._matches_dispatch_marker(turn, mk1))
        self.assertFalse(self.m._matches_dispatch_marker(turn, mk2))
        self.assertEqual(turn["user_updates"], ["human steer in desktop"])
        self.assertEqual(turn["final_message"], "")
        self.assertEqual(turn["last_visible_message"], "still working...")
        self.assertEqual(len(turn["tool_events"]), 2)
        self.assertEqual(turn["sandbox_source"], "turn_context")

    def test_environment_context_injection_ignored_for_dispatch_match(self) -> None:
        d1 = "33333333-3333-4333-8333-333333333333"
        msg1, mk1 = self.m._attach_dispatch_marker("【AGY】 design logo", d1)
        tracker = self.m.RolloutTracker()
        lines = [
            make_evt("task_started", "t_env", turn_attribution={"turn_trigger": "queue"}),
            make_line(
                "response_item",
                type="message",
                role="user",
                content=[{"type": "input_text", "text": "<environment_context>\n  <cwd>/tmp</cwd>\n</environment_context>"}],
                internal_chat_message_metadata_passthrough={"turn_id": "t_env"},
            ),
            make_user_evt("t_env", msg1),
            make_evt("task_complete", "t_env", last_agent_message="logo ready", duration_ms=500),
        ]
        for ln in lines:
            tracker.feed_line(ln, 0)
        turn = tracker.turns["t_env"]
        self.assertEqual(turn["initial_user_message"], msg1)
        self.assertEqual(turn["user_updates"], [])
        self.assertTrue(self.m._matches_dispatch_marker(turn, mk1))

    def test_replay_continuation_distinguishes_running_queued_unobserved_and_completed(self) -> None:
        d1 = "11111111-1111-4111-8111-111111111111"
        d2 = "22222222-2222-4222-8222-222222222222"
        msg1, _ = self.m._attach_dispatch_marker("【AGY】 long task", d1)

        with tempfile.TemporaryDirectory() as td:
            rp = Path(td) / "rollout.jsonl"
            prefix = make_line("session_meta", id="th1") + "\n"
            t1_start = "\n".join(
                [
                    make_evt("task_started", "t1", turn_attribution={"turn_trigger": "queue"}),
                    make_line(
                        "turn_context",
                        turn_id="t1",
                        model="gpt-6.2-sol",
                        sandbox_policy={"type": "workspace-write"},
                        approval_policy="on-request",
                    ),
                    make_user_evt("t1", msg1),
                ]
            ) + "\n"
            rp.write_text(prefix + t1_start, encoding="utf-8")
            replay_from = len(prefix.encode("utf-8"))
            thread = {
                "thread_id": "th1",
                "rollout_path": str(rp),
                "cwd": "/tmp",
                "model": "gpt-6.2-sol",
                "sandbox_policy": "managed",
                "approval_mode": "on-request",
                "archived": False,
            }

            with patch.object(self.m, "_resolve_thread", return_value=thread):
                r_running = self.m._tool_read_codex_thread_status(
                    {"thread_id": "th1", "replay_from": replay_from, "target_turn_id": "t1", "dispatch_id": d1}
                )
                self.assertEqual(r_running["status"], "running")
                self.assertEqual(r_running["turn"]["sandbox_policy"], "workspace-write")
                self.assertEqual(r_running["turn"]["user_message"], msg1)

                r_queued = self.m._tool_read_codex_thread_status(
                    {"thread_id": "th1", "replay_from": replay_from, "dispatch_id": d2}
                )
                self.assertEqual(r_queued["status"], "queued_waiting")

                r_unobserved = self.m._tool_read_codex_thread_status(
                    {"thread_id": "th1", "replay_from": rp.stat().st_size, "target_turn_id": "t1"}
                )
                self.assertEqual(r_unobserved["status"], "unobserved")

                with self.assertRaises(ValueError):
                    self.m._tool_read_codex_thread_status(
                        {"thread_id": "th1", "replay_from": replay_from, "target_turn_id": "t1", "dispatch_id": d2}
                    )

                late_offset = rp.stat().st_size
                with rp.open("a", encoding="utf-8") as fh:
                    fh.write(make_evt("task_complete", "t1", last_agent_message="all done", duration_ms=1200) + "\n")

                r_done = self.m._tool_read_codex_thread_status(
                    {
                        "thread_id": "th1",
                        "replay_from": late_offset,
                        "file_dev": r_running["file_dev"],
                        "file_ino": r_running["file_ino"],
                        "target_turn_id": "t1",
                        "dispatch_id": d1,
                    }
                )
                self.assertEqual(r_done["status"], "completed")
                self.assertTrue(r_done["replayed_from_start"])
                self.assertEqual(r_done["turn"]["final_message"], "all done")
                self.assertEqual(r_done["turn"]["sandbox_policy"], "workspace-write")

    def test_cross_call_file_replacement_detected_even_when_larger(self) -> None:
        d1 = "44444444-4444-4444-8444-444444444444"
        msg1, _ = self.m._attach_dispatch_marker("【AGY】 rotated task", d1)

        with tempfile.TemporaryDirectory() as td:
            rp = Path(td) / "rollout.jsonl"
            rp.write_text(make_line("session_meta", id="th1") + "\n", encoding="utf-8")
            st_old = rp.stat()
            old_offset = st_old.st_size

            # Replace the file via atomic rename with a NEW inode that is strictly larger.
            rp_new = Path(td) / "rollout.new.jsonl"
            new_content = "\n".join(
                [
                    make_evt("task_started", "t_rot", turn_attribution={"turn_trigger": "queue"}),
                    make_user_evt("t_rot", msg1),
                    make_evt("task_complete", "t_rot", last_agent_message="recovered after rotation " + ("x" * 200)),
                ]
            ) + "\n"
            rp_new.write_text(new_content, encoding="utf-8")
            os.replace(rp_new, rp)
            self.assertGreater(rp.stat().st_size, old_offset)

            thread = {
                "thread_id": "th1",
                "rollout_path": str(rp),
                "cwd": "/tmp",
                "model": "gpt-6.2-sol",
                "sandbox_policy": "managed",
                "approval_mode": "on-request",
                "archived": False,
            }
            with patch.object(self.m, "_resolve_thread", return_value=thread):
                res = self.m._tool_read_codex_thread_status(
                    {
                        "thread_id": "th1",
                        "replay_from": old_offset,
                        "file_dev": st_old.st_dev,
                        "file_ino": st_old.st_ino,
                        "dispatch_id": d1,
                    }
                )
            self.assertEqual(res["status"], "completed")
            self.assertTrue(res.get("replayed_from_start"))
            self.assertIn("recovered after rotation", res["turn"]["final_message"])

    def test_dispatch_cli_outcomes_and_duplicate_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rp = Path(td) / "rollout.jsonl"
            rp.write_text(make_line("session_meta", id="th1") + "\n", encoding="utf-8")
            thread = {
                "thread_id": "th1",
                "rollout_path": str(rp),
                "cwd": "/tmp",
                "model": "gpt-6.2-sol",
                "sandbox_policy": "workspace-write",
                "approval_mode": "on-request",
                "archived": False,
            }

            d_timeout = "55555555-5555-4555-8555-555555555555"
            d_fail = "66666666-6666-4666-8666-666666666666"
            d_ok = "77777777-7777-4777-8777-777777777777"

            with (
                patch.object(self.m, "_resolve_thread", return_value=thread),
                patch.object(self.m, "_find_codex_bin", return_value="/fake/codex"),
            ):
                # 1. Timeout returns submission_unknown; retrying same dispatch_id must NOT re-invoke CLI.
                with patch.object(
                    self.m.subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd=["/fake/codex"], timeout=30)
                ) as mock_run:
                    r_to = self.m._tool_dispatch_to_codex_desktop(
                        {"thread_id": "th1", "message": "hello", "wait_seconds": 0, "dispatch_id": d_timeout}
                    )
                    self.assertEqual(r_to["status"], "submission_unknown")
                    r_dup = self.m._tool_dispatch_to_codex_desktop(
                        {"thread_id": "th1", "message": "hello", "wait_seconds": 0, "dispatch_id": d_timeout}
                    )
                    self.assertEqual(r_dup["status"], "already_dispatched")
                    self.assertEqual(mock_run.call_count, 1)

                # 2. Non-zero exit raises RuntimeError and clears dispatch history so retry is allowed.
                failed_proc = subprocess.CompletedProcess(["/fake/codex"], 1, stdout="", stderr="daemon unavailable")
                with patch.object(self.m.subprocess, "run", return_value=failed_proc):
                    with self.assertRaises(RuntimeError):
                        self.m._tool_dispatch_to_codex_desktop(
                            {"thread_id": "th1", "message": "hello", "wait_seconds": 0, "dispatch_id": d_fail}
                        )
                self.assertNotIn(("th1", d_fail), self.m._RECENT_DISPATCHES)

                # 3. Successful queue with wait_seconds=0 returns queued and blocks duplicate dispatch.
                ok_proc = subprocess.CompletedProcess(
                    ["/fake/codex"], 0, stdout="Queued message msg-123 for thread th1.", stderr=""
                )
                with patch.object(self.m.subprocess, "run", return_value=ok_proc) as mock_run:
                    r_ok = self.m._tool_dispatch_to_codex_desktop(
                        {"thread_id": "th1", "message": "hello", "wait_seconds": 0, "dispatch_id": d_ok}
                    )
                    self.assertEqual(r_ok["status"], "queued")
                    self.assertEqual(r_ok["queued_message_id"], "msg-123")
                    r_dup2 = self.m._tool_dispatch_to_codex_desktop(
                        {"thread_id": "th1", "message": "hello", "wait_seconds": 0, "dispatch_id": d_ok}
                    )
                    self.assertEqual(r_dup2["status"], "already_dispatched")
                    self.assertEqual(mock_run.call_count, 1)

    def test_sqlite_schema_variants_and_invalid_db_skip(self) -> None:
        schemas = [
            (
                "CREATE TABLE threads (id TEXT, created_at INTEGER)",
                "INSERT INTO threads VALUES ('th-newer', 1700000500), ('th-older', 1700000000)",
            ),
            (
                "CREATE TABLE threads (id TEXT, recency_at INTEGER, updated_at INTEGER)",
                "INSERT INTO threads VALUES ('th-newer', NULL, 1700000200), ('th-older', 1700000100, 1700000300)",
            ),
            ("CREATE TABLE threads (id TEXT)", "INSERT INTO threads VALUES ('th-older'), ('th-newer')"),
        ]
        for ddl, insert_sql in schemas:
            with tempfile.TemporaryDirectory() as td:
                home = Path(td)
                valid_db = home / "state_1.sqlite"
                con = sqlite3.connect(valid_db)
                con.execute(ddl)
                con.execute(insert_sql)
                con.commit()
                con.close()

                # Create a newer empty sqlite without a threads table; _find_state_db must skip it.
                empty_db = home / "state_99.sqlite"
                con2 = sqlite3.connect(empty_db)
                con2.execute("CREATE TABLE unrelated (k TEXT)")
                con2.commit()
                con2.close()
                os.utime(valid_db, (1000, 1000))
                os.utime(empty_db, (2000, 2000))

                with patch.object(self.m, "CODEX_HOME", home):
                    found_db = self.m._find_state_db()
                    self.assertEqual(found_db, valid_db)
                    rows = self.m._query_threads(valid_db, limit=5)
                    self.assertEqual([row["thread_id"] for row in rows], ["th-newer", "th-older"])

        with tempfile.TemporaryDirectory() as td:
            with patch.object(self.m, "CODEX_HOME", Path(td)):
                res = self.m._tool_list_codex_threads({})
                self.assertEqual(res["count"], 0)
                self.assertIn("warning", res)

    def test_cli_discovery_skips_binary_without_queue_support(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad_bin = Path(td) / "codex_old"
            good_bin = Path(td) / "codex_new"
            bad_bin.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            good_bin.write_text("#!/bin/sh\nif [ \"$1\" = \"queue\" ]; then exit 0; fi\nexit 1\n", encoding="utf-8")
            bad_bin.chmod(0o755)
            good_bin.chmod(0o755)

            with (
                patch.dict(os.environ, {"CODEX_CLI_PATH": str(bad_bin)}, clear=False),
                patch.object(self.m.shutil, "which", return_value=str(good_bin)),
                patch.object(self.m, "CODEX_HOME", Path(td)),
            ):
                # Also bypass /Applications/ChatGPT.app if present on host by testing capability logic via PATH fallback
                with patch.object(self.m, "_codex_supports_queue", side_effect=lambda p: p == str(good_bin)):
                    self.assertEqual(self.m._find_codex_bin(), str(good_bin))
                with patch.object(self.m, "_codex_supports_queue", return_value=False):
                    with self.assertRaises(RuntimeError):
                        self.m._find_codex_bin()

    def test_malformed_jsonrpc_and_strict_types(self) -> None:
        bad_requests = [
            [],
            {"jsonrpc": "2.0", "id": 1, "method": 123},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": [1]},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": {}}},
        ]
        for bad in bad_requests:
            resp = self.m._handle_request(bad)
            self.assertIsNotNone(resp)
            self.assertTrue("error" in resp or resp["result"]["isError"])

        bad_bool = self.m._handle_request(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "list_codex_threads", "arguments": {"include_archived": "false"}},
            }
        )
        self.assertTrue(bad_bool["result"]["isError"])

    def test_stdio_dual_framing_handshake_and_invalid_env_fallback(self) -> None:
        env = dict(os.environ)
        env["ANTIGRAVITY_TO_CODEX_WAIT_SECONDS"] = "not-a-number"
        env["ANTIGRAVITY_TO_CODEX_PREFIX"] = ""
        proc = subprocess.Popen(
            [sys.executable, str(SERVER_PATH)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        req_init = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
        ).encode("utf-8")
        req_list = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}).encode("utf-8")
        payload = req_init + b"\n" + f"Content-Length: {len(req_list)}\r\n\r\n".encode("ascii") + req_list
        out, err = proc.communicate(payload, timeout=5)
        self.assertEqual(proc.returncode, 0, err.decode("utf-8", errors="replace"))
        self.assertIn(b"falling back to 180", err)
        init, framed_list = out.split(b"\n", 1)
        manifest = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "1.0.0")
        self.assertEqual(
            json.loads(init)["result"]["serverInfo"],
            {"name": manifest["name"], "version": manifest["version"]},
        )
        header, body = framed_list.split(b"\r\n\r\n", 1)
        self.assertEqual(header, f"Content-Length: {len(body)}".encode("ascii"))
        tools = {tool["name"]: tool["inputSchema"]["properties"] for tool in json.loads(body)["result"]["tools"]}
        self.assertEqual(set(tools), {"list_codex_threads", "dispatch_to_codex_desktop", "read_codex_thread_status"})
        self.assertEqual(tools["dispatch_to_codex_desktop"]["prefix"]["default"], "")
        self.assertEqual(
            set(tools["read_codex_thread_status"]),
            {"thread_id", "replay_from", "file_dev", "file_ino", "dispatch_id", "target_turn_id", "wait_seconds", "last_turns"},
        )

    def test_installer_upgrade_preserves_env_and_uninstall_preserves_extra_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "custom-plugin-dir"

            # 1. Fresh install into custom target dir
            r_install = subprocess.run(
                [sys.executable, str(INSTALLER_PATH), "install", "--target-dir", str(target), "--python", sys.executable],
                capture_output=True,
                text=True,
                check=True,
            )
            install_data = json.loads(r_install.stdout)
            self.assertEqual(install_data["plugin_name"], "antigravity-to-codex")
            self.assertFalse(install_data["preserved_existing_env"])

            # 2. Customize mcp_config.json env and add an unrelated user file
            mcp_path = target / "mcp_config.json"
            cfg = json.loads(mcp_path.read_text(encoding="utf-8"))
            cfg["mcpServers"]["bridge"]["env"].update({
                "CODEX_CLI_PATH": "/custom/path/codex",
                "ANTIGRAVITY_TO_CODEX_PREFIX": "[CUSTOM]",
                "ANTIGRAVITY_TO_CODEX_WAIT_SECONDS": "75",
            })
            mcp_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            extra_file = target / "user-notes.txt"
            extra_file.write_text("keep me", encoding="utf-8")

            # 3. Upgrade install should preserve custom env entries
            r_upgrade = subprocess.run(
                [sys.executable, str(INSTALLER_PATH), "install", "--target-dir", str(target), "--python", sys.executable],
                capture_output=True,
                text=True,
                check=True,
            )
            upgrade_data = json.loads(r_upgrade.stdout)
            self.assertTrue(upgrade_data["preserved_existing_env"])
            self.assertEqual(upgrade_data["prefix"], "[CUSTOM]")
            self.assertEqual(upgrade_data["wait_seconds"], "75")
            upgraded_cfg = json.loads(mcp_path.read_text(encoding="utf-8"))
            self.assertEqual(upgraded_cfg["mcpServers"]["bridge"]["env"]["CODEX_CLI_PATH"], "/custom/path/codex")

            # 4. Status reports configured python and completeness accurately
            r_status = subprocess.run(
                [sys.executable, str(INSTALLER_PATH), "status", "--target-dir", str(target)],
                capture_output=True,
                text=True,
                check=True,
            )
            status_data = json.loads(r_status.stdout)
            self.assertTrue(status_data["installed"])
            self.assertEqual(status_data["configured_python"], str(Path(sys.executable).resolve()))
            self.assertTrue(status_data["configured_python_valid"])

            # 5. Uninstall removes only managed plugin files and preserves user-notes.txt
            r_uninstall = subprocess.run(
                [sys.executable, str(INSTALLER_PATH), "uninstall", "--target-dir", str(target)],
                capture_output=True,
                text=True,
                check=True,
            )
            uninstall_data = json.loads(r_uninstall.stdout)
            self.assertFalse((target / "server.py").exists())
            self.assertFalse((target / "plugin.json").exists())
            self.assertTrue(extra_file.is_file())
            self.assertEqual(uninstall_data["preserved_extra_files"], ["user-notes.txt"])

            # 6. Refuse to overwrite directory belonging to a different plugin
            other_dir = Path(td) / "other-plugin"
            other_dir.mkdir()
            (other_dir / "plugin.json").write_text(json.dumps({"name": "some-other-plugin"}), encoding="utf-8")
            r_refuse = subprocess.run(
                [sys.executable, str(INSTALLER_PATH), "install", "--target-dir", str(other_dir), "--python", sys.executable],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r_refuse.returncode, 0)

    def test_cli_start_failure_allows_retry_and_assistant_quoted_marker_not_deduped(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d_retry = "88888888-8888-4888-8888-888888888888"
            d_quoted = "99999999-9999-4999-8999-999999999999"
            rp = Path(td) / "rollout.jsonl"
            rp.write_text(
                "\n".join(
                    [
                        make_evt("task_started", "t_prev", turn_attribution={"turn_trigger": "user"}),
                        make_user_evt("t_prev", "please summarize"),
                        make_evt(
                            "task_complete",
                            "t_prev",
                            last_agent_message=f"Quoted marker:\n[agy-dispatch:{d_quoted}]",
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            thread = {
                "thread_id": "th1",
                "rollout_path": str(rp),
                "cwd": "/tmp",
                "model": "gpt-6.2-sol",
                "sandbox_policy": "workspace-write",
                "approval_mode": "on-request",
                "archived": False,
            }
            ok_proc = subprocess.CompletedProcess(
                ["/fake/codex"], 0, stdout="Queued message msg-999 for thread th1.", stderr=""
            )
            with (
                patch.object(self.m, "_resolve_thread", return_value=thread),
                patch.object(self.m, "_find_codex_bin", return_value="/fake/codex"),
            ):
                # CLI fails to start -> must NOT block subsequent retry with same dispatch_id
                with patch.object(self.m.subprocess, "run", side_effect=FileNotFoundError("gone")):
                    with self.assertRaises(FileNotFoundError):
                        self.m._tool_dispatch_to_codex_desktop(
                            {"thread_id": "th1", "message": "hello", "wait_seconds": 0, "dispatch_id": d_retry}
                        )
                with patch.object(self.m.subprocess, "run", return_value=ok_proc):
                    r_ok = self.m._tool_dispatch_to_codex_desktop(
                        {"thread_id": "th1", "message": "hello", "wait_seconds": 0, "dispatch_id": d_retry}
                    )
                    self.assertEqual(r_ok["status"], "queued")

                # Assistant quoting marker must NOT trigger false already_dispatched
                with patch.object(self.m.subprocess, "run", return_value=ok_proc):
                    r_quoted = self.m._tool_dispatch_to_codex_desktop(
                        {"thread_id": "th1", "message": "real dispatch", "wait_seconds": 0, "dispatch_id": d_quoted}
                    )
                    self.assertEqual(r_quoted["status"], "queued")

    def test_malformed_marker_ignored_and_unverified_pair_rejected_on_late_replay(self) -> None:
        d_req = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        d_other = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        msg_other, _ = self.m._attach_dispatch_marker("【AGY】 other task", d_other)

        with tempfile.TemporaryDirectory() as td:
            rp = Path(td) / "rollout.jsonl"
            part1 = "\n".join(
                [
                    make_evt("task_started", "t_bad", turn_attribution={"turn_trigger": "queue"}),
                    make_user_evt("t_bad", "weird\n[agy-dispatch:" + ("-" * 36) + "]"),
                    make_evt("task_started", "t_other", turn_attribution={"turn_trigger": "queue"}),
                    make_user_evt("t_other", msg_other),
                ]
            ) + "\n"
            part2 = make_evt("task_complete", "t_other", last_agent_message="wrong turn reply") + "\n"
            rp.write_text(part1 + part2, encoding="utf-8")
            late_offset = len(part1.encode("utf-8"))

            thread = {
                "thread_id": "th1",
                "rollout_path": str(rp),
                "cwd": "/tmp",
                "model": "gpt-6.2-sol",
                "sandbox_policy": "workspace-write",
                "approval_mode": "on-request",
                "archived": False,
            }
            with patch.object(self.m, "_resolve_thread", return_value=thread):
                # Even though late_offset skips UserMessage of t_other and only sees task_complete,
                # rescanning from 0 catches that t_other does not match d_req and ignores malformed 36-hyphen marker.
                with self.assertRaises(ValueError):
                    self.m._tool_read_codex_thread_status(
                        {"thread_id": "th1", "replay_from": late_offset, "target_turn_id": "t_other", "dispatch_id": d_req}
                    )
                with rp.open("a", encoding="utf-8") as fh:
                    fh.write(make_evt("task_started", "t_pending", turn_attribution={"turn_trigger": "queue"}) + "\n")
                pending = self.m._tool_read_codex_thread_status(
                    {"thread_id": "th1", "replay_from": late_offset, "target_turn_id": "t_pending", "dispatch_id": d_req}
                )
                self.assertEqual(pending["status"], "unobserved")
                self.assertNotIn("turn", pending)

    def test_installer_rejects_symlinks_non_empty_unmanaged_dir_and_rolls_back_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Non-empty dir without manifest must be rejected
            unmanaged = root / "unmanaged"
            unmanaged.mkdir()
            (unmanaged / "random.txt").write_text("data", encoding="utf-8")
            r_unmanaged = subprocess.run(
                [sys.executable, str(INSTALLER_PATH), "install", "--target-dir", str(unmanaged), "--python", sys.executable],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r_unmanaged.returncode, 0)

            # 2. Symlinked managed subdirectory must be rejected
            outside = root / "outside"
            outside.mkdir()
            sym_target = root / "sym-plugin"
            sym_target.mkdir()
            (sym_target / "assets").symlink_to(outside)
            r_sym = subprocess.run(
                [sys.executable, str(INSTALLER_PATH), "install", "--target-dir", str(sym_target), "--python", sys.executable],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r_sym.returncode, 0)
            self.assertFalse((outside / "logo.png").exists())

            # 3. Mid-upgrade failure rolls back previously installed files cleanly
            rb_target = root / "rollback-plugin"
            subprocess.run(
                [sys.executable, str(INSTALLER_PATH), "install", "--target-dir", str(rb_target), "--python", sys.executable],
                capture_output=True,
                text=True,
                check=True,
            )
            marker_content = "# previous server snapshot\n"
            (rb_target / "server.py").write_text(marker_content, encoding="utf-8")

            orig_write = self.inst._atomic_write_bytes
            calls = {"n": 0}

            def flaky_write(dst: Path, data: bytes, *, mode: int | None = None) -> None:
                calls["n"] += 1
                if dst.name == "plugin.json":
                    raise OSError("simulated disk full")
                orig_write(dst, data, mode=mode)

            args = self.inst.argparse.Namespace(
                target_dir=str(rb_target),
                python=sys.executable,
                wait_seconds=None,
                prefix=None,
            )
            with patch.object(self.inst, "_atomic_write_bytes", side_effect=flaky_write):
                with self.assertRaises(OSError):
                    self.inst.cmd_install(args)
            self.assertEqual((rb_target / "server.py").read_text(encoding="utf-8"), marker_content)


if __name__ == "__main__":
    unittest.main()
