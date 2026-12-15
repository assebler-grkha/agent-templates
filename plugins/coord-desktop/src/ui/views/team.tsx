import type { Context, MountedSession } from "@opencode/plugin/gui";
import { For, Show, createEffect, createMemo, createSignal, onCleanup } from "solid-js";
import { Desktop, views, type Snapshot, type View } from "../../rpc";
import { describe } from "../../view";
import { Details } from "./details";
import { Status, type StatusKind } from "./status";

type Reply = { state: "ok"; snapshot: Snapshot } | { state: "offline" | "unbound" };
const options = (Object.keys(views) as View[]).map(value => ({ value, label: views[value] }));

export function Team(props: { ctx: Context; session: MountedSession }) {
  const { ctx, session } = props;
  const ui = ctx.ui;
  const [view, setView] = createSignal<View>("tasks");
  const [selected, select] = createSignal("");
  const [refresh, reload] = createSignal(0);
  const [data, setData] = createSignal<Snapshot>();
  const [status, setStatus] = createSignal<StatusKind>("loading");
  const items = createMemo(() => describe(view(), data()?.rows ?? []));
  const current = createMemo(() => items().find(row => row.id === selected()) ?? items()[0]);
  const project = () => data()?.project ?? session.directory;
  const projectName = () => project().split(/[/\\]/).filter(Boolean).at(-1) || project();
  const count = () => data() && data()!.total > items().length ? `Показано ${items().length} из ${data()!.total}` : String(items().length);

  createEffect(() => {
    refresh();
    const kind = view();
    if (!session.server.builtin) { setStatus("remote"); return; }
    if (session.pending || ctx.layout.state(ctx.id + ":team", session) !== "visible") return;
    const controller = new AbortController();
    const { signal } = controller;
    let timer: ReturnType<typeof setTimeout>;
    async function update() {
      if (document.hidden || signal.aborted) return;
      try {
        const response = await ctx.client.rpc(Desktop).snapshot(
          { sessionID: session.id, view: kind }, { signal }
        ) as Reply;
        if (signal.aborted) return;
        setStatus(response.state);
        if (response.state === "ok") {
          setData(response.snapshot);
          if (kind === "tasks" && response.snapshot.rows.length &&
              !response.snapshot.rows.some(row => row.id === selected())) select(response.snapshot.rows[0].id);
        } else setData(undefined);
      } catch {
        if (!signal.aborted) { setStatus("offline"); setData(undefined); }
      } finally {
        if (!signal.aborted) timer = setTimeout(update, 5000);
      }
    }
    const visibility = () => reload(v => v + 1);
    document.addEventListener("visibilitychange", visibility);
    onCleanup(() => {
      controller.abort();
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", visibility);
    });
    void update();
  });

  function changeView(next: View) {
    setData(undefined);
    setStatus("loading");
    select("");
    setView(next);
    reload(v => v + 1);
  }
  const open = (id: string) => ctx.tabs.open({ server: session.server.id, id }, { focus: true });

  return <div class="coord-desktop" data-theme={ctx.appearance.mode()}>
    <header class="cd-header">
      <div class="cd-brand">
        <span class="cd-logo" aria-hidden="true"><ui.Icon name="outline-worktree" size="normal"/></span>
        <strong>Coord</strong>
        <span class="cd-project" title={project()}>{projectName()}</span>
      </div>
      <ui.Tooltip value="Обновить">
        <ui.IconButton icon="refresh" label="Обновить" variant="ghost-muted" onClick={() => reload(v => v + 1)}/>
      </ui.Tooltip>
    </header>
    <div class="cd-body">
      <div class="cd-metrics" aria-label="Сводка команды">
        <div class="cd-metric" data-tone="running"><span class="cd-metric-label"><i/>В работе</span><b>{data()?.counts.running ?? "—"}</b></div>
        <div class="cd-metric" data-tone="waiting"><span class="cd-metric-label"><i/>Ожидают</span><b>{data()?.counts.waiting ?? "—"}</b></div>
        <div class="cd-metric" data-tone="closed"><span class="cd-metric-label"><i/>Завершены</span><b>{data()?.counts.closed ?? "—"}</b></div>
      </div>
      <ui.Select class="cd-select" label="Представление команды" options={options} value={view()} onChange={changeView}/>
      <Show when={status() === "ok" && current()} fallback={<Status ui={ui} status={status()} retry={() => reload(v => v + 1)}/>}>
        <section class="cd-list-section" aria-label={views[view()]}>
          <div class="cd-section-head"><span>{views[view()]}</span><small>{count()}</small></div>
          <div class="cd-list">
            <For each={items()}>{row =>
              <button type="button" aria-pressed={row.id === current()?.id} onClick={() => select(row.id)}>
                <span class="cd-row-text"><strong>{row.title}</strong><small>{row.subtitle}</small></span>
                <span class="cd-mark" data-tone={row.mark[1]}>{row.mark[0]}</span>
              </button>
            }</For>
          </div>
        </section>
        <Details ui={ui} item={current()!} select={select} open={open}/>
      </Show>
    </div>
    <footer class="cd-footer">
      <span class="cd-live"><i/>Только просмотр · Автообновление</span>
      <span>Coord 1.0</span>
    </footer>
  </div>;
}
