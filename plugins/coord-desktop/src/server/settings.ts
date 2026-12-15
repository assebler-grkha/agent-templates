import { unsupported, type Context } from "./common.js";

type Call = { signal: AbortSignal };

export function settingsHandlers(ctx: Context) {
  return {
    read: (input: unknown, call: Call) => unsupported(ctx, input, call.signal),
    update: (input: unknown, call: Call) => unsupported(ctx, input, call.signal),
    preview: (input: unknown, call: Call) => unsupported(ctx, input, call.signal),
  };
}
