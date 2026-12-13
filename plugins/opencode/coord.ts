import type { Plugin } from "@opencode/plugin";
import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { homedir } from "node:os";
import { join } from "node:path";
import { promisify } from "node:util";

const coordHome = join(homedir(), ".agent-templates");
const roles = ["coord-builder", "coord-reviewer", "coord-tester", "coord-researcher"];
const python = promisify(execFile);

type ToolContext = { sessionID: string; agent: string; messageID: string; id: string };
type Task = { id: string; title: string; status: string; directory: string; role: string;
  requester: string; session_id: string | null; brief: string; managed: number };
type Notice = { id: string; task_id: string; recipient: string; text: string };

function openCodeID(prefix: "ses" | "msg", key: string) {
  return `${prefix}_${createHash("sha256").update(key).digest("hex").slice(0, 26)}`;
}

function marker(task: Task) {
  return `Coord ${task.id} · ${task.title}`;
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

    async function request<T>(operation: string, input: object = {}, start = false): Promise<T> {
      async function send() {
        const runtime = JSON.parse(await readFile(runtimeFile, "utf8")) as { port: number; token: string };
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
        startDaemon ??= python("python", [join(coordHome, "tools", "coord", "cli.py"), "start"],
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

    async function processTask(task: Task) {
      if (!task.session_id) {
        const sessionID = openCodeID("ses", task.id);
        const session = await ctx.session.get({ sessionID }).catch(async () => {
          const parent = await ctx.session.get({ sessionID: task.requester });
          try {
            return await ctx.session.create({
              id: sessionID, title: marker(task), agent: task.role, model: parent.model,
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
        return;
      }
      const brief = JSON.parse(task.brief) as { description: string; context: string; rules: string; acceptance: string };
      await ctx.session.prompt({
        sessionID: task.session_id,
        id: openCodeID("msg", task.id),
        delivery: "queue",
        resume: true,
        text: [
          `Задача Coord ${task.id} · ${task.title}`,
          `Рабочая директория: ${task.directory}`,
          `Постановка:\n${brief.description}`,
          `Контекст:\n${brief.context}`,
          `Ограничения:\n${brief.rules}`,
          `Критерии приёмки:\n${brief.acceptance}`,
          `Передай результат через coord_report с id ${task.id}.`,
        ].join("\n\n"),
      });
      await request("started", { id: task.id });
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
    }

    function schedule() {
      if (!active || currentTick) return;
      currentTick = tick().catch((error: unknown) => {
        if (daemonWasReady) console.warn(`[Coord] Dispatcher: ${String(error)}`);
        daemonWasReady = false;
      }).finally(() => { currentTick = undefined; });
    }

    function tool(operation: string, input: object, context: ToolContext) {
      if (context.agent !== "coord-coordinator" && !roles.includes(context.agent)) {
        throw new Error("Работа Coord доступна назначенным primary-агентам Coord.");
      }
      return request(operation, { ...input, session: context.sessionID, agent: context.agent,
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

    const string = { type: "string" } as const;
    const input = (properties: object, required: string[]) => ({
      type: "object" as const, properties, required, additionalProperties: false,
    });
    const toolOptions = { namespace: "coord", codemode: false };
    await ctx.tool.transform((editor) => {
      editor.namespace({ name: "coord", description: "Делегирование задач основным агентам OpenCode" });
      editor.add({
        name: "create", description: "Поставить задачу и автоматически запустить основную сессию.",
        options: toolOptions,
        input: input({ role: { type: "string", enum: roles }, title: string, description: string,
          context: string, rules: string, acceptance: string, directory: string,
          worktree: { type: "boolean" }, base: string }, ["role", "title", "description", "acceptance", "directory"]),
        execute: (args, context) => tool("create", args as object, context),
      });
      editor.add({
        name: "list", description: "Посмотреть связанные задачи, сессии, отчёты и рабочие места.",
        options: toolOptions, input: input({}, []),
        execute: (_, context) => tool("list", {}, context),
      });
      editor.add({
        name: "report", description: "Сдать результат или передать блокер либо вопрос по назначенной задаче.",
        options: toolOptions,
        input: input({ id: string, kind: { type: "string", enum: ["result", "blocked", "question"] }, text: string }, ["id", "kind", "text"]),
        execute: (args, context) => tool("report", args as object, context),
      });
      editor.add({
        name: "decide", description: "Принять результат, вернуть на доработку, отменить или повторить неудачный запуск.",
        options: toolOptions,
        input: input({ id: string, action: { type: "string", enum: ["accept", "revise", "cancel", "retry"] }, text: string }, ["id", "action"]),
        execute: async (args, context) => {
          const decision = args as { id: string; action: string };
          if (decision.action === "accept" || decision.action === "cancel") {
            const task = await taskFor(context.sessionID, decision.id);
            if (task?.session_id && task.status === "reported") {
              await ctx.session.wait({ sessionID: task.session_id }, { signal: context.signal });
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
            const session = await ctx.session.get({ sessionID: task.session_id });
            if (session.time.busy) throw new Error("Сессия ещё выполняется. Дождись завершения хода.");
          }
          return tool("cleanup", { id: taskID }, context);
        },
      });
    });

    const interval = setInterval(schedule, 2_000);
    schedule();
    return () => { active = false; clearInterval(interval); };
  },
};

export default plugin;
