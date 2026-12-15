# OpenCode 2.5.1 config probe

Дата: 2026-12-15. CLI: `opencode v2.5.1`. Изолированный временный профиль, рабочий профиль пользователя не изменялся.

## Как воспроизвести

```powershell
python -B tools/coord/tests/opencode_config_probe.py `
  --opencode "C:/Users/Gregory/AppData/Local/Programs/@opencode-aidesktop/resources/opencode-cli.exe" `
  --output tools/coord/tests/opencode-2.5.1-config-probe-result.json
```

Скрипт создаёт временный `USERPROFILE`/`XDG_CONFIG_HOME`/`OPENCODE_CONFIG_DIR`, пишет `opencode.json` и `opencode.jsonc`, запускает `opencode serve` на свободном порту и подключает временный плагин, который по событию `session.created` вызывает `ctx.agent.reload()` и пишет маркер. Полный сырой результат — в `opencode-2.5.1-config-probe-result.json`.

## Наблюдения

| Проверка | Наблюдение |
| --- | --- |
| Приоритет `opencode.jsonc` vs `opencode.json` | Оба файла загружены как отдельные источники; для одного и того же ключа `agents.probe-jsonc` действует версия из `opencode.jsonc`: `system: "from-jsonc"`, `mode: "primary"`, хотя в `opencode.json` для него заданы `system: "from-json-wins"`, `mode: "subagent"`. Итог: **`opencode.jsonc` приоритетнее `opencode.json`**. |
| JSONC с комментариями и висячей запятой | `opencode.jsonc` с `//`, `/* */` и trailing comma разобран: документ присутствует в `GET /api/config` с агентом `probe-jsonc`, агент появляется после reload. |
| Config-only агент `agents.<id>` с `system` | До reload список `GET /api/agent` содержит только встроенные агенты, но `POST /api/session` с `agent: "probe-jsonc"` уже принимает его. После `ctx.agent.reload()` `probe-jsonc` есть в `GET /api/agent`: `system: "from-jsonc"`, `mode: "primary"`; `POST /api/session/<id>/agent` переключает сессию на него. |
| `ctx.agent.reload()` без рестарта | В тот же процесс `opencode serve` дописан в `opencode.jsonc` агент `probe-added` (с сохранением комментариев). После `ctx.agent.reload()` по `session.created` агент появился в `GET /api/agent`, `switchAgent` на `probe-added` успешен. Перезапуска не было. |
| `disabled: true` | Агент `probe-disabled` отсутствует в `GET /api/agent`, `GET /api/agent/probe-disabled` возвращает 404. Но `POST /api/session/<id>/agent` с `probe-disabled` возвращает успех и записывает `agent: "probe-disabled"` в сессию. |
| Отсутствующий агент | `probe-missing` отсутствует в списке, `GET /api/agent/probe-missing` — 404, но `POST /api/session/<id>/agent` с `probe-missing` также возвращает успех и записывает `agent: "probe-missing"`. |
| Порядок источников | `GET /api/config` перечисляет `opencode.json`, затем `opencode.jsonc`, затем каталог `opencode`; фактически действует значение из последнего `opencode.jsonc`. |

## Вывод для P1

1. **Config-only роли работают**: `agents.coord-<slug>` с `system` и `mode: "primary"` становятся полноценными primary-агентами для сессии и `switchAgent`. Fallback генерации `agents/coord-<slug>.md` **не требуется**.
2. После старта и после каждой правки JSONC нужно вызывать `ctx.agent.reload()`: до reload config-only агенты не видны в `GET /api/agent` (UI/каталог), хотя сессия может ссылаться на них по строке. После reload они появляются в каталоге без рестарта.
3. `switchAgent` в 2.5.1 не валидирует ни `disabled: true`, ни отсутствие агента: он записывает любой id в сессию. Поэтому P1 обязан сам проверять роль через каталог `ctx.agent.get`/список агентов (`disabled` и отсутствующие считаются недоступными) и не полагаться на ошибку `switchAgent`.
4. Правка JSONC должна сохранять комментарии и висячие запятые: файл читается OpenCode как JSONC, приоритет у `opencode.jsonc` перед `opencode.json`.
