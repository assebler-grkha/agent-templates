import { errorCodes, fail } from "../rpc/common.js";
import { daemonCall, parseActionInput, unsupported, verifySession, type Context } from "./common.js";

type Call = { signal: AbortSignal };

export function rolesHandlers(ctx: Context) {
  return {
    list: async (input: unknown, call: Call) => {
      const request = parseActionInput(input);
      if (!request) return fail(errorCodes.invalid);
      const verified = await verifySession(ctx, request.sessionID, call.signal);
      if (!verified) return fail(errorCodes.forbidden);
      return daemonCall("/opencode/roles", {}, call.signal);
    },
    create: (input: unknown, call: Call) => unsupported(ctx, input, call.signal),
    update: (input: unknown, call: Call) => unsupported(ctx, input, call.signal),
    archive: (input: unknown, call: Call) => unsupported(ctx, input, call.signal),
  };
}
