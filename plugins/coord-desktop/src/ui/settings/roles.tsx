import type { Context } from "@opencode/plugin/gui";
import { For, createResource } from "solid-js";
import { Desktop } from "../../rpc";
import type { RoleInfo } from "../../settings";
import { roles } from "../../view";

export function RolesSettings(props: { ctx: Context }) {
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
        {row => <ui.SettingsRow title={row.label ?? roles[row.id] ?? row.id}
          description={row.model ?? (row.id === "coord-coordinator" ? "Выбирается в сессии" : "По модели вызывающей сессии")}>
          {row.available === false ? "Недоступна" : ""}
        </ui.SettingsRow>}
      </For>
    </ui.SettingsSection>
  </ui.SettingsLayout>;
}
