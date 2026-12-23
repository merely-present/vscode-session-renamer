# vscode-session-renamer

> **Provenance**: Utterly vibecoded with no effort or supervision with **Kimi K3.2 Flash**. Read the code before running it on anything you care about. If something breaks, don't blame me.

**Status**: Experimental. Tested on VS Code Stable (Windows client + Remote-WSL agent host). It edits undocumented internal VS Code storage formats and may break on newer builds — it refuses to write when its pre-flight hash check doesn't match, and backs everything up first.

Rename one project directory on disk and re-point its VS Code Copilot agent sessions (and their chat history) to the new path. Run manually while VS Code is fully closed.

## Requirements

- Python 3.10+ (standard library only).
- WSL / Linux with access to `/proc` (process and open-file-handle checks use `/proc`).

## Usage

```bash
# 1. Preview safely on private backup copies while VS Code stays open (zero live writes):
python3 rename_repo_with_chats.py /abs/path/old-repo /abs/path/new-repo --rehearse /tmp/rebind-rehearsal

# 2. Exit ALL VS Code windows (File -> Exit in Windows VS Code so WSL agent hosts stop), then from a plain terminal outside VS Code:
python3 rename_repo_with_chats.py /abs/path/old-repo /abs/path/new-repo

# 3. Restore databases and workspace.yaml files from an automatic pre-change backup if needed:
python3 rename_repo_with_chats.py --restore ~/.copilot/session-migration-backups/rename-<timestamp>
```

Run `python3 rename_repo_with_chats.py -h` for all options and examples.

## Safety model

- **No hidden behavior**: pure Python standard library — no network calls, no `subprocess`, no downloads, no `eval`/`exec`. Backups use SQLite's Backup API.
- **Exact scope**: sessions are matched by exact `cwd` boundary (`path == old_dir` or `path.startswith(old_dir + "/")`) and exact `sdkSessionId` / `owner_session_uri`. Sibling folders such as `<old_dir>-backup` and unrelated sessions are never modified. Client cache JSON is updated per-item only for target session IDs.
- **Shutdown checks**:
  - Detects both `--type=agentHost` child hosts and the persistent `code-... agent host` CLI launcher.
  - Scans `/proc/*/fd` for any process holding open file handles to target SQLite databases.
  - Interactive `'yes'` confirmation before touching Windows-side `state.vscdb` files.
  - Holds `BEGIN IMMEDIATE` write transactions on all target databases simultaneously during the migration and re-runs process/handle checks plus `PRAGMA data_version` checks immediately before committing, closing the time-of-check/time-of-use window.
- **Transaction & rollback safety**:
  - Verified backups of every DB and `workspace.yaml` (plus a `manifest.json`) are created before any write.
  - All database changes stay uncommitted in open transactions until every database passes `PRAGMA quick_check`.
  - Any error before commit rolls back every database transaction, deletes temporary YAML files, and renames the directory back. A failure during commit restores all stores from the verified backups.
  - `workspace.yaml` edits are staged to temporary files and swapped in atomically with `os.replace` only after database commits succeed.
- **Independent hash verification**: before writing, the script reproduces stored catalog hash receipts from up to 20 *untouched* sessions on the current VS Code build. If its canonicalization or hash formula differs from this build's actual output, it refuses to write rather than only verifying its own output against itself.

## Resilience to layout or schema changes

- Database columns and optional tables are inspected via `PRAGMA table_info` before querying or updating; absent optional columns (`turn_id`, `metadata_revision`, `pending_hash`, etc.) are handled gracefully.
- Store locations (`agent-host.db`, `agentSessionData`, `state.vscdb`) are auto-discovered and overridable with CLI flags.
- `workspaceStorage` directories are matched by reading `workspace.json` folder URIs rather than assuming hash formulas.

## Tests

Offline unit tests run entirely on synthetic temporary fixtures (no VS Code required):

```bash
python3 -m unittest discover -s tests -v
```
