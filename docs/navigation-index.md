# Detailed Navigation & Symbol Index

> Документ детального роутинга по проекту. Загружается агентом только при необходимости глубокого поиска по кодовой базе (сохраняет контекст `AGENTS.md` компактным).
> Обновляется агентом по мере развития проекта или через `powershell scripts/generate-code-map.ps1`.

## Карта модулей и ответственности

| Модуль / Каталог | Назначение | Ключевые файлы / Символы |
|---|---|---|
| `src/core/` | Ядро бизнес-логики и доменные сущности | `src/core/` (типы, интерфейсы, сервисы) |
| `src/api/` | Маршруты API, контроллеры и middleware | `src/api/` (роуты, обработчики) |
| `src/config/` | Конфигурация приложения и окружения | `src/config/` (валидация env, константы) |
| `tests/` | Модульные и интеграционные тесты | `tests/unit/`, `tests/integration/` |
| `scripts/` | Автоматизация, миграции и сиды | `scripts/` |
| `tools/agentdb/` | Вендорный MCP-сервер долгосрочной памяти (5 тулов: search/store/status/list/get) | `tools/agentdb/server.py`, `tools/agentdb/requirements.txt`, `tools/agentdb/mcp.json` |
| `tools/coord/` и `plugins/opencode/coord.ts` | Задачи, события и интеграция Coord с OpenCode | [Спецификация](plans/coord-opencode.md), [очередь работ и приёмка](plans/coord-opencode-rollout.md), [план развития команды](plans/coord-team.md) |

## Ключевые интерфейсы и типы
<!-- Фиксируйте главные доменные модели и контракты здесь для быстрого поиска без чтения исходников -->
- `AppConfig`: Центральная конфигурация окружения и портов.
- `DatabaseClient`: Подключение к базе данных и управление транзакциями.

## Рекомендации для агентов
1. Для детального исследования используйте `codebase-memory-mcp` (`codebase-memory-mcp_search_graph`, `codebase-memory-mcp_trace_path`).
2. При добавлении новых крупных подсистем вносите их в таблицу выше.

## Руководства и Плагины
- [Free Usage Tracker Plugin](guides/free-usage-tracker.md) - Футер фактического расхода токенов в ответах OpenCode.
