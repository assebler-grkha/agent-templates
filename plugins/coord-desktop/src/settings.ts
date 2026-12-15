import type { Plugin } from "@opencode/plugin";

const roleIDs = [
  "coord-coordinator",
  "coord-builder",
  "coord-reviewer",
  "coord-tester",
  "coord-researcher",
] as const;

type SettingsContext = Pick<Plugin.Context, "agent" | "model">;

export type RoleInfo = {
  id: string;
  model: string | null;
  available: boolean | null;
};

export async function readRoles(ctx: SettingsContext): Promise<RoleInfo[]> {
  const roles = await Promise.all(roleIDs.map(async (id) => {
    try {
      const { data } = await ctx.agent.get({ agentID: id });
      return { id, model: data.model };
    } catch {
      throw new Error(`Не удалось прочитать модель роли ${id}.`);
    }
  }));
  const catalog = roles.some(({ model }) => model != null)
    ? (await ctx.model.list().catch(() => {
        throw new Error("Не удалось прочитать каталог моделей OpenCode.");
      })).data
    : [];

  return roles.map(({ id, model }) => {
    if (!model) return { id, model: null, available: null };
    const variant = model.variant === "default" ? undefined : model.variant;
    const name = `${model.providerID}/${model.id}`;
    const selected = catalog.find((item) => item.providerID === model.providerID && item.id === model.id);

    return {
      id,
      model: variant ? `${name}#${variant}` : name,
      available: Boolean(selected?.enabled && (!variant || selected.variants.some((item) => item.id === variant))),
    };
  });
}
