"""Offline unit tests on synthetic temporary fixtures (no VS Code or network needed)."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import rename_repo_with_chats as renamer  # noqa: E402

REFERENCE_UUIDS = [
    "aaaaaaaa-0000-0000-0000-000000000001",
    "bbbbbbbb-0000-0000-0000-000000000002",
]


class FixtureBuilder:
    def __init__(self, root: Path, old_dir: Path, new_dir: Path):
        self.root = root
        self.old_dir = str(old_dir)
        self.new_dir = str(new_dir)
        self.old_name = Path(self.old_dir).name
        self.new_name = Path(self.new_dir).name
        self.sibling_dir = self.old_dir + "-backup"
        self.copilot_home = root / "copilot"
        (self.copilot_home / "session-state").mkdir(parents=True)
        self.agent_host_db = root / "user-data" / "User" / "globalStorage" / "agent-host.db"
        self.agent_host_db.parent.mkdir(parents=True)
        self.session_data_root = root / "user-data" / "agentSessionData"
        self.session_data_root.mkdir(parents=True)
        self.session_store_db = self.copilot_home / "session-store.db"
        self.client_cache_db = root / "state.vscdb"

        self.target_sdk_ids = ["sdk-target-1", "sdk-target-2"]
        self.sibling_sdk_id = "sdk-sibling"
        self.unrelated_sdk_id = "sdk-unrelated"
        self.owner_uuids = [
            "11111111-1111-1111-1111-111111111111",
            "22222222-2222-2222-2222-222222222222",
        ]
        self.sibling_owner_uuid = "33333333-3333-3333-3333-333333333333"

    def build(self) -> None:
        Path(self.old_dir).mkdir()
        Path(self.sibling_dir).mkdir()
        self._build_session_store()
        self._build_agent_host()

    def _build_session_store(self) -> None:
        conn = sqlite3.connect(self.session_store_db)
        conn.executescript(
            """
            CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, repository TEXT, branch TEXT, summary TEXT, created_at TEXT, updated_at TEXT);
            CREATE TABLE session_files (id INTEGER PRIMARY KEY, session_id TEXT, file_path TEXT, tool_name TEXT, turn_index INTEGER, first_seen_at TEXT);
            """
        )
        sessions = [
            ("sdk-target-1", self.old_dir),
            ("sdk-target-2", self.old_dir + "/subproject"),
            (self.sibling_sdk_id, self.sibling_dir),
            (self.unrelated_sdk_id, "/some/other/project"),
        ]
        for session_id, cwd_value in sessions:
            conn.execute("INSERT INTO sessions (id, cwd) VALUES (?, ?)", (session_id, cwd_value))
            conn.execute("INSERT INTO session_files (session_id, file_path) VALUES (?, ?)", (session_id, cwd_value + "/file.py"))
            yaml_dir = self.copilot_home / "session-state" / session_id
            yaml_dir.mkdir(parents=True)
            (yaml_dir / "workspace.yaml").write_text(
                f"id: {session_id}\ncwd: {cwd_value}\ngit_root: {cwd_value}\nbranch: main\n"
            )
        conn.commit()
        conn.close()

    def _build_agent_host(self) -> None:
        conn = sqlite3.connect(self.agent_host_db)
        conn.executescript(
            """
            CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE sessions_v2 (session_uri TEXT PRIMARY KEY, payload TEXT, payload_hash TEXT, session_generation TEXT, source_revision INTEGER, payload_version INTEGER);
            CREATE TABLE chats_v2 (chat_uri TEXT PRIMARY KEY, owner_session_uri TEXT, working_directories TEXT, metadata_revision INTEGER, provider_data TEXT);
            CREATE TABLE session_state_values (session_uri TEXT, key TEXT, value TEXT);
            """
        )
        all_uuids = REFERENCE_UUIDS + self.owner_uuids + [self.sibling_owner_uuid]
        uri_map = {f"ahp-chat://default/owner-{uuid_str}": f"ahp-chat:/chat-{uuid_str}" for uuid_str in all_uuids}
        for storage_chat, runtime_chat in uri_map.items():
            conn.execute(
                "INSERT INTO metadata (key, value) VALUES (?, ?)",
                ("chatStorageIdentity:" + runtime_chat, json.dumps({"runtime": runtime_chat, "storage": storage_chat})),
            )

        entries = [
            (all_uuids[0], self.unrelated_sdk_id, "/some/other/project", "other-project"),
            (all_uuids[1], "another-unrelated", "/another/place", "place"),
            (self.owner_uuids[0], self.target_sdk_ids[0], self.old_dir, self.old_name),
            (self.owner_uuids[1], self.target_sdk_ids[1], self.old_dir, self.old_name),
            (self.sibling_owner_uuid, self.sibling_sdk_id, self.sibling_dir, self.old_name + "-backup"),
        ]
        for owner_uuid, sdk_id, directory, display_name in entries:
            owner_uri = f"copilotcli:/{owner_uuid}"
            storage_chat = f"ahp-chat://default/owner-{owner_uuid}"
            payload_obj = {
                "data": {
                    "workingDirectories": ["file://" + directory],
                    "project": {"uri": "file://" + directory, "displayName": display_name},
                    "chats": [{"uri": storage_chat, "summary": "title for " + sdk_id}],
                },
                "payloadVersion": 2,
            }
            storage_payload = renamer.canonical_json(payload_obj)
            runtime_obj = renamer.convert_storage_to_runtime_node(payload_obj, uri_map)
            runtime_hash = renamer.sha256_hex(renamer.canonical_json(runtime_obj))
            storage_hash = renamer.sha256_hex(storage_payload)

            conn.execute(
                "INSERT INTO sessions_v2 (session_uri, payload, payload_hash, session_generation, source_revision, payload_version) VALUES (?, ?, ?, ?, ?, ?)",
                (owner_uri, storage_payload, storage_hash, "gen-" + owner_uuid[:4], 5, 2),
            )
            conn.execute(
                "INSERT INTO metadata (key, value) VALUES (?, ?)",
                (f"sessionStorageCatalogHash:{owner_uri}", json.dumps([runtime_hash, storage_hash], separators=(",", ":"))),
            )
            conn.execute(
                "INSERT INTO chats_v2 (chat_uri, owner_session_uri, working_directories, metadata_revision, provider_data) VALUES (?, ?, ?, ?, ?)",
                (storage_chat, owner_uri, json.dumps(["file://" + directory]), 1, json.dumps({"sdkSessionId": sdk_id})),
            )
            conn.execute(
                "INSERT INTO session_state_values (session_uri, key, value) VALUES (?, ?, ?), (?, ?, ?)",
                (owner_uri, "copilot.project.uri", "file://" + directory, owner_uri, "copilot.project.displayName", display_name),
            )
            mirror_entries = {"v": 2, "entries": {'["value","copilot.project.uri"]': "file://" + directory}}
            conn.execute(
                "INSERT INTO metadata (key, value) VALUES (?, ?)",
                (f"sessionStateLegacyMirror:{owner_uri}", json.dumps(mirror_entries)),
            )

            local_dir = self.session_data_root / owner_uuid
            local_dir.mkdir(parents=True, exist_ok=True)
            local_conn = sqlite3.connect(local_dir / "session.db")
            local_conn.executescript(
                """
                CREATE TABLE session_metadata (key TEXT, value TEXT, turn_id TEXT);
                CREATE TABLE catalog_sync_snapshot (
                    singleton_id INTEGER PRIMARY KEY,
                    session_generation TEXT,
                    source_revision INTEGER,
                    projection_version INTEGER,
                    acknowledged_hash TEXT,
                    pending_hash TEXT,
                    pending_payload TEXT
                );
                """
            )
            local_conn.execute("INSERT INTO session_metadata (key, value, turn_id) VALUES ('defaultChatProviderData', ?, NULL)", (json.dumps({"sdkSessionId": sdk_id}),))
            local_conn.execute("INSERT INTO session_metadata (key, value, turn_id) VALUES ('copilot.workingDirectory', ?, NULL)", ("file://" + directory,))
            local_conn.execute("INSERT INTO session_metadata (key, value, turn_id) VALUES ('copilot.workingDirectories', ?, NULL)", (json.dumps(["file://" + directory]),))
            local_conn.execute("INSERT INTO session_metadata (key, value, turn_id) VALUES ('copilot.project.uri', ?, NULL)", ("file://" + directory,))
            local_conn.execute("INSERT INTO session_metadata (key, value, turn_id) VALUES ('copilot.project.displayName', ?, NULL)", (display_name,))
            local_conn.execute("INSERT INTO session_metadata (key, value, turn_id) VALUES ('sessionStorageCatalogHash', ?, NULL)", (json.dumps([runtime_hash, storage_hash]),))
            local_conn.execute(
                "INSERT INTO catalog_sync_snapshot (singleton_id, session_generation, source_revision, projection_version, acknowledged_hash) VALUES (1, ?, ?, ?, ?)",
                ("gen-" + owner_uuid[:4], 5, 2, storage_hash),
            )
            local_conn.commit()
            local_conn.close()

        conn.commit()
        conn.close()

        cache_conn = sqlite3.connect(self.client_cache_db)
        cache_conn.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT)")
        cache_items = [
            {"session": f"ahp-session:/{self.owner_uuids[0]}", "workingDirectory": "file://" + self.old_dir, "project": {"uri": "file://" + self.old_dir, "displayName": self.old_name}},
            {"session": f"ahp-session:/{self.sibling_owner_uuid}", "workingDirectory": "file://" + self.sibling_dir, "project": {"uri": "file://" + self.sibling_dir, "displayName": self.old_name + "-backup"}},
        ]
        cache_conn.execute("INSERT INTO ItemTable (key, value) VALUES (?, ?)", ("remoteAgentHost.cachedSessions.v5.test", json.dumps(cache_items)))
        cache_conn.commit()
        cache_conn.close()


def make_args(fixture: FixtureBuilder, backup_root: Path, inject_failure_step: int = 0):
    import argparse

    return argparse.Namespace(
        old_dir=fixture.old_dir,
        new_dir=fixture.new_dir,
        agent_host_db=str(fixture.agent_host_db),
        agent_session_data=str(fixture.session_data_root),
        copilot_home=str(fixture.copilot_home),
        client_state_db=[str(fixture.client_cache_db)],
        backup_root=str(backup_root),
        yes=True,
        rehearsal_mode=True,
        inject_failure_step=inject_failure_step,
    )


def dump_database(path: Path) -> dict[str, list]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    result = {table: conn.execute(f'SELECT * FROM "{table}" ORDER BY 1').fetchall() for table in tables}
    conn.close()
    return result


class RenameRepoWithChatsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_context = tempfile.TemporaryDirectory(prefix="rebind-test-")
        self.root = Path(self.temp_context.name)
        self.old_dir = self.root / "my-project"
        self.new_dir = self.root / "my-project-renamed"
        self.fixture = FixtureBuilder(self.root, self.old_dir, self.new_dir)
        self.fixture.build()

    def tearDown(self) -> None:
        self.temp_context.cleanup()

    def test_successful_migration_scopes_only_targets(self) -> None:
        backup_dir = renamer.perform_migration(make_args(self.fixture, self.root / "backups"))

        self.assertTrue(self.new_dir.is_dir())
        self.assertFalse(self.old_dir.exists())
        self.assertTrue(Path(self.fixture.sibling_dir).is_dir(), "Sibling directory must be untouched")

        store_conn = sqlite3.connect(f"file:{self.fixture.session_store_db}?mode=ro", uri=True)
        cwd_rows = dict(store_conn.execute("SELECT id, cwd FROM sessions").fetchall())
        self.assertEqual(cwd_rows["sdk-target-1"], str(self.new_dir))
        self.assertEqual(cwd_rows["sdk-target-2"], str(self.new_dir) + "/subproject")
        self.assertEqual(cwd_rows[self.fixture.sibling_sdk_id], self.fixture.sibling_dir)
        self.assertEqual(cwd_rows[self.fixture.unrelated_sdk_id], "/some/other/project")
        sibling_files = store_conn.execute("SELECT file_path FROM session_files WHERE session_id = ?", (self.fixture.sibling_sdk_id,)).fetchall()
        self.assertEqual(sibling_files[0][0], self.fixture.sibling_dir + "/file.py")
        store_conn.close()

        target_yaml = (self.fixture.copilot_home / "session-state" / "sdk-target-1" / "workspace.yaml").read_text()
        sibling_yaml = (self.fixture.copilot_home / "session-state" / self.fixture.sibling_sdk_id / "workspace.yaml").read_text()
        self.assertIn(str(self.new_dir), target_yaml)
        self.assertIn(self.fixture.sibling_dir, sibling_yaml)
        self.assertFalse(list(self.fixture.copilot_home.rglob("*.rebind-tmp-*")), "No leftover temp YAML files")

        ah_conn = sqlite3.connect(f"file:{self.fixture.agent_host_db}?mode=ro", uri=True)
        for owner_uri, payload_str, stored_hash in ah_conn.execute("SELECT session_uri, payload, payload_hash FROM sessions_v2"):
            self.assertEqual(renamer.sha256_hex(payload_str), stored_hash)
            for key, value in ah_conn.execute("SELECT key, value FROM session_state_values WHERE session_uri = ?", (owner_uri,)):
                if key == "copilot.project.uri":
                    if owner_uri.endswith(self.fixture.owner_uuids[0]) or owner_uri.endswith(self.fixture.owner_uuids[1]):
                        self.assertTrue(value.startswith("file://" + str(self.new_dir)))
                    elif owner_uri.endswith(self.fixture.sibling_owner_uuid):
                        self.assertEqual(value, "file://" + self.fixture.sibling_dir)
        ah_conn.close()

        cache_conn = sqlite3.connect(f"file:{self.fixture.client_cache_db}?mode=ro", uri=True)
        cached_items = json.loads(cache_conn.execute("SELECT value FROM ItemTable WHERE key = 'remoteAgentHost.cachedSessions.v5.test'").fetchone()[0])
        cache_conn.close()
        self.assertIn(str(self.new_dir), cached_items[0]["workingDirectory"])
        self.assertEqual(cached_items[1]["project"]["displayName"], self.old_dir.name + "-backup")
        self.assertTrue(backup_dir.exists())

    def test_fault_injection_rolls_back_every_store(self) -> None:
        tracked_dbs = [self.fixture.agent_host_db, self.fixture.session_store_db, self.fixture.client_cache_db] + list(self.fixture.session_data_root.glob("*/session.db"))
        before_dumps = {path: dump_database(path) for path in tracked_dbs}
        yaml_paths = list((self.fixture.copilot_home / "session-state").glob("*/workspace.yaml"))
        before_yamls = {path: path.read_text() for path in yaml_paths}

        with self.assertRaises(RuntimeError) as raised:
            renamer.perform_migration(make_args(self.fixture, self.root / "backups", inject_failure_step=8))
        self.assertIn("rolled back cleanly", str(raised.exception))

        self.assertTrue(self.old_dir.is_dir(), "Directory must be renamed back on rollback")
        self.assertFalse(self.new_dir.exists())
        self.assertFalse(list(self.fixture.copilot_home.rglob("*.rebind-tmp-*")))

        for path in tracked_dbs:
            self.assertEqual(dump_database(path), before_dumps[path], f"Database changed after rollback: {path}")
        for path, original_text in before_yamls.items():
            self.assertEqual(path.read_text(), original_text, f"YAML changed after rollback: {path}")

    def test_shutdown_guard_detects_persistent_launcher_and_child(self) -> None:
        self.assertTrue(renamer.is_agent_host_command([
            "/home/user/.vscode-server/code-abc123", "--cli-data-dir", "/home/user/.vscode-server/cli", "agent", "host", "--port", "0"
        ]))
        self.assertTrue(renamer.is_agent_host_command(["node", "--type=agentHost"]))
        self.assertTrue(renamer.is_agent_host_command(["node", "/path/agentHostMain.js"]))
        self.assertFalse(renamer.is_agent_host_command(["python3", "rename_repo_with_chats.py", "agent-host"]))
        self.assertFalse(renamer.is_agent_host_command(["git", "status"]))

    def test_hash_proof_rejects_mismatched_ground_truth(self) -> None:
        conn = sqlite3.connect(str(self.fixture.agent_host_db))
        conn.execute("UPDATE sessions_v2 SET payload_hash = 'bad-hash' WHERE session_uri = ?", ("copilotcli:/" + REFERENCE_UUIDS[0],))
        conn.commit()
        with self.assertRaises(RuntimeError):
            renamer.prove_hash_model_on_existing_sessions(conn, {f"copilotcli:/{uuid_str}" for uuid_str in self.fixture.owner_uuids})
        conn.close()

    def test_open_file_handle_triggers_shutdown_check(self) -> None:
        original_ancestors = renamer.get_ancestor_pid_set
        original_hosts = renamer.list_agent_host_processes
        try:
            # Exclude nothing so this process's real open handle is treated as an external holder.
            renamer.get_ancestor_pid_set = lambda: set()
            renamer.list_agent_host_processes = lambda: []
            with open(self.fixture.agent_host_db, "rb"):
                holders = renamer.list_processes_holding_files([self.fixture.agent_host_db])
                self.assertTrue(any(pid == __import__("os").getpid() for pid, _cmd in holders))
                with self.assertRaises(RuntimeError):
                    renamer.run_shutdown_checks([self.fixture.agent_host_db], "unit-test")
            # Once closed, no handle is reported for that file.
            self.assertFalse(renamer.list_processes_holding_files([self.fixture.agent_host_db]))
        finally:
            renamer.get_ancestor_pid_set = original_ancestors
            renamer.list_agent_host_processes = original_hosts


    def test_real_cli_parse_and_main_entry_point(self) -> None:
        import sys
        original_argv = sys.argv
        original_shutdown = renamer.run_shutdown_checks
        try:
            renamer.run_shutdown_checks = lambda db_files, label: None
            sys.argv = [
                "rename_repo_with_chats.py",
                str(self.old_dir),
                str(self.new_dir),
                "--yes",
                "--agent-host-db", str(self.fixture.agent_host_db),
                "--agent-session-data", str(self.fixture.session_data_root),
                "--copilot-home", str(self.fixture.copilot_home),
                "--client-state-db", str(self.fixture.client_cache_db),
                "--backup-root", str(self.root / "cli-backups"),
            ]
            # Simulate a normal user CLI invocation without rehearsal_mode preset.
            renamer.main()
            self.assertTrue(self.new_dir.is_dir())
            self.assertFalse(self.old_dir.exists())
        finally:
            sys.argv = original_argv
            renamer.run_shutdown_checks = original_shutdown


if __name__ == "__main__":
    unittest.main()
