import { Rpc } from "@opencode/plugin/rpc";
import { replySchema, requestSchema } from "./common.js";

export const Roles = Rpc.define({
  id: "coord.roles",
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
    update: {
      input: requestSchema,
      output: replySchema,
    },
    archive: {
      input: requestSchema,
      output: replySchema,
    },
  },
});
