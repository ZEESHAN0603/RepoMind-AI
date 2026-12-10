import type { DocumentationDocument } from '@/types/documentation';

/**
 * Filters cached/fetched documentation strictly to the active repositoryId.
 */
export function resolveDocumentsForRepo(
  docs: ReadonlyArray<DocumentationDocument> | undefined,
  repositoryId: string
): DocumentationDocument[] {
  if (!docs || docs.length === 0) return [];
  return docs.filter((d) => !d.repositoryId || d.repositoryId === repositoryId);
}

/**
 * Returns true if the document is marked stale/outdated after repository updates or reanalysis.
 */
export function isDocumentStale(doc: Pick<DocumentationDocument, 'status'> | null | undefined): boolean {
  if (!doc) return false;
  return doc.status === 'stale' || (doc.status as string) === 'outdated';
}

/**
 * Computes workspace empty-state copy for ungenerated repositories vs missing single sections.
 */
export function getDocumentationEmptyState(
  docs: ReadonlyArray<DocumentationDocument>,
  selectedType: string,
  sectionLabel: string,
  isGenerating: boolean
) {
  const isRepoEmpty = docs.length === 0;
  return {
    isRepoEmpty,
    title: isRepoEmpty
      ? 'No documentation generated yet'
      : `Section "${sectionLabel || selectedType}" not generated yet`,
    description: isRepoEmpty
      ? 'Generate evidence-grounded technical documentation from your indexed codebase.'
      : 'Generate this documentation section from the repository analysis.',
    actionLabel: isGenerating
      ? 'Generating...'
      : isRepoEmpty
        ? 'Generate All Documentation'
        : 'Generate Section',
  };
}
