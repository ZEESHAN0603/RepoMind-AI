import type { RepositoryFileNode } from '@/types';

export function normalizeRepoPath(path: string): string {
  return path.replace(/\\/g, '/').trim().replace(/^\/+|\/+$/g, '');
}

export function getAncestorFolderList(filePath: string): string[] {
  const parts = normalizeRepoPath(filePath).split('/').filter(Boolean);
  const folders: string[] = [];
  for (let i = 1; i < parts.length; i += 1) {
    folders.push(parts.slice(0, i).join('/'));
  }
  return folders;
}

export function getAncestorFolders(filePath: string): Record<string, boolean> {
  const expanded: Record<string, boolean> = {};
  for (const folder of getAncestorFolderList(filePath)) {
    expanded[folder] = true;
  }
  return expanded;
}

export function findDefaultFile(nodes: RepositoryFileNode[]): string | null {
  let firstFile: string | null = null;
  const walk = (list: RepositoryFileNode[]): string | null => {
    for (const node of list) {
      if (node.type === 'file') {
        if (!firstFile) firstFile = node.path;
        if (node.name.toLowerCase() === 'readme.md') return node.path;
      } else if (node.children) {
        const found = walk(node.children);
        if (found) return found;
      }
    }
    return null;
  };
  return walk(nodes) ?? firstFile;
}

export function findNodeByPath(
  nodes: RepositoryFileNode[],
  targetPath: string
): RepositoryFileNode | null {
  const normalized = normalizeRepoPath(targetPath);
  for (const node of nodes) {
    if (normalizeRepoPath(node.path) === normalized) {
      return node;
    }
    if (node.children && node.children.length > 0) {
      const found = findNodeByPath(node.children, normalized);
      if (found) return found;
    }
  }
  return null;
}

export function mergeTreeChildren(
  nodes: RepositoryFileNode[],
  parentPath: string,
  children: RepositoryFileNode[]
): RepositoryFileNode[] {
  const normalizedParent = normalizeRepoPath(parentPath);
  if (!normalizedParent) {
    return children;
  }

  let changed = false;
  const next = nodes.map((node) => {
    if (node.type !== 'folder') return node;

    const nodePath = normalizeRepoPath(node.path);
    if (nodePath === normalizedParent) {
      changed = true;
      return {
        ...node,
        hasChildren: children.length > 0,
        children,
      };
    }

    if (
      normalizedParent.startsWith(`${nodePath}/`) &&
      node.children &&
      node.children.length > 0
    ) {
      const updatedChildren = mergeTreeChildren(
        node.children,
        normalizedParent,
        children
      );
      if (updatedChildren !== node.children) {
        changed = true;
        return {
          ...node,
          children: updatedChildren,
        };
      }
    }

    return node;
  });

  return changed ? next : nodes;
}

export function filterTree(
  nodes: RepositoryFileNode[],
  query: string
): RepositoryFileNode[] {
  if (!query.trim()) return nodes;
  const q = query.trim().toLowerCase();
  const result: RepositoryFileNode[] = [];

  for (const node of nodes) {
    if (node.type === 'file') {
      if (
        node.name.toLowerCase().includes(q) ||
        node.path.toLowerCase().includes(q)
      ) {
        result.push(node);
      }
    } else if (node.children) {
      const filteredChildren = filterTree(node.children, query);
      if (filteredChildren.length > 0) {
        result.push({ ...node, children: filteredChildren });
      }
    }
  }
  return result;
}

export interface LineValidationResult {
  line: number | null;
  wasClamped: boolean;
  isInvalid: boolean;
}

export function validateLineNumber(
  requestedLine: number | string | null | undefined,
  maxLines?: number
): LineValidationResult {
  if (
    requestedLine === null ||
    requestedLine === undefined ||
    requestedLine === ''
  ) {
    return { line: null, wasClamped: false, isInvalid: false };
  }

  const parsed =
    typeof requestedLine === 'number'
      ? requestedLine
      : Number.parseInt(String(requestedLine), 10);

  if (!Number.isFinite(parsed) || Number.isNaN(parsed) || parsed < 1) {
    return { line: null, wasClamped: false, isInvalid: true };
  }

  const floored = Math.floor(parsed);
  if (maxLines !== undefined && maxLines > 0 && floored > maxLines) {
    return { line: maxLines, wasClamped: true, isInvalid: false };
  }

  return { line: floored, wasClamped: false, isInvalid: false };
}
