import { unsupported, type Context } from "./common.js";

type Call = { signal: AbortSignal };

export function knowledgeHandlers(ctx: Context) {
  return {
    list: (input: unknown, call: Call) => unsupported(ctx, input, call.signal),
    save: (input: unknown, call: Call) => unsupported(ctx, input, call.signal),
    remove: (input: unknown, call: Call) => unsupported(ctx, input, call.signal),
  };
}
