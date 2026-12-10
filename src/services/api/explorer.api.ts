import type {
  ExplorerService,
  FileIntelligenceOptions,
  FileTreeOptions,
} from './intelligence.service';
import type { CodeSymbol, FileIntelligence, RepositoryFileNode } from '@/types';
import { apiFetch } from './client';

const EXTENSION_MONACO_LANG: Record<string, string> = {
  ts: 'typescript',
  tsx: 'typescript',
  mts: 'typescript',
  cts: 'typescript',
  js: 'javascript',
  jsx: 'javascript',
  mjs: 'javascript',
  cjs: 'javascript',
  py: 'python',
  pyw: 'python',
  go: 'go',
  json: 'json',
  md: 'markdown',
  markdown: 'markdown',
  rs: 'rust',
  java: 'java',
  cpp: 'cpp',
  cc: 'cpp',
  hpp: 'cpp',
  c: 'c',
  h: 'c',
  cs: 'csharp',
  rb: 'ruby',
  php: 'php',
  sh: 'shell',
  bash: 'shell',
  zsh: 'shell',
  ps1: 'powershell',
  sql: 'sql',
  html: 'html',
  htm: 'html',
  css: 'css',
  scss: 'scss',
  less: 'less',
  yaml: 'yaml',
  yml: 'yaml',
  xml: 'xml',
  toml: 'ini',
  ini: 'ini',
  dockerfile: 'dockerfile',
};

export function resolveMonacoLanguage(filePath: string, backendLanguage?: string | null): string {
  const fileName = filePath.split('/').pop()?.toLowerCase() ?? '';
  if (fileName === 'dockerfile') return 'dockerfile';
  const ext = fileName.includes('.') ? fileName.split('.').pop() ?? '' : '';
  if (ext && EXTENSION_MONACO_LANG[ext]) {
    return EXTENSION_MONACO_LANG[ext];
  }
  if (backendLanguage) {
    const normalized = backendLanguage.toLowerCase();
    if (normalized === 'c++') return 'cpp';
    if (normalized === 'c#') return 'csharp';
    return normalized;
  }
  return 'plaintext';
}

function mapSymbolKind(symbolType: string): CodeSymbol['kind'] {
  if (symbolType === 'class') return 'class';
  if (symbolType === 'interface') return 'interface';
  if (symbolType === 'endpoint') return 'endpoint';
  if (symbolType === 'hook') return 'hook';
  return 'function';
}

function mapTreeNode(raw: any): RepositoryFileNode {
  return {
    id: raw.id,
    name: raw.name,
    path: raw.path,
    type: raw.type === 'folder' ? 'folder' : 'file',
    language: raw.language ?? undefined,
    sizeBytes: raw.size_bytes ?? raw.sizeBytes ?? 0,
    isBinary: Boolean(raw.is_binary ?? raw.isBinary),
    hasChildren: Boolean(
      raw.has_children ??
        raw.hasChildren ??
        (Array.isArray(raw.children) && raw.children.length > 0)
    ),
    children: Array.isArray(raw.children) ? raw.children.map(mapTreeNode) : undefined,
  };
}

export class ApiExplorerService implements ExplorerService {
  async getFileTree(
    repositoryId: string,
    maxDepthOrOptions?: number | FileTreeOptions
  ): Promise<RepositoryFileNode[]> {
    const options: FileTreeOptions =
      typeof maxDepthOrOptions === 'number'
        ? { maxDepth: maxDepthOrOptions }
        : maxDepthOrOptions ?? {};

    const params = new URLSearchParams();
    if (options.maxDepth !== undefined) {
      params.set('max_depth', String(options.maxDepth));
    }
    if (options.parentPath !== undefined) {
      params.set('parent_path', options.parentPath);
    }
    if (options.search !== undefined && options.search.trim()) {
      params.set('search', options.search.trim());
    }

    const qs = params.toString();
    const res = await apiFetch(
      `/repositories/${repositoryId}/files${qs ? `?${qs}` : ''}`,
      { signal: options.signal }
    );
    if (!res.ok) {
      const errJson = await res.json().catch(() => null);
      throw new Error(
        errJson?.detail ||
          errJson?.error?.message ||
          `Failed to load file tree: ${res.statusText}`
      );
    }

    const data = await res.json();
    if (!Array.isArray(data)) return [];
    return data.map(mapTreeNode);
  }

  async getFileIntelligence(
    repositoryId: string,
    filePath: string,
    options?: FileIntelligenceOptions
  ): Promise<FileIntelligence> {
    const snapshotId = options?.snapshotId ?? undefined;
    const endpoint = snapshotId
      ? `/repositories/${repositoryId}/snapshots/${encodeURIComponent(snapshotId)}/files/content?path=${encodeURIComponent(filePath)}`
      : `/repositories/${repositoryId}/files/content?path=${encodeURIComponent(filePath)}`;

    const res = await apiFetch(endpoint, { signal: options?.signal });

    if (!res.ok) {
      const errJson = await res.json().catch(() => null);
      throw new Error(
        errJson?.detail ||
          errJson?.error?.message ||
          `Failed to load file '${filePath}': HTTP ${res.status}`
      );
    }

    const data = await res.json();
    if (snapshotId) {
      const language = resolveMonacoLanguage(filePath, data.language);
      const isBinary = Boolean(data.is_binary);
      const isTruncated = Boolean(data.is_truncated);
      const sourceAvailable = !isBinary;
      const notice =
        typeof data.notice === 'string'
          ? data.notice
          : 'Repository intelligence and AI analysis still reflect the latest ingested snapshot.';

      return {
        path: data.path || filePath,
        language,
        content: typeof data.content === 'string' ? data.content : '',
        explanation: isBinary
          ? `Binary file (${data.size_bytes ?? 0} bytes) in historical snapshot preview. Source preview is disabled.`
          : `Historical snapshot preview (${data.line_count ?? 0} lines). ${notice}`,
        confidence: 'verified',
        symbols: [],
        relatedFiles: [],
        dependencies: [],
        sourceReferences: [],
        isBinary,
        isTruncated,
        sourceAvailable,
        sourceUnavailableReason: isBinary
          ? 'Binary file preview is disabled.'
          : undefined,
        sizeBytes: data.size_bytes ?? 0,
        lineCount: data.line_count ?? 0,
        snapshotContext: data.snapshot_context || 'historical_preview',
        snapshotId: data.snapshot_id || snapshotId,
        commitSha: data.commit_sha ?? undefined,
      };
    }

    const rawSymbols = Array.isArray(data.symbols) ? data.symbols : [];
    const symbols: CodeSymbol[] = rawSymbols.map((sym: any) => ({
      id: sym.id,
      name: sym.name,
      kind: mapSymbolKind(sym.symbol_type),
      startLine: sym.start_line,
      endLine: sym.end_line,
      signature: sym.signature || `${sym.name}()`,
      summary:
        sym.docstring ||
        `${sym.visibility || 'public'} ${sym.symbol_type} ${sym.name}`,
      confidence: 'verified' as const,
    }));

    const imports: string[] = Array.isArray(data.imports) ? data.imports : [];
    const relatedFiles: string[] = Array.isArray(data.related_files)
      ? data.related_files
      : [];
    const language = resolveMonacoLanguage(filePath, data.language);
    const isBinary = Boolean(data.is_binary);
    const isTruncated = Boolean(data.is_truncated);
    const sourceAvailable = data.source_available !== false;
    const sourceUnavailableReason =
      typeof data.source_unavailable_reason === 'string'
        ? data.source_unavailable_reason
        : undefined;

    const explanation = isBinary
      ? `Binary file (${data.size_bytes ?? 0} bytes). Source preview is disabled.`
      : !sourceAvailable
        ? sourceUnavailableReason ||
          `File metadata is indexed at "${filePath}", but source text is not currently available on disk.`
        : symbols.length > 0
          ? `Indexed ${language} file (${data.line_count ?? 0} lines) containing ${symbols.length} extracted symbol(s) and ${imports.length} import(s).`
          : `Indexed ${language} file (${data.line_count ?? 0} lines) with ${imports.length} detected import(s).`;

    return {
      path: data.path || filePath,
      language,
      content: typeof data.content === 'string' ? data.content : '',
      explanation,
      confidence: symbols.length > 0 || sourceAvailable ? 'verified' : 'inferred',
      symbols,
      relatedFiles,
      dependencies: imports,
      sourceReferences: symbols.map((s) => ({
        label: s.name,
        line: s.startLine,
      })),
      isBinary,
      isTruncated,
      sourceAvailable,
      sourceUnavailableReason,
      sizeBytes: data.size_bytes ?? 0,
      lineCount: data.line_count ?? 0,
      snapshotContext: data.snapshot_context || 'latest',
    };
  }
}

export const apiExplorerService = new ApiExplorerService();
