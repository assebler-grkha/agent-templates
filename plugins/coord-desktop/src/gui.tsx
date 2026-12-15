import { Plugin } from "@opencode/plugin/gui";
import { setupPanel } from "./ui/panel";
import { setupSettings } from "./ui/settings";

export default Plugin.define({
  setup(ctx) {
    setupPanel(ctx);
    setupSettings(ctx);
  },
});
