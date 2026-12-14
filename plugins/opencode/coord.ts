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
type TaskModel = { provider_id: string; id: string; variant?: string };
type Task = { id: string; title: string; status: string; directory: string; role: string; coordinator: string;
  requester: string; session_id: string | null; brief: string; managed: number; revision: number };
type Notice = { id: string; task_id: string; recipient: string; text: string };
type Workspace = { id: string; directory: string; status: string };
type RecoveryCandidate = { id: string; name: string; coordinator: string };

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
    const lifetime = new AbortController();

    async function request<T>(operation: string, input: object = {}, start = false): Promise<T> {
      async function send() {
        const runtime = JSON.parse(await readFile(runtimeFile, "utf8")) as { port: number; token: string; workflow_protocol?: number };
        if (runtime.workflow_protocol !== 4) throw new Error("Установленная служба Coord требует обновления протокола.");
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

    async function processTask(task: Task) {
      const brief = JSON.parse(task.brief) as {
        description: string; context: string; rules: string; acceptance: string; model?: TaskModel;
      };
      if (!task.session_id) {
        const sessionID = openCodeID("ses", task.id);
        const session = await ctx.session.get({ sessionID }).catch(async (error: unknown) => {
          if (!missingSession(error)) throw error;
          const model = await taskModel(task, brief.model);
          try {
            return await ctx.session.create({
              id: sessionID, title: marker(task), agent: task.role, model,
              location: { directory: task.directory },
              permissions: [
                { action: "external_directory", resource: "*", effect: "deny" },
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
        await request("bind", { id: task.id, session: session.id });
        workers.set(session.id, task.role);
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
          `Ограничения:\n${brief.rules}`,
          `Критерии приёмки:\n${brief.acceptance}`,
          `Передай результат через coord_report с id ${task.id} и revision ${task.revision}.`,
        ].join("\n\n"),
      });
      await request("started", { id: task.id, revision: task.revision });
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
        if (!task.session_id || (task.status !== "stopping" && !checkExistence)) continue;
        try {
          // Check the assigned session separately so a missing descendant cannot release its parent's reservation.
          const session = await ctx.session.get({ sessionID: task.session_id });
          if (["start", "running"].includes(task.status) && session.agent !== task.role) repairInBackground(task.session_id);
        } catch (error) {
          if (missingSession(error)) await request("session-ended", { session: task.session_id, deleted: true });
          else console.warn(`[Coord] ${task.id}: ${String(error)}`);
          continue;
        }
        if (task.status !== "stopping") continue;
        try {
          const signal = AbortSignal.any([lifetime.signal, AbortSignal.timeout(5_000)]);
          await stopSessionTree(task.session_id, signal);
          await request("stopped", { id: task.id, session: task.session_id, revision: task.revision });
        } catch (error) {
          console.warn(`[Coord] ${task.id}: ${String(error)}`);
        }
      }
      if (checkExistence) reconciledAt = Date.now();
    }

    async function tick() {
      const queued = await request<{ task: Task | null }>("dispatch");
      const task = queued.task;
      if (task) {
        try {
          await processTask(task);
        } catch (error) {
          await request("failed", { id: task.id, message: String(error) });
        }
      }
      const { notifications } = await request<{ notifications: Notice[] }>("notifications");
      for (const notice of notifications) {
        try {
          if (workers.has(notice.recipient)) await restoreRole(notice.recipient);
          await ctx.session.synthetic({
            sessionID: notice.recipient, id: openCodeID("msg", notice.id), delivery: "queue",
            resume: true,
            description: "Сообщение Coord",
            text: `Событие Coord по задаче ${notice.task_id}. Используй данные отчёта, чтобы продолжить процесс.\n\n${notice.text}`,
          });
          await request("ack", { id: notice.id });
        } catch (error) {
          console.warn(`[Coord] ${notice.id}: ${String(error)}`);
          await request("defer", { id: notice.id });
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
      if (operation === "report" || (operation === "list" && agent !== "coord-coordinator")) {
        agent = (await restoreRole(context.sessionID)) ?? agent;
      }
      if (agent !== "coord-coordinator" && !roles.includes(agent)) {
        throw new Error("Работа Coord доступна назначенным primary-агентам Coord.");
      }
      return request(operation, { ...input, session: context.sessionID, agent,
        key: `${context.sessionID}:${context.messageID}:${context.id}` }, true)
        .then((result) => {
          schedule();
          return { content: JSON.stringify(result) };
        });
    }

    async function taskFor(session: string, id: string) {
      const { tasks } = await request<{ tasks: Task[] }>("list", { session }, true);
      return tasks.find((task) => task.id === id);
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

    async function coordinatorDeleted(sessionID: string) {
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
    const toolOptions = { namespace: "coord", codemode: false };
    await ctx.tool.transform((editor) => {
      editor.namespace({ name: "coord", description: "Делегирование задач основным агентам OpenCode" });
      editor.add({
        name: "create", description: "Поставить задачу и запустить основную сессию. Укажите рабочую директорию или ID пространства Coord.",
        options: toolOptions,
        input: input({ role: { type: "string", enum: roles }, title: string, description: string,
          context: string, rules: string, acceptance: string, directory: string, workspace_id: string,
          worktree: { type: "boolean" }, base: string,
          model: { ...input({ provider_id: string, id: string, variant: string }, ["provider_id", "id"]),
            description: "Явная модель задачи и необязательный вариант рассуждений. Без model используется профиль исполнителя, затем сессия автора и координатор." },
        }, ["role", "title", "description", "acceptance"]),
        execute: (args, context) => tool("create", args as object, context),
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
          const checks = await Promise.allSettled(owners.map(coordinatorDeleted));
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
              !await coordinatorDeleted(owner_session)) {
            throw new Error("Координатор ещё существует или его пространства недоступны для восстановления в этом проекте.");
          }
          return tool("workspace-recover", { owner_session }, context);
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
        name: "list", description: "Посмотреть связанные задачи, сессии, отчёты и рабочие места.",
        options: toolOptions, input: input({}, []),
        execute: (_, context) => tool("list", {}, context),
      });
      editor.add({
        name: "report", description: "Сдать результат или передать блокер либо вопрос по назначенной задаче.",
        options: toolOptions,
        input: input({ id: string, revision, kind: { type: "string", enum: ["result", "blocked", "question"] }, text: string }, ["id", "revision", "kind", "text"]),
        execute: (args, context) => tool("report", args as object, context),
      });
      editor.add({
        name: "decide", description: "Принять результат, вернуть на доработку, отменить или повторить неудачный запуск.",
        options: toolOptions,
        input: input({ id: string, revision, action: { type: "string", enum: ["accept", "revise", "cancel", "retry"] }, text: string }, ["id", "revision", "action"]),
        execute: async (args, context) => {
          const decision = args as { id: string; action: string; revision: number };
          if (decision.action === "accept") {
            const task = await taskFor(context.sessionID, decision.id);
            if (task?.session_id && task.status === "reported") {
              await ctx.session.wait({ sessionID: task.session_id }, { signal: context.signal })
                .catch((error: unknown) => { if (!missingSession(error)) throw error; });
            }
          }
          return tool("decide", decision, context);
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
          }
          return tool("cleanup", { id: taskID }, context);
        },
      });
    });

    const interval = setInterval(schedule, 2_000);
    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({
          types: ["session.deleted", "session.execution.failed", "session.agent.selected"], signal: lifetime.signal,
        })) {
          if (event.type === "session.agent.selected") {
            const expected = workers.get(event.data.sessionID);
            if (expected && expected !== event.data.agent) repairInBackground(event.data.sessionID);
            continue;
          }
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
