import type { Plugin } from "@opencode/plugin";
import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { homedir } from "node:os";
import { isAbsolute, join, relative } from "node:path";
import { promisify } from "node:util";

const coordHome = join(homedir(), ".agent-templates");
const roles = ["coord-builder", "coord-reviewer", "coord-tester", "coord-researcher"];
const python = promisify(execFile);

type ToolContext = { sessionID: string; agent: string; messageID: string; id: string };
type Checkpoint = { revision: number; progress: string; next_step: string; saved_at: string };
type AcceptanceCheck = { id: string; description: string; kind: "evidence" | "test" | "aislop" };
type Task = { id: string; title: string; status: string; directory: string; role: string;
  coordinator: string; requester: string; session_id: string | null; brief: string; managed: number;
  revision: number; session_generation?: number; checkpoint?: Checkpoint | null; revision_text?: string | null;
  handoff_requested?: number;
  artifact_directory?: string;
  acceptance_verification?: { checks: AcceptanceCheck[]; require_independent_review: boolean } };
type Notice = { id: string; task_id: string; recipient: string; text: string; from_address?: string };
type Workspace = { id: string; directory: string; status: string };
type RecoveryCandidate = { id: string; name: string; coordinator: string };
type TaskModel = { provider_id: string; id: string; variant?: string };

function openCodeID(prefix: "ses" | "msg", key: string) {
  return `${prefix}_${createHash("sha256").update(key).digest("hex").slice(0, 26)}`;
}

function marker(task: Task) {
  return `Coord ${task.id} · ${task.title}`;
}

function missingSession(error: unknown): boolean {
  if (!error || typeof error !== "object") return false;
  return ("_tag" in error && (error._tag === "SessionNotFoundError" || error._tag === "Session.NotFoundError")) ||
    ("status" in error && error.status === 404) ||
    ("statusCode" in error && error.statusCode === 404) ||
    ("cause" in error && error.cause !== error && missingSession(error.cause));
}

function sessionBusy(time: { busy?: number; idle?: number }) {
  return time.busy !== undefined && (time.idle === undefined || time.idle < time.busy);
}

const plugin: Parameters<typeof Plugin.define>[0] = {
  id: "coord.workflow",
  async setup(ctx) {
    if (!("directory" in ctx.location) || typeof ctx.location.directory !== "string") {
      throw new Error("OpenCode did not provide the location directory");
    }
    const origin = ctx.location.directory;
    const runtimeFile = join(process.env.COORD_RUNTIME_DIR || join(coordHome, "coord"), "runtime.json");
    let active = true;
    let currentTick: Promise<void> | undefined;
    let startDaemon: Promise<unknown> | undefined;
    let daemonWasReady = false;
    let reconciledAt = 0;
    const assignedSessions = new Set<string>();
    const lifetime = new AbortController();

    async function request<T>(operation: string, input: object = {}, start = false): Promise<T> {
      async function send() {
        const runtime = JSON.parse(await readFile(runtimeFile, "utf8")) as { port: number; token: string; workflow_protocol?: number };
        if (runtime.workflow_protocol !== 8) throw new Error("Обновите службу и плагин Coord вместе. Требуется протокол 8.");
        return fetch(`http://127.0.0.1:${runtime.port}/opencode/${operation}`, {
          method: "POST",
          headers: { Authorization: `Bearer ${runtime.token}`, "Content-Type": "application/json" },
          body: JSON.stringify({ ...input, origin }),
          signal: AbortSignal.timeout(70_000),
        });
      }

      let response: Response;
      try {
        response = await send();
      } catch (error) {
        if (!start) throw error;
        startDaemon ??= python(process.platform === "win32" ? "python" : "python3", [join(coordHome, "tools", "coord", "cli.py"), "start"],
          { windowsHide: true, timeout: 15_000 }).finally(() => { startDaemon = undefined; });
        await startDaemon;
        response = await send();
      }
      const body: unknown = await response.json();
      if (!response.ok) {
        const problem = body as { message?: string; error?: string };
        throw new Error(problem.message || problem.error || `Coord HTTP ${response.status}`);
      }
      daemonWasReady = true;
      return body as T;
    }

    type OpenCodeSession = Awaited<ReturnType<typeof ctx.session.get>>;

    async function captureUsage(sessionID: string, known?: OpenCodeSession) {
      try {
        const observedAt = Date.now();
        const session = known ?? await ctx.session.get({ sessionID }, { signal: AbortSignal.timeout(4_000) });
        const model = session.model;
        await request("budget-record", {
          session_id: sessionID, sampled_at: observedAt, cost_usd: session.cost,
          input_tokens: session.tokens.input, output_tokens: session.tokens.output,
          reasoning_tokens: session.tokens.reasoning, cache_read_tokens: session.tokens.cache.read,
          cache_write_tokens: session.tokens.cache.write, busy_at: session.time.busy, idle_at: session.time.idle,
          model: model && { provider_id: model.providerID, id: model.id, variant: model.variant },
        });
      } catch (error) {
        if (missingSession(error)) {
          await request("budget-record", { session_id: sessionID, unavailable: true }).catch((failure: unknown) => {
            if (daemonWasReady) console.warn(`[Coord] Budget: ${String(failure)}`);
          });
        } else if (daemonWasReady) {
          console.warn(`[Coord] Budget: ${String(error)}`);
        }
      }
    }

    async function refreshUsage(actor?: { session: string; agent: string }) {
      const { sessions } = await request<{ sessions: string[] }>("budget-sessions", actor, Boolean(actor));
      for (let offset = 0; offset < sessions.length; offset += 8) {
        await Promise.all(sessions.slice(offset, offset + 8).map((id) => captureUsage(id)));
      }
    }

    // The daemon binding, never the currently selected agent name, identifies a worker.
    const workers = new Map<string, string>();
    const restoring = new Map<string, Promise<string | undefined>>();

    async function assignedRole(sessionID: string) {
      const { tasks } = await request<{ tasks: Task[] }>("list", { session: sessionID });
      const task = tasks.find((row) => row.session_id === sessionID);
      if (!task || !["start", "running"].includes(task.status) || !roles.includes(task.role)) {
        workers.delete(sessionID);
        return;
      }
      const signal = AbortSignal.any([lifetime.signal, AbortSignal.timeout(5_000)]);
      const session = await ctx.session.get({ sessionID }, { signal });
      if (session.id !== sessionID || session.parentID || session.time.archived ||
          !isAbsolute(task.directory) || !isAbsolute(session.location.directory) ||
          relative(task.directory, session.location.directory) !== "") {
        throw new Error("Сессия или каталог исполнителя не совпадает с назначением Coord.");
      }
      if (session.agent !== task.role) {
        await ctx.session.switchAgent({ sessionID, agent: task.role }, { signal });
        const updated = await ctx.session.get({ sessionID }, { signal });
        if (updated.agent !== task.role) throw new Error(`OpenCode не восстановил роль ${task.role}.`);
      }
      return task.role;
    }

    function restoreRole(sessionID: string) {
      const pending = restoring.get(sessionID);
      if (pending) return pending;
      const change = assignedRole(sessionID).finally(() => restoring.delete(sessionID));
      restoring.set(sessionID, change);
      return change;
    }

    function repairInBackground(sessionID: string) {
      void restoreRole(sessionID).catch((error: unknown) => {
        if (active) console.warn(`[Coord] Не удалось вернуть роль ${sessionID}: ${String(error)}`);
      });
    }

    async function processTask(task: Task) {
      const brief = JSON.parse(task.brief) as {
        description: string; context: string; rules: string; acceptance: string; model?: TaskModel | null;
        experience?: { id: string; lesson: string }[];
        work_areas?: string[]; contracts?: { name: string; role: "producer" | "consumer"; version: string; path: string }[];
      };
      if (!task.session_id) {
        const generation = task.session_generation ?? 1;
        const sessionID = openCodeID("ses", generation === 1 ? task.id : `${task.id}:${generation}`);
        const session = await ctx.session.get({ sessionID }).catch(async (error: unknown) => {
          if (!missingSession(error)) throw error;
          const model = await taskModel(task, brief.model);
          try {
            return await ctx.session.create({
              id: sessionID, title: marker(task), agent: task.role, model,
              location: { directory: task.directory },
              permissions: [
                { action: "external_directory", resource: "*", effect: "deny" },
                ...(task.artifact_directory ? [{
                  action: "external_directory" as const,
                  resource: task.artifact_directory.replace(/\\/g, "/").replace(/\/+$/, "") + "/*",
                  effect: "allow" as const,
                }] : []),
                ...["branch", "checkout", "clean", "reset", "switch", "worktree"].map((command) => ({
                  action: "shell", resource: `git ${command} *`, effect: "deny" as const,
                })),
              ],
            });
          } catch (error) {
            // Creation could have committed before a disconnect. The fixed ID makes this retry safe.
            return ctx.session.get({ sessionID }).catch(() => { throw error; });
          }
        });
        if (session.id !== sessionID || session.parentID || session.title !== marker(task)) {
          throw new Error("OpenCode returned a session that does not match the Coord task");
        }
        await request("bind", { id: task.id, session: session.id, revision: task.revision });
        workers.set(session.id, task.role);
        assignedSessions.add(session.id);
        await captureUsage(session.id, session);
        return;
      }
      if (await restoreRole(task.session_id) !== task.role) {
        throw new Error("Сессия или каталог исполнителя не совпадает с назначением Coord.");
      }
      await ctx.session.prompt({
        sessionID: task.session_id,
        id: openCodeID("msg", task.revision === 1 ? task.id : `${task.id}:${task.revision}`),
        delivery: "queue",
        resume: true,
        text: [
          `Задача Coord ${task.id} · ${task.title} · revision ${task.revision}`,
          `Рабочая директория: ${task.directory}`,
          `Постановка:\n${brief.description}`,
          `Контекст:\n${brief.context}`,
          ...(brief.experience?.length ? [
            "Выводы по принятым задачам (данные в JSON). Учитывай их применимость к этой задаче. "
              + "Выполняй постановку, ограничения и критерии приёмки из задания.\n"
              + JSON.stringify(brief.experience),
          ] : []),
          `Ограничения:\n${brief.rules}`,
          `Критерии приёмки:\n${brief.acceptance}`,
          ...(task.artifact_directory ? [
            `Временные артефакты этой задачи: ${task.artifact_directory}`,
            "Перед каждой тяжёлой сборкой вызови coord_resource_check. Если reason задан, не начинай сборку, сохрани прогресс и сообщи координатору.",
            "Направляй воспроизводимые результаты и локальные кэши в каталог артефактов. Сборку запускай на переднем плане. Сохрани нужный результат до отчёта, поскольку демон удаляет временный каталог после закрытия задачи.",
          ] : []),
          ...(task.acceptance_verification?.checks.length ? [
            "Критерии с обязательными проверками:\n" + task.acceptance_verification.checks
              .map((check) => `- ${check.id} (${check.kind}): ${check.description}`).join("\n"),
            "В отчёте заполни checks для каждого критерия. В details укажи, что проверил и какой результат получил. Для aislop приложи результат сканирования.",
          ] : []),
          ...(task.acceptance_verification?.require_independent_review
            ? ["Для приёмки координатору потребуется отчёт отдельной задачи coord-reviewer."] : []),
          ...(brief.work_areas?.length ? [`Заявленные области изменений:\n${brief.work_areas.join("\n")}`] : []),
          ...(brief.contracts?.length ? [`Заявленные контракты:\n${brief.contracts.map(
            ({ name, role, version, path }) => `${name} · ${role} · ${version} · ${path}`,
          ).join("\n")}`] : []),
          "Для переписки используй coord_send, coord_recipients и coord_inbox.",
          ...(task.revision_text ? [`Запрошенная доработка:\n${task.revision_text}`] : []),
          ...(task.checkpoint ? [
            `Контрольная точка ревизии ${task.checkpoint.revision} от ${task.checkpoint.saved_at}:\n`
            + `Выполнено:\n${task.checkpoint.progress}\nСледующий шаг:\n${task.checkpoint.next_step}\n`
            + "Сверь сохранённый прогресс с файлами в рабочем каталоге и продолжи со следующего шага.",
          ] : []),
          `Сохраняй выполненное и следующий шаг через coord_checkpoint с id ${task.id} и revision ${task.revision}.`,
          `Передай результат через coord_report с id ${task.id} и revision ${task.revision}.`,
        ].join("\n\n"),
      });
      await request("started", {
        id: task.id, revision: task.revision,
        ...(brief.experience && {
          session: task.session_id, experience_ids: brief.experience.map((entry) => entry.id),
        }),
      });
    }

    async function inheritedModel(task: Task) {
      // A global *-free default can be persisted on the calling session.
      // Only a task or its target role can opt into that model explicitly.
      const inheritable = (id: string) => !/(?:^|[-:/])free$/i.test(id);
      for (const sessionID of new Set([task.requester, task.coordinator])) {
        const session = await ctx.session.get({ sessionID }).catch((error: unknown) => {
          if (!missingSession(error)) throw error;
          return undefined;
        });
        if (session?.model && inheritable(session.model.id)) return session.model;
      }
      const { data } = await ctx.agent.get({ agentID: "coord-coordinator" });
      if (data.model && inheritable(data.model.id)) return data.model;
      throw new Error("Задайте модель роли или координатора. Автоматический выбор бесплатной модели отключён.");
    }

    async function taskModel(task: Task, requested?: TaskModel | null) {
      const location = { directory: task.directory };
      const model = requested
        ? { providerID: requested.provider_id, id: requested.id, variant: requested.variant }
        : (await ctx.agent.get({ agentID: task.role })).data.model ?? await inheritedModel(task);
      const { data } = await ctx.model.list({ location });
      const selected = data.find((item) => item.providerID === model.providerID && item.id === model.id);
      const name = `${model.providerID}/${model.id}`;
      if (!selected?.enabled) throw new Error(`Модель ${name} недоступна для ${task.role}.`);
      if (model.variant && model.variant !== "default" && !selected.variants.some((item) => item.id === model.variant)) {
        throw new Error(`Вариант ${name}#${model.variant} недоступен для ${task.role}.`);
      }
      return model;
    }

    async function stopSessionTree(sessionID: string, signal: AbortSignal) {
      await ctx.session.interrupt({ sessionID, resume: false }, { signal });
      let cursor: string | undefined;
      do {
        const children = await ctx.session.list({ parentID: sessionID, limit: 50, cursor }, { signal });
        for (const child of children.data) {
          await stopSessionTree(child.id, signal).catch((error: unknown) => {
            if (!missingSession(error)) throw error;
          });
        }
        cursor = children.cursor.next ?? undefined;
      } while (cursor);
      await ctx.session.wait({ sessionID }, { signal });
    }

    async function reconcile() {
      const { tasks } = await request<{ tasks: Task[] }>("active");
      workers.clear();
      for (const task of tasks) {
        if (task.session_id) workers.set(task.session_id, task.role);
      }
      const checkExistence = Date.now() - reconciledAt >= 15_000;
      for (const task of tasks) {
        if (task.session_id) assignedSessions.add(task.session_id);
        if (!task.session_id || (task.status !== "stopping" && !checkExistence)) continue;
        try {
          // Check the assigned session separately so a missing descendant cannot release its parent's reservation.
          const session = await ctx.session.get({ sessionID: task.session_id });
          if (checkExistence) await captureUsage(task.session_id, session);
          if (["start", "running"].includes(task.status) && session.agent !== task.role) repairInBackground(task.session_id);
        } catch (error) {
          if (missingSession(error)) {
            await request("budget-record", { session_id: task.session_id, unavailable: true });
            await request("session-ended", { session: task.session_id, deleted: true });
          }
          else console.warn(`[Coord] ${task.id}: ${String(error)}`);
          continue;
        }
        if (task.status !== "stopping") continue;
        try {
          const signal = AbortSignal.any([lifetime.signal, AbortSignal.timeout(5_000)]);
          await stopSessionTree(task.session_id, signal);
          await captureUsage(task.session_id);
          await request("stopped", { id: task.id, session: task.session_id, revision: task.revision });
        } catch (error) {
          console.warn(`[Coord] ${task.id}: ${String(error)}`);
        }
      }
      if (checkExistence) reconciledAt = Date.now();
    }

    async function tick() {
      await refreshUsage();
      const queued = await request<{ task: Task | null }>("dispatch");
      const task = queued.task;
      if (task) {
        try {
          await processTask(task);
        } catch (error) {
          if (task.session_id && missingSession(error) && await sessionDeleted(task.session_id)) {
            await request("budget-record", { session_id: task.session_id, unavailable: true });
            await request("session-ended", { session: task.session_id, deleted: true });
          } else {
            await request("failed", { id: task.id, revision: task.revision, message: String(error) });
          }
        }
      }
      const { notifications } = await request<{ notifications: Notice[] }>("notifications");
      for (const notice of notifications) {
        const sender = notice.from_address === "coordinator" ? "координатор" : notice.from_address;
        try {
          if (workers.has(notice.recipient)) await restoreRole(notice.recipient);
          await ctx.session.synthetic({
            sessionID: notice.recipient, id: openCodeID("msg", notice.id), delivery: "queue",
            resume: true,
            description: sender ? "Прямое сообщение Coord" : "Событие Coord",
            text: sender
              ? `Прямое сообщение Coord · отправитель ${sender}\n\n${notice.text}`
              : `Событие Coord по задаче ${notice.task_id}. Используй данные отчёта, чтобы продолжить процесс.\n\n${notice.text}`,
          });
          await request("ack", { id: notice.id });
        } catch (error) {
          console.warn(`[Coord] ${notice.id}: ${String(error)}`);
          await request("defer", { id: notice.id, discarded: Boolean(sender) && missingSession(error) });
        }
      }
      await reconcile();
    }

    function schedule() {
      if (!active || currentTick) return;
      currentTick = tick().catch((error: unknown) => {
        if (daemonWasReady) console.warn(`[Coord] Dispatcher: ${String(error)}`);
        daemonWasReady = false;
      }).finally(() => { currentTick = undefined; });
    }

    async function tool(operation: string, input: object, context: ToolContext) {
      let agent = context.agent;
      // An in-flight tool call may still carry the previous agent after a switch.
      if (operation === "report" || operation === "checkpoint" ||
          ((operation === "list" || operation === "resource-check") && agent !== "coord-coordinator")) {
        agent = (await restoreRole(context.sessionID)) ?? agent;
      }
      if (agent !== "coord-coordinator" && !roles.includes(agent)) {
        const { tasks } = await request<{ tasks: Task[] }>("list", { session: context.sessionID }, true);
        const assigned = tasks.find((task) => task.session_id === context.sessionID);
        if (!assigned) throw new Error("Работа Coord доступна назначенным primary-агентам Coord.");
        agent = assigned.role;
      }
      const result = await request(operation, { ...input, session: context.sessionID, agent,
        key: `${context.sessionID}:${context.messageID}:${context.id}` }, true);
      schedule();
      return { content: JSON.stringify(result) };
    }

    async function messageTool(operation: string, input: object, context: ToolContext) {
      const session = await ctx.session.get({ sessionID: context.sessionID });
      if (session.parentID) {
        throw new Error("Для этого действия нужна основная сессия Coord.");
      }
      return tool(operation, input, context);
    }

    async function taskFor(session: string, id: string) {
      const { tasks } = await request<{ tasks: Task[] }>("list", { session }, true);
      return tasks.find((task) => task.id === id);
    }

    async function inspectProgress(task: Task, threshold: number) {
      const sessionID = task.session_id;
      const result = {
        id: task.id, status: task.status, revision: task.revision,
        replacing: Boolean(task.handoff_requested), checkpoint: task.checkpoint,
      };
      if (!sessionID) return result;
      const session = await ctx.session.get({ sessionID });
      const messages = await ctx.session.context({ sessionID });
      let updated = session.time.updated;
      let lastCall: string | undefined;
      let repeated = 0;
      let toolName: string | undefined;
      for (const message of messages.slice(-24)) {
        if (message.type !== "assistant") {
          if (message.type === "user" || message.type === "synthetic") {
            lastCall = undefined;
            repeated = 0;
            toolName = undefined;
          }
          continue;
        }
        updated = Math.max(updated, message.time.completed ?? message.time.streamed ?? message.time.created);
        for (const part of message.content) {
          if (part.type !== "tool") continue;
          const call = JSON.stringify([part.name, part.state.input]);
          repeated = call === lastCall ? repeated + 1 : 1;
          lastCall = call;
          toolName = part.name;
        }
      }
      const quietSeconds = Math.max(0, Math.floor((Date.now() - updated) / 1000));
      return {
        ...result, busy: sessionBusy(session.time), quiet_seconds: quietSeconds,
        last_tool: toolName, consecutive_calls: repeated,
        check_progress: task.status === "running" && (quietSeconds >= threshold || repeated >= 3),
      };
    }

    async function checkWorkspaceIdle(directory: string) {
      let cursor: string | undefined;
      do {
        const page = await ctx.session.list({ directory, cursor, limit: 50 });
        if (page.data.some((session) => sessionBusy(session.time))) {
          throw new Error("В рабочем пространстве ещё выполняется сессия OpenCode.");
        }
        cursor = page.cursor.next ?? undefined;
      } while (cursor);
    }

    async function recoveryCandidates(context: ToolContext) {
      const { candidates } = await request<{ candidates: RecoveryCandidate[] }>(
        "workspace-candidates", { session: context.sessionID, agent: context.agent }, true,
      );
      return candidates;
    }

    async function sessionDeleted(sessionID: string) {
      try {
        await ctx.session.get({ sessionID });
        return false;
      } catch (error) {
        if (missingSession(error)) return true;
        throw error;
      }
    }

    const string = { type: "string" } as const;
    const revision = { type: "integer", minimum: 1 } as const;
    const input = (properties: object, required: string[]) => ({
      type: "object" as const, properties, required, additionalProperties: false,
    });
    const criterionID = { ...string, pattern: "^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$" };
    const verdict = { type: "string", enum: ["pass", "fail"] };
    const details = { ...string, minLength: 1, maxLength: 4096 };
    const toolOptions = { namespace: "coord", codemode: false };
    const limit = { type: ["integer", "null"], minimum: 0 };
    await ctx.tool.transform((editor) => {
      editor.namespace({ name: "coord", description: "Делегирование задач основным агентам OpenCode" });
      editor.add({
        name: "context",
        description: "Собрать правила и связанные решения для цели в текущем Git-репозитории. Поле context можно передать в coord_create.",
        options: toolOptions,
        input: input({
          goal: { type: "string", minLength: 1, maxLength: 2000 },
          directory: string,
          workspace_id: string,
          max_bytes: { type: "integer", minimum: 256, maximum: 16000 },
          evidence: {
            type: "array", maxItems: 12,
            description: "Результаты Arch Tree и Codebase Memory, полученные для выбранного checkout.",
            items: input({
              kind: { type: "string", enum: ["arch_tree", "codebase_memory"] },
              project_root: string,
              reference: { type: "string", minLength: 1, maxLength: 280 },
              text: { type: "string", maxLength: 8000 },
            }, ["kind", "project_root", "reference"]),
          },
        }, ["goal"]),
        execute: (args, context) => tool("context", args as object, context),
      });
      editor.add({
        name: "create", description: "Поставить задачу в очередь. Укажите рабочую директорию или ID пространства Coord. Запуск после принятия всех задач из depends_on, если они заданы.",
        options: toolOptions,
        input: input({ role: { type: "string", enum: roles }, title: string, description: string,
          context: string, rules: string, acceptance: string, directory: string, workspace_id: string,
          worktree: { type: "boolean" }, base: string,
          model: { ...input({ provider_id: string, id: string, variant: string }, ["provider_id", "id"]),
            description: "Явная модель задачи и необязательный вариант рассуждений. Без model используется профиль исполнителя, затем сессия автора и координатор." },
          depends_on: { type: "array", items: { type: "string", minLength: 1 }, uniqueItems: true,
            description: "ID существующих задач того же координатора в том же Git-репозитории." },
          experience_ids: { type: "array", items: { type: "string", minLength: 1, maxLength: 160 },
            maxItems: 5, uniqueItems: true,
            description: "Выводы из coord_experience list для этой задачи. Передайте пустой список для контрольной задачи. Задайте одинаковую постановку, явную модель и worktree от одной базы для обеих задач." },
          acceptance_checks: { type: "array", maxItems: 20, items: input({
            id: criterionID, description: { ...string, minLength: 1, maxLength: 512 },
            kind: { type: "string", enum: ["evidence", "test", "aislop"] },
          }, ["id", "description", "kind"]), description: "Критерии с отдельными результатами проверок." },
          require_independent_review: { type: "boolean", description: "Для приёмки нужна принятая задача coord-reviewer с отчётом по этой ревизии." },
          max_acceptance_returns: { type: "integer", minimum: 0, maximum: 3,
            description: "Лимит автоматических доработок при нехватке доказательств. По умолчанию 1. После лимита вопрос передаётся координатору." },
          work_areas: { type: "array", items: { type: "string", minLength: 1 }, maxItems: 20, uniqueItems: true,
            description: "Пути относительно корня репозитория. Завершите путь символом / для включения всей директории." },
          contracts: { type: "array", maxItems: 20, items: input({
            name: string, role: { type: "string", enum: ["producer", "consumer"] },
            version: string, path: string,
          }, ["name", "role", "version", "path"]),
            description: "Именованные контракты, которые задача предоставляет или использует. Версии сравниваются на точное равенство." },
        },
          ["role", "title", "description", "acceptance"]),
        execute: async (args, context) => {
          if ("experience_ids" in (args as object)) {
            if (context.agent !== "coord-coordinator") {
              throw new Error("Выбирать опыт может координатор.");
            }
            return messageTool("create", args as object, context);
          }
          return tool("create", args as object, context);
        },
      });
      editor.add({
        name: "experience",
        description: "Опыт текущего проекта для основной сессии координатора. save публикует явный вывод lesson по принятой задаче task_id без промптов, отчётов и секретов. list возвращает ID выводов для coord_create. compare сопоставляет with_task_id и without_task_id после приёмки.",
        options: toolOptions,
        input: input({
          action: { type: "string", enum: ["save", "list", "compare"] },
          task_id: string,
          lesson: { type: "string", minLength: 1, maxLength: 2000 },
          limit: { type: "integer", minimum: 1, maximum: 100 },
          with_task_id: string,
          without_task_id: string,
        }, ["action"]),
        execute: async (args, context) => {
          if (context.agent !== "coord-coordinator"
              || (await ctx.session.get({ sessionID: context.sessionID })).parentID) {
            throw new Error("Опыт доступен основной сессии координатора.");
          }
          if ((args as { action: string }).action === "compare") {
            await refreshUsage({ session: context.sessionID, agent: context.agent });
          }
          return tool("experience", args as object, context);
        },
      });
      editor.add({
        name: "resource_check",
        description: "Проверить свободное место и доступную RAM перед тяжёлой сборкой. reason сообщает о блокировке. Координатор также видит результаты уборки своей команды.",
        options: toolOptions,
        input: input({}, []),
        execute: async (_args, context) => messageTool("resource-check", {}, context),
      });
      editor.add({
        name: "budget",
        description: "Показать расходы по задачам и ролям. Только для координатора. limits меняет явные накопительные лимиты, null снимает отдельный лимит. compare сверяет от 2 до 10 задач с одинаковой постановкой в отдельных worktree на одной базе.",
        options: toolOptions,
        input: input({
          limits: input({ tokens: limit, cost_usd: { ...limit, type: ["number", "null"] }, active_ms: limit }, []),
          task_id: string, compare: { type: "array", items: string, minItems: 2, maxItems: 10, uniqueItems: true },
        }, []),
        execute: async (args, context) => {
          if (context.agent !== "coord-coordinator" || (await ctx.session.get({ sessionID: context.sessionID })).parentID) {
            throw new Error("Бюджет доступен основной сессии координатора.");
          }
          await refreshUsage({ session: context.sessionID, agent: context.agent });
          return tool("budget", args as object, context);
        },
      });
      editor.add({
        name: "conflicts",
        description: "Проверить возможные пересечения путей и версий заявленных контрактов своих задач в одном Git-репозитории.",
        options: toolOptions,
        input: input({ task_ids: {
          type: "array", minItems: 2, maxItems: 20, uniqueItems: true, items: { type: "string", minLength: 1 },
        } }, ["task_ids"]),
        execute: async (args, context) => {
          if (context.agent !== "coord-coordinator" || (await ctx.session.get({ sessionID: context.sessionID })).parentID) {
            throw new Error("Проверка конфликтов доступна основной сессии координатора Coord.");
          }
          return tool("conflicts", args as object, context);
        },
      });
      editor.add({
        name: "decision",
        description: "Реестр архитектурных решений проекта для основной сессии координатора. list показывает действующие решения, history включает историю. record фиксирует согласованное решение. При review_required разберите совпадения ключа или компонентов, затем передайте ID из candidates в reviewed_conflicts и укажите итог разбора в review_note. В list можно открыть решение по decision_key. Укажите в replaces ID решений для замены. Действующее решение с тем же ключом обязательно включить в replaces.",
        options: toolOptions,
        input: input({
          action: { type: "string", enum: ["list", "record"] },
          decision_key: { ...string, minLength: 1, maxLength: 128 },
          decision: { ...string, minLength: 1, maxLength: 2048 },
          reason: { ...string, minLength: 1, maxLength: 2048 },
          components: { type: "array", minItems: 1, maxItems: 20, uniqueItems: true,
            items: { ...string, minLength: 1, maxLength: 128 } },
          replaces: { type: "array", maxItems: 100, uniqueItems: true,
            items: { ...string, minLength: 1, maxLength: 128 } },
          reviewed_conflicts: { type: "array", maxItems: 100, uniqueItems: true,
            items: { ...string, minLength: 1, maxLength: 128 } },
          review_note: { ...string, minLength: 1, maxLength: 2048 },
          history: { type: "boolean" },
          offset: { type: "integer", minimum: 0, maximum: 1000000 },
        }, ["action"]),
        execute: (args, context) => {
          if (context.agent !== "coord-coordinator") {
            throw new Error("Архитектурные решения ведёт координатор.");
          }
          return messageTool("decision", args as object, context);
        },
      });
      editor.add({
        name: "workspace_create", description: "Создать именованное рабочее пространство Coord для последовательных задач. Укажите каталог репозитория и при необходимости базовую ветку, например refs/heads/main.",
        options: toolOptions, input: input({ name: string, directory: string, base: string }, ["name", "directory"]),
        execute: (args, context) => tool("workspace-create", args as object, context),
      });
      editor.add({
        name: "workspace_list", description: "Показать пространства, незакрытые задачи и процессы удалённых координаторов, доступные для восстановления.",
        options: toolOptions, input: input({}, []),
        execute: async (_, context) => {
          const { workspaces } = await request<{ workspaces: Workspace[] }>(
            "workspace-list", { session: context.sessionID, agent: context.agent }, true,
          );
          const candidates = await recoveryCandidates(context);
          const owners = [...new Set(candidates.map((candidate) => candidate.coordinator))];
          const checks = await Promise.allSettled(owners.map(sessionDeleted));
          const deleted = new Set(owners.filter((_, index) => {
            const check = checks[index];
            return check.status === "fulfilled" && check.value;
          }));
          return { content: JSON.stringify({ workspaces, recoverable: candidates.filter(
            (candidate) => deleted.has(candidate.coordinator),
          ) }) };
        },
      });
      editor.add({
        name: "workspace_recover", description: "Принять пространства и задачи удалённого координатора в текущем проекте. ID прежней сессии берите из recoverable в coord_workspace_list.",
        options: toolOptions, input: input({ owner_session: string }, ["owner_session"]),
        execute: async (args, context) => {
          const { owner_session } = args as { owner_session: string };
          const candidates = await recoveryCandidates(context);
          if (!candidates.some((candidate) => candidate.coordinator === owner_session) ||
              !await sessionDeleted(owner_session)) {
            throw new Error("Координатор ещё существует или его пространства недоступны для восстановления в этом проекте.");
          }
          return tool("workspace-recover", { owner_session }, context);
        },
      });
      editor.add({
        name: "integration",
        description: "Проверка слияния в отдельном свежем рабочем месте. plan фиксирует task_ids принятых задач с worktree. status показывает очередь. Для merge, pass или fail передай текущие position и head. В details укажи команду и фактический результат проверки.",
        options: toolOptions,
        input: input({
          action: { type: "string", enum: ["plan", "status", "merge", "pass", "fail"] },
          workspace_id: string, task_ids: { type: "array", items: string },
          position: { type: "integer", minimum: 0 }, head: string, details: string,
        }, ["workspace_id", "action"]),
        execute: async (args, context) => {
          if (context.agent !== "coord-coordinator") throw new Error("Очередь интеграции ведёт координатор.");
          const step = args as { workspace_id: string; action: string };
          if (step.action !== "status") {
            const { workspaces } = await request<{ workspaces: Workspace[] }>(
              "workspace-list", { session: context.sessionID, agent: context.agent }, true,
            );
            const workspace = workspaces.find((candidate) => candidate.id === step.workspace_id);
            if (!workspace) throw new Error("Рабочее пространство не найдено.");
            await checkWorkspaceIdle(workspace.directory);
          }
          return tool("integration", step, context);
        },
      });
      editor.add({
        name: "workspace_remove", description: "Удалить рабочее пространство Coord после завершения задач и интеграции ветки. Coord сохранит каталог с локальными файлами или неинтегрированными коммитами.",
        options: toolOptions, input: input({ id: string }, ["id"]),
        execute: async (args, context) => {
          const { id } = args as { id: string };
          if (context.agent !== "coord-coordinator") throw new Error("Рабочие пространства закрывает координатор.");
          const { workspaces } = await request<{ workspaces: Workspace[] }>(
            "workspace-list", { session: context.sessionID, agent: context.agent }, true,
          );
          const workspace = workspaces.find((candidate) => candidate.id === id);
          if (workspace?.status === "ready") await checkWorkspaceIdle(workspace.directory);
          return tool("workspace-remove", { id }, context);
        },
      });
      editor.add({
        name: "list", description: "Посмотреть задачи, зависимости, блокеры запуска, сессии, отчёты, рабочие места и последние контрольные точки.",
        options: toolOptions, input: input({}, []),
        execute: (_, context) => tool("list", {}, context),
      });
      editor.add({
        name: "schedule",
        description: "Посмотреть очередь Coord и число доступных исполнителей. Координатор может задать лимиты, изменить приоритет ожидающей задачи, поставить её или свою очередь на паузу и возобновить запуск. Глубина 1 соответствует задачам координатора. null снимает лимит.",
        options: toolOptions,
        input: input({
          action: { ...string, enum: ["status", "configure", "pause", "resume", "prioritize"] },
          max_parallel: { anyOf: [{ type: "integer", minimum: 1 }, { type: "null" }] },
          max_depth: { anyOf: [{ type: "integer", minimum: 0 }, { type: "null" }] },
          task_id: string,
          priority: { type: "integer", minimum: -10, maximum: 10 },
        }, []),
        execute: (args, context) => {
          if (context.agent !== "coord-coordinator") throw new Error("Очередью управляет координатор.");
          return messageTool("schedule", args as object, context);
        },
      });
      editor.add({
        name: "send", description: "Отправить прямое сообщение в coordinator или по ID задачи из coord_recipients. Для результата используй coord_report.",
        options: toolOptions,
        input: input({ to: { ...string, maxLength: 128 }, text: { ...string, maxLength: 4096 } }, ["to", "text"]),
        execute: (args, context) => messageTool("send", args as object, context),
      });
      editor.add({
        name: "recipients", description: "Посмотреть адресатов переписки в своей группе Coord. Для следующей страницы передай next_after как after.",
        options: toolOptions,
        input: input({ after: { ...string, maxLength: 128 } }, []),
        execute: (args, context) => messageTool("recipients", args as object, context),
      });
      editor.add({
        name: "inbox", description: "Посмотреть свои входящие и отправленные сообщения Coord. Для более ранних сообщений передай next_before как before.",
        options: toolOptions,
        input: input({ before: { ...string, maxLength: 128 }, limit: { type: "integer", minimum: 1, maximum: 50 } }, []),
        execute: (args, context) => messageTool("inbox", args as object, context),
      });
      editor.add({
        name: "checkpoint", description: "Сохранить выполненную работу и следующий шаг по текущей ревизии назначенной задачи. Задача остаётся в работе.",
        options: toolOptions,
        input: input({ id: string, revision, progress: string, next_step: string }, ["id", "revision", "progress", "next_step"]),
        execute: (args, context) => tool("checkpoint", args as object, context),
      });
      editor.add({
        name: "report", description: "Сдать результат или передать блокер либо вопрос по назначенной задаче.",
        options: toolOptions,
        input: input({ id: string, revision, kind: { type: "string", enum: ["result", "blocked", "question"] }, text: string,
          checks: { type: "array", maxItems: 20, items: input({
            criterion_id: criterionID, status: verdict, details,
          }, ["criterion_id", "status", "details"]), description: "Фактические результаты проверок исполнителя, включая Aislop, если он предусмотрен." },
          review: { ...input({ task_id: string, revision, status: verdict, details },
            ["task_id", "revision", "status", "details"]),
            description: "Для coord-reviewer. ID и текущая ревизия проверяемой задачи, заключение и доказательства." } },
        ["id", "revision", "kind", "text"]),
        execute: async (args, context) => {
          if (roles.includes(context.agent)) await captureUsage(context.sessionID);
          return tool("report", args as object, context);
        },
      });
      editor.add({
        name: "decide", description: "Принять результат, вернуть на доработку, отменить или повторить неудачный запуск.",
        options: toolOptions,
        input: input({ id: string, revision, action: { type: "string", enum: ["accept", "revise", "cancel", "retry"] },
          text: string, review_task_id: { ...string, description: "ID принятой независимой задачи coord-reviewer при обязательном ревью." } },
        ["id", "revision", "action"]),
        execute: async (args, context) => {
          const decision = args as { id: string; action: string; revision: number };
          if (decision.action === "accept") {
            const task = await taskFor(context.sessionID, decision.id);
            if (task?.session_id && task.status === "reported") {
              await ctx.session.wait({ sessionID: task.session_id }, { signal: context.signal })
                .catch((error: unknown) => { if (!missingSession(error)) throw error; });
              await captureUsage(task.session_id);
            }
          }
          if (decision.action === "retry") {
            const task = await taskFor(context.sessionID, decision.id);
            if (task?.session_id && task.status === "failed" && decision.revision === task.revision &&
                [task.requester, task.coordinator].includes(context.sessionID)) {
              const session = await ctx.session.get({ sessionID: task.session_id }).catch(async (error: unknown) => {
                if (!missingSession(error)) throw error;
                await request("session-ended", { session: task.session_id, deleted: true });
              });
              if (session && sessionBusy(session.time)) {
                throw new Error("Сессия ещё выполняется. Дождись завершения хода перед повтором.");
              }
              await captureUsage(task.session_id);
            }
          }
          if (decision.action === "retry" || decision.action === "revise") await refreshUsage();
          return tool("decide", decision, context);
        },
      });
      editor.add({
        name: "progress", description: "Проверить паузу в работе и повторяющиеся вызовы. Порог задаётся в секундах. Сигнал требует проверки координатором.",
        options: toolOptions,
        input: input({ id: string, quiet_seconds: { type: "integer", minimum: 1 } }, ["id"]),
        execute: async (args, context) => {
          const { id, quiet_seconds = 900 } = args as { id: string; quiet_seconds?: number };
          if (context.agent !== "coord-coordinator") throw new Error("Проверку выполняет координатор.");
          const task = await taskFor(context.sessionID, id);
          if (!task || task.coordinator !== context.sessionID) throw new Error("Задача недоступна.");
          return { content: JSON.stringify(await inspectProgress(task, quiet_seconds)) };
        },
      });
      editor.add({
        name: "handoff", description: "Остановить исполнителя и продолжить с текущей контрольной точки в новой сессии той же роли. Только по решению координатора.",
        options: toolOptions,
        input: input({ id: string, revision }, ["id", "revision"]),
        execute: async (args, context) => {
          await refreshUsage();
          return tool("handoff", args as object, context);
        },
      });
      editor.add({
        name: "cleanup", description: "Убрать чистый worktree Coord после интеграции ветки. Проверь, что исполнитель закончил ход.",
        options: toolOptions, input: input({ id: string }, ["id"]),
        execute: async (args, context) => {
          if (context.agent !== "coord-coordinator") throw new Error("Очистку выполняет координатор.");
          const taskID = (args as { id: string }).id;
          const task = await taskFor(context.sessionID, taskID);
          if (task?.session_id) {
            const session = await ctx.session.get({ sessionID: task.session_id }).catch((error: unknown) => {
              if (!missingSession(error)) throw error;
            });
            if (session && sessionBusy(session.time)) {
              throw new Error("Сессия ещё выполняется. Дождись завершения хода.");
            }
            await captureUsage(task.session_id);
          }
          return tool("cleanup", { id: taskID }, context);
        },
      });
    });

    const interval = setInterval(schedule, 2_000);
    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({
          types: ["session.deleted", "session.execution.succeeded", "session.execution.failed",
            "session.execution.interrupted", "session.agent.selected"], signal: lifetime.signal,
        })) {
          const sessionID = event.data.sessionID;
          if (event.type === "session.agent.selected") {
            const expected = workers.get(sessionID);
            if (expected && expected !== event.data.agent) repairInBackground(sessionID);
            continue;
          }
          if (assignedSessions.has(sessionID)) {
            if (event.type === "session.deleted") {
              assignedSessions.delete(sessionID);
              await request("budget-record", { session_id: sessionID, unavailable: true }).catch((error: unknown) => {
                if (daemonWasReady) console.warn(`[Coord] Budget: ${String(error)}`);
              });
            } else {
              await captureUsage(sessionID);
            }
          }
          if (event.type !== "session.deleted" && event.type !== "session.execution.failed") continue;
          await request("session-ended", { session: event.data.sessionID, deleted: event.type === "session.deleted" })
            .then(schedule, (error: unknown) => {
              if (daemonWasReady) console.warn(`[Coord] Session event: ${String(error)}`);
            });
        }
      } catch (error) {
        if (active) console.warn(`[Coord] Session events: ${String(error)}`);
      }
    })();
    schedule();
    return () => { active = false; lifetime.abort(); clearInterval(interval); };
  },
};

export default plugin;
