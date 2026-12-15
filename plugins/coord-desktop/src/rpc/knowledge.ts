import { Rpc } from "@opencode/plugin/rpc";
import { replySchema, requestSchema } from "./common.js";

export const Knowledge = Rpc.define({
  id: "coord.knowledge",
  events: {},
  methods: {
    list: {
      input: requestSchema,
      output: replySchema,
    },
    save: {
      input: requestSchema,
      output: replySchema,
    },
    remove: {
      input: requestSchema,
      output: replySchema,
    },
  },
});
