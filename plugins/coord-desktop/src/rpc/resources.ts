import { Rpc } from "@opencode/plugin/rpc";
import { replySchema, requestSchema } from "./common.js";

export const Resources = Rpc.define({
  id: "coord.resources",
  events: {},
  methods: {
    status: {
      input: requestSchema,
      output: replySchema,
    },
    cleanup: {
      input: requestSchema,
      output: replySchema,
    },
  },
});
