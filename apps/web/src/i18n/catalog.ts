export const messageCatalog = {
  en: {
    documents: {
      sourceLanguage: "Source language",
      documentLanguage: "Document language",
      preserveSource: "Original source text is preserved.",
    },
  },
  es: {
    documents: {
      sourceLanguage: "Idioma de origen",
      documentLanguage: "Idioma del documento",
      preserveSource: "Se conserva el texto original de origen.",
    },
  },
} as const;

export type SupportedLocale = keyof typeof messageCatalog;
export type MessageKey = keyof typeof messageCatalog.en.documents;

/** Resolve UI copy at the boundary; unknown locales fall back to English. */
export function message(locale: string, key: MessageKey): string {
  const normalized = locale.toLowerCase();
  const catalog = messageCatalog[normalized as SupportedLocale]
    ?? messageCatalog[normalized.split('-')[0] as SupportedLocale]
    ?? messageCatalog.en;
  return catalog.documents[key];
}
