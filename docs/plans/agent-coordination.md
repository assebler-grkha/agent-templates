# План: система координации агентов `coord`

Статус: архив первоначального плана. Новая разработка Coord ведётся по [спецификации для OpenCode](coord-opencode.md) и [очереди работ](coord-opencode-rollout.md).
Дата: 2026-10-27.
Область: OpenCode Desktop, Codex Desktop, любые MCP-клиенты.

## 1. Задача

Дать агентам разных сессий и разных приложений общий язык для:

- регистрации и присутствия;
- сообщений и handoff;
- задач с атомарным захватом и lease;
- блокировок файлов/ресурсов;
- одобрений человеком;
- аудита и сводки в AgentDB.

Человек не работает в терминале. Настройка идёт диалогом в чате, решения — в локальной веб-панели.

## 2. Ключевое решение

Одна общая база AgentDB + один демон-брокер + MCP + адаптеры приложений.

```
OpenCode Desktop --plugin--+
Codex Desktop ------MCP----+--> coordd (127.0.0.1:7317) --> AgentDB SQLite
Other MCP clients ---MCP----+      single writer             coord_* + documents
Human --------------browser-+
```

`coord_*` — каноническое состояние с транзакциями. В `documents` пишется только сводка
`coord-board:<workspace>` (<= 8 КБ) и карточки завершённых задач. Существующие
`documents` и `agentdb_config` не меняются.

## 3. Путь к базе

Принято: сделать общий путь явным.

- `COORD_DB` > `AGENTDB_PATH` > `OPENCODE_AGENTDB_PATH` > существующий
  `%USERPROFILE%\.opencode-mcp\pathfinder-app\.agentdb\pathfinder.db` >
  `%USERPROFILE%\.agent-templates\agentdb\memory.db`.
- В конфигах обоих приложений явно задаётся `AGENTDB_PATH` (и `COORD_DB`) на один
  и тот же файл.
- Перед созданием `coord_*` делается резервная копия
  `<db>.coord-backup-<timestamp>`.
- `coord doctor` проверяет: файл существует, WAL включён, схема на месте, OpenCode
  и Codex указывают на тот же путь.

## 4. Таблицы

| Таблица | Назначение |
|---|---|
| `coord_agents` | `agent_id`, workspace, app, session, role, capabilities, heartbeat |
| `coord_tasks` | задача, статус, owner, lease, версия, зависимости, риск |
| `coord_messages` | сообщения, `seq`, thread, hop_count, idempotency |
| `coord_deliveries` | доставка и ack по агентам |
| `coord_locks` | ресурс, owner, fencing_token, expiry |
| `coord_events` | журнал для SSE и аудита |
| `coord_approvals` | запросы человеку, nonce, TTL, решение |
| `coord_meta` | версия схемы, политика, хэш политики |

Атомарный захват задачи:

```sql
BEGIN IMMEDIATE;
UPDATE coord_tasks
SET owner=?, status='claimed', lease_until=?, version=version+1, updated_at=?
WHERE task_id=? AND status='todo' AND version=?;
-- changes() == 1
INSERT INTO coord_events(...);
COMMIT;
```

Второй претендент получает `409` и версию для повтора.

## 5. `coordd`

Python 3 stdlib: `sqlite3`, `http.server`, `threading`, `webbrowser`.

- `127.0.0.1:7317`, WAL, `busy_timeout=5000`.
- Токен и pid в `~/.agent-templates/coord/runtime.json` (0600).
- Запуск по требованию из MCP-шима, `pythonw.exe` без консоли, single instance по порту.
- Тикер: lease, locks, approvals TTL, дебаунс сводки.
- `coord doctor` для диагностики.
- Агентский токен не даёт доступа к решению одобрений и применению политики.

HTTP: `/register`, `/heartbeat`, `/send`, `/inbox?wait=25`, `/ack`, `/events` (SSE),
`/task/*`, `/lock`, `/unlock`, `/check`, `/approval/*`, `/api/board`, `/api/approvals`,
`/api/policy`, `/api/events`.

## 6. MCP `coord`

FastMCP stdio, проксирует демону:

`coord_register`, `coord_heartbeat`, `coord_who`, `coord_status`,
`coord_send`, `coord_inbox`, `coord_ack`, `coord_wait`,
`coord_task_create`, `coord_task_claim`, `coord_task_update`, `coord_task_complete`,
`coord_handoff`, `coord_lock`, `coord_unlock`, `coord_check`,
`coord_approval_request`, `coord_events`, `coord_panel_url`.

Правила в описаниях и MCP-instructions:

- в начале хода — `coord_inbox`;
- перед правкой — `coord_check` или `coord_lock`;
- завершение — `coord_task_complete` + `coord_handoff`;
- `notify` не требует ответа;
- агент не одобряет сам себя;
- `hop_count > 3` отклоняется.

## 7. Адаптеры

### OpenCode Desktop

Плагин `plugins/opencode/coord.ts`:

1. Регистрирует сессию, кладёт `agent_id` в system prompt.
2. В `tool.execute.before` подставляет `agent_id` в `coord_*` и вызывает `/check`
   перед edit/write/patch.
3. Держит SSE. Если сессия `idle` — `session.prompt` с synthetic text part;
   если `busy` — очередь до `session.idle`.
4. Heartbeat каждые 15 с.
5. Решение по одобрению будит сессию тем же способом.

### Codex Desktop

У Codex нет внешнего хука пробуждения. Работаем так:

1. `AGENTS.md` требует в начале диалога вызвать `coord_register` и `coord_inbox`.
2. `coord_wait` до 25 с — ожидание сообщения внутри текущего хода.
3. Панель показывает уведомление. Кнопка «Открыть в Codex» открывает
   `codex://new?prompt=<handoff>&path=<workspace>`: текст уже в поле ввода,
   человек нажимает Enter. Автоотправки нет.
4. `notify` Codex не перезаписывается: обёртка сначала вызывает существующий
   `codex-computer-use.exe turn-ended`, затем свой хук и не блокирует завершение хода.
5. `CODEX_THREAD_ID` доступен shell, но не stdio-MCP; точный deep link в существующий
   тред — только если ID зарегистрирован вручную.

Итог: Codex — полноценный участник, но человек остаётся кнопкой пробуждения.

### Другие MCP-клиенты

`coord_inbox` / `coord_wait` + явная регистрация. Без нативного push.

## 8. Политика и одобрения

Первый запуск — диалог в чате: 5 вопросов, черновик `coord.json`, активация одним
кликом в панели. Хэш политики хранится; изменение требует повторного одобрения.

```json
{
  "autonomy": "workspace",
  "allow": ["read", "edit:workspace", "test", "git:commit"],
  "ask": ["git:push", "delete", "network", "outside_workspace"],
  "deny": ["secrets:read"],
  "approval_ttl_s": 900,
  "on_timeout": "deny"
}
```

Действие вне `allow` -> `coord_approval_request` -> панель -> ожидание.
Одобрено — одноразовый токен; отказ/таймаут — агент останавливается.
Решение принимает только панель (cookie + nonce), не агентский токен.

## 9. Безопасность и защита от циклов

- Только loopback, случайный токен, `HttpOnly; SameSite=Strict`, проверка `Origin`, CSP.
- Locks advisory: плагин проверяет edit/write/patch; произвольный bash не гарантируется.
- `hop_count <= 3`, `notify` без ответа, 20 сообщений/мин на агента, `idempotency_key`.
- Задача высокого риска не выдаётся без политики.
- Все мутации пишут `coord_events`.

## 10. Файлы

```
tools/coord/schema.sql
tools/coord/core.py
tools/coord/coordd.py
tools/coord/coord_mcp.py
tools/coord/cli.py
tools/coord/panel/index.html
tools/coord/panel/app.js
tools/coord/panel/style.css
tools/coord/tests/test_core.py
plugins/opencode/coord.ts
scripts/install-coord.ps1
scripts/coord-codex-notify.ps1
docs/specs/agent-coordination.md
docs/decisions/0002-agent-coordination.md
rules/modules/agent-coordination.md
```

## 11. Этапы

### P0 — ядро + минимальная панель

Схема, `core.py`, `coordd`, MCP, CLI, `doctor`, backup, тесты, панель с policy
bootstrap и approvals.

Критерии:

- два параллельных claim -> ровно один победитель;
- повторный `send` с тем же idempotency key не дублируется;
- чужой lock -> `409`;
- истёкший lease возвращает задачу;
- `agentdb_get("coord-board:...")` читается;
- backup создан.

### P1 — OpenCode + Codex

Плагин, подстановка `agent_id`, SSE, lock guard, heartbeat; MCP в Codex,
notify-обёртка, AGENTS.md-инструкция, явный `AGENTDB_PATH`.

Критерии:

- idle-сессия OpenCode просыпается <= 2 с;
- busy — получает после `session.idle`;
- Codex видит inbox и отвечает через MCP;
- правка чужого lock блокируется;
- два OpenCode-сеанса не путают `agent_id`.

### P2 — панель и уведомления

Board, policy diff, открытие вкладки при одобрении, звук, `sim.py` на 5–10 агентов.

Критерии:

- действие вне политики висит в панели;
- approve/deny/timeout работают;
- агент не может self-approve;
- 100 сообщений без дублей и циклов.

### P3 — V2 и полировка

Адаптер V2 (`ctx.session.prompt`, `delivery: steer|queue`), RPC-события, метрики,
ротация логов, опциональный tray/toast.

## 12. Риски

| Риск | Мера |
|---|---|
| База принадлежит pathfinder-app | backup, `doctor`, явный путь |
| AgentDB-сервер не ожидает WAL | тест конкурентности, `busy_timeout` |
| Synthetic-часть не доходит до модели | проверить в P1, fallback на текст |
| Codex не будится | inbox + deep link с ручным Enter |
| Locks не покрывают bash | документировать, approval для критичного |
| API плагинов меняется | адаптер изолирован, версии зафиксированы |
| Много одобрений | политика, «approve once», TTL |

## 12.1 Обновление: хуки Codex

Плагин Codex (`plugins/codex-marketplace/plugins/coord/.codex-plugin/plugin.json`) использует хуки `Stop`, `Interrupt`, `SubagentStop`, вызывая `coord.coord_turn_ended`. Это регистрирует/обновляет Codex-агента по session id и возвращает число ожидающих сообщений, не перезаписывая занятый массив `notify`.

## 13. Не входит в v1

- мультимашинность и сетевая аутентификация;
- вставка в середину активного хода OpenCode V1;
- автоматическое разрешение merge-конфликтов;
- замена git;
- дашборд шире одной панели.
