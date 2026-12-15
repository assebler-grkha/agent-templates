import { Rpc } from "@opencode/plugin/rpc";
export * from "./rpc/common.js";
export { Roles } from "./rpc/roles.js";
export { Settings } from "./rpc/settings.js";
export { Resources } from "./rpc/resources.js";
export { Workspaces } from "./rpc/workspaces.js";
export { Knowledge } from "./rpc/knowledge.js";

export const views = {
  tasks: "Задачи", team: "Команда", graph: "Граф", resources: "Ресурсы", workspaces: "Рабочие места",
  messages: "Сообщения", history: "История", decisions: "Приёмка", architecture: "Решения проекта", experience: "Опыт команды",
};
export type View = keyof typeof views;
export type Selection = { sessionID: string; view: View; task?: string };
export type Row = { id: string; [key: string]: unknown };
export type Snapshot = {
  project: string;
  counts: { running: number; waiting: number; closed: number };
  rows: Row[];
  total: number;
};

const identifier = { type: "string", minLength: 1, maxLength: 128 } as const;

export const Desktop = Rpc.define({
  id: "coord.desktop",
  events: {},
  methods: {
    snapshot: {
      input: {
        type: "object", additionalProperties: false, required: ["sessionID", "view"],
        properties: { sessionID: identifier, view: { type: "string", enum: Object.keys(views) }, task: identifier },
      },
      output: {
        type: "object", additionalProperties: false, required: ["state"],
        properties: {
          state: { type: "string", enum: ["ok", "unbound", "offline"] },
          snapshot: { type: "object", required: ["project", "counts", "rows", "total"],
            properties: { project: { type: "string" }, counts: { type: "object" },
              rows: { type: "array", items: { type: "object" } }, total: { type: "integer" } },
            additionalProperties: false },
        },
      },
    },
    roles: {
      input: { type: "object", properties: {}, additionalProperties: false },
      output: { type: "object", required: ["roles"], additionalProperties: false,
        properties: { roles: { type: "array", items: { type: "object" } } } },
    },
  },
});
