# los-memory v2.0.0

Local SQLite memory tool for Codex and Claude Code workflows.

## Nowledge dual-track validation (2026-09-26, reviewed 2026-10-07)

Nowledge remains the primary memory service. An isolated M3 shadow mirrors canonical durable memories and exposes read-only SSH MCP tools to Kimi, Codex and Grok. Existing local profiles remain independent.

- [Design and migration gates](docs/design/dual-track-memory.md)
- [Deployment, usage and rollback](docs/manuals/SHADOW_MEMORY.md)
- [Validation evidence](docs/reports/2026-09-26-dual-track.md)

Progress against the replacement goal, gap list and work packages:

- [Nowledge replacement readiness review (2026-10-07)](docs/design/nowledge-replacement-readiness.md)
- [Formal 14-day shadow operation report (2026-10-10)](docs/reports/2026-10-10-shadow-14day-formal.md)
- [Project status audit and TODO map (2026-10-10)](docs/reports/2026-10-10-status-audit-and-todo-map.md)
- [Full-chain status review and optimization (2026-10-14)](docs/reports/2026-10-14-status-review-and-optimization.md)
- [B0 ruler, main-store ranking defect and frozen baseline (2026-10-21)](docs/reports/2026-10-21-b0-ruler-and-baseline.md)
- [B1 record contract: coverage definition and reasons (2026-10-21)](docs/reports/2026-10-21-b1-record-contract.md)
- [B2 step 1: embedding model selection (2026-10-21)](docs/reports/2026-10-21-b2-model-selection.md)
- [B2 step 2: hybrid retrieval at production scale — gate red (2026-11-29)](docs/reports/2026-11-29-b2-step2-hybrid.md)
- [B2a rerank / query expansion — gain, still below 0.50 (2026-12-09)](docs/reports/2026-12-09-b2a-rerank-query-expansion.md)
- [Replacement readiness scorecard — B0–B7 at a glance (2026-11-29)](docs/reports/2026-11-29-replacement-readiness-scorecard.md)
- [Operation report and alerting](docs/reports/2026-10-07-shadow-operation-report.md)
- [Off-host encrypted backup and restore drill](docs/reports/2026-10-07-offhost-backup.md)
- [Client retrieval evidence](docs/reports/2026-10-07-client-retrieval-evidence.md)
- [Source API increment probe](docs/reports/2026-10-07-source-api-increment.md)
- [Thread coverage probe](docs/reports/2026-10-07-thread-coverage.md)

The next service iteration is documented, not yet implemented:

- [Cross-device / provider / agent / model / project architecture](docs/design/memory-service-architecture.md)
- [Ingestion, vector and temporal-graph retrieval](docs/design/memory-retrieval-pipeline.md)
- [Phased goals and acceptance gates](docs/design/memory-roadmap.md)
- [P2 write-path minimal design review](docs/design/p2-write-path-minimal-loop.md)
- [Replacement batches B0–B7 (2026-10-21)](docs/design/nowledge-replacement-batches.md) — 尺子、记录契约、语义召回、写入运行时、总结、清理、读/写切换
- [Memory hygiene and consolidation (2026-11-03)](docs/design/memory-hygiene-and-consolidation.md) — 定期整理 / 退役 / 更新：判据库、计划-执行-回退、拓扑与节律（P0 扫描 + P1a 计划器已实现，写者未接）
- [Memory hygiene baseline (2026-11-03)](docs/reports/2026-11-03-memory-hygiene-baseline.md) — 语料实测；其"31.3% 轨道重复"已于 2026-11-04 更正为别名
- [Accuracy and reachability analysis (2026-11-04)](docs/reports/2026-11-04-memory-accuracy-and-reachability-analysis.md) — 两个目标的形式化、理论选型与处理顺序（含对基线的更正）
- [Memory tools and storage research](docs/reports/2026-09-26-memory-landscape.md)

## Architecture (v2.0.0+)

```
┌─────────────────────────────────────────────────────────┐
│  Core (稳定, 完整兼容)                                    │
│  observation, session, checkpoint, feedback, link       │
├─────────────────────────────────────────────────────────┤
│  Extensions (实验性, 可禁用)                               │
│  incident, recovery, knowledge, attribution [EXT]       │
├─────────────────────────────────────────────────────────┤
│  Migrating (12个月移除)                                   │
│  approval [DEPRECATED] → VPS Agent Web                  │
└─────────────────────────────────────────────────────────┘
```

**核心能力** (始终启用, 向后兼容):
- Durable memory records (`add`, `ingest`)
- Record maintenance (`edit`, `delete`)
- Fast retrieval (`search`, `timeline`, `get`, `list`)
- Session & Checkpoint management
- Feedback & linking

**扩展能力** (默认启用, 可禁用):
- Incident/Recovery management (`incident`, `recovery`)
- Knowledge base (`knowledge`)
- Attribution analysis (`attribution`)

**管理扩展**:
```bash
# 列出扩展
los-memory admin extensions list

# 禁用扩展
export MEMORY_DISABLE_EXTENSIONS="incident,recovery"
```

详见 [EXTENSIONS.md](docs/EXTENSIONS.md)

## Agent profiles
Use separate default databases by profile:

- `codex`: `~/.codex_memory/memory.db`
- `claude`: `~/.claude_memory/memory.db`
- `shared`: `~/.local/share/llm-memory/memory.db`

You can set a default profile:

```bash
export MEMORY_PROFILE=codex
```

Or override with `--profile` / `--db` on each command.

## Quick start

### v2.0.0+ CLI (推荐)
```bash
# 初始化
los-memory --profile codex init

# 添加观察记录
los-memory observation add --title "First note" --summary "Hello"
los-memory observation add --title "API设计决策" --summary "使用REST而非GraphQL"

# 检索
los-memory memory search "hello"
los-memory memory search "hello" --metadata-filter '{"tenant_id":"tenant-a"}'
los-memory memory list --limit 10
los-memory memory get 1

# 编辑和删除
los-memory observation edit --id 1 --summary "Hello updated"
los-memory observation delete 1 --dry-run

# 批量写入
printf '%s' '{"items":[{"title":"Bulk note","summary":"Created from stdin JSON"}]}' | \
los-memory observation bulk --input @-

# 会话和检查点
los-memory session start --summary "Sprint planning"
los-memory checkpoint create --name "before-refactor"

# 管理
los-memory admin doctor
los-memory admin extensions list
```

### 传统 CLI (向后兼容)
```bash
python3 memory_tool/memory_tool.py --profile codex init
python3 memory_tool/memory_tool.py --profile codex observation add --title "First note" --summary "Hello" --auto-tags
python3 memory_tool/memory_tool.py --profile codex observation edit --id 1 --summary "Hello updated"
python3 memory_tool/memory_tool.py --profile codex memory search "hello"
python3 memory_tool/memory_tool.py --profile codex observation delete "1" --dry-run
```

## Viewer
```bash
python3 -m memory_tool.viewer --profile codex
python3 -m memory_tool.viewer --profile claude --auth-token "mytoken"
```

If using `--auth-token`, open with `?token=...` or send `Authorization: Bearer ...`.

## Export
```bash
python3 -m memory_tool --profile codex memory export --format json --output export.json
python3 -m memory_tool --profile claude memory export --format csv --output export.csv
```

## General memory usage guide
See `docs/manuals/GENERAL_MEMORY.md` for practical workflows, cleanup strategy, and management commands.

## Current implemented state
See `docs/current/CURRENT_STATE.md` for the current implemented command surface, testing notes, and architecture status.
Historical `memory_tool.core.*` imports are compatibility shims; new development should use the top-level `memory_tool.*` modules.
Recent hardening also means active sessions are scoped to the current database path, and `los-memory admin doctor` now runs read-only diagnostics without creating a missing SQLite file.
Current controlled writeback integrations should also use `docs/manuals/VPSAGENTWEB_WRITEBACK_CONTRACT.md` for the metadata contract, feedback metadata, and `--profile` boundary.
The current stable smoke contract for upstream runtime verification is `review apply --file ... --dry-run`, `admin manage stats`, and `observation delete --dry-run`.
See `TODO.md` for the remaining local, external, and deferred follow-ups.

## CI coverage
- Targeted Ruff checks cover maintained CLI/doctor/session surfaces
- Docs command lint validates command examples under `docs/`
- CLI contract tests lock structured output and exit-code behavior
- Unit, selected integration smoke, hub-lite integration, approval migration E2E, BDD smoke, and adapter grouped-command runtime checks run in CI

## Codex / Claude install and usage
See `docs/manuals/CODEX_CLAUDE_INSTALL.md` for setup and daily usage from each assistant.

## AI Agent usage guide
See `docs/manuals/AI_USAGE_GUIDE.md` for comprehensive guidance on how AI agents should use this tool effectively, including best practices, workflows, and examples.

## Makefile shortcuts
```bash
make help
make init-codex
make init-claude
make stats PROFILE=codex
make smoke-contract
```

## Latency benchmark
```bash
python3 memory_tool/benchmark.py --iterations 20
```

## Skill layout
- `skills/memory-retrieval/` contains retrieval guidance and references.
