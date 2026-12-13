export function createActivity(api) {
  const project = document.getElementById("activity-project");
  const tasks = document.getElementById("activity-tasks");
  const detail = document.getElementById("activity-detail");
  const feedback = document.getElementById("activity-feedback");
  const counts = Object.fromEntries(["running", "waiting", "closed"].map(
    (status) => [status, document.getElementById(`activity-${status}`)],
  ));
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
  let selected = "";
  let shown = false;
  let timer;
  let request;
  let projectsKey;
  let listKey;
  let detailKey;

  function element(tag, value, className) {
    const node = document.createElement(tag);
    if (value) node.textContent = value;
    if (className) node.className = className;
    return node;
  }

  function badge(status) {
    const [label, group] = states[status] ?? [status, "closed"];
    return element("span", label, `task-state task-state-${group}`);
  }

  function renderList(rows) {
    const key = JSON.stringify([selected, rows]);
    if (key === listKey) return;
    listKey = key;
    const top = tasks.scrollTop;
    const focused = tasks.contains(document.activeElement) && document.activeElement.dataset.task;
    const items = rows.map((row) => {
      const item = element("li");
      const button = element("button", "", "activity-task");
      const text = element("span", "", "activity-task-text");
      button.type = "button";
      button.dataset.task = row.id;
      button.setAttribute("aria-pressed", String(row.id === selected));
      text.append(element("strong", row.title), element("span", roles[row.role] ?? row.role));
      button.append(text, badge(row.status));
      item.append(button);
      return item;
    });
    tasks.replaceChildren(...(items.length ? items : [element("li", "Задач пока нет.", "activity-placeholder")]));
    tasks.scrollTop = top;
    if (focused) {
      items.find((item) => item.firstChild.dataset.task === focused)?.firstChild.focus({ preventScroll: true });
    }
  }

  function renderDetail(row, result) {
    const key = JSON.stringify([row, result]);
    if (key === detailKey) return;
    detailKey = key;
    if (!row) {
      detail.replaceChildren(element("h2", "Выберите задачу"));
      return;
    }
    const fields = element("dl", "", "activity-fields");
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
      project.replaceChildren(new Option("Все проекты", ""), ...options);
      project.value = data.projects.includes(current) ? current : "";
    }
    for (const [status, count] of Object.entries(counts)) count.textContent = data.counts[status];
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

  async function refresh() {
    clearTimeout(timer);
    request?.abort();
    if (!shown || document.hidden) return;
    const current = new AbortController();
    request = current;
    const params = new URLSearchParams({ project: project.value, task: selected });
    try {
      const data = await api(`/api/activity?${params}`, { signal: current.signal });
      if (request === current && !current.signal.aborted) setFeedback(render(data));
    } catch (error) {
      if (!current.signal.aborted) {
        setFeedback("Не удалось обновить задачи. Coord повторит запрос.");
        console.warn("[coord] Activity update failed", error);
      }
    } finally {
      if (request === current && !current.signal.aborted) timer = setTimeout(refresh, 3000);
    }
  }

  project.addEventListener("change", () => {
    selected = "";
    project.title = project.value;
    listKey = undefined;
    tasks.replaceChildren(element("li", "Загружаем задачи…", "activity-placeholder"));
    renderDetail();
    for (const count of Object.values(counts)) count.textContent = "–";
    refresh();
  });
  tasks.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-task]");
    if (!button || selected === button.dataset.task) return;
    selected = button.dataset.task;
    refresh();
  });
  document.addEventListener("visibilitychange", refresh);
  return (visible) => { shown = visible; refresh(); };
}
