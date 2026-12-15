import { Command, MenuItem, Panel, Plugin, SettingsPage, Style, type Context, type MountedSession, type PanelTab } from "@opencode/plugin/gui";
import { For, Show, createEffect, createMemo, createResource, createSignal, onCleanup } from "solid-js";
import { Desktop, views, type Snapshot, type View } from "./rpc";
import type { RoleInfo } from "./settings";
import { describe, roles, type Item } from "./view";
import css from "./panel.css?inline";

const tab: PanelTab = { id: "team", title: "Coord", closable: "compact" };
const options = (Object.keys(views) as View[]).map(value => ({ value, label: views[value] }));
type Reply = { state: "ok"; snapshot: Snapshot } | { state: "offline" | "unbound" };
const messages = {
  loading: "Получаем состояние команды…", offline: "Coord недоступен. Проверьте службу и повторите запрос.",
  unbound: "Выберите сессию координатора или исполнителя Coord.",
  remote: "Coord доступен на встроенном сервере OpenCode Desktop.",
};

function Details(props: { ui: Context["ui"]; item: Item; select: (id: string) => void; open: (id: string) => void }) {
  const ui = props.ui;
  return <section class="cd-details">
    <strong>{props.item.title}</strong>
    <dl><For each={props.item.fields}>{([label, value]) =>
      <Show when={value != null && value !== ""}>
        <dt>{label}</dt>
        <dd>{Array.isArray(value) ? <For each={value}>{link =>
          link.available ? <button class="cd-link" onClick={() => props.select(link.id)}>{link.text}</button>
            : <div>{link.text}</div>
        }</For> : value}</dd>
      </Show>
    }</For></dl>
    <Show when={props.item.session}>{id =>
      <ui.Button variant="neutral" onClick={() => props.open(id())}>Открыть сессию</ui.Button>
    }</Show>
  </section>;
}

function Team(props: { ctx: Context; session: MountedSession }) {
  const { ctx, session } = props;
  const ui = ctx.ui;
  const [view, setView] = createSignal<View>("tasks");
  const [selected, select] = createSignal("");
  const [refresh, reload] = createSignal(0);
  const [data, setData] = createSignal<Snapshot>();
  const [detailID, setDetailID] = createSignal("");
  const [status, setStatus] = createSignal<keyof typeof messages | "ok">("loading");
  const items = createMemo(() => describe(view(), data()?.rows ?? [], detailID()));
  const current = createMemo(() => items().find(row => row.id === selected()) ?? items()[0]);
  const project = () => data()?.project ?? session.directory;
  const projectName = () => project().split(/[/\\]/).filter(Boolean).at(-1) || project();

  createEffect(() => {
    refresh();
    const kind = view();
    const task = kind === "tasks" ? selected() : "";
    if (!session.server.builtin) { setStatus("remote"); return; }
    if (session.pending || ctx.layout.state(ctx.id + ":team", session) !== "visible") return;
    const controller = new AbortController();
    const { signal } = controller;
    let timer: ReturnType<typeof setTimeout>;
    async function update() {
      if (document.hidden || signal.aborted) return;
      try {
        const response = await ctx.client.rpc(Desktop).snapshot(
          { sessionID: session.id, view: kind, ...(task ? { task } : {}) }, { signal }
        ) as Reply;
        if (signal.aborted) return;
        setStatus(response.state);
        if (response.state === "ok") {
          setDetailID(task);
          setData(response.snapshot);
          if (kind === "tasks" && response.snapshot.rows.length &&
              !response.snapshot.rows.some(row => row.id === task)) select(response.snapshot.rows[0].id);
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
  }
  const open = (id: string) => ctx.tabs.open({ server: session.server.id, id }, { focus: true });
  const info = () => status() === "ok" ? "" : messages[status() as keyof typeof messages];

  return <div class="coord-desktop" data-theme={ctx.appearance.mode()}>
    <header>
      <strong title={project()}>Coord · {projectName()}</strong>
      <ui.Button variant="ghost" size="small" onClick={() => reload(v => v + 1)}>Обновить</ui.Button>
    </header>
    <div class="cd-metrics">
      <div>В работе<b>{data()?.counts.running ?? "—"}</b></div>
      <div>Ожидают<b>{data()?.counts.waiting ?? "—"}</b></div>
      <div>Завершены<b>{data()?.counts.closed ?? "—"}</b></div>
    </div>
    <ui.Select label="Представление команды" options={options} value={view()} onChange={changeView}/>
    <Show when={status() === "ok" && current()} fallback={<section role="status">
      <Show when={status() === "loading"}><ui.Loader size="small"/> </Show>
      {info() || "В этом разделе пока нет записей."}
    </section>}>
      <section class="cd-list" aria-label={views[view()]}>
        <For each={items()}>{row =>
          <button aria-pressed={row.id === current()?.id} onClick={() => select(row.id)}>
            <span><strong>{row.title}</strong><small>{row.subtitle}</small></span>
            <span class="cd-mark" data-tone={row.mark[1]}>{row.mark[0]}</span>
          </button>
        }</For>
      </section>
      <Details ui={ui} item={current()} select={select} open={open}/>
    </Show>
    <small>{data() && data()!.total > items().length ? `Показано ${items().length} из ${data()!.total} · ` : ""}
      Только просмотр · Автообновление</small>
  </div>;
}

function Settings(props: { ctx: Context }) {
  const ui = props.ctx.ui;
  const [profiles, { refetch }] = createResource(async () => {
    try {
      const result = await props.ctx.client.rpc(Desktop).roles({}) as { roles: RoleInfo[] };
      return result.roles;
    } catch { return null; }
  });
  return <ui.SettingsLayout title="Coord" description="Модели основных агентов OpenCode"
    actions={<ui.Button busy={profiles.loading} onClick={() => void refetch()}>Обновить</ui.Button>}>
    <ui.SettingsSection footer="Настройки профилей применяются к новым сессиям.">
      <For each={profiles()} fallback={<p>{profiles.loading ? "Загрузка…" : "Не удалось получить настройки ролей."}</p>}>
        {row => <ui.SettingsRow title={roles[row.id] ?? row.id}
          description={row.model ?? (row.id === "coord-coordinator" ? "Выбирается в сессии" : "По модели вызывающей сессии")}>
          {row.available === false ? "Недоступна" : ""}
        </ui.SettingsRow>}
      </For>
    </ui.SettingsSection>
  </ui.SettingsLayout>;
}

export default Plugin.define({
  setup(ctx) {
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
    ctx.add(SettingsPage, { id: "coord", title: "Coord", render: () => <Settings ctx={ctx}/> });
  },
});
