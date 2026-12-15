import { Command, MenuItem, Panel, Style, type Context, type PanelTab } from "@opencode/plugin/gui";
import { Show } from "solid-js";
import css from "../panel.css?inline";
import { Team } from "./views/team";

export const tab: PanelTab = { id: "team", title: "Coord", closable: "compact" };

export function setupPanel(ctx: Context) {
  const open = () => {
    const session = ctx.sessions.current();
    if (session) ctx.layout.open(ctx.id + ":team", session, { tab: "select" });
  };
  ctx.add(Style, css);
  ctx.add(Command, { id: "team", title: "Открыть команду Coord", section: "session", run: open });
  ctx.add(MenuItem, { id: "team", menu: "session.panel", title: "Coord", run: open });
  ctx.add(Panel, {
    id: "team", region: "side", width: 440,
    list: input => input.open.includes(tab.id) ? [tab] : [],
    render: props => <Show when={props.session} keyed>{session => <Team ctx={ctx} session={session}/>}</Show>,
  });
}
