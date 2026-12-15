import type { Context } from "@opencode/plugin/gui";
import { For, Show, createSignal, onCleanup } from "solid-js";
import type { Item } from "../../view";
import { FieldValue } from "./field-value";

const codeLabels = new Set(["Ветка", "Задача Coord", "ID"]);
const reportLabel = (label: string) => label === "Отчёт" || label === "Ошибка";

export function Details(props: { ui: Context["ui"]; item: Item; select: (id: string) => void; open: (id: string) => void }) {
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
