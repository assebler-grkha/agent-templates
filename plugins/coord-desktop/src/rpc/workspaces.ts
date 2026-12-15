import { Rpc } from "@opencode/plugin/rpc";
import { replySchema, requestSchema } from "./common.js";

export const Workspaces = Rpc.define({
  id: "coord.workspaces",
  events: {},
  methods: {
    list: {
      input: requestSchema,
      output: replySchema,
    },
    create: {
      input: requestSchema,
      output: replySchema,
    },
    remove: {
      input: requestSchema,
      output: replySchema,
    },
  },
});
