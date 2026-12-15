# Agent Templates Sandbox

[![AI-Agentic Ready](https://img.shields.io/badge/AI--Agentic-Ready-00C7B7?style=flat-square&logo=openai&logoColor=white)](#)
[![Token Efficiency](https://img.shields.io/badge/Context%20Tokens--75%25-brightgreen?style=flat-square)](#)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg?style=flat-square)](LICENSE)
[![MCP Suite](https://img.shields.io/badge/MCP-Enabled-orange?style=flat-square)](#)

Песочница стандартизации рабочих пространств, шаблонов поведения ИИ-агентов (**Google Antigravity**, **OpenCode**, **Claude Code**), динамических правил, скиллов и скриптов автоматизации.

---

## Полная установка в OpenCode V2

Эта инструкция подходит и для ручного запуска, и для агента. Установка завершается, когда проверены служба Coord, пять профилей Coord, пять плагинов и три MCP-сервера.

### 1. Подготовить зависимости

Проверьте `git --version`, `python --version` или `python3 --version`, `node --version`, `rtk --version` и `opencode --version`. Требуются Git, Python 3.10+ с поддержкой `venv`, Node.js 22+ (сборка stage-пакета `coord-desktop`), RTK 0.25+ и OpenCode V2 версии 2.5 или новее. Для вкладки и настроек Coord в GUI нужен OpenCode Desktop 2.5.1+; серверная часть работает и с отдельным CLI. Для Windows можно использовать Desktop или отдельный CLI. [Установка OpenCode](https://opencode.ai/docs/) · [Установка RTK](https://github.com/rtk-ai/rtk/blob/develop/docs/guide/getting-started/installation.md)

На Windows используйте соответствующую команду WinGet для каждой отсутствующей зависимости.

```powershell
winget install --id Git.Git --exact
winget install --id Python.Python.3.12 --exact
winget install --id OpenJS.NodeJS.LTS --exact
winget install --id rtk-ai.rtk --exact
```

После изменения PATH откройте новый терминал и повторите проверку версий. На Linux/macOS используйте пакетный менеджер системы и установите RTK по официальной инструкции.

### 2. Запустить установщик

Если репозитория ещё нет на машине, клонируйте его с учётной записью, у которой есть доступ к GitHub-репозиторию, и перейдите в корень копии.

```text
git clone git@github.com:assebler-grkha/agent-templates.git
cd agent-templates
```

В Windows запустите установщик из корня репозитория.

```powershell
python .\scripts\install-opencode.py
```

В Linux и macOS используйте Python 3.

```bash
python3 scripts/install-opencode.py
```

Установщик ищет CLI в PATH, а на Windows также в каталоге OpenCode Desktop. Если установлено несколько версий, передайте путь к нужному бинарнику параметром `--opencode`. Его можно указать явно и для последующих проверок.

```powershell
$opencode = (Get-Process -Name opencode-cli | Select-Object -First 1).Path
python .\scripts\install-opencode.py --opencode $opencode
```

Скрипт копирует рабочие файлы в `~/.agent-templates`, создаёт отдельное окружение Python для MCP-серверов и регистрирует их штатной командой `opencode mcp add --global`. Для GUI-плагина `coord-desktop` он собирает stage-пакет (`npm ci` при необходимости и `npm run stage` в `plugins/coord-desktop`) и устанавливает его в `~/.agent-templates/plugins/coord-desktop/stage`. Профили, остальные плагины и скиллы устанавливаются в пользовательский каталог OpenCode. При заданном `OPENCODE_CONFIG_DIR` этот каталог используется для файлов профилей, плагинов, скиллов и конфигурации OpenCode (`opencode.json` или `opencode.jsonc`). В конфигурации в массив `plugins` добавляется `file:///.../.agent-templates/plugins/coord-desktop/stage` (путь установленного пакета). Если в `plugins/` профиля остался старый одиночный `coord.ts`, он переносится в `backup/coord.ts.<время>.bak` и больше не загружается, поэтому `coord.workflow` существует в одном экземпляре. MCP-записи сохраняются в глобальном конфиге, выбранном самим OpenCode. [Правила загрузки конфигурации OpenCode](https://opencode.ai/docs/config/)

| Компонент | Результат установки |
| --- | --- |
| Coord | Локальная служба с базой `~/.agent-templates/coord/coord.db`, HTML-панелью для диагностики, GUI-плагином `coord-desktop` (вкладка и настройки Coord в OpenCode Desktop, один `coord.workflow`) и профилями `coord-coordinator`, `coord-builder`, `coord-reviewer`, `coord-tester`, `coord-researcher` |
| AgentDB | MCP-сервер `agentdb`, использующий ту же SQLite-базу, что и Coord |
| Aislop | MCP-сервер `aislop` и CLI `tools/aislop/dist/cli.js` внутри рантайма |
| Arch Tree | MCP-сервер `arch-tree`, локальный веб-интерфейс и файл графа в рантайме |
| Плагины OpenCode | `auto-init`, `rtk`, `prefs-injector`, `free-usage-tracker`; `coord.workflow` и GUI поставляются пакетом `coord-desktop` из `plugins/coord-desktop/stage` |
| Скиллы и шаблоны | Скиллы из `skills/`, шаблоны правил и скрипты инициализации проектов |

Пакет `coord-desktop` устанавливается в `~/.agent-templates/plugins/coord-desktop/stage` и обновляется установщиком при повторном запуске. Его runtime-модули (`solid-js`, `@opencode/plugin`, `effect` и т.п.) предоставляет OpenCode, поэтому переносимая установка не зависит от `node_modules` репозитория. Для других плагинов папка уже установленного пакета с тем же именем сохраняется; в этом случае проверьте, что OpenCode загружает его как активный. При повторной установке существующий файл графа Arch Tree сохраняется. Внешний MCP-сервер `codebase-memory-mcp` устанавливается отдельно и используется как дополнительный источник навигации по коду.

При обновлении работающего Coord проверьте, что его задачи завершены. На Windows штатный установщик перезапустит свободную службу. На Linux/macOS при обновлении файлов работающей службы закройте задачи, остановите её командой `python3 ~/.agent-templates/tools/coord/cli.py stop` и повторите установку. Схема собственной базы Coord (`~/.agent-templates/coord/coord.db`) мигрирует идемпотентно при запуске службы; резервная копия создаётся командой `python3 ~/.agent-templates/tools/coord/cli.py backup`. Лимиты ресурсов и уборка настраиваются в `resources.json` рядом с `runtime.json` (см. [лимиты диска и уборку](docs/plans/coord-resources.md)).

### 3. Проверить подключение в OpenCode

Перезапустите OpenCode, затем выполните команды из каталога нужного Git-проекта. В PowerShell используйте `$opencode = 'opencode'`, если CLI доступен в PATH, или сохраните путь к бинарнику Desktop из шага 2.

```powershell
& $opencode mcp list
& $opencode api plugin.list
& $opencode api agent.list
python "$env:USERPROFILE\.agent-templates\tools\coord\cli.py" status
```

На Linux/macOS выполните `opencode mcp list`, `opencode api plugin.list`, `opencode api agent.list` и `python3 ~/.agent-templates/tools/coord/cli.py status`.

- В `mcp list` проверьте подключения `agentdb`, `aislop` и `arch-tree`.
- В `plugin.list` проверьте состояние `active` у всех пяти плагинов из таблицы. `coord.workflow` должен быть один — из пакета `coord-desktop`; второго `coord.workflow` из `plugins/coord.ts` быть не должно. Проверьте также, что `plugins/coord.ts` отсутствует в профиле, а при наличии старого файла он перенесён установщиком в `backup/`.
- В `agent.list` проверьте пять профилей Coord. В рабочем Git-проекте выберите `coord-coordinator` и вызовите `coord_list`. Для проверки [памяти проекта](docs/plans/coord-opencode.md#память-проекта) по очереди вызовите `coord_decision` и `coord_experience` с аргументом `{"action":"list"}`. Пустые списки допустимы в новом проекте. Если инструменты памяти недоступны, проверьте, что служба и плагин обновлены вместе до протокола 8 и OpenCode перезапущен.
- `cli.py status` должен показать PID, порт и версию протокола. В OpenCode Desktop 2.5.1+ откройте вкладку Coord через меню `session.panel` → `Coord` (или команду «Открыть команду Coord») и проверьте представления и настройки Coord; HTML-панель по полю `panel_url` из `~/.agent-templates/coord/runtime.json` остаётся диагностической и открывается в браузере. Если задан `COORD_RUNTIME_DIR`, используйте `runtime.json` оттуда. Полный `runtime.json` и адрес с кодом входа храните локально.

Если в OpenCode уже настроена модель, проверьте делегирование. В клоне этого репозитория попросите координатора назначить роли `coord-researcher` задачу прочитать `README.md` и сообщить, какие приложения входят в установку. Убедитесь, что `coord_create` вернул ID вида `task-…`, а задача и отчёт видны на вкладке Coord в OpenCode Desktop (или на диагностической HTML-панели).

MCP-процесс Arch Tree получает свободный HTTP-порт. Чтобы открыть его интерфейс по фиксированному адресу, запустите отдельный экземпляр на том же файле графа.

```powershell
$bundle = Join-Path $env:USERPROFILE '.agent-templates'
& "$bundle\tools\python-mcp\Scripts\python.exe" "$bundle\tools\arch-tree\server.py" --web-only --port 8765
```

На Linux/macOS используйте `~/.agent-templates/tools/python-mcp/bin/python ~/.agent-templates/tools/arch-tree/server.py --web-only --port 8765`. Затем откройте [Arch Tree](http://127.0.0.1:8765/). Если порт занят, укажите другой свободный локальный порт.

Подробнее о работе с [Coord](docs/plans/coord-opencode.md), [лимитах диска и уборке рабочих пространств](docs/plans/coord-resources.md) и [командах OpenCode](https://opencode.ai/docs/cli/commands).

---

## 🚀 Ключевые возможности

### 1. Архитектура динамических правил (`AGENTS.md` < 3.5 КБ)
Каждый проект содержит компактный файл правил со строгим зонированием, исключающим разрастание контекста и галлюцинации:
* **`ZONE: IMMUTABLE`**: Неизменяемое ядро (стек, критические запреты, протокол чтения).
* **`ZONE: INDEX_POINTERS`**: Указатели на вторичные индексы (`docs/navigation-index.md`, `docs/notes-index.md`) и имя домена в долгосрочной памяти.
* **`ZONE: DYNAMIC: NAVIGATION`**: Топ 5–8 главных точек входа без избыточной детализации.
* **`ZONE: DYNAMIC: GOTCHAS`**: До 5 свежих критических подвохов сборки/запуска (ротация FIFO с выгрузкой устаревших в `agentdb`).
* **`ZONE: DYNAMIC: FOCUS`**: Текущий фокус задачи (1–2 строки).

### 2. Протокол экономии контекста (No Greedy Reads)
* Запрет полного чтения файлов более 100 строк.
* Чтение кода строго по диапазонам строк (`offset`/`limit`) либо через AST-граф символов.
* Запрет чтения lock-файлов, сгенерированных бандлов и логов.
* Экономия до **70–85% токенов контекста** за каждую итерацию агента.

### 3. Трехуровневая стратегия поиска (Search Protocol)
1. **Слой 1 (Граф кодовой базы)**: `codebase-memory-mcp` (поиск связей, вызовов и тел функций через tree-sitter).
2. **Слой 2 (Долгосрочная память)**: `agentdb` / `AgentDB` (поиск по прецедентам и архитектурным решениям).
3. **Слой 3 (Текстовый поиск)**: точечный `grep`/`ripgrep` только при отсутствии данных в первых двух источниках.

### 4. Встроенный форк AIslop (`@antigravity/aislop 0.16.1-agentic`)
Репозиторий включает модифицированный инструмент контроля качества кода ([`tools/aislop`](tools/aislop)), адаптированный под автономных агентов:
* **Детекция неразмеченных моков**: отслеживает переменные `mock*`, `dummy*`, `fake*`, `sample*`, `stub*`, `demo*`, `testData` в производственном коде.
* **Защита от тихих сбоев**: ловит скрытые заглушки `catch { ok = false; }`, `catch { return []; }`, `.catch(() => {})` и `catch {}` (ES2019).
* **Легитимизация техдолга (`AGENT:*`)**: распознает документированный техдолг и дает **100/100 Healthy**, если проставлены маркеры:
  * `// AGENT:MOCK [scope]: reason -> real_service`
  * `// AGENT:STUB [scope]: what is missing`
  * `// AGENT:TEMP [scope]: reason -> next_step`
  * `// AGENT:HARDCODE [scope]: reason -> .env`

---

## 📁 Структура репозитория

```text
agent-templates/
├── README.md                      # Настоящий манифест и руководство
├── .gitignore                     # Глобальные исключения для рабочих пространств
├── .aislopignore                  # Исключения для сканера качества
├── rules/                         # Шаблоны и модули правил для агентов
│   ├── DYNAMIC_AGENTS.template.md # Динамический мастер-шаблон AGENTS.md (< 3.5 КБ)
│   ├── DYNAMIC_GEMINI.template.md # Шаблон под Google Antigravity / Gemini CLI
│   ├── DYNAMIC_CLAUDE.template.md # Шаблон под Claude Code
│   ├── AGENTS.template.md         # Базовый мастер-шаблон
│   └── modules/                   # Составные модули правил
│       ├── code-markers.md        # Стандарт маркировки техдолга (AGENT:*)
│       ├── no-greedy-reads.md     # Протокол запрета жадного чтения
│       ├── search-priority.md     # 3-уровневый поиск
│       ├── terminal-hygiene.md    # Гигиена CLI и сжатие вывода
│       └── yagni-ponytail.md      # Принцип минимализма
├── agents/                        # Профили ролей и системных инструкций
│   ├── architect.md               # Архитектор-минималист
│   ├── refactorer.md              # Рефакторинг и сокращение кода (Ponytail)
│   └── auditor.md                 # Аудит контекста, секретов и качества
├── skills/                        # Скиллы для расширения возможностей агентов
│   ├── token-guard/               # Защита от перерасхода контекста
│   ├── workspace-prep/            # Быстрая подготовка проектов
│   ├── rules-maintainer/          # Самообслуживание и очистка правил
│   └── doc-maintainer/            # Ведение документации, спек и планов
├── workspaces/                    # Каркасы директорий (Scaffolding)
│   ├── minimal-agentic/           # Каркас docs/ (specs, plans, decisions), индексы
│   ├── mcp-server/                # Шаблон TypeScript MCP сервера
│   └── web-fullstack/             # Шаблон веб-приложения
├── scripts/                       # Автоматизация и утилиты
│   ├── init-workspace.ps1         # Полная инициализация workspace, Git Remote и AgentDB
│   ├── register-agentdb-domain.py # Автономная регистрация домена проекта в AgentDB
│   ├── audit-context.ps1          # Сканер контекста, гигиены и лимитов
│   ├── generate-code-map.ps1      # Генерация компактной карты файлов
│   └── hook-pre-invocation.py     # Pre-invocation хук для динамической сборки контекста
├── tools/                         # Встроенные инструменты
│   ├── aislop/                    # Форк @antigravity/aislop (0.16.1-agentic) с MCP сервером
│   └── agentdb/                   # Вендорный MCP-сервер долгосрочной памяти (server.py + requirements + mcp.json)
└── docs/                          # Методические материалы и спецификации
    ├── project-structure-canon.md # Канон структуры папок и гигиены
    ├── dynamic-rules-spec.md      # Спецификация динамических правил
    ├── token-saving-guide.md      # Руководство по экономии 70-85% токенов
    ├── mcp-ecosystem.md           # Триада MCP (Codebase -> Memory -> Aislop)
    └── specs/                     # Спецификации форка aislop и маркеров
```

---

## Долгосрочная память AgentDB

[AgentDB](tools/agentdb) хранит документы в SQLite и предоставляет инструменты поиска, записи, проверки состояния и чтения памяти. При установке для OpenCode установщик подключает AgentDB к базе работающего Coord. Путь можно проверить инструментом `agentdb_status`.

По умолчанию AgentDB и Coord используют отдельную базу `~/.agent-templates/coord/coord.db`. Она создаётся автоматически при инициализации MCP Coord; схема и миграции применяются идемпотентно при запуске службы. Резервная копия: `python ~/.agent-templates/tools/coord/cli.py backup`. При отдельном запуске AgentDB путь выбирается в таком порядке: `--db`, `AGENTDB_PATH`, `OPENCODE_AGENTDB_PATH`, затем `~/.agent-templates/coord/coord.db`. Для Coord действует порядок `COORD_DB`, `db-path.txt` в каталоге состояния Coord, затем `coord.db` в том же каталоге. Настройки лимитов и уборки лежат в `resources.json` рядом с `runtime.json`; HTML-панель по `panel_url` остаётся диагностикой, а основная панель — вкладка Coord в OpenCode Desktop.

Для отдельной регистрации домена проекта:

```powershell
python .\scripts\register-agentdb-domain.py --project "my-project" --path "C:\Projects\MyNewProject"
```

Домен можно указать в `ZONE: INDEX_POINTERS` проектного `AGENTS.md` и использовать в фильтре `agentdb_search` и `agentdb_store`.

## Использование шаблонов

### 1. Инициализация нового проекта за одну команду
Скрипт автоматически подготовит структуру `docs/`, создаст защитные `.gitignore`/`.dockerignore`, сгенерирует оптимизированный проектный `AGENTS.md` (< 3.5 КБ), зарегистрирует домен проекта в `AgentDB`, инициализирует Git-репозиторий и подключит удаленный репозиторий (remote origin):

```powershell
.\scripts\init-workspace.ps1 `
  -TargetPath "C:\Projects\MyNewProject" `
  -ProjectName "my-new-project" `
  -ProjectStack "Next.js / TypeScript / Tailwind" `
  -RemoteUrl "git@github.com:username/my-new-project.git"
```

### 2. Аудит проекта на соответствие стандартам
Проверка бюджета правил, исключений логов/секретов и целостности документации:

```powershell
.\scripts\audit-context.ps1 -TargetPath "C:\Projects\MyNewProject"
```

### 3. Проверка качества кода через AIslop
Запуск автономного сканирования перед коммитом:

```powershell
aislop scan -d "C:\Projects\MyNewProject"
```

---

## 🔌 Подключение MCP-сервера AISLOP

Форк содержит встроенный MCP-сервер ([`tools/aislop/dist/mcp.js`](tools/aislop/dist/mcp.js)).

### Для Google Antigravity (`~/.gemini/config/mcp_config.json`)

Хук и скиллы Antigravity устанавливает `scripts/install.ps1`. Этот скрипт также записывает настройки формата OpenCode V1. Если на машине нужен OpenCode V2, после него запустите основной установщик из начала README.

```json
{
  "mcpServers": {
    "aislop": {
      "command": "node",
      "args": [
        "C:/Agent templates/tools/aislop/dist/mcp.js"
      ]
    }
  }
}
```

### Для OpenCode

В OpenCode Aislop подключается через [основной установщик](#полная-установка-в-opencode-v2). Для запуска одного сканирования из пользовательского рантайма:

```powershell
node "$env:USERPROFILE\.agent-templates\tools\aislop\dist\cli.js" scan .
```

---

## 📄 Лицензия & Атрибуция

Проект распространяется под лицензией [MIT](LICENSE).

Компонент `tools/aislop` является форком проекта [scanaislop/aislop](https://github.com/scanaislop/aislop) (автор: Kenny Olawuwo, лицензия MIT), расширенным командой Antigravity для поддержки маркеров техдолга `AGENT:*`, безаргументных блоков `catch` и детекции скрытых моков.
