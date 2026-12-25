export const messageCatalog = {
  en: {
    documents: {
      documentsScreen: "Documents screen",
      inventorySummary: "Document inventory summary",
      language: "Language",
      english: "English",
      spanish: "Spanish",
      title: "Resumes and cover letters",
      description: "Review saved versions, download or compare them, upload edited files as new revisions, and archive documents you no longer want active.",
      upload: "Upload document",
      noProfileTitle: "No profile selected",
      noProfileReason: "Select or create a profile to view its documents.",
      openProfile: "Open profile",
      uploadedFiles: "Uploaded files",
      generatedRevisions: "Generated revisions",
      activeInArchive: "Active in archive",
      archived: "Archived",
      storagePolicy: "Storage policy",
      storageValue: "Local only · unverified until reviewed",
      all: "All",
      active: "Active",
      archive: "Document archive",
      loadingArchive: "Loading active and archived document revisions…",
      archiveErrorTitle: "Could not load the document archive",
      archiveErrorRecovery: "Refresh the document archive to confirm the latest saved revision states.",
      refreshArchive: "Refresh document archive",
      filterArchive: "Filter archive revisions",
      noArchivedRevisions: "No archived document revisions yet.",
      noActiveRevisions: "No active document revisions match this filter.",
      sourceLanguage: "Source language",
      documentLanguage: "Document language",
      preserveSource: "Original source text is preserved.",
    },
  },
  es: {
    documents: {
      documentsScreen: "Pantalla de documentos",
      inventorySummary: "Resumen del inventario de documentos",
      language: "Idioma",
      english: "Inglés",
      spanish: "Español",
      title: "Currículos y cartas de presentación",
      description: "Revisa las versiones guardadas, descárgalas o compáralas, sube archivos editados como nuevas revisiones y archiva los documentos que ya no quieras mantener activos.",
      upload: "Subir documento",
      noProfileTitle: "Ningún perfil seleccionado",
      noProfileReason: "Selecciona o crea un perfil para ver sus documentos.",
      openProfile: "Abrir perfil",
      uploadedFiles: "Archivos subidos",
      generatedRevisions: "Revisiones generadas",
      activeInArchive: "Activos en el archivo",
      archived: "Archivados",
      storagePolicy: "Política de almacenamiento",
      storageValue: "Solo local · sin verificar hasta su revisión",
      all: "Todos",
      active: "Activos",
      archive: "Archivo de documentos",
      loadingArchive: "Cargando revisiones activas y archivadas de documentos…",
      archiveErrorTitle: "No se pudo cargar el archivo de documentos",
      archiveErrorRecovery: "Actualiza el archivo de documentos para confirmar los estados más recientes de las revisiones guardadas.",
      refreshArchive: "Actualizar archivo de documentos",
      filterArchive: "Filtrar revisiones del archivo",
      noArchivedRevisions: "Aún no hay revisiones archivadas de documentos.",
      noActiveRevisions: "Ninguna revisión activa de documentos coincide con este filtro.",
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
