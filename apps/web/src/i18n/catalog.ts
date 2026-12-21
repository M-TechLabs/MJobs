export const messageCatalog = {
  en: {
    documents: {
      language: "Language",
      english: "English",
      spanish: "Spanish",
      title: "Resumes and cover letters",
      description: "Review saved versions, download or compare them, upload edited files as new revisions, and archive documents you no longer want active.",
      upload: "Upload document",
      uploadedFiles: "Uploaded files",
      generatedRevisions: "Generated revisions",
      activeInArchive: "Active in archive",
      archived: "Archived",
      storagePolicy: "Storage policy",
      storageValue: "Local only · unverified until reviewed",
      all: "All",
      active: "Active",
      archive: "Document archive",
      sourceLanguage: "Source language",
      documentLanguage: "Document language",
      preserveSource: "Original source text is preserved.",
    },
  },
  es: {
    documents: {
      language: "Idioma",
      english: "Inglés",
      spanish: "Español",
      title: "Currículos y cartas de presentación",
      description: "Revisa las versiones guardadas, descárgalas o compáralas, sube archivos editados como nuevas revisiones y archiva los documentos que ya no quieras mantener activos.",
      upload: "Subir documento",
      uploadedFiles: "Archivos subidos",
      generatedRevisions: "Revisiones generadas",
      activeInArchive: "Activos en el archivo",
      archived: "Archivados",
      storagePolicy: "Política de almacenamiento",
      storageValue: "Solo local · sin verificar hasta su revisión",
      all: "Todos",
      active: "Activos",
      archive: "Archivo de documentos",
      sourceLanguage: "Idioma de origen",
      documentLanguage: "Idioma del documento",
      preserveSource: "Se conserva el texto original de origen.",
    },
  },
} as const;

export type SupportedLocale = keyof typeof messageCatalog;
export type MessageKey = keyof typeof messageCatalog.en.documents;
export const LOCALE_STORAGE_KEY = 'mjobs.ui.locale';

export function supportedLocale(value: string | null | undefined): SupportedLocale {
  const normalized = value?.toLowerCase().split('-')[0];
  return normalized === 'es' ? 'es' : 'en';
}

/** Resolve UI copy at the boundary; unknown locales fall back to English. */
export function message(locale: string, key: MessageKey): string {
  const normalized = locale.toLowerCase();
  const catalog = messageCatalog[normalized as SupportedLocale]
    ?? messageCatalog[normalized.split('-')[0] as SupportedLocale]
    ?? messageCatalog.en;
  return catalog.documents[key];
}
