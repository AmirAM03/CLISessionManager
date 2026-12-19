# CLISessionManager

A local web app that finds, inspects, backs up, restores, revives and deletes the agent
sessions of your agentic tools — including the ones the tools themselves lost, hide or left
half-deleted. Every tool is handled by its own *provider* and shown on its own page, with
its own vocabulary of states: a state such as "hidden" only exists for tools that can hide
sessions.

Supported today:

| tool | key | data |
|---|---|---|
| Claude Code (terminal, VS Code, `claude -p`, Agent SDK) | `claude` | `~\.claude` (or `%CLAUDE_CONFIG_DIR%`) + `%TEMP%\claude` |
| Claude Desktop (Code tab, Cowork) | `desktop` | `%APPDATA%\Claude` (Microsoft Store: `%LOCALAPPDATA%\Packages\Claude_*\LocalCache\Roaming\Claude`) + `~\.claude` |
| Antigravity CLI | `agy` | `~\.gemini\antigravity-cli` |
| Antigravity IDE | `ide` | `~\.gemini\antigravity-ide` + `%APPDATA%\Antigravity IDE` |
| Antigravity (legacy app) | `legacy` | `~\.gemini\antigravity` |
| DeepSeek Harness (desktop app, `dsh` CLI) | `dsh` | `~\.dsh` (or `%DSH_HOME%`) |
| OpenCode 2.x | `opencode` | `~/.local/share/opencode` + `~/.local/state/opencode` (or `$XDG_DATA_HOME`, `$XDG_STATE_HOME`, `$OPENCODE_DB`) |

Start `clisessionmanager.exe` (or `python -m clisessionmanager`). It serves the interface on `127.0.0.1` and opens it
in your browser; starting it again just reopens the running one. Close its window, press
Ctrl+C, or use the ⏻ button to stop it. Options: `--port N`, `--no-browser`,
`--backup-root DIR`.

| page | what it does |
|---|---|
| **Overview** | one card per installed tool: mode, state counts, problems with one-click fixes |
| **Tool page** | every session with that tool's states; filter by state / flag / text, sort, select; back up, revive, delete, purge ghost entries, restore, clean up; health check |
| **Session details** | title, state and what to do about it, files (open in Explorer), backups (restore), other copies found on disk, every prompt typed into it |
| **Search** | titles, ids, workspaces and prompts across all tools; "message contents & artifacts" searches inside conversations too |
| **Discover** | searches the disks for stray copies and backups; sessions missing from every tool are grouped by location with a button to bring them back |
| **Backups** | every archive in the backup folder, whether its session is still present, restore / verify |
| **Activity** | every operation run, with per-session results |
| **Settings & tools** | backup folder, supported tools, where they keep their data, their states |

Long operations run in the background with a progress bar; operations that change data run
one at a time.

---

## States per tool

**Claude Code** (no index: `/resume` lists the transcripts of the current folder's project)

| state | meaning | what to do |
|---|---|---|
| `resumable` | offered by `/resume` when Claude Code runs in its project folder | `cd <project>; claude --resume <id>` |
| `hidden` | started by `claude -p`, the Agent SDK or a background daemon; `/resume` never lists it | `cd <project>; claude --resume <id>` |
| `stranded` | its project folder no longer exists (moved / renamed / deleted), so `/resume` never offers it | Move it to where the project lives now |
| `misplaced` | filed under another project's folder | Move it back to its own project |
| `empty` | saved, but no prompt ever reached the model | delete it |
| `deleted` | transcript gone (Claude Code's automatic clean-up, or by hand); typed prompts remain in `history.jsonl` | restore a backup, or read the prompts |
| `unsaved` | only slash commands were run; never saved | delete to forget |
| `orphan` | only leftover per-session files | back up or delete |
| flag `● active` | open in a running Claude Code process | CLISessionManager will not modify it |
| flag `⏳ expiring` | Claude Code will delete it within a week (`cleanupPeriodDays`) | back it up, or keep transcripts longer |
| flag `⚠ damaged lines` | unreadable lines in the transcript (crash while writing) | back it up |

**Claude Desktop** (flags `Code` / `Cowork` say which tab a session belongs to)

| state | meaning | what to do |
|---|---|---|
| `listed` | in Desktop's list and opens there | – |
| `archived` | in Desktop's archive; its conversation is kept | Unarchive (Desktop has none for Cowork tasks) |
| `background` | a session Cowork runs for itself (Dispatch, radar); never listed | – |
| `unstarted` | created, but no turn ever ran | delete it |
| `lost` | listed, but its transcript or task folder is gone | restore a backup, or delete it |
| `unreadable` | damaged record; Desktop skips it | back it up, then delete it |
| `orphan` | Cowork task folder without a record | back up or delete |
| flag `● active` | Claude Desktop, or the session's Claude Code process, is running | CLISessionManager only reads and backs up |

**Antigravity CLI (`agy`)**

| state | meaning | what to do |
|---|---|---|
| `listed` | on disk and offered by `/resume` | – |
| `unindexed` | on disk, not in agy's index | Revive (agy re-indexes it) |
| `sub-agent` | run by a sub-agent of another conversation; agy keeps these out of `/resume` on purpose | `agy --conversation <id>` |
| `linked` | listed by agy, data stored by another Antigravity app | – |
| `ghost` | in agy's index, data gone | restore a backup, or purge the entry |
| `orphan` | only leftover brain / annotation files | back up or delete |
| `unsaved` | session started but never saved; only its typed prompts remain | read them in the details, delete to forget (shown with the "All" filter) |
| flag `● active` | open in a running agy process right now | CLISessionManager will not modify it |

**Antigravity IDE / legacy app**: `visible`, `hidden` (on disk, missing from the sidebar →
Revive), `ghost`, `orphan`.

**DeepSeek Harness** (mode `BROKEN` when the app cannot read its session list → Clean up)

| state | meaning | what to do |
|---|---|---|
| `listed` | in the app's session list | – |
| `archived` | in the app's archive; its conversation is kept | Revive to unarchive |
| `unlisted` | on disk, but no project lists it, so the app never shows it | Revive puts it back into its project's list |
| `sub-agent` | a sub-agent run, shown inside its parent; backed up and deleted with the parent | – |
| `missing` | the list names it, but its conversation is gone | restore a backup, or Clean up |
| `unreadable` | a session folder whose log has no readable first line | back it up, then delete it |
| flag `● active` | being written right now by the app or the `dsh` CLI | CLISessionManager will not modify it |
| flag `📌 pinned` | pinned in the app | – |

**OpenCode** (mode `LIVE`: its background server makes the changes; `BLOCKED`: OpenCode runs without
that server, so CLISessionManager only reads and backs up; `OFFLINE`: CLISessionManager changes the database itself)

| state | meaning | what to do |
|---|---|---|
| `listed` | in OpenCode's session list in the session's folder | `cd <folder>; opencode --session <id>` |
| `archived` | archived in OpenCode; its conversation is kept | Unarchive |
| `stranded` | its folder no longer exists | Move it to where the project lives now |
| `sub-agent` | a sub-agent run, shown inside its parent; backed up and deleted with the parent | – |
| `orphan` | a sub-agent run whose parent is gone; OpenCode never lists it | back it up or delete it |
| flag `● active` | its agent is working right now | CLISessionManager will not modify it |
| flag `⏸ suspended` | interrupted in its work; OpenCode resumes it by itself at its next start | – |
| flag `📌 pinned` | pinned in OpenCode | – |

The health check also reports empty conversations, sessions that exist only in backups,
deferred clean-ups, and differences between agy's two index copies.

---

## How Claude Code stores sessions

Observed with Claude Code 2.1.x on Windows and read from its code (2.1.311). The same storage
serves every surface that runs Claude Code: the terminal, the VS Code extension, the Desktop
app's Code tab, `claude -p` and the Agent SDK. Each record names its surface in `entrypoint`
(`cli`, `claude-vscode`, `claude-desktop`, `sdk-cli`, `sdk-ts`, `sdk-py`...); CLISessionManager shows it
as "started from".

* `projects\<enc>\<id>.jsonl` is the transcript: one JSON record per line, appended while the
  session runs (prompts, replies, tool calls, titles, cost, compaction boundaries...). `<enc>`
  is the folder the session was started in (after resolving links) with every UTF-16 unit
  outside `[A-Za-z0-9]` turned into `-`; a name over 200 characters is cut to 200 plus `-` and
  a base-36 hash of the path. On Windows the folder lookup ignores case (`d--Projects-X` serves
  `D:\Projects\X`).
* When Claude Code moves a running session to another folder itself, it re-files the
  transcript and appends `{"type":"relocated","relocatedCwd":...}`; the last such record is
  the session's folder from then on. A job transcript it sets aside is renamed
  `<id>.orphaned-<ms>-<hex>.jsonl`; CLISessionManager counts it with the session.
* `projects\<enc>\<id>\` holds sub-agent transcripts, large tool results and workflows;
  `projects\<enc>\memory\` is the project's memory (per project, not per session).
* Per session elsewhere: `file-history\<id>\` (the snapshots behind `/rewind`),
  `session-env\<id>\`, `debug\<id>.txt`, `todos\<id>-agent-*.json` (older versions),
  `plans\<slug>.md` (slug recorded in the transcript), `%TEMP%\claude\<enc>\<id>\` (scratch).
* `history.jsonl` holds every prompt typed into any session (`display`, `timestamp`,
  `project`, `sessionId`) and is appended to on every prompt; `sessions\<pid>.json` registers
  each running process with its session id and process start time.
* Nothing indexes sessions: `/resume` scans the folder of the current directory, so renaming
  or moving a project strands its sessions. It leaves out sessions whose `entrypoint` is
  `sdk-cli`, `sdk-ts` or `sdk-py` and background-daemon sessions; those open only by id.
* Claude Code itself deletes transcripts not written to for `cleanupPeriodDays` (default 30,
  user `settings.json`) when it starts. This is the main way sessions get lost; the typed
  prompts survive in `history.jsonl`.

What CLISessionManager does for Claude Code:

* **Move** re-files the transcript, session folder and set-aside copies under the new
  project folder and rewrites the `cwd` and `relocatedCwd` recorded in it (and in its
  sub-agent transcripts); other bytes of the
  records are left as they are. Optionally the project's memory goes along when no other
  session is left behind. The health check suggests the new location when a folder with the
  same name (ignoring case, spaces, `-` and `_`) exists next to the old one or among the
  projects Claude Code knows.
* **Back up** archives everything per session listed above except the scratch folder, plus
  the session's lines of `history.jsonl`; a running session's transcript is copied up to its
  last complete line. **Restore** puts the files back and merges the prompts into
  `history.jsonl` in time order.
* **Delete** removes every per-session file and the session's prompts from `history.jsonl`;
  the project's memory is kept. `history.jsonl` is only rewritten while no Claude Code process
  runs; otherwise the change waits for **Clean up**.
* **Keep longer** sets `cleanupPeriodDays` in Claude Code's `settings.json`, keeping every
  other setting (never below 1 day).
* `~/.claude.json` is never written: Claude Code rewrites it constantly.

## How Claude Desktop stores sessions

Read from the code of Claude Desktop 2.42304 for Windows (`%APPDATA%\Claude`; the Microsoft
Store app keeps the same tree under `%LOCALAPPDATA%\Packages\Claude_*\LocalCache\Roaming\Claude`).

* **Code tab**: one record per session, `claude-code-sessions\<account>\<org>\local_<uuid>.json`
  (title, folders, worktree, model, archived/starred...). The conversation is an ordinary
  Claude Code transcript in `~\.claude\projects` (entrypoint `claude-desktop`) named by the
  record's `cliSessionId` (+ `priorCliSessionIds` after `/clear`), so the `claude` tool shows it
  too. Next to the records: unsent input in `waiting-input\`, imported transcripts waiting in
  `imported-staging\`, tombstones `deleted_<id>`, and `archived-sessions.idx` (a loading hint).
* **Cowork**: one record per task, `local-agent-mode-sessions\<account>\<org>\local_<uuid>.json`
  (the Dispatch orchestrator's in `agent\`), and a task folder next to it named `local_<uuid>`
  or, for newer tasks, the first 8 hex digits of the id (two tasks can share one). It holds
  the task's `outputs\`, `uploads\`, an audit log and a whole Claude Code config in `.claude\`
  with the transcript. `document-baselines\<hash>\` holds more per-task data; the VM image in
  `vm_bundles\` is never touched.
* There is no index: Desktop reads every record once when it starts, keeps them in memory and
  saves them from memory without watching the folders. Changes made while it runs are lost,
  so CLISessionManager only reads and backs up then.
* Archive keeps the conversation (Cowork also drops the task's uploads). Desktop removes old
  sessions only when storage clean-up is turned on in its settings, or by an organization's
  retention policy.

What CLISessionManager does for Claude Desktop:

* **Back up** writes one archive per session: the record, the task folder or the Claude Code
  files of every `cliSessionId`, unsent input and the session's lines of `history.jsonl`.
  **Restore** puts them back, removes Desktop's tombstones and release markers so the
  conversation shows again, and merges the prompts into `history.jsonl`.
* **Unarchive** clears `isArchived` like Desktop's own unarchive (Code tab: also the kept-worktree
  flags), keeping every other key and Desktop's JSON layout.
* **Delete** removes the task folder (unless another task shares it) or every per-session Claude
  Code file, unsent input, document baselines, a scratch folder no other session uses, and the
  record last. Git worktrees are kept (they may hold uncommitted work), and a copy on claude.ai
  is not touched; the details say when either exists.

## How DeepSeek Harness stores sessions

Read from the code of DeepSeek Harness 0.2.1 (the `@deepseek-ai/dsh-*` packages in its
`app.asar`). Everything lives in `~\.dsh` (or `%DSH_HOME%`):

* **Sessions**: `sessions\<project>\<id>\session.v4.jsonl.zstd`, an append-only log of zstd
  frames with one JSON event per line. The first line is the header (id, creation time,
  `cwd`, and `parentSession` for sub-agents). `<project>` is the folder path with `\ / :`
  turned into `-`, wrapped in `--`. Reading it needs zstd: Python 3.14, or the `zstandard`
  package.
* **The session list**: `storages\workspace.json` holds the projects (path, title, ordered
  session ids), their order, and the archived and pinned ids. The app builds it from the
  session headers once; after that, a session shows only if a project lists it. The app is
  strict: the whole list fails to load when the file is not plain JSON, and a UTF-8
  byte-order mark (what Windows PowerShell 5.1 writes) is enough. It also fails when an
  invariant breaks: a session in two projects, a path claimed twice, or the order and the
  table disagreeing. The app keeps the list in memory and saves it from there, so CLISessionManager changes
  it only while the app is closed.
* **Per-session cache**: `storages\session_projcache\sessions\<id>.json` holds the title, the
  first prompt, the turn outline and stats. It is rebuilt from the log when it is missing.
* **Shared files**: attachments are content-addressed in `attachments\v1\` and shared by every
  session; CLISessionManager never touches them.
* **Open sessions**: a session being written holds the named semaphore
  `Local\dsh-session-lock-<sha256 of its session.lock path>`, so CLISessionManager can tell which sessions
  are open in the app or the CLI. The app itself has archive but no delete.

What CLISessionManager does for DeepSeek Harness:

* **Back up** writes one archive per session: its log, its cache and every sub-agent session
  below it, plus where the list showed it (project, archived, pinned). **Restore** puts the
  files back and lists the session again in the same place.
* **Revive** unarchives an archived session, or puts an unlisted one back into its project's
  list. The project is created the way the app creates one if it is gone.
* **Delete** removes the session folder, its cache (with set-aside copies), its sub-agents, and
  its ids from the list.
* **Clean up** makes the list readable again:
  * A list the app can't read only because of its encoding is rewritten exactly as the app
    writes it (`JSON.stringify(doc, null, 2)` plus a newline, UTF-8 without a BOM), keeping
    every key.
  * An unparseable list is set aside, so the app rebuilds it from the sessions.
  * Ids whose sessions are gone are dropped.
* CLISessionManager writes the list only after checking the app's invariants.

## How OpenCode stores sessions

Read from the code of OpenCode 2.6.4 and checked against the running program
(`tests/test_opencode_live.py`).

* **One database**: every session of every project is in `opencode.db` (SQLite, WAL). `session_v2` has
  one row per session (folder, title, cost, parent, archived / busy / suspended times),
  `session_message` and `session_part` the conversation, `event_sequence` a counter per session.
  System-prompt texts (`instruction_blob`) and file contents (`blob`) are stored once and shared.
* **Command outputs**: long outputs are in `shell/<project>/sh_*.out` and `tool-output/tool_*`; the
  conversation only names them. OpenCode leaves the shell files behind when it deletes a session.
* **The background server** owns the sessions while it runs (`service.json`: address and password).
  When it starts, it resumes suspended sessions, queued wake-ups and unfinished jobs by itself, so
  CLISessionManager never starts it.
* OpenCode 1.x used another table. CLISessionManager does not read it; start OpenCode 2.x once to convert it.

What CLISessionManager does for OpenCode:

* **Back up** writes one archive per session: a small database with all rows of the session and its
  sub-agents, plus the command outputs they name. It is safe while OpenCode works.
* **Restore** adds those rows in one transaction, or changes nothing. A restored session never starts
  working by itself: the suspended mark, wake-ups and unfinished jobs are dropped, and active
  automations come back paused. An archive with any other table is refused. "Replace existing" first
  keeps the current version in `_replaced`.
* **Delete** removes the session, its sub-agents and the command outputs no other session names. Like
  OpenCode's own delete, it leaves the automations the session set up; the result says how many are
  still active.
* **Move** needs the background server, because only OpenCode can tell which project a folder belongs to.
* **Clean up** drops tabs and pins of deleted sessions, while OpenCode is closed.

## How the Antigravity products store sessions

Reverse-engineered on Windows (IDE 1.107 / language server 2.5.5, agy 1.4.7). Protobuf
field numbers come from the schema descriptors embedded in the language server binaries.

### Shared by all three

| Path (under the data folder) | Content |
|---|---|
| `conversations\<id>.db` (+ `-wal`, `-shm`) | **The conversation.** SQLite (`trajectory_meta`, `trajectory_metadata_blob`, `steps`, …); every step is a protobuf `gemini_coder.Step`. |
| `conversations\<id>.pb` | Older conversations in the language server's encrypted store. |
| `brain\<id>\` | Artifacts, `.system_generated\logs\transcript*.jsonl`, `scratch\`, uploads. |
| `browser_recordings\<id>\` | Browser-agent recordings (can be gigabytes). |
| `annotations\<id>.pbtxt` | Title / pin / archive annotations. |

The products do **not** list sessions by scanning `conversations\`; each keeps an index, and
that index is where sessions get lost.

### Antigravity CLI (`agy`)

* The language server runs **inside `agy.exe`** (no separate process, no reachable API: its
  CSRF token never leaves the process).
* Index: `jetbox_summaries_proto.pb` (`SummariesState`: id → `CascadeTrajectorySummary`, plus
  file mod times) **and** its SQLite mirror `conversation_summaries.db`. A mirror row can point
  into another app's data folder (`app_data_dir` column) — that is a `linked` session.
* **On every start agy reconciles its index with the files in `conversations\`**: unindexed
  conversations come back by themselves, ghost rows do not go away. `agy models` starts the
  language server (and this reconciliation) without opening a conversation or generating
  anything; Revive and Restore use it so the result is visible immediately.
* Other per-session traces: `history.jsonl` (every prompt typed, with its conversation id —
  the only trace of sessions that were never saved), `cache\last_conversations.json`
  (workspace → last session, used by `agy -c`), `cache\conversation_metadata.json`
  (`is_internal` marks sub-agent runs), `presence\<id>.lock` (held with `LockFileEx` while a
  session is open — this is how CLISessionManager detects `active` sessions).
* Sub-agent conversations start with a "message from parent agent" step (step type 101,
  field 114) carrying the parent conversation id; CLISessionManager titles them after their parent.

### Antigravity IDE

* Index: `%APPDATA%\Antigravity IDE\User\globalStorage\state.vscdb`, key
  `antigravityUnifiedStateSync.trajectorySummaries` (base64 `Topic` → `Row` → base64
  `CascadeTrajectorySummary`). The IDE keeps it in memory and writes it back, so it is only
  edited while the IDE is closed. The IDE does **not** re-index on start: a lost row stays
  lost (`hidden`) until revived.
* While the IDE runs, CLISessionManager uses its language server like the IDE UI does
  (`LoadTrajectory`, `DeleteCascadeTrajectory`, `SubscribeToUnifiedStateSyncTopic`).
* Extra traces cleaned on delete: artifact-review rows, notification flags, the
  workspace → conversation map, and in every workspace's `state.vscdb` the recent-files
  history, artifact editor state and open tabs — plus each database's `.backup` twin.

### Legacy app

`agyhub_summaries_proto.pb` (same `SummariesState` as agy) plus, in newer builds, a
`conversation_summaries.db` mirror; both are kept in step.

---

## How the operations behave

CLISessionManager picks a mode per tool and shows it on every tool card and page:

* **LIVE** (IDE running, reachable): sidebar changes go through the IDE's language server.
* **OFFLINE** (tool closed): files, index and traces are edited directly, in transactions.
  The index file is copied to `CLISessionManager_Backups\_state\<tool>\` while it is rewritten and the copy
  is removed once the write succeeded (it would still hold the removed entries); only a failed
  write leaves one behind. Summary databases are compacted after a removal, so deleted rows do
  not linger in free pages. Deleting a conversation also drops it from agy's list when agy
  showed it (agy lists conversations stored by the other Antigravity apps).
* **RUNNING** (agy running): sessions that are not open may be backed up, restored and deleted
  (their files); agy's shared files (index, history, caches) are left alone and the ids are
  queued. Clean up finishes them once every agy process has exited; the health check reminds you.
  `active` sessions are never touched.
* **BLOCKED** (IDE/legacy running but unreachable): list changes are refused, because the app
  would silently overwrite them.

**Backup** writes one `.agcm` zip per session to `%USERPROFILE%\CLISessionManager_Backups\<tool>\`: the
`.db` via SQLite's online backup API (consistent even while being written), brain,
recordings (can be skipped), annotations, the exact index row and IDE extras.
Every file is SHA-256 hashed while written; archives are written as `.part` and renamed;
unchanged sessions are skipped; archives are written in parallel; Verify re-checks them.

**Restore** stages on the same drive, verifies checksums and SQLite integrity, moves files
into place (never overwriting unless "replace existing" is ticked, which keeps the replaced copy in
`CLISessionManager_Backups\_replaced\`), then lists the session the tool's own way. An archive goes back
into the tool it came from unless another one is chosen; IDE and agy share the conversation
format. Import brings a session in from a stray data folder found by Discover, through a
temporary verified archive, without modifying the source.

**Delete** makes no backup unless "Write a backup of each one first" is ticked. It removes the session from the
tool's list, deletes every file it owns, removes every trace listed above, and finally checks
for residue and reports anything left.

**Discover** walks the home folder and every other fixed drive ("Also walk the whole system drive" adds the
system drive) for Antigravity-style data folders — installed tools' own and stray copies — and
for `.agcm` / pre-2.0 `*_global_backup.zip` archives. The result is saved to
`%LOCALAPPDATA%\clisessionmanager\discovery.json` and shown again on later visits. Sessions that exist only
there are listed per location with a button that brings them back.

Reading never leaves files behind: databases without a live WAL are opened immutable, so no
`-wal`/`-shm` companions are created.

---

## Adding a tool

Implement `clisessionmanager.base.Provider` (states, flags, capabilities, `open()`, `doctor()`, `search()`,
`details()`, `session_ops()`; findings carry `Action`s that become buttons) and register it
in `clisessionmanager/registry.py`. The web interface renders whatever the provider declares:
`session_ops()` decides which buttons a session gets, a details row labelled `open with`
becomes a copy button. `clisessionmanager/claudecode/` is the smallest complete example.

## Running from source

```
pip install -r requirements.txt     # PyInstaller for build.bat, zstandard to read DeepSeek Harness logs
python -m clisessionmanager                       # starts the web interface
pip install .                        # or install it: then just run `clisessionmanager`
python -m unittest discover -s tests -v
set CLISESSIONMANAGER_LIVE_AGY=1 && python -m unittest tests.test_agy_live -v   # against the real agy
CLISESSIONMANAGER_LIVE_OPENCODE=1 python -m unittest tests.test_opencode_live -v   # against the real OpenCode, in a throwaway home
```

The tests run on copies of real conversations inside throwaway home folders; your data is not
touched; the web test drives the real HTTP server against such a sandbox. The live test starts the real `agy` (only `agy models`: no conversation, no
generation) against such a sandbox. `build.bat` builds `dist\clisessionmanager.exe` with PyInstaller (the Python standard library, plus
`zstandard` when installed; the page uses no external resources).

## Limits

* Built for Windows. Linux is tested for OpenCode and Claude Code; there, CLISessionManager tells a running agy or
  DeepSeek Harness by its process name and open lock files. macOS is untested.
* The interface listens on 127.0.0.1 only and every API call needs the token embedded in the
  page, so other web sites and other machines cannot use it.
* Absolute paths recorded *inside* a conversation's history are kept as they are.
* agy's live state cannot be changed from outside; changes to its shared files wait until it
  is closed.
