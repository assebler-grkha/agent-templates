import type { Context } from "@opencode/plugin/gui";
import { Show } from "solid-js";

export const messages = {
  loading: "Получаем состояние команды…", offline: "Проверьте службу Coord и повторите запрос.",
  unbound: "Выберите сессию координатора или исполнителя Coord.",
  remote: "Coord доступен на встроенном сервере OpenCode Desktop.",
};

export type StatusKind = keyof typeof messages | "ok";

export function Status(props: { ui: Context["ui"]; status: StatusKind; retry: () => void }) {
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
