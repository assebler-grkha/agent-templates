import { readFile } from "node:fs/promises";
import { homedir } from "node:os";
import { join } from "node:path";
import type { Plugin } from "@opencode/plugin";
import workflow from "../../opencode/coord";
import { Desktop, type Selection } from "./rpc";
import { readRoles } from "./settings";

type Context = Parameters<NonNullable<typeof workflow.setup>>[0];

async function snapshot(ctx: Context, input: Selection, signal: AbortSignal) {
  try {
    const session = await ctx.session.get({ sessionID: input.sessionID }, { signal });
    if (session.id !== input.sessionID || session.parentID || !session.location.directory) {
      return { state: "unbound" };
    }
    const root = process.env.COORD_RUNTIME_DIR || join(homedir(), ".agent-templates", "coord");
    const runtime = JSON.parse(await readFile(join(root, "runtime.json"), "utf8")) as {
      port: number; token: string; workflow_protocol: number;
    };
    if (runtime.workflow_protocol !== 8 || !Number.isInteger(runtime.port) || !runtime.token) {
      return { state: "offline" };
    }
    const response = await fetch(`http://127.0.0.1:${runtime.port}/opencode/desktop`, {
      method: "POST", redirect: "error", signal: AbortSignal.any([signal, AbortSignal.timeout(5000)]),
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${runtime.token}` },
      body: JSON.stringify({ origin: session.location.directory, session: session.id, view: input.view, task: input.task }),
    });
    if (response.status === 403) return { state: "unbound" };
    if (!response.ok) return { state: "offline" };
    return { state: "ok", snapshot: await response.json() as unknown };
  } catch {
    // Do not surface runtime paths, response bodies or authorization details to the window.
    return { state: "offline" };
  }
}

const desktop: Parameters<typeof Plugin.define>[0] = {
  id: "coord.workflow",
  async setup(ctx) {
    await ctx.rpc.register(Desktop, {
      snapshot: (input, call) => snapshot(ctx, input as Selection, call.signal),
      roles: async () => ({ roles: await readRoles(ctx) }),
    });
    return workflow.setup(ctx);
  },
};

export default desktop;
