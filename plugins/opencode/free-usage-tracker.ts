import type { Plugin, PluginInput, PluginModule } from "@opencode-ai/plugin";
import type { Plugin as ServerPlugin } from "@opencode/plugin";
import { existsSync } from "node:fs";
import { createRequire } from "node:module";
import * as os from "node:os";
import * as path from "node:path";

// Подсчет реально потраченных токенов из локальной БД OpenCode.
// Лимитов квот в БД нет (таблицы model_cost не существует, cost=0 на
// бесплатных тарифах), поэтому показываем факты расхода, а не проценты.
const MARKER = "⚡ Токены:";
// Префикс к следующему ходу (вариант для хостов без text.complete,
// например десктопа): цифры прошлого ответа. Опоздание на одно
// сообщение — приемлемо, это строка для понимания, не биллинг.
const PREFIX_MARKER = "⚡ Прошлый ответ:";

function dbPath(): string {
  const override = process.env.OPENCODE_DB_PATH || process.env.OPENCODE_DB;
  if (override) return override;
  const data = process.env.XDG_DATA_HOME || path.join(os.homedir(), ".local", "share");
  return path.join(data, "opencode", "opencode.db");
}

type Row = {
  sess: number | null;
  today: number | null;
  model: string | null;
  sess_cost: number | null;
};

let reportedFailure = false;
const loadBuiltin = createRequire(import.meta.url);

function queryStats(sessionID: string, messageID: string): Row | null {
  // Kill-switch: FREE_USAGE_TRACKER=off отключает футер без удаления плагина.
  if (process.env.FREE_USAGE_TRACKER === "off") return null;
  const file = dbPath();
  if (!existsSync(file)) return null;
  const dayStart = new Date();
  dayStart.setHours(0, 0, 0, 0);
  const sql = `
    SELECT
      (SELECT SUM(
         COALESCE(CAST(json_extract(data, '$.tokens.input') AS INTEGER), 0) +
         COALESCE(CAST(json_extract(data, '$.tokens.output') AS INTEGER), 0) +
         COALESCE(CAST(json_extract(data, '$.tokens.reasoning') AS INTEGER), 0))
       FROM message
       WHERE session_id = ? AND id != ?
         AND json_extract(data, '$.role') = 'assistant') AS sess,
      (SELECT COALESCE(SUM(
         COALESCE(CAST(json_extract(data, '$.tokens.input') AS INTEGER), 0) +
         COALESCE(CAST(json_extract(data, '$.tokens.output') AS INTEGER), 0) +
         COALESCE(CAST(json_extract(data, '$.tokens.reasoning') AS INTEGER), 0)), 0)
       FROM message
       WHERE time_created >= ? AND id != ?
         AND json_extract(data, '$.role') = 'assistant') AS today,
      (SELECT json_extract(data, '$.modelID') FROM message
       WHERE session_id = ? AND json_extract(data, '$.role') = 'assistant'
       ORDER BY time_created DESC LIMIT 1) AS model,
      (SELECT SUM(COALESCE(CAST(json_extract(data, '$.cost') AS REAL), 0))
       FROM message
       WHERE session_id = ? AND id != ?) AS sess_cost`;
  const args = [sessionID, messageID, dayStart.getTime(), messageID, sessionID, sessionID, messageID];
  try {
    // eslint-disable-next-line @typescript-eslint/no-require-imports
    const { DatabaseSync } = loadBuiltin("node:sqlite") as typeof import("node:sqlite");
    const db = new DatabaseSync(file, { readOnly: true });
    try {
      return db.prepare(sql).get(...args) as Row;
    } finally {
      db.close();
    }
  } catch (nodeError) {
    try {
      const { Database } = loadBuiltin("bun:sqlite") as {
        Database: new (file: string, options: { readonly: boolean }) => {
          query: (sql: string) => { get: (...values: (string | number)[]) => Row };
          close: () => void;
        };
      };
      const db = new Database(file, { readonly: true });
      try {
        return db.query(sql).get(...args);
      } finally {
        db.close();
      }
    } catch (bunError) {
      if (!reportedFailure) {
        console.warn(
          "[free-usage-tracker] SQLite unavailable, using the session API:",
          nodeError instanceof Error ? nodeError.name : "unknown error",
          bunError instanceof Error ? bunError.name : "unknown error",
        );
        reportedFailure = true;
      }
      return null;
    }
  }
}

// В API V1 история одной сессии доступна без локального драйвера SQLite.
async function queryStatsAPI(
  client: PluginInput["client"],
  sessionID: string,
  messageID: string,
): Promise<Row | null> {
  const result = await client.session.messages({ path: { id: sessionID } });
  if (result.error) throw new Error("OpenCode did not return session messages", { cause: result.error });
  const messages = Array.isArray(result) ? result as NonNullable<typeof result.data> : result.data;
  if (!messages) return null;
  let sess = 0;
  let sessCost = 0;
  let model: string | null = null;
  let latest = -1;
  for (const { info } of messages) {
    if (info.role !== "assistant") continue;
    const created = info.time?.created ?? 0;
    if (info.modelID && created >= latest) {
      model = info.modelID;
      latest = created;
    }
    if (info.id === messageID) continue;
    const tokens = info.tokens;
    sess += (tokens?.input ?? 0) + (tokens?.output ?? 0) + (tokens?.reasoning ?? 0);
    sessCost += info.cost ?? 0;
  }
  return { sess, today: null, model, sess_cost: sessCost };
}

async function getStats(
  client: PluginInput["client"],
  sessionID: string,
  messageID: string,
): Promise<Row | null> {
  if (process.env.FREE_USAGE_TRACKER === "off") return null;
  const local = queryStats(sessionID, messageID);
  if (local) return local;
  return queryStatsAPI(client, sessionID, messageID);
}

const fmt = (n: number | null): string =>
  (n ?? 0).toLocaleString("ru-RU");

export const FreeUsageTrackerPlugin: Plugin = async ({ client }) => {
  // Дедуп: хук может срабатывать несколько раз на одно сообщение
  // (текст до/ после вызовов инструментов), футер клеим один раз.
  const footered = new Set<string>();
  return {
    // Префикс-режим (метод DCP: мутация output.messages in place).
    // Показывает расход ПРОШЛОГО ответа при следующем ходе. Если для
    // прошлого ответа уже стоял пост-футер (footed через text.complete,
    // т.е. CLI) — молчим, чтобы не дублировать цифры.
    "experimental.chat.messages.transform": async (_, output) => {
      try {
        if (process.env.FREE_USAGE_TRACKER === "off") return;
        const messages = output.messages;
        if (messages.length === 0) return;
        let ai = messages.length - 1;
        while (ai >= 0 && messages[ai].info?.role !== "assistant") ai -= 1;
        if (ai < 0) return;
        const lastAid = messages[ai].info?.id || "";
        if (lastAid && footered.has(lastAid)) return;
        let ui = messages.length - 1;
        while (ui >= 0 && messages[ui].info?.role !== "user") ui -= 1;
        if (ui < 0 || ui < ai) return;
        const um = messages[ui];
        const umID = um.info?.id || "";
        const sessionID = um.info.sessionID;
        if (!sessionID) return;
        const parts = um.parts || (um.parts = []);
        const synthID = lastAid ? `prt_usage_${lastAid}` : "";
        if (synthID && parts.some((p) => p.id === synthID)) return;

        // Прошлый ответ уже в БД: messageID="" — ничего не исключаем.
        const stats = await getStats(client, sessionID, "");
        if (!stats) return;
        const lastText = messages[ai].parts
          .flatMap((p) => p.type === "text" ? [p.text] : [])
          .join("\n");
        const last = Math.max(1, Math.round(lastText.length / 4));
        const cost = stats.sess_cost ?? 0;
        const costPart = cost > 0 ? ` · $${cost.toFixed(4)}` : "";
        const modelPart = stats.model ? ` (${stats.model})` : "";
        const todayPart = stats.today === null ? "" : ` · сегодня ${fmt(stats.today)}`;
        const line =
          `${PREFIX_MARKER} ~${fmt(last)}` +
          ` · сессия ${fmt(stats.sess)}${todayPart}${costPart}${modelPart}`;
        parts.push({
          id: synthID || "prt_usage_noid",
          sessionID,
          messageID: umID,
          type: "text",
          text: line,
        });
      } catch (e) {
        console.error("[free-usage-tracker] prefix failed:", e);
      }
    },
    // Реальный output-side хук SDK: мутация output.text по ссылке,
    // текст приклеивается детерминированно, в обход контекста ИИ.
    "experimental.text.complete": async (input, output) => {
      try {
        if (footered.has(input.messageID)) return;
        if (output.text.includes(MARKER)) return;
        const stats = await getStats(client, input.sessionID, input.messageID);
        if (!stats) return;

        // Оценка текущего ответа: ~4 символа на токен.
        const current = Math.max(1, Math.round(output.text.length / 4));
        const sess = (stats.sess ?? 0) + current;
        const todayPart = stats.today === null ? "" : ` · сегодня ${fmt(stats.today + current)}`;
        const cost = stats.sess_cost ?? 0;
        const costPart = cost > 0 ? ` · $${cost.toFixed(4)}` : "";
        const modelPart = stats.model ? ` (${stats.model})` : "";

        output.text +=
          `

---
${MARKER} ответ ~${fmt(current)}` +
          ` · сессия ${fmt(sess)}` +
          `${todayPart}${costPart}${modelPart}`;
        footered.add(input.messageID);
      } catch (e) {
        console.error("[free-usage-tracker] append failed:", e);
      }
    },
  };
};

// v1 module form: `id` is shown in the OpenCode UI instead of the file path.
// The named export is kept so older hosts can still load the legacy path.
const v2Usage: Parameters<typeof ServerPlugin.define>[0] = {
  id: "free-usage-tracker",
  async setup(ctx) {
    if (process.env.FREE_USAGE_TRACKER === "off") return;
    await ctx.tool.transform((editor) => {
      editor.namespace({ name: "free_usage", description: "Фактический расход OpenCode" });
      editor.add({
        name: "summary",
        description: "Показать учтённые токены и стоимость текущей сессии из OpenCode.",
        input: { type: "object", properties: {}, additionalProperties: false },
        options: { namespace: "free_usage", codemode: false },
        async execute(_, { sessionID }) {
          const session = await ctx.session.get({ sessionID });
          return { content: JSON.stringify({ model: session.model, tokens: session.tokens, cost: session.cost }) };
        },
      });
    });
  },
};

export default { ...v2Usage, server: FreeUsageTrackerPlugin } satisfies PluginModule;
