import { teamRows, type Badge, type TeamRow } from "../../../tools/coord/panel/team.js";
import type { Row, View } from "./rpc";

export const roles: Record<string, string> = {
  "coord-coordinator": "Координатор", "coord-builder": "Разработчик",
  "coord-reviewer": "Ревьюер", "coord-tester": "Тестировщик", "coord-researcher": "Исследователь",
};
const states: Record<string, Badge> = {
  queued: ["В очереди", "waiting"], creating: ["Создание", "waiting"], start: ["Запуск", "waiting"],
  running: ["В работе", "running"], stopping: ["Остановка", "running"],
  reported: ["Есть отчёт", "waiting"], failed: ["Ошибка", "failed"],
  accepted: ["Принята", "closed"], cancelled: ["Отменена", "closed"],
};
export type Item = TeamRow & { mark: Badge; session?: string };

export function describe(view: View, rows: Row[], reportID?: string): Item[] {
  if (view !== "tasks") {
    return teamRows(view, rows, roles, states).map((row, i): Item => ({
      ...row, mark: row.mark ?? states[row.status ?? ""] ?? [row.status ?? "—", "closed"],
      session: typeof rows[i].session_id === "string" ? rows[i].session_id : undefined,
    }));
  }
  return rows.map((row): Item => {
    const role = roles[String(row.role)] ?? String(row.role);
    const status = String(row.status);
    const fallback = status === "cancelled"
      ? "Задача отменена, отчёт не отправлялся."
      : "Исполнитель ещё не отправил отчёт.";
    const detailPending = row.id !== reportID && Boolean(Number(row.has_report ?? 0) || Number(row.has_error ?? 0));
    return {
      id: row.id, title: String(row.title), subtitle: role,
      mark: states[status] ?? [status, "closed"],
      session: typeof row.session_id === "string" ? row.session_id : undefined,
      fields: [
        ["Исполнитель", role + " · Версия " + row.revision],
        ["Ветка", row.branch ? String(row.branch).replace(/^refs\/heads\//, "") : "Без ветки"],
        [row.error ? "Ошибка" : "Отчёт", detailPending ? "Загрузка…" :
          String(row.error || row.report || fallback)],
        ["Рабочий каталог", String(row.directory)], ["Задача Coord", row.id],
      ],
    };
  });
}
