import { unsupported, type Context } from "./common.js";

type Call = { signal: AbortSignal };

export function workspacesHandlers(ctx: Context) {
  return {
    list: (input: unknown, call: Call) => unsupported(ctx, input, call.signal),
    create: (input: unknown, call: Call) => unsupported(ctx, input, call.signal),
    remove: (input: unknown, call: Call) => unsupported(ctx, input, call.signal),
  };
}
