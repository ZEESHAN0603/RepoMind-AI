import type {
  DependencyAnalysisData,
  DependencyCategory,
  DependencyModuleNode,
  DependencyRelationship,
} from '@/types/dependency';

export interface DependencyFilterState {
  categoryFilter: 'all' | DependencyCategory;
  languageFilter: string;
  folderFilter: string;
  search: string;
}

/**
 * Guards against cross-repository stale cache and deduplicates nodes and edges.
 */
export function resolveDependencyData(
  data: DependencyAnalysisData | undefined,
  repositoryId: string
): DependencyAnalysisData | null {
  if (!data) return null;
  if (data.repositoryId && data.repositoryId !== repositoryId) {
    return null;
  }

  const seenNodeIds = new Set<string>();
  const nodes: DependencyModuleNode[] = [];
  for (const node of data.nodes ?? []) {
    if (!node?.id || seenNodeIds.has(node.id)) continue;
    seenNodeIds.add(node.id);
    nodes.push(node);
  }

  const seenRelIds = new Set<string>();
  const seenPairs = new Set<string>();
  const relationships: DependencyRelationship[] = [];
  for (const rel of data.relationships ?? []) {
    if (!rel?.id || !rel.sourceModule || !rel.targetModule) continue;
    if (rel.sourceModule === rel.targetModule) continue;
    if (seenRelIds.has(rel.id)) continue;
    const pairKey = `${rel.sourceModule}->${rel.targetModule}`;
    if (seenPairs.has(pairKey)) continue;
    seenRelIds.add(rel.id);
    seenPairs.add(pairKey);
    relationships.push(rel);
  }

  return {
    ...data,
    nodes,
    relationships,
    cycles: data.cycles ?? [],
  };
}

/**
 * Filters dependency relationships by category, language, folder, and search query.
 */
export function filterDependencyRelationships(
  relationships: ReadonlyArray<DependencyRelationship>,
  filters: DependencyFilterState
): DependencyRelationship[] {
  const q = filters.search.trim().toLowerCase();
  return relationships.filter((rel) => {
    if (filters.categoryFilter !== 'all' && rel.category !== filters.categoryFilter) {
      return false;
    }
    if (filters.languageFilter !== 'all' && rel.language !== filters.languageFilter) {
      return false;
    }
    if (filters.folderFilter !== 'all') {
      const srcMatch =
        filters.folderFilter === 'root'
          ? !rel.sourcePath.includes('/')
          : rel.sourcePath.startsWith(`${filters.folderFilter}/`) ||
            rel.sourcePath === filters.folderFilter;
      const tgtMatch =
        filters.folderFilter === 'root'
          ? !rel.targetPath.includes('/')
          : rel.targetPath.startsWith(`${filters.folderFilter}/`) ||
            rel.targetPath === filters.folderFilter;
      if (!srcMatch && !tgtMatch) return false;
    }
    if (q) {
      return (
        rel.sourceModule.toLowerCase().includes(q) ||
        rel.targetModule.toLowerCase().includes(q) ||
        rel.importSpecifiers.some((s) => s.toLowerCase().includes(q))
      );
    }
    return true;
  });
}

/**
 * Computes consistent summary counts across backend responses and frontend cards.
 */
export function computeDependencySummary(data: DependencyAnalysisData | null) {
  if (!data) {
    return {
      totalModules: 0,
      totalImports: 0,
      internalCount: 0,
      externalCount: 0,
      unresolvedCount: 0,
      circularCount: 0,
    };
  }

  const unresolvedCount =
    typeof data.unresolvedCount === 'number'
      ? data.unresolvedCount
      : data.relationships.filter((r) => r.category === 'unresolved').length;

  return {
    totalModules: data.totalModules,
    totalImports: data.totalImports,
    internalCount: data.internalCount,
    externalCount: data.externalCount,
    unresolvedCount,
    circularCount: data.circularCount,
  };
}

/**
 * Computes 1-hop upstream/downstream neighbors and 2-hop indirect targets safely (cycle-resistant).
 */
export function getDirectAndIndirectNeighbors(
  relationships: ReadonlyArray<DependencyRelationship>,
  nodeId: string
) {
  const outgoing = relationships.filter(
    (r) => r.sourceModule === nodeId || r.sourcePath === nodeId
  );
  const incoming = relationships.filter(
    (r) => r.targetModule === nodeId || r.targetPath === nodeId
  );
  const directTargets = new Set(outgoing.map((r) => r.targetModule));
  const indirectSet = new Set<string>();

  for (const rel of relationships) {
    if (
      directTargets.has(rel.sourceModule) &&
      rel.targetModule !== nodeId &&
      !directTargets.has(rel.targetModule)
    ) {
      indirectSet.add(rel.targetModule);
    }
  }

  return {
    outgoing,
    incoming,
    indirect: Array.from(indirectSet).slice(0, 10),
  };
}
