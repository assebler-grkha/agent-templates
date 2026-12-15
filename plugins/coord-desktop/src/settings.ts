import type { Plugin } from "@opencode/plugin";

export const roleIDs = [
  "coord-coordinator",
  "coord-builder",
  "coord-reviewer",
  "coord-tester",
  "coord-researcher",
] as const;

export type RoleEntry = { id: string; label?: string };
type SettingsContext = Pick<Plugin.Context, "agent" | "model">;

export type RoleInfo = {
  id: string;
  label?: string;
  model: string | null;
  available: boolean | null;
};

export function roleList(registry?: readonly { id?: unknown; label?: unknown }[]): Array<{ id: string; label?: string }> {
  if (!Array.isArray(registry) || registry.length === 0) {
    return roleIDs.map((id) => ({ id }));
  }
  const seen = new Set<string>();
  const entries: Array<{ id: string; label?: string }> = [];
  for (const item of registry) {
    if (!item || typeof item.id !== "string" || !item.id || seen.has(item.id)) continue;
    seen.add(item.id);
    entries.push(typeof item.label === "string" && item.label ? { id: item.id, label: item.label } : { id: item.id });
  }
  return entries.length ? entries : roleIDs.map((id) => ({ id }));
}

export async function readRoles(
  ctx: SettingsContext,
  registry?: readonly { id?: unknown; label?: unknown }[],
): Promise<RoleInfo[]> {
  const entries = roleList(registry);
  const roles = await Promise.all(entries.map(async ({ id, label }) => {
    try {
      const { data } = await ctx.agent.get({ agentID: id });
      return { id, label, model: data.model };
    } catch {
      throw new Error(`Не удалось прочитать модель роли ${id}.`);
    }
  }));
  const catalog = roles.some(({ model }) => model != null)
    ? (await ctx.model.list().catch(() => {
        throw new Error("Не удалось прочитать каталог моделей OpenCode.");
      })).data
    : [];

  return roles.map(({ id, label, model }) => {
    const base = label ? { id, label } : { id };
    if (!model) return { ...base, model: null, available: null };
    const variant = model.variant === "default" ? undefined : model.variant;
    const name = `${model.providerID}/${model.id}`;
    const selected = catalog.find((item) => item.providerID === model.providerID && item.id === model.id);

    return {
      ...base,
      model: variant ? `${name}#${variant}` : name,
      available: Boolean(selected?.enabled && (!variant || selected.variants.some((item) => item.id === variant))),
    };
  });
}
