#!/usr/bin/env python3
"""Zero-dependency installer/uninstaller for the Antigravity to Codex plugin."""

from __future__ import annotations

import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent
PLUGIN_NAME = "antigravity-to-codex"
DEFAULT_TARGET = Path.home() / ".gemini" / "config" / "plugins" / PLUGIN_NAME
PLUGIN_FILES = [
    "plugin.json",
    "mcp_config.json",
    "server.py",
    "assets/logo.png",
    "rules/AGENTS.md",
    "skills/antigravity-to-codex/SKILL.md",
]
PLUGIN_SUBDIRS = ("skills/antigravity-to-codex", "skills", "rules", "assets")
ENV_WAIT_KEY = "ANTIGRAVITY_TO_CODEX_WAIT_SECONDS"
ENV_PREFIX_KEY = "ANTIGRAVITY_TO_CODEX_PREFIX"


def _get_codex_home(env_override: dict[str, str] | None = None) -> Path:
    raw = (env_override or {}).get("CODEX_HOME") or os.environ.get("CODEX_HOME") or "~/.codex"
    return Path(os.path.expanduser(raw)).resolve()


def _check_python_310(path: Path) -> tuple[bool, str]:
    if not path.is_file() or not os.access(path, os.X_OK):
        return False, "not an executable file"
    try:
        proc = subprocess.run(
            [str(path), "-c", "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}')"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout).strip() or f"exit code {proc.returncode}"
    ver_str = (proc.stdout or "").strip()
    parts = ver_str.split(".")
    try:
        major, minor = int(parts[0]), int(parts[1])
    except (IndexError, ValueError):
        return False, f"unexpected version output: {ver_str!r}"
    if (major, minor) < (3, 10):
        return False, f"Python {ver_str} is below required 3.10+"
    return True, ver_str


def _resolve_python(explicit: str | None) -> tuple[str, str]:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        ok, info = _check_python_310(p)
        if not ok:
            raise SystemExit(f"Invalid --python executable {p}: {info}")
        return str(p), info

    seen: set[str] = set()
    failures: list[str] = []
    for candidate in (
        shutil.which("python3"),
        sys.executable,
        "/opt/homebrew/bin/python3",
        "/usr/local/bin/python3",
        "/usr/bin/python3",
    ):
        if not candidate:
            continue
        resolved = os.path.abspath(candidate)
        if resolved in seen:
            continue
        seen.add(resolved)
        ok, info = _check_python_310(Path(resolved))
        if ok:
            return resolved, info
        failures.append(f"{resolved} ({info})")
    raise SystemExit("Could not locate a working Python 3.10+ executable. Checked: " + "; ".join(failures))


def _codex_supports_queue(path: str) -> bool:
    try:
        proc = subprocess.run([path, "queue", "--help"], capture_output=True, text=True, timeout=5)
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _find_codex(env_override: dict[str, str] | None = None) -> tuple[str | None, list[str]]:
    codex_home = _get_codex_home(env_override)
    cli_env = ((env_override or {}).get("CODEX_CLI_PATH") or os.environ.get("CODEX_CLI_PATH", "")).strip()
    seen: set[str] = set()
    without_queue: list[str] = []
    for candidate in (
        cli_env,
        "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
        str(codex_home / "packages/app-server-daemon/current/bin/codex"),
        shutil.which("codex") or "",
    ):
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        if Path(candidate).is_file() and os.access(candidate, os.X_OK):
            if _codex_supports_queue(candidate):
                return candidate, without_queue
            without_queue.append(candidate)
    return None, without_queue


def _assert_safe_managed_paths(target: Path) -> None:
    """Reject symlinks on target or any managed path/parent so operations never escape target."""
    if target.is_symlink():
        raise SystemExit(f"Refusing to operate on symlinked target directory: {target}")
    if target.exists() and not target.is_dir():
        raise SystemExit(f"Refusing to operate on non-directory target path: {target}")

    resolved_root = target.resolve()
    paths_to_check = list(PLUGIN_FILES) + ["__pycache__"]
    for rel in paths_to_check:
        cur = target
        for part in Path(rel).parts:
            cur = cur / part
            if cur.is_symlink():
                raise SystemExit(f"Refusing to traverse or modify symlinked path inside target: {cur}")
        if cur.exists():
            resolved_cur = cur.resolve()
            try:
                resolved_cur.relative_to(resolved_root)
            except ValueError:
                raise SystemExit(f"Refusing to operate on path resolving outside target: {cur}")


def _atomic_write_bytes(dst: Path, data: bytes, *, mode: int | None = None) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=str(dst.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_bytes(data)
        if mode is not None:
            tmp_path.chmod(mode)
        os.replace(tmp_path, dst)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _read_json_strict(path: Path) -> tuple[bool, dict[str, Any] | None, str]:
    """Return (exists, parsed_dict_or_none, error_reason)."""
    if not path.exists():
        return False, None, ""
    if path.is_symlink() or not path.is_file():
        return True, None, "not a regular file"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return True, None, str(exc)
    if not isinstance(data, dict):
        return True, None, "JSON root is not an object"
    return True, data, ""


def _bridge_config(config: dict[str, Any] | None) -> dict[str, Any]:
    servers = (config or {}).get("mcpServers")
    bridge = servers.get("bridge") if isinstance(servers, dict) else None
    return bridge if isinstance(bridge, dict) else {}


def _merge_mcp_config(
    template_cfg: dict[str, Any],
    existing_cfg: dict[str, Any] | None,
    *,
    python_path: str,
    wait_seconds: int | None,
    prefix: str | None,
) -> tuple[dict[str, Any], bool]:
    merged = deepcopy(template_cfg)
    server_cfg = merged["mcpServers"]["bridge"]
    env = dict(server_cfg.get("env") or {})
    existing_env = _bridge_config(existing_cfg).get("env")
    if isinstance(existing_env, dict):
        env.update((key, value) for key, value in existing_env.items() if isinstance(key, str) and isinstance(value, str))

    if wait_seconds is not None:
        env[ENV_WAIT_KEY] = str(max(0, min(900, wait_seconds)))
    if prefix is not None:
        env[ENV_PREFIX_KEY] = prefix

    server_cfg["command"] = python_path
    server_cfg["env"] = env
    return merged, isinstance(existing_env, dict)


def cmd_install(args: argparse.Namespace) -> int:
    target = Path(args.target_dir).expanduser()
    _assert_safe_managed_paths(target)
    target = target.resolve()
    python_path, python_version = _resolve_python(args.python)

    missing_sources = [rel for rel in PLUGIN_FILES if not (REPO_ROOT / rel).is_file()]
    if missing_sources:
        raise SystemExit(f"Cannot install: missing source files in {REPO_ROOT}: {', '.join(missing_sources)}")

    if target.exists():
        has_entries = any(target.iterdir())
        manifest_exists, existing_manifest, manifest_err = _read_json_strict(target / "plugin.json")
        if manifest_exists:
            if existing_manifest is None:
                raise SystemExit(f"Refusing to install into {target}: unreadable plugin.json ({manifest_err}).")
            if existing_manifest.get("name") != PLUGIN_NAME:
                raise SystemExit(
                    f"Refusing to install into {target}: directory already belongs to another plugin ({existing_manifest.get('name')!r})."
                )
        elif has_entries:
            raise SystemExit(
                f"Refusing to install into non-empty directory without {PLUGIN_NAME} manifest: {target}"
            )

    _, existing_mcp, _ = _read_json_strict(target / "mcp_config.json")
    template_mcp = json.loads((REPO_ROOT / "mcp_config.json").read_text(encoding="utf-8"))
    merged_mcp, preserved_config = _merge_mcp_config(
        template_mcp,
        existing_mcp,
        python_path=python_path,
        wait_seconds=args.wait_seconds,
        prefix=args.prefix,
    )

    # Prepare full payload in memory before touching target, and write plugin.json LAST
    # with full rollback on any mid-install failure.
    write_plan: list[tuple[str, bytes, int | None]] = []
    for rel in PLUGIN_FILES:
        if rel in ("mcp_config.json", "plugin.json"):
            continue
        mode = 0o755 if rel == "server.py" else None
        write_plan.append((rel, (REPO_ROOT / rel).read_bytes(), mode))
    write_plan.append(
        ("mcp_config.json", (json.dumps(merged_mcp, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), None)
    )
    write_plan.append(("plugin.json", (REPO_ROOT / "plugin.json").read_bytes(), None))

    backups: dict[str, tuple[bytes, int] | None] = {}
    target_existed = target.exists()
    for rel, _, _ in write_plan:
        dst = target / rel
        if dst.is_file():
            backups[rel] = (dst.read_bytes(), dst.stat().st_mode & 0o777)
        else:
            backups[rel] = None

    target.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    try:
        for rel, data, mode in write_plan:
            _atomic_write_bytes(target / rel, data, mode=mode)
            written.append(rel)
    except Exception:
        for rel in reversed(written):
            dst = target / rel
            prev = backups[rel]
            if prev is None:
                dst.unlink(missing_ok=True)
            else:
                try:
                    _atomic_write_bytes(dst, prev[0], mode=prev[1])
                except Exception:
                    pass
        _prune_empty_dirs(target, PLUGIN_SUBDIRS)
        if not target_existed:
            try:
                target.rmdir()
            except OSError:
                pass
        raise

    server_env = merged_mcp["mcpServers"]["bridge"]["env"]
    codex_bin, without_queue = _find_codex(server_env)
    result: dict[str, Any] = {
        "installed": str(target),
        "plugin_name": PLUGIN_NAME,
        "python": python_path,
        "python_version": python_version,
        "codex_cli": codex_bin or "not found (set CODEX_CLI_PATH in mcp_config.json if installed elsewhere)",
        "codex_queue_supported": bool(codex_bin),
        "wait_seconds": server_env.get(ENV_WAIT_KEY, "180"),
        "prefix": server_env.get(ENV_PREFIX_KEY, "【AGY】"),
        "preserved_existing_env": preserved_config,
    }
    if not codex_bin and without_queue:
        result["codex_cli_warning"] = (
            f"Found codex CLI ({', '.join(without_queue)}), but none support `codex queue`."
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _prune_empty_dirs(root: Path, rel_dirs: tuple[str, ...]) -> None:
    for rel in rel_dirs:
        d = root / rel
        if d.is_dir() and not d.is_symlink():
            try:
                d.rmdir()
            except OSError:
                pass


def cmd_uninstall(args: argparse.Namespace) -> int:
    target = Path(args.target_dir).expanduser()
    _assert_safe_managed_paths(target)
    target = target.resolve()
    removed: list[str] = []
    preserved_extra: list[str] = []

    if target.exists():
        manifest_exists, manifest, manifest_err = _read_json_strict(target / "plugin.json")
        if not manifest_exists or manifest is None or manifest.get("name") != PLUGIN_NAME:
            detail = f" ({manifest_err})" if manifest_err else ""
            raise SystemExit(f"Refusing to remove {target}: missing valid {PLUGIN_NAME} manifest{detail}.")

        for rel in PLUGIN_FILES:
            p = target / rel
            if p.is_file() and not p.is_symlink():
                p.unlink()
                removed.append(str(p))

        pycache = target / "__pycache__"
        if pycache.is_dir() and not pycache.is_symlink():
            for pyc in pycache.glob("server.*.pyc"):
                if pyc.is_file() and not pyc.is_symlink():
                    pyc.unlink()
                    removed.append(str(pyc))
            _prune_empty_dirs(target, ("__pycache__",))

        _prune_empty_dirs(target, PLUGIN_SUBDIRS)

        remaining = sorted(str(p.relative_to(target)) for p in target.rglob("*"))
        if remaining:
            preserved_extra = remaining
        else:
            try:
                target.rmdir()
                removed.append(str(target))
            except OSError:
                pass

    if target == DEFAULT_TARGET.resolve():
        mcp_cache = Path.home() / ".gemini" / "antigravity" / "mcp" / f"{PLUGIN_NAME}_bridge"
        if mcp_cache.exists() and not mcp_cache.is_symlink():
            shutil.rmtree(mcp_cache)
            removed.append(str(mcp_cache))

    out: dict[str, Any] = {"uninstalled": removed}
    if preserved_extra:
        out["preserved_extra_files"] = preserved_extra
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    target = Path(args.target_dir).expanduser().resolve()
    manifest_exists, manifest, _ = _read_json_strict(target / "plugin.json")
    manifest_matches = manifest_exists and manifest is not None and manifest.get("name") == PLUGIN_NAME
    missing_files = [rel for rel in PLUGIN_FILES if not (target / rel).is_file()] if manifest_matches else list(PLUGIN_FILES)
    installed = manifest_matches and not missing_files
    version = manifest.get("version") if manifest_matches else None

    configured_python = None
    configured_python_valid = None
    configured_python_info = None
    configured_env: dict[str, str] | None = None
    if manifest_matches:
        _, mcp_cfg, _ = _read_json_strict(target / "mcp_config.json")
        bridge_cfg = _bridge_config(mcp_cfg)
        cmd = bridge_cfg.get("command")
        if isinstance(cmd, str):
            configured_python = cmd
            resolved_cmd = shutil.which(cmd) if os.sep not in cmd else cmd
            if resolved_cmd:
                configured_python_valid, configured_python_info = _check_python_310(Path(resolved_cmd))
            else:
                configured_python_valid, configured_python_info = False, f"{cmd!r} not found in PATH"
        env = bridge_cfg.get("env")
        if isinstance(env, dict):
            configured_env = {key: value for key, value in env.items() if isinstance(key, str) and isinstance(value, str)}

    detected_python = None
    detected_python_version = None
    try:
        detected_python, detected_python_version = _resolve_python(args.python)
    except SystemExit as exc:
        detected_python_version = str(exc)

    codex_bin, without_queue = _find_codex(configured_env)
    out: dict[str, Any] = {
        "installed": installed,
        "manifest_found": manifest_matches,
        "target": str(target),
        "plugin_name": PLUGIN_NAME,
        "version": version,
        "missing_files": missing_files if manifest_matches else [],
        "configured_python": configured_python,
        "configured_python_valid": configured_python_valid,
        "configured_python_info": configured_python_info,
        "configured_env": configured_env,
        "detected_python": detected_python,
        "detected_python_version": detected_python_version,
        "codex_home": str(_get_codex_home(configured_env)),
        "codex_cli": codex_bin,
        "codex_queue_supported": bool(codex_bin),
    }
    if not codex_bin and without_queue:
        out["codex_cli_warning"] = f"Found codex CLI ({', '.join(without_queue)}), but none support `codex queue`."
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Install or manage the Antigravity to Codex plugin.")
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("install", "uninstall", "status"):
        sp = sub.add_parser(name)
        sp.add_argument("--target-dir", default=str(DEFAULT_TARGET), help=f"Install directory (default: {DEFAULT_TARGET})")
        sp.add_argument("--python", default=None, help="Explicit Python 3.10+ executable path")
        if name == "install":
            sp.add_argument("--wait-seconds", type=int, default=None, help="Default wait timeout in seconds (0-900)")
            sp.add_argument("--prefix", default=None, help="Default message prefix (default: 【AGY】)")

    args = parser.parse_args()
    return {"install": cmd_install, "uninstall": cmd_uninstall, "status": cmd_status}[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
