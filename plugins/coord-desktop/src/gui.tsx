import { Command, MenuItem, Panel, Plugin, SettingsPage, Style, type Context, type MountedSession, type PanelTab } from "@opencode/plugin/gui";
import { For, Show, createEffect, createMemo, createResource, createSignal, onCleanup } from "solid-js";
import { Desktop, views, type Snapshot, type View } from "./rpc";
import type { RoleInfo } from "./settings";
import type { Link } from "../../../tools/coord/panel/team.js";
import { describe, roles, type Item } from "./view";
import css from "./panel.css?inline";

const tab: PanelTab = { id: "team", title: "Coord", closable: "compact" };
const options = (Object.keys(views) as View[]).map(value => ({ value, label: views[value] }));
type Reply = { state: "ok"; snapshot: Snapshot } | { state: "offline" | "unbound" };
const messages = {
  loading: "Получаем состояние команды…", offline: "Проверьте службу Coord и повторите запрос.",
  unbound: "Выберите сессию координатора или исполнителя Coord.",
  remote: "Coord доступен на встроенном сервере OpenCode Desktop.",
};
type Field = Item["fields"][number];
const codeLabels = new Set(["Ветка", "Задача Coord", "ID"]);
const reportLabel = (label: string) => label === "Отчёт" || label === "Ошибка";

function FieldValue(props: { value: Field[1]; select: (id: string) => void }) {
  const links = () => (Array.isArray(props.value) ? props.value : []) as Link[];
  return <Show when={Array.isArray(props.value)} fallback={String(props.value)}>
    <For each={links()}>{link => link.available
      ? <button class="cd-link" onClick={() => props.select(link.id)}>{link.text}</button>
      : <div>{link.text}</div>}
    </For>
  </Show>;
}

function Details(props: { ui: Context["ui"]; item: Item; select: (id: string) => void; open: (id: string) => void }) {
  const ui = props.ui;
  const [copied, setCopied] = createSignal(false);
  let timer: ReturnType<typeof setTimeout> | undefined;
  onCleanup(() => clearTimeout(timer));
  const fields = () => props.item.fields.filter(([, value]) => value != null && value !== "");
  const meta = () => fields().filter(([label]) => !reportLabel(label));
  const report = () => fields().find(([label]) => reportLabel(label));
  function copy() {
    const clipboard = navigator.clipboard;
    if (!clipboard) return;
    void clipboard.writeText(props.item.id).then(() => {
      setCopied(true);
      clearTimeout(timer);
      timer = setTimeout(() => setCopied(false), 1500);
    }).catch(() => undefined);
  }
  return <section class="cd-details" aria-label="Подробности">
    <div class="cd-detail-head">
      <div class="cd-detail-title"><strong>{props.item.title}</strong><small>{props.item.id}</small></div>
      <span class="cd-mark" data-tone={props.item.mark[1]}>{props.item.mark[0]}</span>
    </div>
    <dl class="cd-meta">
      <For each={meta()}>{([label, value]) =>
        <div class="cd-field">
          <dt>{label}</dt>
          <dd>{codeLabels.has(label)
            ? <code class="cd-code">{String(value)}</code>
            : <FieldValue value={value} select={props.select}/>}</dd>
        </div>
      }</For>
    </dl>
    <Show when={report()}>{field => {
      const [label, value] = field();
      return <div class="cd-report" data-tone={label === "Ошибка" ? "danger" : "success"}>
        <span class="cd-report-label">{label}</span>
        <div class="cd-report-text"><FieldValue value={value} select={props.select}/></div>
      </div>;
    }}</Show>
    <div class="cd-actions">
      <Show when={props.item.session}>{id =>
        <ui.Button variant="neutral" size="small" icon="outline-arrow-up-right" onClick={() => props.open(id())}>Открыть сессию</ui.Button>
      }</Show>
      <ui.Button variant="ghost" size="small" icon="copy" onClick={copy}>{copied() ? "Скопировано" : "Скопировать ID"}</ui.Button>
    </div>
  </section>;
}

function Status(props: { ui: Context["ui"]; status: keyof typeof messages | "ok"; retry: () => void }) {
  const ui = props.ui;
  const copy = () => props.status === "unbound"
    ? ["Сессия не привязана к Coord", messages.unbound]
    : props.status === "remote"
      ? ["Нужен встроенный сервер", messages.remote]
      : ["В этом разделе пока нет записей", "Данные появятся, когда команда начнёт работу."];
  return <Show when={props.status === "loading"} fallback={
    <Show when={props.status === "offline"} fallback={
      <div class="cd-state">
        <span class="cd-state-icon"><ui.Icon name="task" size="large"/></span>
        <strong>{copy()[0]}</strong>
        <p>{copy()[1]}</p>
      </div>
    }>
      <div class="cd-state cd-state-error">
        <strong>Coord недоступен</strong>
        <p>{messages.offline}</p>
        <ui.Button variant="neutral" size="small" icon="refresh" onClick={props.retry}>Повторить</ui.Button>
      </div>
    </Show>
  }>
    <div class="cd-state">
      <ui.Loader size="large" class="cd-loader"/>
      <p>{messages.loading}</p>
    </div>
  </Show>;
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
  const count = () => data() && data()!.total > items().length ? `Показано ${items().length} из ${data()!.total}` : String(items().length);

  async function loadTask(id: string) {
    try {
      const response = await ctx.client.rpc(Desktop).snapshot(
        { sessionID: session.id, view: "tasks", task: id }, {}
      ) as Reply;
      if (selected() !== id) return;
      setStatus(response.state);
      if (response.state === "ok") {
        setDetailID(id);
        setData(response.snapshot);
      } else setData(undefined);
    } catch {
      if (selected() === id) { setStatus("offline"); setData(undefined); }
    }
  }

  function choose(id: string) {
    select(id);
    void loadTask(id);
  }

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
      const task = kind === "tasks" ? selected() : "";
      try {
        const response = await ctx.client.rpc(Desktop).snapshot(
          { sessionID: session.id, view: kind, ...(task ? { task } : {}) }, { signal }
        ) as Reply;
        if (signal.aborted) return;
        if (kind === "tasks" && selected() !== task) return;
        setStatus(response.state);
        if (response.state === "ok") {
          setDetailID(task);
          setData(response.snapshot);
          if (kind === "tasks" && response.snapshot.rows.length &&
              !response.snapshot.rows.some(row => row.id === task)) choose(response.snapshot.rows[0].id);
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
              <button type="button" aria-pressed={row.id === current()?.id} onClick={() => choose(row.id)}>
                <span class="cd-row-text"><strong>{row.title}</strong><small>{row.subtitle}</small></span>
                <span class="cd-mark" data-tone={row.mark[1]}>{row.mark[0]}</span>
              </button>
            }</For>
          </div>
        </section>
        <Details ui={ui} item={current()!} select={choose} open={open}/>
      </Show>
    </div>
    <footer class="cd-footer">
      <span class="cd-live"><i/>Только просмотр · Автообновление</span>
      <span>Coord 1.0</span>
    </footer>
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
