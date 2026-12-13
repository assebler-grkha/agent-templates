<!-- ZONE: IMMUTABLE: START -->
# Project Rules: Agent templates

Inherits: global user_rules (3-Tier Search, No Greedy Reads, YAGNI, Aislop)

## Project Stack & Constraints
- Stack: TypeScript/Node
- Constraints: Strict typing, standard library first, no any.
- Debt Markers: Mark all temporary mocks, stubs, and hardcode with 'AGENT:MOCK', 'AGENT:STUB', 'AGENT:HARDCODE'. Unmarked debt fails 'aislop scan'.
<!-- ZONE: IMMUTABLE: END -->

<!-- ZONE: INDEX_POINTERS: START -->
## Deep Routing & Indexes
- Detailed Symbol & File Map: [docs/navigation-index.md](docs/navigation-index.md)
- Operational Notes & Decisions: [docs/notes-index.md](docs/notes-index.md)
- Debt Registry Query: `rg "AGENT:(MOCK|STUB|HARDCODE)"`
- AgentDB Domain: `Agent templates` (query via agentdb_search with `domain` filter)
<!-- ZONE: INDEX_POINTERS: END -->

<!-- ZONE: DYNAMIC: NAVIGATION: START -->
## Core Entry Points (Top 5-8)
- Coordination system: docs/plans/agent-coordination.md
- Coordination rules: rules/modules/agent-coordination.md
- Entrypoint: src/index.ts
- Configuration: config/
- API Routes: src/api/
- Data Schemas: src/models/
<!-- ZONE: DYNAMIC: NAVIGATION: END -->

<!-- ZONE: DYNAMIC: GOTCHAS: START -->
## Project Gotchas (Max 5, FIFO Rotation)
- [2026-09-23] Проект инициализирован. Тесты: `pnpm vitest run` внутри `tools/aislop`; корневого тест-раннера нет.
<!-- ZONE: DYNAMIC: GOTCHAS: END -->

<!-- ZONE: DYNAMIC: FOCUS: START -->
## Current Focus
- Начальная настройка архитектуры и компонентов проекта.
<!-- ZONE: DYNAMIC: FOCUS: END -->
