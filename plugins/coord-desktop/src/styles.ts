export const tokens = {
  radius: "8px",
  gap: "8px",
  panelWidth: 440,
} as const;

export function cx(...values: Array<string | false | null | undefined>): string {
  return values.filter(Boolean).join(" ");
}
