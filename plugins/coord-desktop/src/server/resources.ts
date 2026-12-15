import { unsupported, type Context } from "./common.js";

type Call = { signal: AbortSignal };

export function resourcesHandlers(ctx: Context) {
  return {
    status: (input: unknown, call: Call) => unsupported(ctx, input, call.signal),
    cleanup: (input: unknown, call: Call) => unsupported(ctx, input, call.signal),
  };
}
