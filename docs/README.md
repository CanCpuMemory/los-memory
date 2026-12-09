# Docs Index

This repository separates documentation by usage instead of keeping every note at the top level.

## Current

- `docs/current/`: current implemented behavior and operational truth sources
- Top-level `docs/*.md`: active guides, architecture notes, and operator-facing references still in use
- Plan/review documents kept at the top level must carry a status note that points back to `README.md` and `docs/current/CURRENT_STATE.md`

## Design

- [Memory service architecture](design/memory-service-architecture.md): proposed identities, scopes, APIs, consistency and topology
- [Recording and retrieval pipeline](design/memory-retrieval-pipeline.md): proposed full-text, vector, temporal graph and context assembly
- [Phased optimization roadmap](design/memory-roadmap.md): P0–P6 goals, quality/resource gates and rollback
- [Nowledge replacement readiness review (2026-10-07)](design/nowledge-replacement-readiness.md): executed-state evidence, gap list G1–G12, work packages W-00–W-11
- [P2 write-path minimal design review](design/p2-write-path-minimal-loop.md): identity/event/revision/retraction/outbox contracts and the negative test list (design only)
- [M1 writable ledger (2026-11-13)](design/m1-writable-ledger.md): the implemented write runtime — `service.sqlite3` schema, `los-memory mem` CLI (0/1/2 exit codes), evolve corpus importer and search; no injection surface, no cutover yet
- [B3 write runtime, first increment (2026-12-09)](design/b3-write-runtime-increment.md): idempotency keys and 409, receipt stages + projection outbox, retract/tombstone/erasure replay, N1–N11 at the SQLite layer, and a real DSH client write→search loop on an isolated ledger
- [Admission & conflict policy (2026-11-14)](design/admission-and-conflict-policy.md)
- [evolve → los-memory replacement plan (P0–P5)](design/evolve-replacement-plan.md)：阶段状态，以及 2026-11-16 起执行的「先双写 → 补缺口 → 切换门」路线（**§7 是当前唯一执行口径**）：写入自由、只有 slot/重复/显式 supersede 这几类结构化冲突才判；裁决只看（权威阶梯, 事件时间），唯一需要人的是「同权威+同事件时间+不同正文」；`mem conflicts` / `mem resolve` 是它的运维面
- [P2-01 contract layer](design/p2-01-contract-layer.md): delivered versioned schema, receipt semantics, identity/authorization model and the N1-N11 negative tests (contract layer only, no runtime, zero blast radius)
- [Upstream memory tool research](reports/2026-09-26-memory-landscape.md): verified source links and adoption boundaries

- [Dual-track memory and migration gates](design/dual-track-memory.md)
- [Shadow operation manual](manuals/SHADOW_MEMORY.md)
- [Shadow invocation policy and read-path rollover](manuals/SHADOW_INVOCATION_POLICY.md)
- [2026-09-26 validation](reports/2026-09-26-dual-track.md)
- [2026-09-26 resource assessment: M3 and NAS34](reports/2026-09-26-resource-assessment.md)
- [2026-10-07 operation report and alerting](reports/2026-10-07-shadow-operation-report.md)
- [2026-10-07 off-host backup and restore drill](reports/2026-10-07-offhost-backup.md)
- [2026-10-07 client retrieval evidence](reports/2026-10-07-client-retrieval-evidence.md)
- [2026-10-07 source API increment probe](reports/2026-10-07-source-api-increment.md)
- [2026-10-07 thread coverage probe](reports/2026-10-07-thread-coverage.md)
- [2026-10-07 P0 evaluation baseline (shadow vs Nowledge)](reports/2026-10-07-eval-baseline.md)
- [2026-10-21 B0 ruler, main-store ranking defect and frozen baseline](reports/2026-10-21-b0-ruler-and-baseline.md)
- [2026-10-21 B1 record contract: one coverage definition, attributable reasons](reports/2026-10-21-b1-record-contract.md)
- [2026-10-21 B2 step 1: embedding model selection (e5-small wins, chunking hurts)](reports/2026-10-21-b2-model-selection.md)
- [2026-10-07 delivery record (branch / tag / release↔commit)](reports/2026-10-07-delivery.md)

- `docs/design/`: forward-looking design documents, interface proposals, and design-review artifacts
- Broad adoption posture documents that do not describe the current implemented state also belong in `docs/design/`

## Run Artifacts

- `docs/reports/`: generated or session-specific reports that support audits and reviews
- `docs/manuals/`: operator runbooks, setup guides, integration guides, active checklists, and usage guides that are still intended for active use
- `docs/templates/`: reusable templates referenced by manuals and scripts

## Archive

- `docs/archive/`: historical implementation notes, child-session logs, and superseded summaries

When adding new docs:
- Put current behavior in `docs/current/` or a stable top-level guide.
- Put designs and proposals in `docs/design/`.
- Put timestamped session output in `docs/reports/` or `docs/archive/`.
