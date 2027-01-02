"""Idempotent installer, health doctor, and uninstaller for coding CLIs."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
import sys
from importlib import resources
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import __version__, ledger, paths

SUPPORTED_CLIENTS = ("claude", "antigravity", "codex", "gemini")

_CODEX_SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")


def _resolve_home(home: Optional[Path] = None) -> Path:
    return Path(home) if home is not None else Path.home()


def _is_ephemeral_path(raw_path: str) -> bool:
    norm = raw_path.replace("\\", "/")
    return any(
        marker in norm
        for marker in ("/.cache/uv/", "/uv/archive", "/uv/tools/.tmp", "/var/folders/", "/tmp/")
    )


def resolve_commands(
    python_path: Optional[str] = None,
    binary_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Resolve the command/args to register in MCP configs and hooks."""
    candidate_bin = binary_path if binary_path is not None else shutil.which("session-bridge")
    if candidate_bin and not _is_ephemeral_path(candidate_bin):
        hook_prefix = shlex.quote(candidate_bin)
        return {
            "mcp_command": candidate_bin,
            "mcp_args": ["serve"],
            "hook_prefix": hook_prefix,
            "ephemeral": False,
            "warning": "",
        }

    py = python_path or sys.executable or "python3"
    ephemeral = _is_ephemeral_path(py) or bool(candidate_bin and _is_ephemeral_path(candidate_bin))
    warning = (
        "Running from an ephemeral environment; install persistently with "
        "`uv tool install session-bridge-hub` or `pipx install session-bridge-hub` for fast, reliable hooks."
        if ephemeral
        else ""
    )
    return {
        "mcp_command": py,
        "mcp_args": ["-m", "session_bridge", "serve"],
        "hook_prefix": f"{shlex.quote(py)} -m session_bridge",
        "ephemeral": ephemeral,
        "warning": warning,
    }


def _safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _safe_access_state(path: Path) -> str:
    try:
        return "exists" if path.exists() else "missing"
    except PermissionError:
        return "permission_denied"
    except OSError:
        return "error"


def detect_clients(home: Optional[Path] = None) -> Dict[str, bool]:
    h = _resolve_home(home)
    c_roots = paths.claude_roots(h)
    a_dirs = [d for _, d in paths.antigravity_app_dirs(h)]
    a_cfg = paths.antigravity_config_roots(h)
    x_roots = paths.codex_roots(h)
    g_roots = paths.gemini_roots(h)

    return {
        "claude": (
            _safe_is_dir(c_roots["base_dir"])
            or _safe_is_file(c_roots["mcp_config"])
            or (home is None and shutil.which("claude") is not None)
        ),
        "antigravity": (
            _safe_is_dir(a_cfg["config_dir"])
            or any(_safe_is_dir(d) for d in a_dirs)
            or (home is None and shutil.which("agy") is not None)
        ),
        "codex": (
            _safe_is_dir(x_roots["base_dir"])
            or (home is None and shutil.which("codex") is not None)
        ),
        "gemini": (
            _safe_is_file(g_roots["settings_file"])
            or _safe_is_dir(g_roots["tmp_dir"])
            or (home is None and shutil.which("gemini") is not None)
        ),
    }


def _read_json(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def _write_json_atomic(path: Path, data: Dict[str, Any], default_mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else default_mode
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        tmp.chmod(mode)
    except OSError:
        pass
    os.replace(tmp, path)


def _write_text_atomic(path: Path, content: str, default_mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else default_mode
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(content, encoding="utf-8")
    try:
        tmp.chmod(mode)
    except OSError:
        pass
    os.replace(tmp, path)


def _read_packaged_skill(client: str) -> str:
    filename = f"{client}.md"
    try:
        pkg_files = resources.files("session_bridge.skills")
        return (pkg_files / filename).read_text(encoding="utf-8")
    except Exception:
        fallback = Path(__file__).resolve().parent / "skills" / filename
        return fallback.read_text(encoding="utf-8")


def _is_bridge_hook_cmd(cmd: str) -> bool:
    low = cmd.lower()
    return "session-bridge" in low or "session_bridge" in low


def _upsert_claude_hook_event(events: List[Any], hook_cmd: str) -> None:
    for group in events:
        if not isinstance(group, dict):
            continue
        inner = group.get("hooks")
        if not isinstance(inner, list):
            continue
        for item in inner:
            if isinstance(item, dict) and _is_bridge_hook_cmd(str(item.get("command") or "")):
                item["type"] = "command"
                item["command"] = hook_cmd
                item["timeout"] = 5
                return
    events.append({
        "hooks": [
            {
                "type": "command",
                "command": hook_cmd,
                "timeout": 5,
            }
        ]
    })


def _remove_claude_hook_event(events: List[Any]) -> Tuple[List[Any], bool]:
    changed = False
    new_events: List[Any] = []
    for group in events:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            new_events.append(group)
            continue
        kept = []
        for item in group["hooks"]:
            if isinstance(item, dict) and _is_bridge_hook_cmd(str(item.get("command") or "")):
                changed = True
                continue
            kept.append(item)
        if kept:
            updated_group = dict(group)
            updated_group["hooks"] = kept
            new_events.append(updated_group)
        elif not group.get("hooks"):
            new_events.append(group)
    return new_events, changed


def _upsert_gemini_hook_event(events: List[Any], hook_cmd: str) -> None:
    for group in events:
        if not isinstance(group, dict):
            continue
        inner = group.get("hooks")
        if not isinstance(inner, list):
            continue
        for item in inner:
            if isinstance(item, dict) and (
                item.get("name") == "session-bridge-inbox"
                or _is_bridge_hook_cmd(str(item.get("command") or ""))
            ):
                item["name"] = "session-bridge-inbox"
                item["type"] = "command"
                item["command"] = hook_cmd
                return
    events.append({
        "matcher": "*",
        "hooks": [
            {
                "name": "session-bridge-inbox",
                "type": "command",
                "command": hook_cmd,
            }
        ],
    })


def _remove_gemini_hook_event(events: List[Any]) -> Tuple[List[Any], bool]:
    changed = False
    new_events: List[Any] = []
    for group in events:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            new_events.append(group)
            continue
        kept = []
        for item in group["hooks"]:
            if isinstance(item, dict) and (
                item.get("name") == "session-bridge-inbox"
                or _is_bridge_hook_cmd(str(item.get("command") or ""))
            ):
                changed = True
                continue
            kept.append(item)
        if kept:
            updated_group = dict(group)
            updated_group["hooks"] = kept
            new_events.append(updated_group)
    return new_events, changed


def _is_codex_bridge_section(header: str) -> bool:
    norm = header.strip().replace('"', "")
    return norm == "mcp_servers.session-bridge" or norm.startswith("mcp_servers.session-bridge.")


def _remove_codex_mcp_toml(text: str) -> Tuple[str, bool]:
    lines = text.splitlines(keepends=True)
    out: List[str] = []
    skipping = False
    removed = False
    for line in lines:
        m = _CODEX_SECTION_RE.match(line)
        if m:
            if _is_codex_bridge_section(m.group(1)):
                skipping = True
                removed = True
                continue
            skipping = False
        if not skipping:
            out.append(line)
    result = "".join(out)
    while "\n\n\n" in result:
        result = result.replace("\n\n\n", "\n\n")
    return result, removed


def _toml_str(val: str) -> str:
    return json.dumps(val, ensure_ascii=False)


def _upsert_codex_mcp_toml(text: str, command: str, args: List[str]) -> str:
    cleaned, _ = _remove_codex_mcp_toml(text)
    args_lit = ", ".join(_toml_str(a) for a in args)
    block = (
        "[mcp_servers.session-bridge]\n"
        f"command = {_toml_str(command)}\n"
        f"args = [{args_lit}]\n"
    )
    stripped = cleaned.rstrip()
    if not stripped:
        return block
    return stripped + "\n\n" + block


def _has_codex_mcp_toml(text: str) -> bool:
    for line in text.splitlines():
        m = _CODEX_SECTION_RE.match(line)
        if m and _is_codex_bridge_section(m.group(1)):
            return True
    return False


def _install_claude(home: Path, cmd_info: Dict[str, Any], dry_run: bool) -> Dict[str, Any]:
    r = paths.claude_roots(home)
    hook_cmd = f"{cmd_info['hook_prefix']} hook claude 2>/dev/null || true"

    mcp_data = _read_json(r["mcp_config"])
    mcp_servers = mcp_data.setdefault("mcpServers", {})
    mcp_servers["session-bridge"] = {
        "type": "stdio",
        "command": cmd_info["mcp_command"],
        "args": list(cmd_info["mcp_args"]),
        "env": {},
    }

    settings_data = _read_json(r["settings_file"])
    hooks_obj = settings_data.setdefault("hooks", {})
    for ev in ("SessionStart", "UserPromptSubmit"):
        ev_list = hooks_obj.get(ev)
        if not isinstance(ev_list, list):
            ev_list = []
            hooks_obj[ev] = ev_list
        _upsert_claude_hook_event(ev_list, hook_cmd)

    skill_content = _read_packaged_skill("claude")

    if not dry_run:
        _write_json_atomic(r["mcp_config"], mcp_data, default_mode=0o600)
        _write_json_atomic(r["settings_file"], settings_data, default_mode=0o644)
        _write_text_atomic(r["skill_file"], skill_content, default_mode=0o644)

    return {
        "client": "claude",
        "mcp_config": str(r["mcp_config"]),
        "hooks_file": str(r["settings_file"]),
        "skill_file": str(r["skill_file"]),
        "hooks": ["SessionStart", "UserPromptSubmit"],
    }


def _install_antigravity(home: Path, cmd_info: Dict[str, Any], dry_run: bool) -> Dict[str, Any]:
    r = paths.antigravity_config_roots(home)
    hook_cmd = f"{cmd_info['hook_prefix']} hook antigravity 2>/dev/null || printf '{{}}\\n'"

    mcp_data = _read_json(r["mcp_config"])
    mcp_servers = mcp_data.setdefault("mcpServers", {})
    mcp_servers["session-bridge"] = {
        "command": cmd_info["mcp_command"],
        "args": list(cmd_info["mcp_args"]),
    }

    hooks_data = _read_json(r["hooks_file"])
    hooks_data["session-bridge-inbox"] = {
        "SessionStart": [{"type": "command", "command": hook_cmd, "timeout": 5}],
        "PreInvocation": [{"type": "command", "command": hook_cmd, "timeout": 5}],
    }

    skill_content = _read_packaged_skill("antigravity")

    if not dry_run:
        _write_json_atomic(r["mcp_config"], mcp_data, default_mode=0o644)
        _write_json_atomic(r["hooks_file"], hooks_data, default_mode=0o644)
        _write_text_atomic(r["skill_file"], skill_content, default_mode=0o644)

    return {
        "client": "antigravity",
        "mcp_config": str(r["mcp_config"]),
        "hooks_file": str(r["hooks_file"]),
        "skill_file": str(r["skill_file"]),
        "hooks": ["SessionStart", "PreInvocation"],
    }


def _install_codex(home: Path, cmd_info: Dict[str, Any], dry_run: bool) -> Dict[str, Any]:
    r = paths.codex_roots(home)
    existing = r["config_file"].read_text(encoding="utf-8") if r["config_file"].is_file() else ""
    updated_toml = _upsert_codex_mcp_toml(existing, cmd_info["mcp_command"], list(cmd_info["mcp_args"]))
    skill_content = _read_packaged_skill("codex")

    if not dry_run:
        _write_text_atomic(r["config_file"], updated_toml, default_mode=0o644)
        _write_text_atomic(r["skill_file"], skill_content, default_mode=0o644)

    return {
        "client": "codex",
        "mcp_config": str(r["config_file"]),
        "hooks_file": None,
        "skill_file": str(r["skill_file"]),
        "hooks": [],
    }


def _install_gemini(home: Path, cmd_info: Dict[str, Any], dry_run: bool) -> Dict[str, Any]:
    r = paths.gemini_roots(home)
    hook_cmd = f"{cmd_info['hook_prefix']} hook gemini 2>/dev/null || printf '{{}}\\n'"

    settings_data = _read_json(r["settings_file"])
    mcp_servers = settings_data.setdefault("mcpServers", {})
    mcp_servers["session-bridge"] = {
        "command": cmd_info["mcp_command"],
        "args": list(cmd_info["mcp_args"]),
    }

    hooks_obj = settings_data.setdefault("hooks", {})
    for ev in ("SessionStart", "BeforeAgent"):
        ev_list = hooks_obj.get(ev)
        if not isinstance(ev_list, list):
            ev_list = []
            hooks_obj[ev] = ev_list
        _upsert_gemini_hook_event(ev_list, hook_cmd)

    skill_content = _read_packaged_skill("gemini")

    if not dry_run:
        _write_json_atomic(r["settings_file"], settings_data, default_mode=0o644)
        _write_text_atomic(r["skill_file"], skill_content, default_mode=0o644)

    return {
        "client": "gemini",
        "mcp_config": str(r["settings_file"]),
        "hooks_file": str(r["settings_file"]),
        "skill_file": str(r["skill_file"]),
        "hooks": ["SessionStart", "BeforeAgent"],
    }


def _uninstall_claude(home: Path, dry_run: bool) -> Dict[str, Any]:
    r = paths.claude_roots(home)
    changed_files: List[str] = []

    if r["mcp_config"].is_file():
        data = _read_json(r["mcp_config"])
        servers = data.get("mcpServers")
        if isinstance(servers, dict) and "session-bridge" in servers:
            del servers["session-bridge"]
            changed_files.append(str(r["mcp_config"]))
            if not dry_run:
                _write_json_atomic(r["mcp_config"], data)

    if r["settings_file"].is_file():
        data = _read_json(r["settings_file"])
        hooks_obj = data.get("hooks")
        if isinstance(hooks_obj, dict):
            file_changed = False
            for ev in ("SessionStart", "UserPromptSubmit"):
                if isinstance(hooks_obj.get(ev), list):
                    kept, did = _remove_claude_hook_event(hooks_obj[ev])
                    if did:
                        hooks_obj[ev] = kept
                        file_changed = True
            if file_changed:
                changed_files.append(str(r["settings_file"]))
                if not dry_run:
                    _write_json_atomic(r["settings_file"], data)

    if r["skill_file"].is_file():
        changed_files.append(str(r["skill_file"]))
        if not dry_run:
            r["skill_file"].unlink(missing_ok=True)
            try:
                r["skill_file"].parent.rmdir()
            except OSError:
                pass

    return {"client": "claude", "removed": changed_files}


def _uninstall_antigravity(home: Path, dry_run: bool) -> Dict[str, Any]:
    r = paths.antigravity_config_roots(home)
    changed_files: List[str] = []

    if r["mcp_config"].is_file():
        data = _read_json(r["mcp_config"])
        servers = data.get("mcpServers")
        if isinstance(servers, dict) and "session-bridge" in servers:
            del servers["session-bridge"]
            changed_files.append(str(r["mcp_config"]))
            if not dry_run:
                _write_json_atomic(r["mcp_config"], data)

    if r["hooks_file"].is_file():
        data = _read_json(r["hooks_file"])
        if "session-bridge-inbox" in data:
            del data["session-bridge-inbox"]
            changed_files.append(str(r["hooks_file"]))
            if not dry_run:
                _write_json_atomic(r["hooks_file"], data)

    if r["skill_file"].is_file():
        changed_files.append(str(r["skill_file"]))
        if not dry_run:
            r["skill_file"].unlink(missing_ok=True)
            try:
                r["skill_file"].parent.rmdir()
            except OSError:
                pass

    return {"client": "antigravity", "removed": changed_files}


def _uninstall_codex(home: Path, dry_run: bool) -> Dict[str, Any]:
    r = paths.codex_roots(home)
    changed_files: List[str] = []

    if r["config_file"].is_file():
        raw = r["config_file"].read_text(encoding="utf-8")
        cleaned, did = _remove_codex_mcp_toml(raw)
        if did:
            changed_files.append(str(r["config_file"]))
            if not dry_run:
                _write_text_atomic(r["config_file"], cleaned)

    if r["skill_file"].is_file():
        changed_files.append(str(r["skill_file"]))
        if not dry_run:
            r["skill_file"].unlink(missing_ok=True)
            try:
                r["skill_file"].parent.rmdir()
            except OSError:
                pass

    return {"client": "codex", "removed": changed_files}


def _uninstall_gemini(home: Path, dry_run: bool) -> Dict[str, Any]:
    r = paths.gemini_roots(home)
    changed_files: List[str] = []

    if r["settings_file"].is_file():
        data = _read_json(r["settings_file"])
        file_changed = False
        servers = data.get("mcpServers")
        if isinstance(servers, dict) and "session-bridge" in servers:
            del servers["session-bridge"]
            file_changed = True
        hooks_obj = data.get("hooks")
        if isinstance(hooks_obj, dict):
            for ev in ("SessionStart", "BeforeAgent"):
                if isinstance(hooks_obj.get(ev), list):
                    kept, did = _remove_gemini_hook_event(hooks_obj[ev])
                    if did:
                        hooks_obj[ev] = kept
                        file_changed = True
        if file_changed:
            changed_files.append(str(r["settings_file"]))
            if not dry_run:
                _write_json_atomic(r["settings_file"], data)

    if r["skill_file"].is_file():
        changed_files.append(str(r["skill_file"]))
        if not dry_run:
            r["skill_file"].unlink(missing_ok=True)
            try:
                r["skill_file"].parent.rmdir()
            except OSError:
                pass

    return {"client": "gemini", "removed": changed_files}


def _normalize_clients(clients: Optional[Sequence[str]], home: Path) -> List[str]:
    if clients:
        out: List[str] = []
        for c in clients:
            cl = c.strip().lower()
            if cl == "all":
                return list(SUPPORTED_CLIENTS)
            if cl not in SUPPORTED_CLIENTS:
                raise ValueError(f"Unsupported client {c!r}; choose from {SUPPORTED_CLIENTS}")
            if cl not in out:
                out.append(cl)
        return out
    detected = detect_clients(home)
    return [c for c in SUPPORTED_CLIENTS if detected.get(c)]


def install(
    home: Optional[Path] = None,
    clients: Optional[Sequence[str]] = None,
    dry_run: bool = False,
    python_path: Optional[str] = None,
    binary_path: Optional[str] = None,
) -> Dict[str, Any]:
    h = _resolve_home(home)
    targets = _normalize_clients(clients, h)
    cmd_info = resolve_commands(python_path=python_path, binary_path=binary_path)
    data_dir = paths.bridge_data_dir(home=h if home is not None else None)

    if not dry_run:
        conn, base, db_path, ledger_md = ledger._connect(data_dir=data_dir)
        try:
            ledger._render_ledger_md(conn, db_path, ledger_md)
        finally:
            conn.close()

    handlers = {
        "claude": _install_claude,
        "antigravity": _install_antigravity,
        "codex": _install_codex,
        "gemini": _install_gemini,
    }
    installed = [handlers[c](h, cmd_info, dry_run) for c in targets]
    return {
        "version": __version__,
        "dry_run": dry_run,
        "home": str(h),
        "data_dir": str(data_dir),
        "command": cmd_info,
        "clients": installed,
    }


def uninstall(
    home: Optional[Path] = None,
    clients: Optional[Sequence[str]] = None,
    dry_run: bool = False,
    purge_data: bool = False,
) -> Dict[str, Any]:
    h = _resolve_home(home)
    targets = _normalize_clients(clients, h) if clients else list(SUPPORTED_CLIENTS)

    handlers = {
        "claude": _uninstall_claude,
        "antigravity": _uninstall_antigravity,
        "codex": _uninstall_codex,
        "gemini": _uninstall_gemini,
    }
    results = [handlers[c](h, dry_run) for c in targets]

    data_dir = paths.bridge_data_dir(home=h if home is not None else None)
    purged = False
    if purge_data and data_dir.exists():
        purged = True
        if not dry_run:
            shutil.rmtree(data_dir, ignore_errors=True)

    return {
        "dry_run": dry_run,
        "home": str(h),
        "clients": results,
        "data_purged": purged,
        "data_dir": str(data_dir),
    }


def _mode_octal(path: Path) -> str:
    try:
        if not path.exists():
            return "missing"
        return oct(stat.S_IMODE(path.stat().st_mode))
    except PermissionError:
        return "permission_denied"
    except OSError:
        return "error"


def _client_verdict(
    detected: bool,
    mcp: Any,
    hooks: Any,
    skill: Any,
) -> Tuple[str, List[str]]:
    if not detected:
        return "not_detected", []
    missing: List[str] = []
    if mcp is False:
        missing.append("mcp")
    if hooks is not None and hooks != "permission_denied" and not hooks:
        missing.append("hooks")
    if skill is False:
        missing.append("skill")
    if "permission_denied" in (mcp, hooks, skill):
        return "unknown", missing
    if missing:
        return "incomplete", missing
    return "ready", []


def _client_report(detected: bool, mcp: Any, hooks: Any, skill: Any) -> Dict[str, Any]:
    verdict, missing = _client_verdict(detected, mcp, hooks, skill)
    return {
        "detected": detected,
        "mcp": mcp,
        "hooks": hooks,
        "skill": skill,
        "verdict": verdict,
        "missing": missing,
    }


def doctor(home: Optional[Path] = None) -> Dict[str, Any]:
    h = _resolve_home(home)
    if h.exists() and not h.is_dir():
        raise ValueError(f"--home must be a directory, not a file: {h}")
    data_dir = paths.bridge_data_dir(home=h if home is not None else None)
    db_path = data_dir / "bridge.db"
    wal_path = Path(f"{db_path}-wal")
    shm_path = Path(f"{db_path}-shm")
    ledger_md = data_dir / "LEDGER.md"

    dir_mode = _mode_octal(data_dir)
    db_mode = _mode_octal(db_path)
    wal_mode = _mode_octal(wal_path)
    shm_mode = _mode_octal(shm_path)
    md_mode = _mode_octal(ledger_md)

    perms_ok = (
        (dir_mode in ("missing", "0o700"))
        and (db_mode in ("missing", "0o600"))
        and (wal_mode in ("missing", "0o600"))
        and (shm_mode in ("missing", "0o600"))
        and (md_mode in ("missing", "0o600"))
    )

    detected = detect_clients(h)
    c_r = paths.claude_roots(h)
    a_r = paths.antigravity_config_roots(h)
    x_r = paths.codex_roots(h)
    g_r = paths.gemini_roots(h)

    claude_mcp: Any = False
    claude_hooks: List[str] = []
    if _safe_access_state(c_r["mcp_config"]) == "permission_denied":
        claude_mcp = "permission_denied"
    elif _safe_is_file(c_r["mcp_config"]):
        try:
            claude_mcp = "session-bridge" in (_read_json(c_r["mcp_config"]).get("mcpServers") or {})
        except Exception:
            pass
    if _safe_is_file(c_r["settings_file"]):
        try:
            hk = _read_json(c_r["settings_file"]).get("hooks") or {}
            for ev in ("SessionStart", "UserPromptSubmit"):
                for grp in hk.get(ev) or []:
                    if any(
                        _is_bridge_hook_cmd(str(item.get("command") or ""))
                        for item in (grp.get("hooks") or [])
                        if isinstance(item, dict)
                    ):
                        claude_hooks.append(ev)
                        break
        except Exception:
            pass

    agy_mcp: Any = False
    agy_hooks: Any = []
    if _safe_access_state(a_r["mcp_config"]) == "permission_denied":
        agy_mcp = "permission_denied"
    elif _safe_is_file(a_r["mcp_config"]):
        try:
            agy_mcp = "session-bridge" in (_read_json(a_r["mcp_config"]).get("mcpServers") or {})
        except Exception:
            pass
    if _safe_access_state(a_r["hooks_file"]) == "permission_denied":
        agy_hooks = "permission_denied"
    elif _safe_is_file(a_r["hooks_file"]):
        try:
            hk = _read_json(a_r["hooks_file"]).get("session-bridge-inbox") or {}
            if isinstance(hk, dict):
                agy_hooks = sorted(hk.keys())
        except Exception:
            pass

    codex_mcp: Any = False
    if _safe_access_state(x_r["config_file"]) == "permission_denied":
        codex_mcp = "permission_denied"
    elif _safe_is_file(x_r["config_file"]):
        try:
            codex_mcp = _has_codex_mcp_toml(x_r["config_file"].read_text(encoding="utf-8"))
        except Exception:
            pass

    gemini_mcp: Any = False
    gemini_hooks: List[str] = []
    if _safe_access_state(g_r["settings_file"]) == "permission_denied":
        gemini_mcp = "permission_denied"
    elif _safe_is_file(g_r["settings_file"]):
        try:
            gs = _read_json(g_r["settings_file"])
            gemini_mcp = "session-bridge" in (gs.get("mcpServers") or {})
            hk = gs.get("hooks") or {}
            for ev in ("SessionStart", "BeforeAgent"):
                for grp in hk.get(ev) or []:
                    if any(
                        isinstance(item, dict)
                        and (
                            item.get("name") == "session-bridge-inbox"
                            or _is_bridge_hook_cmd(str(item.get("command") or ""))
                        )
                        for item in (grp.get("hooks") or [])
                    ):
                        gemini_hooks.append(ev)
                        break
        except Exception:
            pass

    watchers = ledger.list_watchers(data_dir=data_dir)
    dispatchers = ledger.list_dispatchers(data_dir=data_dir)
    return {
        "version": __version__,
        "python": sys.version.split()[0],
        "home": str(h),
        "storage": {
            "data_dir": str(data_dir),
            "permissions_ok": perms_ok,
            "modes": {
                "data_dir": dir_mode,
                "bridge.db": db_mode,
                "bridge.db-wal": wal_mode,
                "bridge.db-shm": shm_mode,
                "LEDGER.md": md_mode,
            },
            "active_watchers": len(watchers),
            "active_dispatchers": len(dispatchers),
        },
        "clients": {
            "claude": _client_report(detected["claude"], claude_mcp, claude_hooks, _safe_is_file(c_r["skill_file"])),
            "antigravity": _client_report(detected["antigravity"], agy_mcp, agy_hooks, _safe_is_file(a_r["skill_file"])),
            "codex": _client_report(detected["codex"], codex_mcp, None, _safe_is_file(x_r["skill_file"])),
            "gemini": _client_report(detected["gemini"], gemini_mcp, gemini_hooks, _safe_is_file(g_r["skill_file"])),
        },
    }
