export const errorCodes = {
  invalid: "invalid",
  forbidden: "forbidden",
  conflict: "conflict",
  notFound: "notFound",
  rateLimited: "rateLimited",
  offline: "offline",
  unbound: "unbound",
  unsupported: "unsupported",
  internal: "internal",
} as const;

export type ErrorCode = (typeof errorCodes)[keyof typeof errorCodes];

export type Reply<T = unknown> =
  | { state: "ok"; value: T }
  | { state: "error"; code: ErrorCode; message?: string };

export const identifier = { type: "string", minLength: 1, maxLength: 128 } as const;

export const requestSchema = {
  type: "object",
  additionalProperties: false,
  required: ["sessionID", "requestID"],
  properties: {
    sessionID: identifier,
    requestID: identifier,
    id: identifier,
    payload: { type: "object", additionalProperties: true },
  },
} as const;

export const replySchema = {
  type: "object",
  additionalProperties: false,
  required: ["state"],
  properties: {
    state: { type: "string", enum: ["ok", "error"] },
    code: { type: "string", enum: Object.values(errorCodes) },
    message: { type: "string" },
    value: { type: "object", additionalProperties: true },
  },
} as const;

export function ok<T>(value: T): Reply<T> {
  return { state: "ok", value };
}

export function fail<T = unknown>(code: ErrorCode, message?: string): Reply<T> {
  return message ? { state: "error", code, message } : { state: "error", code };
}
