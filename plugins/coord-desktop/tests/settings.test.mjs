import assert from "node:assert/strict";
import test from "node:test";
import { readRoles } from "../src/settings.ts";

const roleIDs = [
  "coord-coordinator",
  "coord-builder",
  "coord-reviewer",
  "coord-tester",
  "coord-researcher",
];

const model = { providerID: "test-provider", id: "org/test-model" };
const catalogEntry = { ...model, enabled: true, variants: [{ id: "high" }] };

// AGENT:MOCK SDK responses for isolated tests.
function context(agents, catalog) {
  return {
    agent: {
      async get({ agentID }) {
        return { data: { id: agentID, model: agents[agentID], system: "private prompt" } };
      },
    },
    model: {
      async list() {
        return { data: catalog };
      },
    },
  };
}

test("reads only the five Coord roles and returns their model selections", async () => {
  const ctx = context({
    "coord-coordinator": { ...model, variant: "default" },
    "coord-builder": { ...model, variant: "high" },
    "coord-reviewer": { ...model, variant: "missing" },
    "coord-tester": { ...model, providerID: "other-provider" },
    unrelated: model,
  }, [catalogEntry]);
  const { get } = ctx.agent;
  const ids = [];
  ctx.agent.get = async (input) => {
    ids.push(input.agentID);
    return get(input);
  };

  assert.deepEqual(await readRoles(ctx), [
    { id: "coord-coordinator", model: "test-provider/org/test-model", available: true },
    { id: "coord-builder", model: "test-provider/org/test-model#high", available: true },
    { id: "coord-reviewer", model: "test-provider/org/test-model#missing", available: false },
    { id: "coord-tester", model: "other-provider/org/test-model", available: false },
    { id: "coord-researcher", model: null, available: null },
  ]);
  assert.deepEqual(ids, roleIDs);
});

test("reports a disabled catalog model as unavailable", async () => {
  const ctx = context({ "coord-builder": model }, [{ ...catalogEntry, enabled: false }]);
  assert.deepEqual((await readRoles(ctx)).find(({ id }) => id === "coord-builder"), {
    id: "coord-builder",
    model: "test-provider/org/test-model",
    available: false,
  });
});

test("skips the model catalog when all roles inherit", async () => {
  const ctx = context({}, []);
  ctx.model.list = async () => assert.fail("No role has a model to check");
  assert.deepEqual(await readRoles(ctx), roleIDs.map((id) => ({ id, model: null, available: null })));
});

test("reports an agent read error without exposing SDK error details", async () => {
  const ctx = context({}, []);
  const { get } = ctx.agent;
  ctx.agent.get = async (input) => {
    if (input.agentID === "coord-reviewer") throw new Error("private agent data");
    return get(input);
  };
  await assert.rejects(readRoles(ctx), { message: "Не удалось прочитать модель роли coord-reviewer." });
});

test("reports a catalog read error without marking models unavailable", async () => {
  const ctx = context({ "coord-builder": model }, []);
  ctx.model.list = async () => { throw new Error("private provider data"); };
  await assert.rejects(readRoles(ctx), { message: "Не удалось прочитать каталог моделей OpenCode." });
});
