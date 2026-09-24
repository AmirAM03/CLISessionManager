# AntiGravity Chat Manager

Back up, restore, revive and delete **Antigravity IDE** agent conversations, in step with the IDE itself. A deleted chat disappears from the IDE's sidebar. A restored or revived chat shows up there again with its title, history, artifacts and recordings, and opens normally.

It comes as a CLI (`agcm`) and a desktop GUI (`AntiGravityChatManager.exe`). Both use the same engine in `agcm/`.

```
agcm list                      # every conversation and whether the IDE shows it
agcm backup --all              # incremental, verified backup of everything
agcm restore <file|folder>     # put conversations back and list them in the IDE
agcm revive --all-hidden       # list chats that exist on disk but the IDE doesn't show
agcm delete 12 3cbd            # delete deeply and cleanly, the same way the IDE does (no backup)
agcm clean                     # remove IDE references left by deletes made while the IDE ran
agcm status                    # environment + consistency report
```

Conversations can be referenced by their list number (`12`, `#12`), full id or a unique id prefix (`3cbd`).

---

## How Antigravity IDE stores conversations

The model below was reverse-engineered on Windows for Antigravity IDE 1.107 with language server 2.5.5. The protobuf field numbers come from the schema descriptors embedded in the IDE's `language_server_windows_x64.exe`, not from guessing.

### Per-conversation data: `%USERPROFILE%\.gemini\antigravity-ide\`

| Path | Content |
|---|---|
| `conversations\<id>.db` (+ `-wal`, `-shm`) | **The conversation itself.** SQLite (`trajectory_meta`, `trajectory_metadata_blob`, `steps`, `gen_metadata`, …). Every step is a protobuf `gemini_coder.Step`. |
| `conversations\<id>.pb` | Older conversations in the language server's encrypted proto store. The IDE still reads these. |
| `brain\<id>\` | Artifacts (`task.md`, `implementation_plan.md`, `walkthrough.md`, screenshots…), `.system_generated\logs\transcript*.jsonl`, `scratch\`, `.user_uploaded\`, `.tempmediaStorage\`. |
| `browser_recordings\<id>\` | Browser-agent recordings. Can be gigabytes. |
| `annotations\<id>.pbtxt` | Title, pin and archive annotations (when present). |

### What the IDE shows: the sidebar index

The sidebar is **not** built by scanning `conversations\`. It comes from one index:

```
%APPDATA%\Antigravity IDE\User\globalStorage\state.vscdb   (SQLite, table ItemTable)
  key   antigravityUnifiedStateSync.trajectorySummaries
  value base64( exa.unified_state_sync_pb.Topic {
          map<id, Row{ value = base64( exa.jetski_cortex_pb.CascadeTrajectorySummary ) }> } )
```

The IDE's main process loads this at startup, keeps it in memory and writes it back whenever it changes. Two consequences:

* A conversation can be fully present on disk and still be **missing from the IDE**. This tool calls that `hidden`. On the machine where this was developed, 17 of 33 stored conversations were in that state.
* Editing `state.vscdb` while the IDE is running is useless, because the IDE overwrites it from memory. The tool never does it.

The same database also holds a few per-conversation extras that the tool backs up and cleans up:

* `antigravityUnifiedStateSync.artifactReview`: artifact review state, keyed by `…/brain/<id>/…` file URI
* `antigravity.notification.*<id>*`: "already notified" flags
* `google.antigravity` → `workspaceCascadeMap`: the last conversation used in each workspace

### The running IDE's own API

While the IDE runs, its language server listens on `127.0.0.1` (Connect/JSON over HTTP). It is guarded by the CSRF token that the IDE passes on the server's command line. The tool finds the IDE's main (window-less) server and calls the same methods the IDE UI calls:

| Operation | RPC | Effect |
|---|---|---|
| revive / restore | `LanguageServerService/LoadTrajectory {cascadeId}` | Loads the `.db`/`.pb` from disk and pushes its summary into the IDE's sidebar. |
| delete | `LanguageServerService/DeleteCascadeTrajectory {cascadeId}` | The IDE's own "delete conversation". |
| verify | `ExtensionServerService/SubscribeToUnifiedStateSyncTopic {topic:"trajectorySummaries"}` | Reads the sidebar exactly as the IDE currently holds it. |

### Legacy "Antigravity" app (`-p legacy`)

The older standalone app keeps data in `~\.gemini\antigravity\` and its index in `agyhub_summaries_proto.pb` (`jetbox_summaries_pb.SummariesState`, a map of id → `CascadeTrajectorySummary`). Its conversations can be backed up, and their archives restore into the IDE profile.

---

## How each operation works

The tool picks the mode itself. `agcm list` and the GUI header show which one is active:

* **LIVE**: the IDE is running and reachable. Every sidebar change goes through the RPCs above, so the GUI updates immediately.
* **OFFLINE**: the IDE is closed. The tool edits the index in `state.vscdb` directly. It writes in a single transaction, after snapshotting the index file to `AGCM_Backups\_state\`. This protects the IDE itself, not your chats, and only the last 5 snapshots are kept.
* **BLOCKED**: the IDE is running but its language server is unreachable (for example while it is still starting). Sidebar changes are refused, because the IDE would silently undo them.

**Backup** writes one `.agcm` archive (a zip) per conversation, by default to `%USERPROFILE%\AGCM_Backups\<profile>\`:

* The `.db` is copied with SQLite's online backup API, so the copy is consistent even while the IDE is writing to it, and pending WAL content is included.
* The archive holds everything the conversation owns: store, `brain`, `browser_recordings` (skip with `--no-recordings`) and annotations. It also holds the exact sidebar row and the IDE extras, so a restore brings back the original title and state.
* Each file's SHA-256 is computed while the file is being written, in a single pass. Already-compressed media is stored rather than recompressed.
* Archives are written to `*.part` and renamed into place when complete, so a crash never leaves a truncated backup.
* Backups are incremental by default: unchanged conversations are skipped by fingerprint. Several conversations are archived in parallel (`-j`).
* `--versioned` keeps timestamped copies instead of one archive per conversation. `agcm verify` re-checks every checksum.

**Restore** does the following:

1. Extracts into a staging folder on the same drive.
2. Verifies every checksum and runs SQLite `quick_check`.
3. Moves the files into place and removes stale `-wal`/`-shm` files.
4. Registers the conversation: `LoadTrajectory` in live mode, or the saved sidebar row in offline mode.

Existing conversations are never overwritten unless you pass `--force`. Even then, the replaced files are kept in `AGCM_Backups\_replaced\`. Archives from the previous version of this tool (`<id>_global_backup.zip`) are also accepted.

**Revive** makes a `hidden` conversation appear in the IDE. In live mode it uses `LoadTrajectory`. In offline mode it rebuilds a `CascadeTrajectorySummary` from the conversation's own `.db`: title from the latest checkpoint step, step count, timestamps, workspace, trajectory id and metadata. These rebuilt summaries were checked field-for-field against summaries the IDE produced. Encrypted `.pb` conversations can only be revived in live mode.

**Delete** makes no backup unless you ask for one with `--backup-first`. It runs in this order:

1. Removes the conversation from the IDE. In live mode this uses `DeleteCascadeTrajectory`, and only for conversations the IDE knows about (orphans are skipped).
2. Removes every file and folder the conversation owns: its store, `brain`, `browser_recordings` and annotations.
3. Removes every IDE-side trace (see `agcm/crumbs.py`):
   * in the global `state.vscdb`: the sidebar row, artifact-review rows, notification flags and the workspace→conversation map;
   * in every workspace's `state.vscdb`: recent-files history, artifact-editor view state and open editor tabs, re-indexing each tab group's MRU/preview/sticky lists;
   * the same cleanup in each database's `.backup` twin, which VS Code restores from after a crash.
4. Checks for residue and reports anything that is left.

The IDE keeps its global state, and the state of any workspace open in a window, in memory while it runs. Those parts are therefore only edited while the IDE is closed. References that had to be left are picked up later: the GUI removes them on its next refresh with the IDE closed, and `agcm clean` does it on demand. `agcm status` shows how many are pending.

Mentions of a deleted conversation *inside other conversations' histories* (for example when another chat talked about it) belong to those chats and are never modified.

**Status meanings**

| status | meaning | fix |
|---|---|---|
| `visible` | on disk and listed by the IDE | – |
| `hidden` | on disk, not listed by the IDE | `agcm revive` |
| `ghost` | listed by the IDE, data missing | `agcm purge-ghosts` (or restore a backup) |
| `orphan` | only leftover `brain`/recording data | back up or delete |

---

## Running from source

```
pip install -r requirements.txt
python -m agcm list          # CLI
python app.py                # GUI
python -m unittest discover -s tests -v
```

The tests run a real offline backup → delete → restore → revive cycle on a copy of one of your conversations, inside a throwaway `USERPROFILE`/`APPDATA`. Your real data is not touched.

`build.bat` produces `dist\AntiGravityChatManager.exe` (GUI) and `dist\agcm.exe` (CLI) with PyInstaller.

## Limits

* Only Windows is supported.
* Absolute paths recorded *inside* a conversation (for example artifact links in its steps) are kept as-is. When restoring onto a different user account, the tool rewrites the artifact-review keys, but not the history itself.
* The renderer's `Local Storage` may still hold unsent draft comments for a deleted conversation. They are harmless and are not edited.
