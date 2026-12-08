import type { ExplorerService } from './intelligence.service';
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

function resolveMonacoLanguage(filePath: string, backendLanguage?: string | null): string {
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

export class ApiExplorerService implements ExplorerService {
  async getFileTree(
    repositoryId: string,
    maxDepth?: number
  ): Promise<RepositoryFileNode[]> {
    const query = maxDepth !== undefined ? `?max_depth=${maxDepth}` : '';
    const res = await apiFetch(`/repositories/${repositoryId}/files${query}`);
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
    return data;
  }

  async getFileIntelligence(
    repositoryId: string,
    filePath: string
  ): Promise<FileIntelligence> {
    const res = await apiFetch(
      `/repositories/${repositoryId}/files/content?path=${encodeURIComponent(filePath)}`
    );

    if (!res.ok) {
      const errJson = await res.json().catch(() => null);
      throw new Error(
        errJson?.detail ||
          errJson?.error?.message ||
          `Failed to load file '${filePath}': HTTP ${res.status}`
      );
    }

    const data = await res.json();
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
    };
  }
}

export const apiExplorerService = new ApiExplorerService();
