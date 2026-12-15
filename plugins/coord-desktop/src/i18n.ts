export type Locale = "ru" | "en";

export const supportedLocales: readonly Locale[] = ["ru", "en"];
export let locale: Locale = "ru";

export function setLocale(next: Locale): void {
  if (supportedLocales.includes(next)) locale = next;
}

export function tr(text: string, values?: Record<string, string | number>): string {
  if (!values) return text;
  return text.replace(/\{([a-zA-Z0-9_]+)\}/g, (match, key: string) =>
    key in values ? String(values[key]) : match,
  );
}
