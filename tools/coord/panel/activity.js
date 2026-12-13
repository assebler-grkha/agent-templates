import { teamRows, views } from "./team.js";

const roles = {
  "coord-builder": "Разработчик",
  "coord-reviewer": "Ревьюер",
  "coord-tester": "Тестировщик",
  "coord-researcher": "Исследователь",
};
const states = {
  queued: ["В очереди", "waiting"],
  creating: ["Создаёт сессию", "waiting"],
  start: ["Запускается", "waiting"],
  running: ["В работе", "running"],
  stopping: ["Останавливается", "running"],
  reported: ["Есть отчёт", "waiting"],
  failed: ["Ошибка", "waiting"],
  accepted: ["Принята", "closed"],
  cancelled: ["Отменена", "closed"],
};

function element(tag, value, className) {
  const node = document.createElement(tag);
  if (value) node.textContent = value;
  if (className) node.className = className;
  return node;
}

function badge(status, mark) {
  const [label, group] = mark ?? states[status] ?? [status, "closed"];
  return element("span", label, `task-state task-state-${group}`);
}

function listItem(row, selected) {
  const item = element("li");
  const button = element("button", "", "activity-task");
  const text = element("span", "", "activity-task-text");
  button.type = "button";
  button.dataset.task = row.id;
  button.setAttribute("aria-pressed", String(row.id === selected));
  text.append(element("strong", row.title), element("span", row.subtitle ?? roles[row.role] ?? row.role));
  if (row.share != null) {
    const progress = element("progress");
    progress.value = row.share;
    progress.setAttribute("aria-label", "Доля токенов в выборке");
    text.append(progress);
  }
  button.append(text, badge(row.status, row.mark));
  item.append(button);
  return item;
}

function showRows(tasks, rows, view, selected, followSelection) {
  const top = tasks.scrollTop;
  const focused = tasks.contains(document.activeElement) && document.activeElement.dataset.task;
  const items = rows.map((row) => listItem(row, selected));
  const empty = view === "tasks" ? "Задач пока нет." : "В этом разделе пока нет записей.";
  tasks.replaceChildren(...(items.length ? items : [element("li", empty, "activity-placeholder")]));
  tasks.scrollTop = top;
  if (focused) {
    items.find((item) => item.firstChild.dataset.task === focused)?.firstChild.focus({ preventScroll: true });
  }
  if (followSelection) {
    const current = tasks.querySelector('[aria-pressed="true"]');
    if (current) {
      tasks.scrollTop += current.getBoundingClientRect().top - tasks.getBoundingClientRect().top;
      current.focus({ preventScroll: true });
    }
  }
}

function showDetail(detail, row, result, view) {
  if (!row) {
    detail.replaceChildren(element("h2", view === "tasks" ? "Выберите задачу" : "Подробности"));
    return;
  }
  const fields = element("dl", "", "activity-fields");
  if (row.fields) {
    for (const [label, value] of row.fields) {
      if (value == null || value === "") continue;
      const entry = element("dd");
      if (Array.isArray(value)) {
        for (const link of value) {
          const target = element(link.available ? "button" : "div", link.text, link.available ? "activity-link" : "");
          if (link.available) {
            target.type = "button";
            target.dataset.task = link.id;
          }
          entry.append(target);
        }
      } else entry.textContent = value;
      fields.append(element("dt", label), entry);
    }
    detail.replaceChildren(element("h2", row.title), badge(row.status, row.mark), fields);
    return;
  }
  const directory = row.branch ? `${row.directory}\nВетка ${row.branch.replace(/^refs\/heads\//, "")}` : row.directory;
  for (const [label, value] of [
    ["Роль", roles[row.role] ?? row.role],
    ["Рабочий каталог", directory],
    ["Сессия OpenCode", row.session_id ?? "Ещё не запущена"],
    ["Задача Coord", `${row.id} · Версия ${row.revision}`],
  ]) fields.append(element("dt", label), element("dd", value));
  const message = result.error || result.report || "Исполнитель ещё не отправил отчёт.";
  detail.replaceChildren(
    element("h2", row.title), badge(row.status), fields,
    element("h3", result.error ? "Ошибка" : "Отчёт"), element("p", message, "activity-report"),
  );
}

export function createActivity(api) {
  const project = document.getElementById("activity-project");
  const tasks = document.getElementById("activity-tasks");
  const detail = document.getElementById("activity-detail");
  const feedback = document.getElementById("activity-feedback");
  const nav = document.getElementById("activity-views");
  const picker = document.getElementById("activity-view");
  const decisionKind = document.getElementById("decision-kind");
  const heading = document.getElementById("activity-list-title");
  const counts = Object.fromEntries(["running", "waiting", "closed"].map(
    (status) => [status, document.getElementById(`activity-${status}`)],
  ));
  let view = "tasks";
  let selected = "";
  let followSelection = false;
  let shown = false;
  let timer;
  let request;
  let projectsKey;
  let listKey;
  let detailKey;

  function renderList(rows) {
    const key = JSON.stringify([view, selected, rows]);
    if (key === listKey) return;
    listKey = key;
    showRows(tasks, rows, view, selected, followSelection);
    followSelection = false;
  }

  function renderDetail(row, result) {
    const key = JSON.stringify([view, row, result]);
    if (key === detailKey) return;
    detailKey = key;
    showDetail(detail, row, result, view);
  }

  function render(data) {
    const key = JSON.stringify(data.projects);
    if (key !== projectsKey) {
      const current = project.value;
      projectsKey = key;
      const names = data.projects.map((path) => path.split(/[/\\]/).filter(Boolean).at(-1) ?? path);
      const options = data.projects.map((path, index) => {
        const name = names[index];
        const label = names.indexOf(name) === names.lastIndexOf(name) ? name : `${name} · ${path}`;
        const option = new Option(label, path);
        option.title = path;
        return option;
      });
      if (current && !data.projects.includes(current)) options.push(new Option(current, current));
      project.replaceChildren(new Option("Все проекты", ""), ...options);
      project.value = current;
    }
    for (const [status, count] of Object.entries(counts)) count.textContent = data.counts[status];
    if (view !== "tasks") {
      const rows = teamRows(queryView(), data.rows, roles, states);
      const row = rows.find((item) => item.id === selected) ?? rows[0];
      selected = row?.id ?? "";
      renderList(rows);
      renderDetail(row);
      return data.total > rows.length
        ? `Показано записей ${rows.length} из ${data.total}. Данные обновляются автоматически.`
        : "Данные обновляются автоматически";
    }
    selected = data.detail?.id ?? "";
    renderList(data.tasks);
    renderDetail(data.tasks.find((row) => row.id === selected), data.detail);
    const total = Object.values(data.counts).reduce((sum, count) => sum + count, 0);
    return total > data.tasks.length
      ? `Показано ${data.tasks.length} из ${total} задач. Данные обновляются автоматически.`
      : "Данные обновляются автоматически";
  }

  function setFeedback(message) {
    if (feedback.textContent !== message) feedback.textContent = message;
  }

  function queryView() {
    return view === "decisions" ? decisionKind.value : view;
  }

  async function refresh() {
    clearTimeout(timer);
    request?.abort();
    if (!shown || document.hidden) return;
    const current = new AbortController();
    request = current;
    const params = new URLSearchParams({ project: project.value, task: selected, view: queryView() });
    try {
      const data = await api(`/api/activity?${params}`, { signal: current.signal });
      if (request === current && !current.signal.aborted) setFeedback(render(data));
    } catch (error) {
      if (!current.signal.aborted) {
        setFeedback("Не удалось обновить данные. Coord повторит запрос.");
        console.warn("[coord] Activity update failed", error);
      }
    } finally {
      if (request === current && !current.signal.aborted) timer = setTimeout(refresh, 3000);
    }
  }

  function changeView(next) {
    view = next;
    decisionKind.hidden = view !== "decisions";
    heading.textContent = views[view];
    picker.value = view;
    for (const button of nav.children) {
      if (button.dataset.view === view) button.setAttribute("aria-current", "page");
      else button.removeAttribute("aria-current");
    }
    selected = "";
    followSelection = false;
    project.title = project.value;
    listKey = undefined;
    tasks.replaceChildren(element("li", "Загружаем данные…", "activity-placeholder"));
    renderDetail();
    for (const count of Object.values(counts)) count.textContent = "–";
    refresh();
  }
  for (const [key, name] of Object.entries(views)) {
    const button = element("button", name);
    button.type = "button";
    button.dataset.view = key;
    if (key === view) button.setAttribute("aria-current", "page");
    button.addEventListener("click", () => { if (view !== key) changeView(key); });
    nav.append(button);
    picker.add(new Option(name, key));
  }
  picker.addEventListener("change", () => changeView(picker.value));
  decisionKind.addEventListener("change", () => changeView("decisions"));
  project.addEventListener("change", () => changeView(view));
  function selectRow(event) {
    const button = event.target.closest("button[data-task]");
    if (!button || selected === button.dataset.task) return;
    selected = button.dataset.task;
    followSelection = detail.contains(button);
    detail.scrollTop = 0;
    refresh();
  }
  tasks.addEventListener("click", selectRow);
  detail.addEventListener("click", selectRow);
  document.addEventListener("visibilitychange", refresh);
  return (visible) => { shown = visible; refresh(); };
}
