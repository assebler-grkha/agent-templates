import type { Plugin, PluginModule } from "@opencode-ai/plugin";
import type { Plugin as ServerPlugin } from "@opencode/plugin";
import { existsSync } from "node:fs";
import { createRequire } from "node:module";
import * as os from "node:os";
import * as path from "node:path";

// Авто-инжект предпочтений пользователя по типу задачи.
// Детерминированно, без LLM: keyword-score (multi-label union) по тексту
// сообщения + липкий контекст сессии + минимальный журнал в БД.
// Слоты (первый сработавший клеит, остальные видят маркер и молчат):
//   1. "experimental.chat.messages.transform" — основной (метод DCP:
//      мутация output.messages in place, append в последнюю text-часть
//      user-сообщения или push синтетической части);
//   2. "experimental.chat.system.transform" — только always-тезисы;
//   3. "chat.message" — fallback для хостов без transform-хуков.
const MARKER = "[User preferences (auto)]";
const ALWAYS_MARKER = "[prefs-always]";

// Бюджеты (символы): тезис / сценарий / весь инжект.
const THESIS_MAX = 140;
const SCENARIO_MAX = 400;
const INJECT_MAX = 1000;
// Липкость: сколько ходов помнить тег без новых совпадений.
const STICKY_TURNS = 10;
// Журнал: чистка записей старше 30 дней.
const JOURNAL_TTL_MS = 30 * 24 * 3600 * 1000;

// Словарь сценариев: тег -> ключевые слова (RU+EN). Расширяется без
// изменения кода: неизвестные теги из БД тоже работают, если их слова
// добавить сюда; совпадения идут только по словарю, не по тексту тезисов.
const KEYWORDS: Record<string, string[]> = {
  design: ["дизайн", "макет", "интерфейс", "ui", "ux", "верст", "css", "стиль", "шрифт", "цвет", "иконк", "эмодзи", "svg", "penpot", "figma", "лендинг", "страниц"],
  testing: ["тест", "test", "vitest", "jest", "pytest", "покрытие", "coverage", "моки", "mock", "стаб", "stub", "фикстур", "e2e", "юнит", "проверь работу", "регресс"],
  architecture: ["архитектур", "структур", "проект", "модул", "слой", "зависимост", "рефактор", "проектирова", "масштаб", "монолит", "микросервис", "схема бд", "api дизайн"],
  planning: ["план", "планиру", "roadmap", "задач", "todo", "этапы", "оценка", "приоритет", "scope", "тз", "специфик", "что делать"],
  security: ["безопасност", "security", "уязвимост", "аутентифик", "авторизац", "токен", "секрет", "парол", "xss", "sql-инъекц", "sql инъекц", "приватност", "шифрован"],
  docs: ["документ", "дока", "readme", "комментар", "changelog", "гайд", "инструкц", "опиши", "напиши доку"],
  debugging: ["баг", "ошибка", "падает", "debug", "отлад", "stacktrace", "лог", "не работает", "сломал", "почини", "фикс", "trace", "reproduce"],
  refactor: ["рефактор", "перепиши", "упрости", "вынеси", "переименуй", "чистый код", "дубли", "dead code", "почисти"],
  performance: ["производительност", "performance", "оптимиз", "тормоз", "медленно", "память", "профилир", "кэш", "скорость", "benchmark"],
  devops: ["деплой", "deploy", "ci", "docker", "git", "коммит", "релиз", "сборк", "build", "install", "установщик", "пайплайн", "хостинг", "сервер"],
};

type Pref = { tag: string; text: string };

function prefsDbPath(): string {
  const override = process.env.PREFS_DB_PATH || process.env.AGENTDB_PATH || process.env.OPENCODE_AGENTDB_PATH;
  if (override) return override;
  const legacy = path.join(os.homedir(), ".opencode-mcp", "pathfinder-app", ".agentdb", "pathfinder.db");
  return existsSync(legacy) ? legacy : path.join(os.homedir(), ".agent-templates", "agentdb", "memory.db");
}

type Statement = {
  all(...values: (string | number)[]): Record<string, unknown>[];
  get(...values: (string | number)[]): Record<string, unknown> | null | undefined;
  run(...values: (string | number)[]): unknown;
};
type Database = { statement(sql: string): Statement; close(): void };
const reported = new Set<string>();
const loadBuiltin = createRequire(import.meta.url);

function warnOnce(operation: string, error?: unknown): void {
  if (reported.has(operation)) return;
  reported.add(operation);
  console.warn(`[prefs-injector] ${operation}`, error instanceof Error ? error.name : "");
}

function openDb(file: string, readOnly: boolean): Database {
  try {
    const { DatabaseSync } = loadBuiltin("node:sqlite") as typeof import("node:sqlite");
    const db = new DatabaseSync(file, { readOnly });
    return { statement: (sql) => db.prepare(sql), close: () => db.close() };
  } catch (nodeError) {
    try {
      const { Database } = loadBuiltin("bun:sqlite") as {
        Database: new (file: string, options: { readonly: boolean }) => { query(sql: string): Statement; close(): void };
      };
      const db = new Database(file, { readonly: readOnly });
      return { statement: (sql) => db.query(sql), close: () => db.close() };
    } catch (bunError) {
      throw new AggregateError([nodeError, bunError], "Could not open the preferences database");
    }
  }
}

function withDb<T>(operation: string, readOnly: boolean, read: (db: Database) => T): T | undefined {
  const file = prefsDbPath();
  if (!existsSync(file)) return;
  try {
    const db = openDb(file, readOnly);
    try {
      return read(db);
    } finally {
      db.close();
    }
  } catch (error) {
    warnOnce(operation, error);
  }
}

function decodeDocument(content: unknown): Record<string, unknown> | undefined {
  if (typeof content !== "string") return;
  try {
    const value: unknown = JSON.parse(content);
    if (value && typeof value === "object" && !Array.isArray(value)) {
      return value as Record<string, unknown>;
    }
  } catch {
    warnOnce("Invalid JSON in the preferences database");
  }
}

function stringList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string" && item.length > 0) : [];
}

function loadPrefs(): Pref[] {
  return withDb("Could not read preferences", true, (db) => {
    const rows = db.statement("SELECT content, metadata FROM documents WHERE domain = 'preferences'").all();
    const prefs: Pref[] = [];
    for (const row of rows) {
      const text = typeof row.content === "string" ? row.content.trim() : "";
      if (!text) continue;
      for (const tag of stringList(decodeDocument(row.metadata)?.tags)) prefs.push({ tag, text });
    }
    return prefs;
  }) ?? [];
}

type Journal = { active: string[]; turn: number; updatedAt: number };

function readJournal(sessionID: string) {
  return withDb("Could not read the preference journal", true, (db) => {
    const row = db.statement("SELECT content FROM documents WHERE id = ? AND domain = 'prefs-sessions'").get(`prefs-log:${sessionID}`);
    return decodeDocument(row?.content);
  });
}

function writeJournal(sessionID: string, journal: Journal): boolean {
  const id = `prefs-log:${sessionID}`;
  const written = withDb("Could not save the preference journal", false, (db) => {
    db.statement(`INSERT INTO documents(id, domain, content, metadata) VALUES(?, 'prefs-sessions', ?, '{}')
      ON CONFLICT(id) DO UPDATE SET content = excluded.content WHERE domain = 'prefs-sessions'`).run(id, JSON.stringify(journal));
    return true;
  });
  if (!written) return false;
  withDb("Could not prune the preference journal", false, (db) => {
    db.statement(`DELETE FROM documents WHERE domain = 'prefs-sessions' AND id LIKE 'prefs-log:%' AND id <> ?
      AND CASE WHEN json_valid(content) THEN COALESCE(json_extract(content, '$.updatedAt'), 0) < ? ELSE 1 END`)
      .run(id, journal.updatedAt - JOURNAL_TTL_MS);
  });
  return true;
}

function scoreTags(text: string): Map<string, number> {
  const lower = text.toLowerCase();
  const scores = new Map<string, number>();
  for (const [tag, words] of Object.entries(KEYWORDS)) {
    let s = 0;
    for (const w of words) {
      if (lower.includes(w)) s += 1;
    }
    if (s > 0) scores.set(tag, s);
  }
  return scores;
}

type SessionState = { turn: number; sticky: Map<string, number>; lastActive: string[] };

// Свободная форма сообщений для messages.transform (как у DCP:
// message = { info: { id, role, ... }, parts: [...] }).
type AnyPart = {
  id?: string;
  sessionID?: string;
  messageID?: string;
  type?: string;
  text?: string;
};
type AnyMessage = {
  info?: { id?: string; role?: string; sessionID?: string };
  parts?: AnyPart[];
};

function messageText(m: AnyMessage): string {
  return (m.parts || [])
    .filter((p) => p.type === "text" && typeof p.text === "string")
    .map((p) => p.text as string)
    .join("\n");
}

function groupByTag(prefs: Pref[]): Map<string, string[]> {
  const byTag = new Map<string, string[]>();
  for (const p of prefs) {
    if (!byTag.has(p.tag)) byTag.set(p.tag, []);
    byTag.get(p.tag)?.push(p.text);
  }
  return byTag;
}

// Сборка инжекта с бюджетами: always первые, затем свежие.
function renderLines(
  active: Set<string>,
  byTag: Map<string, string[]>,
  st: SessionState | null,
): string[] {
  const order = [...active].sort((a, b) => {
    if (a === "always") return -1;
    if (b === "always") return 1;
    return (st?.sticky.get(b) ?? -1) - (st?.sticky.get(a) ?? -1);
  });
  const lines: string[] = [];
  let total = 0;
  let dropped = 0;
  for (const tag of order) {
    const theses = (byTag.get(tag) || []).filter((t) => t.length <= THESIS_MAX);
    dropped += (byTag.get(tag) || []).length - theses.length;
    let joined = theses.join(" ");
    if (joined.length > SCENARIO_MAX) {
      joined = joined.slice(0, SCENARIO_MAX - 1).trimEnd() + "…";
    }
    if (!joined) continue;
    const line = `- [${tag}] ${joined}`;
    if (total + line.length > INJECT_MAX) {
      dropped += 1;
      continue;
    }
    total += line.length;
    lines.push(line);
  }
  if (lines.length === 0) return lines;
  if (dropped > 0) lines.push(`…(+${dropped} скрыто бюджетом)`);
  return lines;
}

export const PrefsInjectorPlugin: Plugin = async ({ client }) => {
  const memory = new Map<string, SessionState>();

  // Восстановление состояния: память -> журнал решений -> история.
  async function getState(sessionID: string, historyText: () => string | Promise<string>): Promise<SessionState | null> {
    if (!sessionID) return null;
    let st = memory.get(sessionID);
    if (!st) {
      st = { turn: 0, sticky: new Map(), lastActive: [] };
      const j = readJournal(sessionID);
      const active = typeof j?.updatedAt === "number" && Date.now() - j.updatedAt <= JOURNAL_TTL_MS
        ? stringList(j.active) : [];
      if (active.length > 0) {
        st.turn = typeof j?.turn === "number" ? j.turn : 0;
        for (const t of active) st.sticky.set(t, st.turn);
      } else {
        for (const t of scoreTags(await historyText()).keys()) st.sticky.set(t, 0);
      }
      const established = memory.get(sessionID);
      if (established) return established;
      memory.set(sessionID, st);
    }
    return st;
  }

  function decay(st: SessionState): void {
    for (const [t, seen] of st.sticky) {
      if (st.turn - seen > STICKY_TURNS) st.sticky.delete(t);
    }
  }

  // Активный набор: union совпадений и липких; always — только если
  // includeAlways (chat.message-fallback; в transform-режиме always
  // владеет system.transform); default — когда больше ничего нет.
  function pickActive(
    byTag: Map<string, string[]>,
    matched: Map<string, number>,
    st: SessionState | null,
    includeAlways: boolean,
  ): Set<string> {
    const active = new Set([...matched.keys(), ...(st?.sticky.keys() ?? [])].filter((tag) => byTag.has(tag)));
    if (includeAlways && byTag.has("always")) active.add("always");
    if (active.size === 0 || (includeAlways && active.size === 1 && active.has("always"))) {
      if (byTag.has("default")) active.add("default");
    }
    return active;
  }

  // Журнал: пишем только при изменении активного набора.
  function touchJournal(sessionID: string, st: SessionState, active: Set<string>): void {
    const snapshot = [...active].sort();
    if (JSON.stringify(snapshot) !== JSON.stringify(st.lastActive) &&
        writeJournal(sessionID, { active: snapshot, turn: st.turn, updatedAt: Date.now() })) {
      st.lastActive = snapshot;
    }
  }

  return {
    // Основной слот (метод DCP): мутация output.messages in place.
    // Срабатывает каждый ход; историю для липкости берем прямо из
    // messages, журнал — только при пустой памяти.
    "experimental.chat.messages.transform": async (_, output) => {
      try {
        if (process.env.USER_PREFS === "off") return;
        const messages = output.messages;
        if (messages.length === 0) return;
        let idx = messages.length - 1;
        while (idx >= 0 && messages[idx].info?.role !== "user") idx -= 1;
        if (idx < 0) return;
        const um = messages[idx];
        const current = messageText(um);
        if (!current || current.includes(MARKER)) return;
        const messageID = um.info?.id || "";
        const sessionID = um.info.sessionID;
        const history = messages
          .slice(Math.max(0, idx - 10), idx)
          .filter((m) => m.info?.role === "user")
          .map(messageText)
          .join("\n");

        const prefs = loadPrefs();
        if (prefs.length === 0) return;
        const byTag = groupByTag(prefs);

        const matched = scoreTags(current);
        const st = await getState(sessionID, () => history);
        if (st) {
          st.turn += 1;
          for (const t of matched.keys()) st.sticky.set(t, st.turn);
          decay(st);
        } else {
          // Без sessionID — одноразовый подбор: текущее + история,
          // без памяти и журнала (нечего привязать).
          for (const [t, s] of scoreTags(history)) {
            matched.set(t, (matched.get(t) ?? 0) + s);
          }
        }

        const active = pickActive(byTag, matched, st, false);
        const lines = renderLines(active, byTag, st);
        if (lines.length === 0) return;
        const block = `\n\n${MARKER}\n${lines.join("\n")}`;

        const parts = um.parts || (um.parts = []);
        const target = parts.filter((p) => p.type === "text").pop();
        if (target && target.text) {
          target.text += block;
        } else {
          // Синтетическая часть по рецепту DCP: стабильный id.
          parts.push({
            id: messageID ? `prt_prefs_${messageID}` : "prt_prefs_noid",
            sessionID,
            messageID,
            type: "text",
            text: block.trimStart(),
          });
        }
        if (st && sessionID) touchJournal(sessionID, st, active);
      } catch (e) {
        console.error("[prefs-injector] messages.transform failed:", e);
      }
    },

    // Always-тезисы — в system prompt (слот DCP). messages.transform
    // их намеренно не дублирует (pickActive с includeAlways=false).
    "experimental.chat.system.transform": async (_, output) => {
      try {
        if (process.env.USER_PREFS === "off") return;
        const sys = output && output.system ? output.system : null;
        if (!Array.isArray(sys)) return;
        if (sys.join("\n").includes(ALWAYS_MARKER)) return;
        const theses = loadPrefs()
          .filter((p) => p.tag === "always" && p.text.length <= THESIS_MAX)
          .map((p) => p.text);
        if (theses.length === 0) return;
        let block = theses.join(" ");
        if (block.length > SCENARIO_MAX) {
          block = block.slice(0, SCENARIO_MAX - 1).trimEnd() + "…";
        }
        const line = `${ALWAYS_MARKER}\n${block}`;
        if (sys.length === 0) sys.push(line);
        else sys[sys.length - 1] += `\n\n${line}`;
      } catch (e) {
        console.error("[prefs-injector] system.transform failed:", e);
      }
    },

    // Fallback для хостов без transform-хуков (проверен в CLI):
    // дописываем полный набор (включая always) в parts.
    "chat.message": async (input, output) => {
      try {
        if (process.env.USER_PREFS === "off") return;
        const parts = output.parts as Array<{ type?: string; text?: string }>;
        const target = parts.find((p) => p.type === "text" && typeof p.text === "string");
        if (!target || !target.text) return;
        const incoming = parts
          .filter((p) => p.type === "text" && p.text)
          .map((p) => p.text as string)
          .join("\n");
        if (target.text.includes(MARKER)) return;

        const st = await getState(input.sessionID, async () => {
          const result = await client.session.messages({ path: { id: input.sessionID }, query: { limit: 20 } });
          if (result.error) warnOnce("Could not recover preference tags from session history", result.error);
          return (result.data ?? []).filter(({ info }) => info.role === "user").map(messageText).join("\n");
        });
        if (st) {
          st.turn += 1;
          for (const t of scoreTags(incoming).keys()) st.sticky.set(t, st.turn);
          decay(st);
        }
        const matched = scoreTags(incoming);

        const prefs = loadPrefs();
        if (prefs.length === 0) return;
        const byTag = groupByTag(prefs);
        const active = pickActive(byTag, matched, st, true);
        const lines = renderLines(active, byTag, st);
        if (lines.length === 0) return;

        target.text += `\n\n${MARKER}\n${lines.join("\n")}`;
        if (st) touchJournal(input.sessionID, st, active);
      } catch (e) {
        console.error("[prefs-injector] inject failed:", e);
      }
    },
  };
};

const v2Preferences: Parameters<typeof ServerPlugin.define>[0] = {
  id: "prefs-injector",
  async setup(ctx) {
    await ctx.session.hook("context", (event) => {
      if (process.env.USER_PREFS === "off") return;
      try {
        if (event.system.some((part) => part.type === "text" && part.text.startsWith(MARKER))) return;
        const byTag = groupByTag(loadPrefs());
        if (byTag.size === 0) return;
        const turns = event.messages.filter((message) => message.role === "user").slice(-(STICKY_TURNS + 1));
        const state: SessionState = { turn: turns.length, sticky: new Map(), lastActive: [] };
        for (const [index, turn] of turns.entries()) {
          const text = turn.content.flatMap((part) => part.type === "text" ? [part.text] : []).join("\n");
          for (const tag of scoreTags(text).keys()) {
            if (byTag.has(tag)) state.sticky.set(tag, index);
          }
        }
        const active = new Set(state.sticky.keys());
        if (active.size === 0 && byTag.has("default")) active.add("default");
        if (byTag.has("always")) active.add("always");
        const lines = renderLines(active, byTag, state);
        if (lines.length > 0) event.system.push({ type: "text", text: `${MARKER}\n${lines.join("\n")}` });
      } catch (error) {
        console.error("[prefs-injector] context failed:", error);
      }
    });
  },
};

export default { ...v2Preferences, server: PrefsInjectorPlugin } satisfies PluginModule;
