import { SettingsPage, type Context } from "@opencode/plugin/gui";
import { RolesSettings } from "./settings/roles";

export function setupSettings(ctx: Context) {
  ctx.add(SettingsPage, { id: "coord", title: "Coord", render: () => <RolesSettings ctx={ctx}/> });
}
