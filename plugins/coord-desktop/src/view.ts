import { teamRows, type Badge, type TeamRow } from "../../../tools/coord/panel/team.js";
import type { Row, View } from "./rpc";

export const roles: Record<string, string> = {
  "coord-coordinator": "Координатор", "coord-builder": "Разработчик",
  "coord-reviewer": "Ревьюер", "coord-tester": "Тестировщик", "coord-researcher": "Исследователь",
};

export function roleLabels(registry?: readonly { id?: unknown; label?: unknown }[]): Record<string, string> {
  const labels = { ...roles };
  if (Array.isArray(registry)) {
    for (const item of registry) {
      if (item && typeof item.id === "string" && item.id && typeof item.label === "string" && item.label) {
        labels[item.id] = item.label;
      }
    }
  }
  return labels;
}

const states: Record<string, Badge> = {
  queued: ["В очереди", "waiting"], creating: ["Создание", "waiting"], start: ["Запуск", "waiting"],
  running: ["В работе", "running"], stopping: ["Остановка", "running"],
  reported: ["Есть отчёт", "waiting"], failed: ["Ошибка", "failed"],
  accepted: ["Принята", "closed"], cancelled: ["Отменена", "closed"],
};
export type Item = TeamRow & { mark: Badge; session?: string };

export function describe(
  view: View,
  rows: Row[],
  registry?: readonly { id?: unknown; label?: unknown }[],
): Item[] {
  const roleNames = roleLabels(registry);
  if (view !== "tasks") {
    return teamRows(view, rows, roleNames, states).map((row, i): Item => ({
      ...row, mark: row.mark ?? states[row.status ?? ""] ?? [row.status ?? "—", "closed"],
      session: typeof rows[i].session_id === "string" ? rows[i].session_id : undefined,
    }));
  }
  return rows.map((row): Item => {
    const role = roleNames[String(row.role)] ?? String(row.role);
    const status = String(row.status);
    const fallback = status === "cancelled"
      ? "Задача отменена, отчёт не отправлялся."
      : "Исполнитель ещё не отправил отчёт.";
    return {
      id: row.id, title: String(row.title), subtitle: role,
      mark: states[status] ?? [status, "closed"],
      session: typeof row.session_id === "string" ? row.session_id : undefined,
      fields: [
        ["Исполнитель", role + " · Версия " + row.revision],
        ["Ветка", row.branch ? String(row.branch).replace(/^refs\/heads\//, "") : "Без ветки"],
        [row.error ? "Ошибка" : "Отчёт", String(row.error || row.report || fallback)],
        ["Рабочий каталог", String(row.directory)], ["Задача Coord", row.id],
      ],
    };
  });
}
