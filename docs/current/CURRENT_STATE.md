# Current State

This document records the current, implemented state of `los-memory`.

## Isolated Nowledge shadow (updated 2026-10-07)

- `memory_tool.shadow` mirrors default-space durable records through canonical Nowledge REST reads; stores source IDs, snapshots, hashes, revisions and refresh attempts in a separate private SQLite database.
- `memory_tool.shadow_mcp` exposes `shadow_search`, `shadow_get`, `shadow_status` and `shadow_compare` over stdio; all four are read-only. Search is literal substring matching; `shadow_search` returns `{results, meta}` where `meta` names the index path per term (`trigram` / `bigram` / `scan`), the uncovered terms, and the coverage behind any filter. `kind` filters on the mapped `unit_type`; `claim_status` is `undeclared` when the source has none.
- Read-path rollover phase 1 is **on**: `shadow_compare` answers the shadow side immediately and queues the query; the M3 job `co.los.memory-shadow-compare-drain` (every 900 s, max 8 uncached lookups per run, 24 h query cache) queries the primary off the critical path and appends to `compare-results.jsonl`. `shadow compare-report` aggregates divergence by query form. The primary is never called synchronously in a comparison path because `nmem memories search` costs a measured ~13 s. Policy: `docs/manuals/SHADOW_INVOCATION_POLICY.md`.
- The compare ledger resolves from the **served database's directory** (`PRAGMA database_list`), not from the process default, so pointing the MCP at a fixture database keeps its queue beside that fixture; an explicit `state_dir` still overrides. Phase 1 has collected 1 sample so far — the gap is adoption, not plumbing: no real `shadow_compare` call has been made since the instrument went on.
- A record the source reports as gone is deactivated but kept, and is re-probed at most once per `TOMBSTONE_RECHECK_SECONDS` (24 h) rather than every rotation; each run reports `tombstones_deferred`. Deletions are still discovered by the manifest.
- **Repository vs deployed release (verified 2026-10-14).** The running M3 service is aligned with the repository: release **`b366080b3d4aa630ab19`** equals the `memory_tool/**` tree at the current `main`, and **five** launchd jobs plus the `serve` launcher point at it — `co.los.memory-shadow` (sync, 300 s), `-compare-drain` (900 s), `-recall-probe` (6 h), `-maintenance` (rotatelog), and `-compact` (weekly, added 2026-10-14). Re-running the deploy on the same tree is idempotent and reports every sibling `changed: false`, which is also how the new job is kept from drifting. (An earlier release the same day, `9934bc20a2cca2b86e43`, was superseded within the hour when `--vacuum` gained its truncate checkpoint; the second deploy moved all five jobs in one step.) Earlier the same month this was **not** true — on 2026-10-10 the live release was `7aaac3fcd55fffe2a143` (= code at `545f0e7`, 11 commits behind in `memory_tool/shadow.py`) and `maintenance` pointed at a third, older release; in that window the deployed code lacked `TOMBSTONE_RECHECK_SECONDS`, `recall_probe` and the compare-ledger path fix, so tombstones were re-probed every rotation and the report's per-day `missing` count inflated 0 → 33 → 129 → 440 → 1229. `scripts/deploy_shadow.py` scans `co.los.memory-shadow*.plist` and rewrites each job's own `WorkingDirectory`, so that three-way drift can no longer arise. Evidence: `docs/reports/2026-10-10-shadow-14day-formal.md` §16.2 and `docs/reports/2026-10-14-status-review-and-optimization.md` §3.6.
- **Space is a two-lever problem, and both levers are now wired (2026-10-14).** `shadow reindex` ends with an FTS5 `optimize`, so a full rebuild no longer leaves a stale generation of segments behind — that is what had taken the live file from 69.7 MiB (after the approved 2026-10-10 `VACUUM`) to 194.8 MiB in four days while records grew by only 25. `status.storage` reports `freelist_bytes` **and** `fts_index_bytes`, because the dominant waste was dead segments inside the live index, invisible to the freelist. A weekly `co.los.memory-shadow-compact` job runs `compact` (optimize only, measured 0.3 s); `VACUUM` stays explicit by policy, so **the file only shrinks when someone asks**. `compact --vacuum` also ends with a TRUNCATE checkpoint, because `VACUUM` pushes every page through the WAL and leaves it allocated at roughly the size of the whole database — measured on the live mirror, the first `--vacuum` produced a 73.9 MiB database next to a 74.3 MiB `-wal`, i.e. a command reporting 124.3 MiB reclaimed while ~74 MiB of it was still held. Measured end state 2026-10-14: `compact --vacuum` returned 124.3 MiB (204,210,176 → 73,908,224 B) plus a second pass returning the 1.4 MiB re-allocated by the following sync round, `fts_index_bytes` 106.9 → 20.1 MiB, `-wal` 0, `integrity_check = ok`, and every row count unchanged.
- `shadow recall-probe` detects what the existing alerts structurally cannot: a primary that reports `Search Index: Ready` while content written after some point is unretrievable. It takes rare literal anchors from the mirror and asks the primary for them, in three groups — `recent` (the signal), `control` (the oldest records, proving the primary answers at all) and `span` (evenly spaced, locating the boundary). The verdict compares `recent` against `control`; the `*_created_at` fields are indicative only and `created_at` is not index-ingestion order. Read-only on both sides; each probe costs the primary ~13 s, so it is a scheduled job, never a read path. **Since 2026-10-10 it runs as the M3 job `co.los.memory-shadow-recall-probe`** (`StartInterval=21600`, i.e. every 6 h, output `recall-probe.out.log`). **Its 2026-10-08/10-10 verdict was a false red, corrected 2026-10-13 (`4cc702f`).** The probe used to run `nmem memories search <id>` and treat "the id is among the hits" as retrievable: that holds for import-era records whose id is a UUID (5/5 measured) and never for the `sha256:<hex>` ids our own write path creates (3/3 missing from their own hits), so it measured its own lookup method rather than the primary's health — every one of those records was readable via `GET /memories/<id>` with HTTP 200. The criterion is now a by-id fetch (`nmem memories show <id> -j`), and a failure that is *not* "not found" (missing CLI, transport error) is reported through the error channel and falls back to the anchor search, because "cannot tell" must not read as "content lost". Live since the fix: `verdict = ok`, `recent_rate` 1.0 (6/6), `control_rate` 1.0, `newest_retrievable_created_at` = the newest mirror record, and the high alert cleared at 2026-10-13 13:14. The `2026-10-10` claim that the primary's coverage of recent writes is "partial and unpredictable" rested on that broken criterion and is **withdrawn**; what remains is the narrower, independent observation that primary semantic search is sensitive to query form. Evidence: `docs/reports/2026-10-14-status-review-and-optimization.md` §4. **The verdict is alarmed**: `scripts/shadow_report.py` raises `primary_stale_projection` (high) when the newest probe says `stale_projection_suspected`, and `recall_probe_stale` when the 6 h job stops producing results (a silent instrument is itself the finding). `evaluate_alerts` requires the probe state — passing `None` raises, so a caller cannot silently skip the only threshold that looks outside the mirror. Delivery is configured: the alert job pushes to the Uptime Kuma monitor `los-memory-shadow-alerts` (push type, 3 h heartbeat), whose `FeishuBridge` notification forwards through the existing `kuma-webhook-bridge` -> `feishu-push.sh` chain, and the write side self-caps its own ledger (`cap_ledger`, 8 MiB / keep 5) so `alerts.jsonl` is bounded. A push monitor is used rather than a plain webhook so that a *stopped watcher* is also detected — the measured 2026-10-10 failure was exactly that (four silently missed hourly runs while M1 slept). See `docs/manuals/SHADOW_MEMORY.md` and `docs/reports/2026-10-10-shadow-14day-formal.md` §8.3/§16.3.
- Derived structures are `records_fts` (FTS5 trigram), `cjk_bigrams` (2-character CJK, which trigram cannot serve), `record_facets` / `record_labels` (kind/project/claim_status/source_app) and the `sync_runs` / `sync_errors` metering ledgers. All are rebuildable from `records` with `shadow reindex`; an index that was never built reports `search_index.state = not_built` instead of answering "no memories". `shadow reindex` ends with an FTS5 `optimize` because it is itself what invalidates the index: it deletes every `records_fts` row and re-inserts them, and FTS5 keeps the deleted terms as tombstones until segments are merged. Measured 2026-10-14, two rebuilds (the 10-10 and 10-13 deploys) had left ~90 MiB of dead segments inside the live index — invisible to `freelist_bytes`, because those pages count as used until the merge. `status.storage` therefore also reports `fts_index_bytes` (index payload summed from the FTS5 shadow table; `dbstat` is a compile-time option so it cannot be relied on, and this is a payload measure to compare against itself over time, not page accounting). `shadow compact [--vacuum]` stays the explicit space lever; it is not scheduled.
- `project` is **not** a Nowledge field: 0 of 2,457 mirrored records carry `metadata.project`. It is assigned only from a registered label (`memory_tool/shadow_registry.py`) or an explicit `metadata.project` declaration, else `unassigned` — measured 2026-10-14: 622 / 2,339 active records (26.6%) assigned, with 23 records marked `multi` because they genuinely carry two registered project labels. Filtering is label-set membership, so a `multi` record is still found under each of its projects.
- M3 runs a launchd refresh every 300 seconds, at most 100 records per invocation; the initial baseline used an explicit larger batch. This is a rotating refresh, not a five-minute freshness guarantee for every record. `sync --manifest-cache-seconds N` (default 0 = unchanged production behaviour) can decouple the full listing from the per-record refresh for a measured traffic reduction.
- Nowledge remains the formal write target **for clients other than the DSH web profile** (Kimi / Codex / Grok). Since the 2026-11-18 cutover the DSH web profile writes to the local ledger instead, so Nowledge's DSH corpus is a snapshot that stopped at 2026-11-18 (probe 2026-11-29: a term from a 11-24 ledger entry returns 0 hits in the mirror). Raw conversations, Working Memory generation, learned semantic retrieval and primary-write migration are not implemented in the shadow.
- Core auto search falls back to LIKE on no FTS match; metadata filters apply to hash-vector ranking; mixed embedded/unembedded records are included; deduplication scopes to project and kind; content edits invalidate old embeddings and refresh content hashes.
- See `docs/manuals/SHADOW_MEMORY.md`, `docs/reports/2026-10-07-shadow-search-index.md` and `docs/reports/2026-09-26-dual-track.md` for operation and validation boundaries.
- **Contract facets are attributable (added 2026-10-21, B1).** `record_facets` carries `reason` (why a record is `assigned` / `multi` / `policy_excluded` / `key_label_unmapped` / `unclassified` / `no_labels`), `claim_source` (`record` / `metadata` / `undeclared` / `conflict`), `thread_id` and `has_grounding`. `memory_tool.shadow.coverage()` is the **only** definition of project coverage (active denominator, `multi` not counted as assigned); `scripts/shadow_eval.py` calls it instead of computing its own, which is how 0.249 and 0.2089 came to describe the same corpus on the same day. Live state: **683/2680 = 25.49%**, `coverage_ceiling` **45.65%**, 0 claim conflicts, 0 stale rows. `scripts/shadow_contract_audit.py --strict` (exit 0/1/2) is the audit; the `project ≥80%` target is **not reachable** with today's upstream labels and moved to B3 (`docs/reports/2026-10-21-b1-record-contract.md` §7).
- **Client availability is per profile; both profiles now carry the shadow MCP (corrected 2026-10-21).** The shadow MCP is configured in the DSH `web` profile (`~/.dsh/profiles/web/cordis.patch.yml`) and, since 2026-10-19, also in the `desktop` profile (`insert` row `mcp-los-memory-shadow`, same stdio/SSH shape, `failOnStartupError: false`). **Verified 2026-10-21 in a desktop session**: `shadow_status`, `shadow_search` and `shadow_compare` all answered, so `AGENTS.md`'s "literal anchor, call the shadow first" is executable there. The earlier "desktop has none (verified 2026-10-14)" statement was true when written and is now stale. The server side is healthy — a manual stdio handshake returns `serverInfo los-memory-shadow v0.1.0` with all four tools, and the 2026-10-10 reconnect hardening holds (11 reconnects since, deepest attempt 6/1000000, none exhausting the budget). The phase-1 `compare` ledger is still empty (`compare-results.jsonl` does not exist; only a 2026-10-08 test artifact is on disk) — that is now **non-adoption, not unavailability**.

## Memory console and detection coverage (added 2026-10-14)

- `scripts/memory_console.py` is the **one place that shows the whole memory system**, and the only thing that checks all of it. `report` (default) prints a human view or `--json`; `alert` evaluates thresholds, records to its own capped ledger (`memory-console-alerts.jsonl`) and notifies. It reads four surfaces:
  - **shadow mirror** — delegated to `scripts/shadow_report.py`'s readers (status, recall probe, backup ledger), so "how to read the shadow" exists once;
  - **primary (Nowledge)** — `nmem status/stats/feed inbox`, which had never been checked on a schedule;
  - **write path** — **phase-dependent (2026-12-01)**: while the marker `~/.dsh/memory-inject/cutover.json` is absent it reads the hourly `mem-sync-evolve.py` log (last run's `created/updated/skipped/failed` plus its age); with `phase: cutover` it reads the ledger instead, because that job was uninstalled on 2026-11-29 and the old criterion reported `memory_write_path_stale` for 48 h about a file that no longer existed. Phase selection delegates to `scripts/dual_write_observe.resolve_phase` (one parser for one fact: schema=1 + ISO epoch); a marker that exists but cannot be trusted is reported as `memory_phase_unknown` rather than silently falling back to the retired log. Idleness is measured on `events`, **not** `units.updated_at`, and import events are excluded — the importer and archives also bump a unit, so the column stays "fresh" after the writer stops. Only two weeks without a write is an advisory: agent-driven memory is written on demand, so an idle day is not an outage, and an unparsable (or future) timestamp is `memory_ledger_freshness_unknown`, never "fresh";
  - **local profiles** — row counts, newest record and size for `codex`/`claude`/`shared`, plus a snapshot so *growth* is visible. These are legacy stores, so growth is the signal: the test suite that appended 18 rows to `shared` on every run was invisible precisely because nobody looked at a row count over time.
- Alert codes (`memory_console.py alert`): `shadow_alert_stale` (the hourly shadow watcher itself has gone quiet — the one thing the shadow report cannot report about itself), `primary_cli_missing`, `primary_unreachable`, `primary_unhealthy`, `primary_embedding_degraded`, `primary_reviews_pending` (escalates inside a 7-day expiry window, because the primary discards an unattended review silently), `primary_review_backlog`, `memory_write_path_missing`, `memory_write_path_stale`, `memory_write_path_failed`, `memory_phase_unknown`, `memory_ledger_unreadable`, `memory_ledger_empty`, `memory_ledger_freshness_unknown` (medium), `memory_ledger_idle` (medium), `local_profile_growth`. Each has a test that fires it, plus a healthy baseline that must produce nothing.
- **Delivery is the direct Feishu path** (`~/.dsh/scripts/feishu-push.sh --key ...`), the same one `disk-cleanup.sh --push` uses, not the Uptime Kuma monitor. Measured reason: Kuma's *notification text* carries only the monitor name, so console findings would arrive as "不可用：los-memory-shadow-alerts" about a healthy shadow, and correcting that name needs a container restart that would blip six 60-second monitors. The `--key` is `memory-console-<date>-<codes>`, so the same findings do not repeat every three hours while a changed set is a new message, and a cleared set sends one recovery notice.
- The watcher runs as M1 launchd job `com.echerlos.memory-console-alert` (`StartInterval=10800`, i.e. every 3 h — inside the retired write path's 6 h staleness budget; the schedule is unchanged after the cutover, only the field it evaluates). It sets `PATH` explicitly: launchd's default excludes `/usr/local/bin`, so the very first run reported a healthy primary as unreachable (`primary_cli_missing` now exists to keep that mistake from recurring).
- **In-session view (added 2026-10-14)**: the DSH plugin `dsh-memory-console` (source: `~/syncfolder/project/dsplugins/dsh-memory-console`) adds a 「记忆」 tab to the DSH conversation view. Its host half registers one read-only endpoint, `GET /plugins/dsh-memory-console/status`, whose `mode=full` runs exactly the script above (`report --json`) — the tab holds no memory logic of its own, so the UI cannot disagree with the alert job. `mode=fast` answers from the ledger and snapshot only. It is installed in **both** profiles: the `web` profile through the normal CLI path, and the **desktop** profile the way the app itself does it (the CLI refuses that profile — *managed exclusively by the Electron application* — so the dependency and bundle entry were added and pnpm run from the app's own bundled runtime). **Verified 2026-10-14 on the running web host** (a separate process from the Electron session): plugin tree row `include:dsh-memory-console` **active** with `failed=0`; `?mode=fast` returns the ledger JSON (including the two recorded alerts and `delivery.pushed`); `?mode=full&force=1` returns the real aggregation in ~2.4 s (shadow 2459/2341 ready, FTS 24.1 MiB, primary 2341 with `needs_review` + backlog 772 + 3 reviews, write path 0.43 h, profiles 7/0/6081, two medium alerts). The first boot of the plugin **failed to import** — a `link:`-installed plugin has no `node_modules`, so `Schema` must come from `@deepseek-ai/schemastery` (as the neighbouring plugin does), not from `cordis`; that is now fixed. Not yet verified: the tab's own rendering, which needs a browser/refresh, and the desktop profile needs an app restart to load the bundle (a new bundle is outside HMR).
- **Known residual**: this job's own silence is not independently alerted (a dead watcher cannot report itself, and the Kuma monitor belongs to the shadow watcher whose name it carries). Its ledger and run history are the evidence that it ran; a second Kuma monitor or a rename would close it and needs a restart decision.

## Query tap and the B6 gate (added 2026-12-01)

- Every `mem search` appends one row to `query-tap.jsonl` next to the ledger (`memory_tool/ledger/tap.py`): deduplicated per `(source, query)` for 5 minutes (a retry is not a second question), 8 MiB cap keeping the newest half, mode 0600, credential-shaped substrings replaced with `<redacted>` (the form is still classified from the original text), and `LOS_MEMORY_QUERY_TAP=off` disables it entirely. The caller is `$LOS_MEMORY_SOURCE` or `--source`: the DSH tool marks `dsh`, the OS seam marks `os-seams`, a direct CLI run is `cli`. The split is load-bearing — a page of CLI probes must not stand in for DSH's own queries.
- `scripts/b6_query_forms.py` is the producer of B6's acceptance number: per form (`literal_anchor` / `short_cjk` / `conceptual`) and per source it prints the count, the gap to `--threshold` (default 30), and exits **0 satisfied / 1 still short / 2 cannot judge** (tap switched off or the path cannot be read). A missing tap file is "short", never green. The gate counts **non-`cli` sources only**: a direct CLI search is where a probe lives, so `cli` stays visible in the split but can never satisfy it, and DSH's own share is reported separately.
- Not done yet: pairing each event with a primary-side answer (the compare queue is drained on M3), and the human spot-check of ≥20 answers.

## Desktop profile memory (added 2026-12-05)

- **Wired 2026-12-01**: the `desktop` profile (managed exclusively by the Electron app) carries both
  `dsh-memory-tools` and `dsh-memory-inject` as `link:` dependencies on the dsplugins working copies,
  with `mode: inject`, `maxEntries: 150`, `maxChars: 100000`,
  `snapshotCommand: python3 -m memory_tool mem snapshot --json --summary-chars 80`, `timeoutMs: 6000`.
  A profile edit reloads the plugin tree and the tools appeared on the next turn; it does **not**
  pick up plugin JS changes, which still need a host reload. Measured rows: 150 memory / 6 user /
  150 key entries, `chars.total 31,620` on dsfolder (the 600-entry baseline was 84,411, −62.5%).
- **One render ledger, two budgets (2026-12-05)**: desktop (150) and web (600) write the same
  `~/.dsh/memory-inject/renders-YYYY-MM.jsonl`. Every row written from this change on carries
  `budget: {maxEntries, maxChars}`, and `scripts/observe.mjs`'s `bands` picks the calibration by
  `maxEntries` (600 / 150) instead of applying the web 28–42k band to both. Rows written before the
  change have no `budget` and make `bands` **na** (not fail) until each host reloads; a row with an
  uncalibrated `maxEntries` is **fail**, never a silent pass. Reason: the single-band rule produced
  `rc=1` on every 2h run from 2026-12-01 (31 failures, last 20 consecutive, only `bands` red while
  `path-probe` still rendered 84k) — the instrument reporting a deliberate cap change as a fault.
- **What the 2026-12-02 observation established**: `maxEntries=150` affects desktop only; a web
  session at the same minute still received 84,411 chars. The crop direction is correct (newest
  kept), but 97% of active memory/key entries share one import `created_at`, so the 150th/151st
  entries tie and the cut is decided by id order: lowering the cap further only drops more old
  import stock, not recent knowledge. `memory_bundle` was called once in 20 sessions (a self-test),
  so a pointer+pull injection mode is not worth building yet; the lever is `maxEntries` /
  `--summary-chars`.
- **Pending decision**: web still runs `maxEntries: 600`. Lowering it to 150 is the measured saving
  (~47k chars/turn); it is recorded as an open decision in `TODO.md`, not applied here.

## Product Shape

- Primary runtime shape: local Python CLI and Python API backed by SQLite
- Main entrypoint: `los-memory`
- Preferred Python module entrypoint: `python3 -m memory_tool`
- Backward-compatible script entrypoint: `python3 memory_tool/memory_tool.py`
- Default profiles: `claude`, `codex`, `shared`

## Current Command Surface

- Core commands: `memory`, `observation`, `session`, `checkpoint`, `project`, `tool`, `review`, `admin`
- Experimental extensions: `incident`, `recovery`, `knowledge`, `attribution`
- Deprecated migration surface: `approval`

## Current Architecture Notes

- The active CLI path is implemented in `memory_tool/cli.py`
- The active observation CRUD path is still served from `memory_tool/operations.py`
- `memory_tool/core/` is now a compatibility layer that forwards historical imports to the active top-level modules
- New development should target the top-level `memory_tool.*` modules rather than `memory_tool.core.*`
- Active session state is now bound to the current database path, so profile-level session files do not leak session state across different SQLite databases
- `admin doctor` performs read-only diagnostics and does not create a missing database file as a side effect of health checks
- `Observation` records now persist structured `metadata`, and `observation add/edit`, `memory get`, and `memory export` preserve that metadata round-trip
- `observation bulk --input <json|@file|@->` supports multi-item writeback from inline JSON, files, or stdin
- `Feedback` records now also persist structured `metadata`, and both `observation feedback` and `review apply` propagate it into feedback history
- `memory search` and `memory list` support metadata-native equality filters via `--metadata-filter`
- Search treats user text literally: `%` and `_` in a query match themselves, not as LIKE wildcards (via `escape_like` / `like_pattern` in `memory_tool/utils.py`, paired with an explicit `ESCAPE '\'` clause)
- `memory search` retries a **single-term** query as a quoted FTS phrase (`_fts_query_candidates` in `memory_tool/operations.py`). FTS5 gives `-`, `/`, `.` and `:` operator meaning, so path/filename/identifier queries used to raise `sqlite3.OperationalError` — swallowed in `mode="auto"` into a full-table LIKE scan (100% of identifier queries carrying those characters, ~20x the indexed latency) and surfaced as a raw SQLite error under `--mode fts`. A quoted phrase is matched as adjacent tokens, so it stays indexed and is separator-agnostic (`foo/bar` also finds `foo-bar`). Multi-word queries are deliberately not quoted, because that would turn FTS5's implicit AND into an adjacency requirement; `--mode fts` still raises when every form fails. The ranking effect is **mixed and inside noise** at n=80, so this is a latency/error fix, not a ranking improvement — whether literal containment should outrank a separator-variant match is still open (`TODO.md`)
- `mode="auto"` still tokenizes an identifier such as `los_memory` into `los` + `memory`, so a query whose literal appears nowhere can still return token matches. Sampling 80 unique-identifier queries per separator group put the ranking effect of the quoting change at Hit@1 0.775 → 0.812 (underscore) and 0.887 → 0.863 (other separators) — mixed, within noise, and far smaller than the single `los_memory` example first suggested
- `memory search --semantic` is a **deterministic lexical-overlap re-ranker over the literal candidate set**, not a learned embedding and no longer a full-table scan: it hashes tokens into 32 dimensions (with 2-character windows for runs of Han characters) and re-ranks only what the literal path returns, within an explicit `candidate_limit` (default `max((offset+limit)*10, 100)`). Measured 2026-10-10 on the real ledger (5,919 observations, `scripts/measure_core_search.py --family both --samples 30`): p50 **994 ms → 14.3 ms** (cjk) and **1000 ms → 0.7 ms** (identifier), i.e. from ~68x the literal path to parity with it. Quality on identifiers went **Hit@1 0.267 → 0.73–0.83** (three runs), far outside the ±0.067 run-to-run spread measured on the `auto` control at n=30; on cjk it is **no regression** (0.767 before and after — a single-run comparison of that size is inside the noise). A query with no literal candidate now returns empty, which is the honest answer for a lexical re-ranker: the old scan ranked thousands of ~0 similarity rows and returned noise. `auto` therefore remains the default, and no retrieval-quality claim should be made without re-running the instrument.
- Core retrieval quality is measured by `scripts/measure_core_search.py` — rarity-controlled Hit@K over two families (`--family cjk|identifier`, the latter because FTS-parsing changes are invisible to CJK windows) plus `--self-check`, which is a CI step. `tests/unit/test_core_search_quality.py` is the CI-able gate and fails if `--mode` stops defaulting to `auto`
- `--profile` is a storage-partition selector only; tenant/user/request/trace identity belongs in structured metadata rather than profile naming
- `HubLiteSession` (hub-lite cross-repo control-plane records) resolves its database as explicit `db_path` -> `MEMORY_DB_PATH` -> the `shared` profile. It deliberately does **not** follow `MEMORY_PROFILE`: the hub-lite ledger is shared across repos, so following a per-agent profile would split it. The env override exists so a caller can run without touching the operator's real ledger
- The current stable smoke contract for upstream runtime verification is `review apply --file ... --dry-run`, `admin manage stats`, and `observation delete --dry-run`

## Current Testing Notes

- Test layout includes `tests/unit`, `tests/cli`, `tests/integration`, and BDD runners in `tests/test_*_bdd.py`
- CI includes targeted Ruff checks on maintained surfaces, docs command lint, CLI contract tests, unit tests, selected integration smoke, one approval migration E2E path, hub-lite integration coverage, and a BDD smoke run
- Tests must not write to the operator's profile databases, and `MEMORY_DB_PATH` is the mechanism that makes that possible (`HubLiteSession` resolves `db_path` -> `MEMORY_DB_PATH` -> the `shared` profile; the hub-lite record script also takes `--db`). Until 2026-10-14 the hub-lite record script's tests redirected only their log artifact, so every full suite run appended 18 observations to the real `shared` database — see `docs/reports/2026-10-14-status-review-and-optimization.md` §2. `tests/unit/test_hub_lite_record_script.py` now points `MEMORY_DB_PATH` at `tmp_path` and includes a negative control that fails if the script falls back to the profile default
- Always treat live `pytest` and CI results as the source of truth for pass/fail counts

## P2-01 service contract layer (added 2026-10-11)

- `memory_tool/service_contract/` holds the **P2-01 contract layer** for the future write path: a versioned application contract (`CONTRACT_VERSION`), five versioned wire schemas with a dependency-free validator, receipt/outbox semantics, the identity and authorization model, and an in-process reference adapter. It is a contract, not a runtime.
- Nothing in the running tool reaches it: `memory_tool` and `memory_tool.cli` do not import the package, no CLI command exists, no database file is created, and the package imports no `argparse`/`socket`/`http`/`urllib`/`sqlite3`. `service.sqlite3` is **declared** (tables, columns, migration version, DDL) but never created here.
- The N1-N11 negative tests were written before the implementation: the first run failed at collection (`ModuleNotFoundError: No module named 'memory_tool.service_contract'`), and the file's 44 cases are green now. Deferred parts are named per test: real multi-device outbox replay and real Kimi/Codex/Grok writes remain P2-03; the isolated SQLite runtime, projections and cache expiry remain P2-02, which still waits on the P0 exit condition.
- Semantics worth knowing before reading any future write-path code: `accepted` means only that the original payload is durably stored (`lexical_ready`/`semantic_ready` stay false and are reported as the named degradation `projections_pending`); replaying the same `(principal, client_event_id)` returns the same receipt, while a different payload under the same key is refused as a conflict; server-owned identity fields are refused rather than stripped; `effective_scope = requested ∩ granted`; only an evidence-bearing approval can reach `asserted` and `claim_status` otherwise stays `undeclared`.
- Evidence: `docs/design/p2-01-contract-layer.md`, `tests/unit/test_service_contract_negative.py`, `tests/unit/test_service_contract_contract.py`.

## M1 writable ledger runtime (added 2026-11-13)

- `memory_tool/ledger/` is the **first implemented writer**: `service.sqlite3`
  (`units`/`revisions`/append-only `events` + derived `units_fts`(trigram) and
  `cjk_bigrams`), exposed as the `los-memory mem ...` command group
  (`add/replace/supersede/archive/list/expand/search/import-evolve/init/status`).
  It is a new layer: `memory_tool/service_contract/` stays a runtime-free contract and
  `memory_tool/shadow*.py` keeps its read-only semantics (neither is imported or changed).
- Path is `~/.local/share/los-memory/service.sqlite3` (`MEMORY_SERVICE_DB` / `--db`
  override). Profile databases are untouched by construction: `mem` is dispatched
  **before** config resolution, so `--profile` cannot route it anywhere.
- Exit codes are the three-state instrument convention (`0` judged / `1` real negative /
  `2` cannot judge), deliberately separate from the `0`–`5` error-code enum used by the
  profile commands. A missing or uninitialised ledger is `2` and **read commands never
  create it**; `--dry-run` writes nothing (real ledger: savepoint + rollback; absent
  ledger: scratch in-memory simulation reported as `simulated_fresh`).
- `mem import-evolve` maps `~/.dsh/memories` onto the five tracks (`MEMORY.md`→memory,
  `USER.md`→user, `projects/<hash>/{KEY,MEMORY}.md`→key/project, `daily/*.md`→daily) and
  skips `TODOS*.md` with counts. `§` separates only as a standalone line (867 lines in the
  live corpus carry an inline `§`), file identity is `(st_dev, st_ino)` (7 symlinked project
  dirs, 14 alias groups), and the second run creates nothing.
- **Identity is stable and display is separate**: `project` stores the evolve directory name
  (`sha1(<literal cwd>)[:12]`, e.g. `2d4994d462af`), and a human slug is resolved from the
  workspace registry (`--project-map-from-registry`, default
  `~/syncfolder/project/los-workspace/.workspace/projects.json`) — hashing declared roots,
  never guessing a directory name. An unknown hash stays `project_slug: null`. **Measured
  coverage 11 of 73 corpus project directories**; the rest are sub-directory cwds or
  pre-relocation literal paths the registry cannot express (a known gap, not a defect).
  A slug and its hash are interchangeable in `add --project` / `list --project`.
- `[branch:main,dev]` is imported as real branch scope (`branch_scope`; `NULL` = visible on
  every branch, the way `evolve` words an absent tag) and filtering is a set intersection, so
  `main` cannot match `main-old`. Measured on the live corpus for the dsfolder project: 450
  active key entries in total = 419 untagged + 31 `main`-only, and `--branch <other>` returns
  419 — the filter really filters.
- `mem snapshot --json` is the **one-shot render payload** for the P2 injection plugin: five
  tracks, `count`/`truncated`/`mode`, daily and project-log counters, slot health and an
  explicit `degraded` list. Bodies are never included (fetched with `expand --id`), a missing
  git branch is fail-open with `branch_unresolved`, and a missing ledger is exit 2.
- Measured 2026-11-13 21:2x (live corpus, temp database): 184 files / 6,696 entries
  (memory 340, user 4, key 768, project 2,774, daily 2,810), 19 deprecated + 19 supersede
  edges, 128.9 MB database, first import 5.5 s and the second 0.46 s creating 0.
- Implemented since: the injection plugin (`dsh-memory-inject`, `mode=inject` since 2026-11-14)
  and the write path (`dsh-memory-tools`, which provides the `memory` tool) both call this
  runtime. The cutover from `dsh-memory-evolve` happened on **2026-11-18** and was recorded on
  2026-11-29 (it was not documented at the time). Design, contract rulings and samples:
  `docs/design/m1-writable-ledger.md`.
- **Lifecycle actions are stored, not just deleted** (2026-11-29, B5 storage half): `mem merge`
  creates one unit and deprecates its members with a **split manifest** in the `merge_formed`
  event (each member's id/revision/state/slot/digest); `mem split` restores from that manifest
  field-for-field (member rows are never rewritten, only their state changes); `mem erase`
  physically removes the unit, its revisions, `units_fts` row and `cjk_bigrams`, redacts the
  events that quoted it, and returns a receipt whose `remaining` counts must be zero and whose
  `residual_copies` names the copies this database cannot reach (encrypted backups, other
  units' events, exported corpora). Refusals are real negatives: `merge_scope_mismatch`,
  `merge_target_in_open_conflict`, `member_state_drift`, `erase_has_successor`,
  `erase_merge_member`, and a CLI erase without `--yes` is exit 2 (bad request, nothing opened).
  Refusals are validated before any write, and a split refuses if a member's state/revision/
  digest/slot drifted. Erase redacts only the text-bearing fields (keeping `conflict_id`, so a
  resolved conflict cannot be re-opened or replayed) and verifies zero residual rows or rolls
  back. 20 tests: `tests/unit/test_ledger_lifecycle.py`.
- **B3 write runtime, first increment** (2026-12-09, branch `feat/b3-write-runtime`): schema v2
  adds `write_receipts`, `write_outbox`, `tombstones` and `units.retracted_at` (additive
  migration, verified on a 136 MiB copy of the live ledger: `schema_version 1→2`, all counts
  unchanged). Writes accept `--event-id`; the same key with the same payload returns the same
  receipt/`server_seq`, a different payload is refused as `idempotency_conflict` (exit 1, HTTP
  409 at a transport boundary). Each write carries separate `canonical_committed` /
  `lexical_ready` / `semantic_ready` / `graph_ready` bits; lexical projection is inline and
  logged as a `done` outbox job, while semantic stays false with `semantic_unavailable`
  because B2 is not green. `replace`/`supersede` accept `--base-revision`; a stale base writes a
  `revision_conflict` event containing the losing proposal and a refused receipt. `mem retract`
  hides a fact from canonical reads, removes both lexical indexes and keeps history readable via
  `expand --history`; `mem erasures --export/--replay` re-applies tombstones after a restore.
  N1–N11 run at the SQLite layer in `tests/unit/test_write_runtime_negative.py` (N5/N6/N7/N10 are
  the local boundary cases; the full multi-principal assertions remain in the contract suite).
  Design and evidence: `docs/design/b3-write-runtime-increment.md`.

## Cutover to the ledger (recorded 2026-11-29)

- **Runtime fact**: the DSH `web` profile runs `dsh-memory-evolve` disabled (`disabled: true`)
  with `dsh-memory-tools` and `dsh-host-tools` enabled; injection is `dsh-memory-inject` in
  `mode=inject`. `~/.dsh/memories` has had no writer since **2026-11-18** (MEMORY.md 10:33 CST,
  daily 13:50 CST). The ledger's last imported write was `2026-11-18T12:12:14Z`; the first
  ledger-only write was `2026-11-18T12:18:38Z` — six minutes later, which is the cutover instant
  recorded in `~/.dsh/memory-inject/cutover.json`.
- **The gate was not green when the flip happened.** `dw-observe` had two failing checks from
  `2026-11-18T02:44Z`, and its "7 consecutive days rc=0" requirement could not be met. The flip
  left no `.bak-p5batch` and no execution record; this section and
  `docs/design/evolve-replacement-plan.md` §7.13 are the retroactive record.
- **Instrument rebased, not weakened** (`scripts/dual_write_observe.py`): the cutover marker
  selects the phase. `parity_tracks` → `corpus_contained` (corpus ⊆ ledger; a ledger surplus is
  expected after the flip and is counted, not failed) and `reverse_divergence` →
  `rollback_exportable` (a full `--out-dir` export must place every unit and reproduce a canary
  body). Same data, old ruler: `rc=1`, 2 failures; new ruler: `rc=0`, surplus
  `memory +6, project +1, daily +1`, export `7178/7178`.
- **Rollback face exists**: `~/.dsh/backups/rollback-corpus-20261129T190713/` is a complete
  ledger→markdown export (7,176 entries + 2 intra-file duplicate bodies skipped = 7,178;
  213 files, 6.3 MB, 0 unplaceable) with its own `EXPORT.json` and README. **`--in-place` on the
  live corpus is a cold action**: with the importer running, exported entries come back as new
  units on the first import (measured 4→8 on a live ledger; the second import does not grow,
  4→4), so a rollback stops the importer first, backs up the directory, and **merges** the export
  over the live corpus (`cp -a <dir>/. ~/.dsh/memories/`) — never replaces the directory, which
  would drop `TODOS*.md` and the project alias symlinks.
- **P5 uninstall is done (2026-11-29, user-authorized)**: the `dsh-memory-evolve` dependency and
  its `cordis.patch.yml` insert row are gone; the two legacy jobs
  (`com.echerlos.memory-lifecycle-probe`, `com.echerlos.mem-sync-evolve`) were booted out and their
  plists/templates removed; `.scheduler` was regenerated (82 → 79 jobs, `--host` check ok);
  `~/.dsh/AGENTS.md` §Memory Writes now describes the ledger; `dsh-memory-tools` parity defaults to
  the frozen fixture. Verified: plugin tree 252 entries **failed=0**, no evolve row, host-tools /
  memory-tools / inject active, `/memory-evolve/api/pending-skills` **404**, zero
  `is already registered` in the current boot, web host `healthy after ~21 s`. Cold backup with
  rollback steps: `~/.dsh/backups/p5-uninstall-20261129T193742/`. **Limit**: the per-session tool
  list was not captured (no tool-inventory RPC); the evidence is plugin-tree + route + log.
- **Bounded working-context bundle (B4 read surface, 2026-11-29)**: `mem bundle` assembles
  in-scope active units under a token budget (default 2,000, hard cap 6,000; charged for the
  emitted line, not the body) with `unit_id/revision/revision_id/digest` and an `expand` handle
  per entry; `memory/user` are global, `key` is project+branch filtered, `project` takes the 40
  most recent, `daily` is count-only, and open conflicts contribute ids but never their proposed
  text. `mem bundle --check FILE` rebuilds the same bundle and classifies each saved source as
  `ok/changed/retired/missing`, comparing a `generation_key` over the recipe, scope, principal,
  task, source revisions, project-map digest and a canonical change cursor (exit 0 valid / 1
  stale / 2 cannot judge). The key records `principal` but the ledger has no privacy column yet,
  so the payload always reports `degraded: ["principal_not_enforced"]`. 21 tests:
  `tests/unit/test_ledger_bundle.py`.
- **Handoff (B4 second layer, 2026-11-29)**: `mem handoff --from-file` takes an authored record
  (goal, completed claims with evidence ids, remaining, failures, constraints, source threads,
  code revision) and resolves every cited unit to a `revision_id/revision/digest`. A claim is
  `verified` only when it cites at least one unit and **all** cited units are active with matching
  revisions; otherwise it is `unverified` (`no_evidence` / `missing_evidence`) and rendered in a
  separate low-confidence section. `--check` re-resolves the evidence (`ok/changed/retired/
  missing/corrupt`, including "revision_id belongs to another unit"), re-derives claim statuses,
  re-runs `git rev-parse` for the code revision (`ok` / `missing` = stale / `unverified` = degraded
  only), compares a `generation_key` over the claims, prose fields, evidence revisions and code
  reference, and re-renders. Text output is markdown; `--check` accepts JSON or the CLI envelope.
  There is no signature: the key detects drift, not authorship. 21 tests:
  `tests/unit/test_ledger_handoff.py`.
- **B2 hybrid retrieval measured at production scale — gate red (2026-11-29)**: the ONNX encoder
  had four production defects (no tokenizer padding → ragged batch tensors; pure-Python pooling
  unusable at 11k; one giant batch; `generation` omitted the truncation), all fixed with
  regression tests. On the live 11,116-active snapshot the hybrid path lifts semantic recall@5
  from 0.60 to 0.70 (paraphrase 0.00→0.40, Chinese short 0.80→1.00) with literal recall 0.90→1.00
  and a byte-identical lexical prefix, **but MRR@10 0.679 and best@20 0.75 miss the 0.70 / 0.85
  gate**. The selection spike's 0.746 / 0.90 was embedding-only on a 2k snapshot and does not
  transfer. A 21-case hand-written paraphrase probe set (validated: lexical top-20 miss, expected
  active) is worse still: hybrid paraphrase recall@5 **0.190**, MRR 0.095, best@20 0.381, so the
  earlier 5-case 0.40 was optimistic. A larger e5-base model (278 MB, 768-dim) is worse still
  (0.048 / 0.053 / 0.190), so the blocker is retrieval shape, not parameter count. B2 stays red;
  B6 cannot start. `scripts/eval_hybrid_b2.py` is the three-state
  instrument; report: `docs/reports/2026-11-29-b2-step2-hybrid.md`.
- **B2a rerank / query-expansion measured — still red (2026-12-09)**: on the same 21-case
  paraphrase probes, the baseline is 0.1905 recall@5 / 0.0952 MRR / 0.3810 best@20. The best
  variant is a zh+en candidate union (manual English translations) plus the Jina cross-encoder:
  **0.3810 / 0.2099 / 0.4762**. That is a real gain (+0.1905 recall, +0.1147 MRR), and MRR clears
  the +0.10 bar, but recall@5 is still 0.119 below the 0.50 target. A candidate union over
  full/title/bigram/en/sentence channels covers 20/21 at top-300; the union of all methods'
  top-5 lists covers only 10/21 (0.476), so tuning weights cannot reach 0.50. The remaining gap
  is reranker precision and cross-lingual query rewriting, not a bigger embedding model. Literal
  recall@5 stays 1.0 with CE fill (c10 rank 4) and the lexical prefix is byte-identical. On the
  40 cases CE raises semantic MRR to 0.7167 but best@20 stays 0.75 and paraphrase falls to 0.2,
  so the 40-case gate is still red. Jina is CC-BY-NC-4.0 and its 40-case top-300 latency is about
  20 s/case. Report:
  `docs/reports/2026-12-09-b2a-rerank-query-expansion.md`; spike:
  `tools/spikes/b2a-rerank/`.
- **Cleanup planner loop (B5, 2026-11-29)**: `mem cleanup plan` emits a read-only,
  content-addressed plan (`plan_id = sha256(recipe, inputs, actions)`); executable actions are
  reversible `archive` of exact duplicates (same track/scope/digest) and slot multi-active groups,
  while near duplicates (5-gram Jaccard) are `review_only`. `apply --plan FILE --yes` rebuilds the
  plan from the saved inputs, refuses a changed action set with `plan_stale` before any write,
  validates every unit's revision/digest, then archives and appends a row to
  `~/.dsh/memory-inject/cleanup-ledger.jsonl` (`plan_id`, expected/actual). `revert --plan-id`
  verifies the unit is still archived and unchanged, then restores it. `--dry-run` rolls back and
  writes no ledger row. Live 11k plan: 3 s, `actions=0`, `review=2`. 12 tests:
  `tests/unit/test_ledger_cleanup.py`.
- **Still open**: a write path for clients that still use Nowledge, the B2–B6 gaps (semantic
  recall, the LLM summary generator, read switch), and the web profile's `maxEntries` (still 600
  while desktop is 150 — see the desktop section below). The desktop-profile memory surface is no
  longer open: it was wired on 2026-12-01.

## Memory hygiene (added 2026-11-03)

- `scripts/hygiene_scan.py` is the **only** implemented part of
  `docs/design/memory-hygiene-and-consolidation.md`: a **read-only** scan of a memory corpus that turns
  "what would be cleaned" into counts. Three-state exit (`0` judged / `1` finding / `2` cannot judge),
  `--self-test` (12 assertions, 3 negative controls), `--json`, `--fail-on none|auto-safe|any`.
- Corpus adapter `dsh-md` reads `~/.dsh/memories` (`MEMORY.md`, `USER.md`, `daily/*.md`,
  `projects/*/MEMORY.md|KEY.md`; `TODOS*.md` is excluded as a different schema) and parses the lifecycle
  vocabulary owned by `dsh-memory-evolve/lib/lifecycle.js` (`[id:…] [slot:…] [supersedes:…] [deprecated…]`) —
  reused rather than reinvented.
- Buckets, all structural: `track_duplicate` (identical entry-set hash), `exact_duplicate` (normalized-body
  hash within a track), `near_duplicate` (5-gram Jaccard, **review only**), `claim_without_edge`,
  `supersedes_unresolved`, `slot_multi_active`, `lifecycle_blind`.
- **Identity is `(st_dev, st_ino)`, not path** (corrected 2026-11-04): `dsh-memory-evolve` resolves cwd
  aliases by symlinking the project directory, so one track is reachable through two names. An earlier pass
  counted those aliases as duplicates and reported 31.3% "redundancy" that did not exist; the alias groups are
  now reported under `aliases` and excluded from `track_duplicate` (a real copy, i.e. a distinct inode, still
  fires — covered by a negative control). Corrected measurement at 2026-11-04: **122 tracks / 5,227 entries**
  (+14 alias paths), **2** true duplicates (0.04%), 136 prose claims with no mechanical edge, 44 unmarked
  tracks, **addressability 2.9%**, **validity coverage 0.06%**, 5 slots, and an injected face of
  **25 tracks / 845 entries / 883 KB**. The global track has **0** slots, so its
  `sameSlotMultiActive = 0` is an empty-denominator zero and must not be read as health.
- `scripts/hygiene_cleanup.py` is **P1a**: it turns the scan into a decision-ready plan
  (`plans/<plan_id>.json`), still **read-only**. `plan_id` is content-addressed (rules + corpus byte hash +
  canonical actions, no time window), so a replay is idempotent and any corpus edit invalidates the old plan.
  The plan has three parts with different authority: `actions` (entry-scoped, mechanically decidable),
  `proposals.dedupe_track` (14 groups today; needs a decision on which directory survives) and
  `proposals.review` (text-similarity candidates, never auto-applied). `daily/*` never enters `actions`
  because a day's log is an evidence surface. Measured 2026-11-04 (corrected identity): **actions 0**,
  **dedupe 0 groups** (the 14 groups are symlink aliases, not copies), review 183 — i.e. under the current
  rules *nothing* in the corpus may be executed without a human decision.
- `scripts/hygiene_verify.py` implements **accuracy by scenario** (user rule, 2026-11-04):
  T1 = a filesystem assertion a machine can settle (path, optional `:line`) → `confirmed` / `refuted` /
  `unknown`; T2 = a change-claim with no checkable assertion → cross-review; T3 = subjective → human sample.
  `report` prints the weekly split plus a reproducible sample (`seed = sha256(week|size)`; `refuted` is never
  sampled, and 5 `confirmed` are sampled as a control so a broken verifier shows up as wrong controls).
  Measured 2026-11-04 on 5,242 entries: **confirmed 486 (9.3%) · refuted 181 (3.5%) · unknown 310 (5.9%) ·
  T2 277 · T3 3,988 (76.1%)** — so only 12.8% is machine-decidable and 76% is not, which is why write-side
  quality plus sampling, not automatic cleanup, is the main lever. `unknown ≠ refuted` is enforced three ways:
  a foreign root (`/root/…`, `C:\…` — the store mixes M1 and M3 memories under one user name), an ephemeral
  path (`/tmp`, `/var/folders`), or a **missing parent** all yield `unknown`; only "the tree exists, the file
  does not" yields `refuted(stale_path)`.
- **T2 judge selection (measured 2026-11-04, not assumed)**: `codex` 0.166.0 costs 27,166 tokens and 41.9 s
  for a two-character reply and produces schema-constrained JSON (`--output-schema`); `kimi` 2.4.1 answers the
  same judge prompt in 12.3 s and prints a version banner plus reasoning that must be stripped. Decision:
  kimi is the first-pass judge (batched 20 per call, strict JSON extraction, no guessing on parse failure),
  codex is the audit/disagreement arm (schema output, only on `supersede*` verdicts and a 10% sample of
  `independent`), and neither writes anything. The same run also proved the *question* was underspecified:
  both models said `supersede` where only one clause of a broad entry was superseded, so the verdict set gains
  `supersede_clause` and entry-level `deprecate` may never come straight from a T2 verdict.
- **T2 review cards** (`hygiene_cleanup.py plan --claims [--cards FILE]`, read-only): each card pairs a claim
  with its likely target and asks a human for one of four answers (`supersede_entry` / `supersede_clause` /
  `independent` / `unclear`). Measured 2026-11-04: 329 durable claims → 189 excluded as `daily/` evidence →
  **305 with no referent (counted, never judged)** → **24 cards** (13 positional, 11 quoted). Precision came
  from three gates rather than more matching: a span must look like a name (no `@ { } / \`` , not hex), sit
  within 40 chars of the claim word, and appear in **at most two** entries (`df ≤ 2`). Without them the first
  pass produced 69 cards whose targets included `…@im.wechat` and `{{DSH_SCHED_DELIVERY_KEY}}`.
- **Answering the cards** is a first-class surface, not an export: `--compact` prints two lines per card for an
  in-chat reply (`c1=1`), `--answers FILE` ingests those answers (an unknown card id or choice exits 2 and names
  the line — a silently dropped answer is a lost decision), and the result is two artefacts that still write
  nothing: an append-only `answers-<plan_id>.jsonl` and `proposals-<plan_id>.json` (edges only for answers 1/2,
  carrying `granularity` and `id_backfill_required`). A markdown dump alone was not a review surface.
  Cards are **clause-level, not entry-level** (2026-11-04): 19 of 21 cards' older entries and 20 of 21 newer ones
  contain ≥3 items, i.e. they are process logs, where "does the whole entry get superseded?" has no answer. A card
  is now one shared structural subject (path > endpoint > version > backticked token > CONST_LIKE > 「name」) plus
  a window of each of the two clauses; pairs with no shared subject are counted (`unresolved_no_shared_subject`)
  and never shown. The four answers read as questions (`1 新的是当前 / 2 旧的仍有效（新条目可能写错） / 3 两件不同
 的事 / 4 看不出`), answer 2 emits `flag_contradiction` instead of nothing, and **`supersede_entry` is no longer
  offered** — one clause verdict must never retire a whole entry.
- `--html FILE` renders a **single-file offline questionnaire** (cards embedded, no fetch, no external assets):
  one card at a time, keys 1–4 record and advance, ←/→ navigate, `u` undoes, `s` skips, a progress dialog
  jumps by card, answers autosave to `localStorage` keyed by plan id, and export produces exactly the
  `c1=1` text that `--answers` accepts. Verified in a real browser (Chrome via Playwright): 25 cards render,
  no console errors, pressing 1 then 2 yields `c1=1\nc2=2`, and the summary lists all 25 rows.
- **Not implemented, deliberately**: the writer bridge (P1b — the corpus belongs to `dsh-memory-evolve`,
  which owns `<dir>/.memory.lock` and the `[id:…]` vocabulary; a Python writer would be a second lock and a
  second mark format), any scheduled job, the topology layer, and any decay score. The design forbids automatic deletion, in-place rewriting of old text, and using text
  similarity as a verdict; see `docs/design/memory-hygiene-and-consolidation.md` §2/§5/§6.

## Writable Ledger And Injection (2026-11-14 → 2026-11-16)

- **Injection moved to los-memory** (2026-11-14): the DSH plugin `dsh-memory-inject` registers `systemPrompt.context`
  named `memory:snapshot` from `python3 -m memory_tool mem snapshot --json --summary-chars 80`; evolve's
  `injectMemory` is `false`. Evidence surface: `~/.dsh/memory-inject/renders-YYYY-MM.jsonl` (`mode=inject` rows only).
  Measured 2026-11-16: 619 inject renders across 46 sessions, all `ok`; latest render 82.2k chars
  (key 46,392×465 / memory 34,798×342 / user 571×5) against `maxChars=100000`, `truncated=0`.
- **The ledger is a mirror, not the writer**: evolve still owns `~/.dsh/memories`; the launchd job
  `com.echerlos.los-memory-import` runs `mem import-evolve` hourly. units **6,980**
  (daily 2,927 / project 2,888 / key 816 / memory 344 / user 5), `origin=import:evolve` 6,974 + `origin=cli` 6.
  Re-running the importer is idempotent (`created: 0`).
- **Route decided 2026-11-16**: dual-write first (import cadence 300 s, no reverse writes), fill the los-memory gaps,
  then cut over. `docs/design/evolve-replacement-plan.md` **§7** is the only operative statement: dual-write contract,
  the 7 observability criteria, the gap list and the 7-condition cutover gate. Do not treat P2/P3 status lines in that
  file's older sections as current — §7 supersedes them.
- **Known gaps at 2026-11-16** (details in §7.5): injection's `expand` handle does not resolve `unit_<12hex>` ids;
  `cwd` alias canonicalization is missing in this repo (evolve has it); archive files (`KEY-archive.md` etc.) are not
  imported; semantic retrieval is not wired to the ledger at all.

## Current Documentation Rule

- The proposed cross-device service is described in `docs/design/memory-service-architecture.md`, `memory-retrieval-pipeline.md`, and `memory-roadmap.md`. These do not mean authenticated HTTP writes, learned vector search, graph extraction, or NAS34 deployment are implemented.

- Use this file and `README.md` for current behavior
- Use `docs/manuals/VPSAGENTWEB_WRITEBACK_CONTRACT.md` for the current controlled writeback contract
- Use `TODO.md` for the live follow-up list and deferred scope
- Treat implementation plans, architecture reviews, child-session notes, and reports as historical or planning material unless they explicitly say they are current
