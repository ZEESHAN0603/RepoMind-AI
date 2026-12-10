import type {
  ArchNodeCategory,
  ArchitectureEdgeData,
  ArchitectureGraphData,
  ArchitectureNodeData,
  ArchitectureViewMode,
  ArchitectureViewPayload,
} from '@/types/architecture';

export const DEFAULT_CATEGORY_COLUMN: Record<ArchNodeCategory, number> = {
  frontend: 0,
  api: 1,
  authentication: 2,
  backend: 2,
  internal: 2,
  ai: 3,
  worker: 3,
  database: 4,
  utility: 4,
  external: 5,
};

/**
 * Deduplicates nodes by id and removes self-loops or dangling edges.
 */
export function sanitizeArchitectureView(
  view: ArchitectureViewPayload
): ArchitectureViewPayload {
  const seenNodeIds = new Set<string>();
  const nodes: ArchitectureNodeData[] = [];

  for (const node of view.nodes ?? []) {
    if (!node?.id || seenNodeIds.has(node.id)) continue;
    seenNodeIds.add(node.id);
    nodes.push(node);
  }

  const seenEdgeIds = new Set<string>();
  const edges: ArchitectureEdgeData[] = [];
  for (const edge of view.edges ?? []) {
    if (
      !edge?.id ||
      seenEdgeIds.has(edge.id) ||
      !edge.source ||
      !edge.target ||
      edge.source === edge.target ||
      !seenNodeIds.has(edge.source) ||
      !seenNodeIds.has(edge.target)
    ) {
      continue;
    }
    seenEdgeIds.add(edge.id);
    edges.push(edge);
  }

  return {
    ...view,
    nodes,
    edges,
  };
}

/**
 * O(N) spatial-grid check for overlapping or non-finite node positions.
 */
export function hasOverlappingPositions(
  nodes: ReadonlyArray<ArchitectureNodeData>
): boolean {
  if (nodes.length <= 1) return false;
  const cellW = 220;
  const cellH = 110;
  const grid = new Map<string, ArchitectureNodeData[]>();

  for (const node of nodes) {
    const x = node.position?.x;
    const y = node.position?.y;
    if (typeof x !== 'number' || typeof y !== 'number' || !Number.isFinite(x) || !Number.isFinite(y)) {
      return true;
    }

    const cx = Math.floor(x / cellW);
    const cy = Math.floor(y / cellH);

    for (let dx = -1; dx <= 1; dx++) {
      for (let dy = -1; dy <= 1; dy++) {
        const neighbors = grid.get(`${cx + dx}:${cy + dy}`);
        if (!neighbors) continue;
        for (const other of neighbors) {
          if (Math.abs(x - other.position.x) < cellW && Math.abs(y - other.position.y) < cellH) {
            return true;
          }
        }
      }
    }

    const key = `${cx}:${cy}`;
    const bucket = grid.get(key);
    if (bucket) bucket.push(node);
    else grid.set(key, [node]);
  }

  return false;
}

/**
 * Computes deterministic non-overlapping layered positions when existing coordinates overlap or are invalid.
 */
export function computeDeterministicLayout(
  nodes: ReadonlyArray<ArchitectureNodeData>,
  columnLookup: Record<ArchNodeCategory, number> = DEFAULT_CATEGORY_COLUMN
): ArchitectureNodeData[] {
  if (nodes.length === 0) return [];
  if (!hasOverlappingPositions(nodes)) {
    return nodes.slice();
  }

  const colCounters = new Map<number, number>();
  return nodes.map((node) => {
    const col = columnLookup[node.category] ?? 2;
    const row = colCounters.get(col) ?? 0;
    colCounters.set(col, row + 1);
    return {
      ...node,
      position: {
        x: 50 + col * 310,
        y: 60 + row * 155,
      },
    };
  });
}

/**
 * Resolves and sanitizes the active view payload while guarding against cross-repository stale cache data.
 */
export function resolveViewPayload(
  data: ArchitectureGraphData | undefined,
  repositoryId: string,
  viewMode: ArchitectureViewMode
): ArchitectureViewPayload | null {
  if (!data) return null;
  if (data.repositoryId && data.repositoryId !== repositoryId) {
    return null;
  }

  const rawView = data.views?.[viewMode] ?? {
    viewMode,
    title: 'System Overview',
    subtitle: '',
    nodes: data.nodes ?? [],
    edges: data.edges ?? [],
  };
  return sanitizeArchitectureView(rawView);
}
