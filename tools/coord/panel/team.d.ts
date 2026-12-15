export type Badge = [string, string];
export type Link = { id: string; text: string; available: boolean };
export type TeamRow = {
  id: string; title: string; subtitle: string; mark?: Badge; status?: string;
  fields: [string, string | number | null | undefined | Link[]][];
};
export const views: Record<string, string>;
export function teamRows(
  view: string, rows: { id: string }[], roles: Record<string, string>, states: Record<string, Badge>
): TeamRow[];
