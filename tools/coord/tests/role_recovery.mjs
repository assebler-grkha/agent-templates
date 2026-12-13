// Run with Node 24 from the repository root. No daemon or paid model is needed.
import assert from "node:assert/strict";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { setTimeout as wait } from "node:timers/promises";
import plugin from "../../../plugins/opencode/coord.ts";

async function until(check) {
  for (let attempt = 0; attempt < 100; attempt++) {
    if (check()) return;
    await wait(10);
  }
  assert.fail("Expected role recovery did not finish");
}

test("recover only the bound active primary worker", async (t) => {
  // AGENT:MOCK In-memory OpenCode sessions and Coord transport.
  const root = await mkdtemp(join(tmpdir(), "coord-role-"));
  const old = process.env.COORD_RUNTIME_DIR;
  process.env.COORD_RUNTIME_DIR = root;
  t.after(async () => {
    if (old === undefined) delete process.env.COORD_RUNTIME_DIR;
    else process.env.COORD_RUNTIME_DIR = old;
    await rm(root, { recursive: true, force: true });
  });
  const sessionID = "worker";
  const task = { id: "task-1", role: "coord-builder", session_id: sessionID, directory: root, status: "running" };
  const session = {
    id: sessionID, agent: "build", location: { directory: root }, time: {}, cost: 0,
    tokens: { input: 0, output: 0, reasoning: 0, cache: { read: 0, write: 0 } },
  };
  const tools = {};
  const reports = [];
  let switches = 0;
  let ignoreSwitch = false;
  let notify;
  const events = [];
  t.mock.method(globalThis, "fetch", async (url, opts) => {
    const data = JSON.parse(opts.body);
    const op = new URL(url).pathname.split("/").pop();
    if (op === "report") reports.push(data);
    return Response.json({ tasks: [task], task: null, notifications: [], sessions: [] });
  });
  await writeFile(join(root, "runtime.json"), JSON.stringify({
    port: 1, token: "fixture", workflow_protocol: 4,
  }));
  const stop = await plugin.setup({
    location: { directory: root },
    tool: { transform: async (register) => register({ namespace() {}, add(tool) { tools[tool.name] = tool; } }) },
    event: { subscribe: async function* ({ types, signal }) {
      assert.ok(types.includes("session.agent.selected"));
      signal.addEventListener("abort", () => notify?.(), { once: true });
      while (!signal.aborted) {
        if (!events.length) await new Promise((resolve) => { notify = resolve; });
        if (events.length) yield events.shift();
      }
    } },
    session: {
      get: async () => ({ ...session }),
      switchAgent: async (input) => {
        assert.deepEqual(input, { sessionID, agent: task.role });
        switches++;
        if (!ignoreSwitch) session.agent = input.agent;
      },
    },
  });
  t.after(stop);
  const context = { sessionID, agent: "build", id: "call", messageID: "message" };
  const report = () => tools.report.execute({ id: task.id, revision: 1, kind: "result", text: "done" }, context);
  await until(() => session.agent === task.role); // startup reconciliation, no switch event
  assert.equal(switches, 1);
  session.agent = "coord-tester";
  events.push({ type: "session.agent.selected", data: { sessionID, agent: session.agent } });
  notify();
  await until(() => session.agent === task.role);
  assert.equal(switches, 2);
  session.agent = "build";
  await Promise.all([report(), tools.list.execute({}, context)]);
  assert.equal(switches, 3);
  assert.equal(reports[0].agent, task.role);
  assert.equal(reports[0].session, sessionID);
  assert.equal(reports[0].revision, 1);
  session.agent = "build";
  for (const status of ["stopping", "failed", "reported", "cancelled", "accepted"]) {
    task.status = status;
    await assert.rejects(report());
  }
  task.status = "running";
  await assert.rejects(tools.list.execute({}, { ...context, sessionID: "unassigned" }));
  session.parentID = "parent";
  await assert.rejects(report());
  delete session.parentID;
  session.location.directory = join(root, "other");
  await assert.rejects(report());
  session.location.directory = root;
  session.time.archived = 1;
  await assert.rejects(report());
  delete session.time.archived;
  assert.equal(switches, 3);
  ignoreSwitch = true;
  await assert.rejects(report(), /не восстановил роль/);
  assert.equal(reports.length, 1);
});
