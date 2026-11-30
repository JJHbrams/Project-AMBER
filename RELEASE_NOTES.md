# Release Notes

## 2026-11-30 - v1.5.30: Semantic Work Out of the MCP Server, Sessions Close, One Bridge Process

### Highlights

- **Semantic processing no longer freezes the MCP server.** The Kuzu graph and the embedding
  model live in a separate `semantic-worker` process. While it loads, `/health` keeps answering
  (p99 18 ms, previously stalls of up to 181 s) and semantic tools answer "not ready" in about
  5 ms. The MCP server shrank to 91 MB (no torch or kuzu loaded).
- **Sessions close on their own.** Idle sessions close after 8 hours without reflection; a resumed
  conversation continues in a linked session.
- **One bridge process per client session and no temp unpacking.** The onedir bridge replaces the
  onefile one that unpacked 50 MB into `%TEMP%` on every start.
- **The overlay starts once.** Logon start moved to the Run key, and a named mutex makes a second
  launch exit and a restart hand over cleanly.
- **Memory capture and sync work again.** Also included since 1.5.27 (1.5.28 and 1.5.29 were
  development-only): SDK user prompts are stored and missing ones recovered, capture follows every
  changed transcript at a fraction of the CPU, and post-session sync completes again for the first
  time since 2026-09-15.

### What Changed

- `core/graph/semantic/worker.py`, `supervisor.py`, `client.py`, `ops.py`, `sync_ops.py`,
  `context_ops.py`, `discovery.py`, `owner_lock.py` (new); `mcp_server.py`,
  `core/context/context_builder.py`, `core/memory/store.py`: worker process, supervision and
  adoption, not-ready responses, the `get_context` semantic budget, and single-owner Kuzu.
- `core/memory/store.py`, `core/graph/semantic/stm_promoter.py`, `overlay/main.py`,
  `core/storage/db.py`: idle close with `close_reason` and resumption through
  `continued_from_session_id`.
- `engram-mcp-bridge.spec`, `engram-overlay.spec`, `installer/engram-overlay.iss`,
  `installer/build-overlay.ps1`, `installer/sidestep-engram-bridge.ps1`,
  `installer/check-bridge-single-process.ps1` (new), `core/install/mei_cleanup.py` (new),
  `core/install/overlay_manifest.py`: onedir bridge in a versioned folder, single-process smoke,
  cleanup of unused versions and leftover temp folders.
- `core/entrypoint.py`, `installer/joint-startup.ps1`, `overlay/settings_window.py`: host mutex,
  Run-key autostart and the matching settings toggle.
- `core/memory/transcript_tailer.py`, `core/memory/transcript_capture.py`,
  `core/memory/capture_state.py`, `core/observability/liveness.py`: offset-based capture, poison
  record handling, staleness reporting.
- `scripts/dev/dedupe_messages.py`, `scripts/dev/close_stale_sessions.py`,
  `scripts/dev/recover_transcript_user_turns.py`: one-off maintenance tools.

### Impact

- Existing installs are offered this release through **check for update**. Open sessions keep
  working during the upgrade; they move to the new bridge when they reconnect.
- A Startup-folder shortcut created by an earlier version is migrated to the Run key.
- Old duplicate messages and stale open sessions are not removed automatically; the maintenance
  scripts do that on request (overlay stopped, backup first).
- This release ships the Standalone Windows installer only. The server/client split (Client
  Overlay installer, Server Docker image) is on hold, so this is not a complete three-deliverable
  AMBER release, and the semantic worker has not been run in the Docker server mode.

### Validation

- Installed builds 1.5.30.978–980 on the development PC (Windows 11):
  - Semantic worker killed: ready again in 25.8 s while `/health` answered 49 polls at p50 2 ms,
    p99 18 ms; MCP killed alone: the same worker was adopted and stayed ready.
  - A client-identical stdio launch of the installed bridge: one process, no temp folder,
    64 tools, semantic search returned results.
  - Upgrade with six sessions open on the old bridge: no rollback; an old-bridge temp folder in use
    survived cleanup while unused ones were removed.
  - Idle close, empty-session close and resumption through `continued_from_session_id`; a poison
    transcript line was skipped while the lines around it were stored.
  - Overlay quit and relaunch, and restart handover: no leftover processes, one of each role after
    restart.
  - Post-session sync: all five stages succeeded through the worker.
- The release installer AMBER_1.5.30.983 passed the frozen runtime contract, role smoke,
  dashboard smoke and the bridge single-process check.
- Tests: no new failures against the unmodified baseline (2,184 passed); two independent
  acceptance audits; the four defects they found were fixed and re-verified in the installed build.
- Not yet verified: a Windows reboot with the new Run-key autostart; the staleness path of a file
  stuck in backoff and the idle-close race guard ran only in unit tests; the Docker server mode.

## 2026-11-26 - v1.5.27: MCP Server Stays Responsive, Upgrades Pass Open Sessions

### Highlights

- **The MCP server no longer freezes behind session status reports.** One lock
  serialized every session's reports while HTTP went out under it, and the
  event loop waited on the same lock. Report latency p99 dropped from 8.2 s to
  141 ms, and stalls of 5 s or more caused by reporting went from 27 a day to 0.
- **A slow disk can no longer stop the server through a log write.** Logs go
  through a bounded queue and a writer thread; MCP log records are single
  lines again.
- **Upgrades no longer roll back, or leave the overlay off, while Claude
  sessions are open.** Setup moves running session bridges aside, and restores
  them and restarts the overlay if it cannot finish.
- Also included since 1.5.25 (released as 1.5.26 in development only): long
  synchronous tools no longer freeze the server and drop every client, the
  embedding model is bundled again (#15), hooks no longer lock files during
  upgrades (#14), the auto-checkpoint full scan and one-shot LLM re-capture are
  fixed, and setup configuration works under Windows PowerShell 5.1.
- The DRTECH label is removed from the product name and installer publisher.

### What Changed

- `core/integrations/mcp_presence.py`, `core/integrations/presence_outbox.py`
  (new): status state is computed under a short memory-only lock; one sender
  thread delivers per-session coalesced slots outside any lock, ordered by
  generation and sequence numbers. The event loop only enqueues.
- `core/integrations/session_title_cache.py`: lookups once per identity,
  writes on a dedicated thread; the DPAPI secret is unwrapped once.
- `core/observability/nonblocking_stdio.py` (new), `core/entrypoint.py`,
  `mcp_server.py`: non-blocking stdout/stderr for HTTP transports;
  single-line log formatter.
- `core/integrations/mcp_tool_runtime.py`: lane thread pools for synchronous
  tools, a presence lane, per-call timing, and a loop-stall watchdog that logs
  all thread stacks.
- `installer/sidestep-engram-bridge.ps1` (new), `installer/engram-overlay.iss`,
  `installer/stop-engram-processes.ps1`: bridge sidestep before the in-use
  check, restore and overlay restart on an incomplete setup, cleanup of renamed
  copies.
- `engram-overlay.spec`, `core/install/model_manifest.py`: embedding model
  bundled and verified at build time.
- `core/install/pe_version.py`, `overlay/settings_window.py`: product label.

### Impact

- Hooks and tools stay responsive while other sessions are busy or the overlay
  is slow; Codex `tool call failed` hook errors stopped on the development PC
  (18 the day before the fixes, 0 after).
- Existing installs are offered this release through **check for update**.
  Open sessions keep working during the upgrade.
- This release ships the Standalone Windows installer only. The server/client
  split (Client Overlay installer, Server Docker image) is not released yet,
  so this is not a complete three-deliverable AMBER release.

### Validation

- Installed builds 1.5.26.956–959 on the development PC (Windows 11):
  - With the overlay process suspended for 12 s, `/health` answered in at
    most 31 ms with no failures, and status reports answered in at most 157 ms.
  - After install, 483 status reports had p50 14 ms, p99 141 ms; no
    reporting-caused loop stall.
  - Upgrade with 8 open session bridges, no manual step: no rollback, all
    sessions kept running, overlay and MCP server up (`/health` 200).
- The release installer AMBER_1.5.27.963 passed the frozen runtime contract,
  role smoke and dashboard smoke; the bundle contains the new modules and no
  DRTECH label.
- Tests: new presence (26), non-blocking stdio (7), installer bridge (18),
  watchdog and ratchet suites pass. Against the unmodified baseline, the only
  new full-suite failures were environment-dependent (identical on the
  baseline when rerun) or timing flakes. Independent acceptance audits found no
  defects.
- Not yet verified: a full day of observation; the restore-and-restart path of
  an incomplete setup ran only in unit tests (a failing install could not be
  induced, because Restart Manager closed every other locking process).

## 2026-11-16 - v1.5.25: No More Silent Overlay Deaths, No Orphaned Services, Safe Frontmatter

### Highlights

- **The overlay no longer dies at shutdown with no record.** Promotion scoring
  loaded the embedding model (sentence-transformers, pandas, pyarrow) inside
  the overlay process even though the overlay never uses embeddings there.
  With the model loaded, quitting crashed in `arrow.dll`. On the development
  PC, every shutdown death since September happened on a quit with the model
  loaded (8 of 16 such quits), and none on the 11 quits without it. The
  overlay now never loads the model.
- **A crashed overlay no longer leaves the MCP server, kg-watcher and
  dashboard running as orphans** that block the next start. They are tied to
  the overlay's lifetime and exit with it.
- **`kg_update_node` can no longer corrupt a note's frontmatter** with a
  summary containing `: `, backslashes, a leading `#` or newlines.
- A new Mnema character (the default stays `engram-icon`) and a headless MCP
  service for future server/client deployment.

### What Changed

- `core/graph/semantic/stm_promoter.py`: novelty only computes an embedding
  when the semantic graph is enabled; in the overlay role it falls back to the
  neutral score without touching the model.
- `core/graph/semantic/semantic_graph.py`: under `ENGRAM_RUNTIME_ROLE=overlay`
  the encoder logs `overlay 역할 — 인코더 호출 차단` and returns nothing before
  any import, so no other path can load the model there either.
- `core/entrypoint.py`, `overlay/main.py`: the start line records the host
  PID and `quit()` records whether pyarrow, pandas and torch are loaded, so
  Windows crash records can be matched to the host and the fix measured.
- `core/install/job_object.py` (new), `overlay/main.py`: the MCP server,
  kg-watcher and dashboard are assigned to one kill-on-close Windows Job
  Object owned by the overlay. The overlay itself and a host started by
  restart are never assigned, so a restart cannot take the new host down.
- `core/install/service_lifecycle.py`: a dashboard left holding its port
  after its overlay died is stopped at startup when it is verifiably ours
  (our exe, parent gone); anything unverified is still refused.
- `core/graph/knowledge/knowledge_graph.py`: the summary is written through
  YAML serialization and every text replacement is literal; a failed file
  patch is logged instead of raised after the DB update.
- `mcp_server.py`: `engram_search_memories` is described as the first stop for
  "what did we do last session" questions; `engram_search_transcript` is for
  verbatim wording and is ranked by match, not recency.
- Also included since 1.5.24: overlay restart handover and prompt exit after
  quit, kg-watcher sync-storm and duplicate-id fixes, MCP session rebind and
  listener recovery, the Mnema native character and sprite mappings,
  `engram_service.py` / `Dockerfile.service` (headless MCP service), and the
  shared LLM creed (`docs/llm/creed.md`, `scripts/render_llm_creed.py`,
  `AGENTS.md`, `CLAUDE.md`, `.github/workflows/llm-creed.yml`).

### Impact

- Fewer silent overlay deaths; when the overlay does stop unexpectedly, its
  services stop with it and the next start works without manual cleanup.
- Existing 1.5.24 installs are offered this release through the overlay's
  **check for update** menu.
- This release ships the Standalone Windows installer only. The
  server/client split (Client Overlay installer, Server Docker image) is not
  released yet, so this is not a complete three-deliverable AMBER release.

### Validation

- Frozen build, development PC (Windows 11): with the fix, the promotion path
  ran on 41- and 100-message sessions with no model load and quit logged
  `pyarrow=False pandas=False torch=False`; no Windows crash record
  (Event 1000) for `engram-overlay.exe` across all runs. The previous build,
  quit with the model loaded, still crashed in `arrow.dll` right after its
  cleanup finished.
- Job Object: `taskkill /F` on the overlay removed all three services within
  3 s and freed ports 17384/17385/8501; the next start succeeded without
  manual cleanup; a second-host handover and the context-menu restart both
  left the new host running outside the job with its services inside it.
- Installed build 1.5.25.943 (`/VERYSILENT` setup, exit 0): running host
  version 1.5.25.943 with the PID on its start line, services in the job.
- Tests: new frontmatter (14), Job Object (real-process) and service
  lifecycle suites pass (37); 290 related tests pass and the 18 failing ones
  fail identically on the unmodified baseline (kuzu not installed). An
  independent acceptance audit passed all criteria.
- Not yet verified: the in-session pandas `hashtable` stack-overflow crashes
  reported on another machine; they share the same precondition (model loaded
  in the overlay) and are being observed after this release.

## 2026-10-02 - v1.5.24: Codex Persona, Idle-Proof MCP Sessions, Per-Conversation Memory, New Character

### Highlights

- **The persona now holds in Codex.** Codex received the persona only as a
  tool result, and GPT models treat tool output as data, so they kept a polite
  default voice. The Codex SessionStart hook now fetches the live Engram
  context itself and injects it as a developer instruction. The hook prints
  nothing when Engram MCP is disabled, the overlay is not running, or the
  identity is still the unnamed default.
- **Coming back after 30 idle minutes no longer breaks every Engram tool**
  with `Session terminated` (#12). The server drops idle MCP sessions after 30
  minutes; the bridge now reconnects and resends the one request the server
  rejected before dispatch.
- **Memory stays with its own conversation.** Session lookup was keyed per
  server process, so one conversation could summarize or close another's
  session. Lookup is now per Claude/Codex session ID and survives bridge
  reconnects and overlay restarts.
- A new default overlay character, `engram-icon`. The previous character can
  still be selected in settings.

### What Changed

- `core/integrations/engram_bootstrap.py`: the Codex branch of the
  SessionStart hook is a small PowerShell MCP client (no Python needed). It
  calls `engram_get_context_once` with the Codex session ID, prints the
  context as UTF-8 within Codex's hook output budget (identity, persona and
  rules first), and deletes its MCP session. The Claude branch output is
  unchanged.
- `mcp_server.py`: `engram_get_context_once` takes an optional
  `native_session_id`. `summarize`, `close`, `save_message`, `peek_stm` and
  transcript scope resolve the caller's session through the native session ID
  learned from hook events, then a per-connection binding. A no-argument
  summarize/close uses the session's own scope. An open session in another
  scope now reports `scope_mismatch` instead of `ended_session`. A
  conversation change on the same connection fails closed and reloads the
  persona.
- `core/integrations/mcp_recovery_bridge.py`: an upstream `Session
  terminated` error (code 32600, also -32600) drops the transport and
  reconnects; the triggering request is resent once after reinitialization,
  otherwise it returns `outcome_unknown`. Other transport losses are still
  never replayed.
- `overlay/native_engram_icon.py`, `resource/character/engram-icon/**`,
  `config/overlay.yaml`: the new character and its validated sprite set.
- KG: frontmatter `relations: [{to, rel, context}]` become typed edges;
  `[[file#^block|alias]]` links resolve; an incremental sync re-resolves links
  whose targets appeared later.
- `installer/modules/07_shims.ps1`: the Codex shim's first prompt asks for a
  bootstrap call only when the hook has not already injected the context.

### Impact

- Codex sessions answer in the configured persona voice from the first reply,
  without an extra bootstrap tool call.
- Idle sessions recover silently; no `/mcp` reconnect after a break. Bridges
  already running from 1.5.23 keep the old behavior until the client session
  is restarted or reconnected.
- One conversation gets one STM session. Sessions left open by earlier
  versions are not cleaned up yet (#13).
- Existing 1.5.23 installs are offered this release through the overlay's
  **check for update** menu.

### Validation

- Codex CLI 0.159.3, model gpt-6-sol, installed build: with Engram enabled the
  hook injected one developer message, the model made no
  `engram_get_context_once` call and replied in the persona voice; with
  `mcp_servers.engram.enabled=false` the hook printed nothing and the reply
  was the default polite voice. The hook-created STM session carried the
  Codex session ID.
- A/B before the change: the same persona as a tool result gave the polite
  default voice (one run skipped the tool call entirely); as a developer
  instruction it gave the persona voice.
- Installed runtime: after an overlay restart, a no-argument
  `engram_summarize_session` hit the caller's own session; a fresh Claude
  session produced exactly one STM session with its native ID.
- Tests: session rebind (38), Codex hook renderer and runtime against a fake
  MCP server, native-session binding, and bridge replay suites pass; 160
  tests across the affected files, no new failures against the 1.5.23
  baseline. Two independent acceptance audits passed the code.
- Release build: `build-installer.ps1 -Release` (full build, full smoke).
- Not yet exercised at runtime: the bridge's resend after a real 30-minute
  idle expiry (covered by unit tests against the SDK's exact error shape).

### Files

- `core/integrations/engram_bootstrap.py`, `installer/modules/07_shims.ps1`
- `mcp_server.py`, `core/integrations/mcp_recovery_bridge.py`
- `overlay/native_engram_icon.py`, `overlay/character.py`, `overlay/config.py`,
  `overlay/settings_window.py`, `config/overlay.yaml`,
  `resource/character/engram-icon/**`
- KG sync modules and tests under `test/`

## 2026-10-01 - v1.5.23: MCP Auto-Reconnect, UTF-8 Bridge, AMBER Launcher, Faster Builds

### Highlights

- Claude and Codex now reach Engram through a **persistent stdio recovery
  bridge**. When the overlay restarts or is replaced, the bridge follows the
  readiness stream and reattaches to the new backend by itself; no `/mcp`
  reconnect is needed.
- Fixed MCP calls with Korean arguments (`engram_save_memory`,
  `kg_patch_section`, ...) failing with `backend transport lost`. The bridge
  decoded Windows stdin as cp949; it now reads UTF-8 bytes.
- The collapsed launcher shows the **AMBER identity mark** instead of the
  purple chat pebble, and the exe and installer icons use it too.
- Frozen builds: a code-only change now ships in about 5 minutes instead of
  46, and a full build takes about 18 minutes.

### What Changed

- `core/integrations/mcp_recovery_bridge.py`, `scripts/engram_mcp_bridge.py`,
  `engram-mcp-bridge.spec`, `overlay/mcp_recovery_events.py`,
  `overlay/stm_server.py`, `core/install/mcp_bridge_config.py`,
  `installer/mcp-bridge/**`, and `installer/modules/05_config.ps1` add the
  bridge, its readiness event stream, and its registration for Claude and
  Codex. Only protocol initialization is replayed; an application request in
  flight when the backend is lost returns `outcome_unknown` and is never
  resent.
- The bridge reads `sys.stdin.buffer` and decodes UTF-8 per line; an
  undecodable line gets a `-32700` reply instead of dropping the pipe.
- `overlay/character.py` draws the launcher from the bundled
  `resource/icon.png` with a brighter hover frame and a focus ring. Alpha is
  hardened because the window is chroma-keyed; the canvas pebble remains the
  fallback.
- `installer/build-exe.ps1` builds only the exe (no install steps 1-8).
  `installer/build-overlay.ps1` asks `core/install/overlay_manifest.py --plan`
  for reuse, fast, or full against the artifact's schema-2 manifest. A fast
  plan hardlink-clones the artifact, recompiles only the changed app `.pyc`
  files (`core/install/app_payload.py`), restamps the PE version
  (`core/install/pe_version.py`), and runs only the smoke roles the change
  reaches. The live overlay stays up during the build and is stopped only for
  the publish swap. Old artifacts are deleted in the background.
- `engram_overlay_entry.py` is a stub; its logic moved to
  `core/entrypoint.py`. The frozen runtime contract reports the app payload
  digest, module origins, and build kind, and a build fails if they disagree
  with the manifest.
- Codex gets its own SessionStart directive, the unsupported Claude
  SessionEnd MCP hook is retired, and closed-session context-once rebinding
  stays within its own conversation.

### Impact

- Sessions survive overlay upgrades and restarts without manual reconnects.
- Korean memory saves and wiki patches work.
- Release installers are always built with a full PyInstaller build and the
  full smoke set; the fast path is for local development builds.
- Existing 1.5.22 installs are offered this release through the overlay's
  **check for update** menu.

### Validation

- `test/test_mcp_recovery_bridge.py` reproduces the cp949 failure (it fails
  on the old code with `UnicodeDecodeError`) and passes with the fix; a live
  probe against the running backend returned 4/4 for raw UTF-8 Korean calls.
- Six bridges started before an overlay swap reattached to the new backend on
  their own.
- `test/test_overlay_fast_path.py` and `test/test_build_exe_publish.py` (53
  tests) plus the broader build/runtime suites (194 tests) pass.
- Measured builds: full 1,063-1,097 s; code-only fast path 294 s and 326 s,
  both running runtime-contract and smoke-check on the stage before publish.
- Release build: `build-installer.ps1 -Release` ran a full build with
  runtime-contract, smoke-check (including a real embedding), and dashboard
  smoke all passing, then packaged `AMBER_1.5.23.883_x64-setup.exe`.
- Not yet exercised at runtime: the fast path's bridge-rebuild branch, PE
  restamp on a version change, and a cleanup failure on a locked file.

### Files

- `core/integrations/mcp_recovery_bridge.py`, `scripts/engram_mcp_bridge.py`,
  `engram-mcp-bridge.spec`, `overlay/mcp_recovery_events.py`
- `overlay/character.py`, `resource/icon.ico`, `resource/icon.png`
- `installer/build-exe.ps1`, `installer/build-overlay.ps1`,
  `installer/build-installer.ps1`, `core/install/app_payload.py`,
  `core/install/overlay_manifest.py`, `core/install/pe_version.py`,
  `core/install/stage_clone.py`, `core/install/runtime_contract.py`,
  `core/entrypoint.py`, `engram_overlay_entry.py`, `engram-overlay.spec`

## 2026-09-23 - v1.5.22: Situational Humor and a Tutorial Persona Fix

### Highlights

- The first persona patch. `humor` now drives a **situational humor module**
  instead of reaching the model as a bare number: off in serious or
  safety-sensitive situations, light in casual ones, never mandatory.
- Fixed new users getting a blank persona tab and a refused save when they
  open the persona settings from the tutorial. A fresh install's empty
  persona DB is now seeded before loading.
- When the persona DB is genuinely unreadable, `persona.user.yaml` values
  are still shown, while inputs are locked and the banner explains why.
- Upgrade installs stop the running overlay before replacing files.

### What Changed

- `core/identity/personality.py` (new), `core/identity/service.py`,
  `core/identity/__init__.py`, `core/context/context_builder.py`,
  `core/memory/bus.py`, and `mcp_server.py` add the situational humor
  evaluator and thread the Engram session key into prompt context so cadence
  is isolated per session.
- `overlay/settings_window.py` seeds an uninitialized persona before reading
  the DB baseline, shows the user YAML when the DB is unreadable, and locks
  sliders, pins, the fewshot-only option, DB overwrite buttons, and text
  inputs in that state.
- `installer/engram-overlay.iss` and `installer/stop-engram-processes.ps1`
  stop processes under the installed artifact path before install and enable
  Restart Manager for `*.exe`, `*.dll`, and `*.pyd`.

### Impact

- New users can finish the tutorial's persona step.
- Existing installs keep their evolved persona baseline; the seed only
  writes an empty row.
- Existing 1.5.21 installs are offered this release through the overlay's
  **check for update** menu.

### Validation

- `test/test_settings_persona_safety.py` (12 tests) covers the empty-DB seed,
  an evolved baseline surviving the seed, the unreadable-DB lock, the invalid
  YAML lock, unlocking on a later successful load, and keeping the failure
  banner after Save. The empty-DB test fails without the fix.
- The real Tk settings window was opened from source with an unreadable and a
  valid DB baseline and captured.
- The full test suite was compared against v1.5.21: no new failures remain
  (three stale call expectations were updated for the new session key).
- Not yet exercised: the tutorial flow on a clean profile with the frozen
  installer.

### Files

- `core/identity/personality.py`
- `core/identity/service.py`
- `core/identity/__init__.py`
- `core/context/context_builder.py`
- `core/memory/bus.py`
- `mcp_server.py`
- `overlay/settings_window.py`
- `installer/engram-overlay.iss`
- `installer/stop-engram-processes.ps1`
- `docs/design/0008-situational-humor.md`
- `VERSION`
- `CHANGELOG.md`
- `test/test_context_once_cache_key.py`
- `test/test_context_personality_modules.py`
- `test/test_situational_humor.py`
- `test/test_session_lifecycle.py`
- `test/test_settings_persona_safety.py`
- `test/test_memory_bus.py`
- `test/test_mcp_directives_api.py`
- `test/test_build_smoke_profile.py`
- `test/test_install_user_config.py`

## 2026-09-20 - v1.5.21: Update Check, Optional Add-ons, and a Bubble Turn-Close Fix

### Highlights

- The overlay right-click menu gained **check for update**. It compares the
  latest GitHub release tag against the installed version, downloads and
  launches the installer on consent, and lets the user decline after download
  while keeping the downloaded file.
- `setup.exe` now offers four optional add-ons (image-forge,
  structured-reporting, session-orchestrate, feature-spec), bundled at build
  time from each repo's remote ref. Existing installs are updated; skills the
  user wrote themselves are never overwritten; MCP servers are registered only
  when their prerequisite actually resolves.
- Fixed a bubble turn that could stay open forever — thinking bubble stuck, no
  reply — because every turn-closing side effect lived in a single
  provider-message branch. Turn closing now has one path. The Codex provider
  had the same defect with a worse effect: an ambiguous result wedged the
  session so no further turn could be sent.
- Fixed install failing at the very end on profiles where Windows special
  folders do not resolve (`GetFolderPath` returns an empty string, which then
  crashed `Join-Path`).
- Daily notes now group by **project** instead of by time: project is the
  outer heading and time is the inner one, so reading one project's day no
  longer means skipping past every unrelated entry. A migration script
  converts existing notes.
- Fixed project-to-wiki-node linking to resolve the project's **overview**
  note instead of an exact node-id match, which let an unrelated child report
  win the link or leave some projects unlinked entirely.

### What Changed

- `overlay/character.py`, `overlay/main.py`, `overlay/update_check.py`, and
  `core/update/` compare the latest GitHub release tag against the installed
  version (3-part tag vs. 4-part local, compared on the shared components)
  and drive the download/consent/launch flow.
- `installer/addons.pin`, `installer/addons.ps1`,
  `installer/addons-schema.ps1`, `installer/build-addons.ps1`, and
  `installer/build-addons-includes.ps1` add the add-on procurement and
  selective-install pipeline; `addons/feature-spec/` is bundled as one of the
  four offered add-ons.
- `overlay/bubble/session.py`, `overlay/bubble/codex_session.py`, and
  `overlay/bubble/bubble_manager.py` unify turn-closing side effects into one
  path instead of a single provider-message branch.
- `installer/install.ps1`, `installer/joint-startup.ps1`, and
  `installer/modules/{02_interactive,07_shims,10_shortcuts}.ps1` guard
  Windows special-folder resolution before `Join-Path`.
- `core/memory/daily_checkpoint.py` groups checkpoint entries by project
  heading instead of by time, and `core/context/project_scope.py` resolves a
  project's overview note (four filename conventions, sort-prefix agnostic)
  instead of matching node ids by prefix.
  `scripts/dev/migrate_daily_notes_to_project_sections.py` migrates existing
  notes (dry-run by default, `--apply` keeps a `.bak`).
- `core/integrations/claude_cli_transport.py` drops a blank `CLAUDE_CONFIG_DIR`
  before spawning the CLI, and `core/graph/semantic/stm_promoter.py` escalates
  three consecutive summary failures to an error naming what stopped working —
  automatic checkpoints had been silently producing nothing for two days.

### Impact

- Users can update from inside the overlay without hunting down the release
  page, and a declined download is not re-fetched.
- Optional add-ons install without requiring network access or credentials at
  install time, and never clobber a user's own same-named skill.
- A bubble session no longer gets permanently stuck after an ambiguous
  provider result, particularly on the Codex path.
- Installs on profiles with non-resolving special folders no longer fail at
  the last step.
- A project's daily activity reads as one contiguous block instead of being
  interleaved with every other project worked on the same day.
- Project wikilinks in the daily note point at the actual overview page
  instead of an unrelated report or nothing at all.

### Validation

- Unit/integration suite: 1,432 passed (35 pre-existing failures unrelated to
  this change).
- Real overlay smoke: a normal turn's four stages passed.
- `setup.exe` add-on install exercised for 4 add-ons and 2 add-ons, with
  Claude Code skill recognition confirmed afterward.

### Files

- overlay/character.py
- overlay/main.py
- overlay/update_check.py
- core/update/__init__.py
- core/update/github_release.py
- installer/addons.pin
- installer/addons.ps1
- installer/addons-schema.ps1
- installer/build-addons.ps1
- installer/build-addons-includes.ps1
- installer/build-cache.ps1
- installer/build-installer.ps1
- installer/configure.ps1
- installer/engram-overlay.iss
- installer/install.ps1
- installer/joint-startup.ps1
- installer/modules/02_interactive.ps1
- installer/modules/07_shims.ps1
- installer/modules/10_shortcuts.ps1
- addons/feature-spec/
- overlay/bubble/session.py
- overlay/bubble/codex_session.py
- overlay/bubble/bubble_manager.py
- core/memory/daily_checkpoint.py
- core/context/project_scope.py
- scripts/dev/migrate_daily_notes_to_project_sections.py

## 2026-09-18 - v1.5.20: Persona by Example and Per-Conversation Sessions

### Highlights

- The persona is learned from example utterances instead of adjectives.
  Examples accumulate from real conversation, the person can correct or delete
  them, many short exemplars are preferred over a few long ones, and what
  provoked an utterance is recorded with it.
- Each LLM conversation gets its own Engram session, and conversation history
  is separated by project tag rather than by splitting the store. Checkpoints
  carry the directories the work happened in.
- Identity is delivered only through the `engram_get_context` response. No copy
  is kept in `~/.claude/CLAUDE.md` or `~/.codex/AGENTS.md`; a leftover block is
  cleared once at startup with a backup and an atomic replace. A session
  without an Engram connection should have no persona. This copy path was added
  and removed within the same development cycle, so behavior is unchanged for
  users of the 1.5.19 installer.
- Codex hook migration is inline, idempotent, and safe under dry runs. The test
  suite no longer writes to the user's real database or home directory.

### Validation and caveats

- Curated public source is synchronized from Engram `5d129c9` for release build
  `1.5.20.825`.
- The full source suite result was 1,338 passed, 34 failed, 4 skipped, and 173
  subtests passed. The same 34 test IDs also fail on the pre-change baseline
  under identical isolation, so this release introduces no new source-test
  failures; this does not establish identical failure causes.
  `test/test_semantic_ep_to_kg_metadata.py` was excluded because the `kuzu`
  module is absent from the build environment, which also accounts for a
  majority of the 34 failures.
- The frozen release build passed its own role smoke checks for
  embedding-check, mcp-server, kg-watcher, overlay, and the dashboard sidecar.
- No disposable-profile, setup-installed runtime smoke was performed. Real
  provider connection, image/approval flows, and multi-DPI Windows visual
  behavior remain UNVERIFIED in the frozen release runtime.

### Upgrade

- Install `AMBER_1.5.20.825_x64-setup.exe` (214,837,625 bytes) over the
  existing version. Its SHA-256 is
  `A4138EFD209E06F9855AAFE3CB252657EE318A2D0300F77D81A96702EF78135C`.
- The frozen EXE and Inno installer report ProductVersion `1.5.20.825`; the
  frozen build manifest records source `5d129c9`.

## 2026-09-13 - v1.5.19: Bubble Bootstrap and Codex Recovery

### Highlights

- Bubble bootstrap correctly identifies Codex and no longer combines
  incompatible bootstrap instructions. Native bubble windows restore saved
  placement and sizing, use DPI-aware tail geometry, and close only a truly
  empty idle composer.
- AMBER ships the full Codex hook and connection-recovery source set without
  changing a user's hook-trust decision. Sage escalation is available through
  provider-owned definitions for Claude, Codex, and Copilot.

### Validation and caveats

- Curated public source is synchronized from Engram `d171c73` for release
  build `1.5.19.770`, including native-bubble smoke updates and focused
  automated tests for bootstrap, idle behavior, geometry, Codex hooks, and
  Sage definitions.
- The frozen and installer build passed. The isolated full-suite candidate
  result was 553 passed, 10 failed, 1 skipped, and 1 deselected. The same ten
  test IDs also failed against source 1.5.18 baseline `25a6d14` under the same
  isolation; this does not establish identical failure causes.
- No disposable-profile, setup-installed runtime smoke was performed. Real
  provider connection, image/approval flows, and multi-DPI Windows visual
  behavior remain UNVERIFIED in the frozen release runtime.

### Upgrade

- Install `AMBER_1.5.19.770_x64-setup.exe` (214,884,433 bytes) over the
  existing version. Its SHA-256 is
  `8BC187348A77126E1D1086B2F0BE3C3B86BF430B0E71DD025845F8FF74896FA4`.
- The frozen EXE and Inno installer report ProductVersion `1.5.19.770`; the
  frozen build manifest records source `d171c73`.

## 2026-09-12 - v1.5.18: Codex Recovery and Durable Archive

- Codex gained the complete local MCP connection-recovery and Engram-owned
  hook-trust skills; installation preserves existing user hooks and does not
  change trust approval automatically.
- Conversation source text is retained in append-only `archive.db` with
  project-scoped search and bounded neighboring-context retrieval.
- Built from Engram `538507b` as `1.5.18.762`; the native Bolttagu mapping,
  settings-footer product version, and current bubble-mode README media were
  also refreshed.

## 2026-09-12 - v1.5.17: User-Owned Runtime Upgrade Fix

### Fixed

- Upgrading AMBER no longer treats an existing user-owned external overlay
  runtime as permission to install or migrate external components.
- The preservation rule now lives in the component-include generator, so the
  packaging step cannot silently regenerate an unsafe installer path.

### Validation

- Built from Project_Engram `dev` commit `d6dfaf8` as `1.5.17.746` with a clean
  PyInstaller build and frozen runtime/role smoke checks.
- A real silent Windows upgrade completed configuration successfully without
  staging external payloads. The existing runtime marker state, `pyvenv.cfg`,
  and installed package metadata hashes remained unchanged.
- The launched host family ran from the installed frozen path and returned an
  `ok` response from `/health`.

### Upgrade

- Install `AMBER_1.5.17.746_x64-setup.exe` over the existing version.
- `v1.5.16` is superseded for systems that already have a legacy or user-owned
  external overlay runtime; use this release instead.

## 2026-09-12 - v1.5.16: Native Bubble Workspace

> Superseded by v1.5.17 for upgrades with a legacy or user-owned external
> overlay runtime. The v1.5.16 installer can finish file deployment but fail
> during configuration in that environment.

### Highlights

- Bubble mode now uses private native WebView tool windows that stay out of the
  taskbar while retaining the comic speech-bubble shape.
- The compact composer supports `Shift+Enter`, pasted PNG/JPEG images, a
  scrollable waiting queue, editing/canceling, and interrupt-then-send.
- Speech and thought bubbles size themselves to their content and configured
  font limits. Manual size and relative placement survive character movement.
- Claude and Codex keep separate resumable bubble sessions and title metadata.

### Validation

- Built from Project_Engram `dev` commit `b0b2be8` as `1.5.16.740` with a clean
  PyInstaller build and frozen runtime/role smoke checks.
- The packaged native shell passed real Windows window-style, dynamic sizing,
  relative drag-follow, OS resize, queue, and owned-child shutdown checks.
- Full provider-specific IME/image/approval/interrupt coverage and multi-DPI
  visual review remain environment-specific follow-up checks; this release
  does not claim those unverified scenarios are complete.

### Upgrade

- Run `AMBER_1.5.16.740_x64-setup.exe`. Existing Engram configuration, memory,
  mappings, and user-owned agent definitions are preserved by the installer.

## 2026-09-10 - v1.5.15: Native Bolttagu and Selectable Overlay Components

### Highlights

- Bolttagu is now a packaged native character: its atlas, animation timeline,
  mapping migration and settings editor are part of Engram rather than an
  external provider process. The editor previews the selected pose using the
  same packaged layers and frame timing as the runtime.
- The installer can select compatible external overlay components and their
  shared SDK independently, validates pinned artifacts, and preserves the
  active character choice and user-owned mappings.
- Session monitoring gains provider lifecycle recovery, title/project metadata,
  child activity, permission presentation, and stack-selection improvements.

### Fixed

- Fresh release builds now use an isolated PyInstaller work directory, avoiding
  Windows cleanup failures caused by stale files in a previous build tree.
- Agent-definition deployment is now ASCII-safe for Windows PowerShell 5.1, so
  non-ASCII comments cannot be misdecoded into a parser error during setup.

### Notes

- `Apply 준비` creates an owned, content-addressed mapping copy; use the main
  Settings window's save action to persist its path, then restart the overlay.
- This source release includes focused regression coverage. A clean-profile
  setup installation and reboot remain release verification steps, not claims
  made by this source curation.

## 2026-09-07 - v1.5.14: The Hotfix No Longer Freezes Managed Definitions

> Follow-up to v1.5.13. That release decided ownership from the provenance record alone, so
> definitions deployed before it existed were all classified as the user's and skipped —
> which meant they would never receive a future improvement.

### Fixed

- Ownership now has a second, safe signal: if the file on disk is byte-identical to the
  definition we ship, it is not the user's work — the record is simply missing. Those files
  are adopted and kept up to date. Anything whose content differs is still left alone,
  exactly as in v1.5.13.

### How to apply this hotfix

- **Installed from source with `INSTALL.ps1`** — this is the only path that was affected.
  `git pull`, then run `INSTALL.ps1` again. The deployer runs straight from the checkout,
  so there is nothing else to do.
- **Installed with the AMBER installer** — nothing to do. The deployer is invoked only from
  `modules/07_shims.ps1`, so an installed copy never took this path. The fix ships with the
  next installer release.
- **Files already overwritten are not recovered.** Before v1.5.13 no backup was taken —
  that was the defect. If you have ever installed from source and owned a `planner`,
  `coder`, or `servant` definition, check whether it is still yours.
- To deliberately reset the managed definitions to current, pass `-Force`. That backs each
  file up to `.engram-bak` before overwriting.

### Validation

- The adoption regression was run against the v1.5.13 script: it fails there and passes
  here, and it is the only one that changes state — the user-authored protections still
  hold in both.

### Files

- Source only, as in v1.5.13. Install with the `AMBER_1.5.12.661_x64-setup.exe` asset from
  v1.5.12.

## 2026-09-07 - v1.5.13: Managed Agent Definitions No Longer Overwrite Yours

> Hotfix. Deploying the managed `planner`/`coder`/`servant` subagent definitions
> could destroy an agent of the same name that the user had written themselves.

### Fixed

- The deployer copied with `-Force` unconditionally, so a file it had never written was
  overwritten with no backup and no warning. `planner`, `coder`, and `servant` are ordinary
  names; a user may well own one already.
- It now records the SHA-256 of what it wrote in `~/.engram/agent-definitions.json` and
  replaces a file only when the file on disk still matches that record. Anything else — a
  file the user authored, or one of ours they have since edited — is skipped, and the skip
  is printed rather than passed over in silence. One skipped file does not stop the rest.
- `-Force` still overwrites, but backs the file up to `.engram-bak` first. An irreversible
  action leaves a way back.

### Impact

- **Who was exposed:** installs and reinstalls run from source with `INSTALL.ps1`. The
  deployer was only ever invoked from `modules/07_shims.ps1`, so machines set up with the
  AMBER installer never took this path.
- Managed definitions still update normally on reinstall, because their recorded hash
  matches. Nothing about the provider-specific formats or destinations changed.

### Validation

- The three new regressions were checked against the pre-fix script: they fail there and
  pass after, so they count the cause rather than the symptom.
- Reproduced the original loss in an isolated profile first — a hand-written `coder.md`
  disappeared in a single deployment run.

### Files

- Source only. Install with the `AMBER_1.5.12.661_x64-setup.exe` asset from v1.5.12; this
  hotfix changes an installer-side script and carries no new binary.

## 2026-09-07 - v1.5.12: External Overlay Event API v2 and a Responsive Bubble Chat

> Patch release, folding in v1.5.9 through v1.5.12. Engram now hosts an authenticated
> loopback Event API that independently started overlay renderers connect to, and the
> bubble chat no longer stalls or hides behind the wrong window when one is in use.

### Highlights

- **External overlay Event API v2.** Engram hosts a token-authenticated JSONL API on
  `127.0.0.1` and never launches or terminates a renderer process. Renderers read
  `~/.engram/overlay-event-api-v2.json`, register, and reconnect with bounded backoff. A
  single connection may advertise several logical renderers as a catalog. The published
  policy is metadata-only: no prompts, thinking, tool I/O, paths, or memory contents.
- **The bubble chat stays responsive under an external renderer.** Persisting renderer
  geometry no longer performs a synchronous `fsync` on the Tk main thread, and publishing
  events no longer performs a blocking `sendall` there. A one-second drag reporting 20
  geometry updates went from roughly 980 ms of frozen UI and 20 disk writes to 1.209 ms
  and a single write.
- **Bubble z-order follows real input.** The answer bubble stays in front while the reply
  is written and afterwards, wherever the user happens to be working, and steps behind the
  window the user actually clicks. The input bar follows the same rule; under a replace
  renderer the host never wins the OS foreground, so its previous focus-scoped rule could
  never fire and the input bar opened underneath other windows.
- **Declarative bundled sprite timelines.** First-cell hold substitution, loop and one-shot
  completion, layered frames, deterministic ranged holds, and bucket rotation.
- **Independent speech-tail direction.** The speech bubble's tail tip can be dragged apart
  from the body; the normalized direction persists with existing bubble position state.

### Fixed

- Restarting the overlay returns to the presentation the user was in, without the renderer
  playing an exit animation and immediately reappearing. The click is answered in about
  176 ms instead of leaving a dead window painted for roughly ten seconds.
- `Bash` was classified as `other` in `tool_category`; `PowerShell` matched `shell` while
  `bash` contains none of the generic verbs. It is now `execute`.
- A renderer's first geometry report no longer overwrites the persisted overlay position,
  and launcher collapse/expand keeps its position independently.
- The agent pretool policy classifies `git add` after resolving worktree and cwd, allows
  bounded safe `git fetch` refspecs, and stays fail-closed on ambiguous or compound forms.
- Console windows no longer flash when guards and policy hooks invoke `git` from
  console-less GUI processes.

### Impact

- Existing installations keep working unchanged; the Event API is inert until a renderer
  connects and an external renderer is selected in Settings.
- Engram stores only a renderer's logical ID and mode. It does not read or record renderer
  executables, arguments, working directories, manifests, or asset paths.
- Legacy `command`-based external overlay configuration is diagnosed but never executed,
  and the bundled renderer remains the fallback.
- Subagent definitions moved from `config/skills/` to `config/agents/<provider>/`, deployed
  by `installer/deploy_agent_definitions.ps1`.

### Validation

- AMBER release source: 755 tests passed. The remaining failures are outside this change
  and reproduce on the unchanged baseline — most require the optional `kuzu` package, some
  assert manual prose, two read the developer's own `overlay.user.yaml` (they pass under an
  isolated profile), and one is a pre-existing tunnel mock.
- The external renderer path was exercised against a live host with a real replace
  renderer: input-to-reaction round trip p50 10.8 ms / p95 15.4 ms, and 1,049 broadcasts
  pushed at a peer that had stopped reading left that round trip unchanged with no loss.
- Z-order was confirmed on screen, not only by assertion: the answer bubble sits above the
  active window while answering, is occluded by an application the user clicks, and returns
  to the front when the character is clicked again.

### Files

- `AMBER_1.5.12.661_x64-setup.exe` (199,920,978 bytes),
  SHA-256 `6f40260fb31de9c21281808157b43f7614f0205405f98f7b5b0693994592e50d`.
- The optional FP32 ModelPack is unchanged since v1.5.8: `core/install/model_manifest.py`
  and `resource/embedding-model/` are byte-identical, so
  `AMBER_1.5.8.552_FP32_ModelPack.zip` from that release imports into v1.5.12 as-is. It is
  not duplicated here.
- Built with `installer/build-installer.ps1 -FreshBuild -Release`, which this release
  changes to invalidate PyInstaller's analysis/PYZ cache rather than reuse the workpath.

## 2026-09-01 - v1.5.8: Smaller Installer, Exact FP32 Semantics

> Patch release. The main AMBER installer no longer carries the 470 MB FP32
> embedding payload. It keeps the exact pinned model contract and hydrates a
> SHA-verified per-user cache on first semantic use.

### Highlights

- **The main installer is 52.4% smaller.** The release setup is 199,836,679
  bytes, down from 419,607,786 bytes in v1.5.7.
- **FP32 graph semantics are unchanged.** AMBER still uses the exact
  `intfloat/multilingual-e5-small` revision and normalized 384-dimensional
  vectors; the baseline matrix and all row hashes match byte-for-byte.
- **First-use hydration is pinned and atomic.** Only files listed by the
  canonical manifest are fetched at its exact revision. Every SHA-256 is
  checked before an immutable cache snapshot is published.
- **Stale vectors cannot mix with the current model.** Semantic vectors and
  relationships now carry `model_id@sha256:<manifest-sha>` provenance.
- **An optional offline FP32 model pack is published separately.** Import it
  before first semantic use when the target PC has no network access:

  ```powershell
  $exe = Join-Path $env:LOCALAPPDATA "Programs\EngramOverlay\dist\engram-overlay\engram-overlay.exe"
  & $exe --role model-cache --import-pack ".\AMBER_1.5.8.552_FP32_ModelPack.zip"
  ```

  If AMBER was installed to a custom directory, use that installation's
  `dist\engram-overlay\engram-overlay.exe` instead.

### Validation

- Development source: `f2de97a`.
- Release version: `1.5.8.552` (`SEMVER4_BUILD=552`).
- Payload-split and semantic regression tests: 57 passed.
- Fresh frozen runtime contract, pinned hydration, role smoke, dashboard smoke,
  and Inno Setup 6.7.3 release compile passed.
- Offline model-pack import and embedding check passed with `HF_HUB_OFFLINE=1`.
- Frozen bundle contains only the 1,094-byte canonical model manifest and no
  `model.safetensors`.
- Installer: `AMBER_1.5.8.552_x64-setup.exe` (199,836,679 bytes).
- Installer SHA-256:
  `C5C81F6BB4D9D2E0133AC32221BFD7C29E3A9CC30763129D271F74679B70F8BC`.
- Offline model pack: `AMBER_1.5.8.552_FP32_ModelPack.zip` (283,945,681 bytes).
- Model-pack SHA-256:
  `C935EA8C411F71D23F394869B3F1E9FDDD7DB61EE5F70FACB62ABFD56E875D61`.
- Canonical manifest SHA-256:
  `EFA275F9C837F8EF48E69D1D80A29A150D964254A688C615904633E10E2880C7`.

### Upgrade Notes

- Existing settings, databases, and Wiki content remain outside the installed
  application directory and are preserved by the same stable AppId.
- A legacy bundled payload can be adopted into the verified user cache; the
  literal v1.2 GUI in-place upgrade remains a post-release field verification.

## 2026-08-31 - v1.5.7: AMBER Branding and Reliable Legacy Upgrades

> Patch release. The Windows package is now presented as **AMBER (ENGRAM)** while
> retaining the existing executable, command, installation identity, settings, and
> in-place upgrade compatibility.

### Highlights

- **The installer and shortcuts now use the AMBER product name.** Windows Setup,
  Apps & Features, Start Menu, auto-start links, and release assets show
  `AMBER (ENGRAM)` / `AMBER_1.5.7.548_x64-setup.exe`.
- **Existing command and installation contracts remain compatible.**
  `engram-overlay.exe`, the `engram-overlay` command, AppId, dist paths, and config
  keys are unchanged. Legacy shortcut names are detected and cleaned up safely.
- **Older installations receive missing Wiki guides and manuals.** Installer
  bootstrap runs before later configuration steps and installs every managed manual
  declared by the packaged manifest without overwriting user-authored Wiki files.
- **The Streamlit dashboard follows the selected DB directory.** All dashboard data
  access uses the configured runtime DB root, including a custom Wiki directory, and
  cache entries are isolated by DB path.
- **Active provider support is aligned with Antigravity.** Installer, Settings, hooks,
  MCP configuration, and documentation use Antigravity (`agy`) while preserving the
  legacy Gemini migration alias.

### Validation

- Development source: `63d9eb01544226340211cdcfd22d287b4dc32d06`.
- Release version: `1.5.7.548` (`SEMVER4_BUILD=548`).
- Release-relevant installer/bootstrap/dashboard/build tests: 38 passed.
- Fresh frozen runtime contract, embedding validation, role smoke, dashboard smoke,
  and Inno Setup 6.7.3 release compile passed.
- Custom DB frozen smoke: invalid path failed, isolated bootstrap passed, dashboard
  AppTest passed, HTTP health became ready, and all 12 managed manual pages existed.
- Installer: `AMBER_1.5.7.548_x64-setup.exe` (419,607,786 bytes).
- SHA-256: `7D09488A29CD7943D922E14900A59E122A89B78E4AD8AE85ABDADC62EAA1B065`.

### Upgrade Notes

- Existing `Engram Overlay` installations are upgraded in place because the Inno
  AppId and internal executable paths are unchanged.
- The old `Engram Overlay.lnk` and `engram-overlay.lnk` names are migrated to
  `AMBER (ENGRAM).lnk`.
- A disposable Windows VM was not available for a literal v1.2-to-v1.5.7 GUI upgrade
  run. The frozen bootstrap/dashboard path and focused preservation tests passed;
  the full historical Inno upgrade remains a post-release field verification item.

## 2026-08-20 - v1.5.5: Safe Session Checkpoints and Project Daily Snapshots

> Patch release. Engram now separates non-terminal memory checkpoints from irreversible session
> closure, rejects writes to ended sessions, and keeps external Obsidian Daily notes organized as
> one current snapshot per project and day.

### Highlights

- **`engram_summarize_session` checkpoints without closing the session.** Working memory, LTM
  promotion, KG/Wiki progress, and Daily notes update behind a durable message watermark while the
  active session remains open.
- **`engram_close_session` is now a terminal boundary.** It performs the final checkpoint, records
  `ended_at`, invalidates cached fingerprint/context bindings, and returns `no_open_session` when
  there is nothing open to close.
- **Ended sessions are write-protected.** Scope resolution accepts open sessions only; stale
  implicit fingerprints create a linked continuation session, while explicit ended IDs fail.
- **Daily-note ownership is durable.** Trusted root sessions and bubble sessions carry stored
  journal provenance, preventing subagents or spoofed origins from writing root-session journals.
- **External Daily notes are project snapshots.** Each project has one replaceable snapshot per
  day, keyed by KG project identity when available. Managed Wiki Daily checkpoints remain an
  append-only ledger.
- **Provider policy guidance covers supported CLI providers.** Codex, Claude Code, Copilot, and
  Goose receive the same session-lifecycle and policy-preflight expectations.

### Fixed

- Closed STM sessions can no longer accumulate new messages through stale cached bindings.
- Legacy external Daily content, CRLF line endings, and trailing whitespace remain byte-preserved
  outside Engram's managed snapshot block.
- The memory-initiative cooldown test now pins monotonic time, so validation is deterministic even
  immediately after a Windows reboot.

### Validation

- AMBER release source: 480 tests passed in an isolated Windows profile.
- Prebuilt frozen artifact: runtime contract, embedding validation, role smoke tests, dashboard
  smoke, and live overlay/MCP/KG health passed before AMBER packaging.
- Installer: `EngramOverlay_1.5.5_x64-setup.exe` (419,609,396 bytes).
- SHA-256: `CE1A12D69BE2728F90CF5AA85C2718E24954356E61CF60BF71E719289C07D106`.

### Upgrade Notes

- Existing databases, Wiki content, and Daily notes are preserved. Historical messages previously
  stranded after a session close are not moved automatically.
- The installer upgrades the existing Engram Overlay installation in place.
- After a fresh OS boot, the existing memory-initiative source may wait for its configured cooldown
  before its first proactive nudge; ordinary chat, MCP, summarization, and session closure are not
  affected.

## 2026-08-18 - v1.5.4: Custom Overlay Event API

> Patch release. Engram can now publish its overlay events to a separately implemented custom
> overlay process while keeping the bundled overlay as the safe default and fallback.

### Highlights

- **Custom overlays receive a versioned local JSONL event stream.** The API exposes metadata-only
  Engram events without forwarding prompt or response content.
- **Observer and replace modes are supported.** Replace mode hides the bundled character only
  after a successful handshake and restores it automatically if the custom process fails.
- **Window interaction remains integrated.** Custom overlays can report geometry, pointer actions,
  and heartbeat messages while Engram retains drag, left-click, and context-menu behavior.
- **The manual starts with the integration contract.** The required child-to-Engram messages,
  exact event envelope, event mapping, and a copy-paste Python example are visible up front.
- **Settings now uses contextual help.** A compact `?` beside "커스텀 오버레이 적용 방법"
  opens the API manual, and the unrelated Persona shortcut was removed from the CLI provider tab.

### Fixed

- The first initiative nudge no longer waits for the minimum-gap timer when no previous nudge has
  been recorded.
- The Persona shortcut banner is now shown only on the Persona tab.

### Validation

- Full Python suite: 425 tests passed on both the feature branch and integrated Engram `dev`.
- AMBER release source: 425 tests passed.
- Fresh frozen build: source and frozen runtime contracts, embedding validation, role smoke tests,
  dashboard smoke, and installer packaging passed.
- Installer: `EngramOverlay_1.5.4_x64-setup.exe` (419,492,195 bytes).
- SHA-256: `2EBAD580DFCB0ABF9210C0232E6C78C580CFA0097E3C8C9F60E2A0A38C51DE01`.

### Upgrade Notes

- Existing installations continue using the bundled overlay unless a custom renderer command is
  explicitly configured.
- Use the Settings overlay-tab help link for the complete v1 protocol and integration example.
- A failed or incompatible custom renderer falls back to the bundled overlay automatically.

## 2026-08-18 - v1.5.3: Reliable Character Source Selection

> Patch release. New or untouched installations use the Engram sprite grid by default. Existing
> users who selected a custom image or animation directory keep that last choice during upgrade.

### Highlights

- **Character source mode is now authoritative.** Switching to sprite grid no longer leaves a
  stale single-image or animation path in control of the rendered character.
- **Legacy custom character choices survive upgrades.** Pre-1.5 user configuration that contains
  a custom PNG or frame directory but no `source_mode` is migrated to `static` or `sequence`.
  An explicit modern `source_mode` is never overwritten.
- **Single images stay geometrically stable by default.** Idle and click VFX remain available,
  while the old squash/stretch and vertical motion can be restored with the legacy-motion option.
- **Bundled character assets now have one canonical layout:** `static`, `sequences`, `sets`, and
  `reactions`. Narrow compatibility aliases keep historical bundled paths working safely.

### Validation

- Full Python suite: 377 tests passed.
- Isolated Windows Tk runtime: stale static/sequence paths switched correctly to sprite grid;
  custom static geometry and VFX, legacy motion opt-in, and sequence animation all passed.
- Fresh frozen build: embedding check, overlay smoke check, dashboard render, and HTTP health passed.
- Installer: `EngramOverlay_1.5.3_x64-setup.exe` (419,464,551 bytes).
- SHA-256: `1A1A9F5158AD5B8C026002EA24348286AC88A19DB14FEB625AD968A800414B57`.

### Upgrade Notes

- Keep the existing `overlay.user.yaml` to preserve the last custom character image or directory.
- Users who never customized the legacy `engram` character receive the new sprite-grid default.
- The installer does not replace explicit `static`, `sequence`, or `sprite_grid` selections.

## 2026-08-17 - v1.5.2: Built-in Manual and Faster Reproducible Installer Builds

> Patch release. Install with the attached setup executable. Existing DB, Wiki, workspace, and
> user-authored Wiki files remain untouched unless the installer is explicitly pointed elsewhere.

### Highlights

- **An 11-page Korean manual is available inside the dashboard and Obsidian Wiki.** It includes
  search, Wiki-link navigation, tables of contents, operating scenarios, diagrams with text
  alternatives, and symptom-based troubleshooting.
- **Installer-managed manual files update safely.** Engram replaces only versioned manual files;
  ordinary Wiki templates and user-authored notes are preserved.
- **Repeat release builds are dramatically faster.** Validated frozen bundles and final setup
  artifacts are reused by input signature. An identical `-Release` build completed in 6.2 seconds
  during release validation; `-FreshBuild -Release` remains available for full regeneration.

### Fixed

- Embedding-model hydration now copies exact files from a pinned Hugging Face revision and verifies
  their SHA-256 hashes, avoiding environment-dependent `SentenceTransformer.save()` output.
- Windows PowerShell no longer treats PyInstaller's normal stderr progress as a build failure.
- Long Inno Setup input paths are mapped automatically, large frozen bundles are published by an
  atomic directory move, and duplicate release-role smoke checks are skipped safely.
- Direct `engram_get_context` calls now bootstrap repository policy, so managed Git guidance is not
  omitted outside the one-time context path.
- Installer upgrades wait for user-config and Wiki-bootstrap helper roles and stop frozen Engram
  processes before replacing files.
- Provider/model selections made in Settings are synchronized consistently with the active CLI.
- The external checkpoint field is labeled **Obsidian Daily Note directory** to make its purpose
  explicit.

### Validation

- Full Python suite: 358 tests passed.
- Installer: `EngramOverlay_1.5.2_x64-setup.exe` (419,539,153 bytes).
- SHA-256: `D0D755AD92CE6BB130B04B39FA1994712001482871E33C1D347078E4E7BF2365`.

### Upgrade Notes

- Exit the running overlay before installing; the installer also stops remaining frozen roles.
- Keep the prefilled DB/Wiki and workspace paths to reuse the current environment.
- Selecting a new DB/Wiki directory initializes a fresh store and managed templates there. It does
  not migrate, modify, or delete the previous store.
- Start a new terminal or CLI session after installation so updated hooks, skills, and manual
  content are discovered.

## 2026-08-17 - v1.5.0: Character Reactions, Installer Reconfiguration, and Agent Policy

> Minor release. This public AMBER release also includes the previously unreleased v1.4 line.
> Install with the attached setup executable; existing DB and Wiki data remain untouched unless
> the installer is explicitly pointed at a different DB/Wiki directory.

### Highlights

- **The desktop character now has state-based sprites and reactions.** Bundled character and
  reaction packs provide idle/click effects, while Settings can select a character source, edit
  sprite states, and hot-reload valid changes without restarting the overlay. Placement, scale,
  and sprite fit remain stable across monitor changes.
- **Reinstalling now respects the paths shown in the wizard.** Existing `db.root_dir` and
  `workdir` values are loaded into the installer, and the user's final selections are merged back
  into `user.config.yaml`. Choosing a new DB/Wiki directory initializes a fresh v1.5 store there;
  the old DB and Wiki are not moved or modified.
- **Codex is a first-class CLI provider.** Provider selection, launch shims, and MCP registration
  are available alongside Copilot, Gemini, Claude Code, and Ollama.
- **Directive guidance can be enforced consistently across agents.** Managed Claude/Codex hooks
  and a repo-local pre-commit advisor evaluate structured policy, preserve existing custom hooks,
  and fail open when the policy backend is unavailable. Repository merge policy favors explicit
  non-fast-forward integration.
- **Agent orchestration has explicit planning and acceptance gates.** The bundled workflow can
  split complex work into planner, coder, and servant roles while keeping final acceptance with
  the root session.

### Fixed

- Frozen builds explicitly bundle and initialize Tcl/Tk so Settings and overlay windows start on
  clean machines.
- Build publication releases dashboard-side file locks before replacing an overlay artifact, and
  frozen smoke tests use an isolated database instead of the user's live store.
- Legacy policy switches no longer override a user's explicit OFF selection, and partial hook
  synchronization failures are visible in Settings.
- External Obsidian Daily Note output is opt-in and no longer defaults to a machine-specific path.
- KG vault synchronization is scoped by vault path so one vault cannot prune or relink another.

### Upgrade Notes

- Exit the running overlay before installing.
- To keep using the current DB/Wiki and workspace, leave the prefilled installer paths unchanged.
- Selecting a different DB/Wiki directory starts a fresh store with the v1.5 templates. It does
  not migrate or delete the previous directory.
- Start a new terminal or CLI session after installation so updated hooks, skills, and environment
  settings are discovered. Codex may ask you to approve newly installed user hooks via `/hooks`.

## 2026-08-14 - v1.3.0: Reliable Installer Builds, Dashboard Sidecar, and E5 Memory Migration

> Minor release. Install with the attached setup executable; portable v1.2.1 hotfix replacement is
> not sufficient because the frozen bundle, dashboard sidecar, installer workflow, and embedding
> model metadata have changed.

### Highlights

- **Installer builds are now reproducible and fail-safe.** A shared build engine creates artifacts
  in a temporary directory, validates a build manifest and frozen roles, and replaces the release
  bundle only after every smoke check succeeds. Installer-only packaging can safely reuse a
  validated bundle without rebuilding thousands of files.
- **The dashboard is included as a dedicated frozen sidecar.** `engram-dashboard.exe` no longer
  depends on an external Python process. Settings can control automatic dashboard startup and open
  the dashboard directly.
- **Semantic memory now uses multilingual E5 embeddings.** Queries and stored passages use their
  required role prefixes, model identity is stamped on vectors, and stale legacy vectors are
  excluded until the next KG synchronization re-embeds them from SQLite source data.
- **Long-running sessions create automatic memory checkpoints.** Eligible idle sessions update
  working memory and connect activity, daily notes, and project progress without requiring the
  session to close.
- **Agent workflows are installed consistently.** Task, Wiki, reflection, and session-close skills
  are deployed for supported Copilot and Claude Code environments, with protected-branch and
  worktree guidance included.

### Fixed

- Frozen dashboard and backend roles now have valid output streams even in windowed executables,
  and smoke failures are written to a temporary diagnostic log instead of disappearing.
- Source installation no longer checks or downloads Ollama models unless an Ollama provider was
  selected.
- Conditional directives no longer disappear at session start because the initial query is empty;
  essential workflow dispatch remains available independently of the normal directive limit.
- Frozen installers include the Copilot `/engram` and new-session skills that were previously
  omitted.

### Upgrade Notes

- Exit the running overlay before installing.
- Existing memory records remain in SQLite. The first KG synchronization after upgrade may take
  longer while legacy semantic vectors are recreated with the E5 model.
- Start a new terminal or CLI session after installation so updated skills and environment settings
  are discovered.

## 2026-08-13 - v1.2.1 Portable EXE Hotfix 2

> Executable-only hotfix for an existing **v1.2.1** installation. Hotfix 2 includes Hotfix 1.

### Fixed

- Bubble mode now always injects the Engram bootstrap directive, independent of the optional
  `session.auto_inject` setting. The first response loads identity, tutorial, and memory context
  through `engram_get_context_once`, matching the TUI launcher behavior.

### Apply the Hotfix

1. Exit Engram Overlay from its context menu.
2. Open `%LOCALAPPDATA%\Programs\EngramOverlay\dist\engram-overlay`.
3. Back up the existing `engram-overlay.exe`.
4. Replace it with `EngramOverlay_1.2.1_hotfix2.exe`.
5. Rename the replacement to `engram-overlay.exe`, then start it.

Do not replace the `_internal` directory. This executable is compatible with the v1.2.1 installer
bundle only.

## 2026-08-13 - v1.2.1 Portable EXE Hotfix 1

> This is an executable-only hotfix for an existing **v1.2.1** installation. It also contains
> the input/echo bubble speaker-direction adjustment built from development commit `c1181c5`.

### Fixed

- Settings opened from the overlay context menu no longer require
  `~/.engram/engram-overlay.cmd` when saving autostart settings. Frozen installations use the
  currently running `engram-overlay.exe`, and an installer-created startup shortcut is preserved.
- Input and echo bubble tails point toward the bottom-center of their monitor, visually separating
  user speech from character responses.

### Apply the Hotfix

1. Exit Engram Overlay from its context menu.
2. Open `%LOCALAPPDATA%\Programs\EngramOverlay\dist\engram-overlay`.
3. Back up the existing `engram-overlay.exe`.
4. Replace it with the downloaded `EngramOverlay_1.2.1_hotfix1.exe`.
5. Rename the replacement to `engram-overlay.exe`, then start it.

Do not replace the `_internal` directory. This executable is compatible with the v1.2.1 installer
bundle only.

## 2026-08-13 - v1.2.1: Frozen MCP Cold-Start Fix

> Patch release on the **1.2 line**. Use this installer instead of v1.2.0.

### Fixed

- The first frozen MCP startup can take more than a minute while Windows scans newly installed
  modules. The overlay previously used fallback health settings and repeatedly terminated the
  healthy process before initialization completed.
- MCP supervision settings now live in the configuration file actually read by the overlay, with
  a 180-second startup grace period and a 120-second readiness timeout.
- Runtime configuration is installed beside the executable, allowing packaging-only fixes without
  rebuilding the full frozen Python bundle.

## 2026-08-13 - v1.2.0: Graph-Aware Memory Retrieval and Reliable Sync

> Minor release built from development commit `0ef76be`. This release receives its own GitHub
> Release and installer.

### Highlights

- **Memory retrieval can now explain its graph path.** Episode results traverse `EP_TO_KG` and
  `KG_EDGE` up to two hops, combine retrieval relevance with link confidence and hop decay, and
  inject the strongest bounded paths as `<ctx:graph_evidence>`.
- **Episode/KG synchronization is recoverable and observable.** Persistent atomic sync status,
  drift measurement, checkpoint repair, watchdog cancellation, and an administrator reconcile
  command make interrupted or inconsistent synchronization diagnosable without silently creating
  missing records.
- **Link quality is stricter.** Project scope, node type, stop words, Korean suffix normalization,
  minimum evidence, and per-Episode limits reduce broad or cross-project false links.
- **Raw Copilot CLI sessions load Engram automatically.** Installation now registers
  `COPILOT_CUSTOM_INSTRUCTIONS_DIRS`, deploys the Copilot protocol in both installer modes, and
  preserves bootstrap injection when interactive options such as `--yolo` or `--model` are used.

### Added

- Graph-aware retrieval API with provenance metadata and best-path scoring.
- Graph evidence context injection with configurable path and summary budgets.
- Direct, paraphrase, negative-control, and temporary-Kuzu E2E evaluation cases.
- `scripts/kg/evaluate_graph_retrieval.py` for operational retrieval evaluation.
- SQLite-to-Kuzu Episode integrity reconcile tooling.
- Dashboard and health reporting for synchronization status and drift.

### Fixed

- Cross-event-loop locking that could deadlock MCP and background synchronization.
- Checkpoint advancement after failed upserts and stale `scheduled`/`running` recovery.
- Concurrent `close_session` synchronization races and inappropriate cooldown after failures.
- Loss of source session IDs on generated memory Episodes.
- Weak single-keyword and unrelated-project memory matches.
- Destructive replacement of valid `EP_TO_KG` links when candidate calculation fails.

## 2026-08-11 - v1.1.2: Bubble Mode by Default

> Patch release on the **1.1 line**. The installer is attached to the existing `Ver 1.1`
> release; use the newest asset.

### Changed

- **New installations now start in bubble mode.** `overlay.chat_mode` defaults to `bubble`
  when there is no user override.
- **Explicit TUI selections remain stable.** Choosing TUI in Settings writes `tui` to
  `overlay.user.yaml`, so the new default does not override that choice.

## 2026-08-07 - v1.1.1: Bubble Scrollbar, and a Bug That Wasn't Ours

> Patch release on the **1.1 line** — no separate GitHub Release. The installer is attached to
> the existing `Ver 1.1` release; grab the newest one from its **Assets**.

### Fixed

- **A response bubble taller than its maximum showed no scrollbar.** The content was clipped and
  there was no way to reach the rest. Both scroll mechanisms were switched off while the height
  was still being cut: the `needs_scroll` condition carried a `not used_html` guard, so the HTML
  path never built the canvas scrollbar, and `HtmlFrame` was constructed with
  `vertical_scrollbar=False`, disabling tkinterweb's own.

  The tk.Text fallback has no such guard — so this **only looked correct on machines where
  tkinterweb failed to load**. The working path was the backup path; both had the same bug.

  Now created with `vertical_scrollbar="auto"`, plus an explicit re-evaluation once `place()`
  fixes the final height. tkinterweb's `AutoScrollbar` only re-checks visibility when tkhtml
  fires `yscrollcommand`, and that callback does not fire when the height *shrinks* — `after_idle`
  also runs before tkhtml reflows, both confirmed by measurement, hence one short additional delay.

### Added

- **Thought-bubble detail option** (`bubble.thought_detail` = `full` | `brief`, exposed in
  Settings → 말풍선). Default `full`, preserving existing behavior.

  This started as "the thought bubble looks like an old version on this machine", and the
  investigation ended somewhere else: **it is not our bug.** Current Claude Code CLI (2.1.223)
  emits `thinking_delta` events with the `thinking` text blanked, sending only `estimated_tokens`
  — measured directly (4 `thinking_delta` events, 0 characters of text, `estimated_tokens: 100`).
  That number is what becomes "생각을 정리하는 중…". The overlay cannot reconstruct text it never
  receives, so `full` cannot bring it back.

  The split came from versions, not packaging per se: this machine runs the native standalone
  binary, which updates itself, while an npm install waits for the user. One side simply got the
  new behavior first — it was **ahead, not behind**.

  So the option is useful in the opposite direction: `brief` pins the bubble to a short status
  line even where the CLI does supply reasoning text, making machines look alike. Abbreviation
  happens at render time (the original is kept), so saving takes effect immediately without a
  restart.

## 2026-08-06 - v1.1.0: Remote Access, and the Embedding Call That Froze the Server

> Folds in v1.0.0 (authenticated remote listener, SSH reverse tunnel access), which was built
> but never separately released on this distribution repo.
>
> From this release on, **only major/minor bumps get their own release**. Patches (1.1.x) are
> published as additional installers attached to this same release — check **Assets** for the
> newest one.

### Highlights

- **engram is reachable from a remote machine.** Memory and the wiki still live in exactly one
  place — your local machine — and a remote session shares that one over an SSH reverse tunnel.
  The security model used to be entirely "bound to loopback = authenticated", which holds only
  because reaching `127.0.0.1:17385` already implies local execution rights. A tunnel breaks that
  equation: the machine on the far end has no local rights but does reach the port. **Reachable ≠
  authorized.** So the listener was split in two — port 17385 stays as it was (local, no auth),
  and 17386 requires a bearer token, enforces a per-principal tool deny-list, pins a scope, serves
  only MCP paths, and writes an audit line per call.

- **Embedding-backed calls no longer freeze the whole server.** The symptom was not "sometimes
  slow" — it was "these specific calls die every time", after hanging 120 seconds and dropping the
  transport. Two causes stacked. FastMCP invokes synchronous (`def`) tool functions directly on the
  event loop rather than handing them to a thread pool, and nearly every semantic tool —
  `kg_semantic_search`, `kg_add_note`, `kg_update_node`, and `engram_get_context`, which almost
  every session calls at startup — was declared `def`. **One slow call stalled the entire server**,
  including any other client attached at that moment. Underneath that, `SemanticGraph` shared a
  single `kuzu.Connection`; KuzuDB itself uses `AsyncConnection` with a connection *pool* when it
  needs concurrency, so sharing one connection was never a supported pattern.

- **The wiki is editable beyond three fixed slots.** `kg_update_node` only ever rewrote
  summary / Progress / open_intents. Anything else in the body — a stale URL in a header, an
  architecture description — had no path, and a remote session cannot touch vault files directly
  (WAL SQLite and embedded KuzuDB mean the *server* is shared, never the files). `kg_patch_section`
  replaces body content by heading.

### What Changed

- `SemanticGraph` moved to `kuzu.AsyncConnection` and the whole call path became async.
  `threading.RLock` → `asyncio.Lock` loses reentrancy, so every place that took the lock while
  already holding it was split into a `_locked` internal method.
- The real culprit was likely the embedding, not KuzuDB. `compute_embedding` / `_get_encoder`
  never touch KuzuDB — `SentenceTransformer` loading and `encode()` block the loop synchronously,
  and there is a quiet fallback path that downloads from the Hub when the local load fails. Both
  moved to `asyncio.to_thread`. Without this the `AsyncConnection` migration would have been
  correct on paper and still hung in practice.
- Read paths (`semantic_search` and friends) previously took no lock at all. Nothing had broken
  yet only because FastMCP happened to serialize every call onto one thread — the moment real
  parallelism arrived, mismatched cache indices could have returned quietly wrong search results.
  Reads are now covered by the same lock. Nine concurrency tests were added.
- `kg_add_note(subdir=...)` — a slash in `title` was stripped during slugification, so notes
  landed flat in `projects/` (lint caught it as a rule violation). The workaround,
  `note_type="projects/my-project"`, wrote that string into the DB `type`, which then failed the
  `NODE_TYPES` check on the next `kg_sync` and was demoted to `concept`. Location and type were
  sharing one parameter; they are now separate. Path traversal is guarded.
- Persona no longer stops at a project boundary. The directive read "always respond in the
  **engram persona** (Mnema)…", and in a project with its own CLAUDE.md the model read that as an
  identity belonging to the engram project and **explicitly declined to adopt it** — not a
  violation, a faithful reading of what was written. Naming a project inside an identity rule
  turns into a scope qualifier. Rewritten, and added to the install seed (`directives.json`), where
  it had been missing entirely.
- Removing a tunnel from the list no longer resurrects it — `stop()` left a `STATE_DOWN` entry in
  the dictionary, which the periodic refresh mistook for a live orphan and re-added.
- Character sprite can be mirrored horizontally, from Settings or the right-click menu (the menu
  toggle redraws immediately).

### Impact

- Working from a remote machine keeps one continuous memory instead of forking a second store.
  Share the server, never the files.
- The calls that used to hang — semantic search, note creation, section edits, and session
  bootstrap — return promptly, and one slow call can no longer take the server down with it.
- Existing installs upgrade in place via the new `setup.exe` (config/DB preserved).

### Notes

- Remote access is deliberately server-only. Do **not** share `D:/intel_engram` over SMB or sshfs —
  `engram.db` is in WAL mode and the semantic graph is embedded KuzuDB; both corrupt on a network
  filesystem. See `docs/remote-access.md`.
- kg_watcher still has a cross-process fallback that opens KuzuDB directly when the MCP server is
  unreachable. `AsyncConnection` pools connections within one process and does nothing for that
  case — a pre-existing risk, unchanged by this release.

## 2026-07-30 - v0.2.2: Initiative Feedback Loop, Reply Affordance, and a Rename

### Highlights

- **Initiative now closes the loop.** In v0.2.1 the character could speak on its own, but what
  happened next went nowhere — engagement was never observed, so no knowledge or preference could
  accumulate. Outcomes are now classified and recorded: `engaged` / `acknowledged_no_reply`
  (opened but never answered) / `ignored` (faded, or an unrelated new turn) / `late_engaged`.
  Each resolution writes to `activity_log`, auto-resolves the originating curiosity, and feeds
  the ignore-backoff.
- **Reply affordance** — an SNS-style REPLY arrow badge sits on the bubble's bottom corner
  (opposite the tail). Pressing it opens an **empty** input; nothing is ever sent automatically.
  The remark itself is prepended to the session prompt, so a two-word answer still carries context.
- **Answer whenever you like.** The 25-second dwell is only the window for *observing* an
  outcome, not for replying. Click the character at any time to see what it last said — if that
  was an autonomous remark, the reply path is still there. If it was an ordinary response, you
  just start a new conversation.
- **The continuum is now named Mnema** (formerly Arona) — Greek μνῆμα, "memory" and also "that
  which remains", the same idea as *engram* in another language.

### What Changed

- `Nudge` carries `topic` / `ref_id`, and the engine keeps the rendered remark in `_active_nudge`
  until its outcome is fixed — this is the single lock that guarantees one outcome per remark.
- Backoff accounting split from spacing: the gap and per-source cooldown are still paid upfront
  (so a second remark cannot fire while phrasing runs), but a remark that never reaches the screen
  is now refunded instead of being counted as ignored.
- `activity_log.detail` has a parse contract — everything before the first `" | "` is
  machine-readable (`source` / `outcome` / `latency`, no spaces in values), everything after is
  free text. `latency` is recorded because it cannot be reconstructed later: a remark dismissed in
  three seconds and one that sat through a 25-second fade are opposite signals.
- Diagnostic logging — the engine now reports *why* it stayed silent, once per state change
  (`enabled` / phrasing in flight / quiet hours / screen busy / not idle enough / gap not met).
- Fixes: every user message used to reset the ignore-backoff, so it never actually accumulated;
  fade completion was never reported to the engine, so "ignored" was never observed; STM promotion
  on session close raised a `TypeError` on a stale `session_id` argument and failed silently.

### Impact

- Autonomous remarks stop being one-off events. The ledger (`activity_log`) now accumulates
  per-source and per-hour engagement, which a later pass can feed into the reflection pipeline.
- Replying no longer puts words in your mouth — the input opens empty, and nothing leaves until
  you press Enter.
- Existing installs upgrade in place via the new `setup.exe` (config/DB preserved). The rename
  applies to new identity output only; past conversation records keep the old name, because they
  are records of what actually happened.

### Known Issue

- With `bubble.speech_fade: false`, a response bubble never leaves the screen, so the initiative
  gate (which requires an empty screen) stays closed and **autonomous remarks never appear**.
  This setting is not exposed in Settings, and editing `overlay.user.yaml` by hand requires an
  overlay restart. Keep fade on and tune `speech_dwell_ms` instead — clicking the character
  restores the last exchange anyway.

## 2026-07-28 - v0.2.1: Proactive Presence (Initiative), Interest/Memory Quality, and Bubble UX

> Folds in v0.2.0 (bubble max-height/scroll, grip resize, global engram bootstrap hook),
> which was not separately released on this distribution repo.

### Highlights

- **Proactive presence (initiative)** — in bubble mode the desktop character can now speak on
  its own when idle, surfacing unfinished work, open curiosities, git status, or a persona
  remark. **Off by default**; idle wait / minimum gap / quiet hours are configurable in
  Settings → Overlay. Phrasing is hybrid — a template fallback plus an isolated one-shot LLM
  pass in the character's persona voice; the resident chat session's STM/resume is never touched.
- **Recall last exchange on click** — clicking the character re-shows the last response (and your
  question) even after the bubble faded. Autonomous remarks (teal) are visually distinct from
  Q&A (response + user echo).
- **Interest / memory quality** — interests (themes) are now labeled by a Claude judgment at
  session close instead of raw noun extraction; curiosities dedupe and auto-expire so context
  injection stays fresh.

### What Changed

- New `overlay/bubble/initiative.py` — idle-tick engine with guards (idle wait, min gap, quiet
  hours, per-source cooldown, ignore-backoff) over four sources: unfinished work (`open_intents`)
  / curiosity / git / persona. Settings → Overlay "능동 발화" group + `config/overlay.yaml`
  `bubble.initiative`. Nudges render in the speech slot (teal) via `BubbleManager.show_nudge`
  and engage on click.
- Themes: message-text noun extraction removed; `core/graph/semantic/stm_promoter.py` now updates
  semantic interest labels via a Claude judgment at session close. MCP
  `engram_update_themes(text)` → `engram_update_themes(themes: list[str])`; `record_*_message`
  `update_themes` argument dropped.
- Curiosities: `add_curiosity(dedup=True)`, `expire_stale_curiosities` (14d) /
  `purge_processed_curiosities` (30d); context rule marks resolution via
  `engram_address_curiosity(id)`; dashboard graph shows pending only.
- v0.2.0 (folded): bubble `speech/thought_max_height_ratio` + scroll, grip height resize,
  global engram `SessionStart` hook (`core/integrations/engram_bootstrap.py`), PyInstaller
  Tcl/Tk bundling (`engram-overlay.spec`).

### Impact

- The overlay character becomes an ambient presence rather than a reactive chat box — the
  differentiator over a plain terminal chat.
- Cleaner interest/curiosity signals mean context injection reflects real topics instead of noise.
- Existing installs upgrade in place via the new `setup.exe` (config/DB preserved).

### Files

- overlay/bubble/{initiative (new), bubble_manager, bubble_window, shapes, session}.py,
  overlay/main.py, overlay/settings_window.py, config/overlay.yaml
- core/graph/semantic/stm_promoter.py, core/identity/{__init__, curiosity, service}.py,
  core/context/context_builder.py, core/dashboard/data_access.py, core/memory/bus.py, mcp_server.py
- core/integrations/engram_bootstrap.py (new), engram-overlay.spec, installer/engram-overlay.iss,
  CHANGELOG.md
- scripts/dev/cleanup_themes_curiosities.py (new), test/test_initiative.py (new),
  test/test_memory_bus.py

## 2026-07-24 - v0.1.1: One-Shot Native Installer, Offline Model, and Stability Fixes

### Highlights

- **One-shot native Windows installer (`EngramOverlay_0.1.1_x64-setup.exe`)** — double-click,
  GUI wizard (DB path / CLI provider / Ollama model / identity / autostart), and done.
  **No conda required on the user machine** — the backend runs inside the frozen binary.
- **Offline embedding model bundled** — `paraphrase-multilingual-MiniLM-L12-v2` (Apache-2.0) is
  packaged into the distribution, removing the HuggingFace download dependency at install/runtime.
- **Explicit "new session" for bubble chat** — reset the resident Claude session without
  restarting the overlay.
- **Reliability fixes** — restored vault→KG auto-sync (kg_sync), and fixed a Windows
  kg-watcher startup crash.

### What Changed

- `engram-overlay.exe` is now a **multi-call binary**: `--role mcp-server` / `--role kg-watcher`
  run the backend self-referentially, so `mcp_server` / `kg_watcher` no longer need a separate
  conda Python (`overlay/main.py`, `engram_overlay_entry.py`, `mcp_server.py`,
  `scripts/kg/kg_watcher.py`, `engram-overlay.spec`).
- New installer pipeline: `installer/build-installer.ps1` (PyInstaller freeze → Inno Setup
  compile → root `setup.exe`), `installer/engram-overlay.iss` (GUI wizard), and
  `installer/configure.ps1` (install-time config · MCP · shortcuts, pure PowerShell, no conda).
- Offline model: `engram-overlay.spec` bundles `resource/embedding-model`; the loader prefers
  the bundled model when frozen (`core/graph/semantic/semantic_graph.py`).
- Bubble new-session: `POST /bubble/new` on the overlay STM server (`overlay/stm_server.py`,
  `overlay/main.py`) + `.github/skills/engram-new-session` agent skill.
- Fixes: `/kg_sync` route awaited an unawaited coroutine (JSON-serialize failure);
  `kg-watcher` used `os.kill(pid, 0)` (unsafe on Windows) → `OpenProcess`; installer now always
  relaunches the overlay after install, targets shortcuts at the `.exe` (Pin-to-taskbar),
  ignores `__pycache__` for rebuild detection, falls back to safe defaults under
  `-NonInteractive`, and is saved as UTF-8 BOM for PowerShell 5.1.

### Impact

- End users install and run entirely offline after download — no conda setup, no HuggingFace
  fetch, no scattered TUI prompts.
- Distribution is a single `setup.exe`; re-running it upgrades in place (config/DB preserved).
- Overlay auto-sync (wiki→KG) works again; the overlay no longer crashes on kg-watcher startup.

### Files

- engram_overlay_entry.py, overlay/main.py, overlay/stm_server.py, mcp_server.py
- scripts/kg/kg_watcher.py, core/graph/semantic/semantic_graph.py, engram-overlay.spec
- installer/build-installer.ps1, installer/configure.ps1, installer/engram-overlay.iss
- installer/common.ps1, installer/modules/{06_db,07_shims,09_overlay,10_shortcuts}.ps1
- .github/skills/engram-new-session/SKILL.md, CHANGELOG.md

## 2026-05-03 - MCP Reconnect Stabilization and Transport Unification

### Highlights

- Migrated MCP client registration defaults from legacy SSE endpoints to `streamable-http`/`/mcp` for consistent reconnect behavior.
- Added hybrid MCP server routing so HTTP-native clients and legacy SSE clients can coexist during rollout.
- Added overlay-side MCP health monitoring and bounded auto-recovery to reduce dead-listener states after restarts.

### What Changed

- `config/config.yaml` now includes MCP runtime defaults for transport and health-check/recovery controls.
- `installer/modules/05_config.ps1` now emits HTTP `/mcp` registrations for Copilot/Claude/Gemini/VS Code/project-local configs.
- `mcp_server.py` now supports Windows HTTP event-loop policy setup and a hybrid streamable-http app that keeps `/sse` compatibility routes.
- `overlay/main.py` now launches transport by config, validates `/health`, and can recover MCP plus dependent dashboard/kg_watcher processes.
- `installer/common.ps1` documentation/comments were aligned with HTTP-first MCP usage.

### Impact

- Lower risk of split-brain MCP sessions when overlay and IDE tooling reconnect at different times.
- Better operator recovery path after overlay restarts without requiring a full VS Code restart.

### Files

- config/config.yaml
- installer/common.ps1
- installer/modules/05_config.ps1
- mcp_server.py
- overlay/main.py

## 2026-05-03 - Directive Compliance Enforcement (Prompt-Side)

### Highlights

- Added configurable directive enforcement modes to improve instruction compliance without building a full external orchestration pipeline.
- Improved prompt composition so directive blocks are treated as top-priority rules instead of ctx reference data.

### What Changed

- `core/context/directives.py` now supports `triggered`, `hybrid`, and `always` enforcement modes.
- `core/context/directives.py` now supports `pin_top_n` priority pinning and `max_items` injection caps to balance compliance and token usage.
- `core/context/context_builder.py` now injects directive blocks outside ctx wrappers and explicitly marks directive precedence.
- `core/config/runtime_config.py` now includes default directive enforcement settings and user override template comments.

### Impact

- Better directive adherence in normal chat/CLI flows with bounded token overhead.
- Reduced risk that directives are interpreted as passive context data.

### Files

- core/context/directives.py
- core/context/context_builder.py
- core/config/runtime_config.py

## 2026-05-01 - Claude Code (Ollama) Provider and Build Stability

### Highlights

- Added explicit `claude-code(ollama)` provider mode across overlay runtime, Discord routing, and installer setup.
- Added a dedicated installer selection flow that binds Claude Code to a chosen Ollama model.
- Hardened PyInstaller resource collection to avoid lock-file driven incremental build failures.

### What Changed

- `overlay/config.py`, `overlay/settings_window.py`, `overlay/main.py`, `overlay/character.py`, and `overlay/chat_window.py` now support `claude-code-ollama` as a canonical provider value.
- `installer/common.ps1`, `installer/modules/02_interactive.ps1`, and `installer/modules/07_shims.ps1` now support `claude-code(ollama)` selection and dispatch.
- `discord_bot/bot.py` now treats `claude-code-ollama` as resume-capable and routes execution with the selected Ollama model.
- `engram-overlay.spec` now filters Office lock/temp artifacts in `resource/character` during `datas` collection.

### Impact

- Operators can choose Claude direct mode or Claude-through-Ollama mode without manual config editing.
- Runtime/provider behavior is consistent between settings UI, tray menu, Discord bot, and installer.
- Incremental packaging is more stable in environments where Office/Explorer temp files appear under character assets.

### Files

- overlay/config.py
- overlay/settings_window.py
- overlay/main.py
- overlay/character.py
- overlay/chat_window.py
- installer/common.ps1
- installer/modules/02_interactive.ps1
- installer/modules/07_shims.ps1
- discord_bot/bot.py
- engram-overlay.spec
- config/overlay.yaml

## 2026-05-01 - Discord Routing and Queue Operations

### Highlights

- Added production-ready Discord routing for multi-guild and multi-channel deployments.
- Added channel FIFO queueing with bounded parallel workers across channels.
- Expanded operator docs for Discord setup, queue policy, and provider routing precedence.

### What Changed

- `discord_bot/bot.py` now supports explicit session commands, DM handling, and per-route provider resolution.
- `config/overlay.yaml` and `overlay/config.py` now expose routing, allow/deny, override, and queue control options.
- README Discord section was expanded with minimum and recommended config templates and operational behavior notes.

### Impact

- Requests remain ordered per channel under load while still processing multiple channels concurrently.
- Operators can set provider behavior at channel and guild levels without changing global defaults.
- Discord operations are easier to configure and troubleshoot with clearer policy and runtime guidance.

### Files

- discord_bot/bot.py
- config/overlay.yaml
- overlay/config.py
- README.md

## 2026-04-30 - Tutorial Step 4 Continuity Hardening

### Highlights

- Final tutorial flow now requires explicit session close before continuity can be completed.
- Next-session recall verification was stabilized to avoid same-session false positives.

### What Changed

- Added stronger step 4 phase-1 guidance and warnings so users know that save text alone is not enough.
- Applied scope-aware session resolution for continuity checks and session close linkage.
- Restricted tutorial debug bypass behavior to the active step verification path.

### Impact

- Users can reliably finish the final tutorial step after reopening a new session.
- Reduced confusion around “session saved but cannot complete” scenarios.

### Files

- core/tutorial/progress.py
- mcp_server.py
- overlay/stm_server.py
- test/test_tutorial_runtime.py
- test/test_tutorial_session_continuity_state.py

## 2026-04-28 - KG Graph Viewport Responsiveness

### Highlights

- The KG Graph view now expands to use available window space much more effectively.
- Streamlit iframe height is resized directly to match graph viewport updates.
- Default fallback graph heights were increased to reduce cramped rendering on first load.

### What Changed

- Added viewport-based graph height calculation (approximately 82%, with min/max clamping).
- Added direct frame resizing for embedded dashboard rendering.
- Updated tooltip pin bounds calculation to use live container height.

### Impact

- Better graph readability and interaction on larger windows.
- Less manual resizing and less vertical clipping during normal use.

### Files

- scripts/engram_dashboard.py

### Verification

- Python compile check passed for updated dashboard scripts.
- Browser validation confirmed expanded visible graph region after reload.
