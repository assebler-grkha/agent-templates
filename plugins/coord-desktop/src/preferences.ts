import type { Locale } from "./i18n";

export const PREFERENCES_KEY = "coord.desktop.preferences.v1";

export type Preferences = {
  schemaVersion: 1;
  locale: Locale;
  compact: boolean;
};

export const defaultPreferences: Preferences = {
  schemaVersion: 1,
  locale: "ru",
  compact: false,
};

export function parsePreferences(value: unknown): Preferences {
  if (!value || typeof value !== "object" || Array.isArray(value)) return { ...defaultPreferences };
  const record = value as Record<string, unknown>;
  const locale: Locale = record.locale === "en" ? "en" : "ru";
  return {
    schemaVersion: 1,
    locale,
    compact: record.compact === true,
  };
}
