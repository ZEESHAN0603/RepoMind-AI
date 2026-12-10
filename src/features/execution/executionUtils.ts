import { getRepositoryRoute } from '@/constants/routes';
import type {
  ExecutionEntryGraph,
  ExecutionFunctionSymbol,
  ExecutionGraphNode,
} from '@/types';

export function hasValidSourceLocation(
  filePath?: string | null,
  lineNumber?: number | null
): boolean {
  if (!filePath || filePath === 'unknown' || !filePath.trim()) return false;
  if (lineNumber !== undefined && lineNumber !== null && lineNumber < 1) return false;
  return true;
}

export function buildExplorerNodeLink(
  repositoryId: string,
  filePath?: string | null,
  lineNumber?: number | null
): string | null {
  if (!hasValidSourceLocation(filePath, lineNumber)) return null;
  const base = `${getRepositoryRoute(repositoryId, 'explorer')}?file=${encodeURIComponent(filePath!.trim())}`;
  if (lineNumber && lineNumber >= 1) {
    return `${base}&line=${Math.floor(lineNumber)}`;
  }
  return base;
}

export function computeNodeVisibilitySets(
  trace: ExecutionEntryGraph | null,
  expandedNodeIds: Set<string>,
  selectedNodeId: string | null
) {
  if (!trace) {
    return {
      visibleNodes: [] as ExecutionGraphNode[],
      visibleEdges: [],
      incomingSet: new Set<string>(),
      outgoingSet: new Set<string>(),
    };
  }

  const visibleNodes = trace.nodes.filter((n) => expandedNodeIds.has(n.id));
  const visibleIds = new Set(visibleNodes.map((n) => n.id));
  const visibleEdges = trace.edges.filter(
    (e) => visibleIds.has(e.source) && visibleIds.has(e.target)
  );

  const incomingSet = new Set<string>();
  const outgoingSet = new Set<string>();
  if (selectedNodeId) {
    for (const e of visibleEdges) {
      if (e.target === selectedNodeId) incomingSet.add(e.source);
      if (e.source === selectedNodeId) outgoingSet.add(e.target);
    }
  }

  return { visibleNodes, visibleEdges, incomingSet, outgoingSet };
}

export function resolveSelectedNodeDetails(
  activeTrace: ExecutionEntryGraph | null,
  functions: ExecutionFunctionSymbol[],
  selectedNodeId: string | null
): ExecutionGraphNode | ExecutionFunctionSymbol | null {
  if (!selectedNodeId) return null;
  const inTrace = activeTrace?.nodes.find((n) => n.id === selectedNodeId);
  if (inTrace) return inTrace;
  return functions.find((f) => f.id === selectedNodeId) ?? null;
}
