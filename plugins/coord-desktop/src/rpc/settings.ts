import { Rpc } from "@opencode/plugin/rpc";
import { replySchema, requestSchema } from "./common.js";

export const Settings = Rpc.define({
  id: "coord.settings",
  events: {},
  methods: {
    read: {
      input: requestSchema,
      output: replySchema,
    },
    update: {
      input: requestSchema,
      output: replySchema,
    },
    preview: {
      input: requestSchema,
      output: replySchema,
    },
  },
});
