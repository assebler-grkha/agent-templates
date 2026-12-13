export const views = {
  tasks: "Задачи", team: "Команда", graph: "Граф", workspaces: "Рабочие места",
  history: "История", messages: "Сообщения", resources: "Ресурсы", decisions: "Решения",
};

const workspaceStates = {
  ready: ["Готово", "running"], creating: ["Создание", "waiting"],
  integrating: ["Интеграция", "waiting"], removed: ["Удалено", "closed"], original: ["Проект", "closed"],
};
const messages = {
  delivered: ["Доставлено", "running"], pending: ["В очереди", "waiting"], discarded: ["Отозвано", "closed"],
};
const events = {
  created: "Поставлена задача", checkpoint: "Сохранён прогресс", accepted: "Принята задача",
  cancelled: "Задача отменена", revised: "Возврат на доработку", retried: "Повторный запуск",
  acceptance_check: "Проверка условий приёмки",
};
const outcomes = { passed: "Пройдена", returned: "Доработка", escalated: "Нужна проверка" };
const blocked = {
  dependency: "Нужна приёмка предшественника", queue_paused: "Очередь на паузе",
  task_paused: "Задача на паузе", max_parallel: "Все места заняты",
  max_depth: "Достигнут предел глубины", budget: "Исчерпан бюджет",
};
const number = new Intl.NumberFormat("ru-RU", { useGrouping: "always" });
const cost = new Intl.NumberFormat("ru-RU", { style: "currency", currency: "USD", maximumFractionDigits: 6 });
const dateTime = new Intl.DateTimeFormat("ru-RU", { dateStyle: "long", timeStyle: "medium" });
const time = new Intl.DateTimeFormat("ru-RU", { timeStyle: "short" });

function date(value, format = dateTime) {
  if (!value) return "Дата неизвестна";
  const parsed = new Date(value);
  return Number.isNaN(parsed.valueOf()) ? "Дата неизвестна" : format.format(parsed);
}

function resources(row) {
  const measured = row.observed_sessions > 0;
  const seconds = Math.round(row.active_ms / 1000);
  const duration = seconds >= 60 ? `${Math.floor(seconds / 60)} мин ${seconds % 60} с` : `${seconds} с`;
  const models = row.observed_models.map((model) => `${model.provider_id}/${model.id}`);
  const incomplete = row.unavailable_sessions || row.unobserved_sessions;
  return {
    subtitle: measured ? `${number.format(row.tokens)} токенов · ${duration}` : row.title,
    mark: [measured ? cost.format(row.cost_usd) : "Нет данных", incomplete ? "waiting" : "closed"],
    fields: [
      ["Задача", row.title], ["Проект", row.project], ["Модель", models.join(", ") || "Не определена"],
      ["Сессии с данными", `${row.observed_sessions} из ${row.assigned_sessions}`],
      ["Недоступные сессии", row.unavailable_sessions || null],
      ["Токены", measured ? `Вход ${number.format(row.input_tokens)} · Выход ${number.format(row.output_tokens)} · Рассуждения ${number.format(row.reasoning_tokens)}` : null],
      ["Кеш", measured ? `Чтение ${number.format(row.cache_read_tokens)} · Запись ${number.format(row.cache_write_tokens)}` : null],
      ["Активное время", measured ? duration : null],
      ["Стоимость по оценке OpenCode", measured ? cost.format(row.cost_usd) : null],
      ["Последнее измерение", measured ? date(row.latest_sample_at_ms) : null],
    ],
  };
}

function architectureRows(rows) {
  const keys = new Map(rows.map((row) => [row.id, row.decision_key]));
  const related = (references) => references.length ? references.map((id) => ({
    id, available: keys.has(id), text: keys.has(id) ? `${keys.get(id)} · ${id}` : id,
  })) : null;
  return rows.map((row) => ({
    id: row.id, title: row.decision_key, subtitle: row.components.join(" · "),
    mark: row.superseded_by ? ["Заменено", "closed"] : ["Действует", "running"],
    fields: [
      ["Решение", row.decision], ["Причина", row.reason], ["Компоненты", row.components.join(" · ")],
      ["Заменено решением", row.superseded_by ? related([row.superseded_by]) : null],
      ["Заменяет", related(row.replaces)], ["Разбор противоречий", row.review_note],
      ["Совместимо с", related(row.reviewed_conflicts.filter((id) => !row.replaces.includes(id)))],
      ["Принято", date(row.created_at)], ["Проект", row.project], ["ID решения", row.id],
    ],
  }));
}

export function teamRows(view, rows, roles, states) {
  if (view === "architecture") return architectureRows(rows);
  const role = (key) => key === "coord-coordinator" ? "Координатор" : roles[key] ?? key;
  const status = (key) => states[key]?.[0] ?? key;
  const ids = new Set(rows.map((row) => row.id));
  const links = (items) => items.length ? items.map((item) => ({
    id: item.id, available: ids.has(item.id), text: `${item.title} · ${status(item.status)}`,
  })) : null;
  const tokens = view === "resources" ? rows.reduce((sum, row) => sum + row.tokens, 0) : 0;
  return rows.map((row) => {
    const current = { id: row.id, status: row.status };
    const project = ["Проект", row.project];
    const task = ["Задача", row.task_title];
    const reason = blocked[row.blocked_by] ?? row.blocked_by;
    switch (view) {
      case "team":
        return {
          ...current, title: role(row.role), subtitle: row.task_title,
          fields: [
            ["Сессия OpenCode", row.session_id ?? "Ещё не запущена"], task,
            ["Параллельная работа", row.max_parallel == null ? null : `Занято ${row.occupied_slots} из ${row.max_parallel} мест`],
            ["Причина ожидания", reason], ["Приоритет", row.priority],
            ["Рабочий каталог", row.directory], ["Ветка", row.branch], project, ["Задача Coord", row.id],
          ],
        };
      case "graph": {
        const waiting = row.dependencies.filter((item) => item.status !== "accepted");
        return {
          ...current, title: row.title,
          subtitle: row.dependencies.length ? "← " + row.dependencies.map((item) => item.title).join(", ") : "Без зависимостей",
          fields: [
            ["Предшественники", links(row.dependencies) ?? "Без зависимостей"], ["Исполнитель", role(row.role)],
            ["Причина ожидания", reason ?? (waiting.length && row.status === "queued" ? blocked.dependency : null)],
            ["Зависимые задачи", links(row.dependents)], ["Дочерние задачи", links(row.children)],
            ["Родительская задача", row.parent_id], project, ["Задача Coord", row.id],
          ],
        };
      }
      case "workspaces":
        return {
          ...current, title: row.name, subtitle: row.branch || row.directory, mark: workspaceStates[row.status],
          fields: [["Каталог", row.directory], ["Ветка", row.branch], ["Базовая ветка", row.base],
            ["Задача Coord", row.kind === "task" ? row.id.slice(5) : null], project,
            ["Создано", row.created_at ? date(row.created_at) : null]],
        };
      case "messages":
        return {
          ...current, title: `${role(row.from_role) ?? row.from_address} → ${role(row.to_role) ?? row.to_address}`,
          subtitle: row.text, mark: messages[row.state] ?? [row.state, "closed"],
          fields: [["Получатель", row.to_address], ["Дата и время", date(row.created_at)], ["Сообщение", row.text],
            ["Отправитель", row.from_address], task, project],
        };
      case "resources":
        return {
          ...current, title: role(row.role), ...resources(row),
          share: tokens && row.observed_sessions ? row.tokens / tokens : null,
        };
      case "experience":
        return {
          ...current, title: row.task_title, subtitle: role(row.role), mark: ["Принята", "running"],
          fields: [
            ["Вывод", row.lesson], ["Исполнитель", role(row.role)], ["Сохранено", date(row.created_at)],
            project, ["Задача Coord", row.task_id], ["ID записи AgentDB", row.id],
          ],
        };
      default:
        return {
          ...current, title: events[row.kind] ?? status(row.status), subtitle: row.task_title,
          mark: [date(row.created_at, time), states[row.status]?.[1] ?? "closed"],
          fields: [task, ["Дата и время", date(row.created_at)], ["Результат проверки", outcomes[row.outcome]],
            ["Предыдущий статус", status(row.previous_status)], ["Статус", status(row.status)],
            ["Версия", row.revision], ["Ревью", row.review_task_id], project, ["Задача Coord", row.task_id]],
        };
    }
  });
}
