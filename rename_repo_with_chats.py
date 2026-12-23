#!/usr/bin/env python3
"""Rename one project directory and re-point its Copilot agent sessions while VS Code is closed.

Pure standard library: no network access, no subprocess execution, no downloads, no eval.

Usage (from a plain terminal outside VS Code, after fully exiting VS Code):
    python3 rename_repo_with_chats.py /path/to/old-name /path/to/new-name

Rehearse end-to-end on private copies without touching live data:
    python3 rename_repo_with_chats.py /path/to/old-name /path/to/new-name --rehearse /tmp/rehearsal-run

Restore backed-up databases and YAML manifests if needed:
    python3 rename_repo_with_chats.py --restore ~/.copilot/session-migration-backups/rename-<timestamp>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import urllib.parse
from datetime import datetime
from pathlib import Path

# JSON keys inside payload strings whose values are session/chat identity URIs.
URI_IDENTITY_KEYS = {
    "session", "chat", "chatUri", "uri", "resource", "ownerSession", "parentChat",
    "storageResource", "defaultChatUri", "sourceSession", "sourceChat",
}

PROJECT_URI_STATE_KEYS = {
    "copilot.customizationDirectory",
    "copilot.workingDirectory",
    "copilot.project.uri",
}
WORKING_DIRECTORIES_STATE_KEYS = {"copilot.workingDirectories"}


# ---------------------------------------------------------------------------
# Low-level helpers (JSON canonicalization, hashing, schema introspection, backup)
# ---------------------------------------------------------------------------

def canonical_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def table_exists(connection: sqlite3.Connection, table_name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table_name,)
    ).fetchone()
    return row is not None


def table_columns(connection: sqlite3.Connection, table_name: str) -> set[str]:
    if not table_exists(connection, table_name):
        return set()
    return {row[1] for row in connection.execute(f'PRAGMA table_info("{table_name}")')}


def verify_sqlite_quick_check(connection: sqlite3.Connection, label: str) -> None:
    result = connection.execute("PRAGMA quick_check").fetchone()[0]
    if result != "ok":
        raise RuntimeError(f"SQLite quick_check failed on {label}: {result}")


def backup_database_file(source_path: Path, destination_path: Path) -> None:
    """Consistent snapshot using SQLite's Backup API (handles live WAL files)."""
    source_connection = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True, timeout=60)
    try:
        destination_connection = sqlite3.connect(str(destination_path))
        try:
            source_connection.backup(destination_connection)
            verify_sqlite_quick_check(destination_connection, str(destination_path))
        finally:
            destination_connection.close()
    finally:
        source_connection.close()


def is_path_within(path_value: str, parent_directory: str) -> bool:
    """Strict path-boundary match: never matches sibling prefixes like `<dir>-old`."""
    return path_value == parent_directory or path_value.startswith(parent_directory + "/")


# ---------------------------------------------------------------------------
# Store path discovery (overridable via CLI flags)
# ---------------------------------------------------------------------------

def detect_agent_host_db(explicit_path: str | None) -> Path:
    if explicit_path:
        path = Path(explicit_path).expanduser().resolve()
        if not path.is_file():
            raise SystemExit(f"agent-host.db not found at {path}")
        return path
    home = Path.home()
    candidates = [home / ".vscode-server" / "data" / "User" / "globalStorage" / "agent-host.db"]
    candidates.extend(sorted(home.glob(".vscode-server*/data/User/globalStorage/agent-host.db")))
    candidates.append(home / ".config" / "Code" / "User" / "globalStorage" / "agent-host.db")
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise SystemExit("Could not auto-detect agent-host.db. Pass it via --agent-host-db <path>.")


def detect_agent_session_data_root(agent_host_db: Path, explicit_path: str | None) -> Path | None:
    if explicit_path:
        candidate = Path(explicit_path).expanduser().resolve()
        return candidate if candidate.is_dir() else None
    candidate = agent_host_db.parents[2] / "agentSessionData"
    return candidate.resolve() if candidate.is_dir() else None


def detect_client_state_dbs(old_directory: str, explicit_paths: list[str]) -> list[Path]:
    """Locate global state.vscdb plus any workspaceStorage bound to the old folder.

    Matches workspaceStorage by its workspace.json folder URI (decoded), never by
    assuming a hardcoded hash.
    """
    if explicit_paths:
        return [Path(path).expanduser().resolve() for path in explicit_paths]

    found: list[Path] = []
    user_dirs: list[Path] = []
    for roaming_dir in Path("/mnt/c/Users").glob("*/AppData/Roaming"):
        user_dirs.extend(sorted(roaming_dir.glob("Code*/User")))
    local_user_dir = Path.home() / ".config" / "Code" / "User"
    if local_user_dir.is_dir():
        user_dirs.append(local_user_dir)

    for user_dir in user_dirs:
        global_db = user_dir / "globalStorage" / "state.vscdb"
        if global_db.is_file() and global_db.resolve() not in found:
            found.append(global_db.resolve())
        workspace_storage = user_dir / "workspaceStorage"
        if not workspace_storage.is_dir():
            continue
        for entry_dir in workspace_storage.iterdir():
            manifest = entry_dir / "workspace.json"
            state_db = entry_dir / "state.vscdb"
            if not manifest.is_file() or not state_db.is_file():
                continue
            try:
                folder_uri = json.loads(manifest.read_text(encoding="utf-8")).get("folder", "")
                parsed_uri = urllib.parse.urlparse(folder_uri)
            except (OSError, json.JSONDecodeError):
                continue
            decoded_path = urllib.parse.unquote(parsed_uri.path)
            if is_path_within(decoded_path, old_directory) and state_db.resolve() not in found:
                found.append(state_db.resolve())
    return found


# ---------------------------------------------------------------------------
# Step 1: Shutdown & lock safety (processes, open file handles, TCP connections)
# ---------------------------------------------------------------------------

def get_ancestor_pid_set() -> set[int]:
    """This process and all its ancestors (so our own shell invocation never matches)."""
    ancestors = {os.getpid()}
    current_pid = os.getpid()
    for _depth in range(32):
        try:
            stat_fields = (Path("/proc") / str(current_pid) / "stat").read_text().split()
            parent_pid = int(stat_fields[3])
        except (OSError, IndexError, ValueError):
            break
        if parent_pid <= 1 or parent_pid in ancestors:
            break
        ancestors.add(parent_pid)
        current_pid = parent_pid
    return ancestors


def is_agent_host_command(args: list[str]) -> bool:
    """True for `--type=agentHost` children and persistent `code-... agent host` launchers."""
    is_child_host = "--type=agentHost" in args or any(arg.endswith("agentHostMain.js") for arg in args)
    is_persistent_launcher = any(
        args[index] == "agent" and args[index + 1] == "host"
        for index in range(len(args) - 1)
    ) and any("code" in arg or "vscode" in arg for arg in args[:4])
    return is_child_host or is_persistent_launcher


def list_agent_host_processes() -> list[tuple[int, str]]:
    """List running agent host child processes and persistent launchers."""
    ignored_pids = get_ancestor_pid_set()
    found: list[tuple[int, str]] = []
    for proc_entry in Path("/proc").iterdir():
        if not proc_entry.name.isdigit():
            continue
        pid = int(proc_entry.name)
        if pid in ignored_pids:
            continue
        try:
            raw_args = (proc_entry / "cmdline").read_bytes()
        except OSError:
            continue
        args = [part.decode("utf-8", errors="replace") for part in raw_args.split(b"\x00") if part]
        if args and is_agent_host_command(args):
            found.append((pid, " ".join(args)[:160]))
    return found


def list_processes_holding_files(target_files: list[Path]) -> list[tuple[int, str]]:
    """Find any local process holding an open file descriptor on one of our DBs."""
    ignored_pids = get_ancestor_pid_set()
    target_strings = {str(path.resolve()) for path in target_files}
    holders: list[tuple[int, str]] = []
    for proc_entry in Path("/proc").iterdir():
        if not proc_entry.name.isdigit():
            continue
        pid = int(proc_entry.name)
        if pid in ignored_pids:
            continue
        try:
            fd_entries = list((proc_entry / "fd").iterdir())
        except OSError:
            continue
        holds_target = False
        for fd_entry in fd_entries:
            try:
                link_target = os.readlink(fd_entry)
            except OSError:
                continue
            if link_target.endswith(" (deleted)"):
                link_target = link_target[: -len(" (deleted)")]
            if link_target in target_strings:
                holds_target = True
                break
        if holds_target:
            try:
                cmdline = (proc_entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="replace")
            except OSError:
                cmdline = "(unknown)"
            holders.append((pid, cmdline[:160]))
    return holders


def run_shutdown_checks(db_files: list[Path], label: str) -> None:
    host_processes = list_agent_host_processes()
    fd_holders = list_processes_holding_files(db_files)
    problems = []
    if host_processes:
        listing = "\n  ".join(f"PID {pid}: {cmd}" for pid, cmd in host_processes)
        problems.append(f"VS Code agent host processes still running:\n  {listing}")
    if fd_holders:
        listing = "\n  ".join(f"PID {pid}: {cmd}" for pid, cmd in fd_holders)
        problems.append(f"Processes holding open file handles on session databases:\n  {listing}")
    if problems:
        raise RuntimeError(f"Shutdown check failed ({label}):\n" + "\n".join(problems))


# ---------------------------------------------------------------------------
# Scope discovery (exact session IDs — never global string replacement)
# ---------------------------------------------------------------------------

def read_identity_map(connection: sqlite3.Connection) -> dict[str, str]:
    mapping: dict[str, str] = {}
    if table_columns(connection, "metadata") >= {"key", "value"}:
        for (value,) in connection.execute(
            "SELECT value FROM metadata WHERE key LIKE 'chatStorageIdentity:%' OR key LIKE 'sessionStorageIdentity:%'"
        ):
            try:
                record = json.loads(value)
            except (json.JSONDecodeError, TypeError):
                continue
            if isinstance(record, dict) and record.get("storage") and record.get("runtime"):
                mapping[record["storage"]] = record["runtime"]
    return mapping


def discover_target_sessions(
    session_store_db: Path | None,
    session_state_root: Path,
    agent_host_db: Path,
    agent_session_data_root: Path | None,
    old_directory: str,
) -> tuple[set[str], set[str], list[Path], list[tuple[str, Path]]]:
    """Return (sdk_session_ids, ahp_owner_uris, local_session_dbs, yaml_manifests)."""
    target_sdk_ids: set[str] = set()

    if session_store_db and session_store_db.is_file():
        conn = sqlite3.connect(f"file:{session_store_db}?mode=ro", uri=True, timeout=30)
        try:
            if table_columns(conn, "sessions") >= {"id", "cwd"}:
                for session_id, cwd_value in conn.execute("SELECT id, cwd FROM sessions"):
                    if cwd_value and is_path_within(cwd_value, old_directory):
                        target_sdk_ids.add(session_id)
        finally:
            conn.close()

    yaml_manifests: list[tuple[str, Path]] = []
    if session_state_root.is_dir():
        for yaml_path in sorted(session_state_root.glob("*/workspace.yaml")):
            sdk_id = yaml_path.parent.name
            text = yaml_path.read_text(encoding="utf-8")
            for line in text.splitlines():
                if line.startswith("cwd:"):
                    cwd_value = line.split(":", 1)[1].strip().strip("'\"")
                    if is_path_within(cwd_value, old_directory):
                        target_sdk_ids.add(sdk_id)
                        yaml_manifests.append((sdk_id, yaml_path))
                    break
            else:
                continue
            # Ensure no duplicate manifest entry per session directory.
            yaml_manifests = [item for item in yaml_manifests if item[1] != yaml_path] + [(sdk_id, yaml_path)]

    target_owner_uris: set[str] = set()
    conn = sqlite3.connect(f"file:{agent_host_db}?mode=ro", uri=True, timeout=30)
    try:
        if table_columns(conn, "chats_v2") >= {"owner_session_uri", "provider_data"}:
            for owner_uri, provider_data in conn.execute(
                "SELECT DISTINCT owner_session_uri, provider_data FROM chats_v2 WHERE provider_data IS NOT NULL"
            ):
                if not provider_data:
                    continue
                try:
                    sdk_id = json.loads(provider_data).get("sdkSessionId")
                except (json.JSONDecodeError, AttributeError):
                    continue
                if sdk_id in target_sdk_ids:
                    target_owner_uris.add(owner_uri)
    finally:
        conn.close()

    # Match local session.db files by owner UUID or explicit sdkSessionId metadata.
    local_db_paths: list[Path] = []
    if agent_session_data_root and agent_session_data_root.is_dir():
        for local_db in sorted(agent_session_data_root.glob("*/session.db")):
            folder_name = local_db.parent.name
            if f"copilotcli:/{folder_name}" in target_owner_uris:
                local_db_paths.append(local_db)
                continue
            local_conn = sqlite3.connect(f"file:{local_db}?mode=ro", uri=True, timeout=15)
            try:
                if table_exists(local_conn, "session_metadata"):
                    for (meta_value,) in local_conn.execute(
                        "SELECT value FROM session_metadata WHERE key IN ('defaultChatProviderData', 'agentHost.chatProviderData') AND value IS NOT NULL"
                    ):
                        try:
                            sdk_id = json.loads(meta_value).get("sdkSessionId")
                        except (json.JSONDecodeError, AttributeError):
                            continue
                        if sdk_id in target_sdk_ids:
                            local_db_paths.append(local_db)
                            break
            finally:
                local_conn.close()

    return target_sdk_ids, target_owner_uris, local_db_paths, yaml_manifests


# ---------------------------------------------------------------------------
# Hash model + proof on ground-truth receipts from untouched sessions
# ---------------------------------------------------------------------------

def convert_storage_to_runtime_node(node, uri_map: dict[str, str], key_name: str | None = None):
    if isinstance(node, str):
        if key_name in URI_IDENTITY_KEYS:
            return uri_map.get(node, node)
        return node
    if isinstance(node, list):
        return [convert_storage_to_runtime_node(item, uri_map) for item in node]
    if isinstance(node, dict):
        return {
            child_key: convert_storage_to_runtime_node(child_value, uri_map, child_key)
            for child_key, child_value in node.items()
        }
    return node


def compute_catalog_hashes(payload_string: str, uri_map: dict[str, str]) -> tuple[str, str]:
    storage_hash = sha256_hex(payload_string)
    runtime_object = convert_storage_to_runtime_node(json.loads(payload_string), uri_map)
    runtime_hash = sha256_hex(canonical_json(runtime_object))
    return runtime_hash, storage_hash


def prove_hash_model_on_existing_sessions(central_conn: sqlite3.Connection, target_owner_uris: set[str]) -> int:
    """Reproduce stored receipts of NON-target sessions to prove the formula matches this build.

    Avoids self-referential verification: aborts before any write if ground-truth hashes
    don't match our canonicalization formula.
    """
    if not {"session_uri", "payload", "payload_hash"}.issubset(table_columns(central_conn, "sessions_v2")):
        raise RuntimeError("sessions_v2 lacks expected columns; refusing to write on an unknown schema.")

    uri_map = read_identity_map(central_conn)
    checked = 0
    for owner_uri, payload_string, payload_hash in central_conn.execute(
        "SELECT session_uri, payload, payload_hash FROM sessions_v2 WHERE payload IS NOT NULL AND payload_hash IS NOT NULL"
    ):
        if owner_uri in target_owner_uris or not isinstance(payload_string, str):
            continue
        runtime_hash, storage_hash = compute_catalog_hashes(payload_string, uri_map)
        if storage_hash != payload_hash:
            raise RuntimeError(
                f"Hash model mismatch on untouched session {owner_uri}: storage hash differs from VS Code's stored hash. Refusing to write."
            )
        if table_columns(central_conn, "metadata") >= {"key", "value"}:
            meta_row = central_conn.execute(
                "SELECT value FROM metadata WHERE key = ?", (f"sessionStorageCatalogHash:{owner_uri}",)
            ).fetchone()
            if meta_row and meta_row[0] and json.loads(meta_row[0]) != [runtime_hash, storage_hash]:
                raise RuntimeError(
                    f"Hash model mismatch on untouched session {owner_uri}: runtime hash differs from stored pair. Refusing to write."
                )
        checked += 1
        if checked >= 20:
            break

    if checked == 0:
        raise RuntimeError(
            "Could not verify hash model against any untouched reference session receipt. Refusing to write."
        )
    return checked


# ---------------------------------------------------------------------------
# Scoped field transforms
# ---------------------------------------------------------------------------

def transform_session_payload(payload_string: str, old_dir: str, new_dir: str, new_name: str) -> str:
    parsed = json.loads(payload_string)
    data_section = parsed.get("data")
    if isinstance(data_section, dict):
        working_dirs = data_section.get("workingDirectories")
        if isinstance(working_dirs, list):
            updated_dirs = []
            for entry in working_dirs:
                if isinstance(entry, str) and entry.startswith("file://") and is_path_within(entry[len("file://"):], old_dir):
                    updated_dirs.append("file://" + new_dir + entry[len("file://") + len(old_dir):])
                else:
                    updated_dirs.append(entry)
            data_section["workingDirectories"] = updated_dirs

        project = data_section.get("project")
        if isinstance(project, dict):
            project_uri = project.get("uri")
            if isinstance(project_uri, str) and project_uri.startswith("file://") and project_uri[len("file://"):] == old_dir:
                project["uri"] = "file://" + new_dir
                project["displayName"] = new_name

    return canonical_json(parsed)


def update_string_value_if_scoped(key: str, value: str, old_dir: str, new_dir: str, old_name: str, new_name: str) -> str:
    if key in PROJECT_URI_STATE_KEYS and value.startswith("file://"):
        path_part = value[len("file://"):]
        if is_path_within(path_part, old_dir):
            return "file://" + new_dir + path_part[len(old_dir):]
        return value
    if key in WORKING_DIRECTORIES_STATE_KEYS:
        try:
            parsed_list = json.loads(value)
        except json.JSONDecodeError:
            return value
        if not isinstance(parsed_list, list):
            return value
        new_list = [
            ("file://" + new_dir + item[len("file://" + old_dir):])
            if isinstance(item, str) and item.startswith("file://") and is_path_within(item[len("file://"):], old_dir)
            else item
            for item in parsed_list
        ]
        return json.dumps(new_list) if new_list != parsed_list else value
    if key == "copilot.project.displayName" and value == old_name:
        return new_name
    return value


def update_client_cache_json(raw_value: str, target_owner_uuids: set[str], old_dir: str, new_dir: str, old_name: str, new_name: str) -> str:
    """Update only cached items belonging to our target owner session UUIDs."""
    try:
        items = json.loads(raw_value)
    except json.JSONDecodeError:
        return raw_value
    if not isinstance(items, list):
        return raw_value

    changed = False
    for item in items:
        if not isinstance(item, dict) or not any(uuid_str in json.dumps(item) for uuid_str in target_owner_uuids):
            continue
        working_directory = item.get("workingDirectory")
        if isinstance(working_directory, str) and old_dir in working_directory:
            item["workingDirectory"] = working_directory.replace(old_dir, new_dir)
            changed = True
        project = item.get("project")
        if isinstance(project, dict):
            if isinstance(project.get("uri"), str) and old_dir in project["uri"]:
                project["uri"] = project["uri"].replace(old_dir, new_dir)
                changed = True
            if project.get("displayName") == old_name:
                project["displayName"] = new_name
                changed = True
        metadata = item.get("metadata")
        if isinstance(metadata, dict):
            for field_name in ("workingDirectoryPath", "projectPath"):
                field_value = metadata.get(field_name)
                if isinstance(field_value, str) and old_dir in field_value:
                    metadata[field_name] = field_value.replace(old_dir, new_dir)
                    changed = True
                elif isinstance(field_value, str) and old_dir.replace("/", "\\") in field_value:
                    metadata[field_name] = field_value.replace(old_dir.replace("/", "\\"), new_dir.replace("/", "\\"))
                    changed = True
    return json.dumps(items) if changed else raw_value


# ---------------------------------------------------------------------------
# YAML staging and backup/restore helpers
# ---------------------------------------------------------------------------

def stage_yaml_updates(yaml_targets: list[tuple[str, Path]], old_dir: str, new_dir: str) -> dict[Path, tuple[Path, str]]:
    staged: dict[Path, tuple[Path, str]] = {}
    try:
        for _sdk_id, yaml_path in yaml_targets:
            original_text = yaml_path.read_text(encoding="utf-8")
            updated_lines = []
            for line in original_text.splitlines(keepends=True):
                stripped = line.lstrip()
                indent = line[: len(line) - len(stripped)]
                newline = "\n" if line.endswith("\n") else ""
                if stripped.startswith("cwd:") or stripped.startswith("git_root:"):
                    field_name, field_value = stripped.split(":", 1)
                    unquoted = field_value.strip().strip("'\"")
                    if is_path_within(unquoted, old_dir):
                        updated_lines.append(f"{indent}{field_name}: {new_dir}{unquoted[len(old_dir):]}{newline}")
                        continue
                updated_lines.append(line)
            updated_text = "".join(updated_lines)
            if updated_text != original_text:
                temp_path = yaml_path.with_suffix(yaml_path.suffix + f".rebind-tmp-{os.getpid()}")
                temp_path.write_text(updated_text, encoding="utf-8")
                staged[temp_path] = (yaml_path, original_text)
        return staged
    except Exception:
        for temp_path in staged:
            temp_path.unlink(missing_ok=True)
        raise


def create_backups(
    backup_root: Path,
    db_files: list[Path],
    yaml_paths: list[Path],
    old_directory: str,
    new_directory: str,
) -> Path:
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup_dir = backup_root / f"rename-{timestamp}"
    backup_dir.mkdir(parents=True, exist_ok=False)
    entries = []
    for index, db_path in enumerate(db_files):
        backup_name = f"db-{index:03d}-{db_path.name}"
        backup_database_file(db_path, backup_dir / backup_name)
        entries.append({"kind": "sqlite", "backup": backup_name, "original": str(db_path)})
    for yaml_path in yaml_paths:
        backup_name = f"yaml-{sha256_hex(str(yaml_path))[:12]}.yaml"
        shutil.copy2(yaml_path, backup_dir / backup_name)
        entries.append({"kind": "yaml", "backup": backup_name, "original": str(yaml_path)})
    manifest = {
        "version": 1,
        "created_at": datetime.now().isoformat(),
        "old_directory": old_directory,
        "new_directory": new_directory,
        "entries": entries,
    }
    (backup_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return backup_dir


def restore_from_backup(backup_dir: Path) -> None:
    manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    for entry in manifest["entries"]:
        source = backup_dir / entry["backup"]
        destination = Path(entry["original"])
        destination.parent.mkdir(parents=True, exist_ok=True)
        if entry["kind"] == "sqlite":
            for suffix in ["-wal", "-shm"]:
                Path(str(destination) + suffix).unlink(missing_ok=True)
            backup_database_file(source, destination)
        elif entry["kind"] == "yaml":
            shutil.copy2(source, destination)
    print(f"Restored {len(manifest['entries'])} files from {backup_dir}")


# ---------------------------------------------------------------------------
# Transaction management and core migration
# ---------------------------------------------------------------------------

def rollback_and_close(connections: list[sqlite3.Connection]) -> None:
    for connection in connections:
        try:
            connection.rollback()
        except sqlite3.Error:
            pass
        try:
            connection.close()
        except sqlite3.Error:
            pass
    connections.clear()


def perform_migration(
    args,
    logical_old_dir: str | None = None,
    logical_new_dir: str | None = None,
    filesystem_old_dir: str | None = None,
    filesystem_new_dir: str | None = None,
) -> Path:
    """Core migration. Rehearsal overrides the filesystem paths and DB locations in `args`."""
    old_directory = os.path.abspath(logical_old_dir or args.old_dir)
    new_directory = os.path.abspath(logical_new_dir or args.new_dir)
    rename_from = os.path.abspath(filesystem_old_dir or args.old_dir)
    rename_to = os.path.abspath(filesystem_new_dir or args.new_dir)
    old_name = Path(old_directory).name
    new_name = Path(new_directory).name

    validate_path_arguments(old_directory, new_directory, rename_from, rename_to)

    agent_host_db = Path(args.agent_host_db).expanduser().resolve() if args.agent_host_db else detect_agent_host_db(None)
    agent_session_data_root = detect_agent_session_data_root(agent_host_db, args.agent_session_data)
    copilot_home = Path(args.copilot_home).expanduser().resolve() if args.copilot_home else Path(os.environ.get("COPILOT_HOME", str(Path.home() / ".copilot")))
    session_store_db = copilot_home / "session-store.db"
    if not session_store_db.is_file():
        session_store_db = None
    session_state_root = copilot_home / "session-state"
    client_state_dbs = detect_client_state_dbs(old_directory, args.client_state_db)

    target_sdk_ids, target_owner_uris, local_db_paths, yaml_targets = discover_target_sessions(
        session_store_db, session_state_root, agent_host_db, agent_session_data_root, old_directory
    )
    if not target_owner_uris:
        raise SystemExit(f"No Copilot agent sessions found for {old_directory}. Nothing was changed.")

    target_uuid_set = {uri.split(":", 1)[1] for uri in target_owner_uris}
    all_live_dbs = [agent_host_db] + ([session_store_db] if session_store_db else []) + local_db_paths + client_state_dbs

    # Step 1: Confirm VS Code / agent host is fully shut down before touching anything.
    if not getattr(args, "rehearsal_mode", False):
        run_shutdown_checks(all_live_dbs, "pre-flight")
        if not args.yes:
            print("\nConfirm ALL VS Code windows (including Windows-side windows) are fully exited.")
            if input("Type 'yes' to continue: ").strip().lower() != "yes":
                raise SystemExit("Aborted by user; nothing was modified.")

    # Step 2: Prove hash algorithm on untouched sessions' stored receipts (not self-referential).
    central_readonly = sqlite3.connect(f"file:{agent_host_db}?mode=ro", uri=True, timeout=30)
    try:
        proof_count = prove_hash_model_on_existing_sessions(central_readonly, target_owner_uris)
    finally:
        central_readonly.close()
    print(f"Pre-check OK: found {len(target_owner_uris)} sessions; hash model matched {proof_count} untouched receipts.")

    # Step 3: Back up every database and manifest before any write.
    backup_dir = create_backups(
        Path(args.backup_root).expanduser().resolve(),
        all_live_dbs,
        [path for _sdk, path in yaml_targets],
        old_directory,
        new_directory,
    )
    print(f"Backups verified in {backup_dir}")

    connections: list[sqlite3.Connection] = []
    open_pairs: list[tuple[Path, sqlite3.Connection]] = []
    staged_yamls: dict[Path, tuple[Path, str]] = {}
    directory_renamed = False
    commits_started = False

    try:
        # Step 4: Open and lock ALL target DBs in write transactions first (blocks concurrent writers).
        data_versions: dict[Path, int] = {}
        for db_path in sorted(set(all_live_dbs), key=str):
            connection = sqlite3.connect(str(db_path), timeout=15, isolation_level=None)
            connections.append(connection)
            connection.execute("BEGIN IMMEDIATE")
            data_versions[db_path] = int(connection.execute("PRAGMA data_version").fetchone()[0])
            open_pairs.append((db_path, connection))

        # Re-check races now that locks are held.
        if not getattr(args, "rehearsal_mode", False):
            run_shutdown_checks(all_live_dbs, "post-lock check")

        # Rename directory now; automatically rolled back on failure below.
        os.rename(rename_from, rename_to)
        directory_renamed = True

        # Step 5: Scoped session-store.db updates (exact session IDs and path boundaries).
        for db_path, connection in open_pairs:
            if db_path != session_store_db:
                continue
            if table_columns(connection, "sessions") >= {"id", "cwd"}:
                for session_id, cwd_value in connection.execute("SELECT id, cwd FROM sessions").fetchall():
                    if session_id in target_sdk_ids and cwd_value and is_path_within(cwd_value, old_directory):
                        connection.execute(
                            "UPDATE sessions SET cwd = ? WHERE id = ?",
                            (new_directory + cwd_value[len(old_directory):], session_id),
                        )
            if table_columns(connection, "session_files") >= {"id", "session_id", "file_path"}:
                placeholders = ",".join("?" for _ in target_sdk_ids)
                candidate_rows = connection.execute(
                    f"SELECT id, file_path FROM session_files WHERE session_id IN ({placeholders})",
                    tuple(sorted(target_sdk_ids)),
                ).fetchall()
                for row_id, file_path in candidate_rows:
                    if file_path and is_path_within(file_path, old_directory):
                        connection.execute(
                            "UPDATE session_files SET file_path = ? WHERE id = ?",
                            (new_directory + file_path[len(old_directory):], row_id),
                        )

        # Step 6: Scoped agent-host.db updates (payload, hashes, state values, working dirs, mirrors).
        central_conn = next(conn for path, conn in open_pairs if path == agent_host_db)
        uri_map = read_identity_map(central_conn)
        for owner_uri in sorted(target_owner_uris):
            row = central_conn.execute("SELECT payload FROM sessions_v2 WHERE session_uri = ?", (owner_uri,)).fetchone()
            if not row or not row[0]:
                continue
            new_payload = transform_session_payload(row[0], old_directory, new_directory, new_name)
            runtime_hash, storage_hash = compute_catalog_hashes(new_payload, uri_map)
            central_conn.execute(
                "UPDATE sessions_v2 SET payload = ?, payload_hash = ? WHERE session_uri = ?",
                (new_payload, storage_hash, owner_uri),
            )
            if table_columns(central_conn, "metadata") >= {"key", "value"}:
                central_conn.execute(
                    "INSERT INTO metadata (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (f"sessionStorageCatalogHash:{owner_uri}", json.dumps([runtime_hash, storage_hash], separators=(",", ":"))),
                )

            if table_columns(central_conn, "session_state_values") >= {"session_uri", "key", "value"}:
                for state_key, state_value in central_conn.execute(
                    "SELECT key, value FROM session_state_values WHERE session_uri = ?", (owner_uri,)
                ).fetchall():
                    new_value = update_string_value_if_scoped(state_key, state_value, old_directory, new_directory, old_name, new_name)
                    if new_value != state_value:
                        central_conn.execute(
                            "UPDATE session_state_values SET value = ? WHERE session_uri = ? AND key = ?",
                            (new_value, owner_uri, state_key),
                        )

            for table_name, key_column in (("chats_v2", "chat_uri"), ("session_chat_state", "chat_uri")):
                cols = table_columns(central_conn, table_name)
                owner_column = "owner_session_uri" if table_name == "chats_v2" else "session_uri"
                if owner_column not in cols or key_column not in cols:
                    continue
                target_columns = [col for col in ("working_directories", "launch_working_directories") if col in cols]
                for column_name in target_columns:
                    rows = central_conn.execute(
                        f"SELECT {key_column}, {column_name} FROM {table_name} WHERE {owner_column} = ?",
                        (owner_uri,),
                    ).fetchall()
                    for row_key, raw_dirs in rows:
                        if not raw_dirs:
                            continue
                        try:
                            dir_list = json.loads(raw_dirs)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(dir_list, list):
                            continue
                        new_list = [
                            ("file://" + new_directory + item[len("file://" + old_directory):])
                            if isinstance(item, str) and item.startswith("file://") and is_path_within(item[len("file://"):], old_directory)
                            else item
                            for item in dir_list
                        ]
                        if new_list != dir_list:
                            set_clause = f"{column_name} = ?"
                            if table_name == "chats_v2" and "metadata_revision" in cols:
                                set_clause += ", metadata_revision = COALESCE(metadata_revision, 0) + 1"
                            central_conn.execute(
                                f"UPDATE {table_name} SET {set_clause} WHERE {key_column} = ?",
                                (json.dumps(new_list), row_key),
                            )

            if table_columns(central_conn, "metadata") >= {"key", "value"}:
                mirror_key = f"sessionStateLegacyMirror:{owner_uri}"
                mirror_row = central_conn.execute("SELECT value FROM metadata WHERE key = ?", (mirror_key,)).fetchone()
                if mirror_row and mirror_row[0] and ("file://" + old_directory) in mirror_row[0]:
                    updated_mirror = mirror_row[0].replace("file://" + old_directory, "file://" + new_directory)
                    central_conn.execute("UPDATE metadata SET value = ? WHERE key = ?", (updated_mirror, mirror_key))

        # Step 7: Scoped local session.db updates (session_metadata + sync snapshot receipt).
        for local_db_path in local_db_paths:
            local_conn = next((conn for path, conn in open_pairs if path == local_db_path), None)
            if local_conn is None:
                continue
            matching_owner_uri = f"copilotcli:/{local_db_path.parent.name}"
            matching_hash = None
            if matching_owner_uri in target_owner_uris:
                payload_row = central_conn.execute(
                    "SELECT payload FROM sessions_v2 WHERE session_uri = ?", (matching_owner_uri,)
                ).fetchone()
                if payload_row:
                    matching_hash = compute_catalog_hashes(payload_row[0], uri_map)

            if table_exists(local_conn, "session_metadata"):
                turn_filter = "WHERE turn_id IS NULL" if "turn_id" in table_columns(local_conn, "session_metadata") else ""
                for rowid, meta_key, meta_value in local_conn.execute(
                    f"SELECT rowid, key, value FROM session_metadata {turn_filter}"
                ).fetchall():
                    if meta_key == "sessionStorageCatalogHash" and matching_hash:
                        local_conn.execute(
                            "UPDATE session_metadata SET value = ? WHERE rowid = ?",
                            (json.dumps(list(matching_hash), separators=(",", ":")), rowid),
                        )
                    elif isinstance(meta_value, str):
                        new_value = update_string_value_if_scoped(meta_key, meta_value, old_directory, new_directory, old_name, new_name)
                        if new_value != meta_value:
                            local_conn.execute("UPDATE session_metadata SET value = ? WHERE rowid = ?", (new_value, rowid))

            snap_cols = table_columns(local_conn, "catalog_sync_snapshot")
            if matching_hash and "acknowledged_hash" in snap_cols:
                pending_condition = " AND pending_hash IS NULL" if "pending_hash" in snap_cols else ""
                local_conn.execute(
                    f"UPDATE catalog_sync_snapshot SET acknowledged_hash = ? WHERE singleton_id = 1{pending_condition}",
                    (matching_hash[1],),
                )

        # Step 8: Scoped client cache updates.
        for db_path, connection in open_pairs:
            if db_path in client_state_dbs and table_columns(connection, "ItemTable") >= {"key", "value"}:
                rows = connection.execute(
                    "SELECT key, value FROM ItemTable WHERE typeof(value) = 'text' AND (key LIKE '%cachedSessions%' OR key = 'agentSessions.model.cache')"
                ).fetchall()
                for cache_key, cache_value in rows:
                    new_value = update_client_cache_json(
                        cache_value, target_uuid_set, old_directory, new_directory, old_name, new_name
                    )
                    if new_value != cache_value:
                        connection.execute("UPDATE ItemTable SET value = ? WHERE key = ?", (new_value, cache_key))

        staged_yamls = stage_yaml_updates(yaml_targets, old_directory, new_directory)

        if getattr(args, "inject_failure_step", 0) == 8:
            raise RuntimeError("Injected fault at step 8 for rollback testing")

        # Step 9: In-transaction integrity verification and final race checks before any commit.
        for db_path, connection in open_pairs:
            verify_sqlite_quick_check(connection, str(db_path))
            if int(connection.execute("PRAGMA data_version").fetchone()[0]) != data_versions[db_path]:
                raise RuntimeError(
                    f"External writer modified {db_path} during migration (is a VS Code window still open?). Rolling back."
                )
        if not getattr(args, "rehearsal_mode", False):
            run_shutdown_checks(all_live_dbs, "pre-commit check")

        commits_started = True
        ordered_commits = sorted(open_pairs, key=lambda item: 1 if item[0] == agent_host_db else 0)
        for _db_path, connection in ordered_commits:
            connection.commit()
        for connection in connections:
            connection.close()
        connections.clear()

        for temp_path, (final_path, _original) in staged_yamls.items():
            os.replace(temp_path, final_path)

        print(f"\nSUCCESS: Renamed {rename_from} -> {rename_to} and migrated {len(target_owner_uris)} session(s).")
        return backup_dir

    except Exception as error:
        rollback_and_close(connections)
        for temp_path in staged_yamls:
            temp_path.unlink(missing_ok=True)

        if commits_started:
            print("Failure during commit phase; restoring all databases and manifests from backups...", file=sys.stderr)
            restore_from_backup(backup_dir)
        else:
            # Restore any YAML temp files or originals to guarantee untouched state.
            for final_path, original_text in staged_yamls.values():
                if final_path.exists():
                    final_path.write_text(original_text, encoding="utf-8")

        if directory_renamed and Path(rename_to).exists() and not Path(rename_from).exists():
            os.rename(rename_to, rename_from)
        raise RuntimeError(f"Migration aborted and rolled back cleanly: {error}") from error


# ---------------------------------------------------------------------------
# Validation, rehearsal sandbox, and CLI
# ---------------------------------------------------------------------------

def validate_path_arguments(old_directory: str, new_directory: str, rename_from: str, rename_to: str) -> None:
    for candidate in (old_directory, new_directory, rename_from, rename_to):
        if not os.path.isabs(candidate):
            raise SystemExit(f"Paths must be absolute: {candidate}")
    if rename_from == rename_to:
        raise SystemExit("Source and target directory paths are identical.")
    if rename_from == "/" or rename_from == str(Path.home()):
        raise SystemExit("Refusing to rename root or home directory.")
    if rename_to.startswith(rename_from + "/") or rename_from.startswith(rename_to + "/"):
        raise SystemExit("Source and target directory paths cannot be nested inside each other.")
    if not os.path.isdir(rename_from):
        raise SystemExit(f"Source directory does not exist: {rename_from}")
    if os.path.islink(rename_from):
        raise SystemExit(f"Source directory is a symlink (pass the real directory): {rename_from}")
    if os.path.exists(rename_to):
        raise SystemExit(f"Target directory already exists: {rename_to}")


def run_rehearsal(args) -> None:
    """End-to-end test on private copies inside a staging dir; zero live writes."""
    staging_root = Path(args.rehearse).expanduser().resolve()
    if staging_root.exists() and any(staging_root.iterdir()):
        raise SystemExit(f"Rehearsal staging directory must be new or empty: {staging_root}")
    staging_root.mkdir(parents=True, exist_ok=True)

    logical_old = os.path.abspath(args.old_dir)
    logical_new = os.path.abspath(args.new_dir)
    sandbox_old = staging_root / "sandbox-workspace" / Path(logical_old).name
    sandbox_new = staging_root / "sandbox-workspace" / Path(logical_new).name
    sandbox_old.mkdir(parents=True)
    (sandbox_old / "marker.txt").write_text("sandbox rehearsal repo\n", encoding="utf-8")

    # Copy live DBs via SQLite backup API into private sandbox locations.
    live_copilot_home = Path(args.copilot_home).expanduser().resolve() if args.copilot_home else Path(os.environ.get("COPILOT_HOME", str(Path.home() / ".copilot")))
    live_store_db = live_copilot_home / "session-store.db"
    stage_copilot_home = staging_root / "copilot-home"
    (stage_copilot_home / "session-state").mkdir(parents=True)
    stage_store_db = None
    if live_store_db.is_file():
        stage_store_db = stage_copilot_home / "session-store.db"
        backup_database_file(live_store_db, stage_store_db)

    live_agent_host_db = detect_agent_host_db(args.agent_host_db)
    stage_agent_host_db = staging_root / "user-data" / "User" / "globalStorage" / "agent-host.db"
    stage_agent_host_db.parent.mkdir(parents=True)
    backup_database_file(live_agent_host_db, stage_agent_host_db)

    live_session_data_root = detect_agent_session_data_root(live_agent_host_db, args.agent_session_data)
    stage_session_data_root = staging_root / "user-data" / "agentSessionData"
    stage_session_data_root.mkdir(parents=True)

    _sdk_ids, _owners, local_db_paths, yaml_targets = discover_target_sessions(
        live_store_db, live_copilot_home / "session-state", live_agent_host_db, live_session_data_root, logical_old
    )
    for local_db in local_db_paths:
        destination = stage_session_data_root / local_db.parent.name / "session.db"
        destination.parent.mkdir(parents=True, exist_ok=True)
        backup_database_file(local_db, destination)
    for sdk_id, yaml_path in yaml_targets:
        dest_dir = stage_copilot_home / "session-state" / sdk_id
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(yaml_path, dest_dir / "workspace.yaml")

    # Stage a copy of global client state.vscdb if present (to exercise cache updates).
    stage_client_dbs: list[str] = []
    for live_cache in detect_client_state_dbs(logical_old, []):
        if live_cache.parent.name == "globalStorage":
            dest_cache = staging_root / f"client-cache-{len(stage_client_dbs)}.vscdb"
            backup_database_file(live_cache, dest_cache)
            stage_client_dbs.append(str(dest_cache))

    class RehearsalArgs:
        old_dir = logical_old
        new_dir = logical_new
        agent_host_db = str(stage_agent_host_db)
        agent_session_data = str(stage_session_data_root)
        copilot_home = str(stage_copilot_home)
        client_state_db = stage_client_dbs
        backup_root = str(staging_root / "backups")
        yes = True
        rehearsal_mode = True
        inject_failure_step = args.inject_failure_step

    perform_migration(
        RehearsalArgs(),
        logical_old_dir=logical_old,
        logical_new_dir=logical_new,
        filesystem_old_dir=str(sandbox_old),
        filesystem_new_dir=str(sandbox_new),
    )
    assert sandbox_new.is_dir() and not sandbox_old.exists()
    print(f"REHEARSAL OK. All writes were confined to {staging_root}. Live stores were untouched.")


def parse_args() -> argparse.Namespace:
    help_epilog = """\
Examples:
  # Rehearse on private backup copies only (safe while VS Code is open; touches nothing live):
  python3 rename_repo_with_chats.py ~/projects/my-repo ~/projects/new-name --rehearse /tmp/rehearsal-1

  # Perform the actual rename (run from a terminal OUTSIDE VS Code after fully exiting VS Code):
  python3 rename_repo_with_chats.py ~/projects/my-repo ~/projects/new-name

  # Restore databases and manifests from an automatic pre-change backup (VS Code closed):
  python3 rename_repo_with_chats.py --restore ~/.copilot/session-migration-backups/rename-20261223-010000

What it does:
  1. Refuses to run if agent-host processes or open file handles on target DBs remain.
  2. Verifies its catalog-hash formula against untouched sessions' stored receipts (not itself).
  3. Backs up every database (SQLite Backup API) and workspace.yaml before writing.
  4. Holds write transactions on ALL target DBs simultaneously during the rename; rolls back
     everything (and renames the directory back) on any error before commit.

Notes and limitations:
  - Exit code 0 on success, non-zero on refusal or rolled-back error.
  - Paths must be absolute; target directory must NOT already exist; source must not be a symlink.
  - Session scope is exact (session IDs and path boundaries), so `<old_dir>-backup` is never touched.
  - Pure standard library: no network, no subprocess, no downloads, no eval.
"""
    parser = argparse.ArgumentParser(
        prog="rename_repo_with_chats.py",
        description="Rename a repository folder and migrate its VS Code Copilot agent sessions to the new path while VS Code is fully closed.",
        epilog=help_epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("old_dir", nargs="?", help="Absolute path to the current repository directory (renamed in place)")
    parser.add_argument("new_dir", nargs="?", help="Absolute path to the new repository directory (must not already exist)")
    parser.add_argument(
        "-y", "--yes", action="store_true",
        help="Skip the interactive 'type yes' confirmation prompt. Shutdown and process checks STILL run.",
    )
    parser.add_argument(
        "--restore", metavar="BACKUP_DIR",
        help="Restore all backed-up SQLite databases and workspace.yaml files from a prior backup directory (requires VS Code closed).",
    )
    parser.add_argument(
        "--rehearse", metavar="STAGING_DIR",
        help="Run the full migration against private SQLite Backup-API copies in STAGING_DIR only; live data is never modified.",
    )
    parser.add_argument("--agent-host-db", metavar="PATH", help="Explicit path to agent-host.db (default: auto-detect under ~/.vscode-server)")
    parser.add_argument("--agent-session-data", metavar="PATH", help="Explicit path to the agentSessionData directory (default: derived from agent-host.db)")
    parser.add_argument("--copilot-home", metavar="DIR", help="Explicit Copilot home directory (default: $COPILOT_HOME or ~/.copilot)")
    parser.add_argument(
        "--client-state-db", action="append", default=[], metavar="PATH",
        help="Explicit VS Code state.vscdb cache database to update (repeatable). Default: auto-detect global and matching workspace caches.",
    )
    parser.add_argument(
        "--backup-root", default=str(Path.home() / ".copilot" / "session-migration-backups"), metavar="DIR",
        help="Parent directory for timestamped pre-change backups (default: %(default)s)",
    )
    parser.add_argument("--inject-failure-step", type=int, default=0, help=argparse.SUPPRESS)
    parser.set_defaults(rehearsal_mode=False)
    args = parser.parse_args()

    if args.restore:
        restore_backup_dir = Path(args.restore).expanduser().resolve()
        manifest_path = restore_backup_dir / "manifest.json"
        if not manifest_path.is_file():
            raise SystemExit(f"Backup manifest not found: {manifest_path}")
        backed_up_dbs = [
            Path(entry["original"])
            for entry in json.loads(manifest_path.read_text(encoding="utf-8"))["entries"]
            if entry["kind"] == "sqlite"
        ]
        run_shutdown_checks(backed_up_dbs, "restore")
        restore_from_backup(restore_backup_dir)
        sys.exit(0)

    if args.rehearse:
        if not args.old_dir or not args.new_dir:
            parser.error("--rehearse requires old_dir and new_dir arguments (all writes stay inside the staging directory)")
        run_rehearsal(args)
        sys.exit(0)

    if not args.old_dir or not args.new_dir:
        parser.error("old_dir and new_dir are required (or use --restore BACKUP_DIR). Run with -h for usage examples.")
    return args


def main() -> None:
    # Never hold a working directory inside a folder we are about to rename.
    os.chdir(str(Path.home()))
    perform_migration(parse_args())


if __name__ == "__main__":
    main()
