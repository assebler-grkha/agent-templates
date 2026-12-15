import { readFile } from "node:fs/promises";
import { homedir } from "node:os";
import { join } from "node:path";
import type { Plugin } from "@opencode/plugin";
import {
  errorCodes,
  fail,
  ok,
  type ErrorCode,
  type Reply,
} from "../rpc/common.js";

export type Context = Pick<Plugin.Context, "session" | "agent">;

export type ActionInput = {
  sessionID: string;
  requestID: string;
  id?: string;
  payload?: Record<string, unknown>;
};

export type VerifiedSession = {
  id: string;
  directory: string;
  agent: string;
};

export function parseActionInput(value: unknown): ActionInput | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const record = value as Record<string, unknown>;
  if (typeof record.sessionID !== "string" || !record.sessionID) return null;
  if (typeof record.requestID !== "string" || !record.requestID) return null;
  if (record.id !== undefined && (typeof record.id !== "string" || !record.id)) return null;
  if (record.payload !== undefined && (!record.payload || typeof record.payload !== "object" || Array.isArray(record.payload))) return null;
  return {
    sessionID: record.sessionID,
    requestID: record.requestID,
    ...(record.id !== undefined ? { id: record.id as string } : {}),
    ...(record.payload !== undefined ? { payload: record.payload as Record<string, unknown> } : {}),
  };
}

export const DAEMON_TIMEOUT_MS = 5000;
const WORKFLOW_PROTOCOL = 8;
const RESERVED_PAYLOAD = new Set(["origin", "agent", "coordinator", "session", "role", "actor"]);

type Runtime = { port: number; token: string; workflow_protocol: number };

export async function verifySession(
  ctx: Context,
  sessionID: string,
  signal?: AbortSignal,
): Promise<VerifiedSession | null> {
  try {
    const session = await ctx.session.get(
      { sessionID: sessionID as Parameters<typeof ctx.session.get>[0]["sessionID"] },
      signal ? { signal } : undefined,
    );
    if (
      session.id !== sessionID ||
      session.parentID ||
      !session.location.directory ||
      session.time?.archived ||
      !session.agent
    ) {
      return null;
    }
    return {
      id: String(session.id),
      directory: String(session.location.directory),
      agent: String(session.agent),
    };
  } catch {
    return null;
  }
}

async function readRuntime(): Promise<Runtime | null> {
  try {
    const root = process.env.COORD_RUNTIME_DIR || join(homedir(), ".agent-templates", "coord");
    const runtime = JSON.parse(await readFile(join(root, "runtime.json"), "utf8")) as Partial<Runtime>;
    if (
      runtime.workflow_protocol !== WORKFLOW_PROTOCOL ||
      !Number.isInteger(runtime.port) ||
      typeof runtime.token !== "string" ||
      !runtime.token
    ) {
      return null;
    }
    return runtime as Runtime;
  } catch {
    return null;
  }
}

function statusCode(status: number): ErrorCode {
  if (status === 400) return errorCodes.invalid;
  if (status === 403) return errorCodes.forbidden;
  if (status === 404) return errorCodes.notFound;
  if (status === 409) return errorCodes.conflict;
  if (status === 429) return errorCodes.rateLimited;
  return errorCodes.offline;
}

export async function daemonCall(
  path: string,
  body: unknown,
  signal?: AbortSignal,
  timeoutMs = DAEMON_TIMEOUT_MS,
): Promise<Reply<Record<string, unknown>>> {
  const runtime = await readRuntime();
  if (!runtime) return fail(errorCodes.offline);
  const timeout = AbortSignal.timeout(timeoutMs);
  const combined = signal ? AbortSignal.any([signal, timeout]) : timeout;
  try {
    const response = await fetch(`http://127.0.0.1:${runtime.port}${path}`, {
      method: "POST",
      redirect: "error",
      signal: combined,
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${runtime.token}`,
      },
      body: JSON.stringify(body),
    });
    if (!response.ok) return fail(statusCode(response.status));
    const value = (await response.json()) as unknown;
    if (!value || typeof value !== "object" || Array.isArray(value)) {
      return fail(errorCodes.internal);
    }
    return ok(value as Record<string, unknown>);
  } catch {
    return fail(errorCodes.offline);
  }
}

export async function desktopCall(
  ctx: Context,
  mode: "read" | "command",
  action: string,
  input: ActionInput,
  signal?: AbortSignal,
): Promise<Reply<Record<string, unknown>>> {
  if (!input.sessionID || !input.requestID) return fail(errorCodes.invalid);
  const verified = await verifySession(ctx, input.sessionID, signal);
  if (!verified) return fail(errorCodes.forbidden);
  const payload = input.payload ?? {};
  if (Object.keys(payload).some((key) => RESERVED_PAYLOAD.has(key))) {
    return fail(errorCodes.invalid);
  }
  if (input.id) {
    if ("id" in payload) return fail(errorCodes.invalid);
    payload.id = input.id;
  }
  return daemonCall(
    `/opencode/desktop-${mode}`,
    {
      origin: verified.directory,
      session: verified.id,
      agent: verified.agent,
      action,
      payload,
      ...(mode === "command" ? { requestId: input.requestID } : {}),
    },
    signal,
  );
}

export async function handleAction(
  ctx: Context,
  mode: "read" | "command",
  action: string,
  input: unknown,
  signal?: AbortSignal,
): Promise<Reply<Record<string, unknown>>> {
  const request = parseActionInput(input);
  if (!request) return fail(errorCodes.invalid);
  return desktopCall(ctx, mode, action, request, signal);
}

export function reply<T>(value: T): Reply<T>;
export function reply<T = never>(code: ErrorCode, message?: string): Reply<T>;
export function reply<T>(valueOrCode: T | ErrorCode, message?: string): Reply<T> {
  if (
    typeof valueOrCode === "string" &&
    (Object.values(errorCodes) as string[]).includes(valueOrCode)
  ) {
    return fail(valueOrCode as ErrorCode, message);
  }
  return ok(valueOrCode as T);
}

export async function unsupported(
  ctx: Context,
  input: unknown,
  signal?: AbortSignal,
): Promise<Reply<Record<string, unknown>>> {
  const request = parseActionInput(input);
  if (!request) return fail(errorCodes.invalid);
  const verified = await verifySession(ctx, request.sessionID, signal);
  if (!verified) return fail(errorCodes.forbidden);
  return reply(errorCodes.unsupported, "Not available in P0");
}
