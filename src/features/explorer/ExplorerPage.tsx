import Editor, { type OnMount } from '@monaco-editor/react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  FileCode,
  FileWarning,
  Folder,
  FolderOpen,
  History,
  Loader2,
  RotateCcw,
  Search,
  Sparkles,
  X,
} from 'lucide-react';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { toast } from 'sonner';
import { ConfidenceBadge } from '@/components/common/ConfidenceBadge';
import { EmptyState } from '@/components/common/EmptyState';
import { ErrorState } from '@/components/common/ErrorState';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { ScrollArea } from '@/components/ui/scroll-area';
import { Skeleton } from '@/components/ui/skeleton';
import { getRepositoryRoute } from '@/constants/routes';
import { cn } from '@/lib/utils';
import { explorerService } from '@/services';
import { apiFetch } from '@/services/api/client';
import { useExplorerStore } from '@/stores/explorer.store';
import { useThemeStore } from '@/stores/theme.store';
import type { CodeSymbol, RepositoryFileNode } from '@/types';
import {
  findDefaultFile,
  findNodeByPath,
  getAncestorFolderList,
  getAncestorFolders,
  mergeTreeChildren,
  normalizeRepoPath,
  validateLineNumber,
} from './explorerUtils';

interface SnapshotSummary {
  id: string;
  commit_sha?: string | null;
  snapshot_tag: string;
  status: string;
  is_latest: boolean;
  is_active: boolean;
}

export function ExplorerPage() {
  const { id = '' } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const queryClient = useQueryClient();
  const theme = useThemeStore((state) => state.theme);

  const storedRepoState = useExplorerStore((state) => state.getRepoState(id));
  const setRepoState = useExplorerStore((state) => state.setRepoState);

  const rawRequestedFile = searchParams.get('file') || '';
  const requestedFile = rawRequestedFile ? normalizeRepoPath(rawRequestedFile) : '';
  const requestedLineParam = searchParams.get('line');

  const initialFile = requestedFile || storedRepoState.activeFile || '';
  const [openTabs, setOpenTabs] = useState<string[]>(() => {
    if (requestedFile) {
      return storedRepoState.openTabs.includes(requestedFile)
        ? storedRepoState.openTabs
        : [...storedRepoState.openTabs, requestedFile];
    }
    return storedRepoState.openTabs;
  });
  const [activeFile, setActiveFile] = useState<string>(initialFile);
  const [fileSearch, setFileSearch] = useState('');
  const [debouncedSearch, setDebouncedSearch] = useState('');
  const [expandedFolders, setExpandedFolders] = useState<Record<string, boolean>>(() => ({
    ...storedRepoState.expandedFolders,
    ...(initialFile ? getAncestorFolders(initialFile) : {}),
  }));
  const [loadedFolders, setLoadedFolders] = useState<Record<string, RepositoryFileNode[]>>({});
  const [loadingFolders, setLoadingFolders] = useState<Record<string, boolean>>({});
  const [folderErrors, setFolderErrors] = useState<Record<string, string>>({});
  const [selectedSymbol, setSelectedSymbol] = useState<CodeSymbol | null>(null);
  const [pendingLine, setPendingLine] = useState<string | number | null>(requestedLineParam);
  const [copied, setCopied] = useState(false);
  const [mobilePanel, setMobilePanel] = useState<'files' | 'code' | 'ai'>('code');

  const editorRef = useRef<Parameters<OnMount>[0] | null>(null);
  const decorationsRef = useRef<{ clear: () => void } | null>(null);
  const prevRepoIdRef = useRef<string>(id);

  // Debounce file tree search
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedSearch(fileSearch.trim());
    }, 250);
    return () => window.clearTimeout(timer);
  }, [fileSearch]);

  // Reset local component state when switching repositories
  useEffect(() => {
    if (prevRepoIdRef.current === id) return;
    prevRepoIdRef.current = id;

    const repoState = useExplorerStore.getState().getRepoState(id);
    const nextFile = requestedFile || repoState.activeFile || '';
    const nextTabs = requestedFile
      ? repoState.openTabs.includes(requestedFile)
        ? repoState.openTabs
        : [...repoState.openTabs, requestedFile]
      : repoState.openTabs;

    setActiveFile(nextFile);
    setOpenTabs(nextTabs);
    setExpandedFolders({
      ...repoState.expandedFolders,
      ...(nextFile ? getAncestorFolders(nextFile) : {}),
    });
    setLoadedFolders({});
    setLoadingFolders({});
    setFolderErrors({});
    setFileSearch('');
    setDebouncedSearch('');
    setSelectedSymbol(null);
    setPendingLine(requestedLineParam);
  }, [id, requestedFile, requestedLineParam]);

  // Sync URL ?file= and ?line= changes into state
  useEffect(() => {
    if (requestedFile && requestedFile !== activeFile) {
      setActiveFile(requestedFile);
      setOpenTabs((prev) =>
        prev.includes(requestedFile) ? prev : [...prev, requestedFile]
      );
      setExpandedFolders((prev) => ({
        ...prev,
        ...getAncestorFolders(requestedFile),
      }));
    }
    if (requestedLineParam !== null) {
      setPendingLine(requestedLineParam);
    }
  }, [requestedFile, requestedLineParam, activeFile]);

  // Persist explorer selection per repository so navigating across views preserves it
  useEffect(() => {
    if (!id) return;
    setRepoState(id, {
      activeFile,
      openTabs,
      expandedFolders,
    });
  }, [id, activeFile, openTabs, expandedFolders, setRepoState]);

  // Snapshots query for B7-HF historical preview awareness
  const snapshotsQuery = useQuery({
    queryKey: ['repository-snapshots', id],
    queryFn: async () => {
      const res = await apiFetch(`/repositories/${id}/snapshots`);
      if (!res.ok) return [] as SnapshotSummary[];
      const data = await res.json();
      return Array.isArray(data) ? (data as SnapshotSummary[]) : [];
    },
    enabled: Boolean(id),
  });

  const activeSnap = useMemo(
    () => snapshotsQuery.data?.find((s) => s.is_active) ?? null,
    [snapshotsQuery.data]
  );
  const isHistoricalPreview = Boolean(activeSnap && !activeSnap.is_latest);
  const snapshotScope = isHistoricalPreview && activeSnap ? activeSnap.id : 'latest';

  const selectLatestMutation = useMutation({
    mutationFn: async () => {
      const res = await apiFetch(`/repositories/${id}/snapshots/select-latest`, {
        method: 'POST',
      });
      if (!res.ok) {
        const err = await res.json().catch(() => null);
        throw new Error(
          err?.error?.message || err?.detail || 'Failed to return to latest snapshot.'
        );
      }
      return res.json();
    },
    onSuccess: () => {
      toast.success('Returned to latest snapshot.');
      queryClient.invalidateQueries({ queryKey: ['repository-snapshots', id] });
      queryClient.invalidateQueries({ queryKey: ['file-intelligence', id] });
    },
    onError: (err: unknown) => {
      toast.error(
        err instanceof Error ? err.message : 'Failed to return to latest snapshot.'
      );
    },
  });

  // Root file tree (lazy directory loading for large repositories)
  const treeQuery = useQuery({
    queryKey: ['file-tree', id, 'root'],
    queryFn: ({ signal }) =>
      explorerService.getFileTree(id, { parentPath: '', signal }),
    enabled: Boolean(id),
  });

  // Server-side search tree when user types a filter query
  const searchTreeQuery = useQuery({
    queryKey: ['file-tree-search', id, debouncedSearch],
    queryFn: ({ signal }) =>
      explorerService.getFileTree(id, { search: debouncedSearch, signal }),
    enabled: Boolean(id && debouncedSearch),
  });

  const loadFolderChildren = useCallback(
    async (folderPath: string, force = false) => {
      const norm = normalizeRepoPath(folderPath);
      if (!id || !norm) return;
      if (!force && (loadedFolders[norm] || loadingFolders[norm])) return;

      setLoadingFolders((prev) => ({ ...prev, [norm]: true }));
      setFolderErrors((prev) => {
        if (!(norm in prev)) return prev;
        const copy = { ...prev };
        delete copy[norm];
        return copy;
      });

      try {
        const children = await queryClient.fetchQuery({
          queryKey: ['file-tree-dir', id, norm],
          queryFn: ({ signal }) =>
            explorerService.getFileTree(id, { parentPath: norm, signal }),
          staleTime: 5 * 60 * 1000,
        });
        setLoadedFolders((prev) => ({ ...prev, [norm]: children }));
      } catch (err) {
        setFolderErrors((prev) => ({
          ...prev,
          [norm]: err instanceof Error ? err.message : 'Failed to load folder.',
        }));
      } finally {
        setLoadingFolders((prev) => ({ ...prev, [norm]: false }));
      }
    },
    [id, loadedFolders, loadingFolders, queryClient]
  );

  // Merge lazily-loaded folder children into the root tree
  const mergedTree = useMemo(() => {
    let tree = treeQuery.data ?? [];
    const sortedPaths = Object.keys(loadedFolders).sort(
      (a, b) => a.split('/').length - b.split('/').length
    );
    for (const folderPath of sortedPaths) {
      tree = mergeTreeChildren(tree, folderPath, loadedFolders[folderPath]);
    }
    return tree;
  }, [treeQuery.data, loadedFolders]);

  // Ensure ancestor folders of expanded folders or activeFile are loaded
  useEffect(() => {
    if (!id || !treeQuery.data) return;

    const foldersToEnsure = new Set<string>();
    if (activeFile) {
      for (const ancestor of getAncestorFolderList(activeFile)) {
        foldersToEnsure.add(ancestor);
      }
    }
    for (const [folderPath, isOpen] of Object.entries(expandedFolders)) {
      if (isOpen) foldersToEnsure.add(folderPath);
    }

    for (const folderPath of Array.from(foldersToEnsure).sort(
      (a, b) => a.split('/').length - b.split('/').length
    )) {
      const node = findNodeByPath(mergedTree, folderPath);
      const needsLoad =
        node &&
        node.type === 'folder' &&
        node.hasChildren &&
        node.children === undefined &&
        !loadedFolders[folderPath] &&
        !loadingFolders[folderPath] &&
        !folderErrors[folderPath];
      if (needsLoad) {
        void loadFolderChildren(folderPath);
      }
    }
  }, [
    id,
    treeQuery.data,
    activeFile,
    expandedFolders,
    mergedTree,
    loadedFolders,
    loadingFolders,
    folderErrors,
    loadFolderChildren,
  ]);

  // Auto-select first file when tree loads and no file is active
  useEffect(() => {
    const nodes = mergedTree;
    if (!nodes || nodes.length === 0) return;

    if (!activeFile) {
      const initial = findDefaultFile(nodes);
      if (initial) {
        setActiveFile(initial);
        setOpenTabs((prev) => (prev.includes(initial) ? prev : [initial, ...prev]));
        setExpandedFolders((prev) => ({
          ...prev,
          ...getAncestorFolders(initial),
        }));
      }
    }
  }, [mergedTree, activeFile]);

  const fileQuery = useQuery({
    queryKey: ['file-intelligence', id, activeFile, snapshotScope],
    queryFn: ({ signal }) =>
      explorerService.getFileIntelligence(id, activeFile, {
        snapshotId: isHistoricalPreview ? activeSnap?.id : undefined,
        signal,
      }),
    enabled: Boolean(id && activeFile),
  });

  // Guard against ever displaying stale or mismatched file content
  const activeFileData = useMemo(() => {
    if (!fileQuery.data || !activeFile) return undefined;
    return normalizeRepoPath(fileQuery.data.path) === normalizeRepoPath(activeFile)
      ? fileQuery.data
      : undefined;
  }, [fileQuery.data, activeFile]);

  useEffect(() => {
    setSelectedSymbol(null);
  }, [activeFile]);

  const applyLineJump = useCallback(
    (requested: string | number | null, maxLines?: number) => {
      if (!editorRef.current || requested === null) return false;
      const modelLineCount =
        editorRef.current.getModel()?.getLineCount() || maxLines || undefined;
      const validation = validateLineNumber(requested, modelLineCount);

      if (validation.isInvalid) {
        toast.warning('Invalid line number requested.');
        return true;
      }
      if (validation.line === null) return false;

      if (validation.wasClamped) {
        toast.info(
          `Requested line ${requested} exceeds file length (${modelLineCount} lines). Jumped to line ${validation.line}.`
        );
      }

      const targetLine = validation.line;
      editorRef.current.revealLineInCenter(targetLine);
      editorRef.current.setPosition({ lineNumber: targetLine, column: 1 });
      editorRef.current.focus();

      try {
        decorationsRef.current?.clear();
        decorationsRef.current = editorRef.current.createDecorationsCollection([
          {
            range: {
              startLineNumber: targetLine,
              startColumn: 1,
              endLineNumber: targetLine,
              endColumn: 1,
            },
            options: {
              isWholeLine: true,
              className: 'bg-primary/15',
            },
          },
        ]);
      } catch {
        // Ignore decoration errors if editor model is mid-transition
      }
      return true;
    },
    []
  );

  // Execute pending line navigation once asynchronous file load completes
  useEffect(() => {
    if (!activeFileData || !activeFileData.sourceAvailable || activeFileData.isBinary) {
      return;
    }
    if (pendingLine === null || pendingLine === undefined || pendingLine === '') {
      return;
    }
    const timer = window.requestAnimationFrame(() => {
      const handled = applyLineJump(pendingLine, activeFileData.lineCount);
      if (handled) {
        setPendingLine(null);
      }
    });
    return () => window.cancelAnimationFrame(timer);
  }, [activeFileData, pendingLine, applyLineJump]);

  const displayedTree = useMemo(() => {
    if (debouncedSearch) {
      return searchTreeQuery.data ?? [];
    }
    return mergedTree;
  }, [debouncedSearch, searchTreeQuery.data, mergedTree]);

  const openFile = (path: string, line?: number) => {
    const normalized = normalizeRepoPath(path);
    setActiveFile(normalized);
    setOpenTabs((prev) => (prev.includes(normalized) ? prev : [...prev, normalized]));
    setExpandedFolders((prev) => ({
      ...prev,
      ...getAncestorFolders(normalized),
    }));
    if (line !== undefined) {
      setPendingLine(line);
      setSearchParams({ file: normalized, line: String(line) }, { replace: true });
    } else {
      setPendingLine(null);
      setSearchParams({ file: normalized }, { replace: true });
    }
    setMobilePanel('code');
  };

  const closeTab = (path: string, e: React.MouseEvent) => {
    e.stopPropagation();
    setOpenTabs((prev) => {
      const next = prev.filter((item) => item !== path);
      if (activeFile === path && next.length > 0) {
        const fallback = next[next.length - 1];
        setActiveFile(fallback);
        setPendingLine(null);
        setSearchParams({ file: fallback }, { replace: true });
      }
      return next;
    });
  };

  const jumpToLine = (line: number) => {
    if (activeFileData && editorRef.current) {
      applyLineJump(line, activeFileData.lineCount);
    } else {
      setPendingLine(line);
    }
  };

  const handleCopyCode = async () => {
    if (!activeFileData?.content) return;
    try {
      await navigator.clipboard.writeText(activeFileData.content);
      setCopied(true);
      toast.success('Source code copied to clipboard.');
      setTimeout(() => setCopied(false), 1800);
    } catch {
      toast.error('Unable to copy to clipboard.');
    }
  };

  const toggleFolder = (node: RepositoryFileNode) => {
    const folderPath = normalizeRepoPath(node.path);
    const willOpen = !expandedFolders[folderPath];
    setExpandedFolders((prev) => ({ ...prev, [folderPath]: willOpen }));
    if (
      willOpen &&
      node.hasChildren &&
      node.children === undefined &&
      !loadedFolders[folderPath]
    ) {
      void loadFolderChildren(folderPath);
    }
  };

  const renderNodes = (nodes: RepositoryFileNode[], depth = 0) =>
    nodes.map((node) => {
      if (node.type === 'folder') {
        const normPath = normalizeRepoPath(node.path);
        const isOpen = Boolean(debouncedSearch) || Boolean(expandedFolders[normPath]);
        const isLoadingDir = Boolean(loadingFolders[normPath]);
        const dirError = folderErrors[normPath];

        return (
          <div key={node.id || normPath}>
            <button
              type="button"
              onClick={() => toggleFolder(node)}
              style={{ paddingLeft: `${8 + depth * 12}px` }}
              className="flex w-full items-center gap-1.5 rounded-md py-1.5 pr-2 text-left text-xs font-medium text-foreground hover:bg-muted transition-colors"
            >
              {isLoadingDir ? (
                <Loader2 className="size-3.5 animate-spin text-muted-foreground shrink-0" />
              ) : isOpen ? (
                <ChevronDown className="size-3.5 text-muted-foreground shrink-0" />
              ) : (
                <ChevronRight className="size-3.5 text-muted-foreground shrink-0" />
              )}
              {isOpen ? (
                <FolderOpen className="size-3.5 text-primary shrink-0" />
              ) : (
                <Folder className="size-3.5 text-primary shrink-0" />
              )}
              <span className="truncate">{node.name}</span>
            </button>
            {isOpen && dirError && (
              <div
                style={{ paddingLeft: `${24 + depth * 12}px` }}
                className="flex items-center gap-2 py-1 pr-2 text-[11px] text-destructive"
              >
                <span className="truncate">{dirError}</span>
                <button
                  type="button"
                  onClick={() => void loadFolderChildren(normPath, true)}
                  className="inline-flex items-center gap-0.5 text-primary hover:underline shrink-0"
                >
                  <RotateCcw className="size-3" />
                  Retry
                </button>
              </div>
            )}
            {isOpen && isLoadingDir && !node.children && (
              <div
                style={{ paddingLeft: `${24 + depth * 12}px` }}
                className="space-y-1 py-1 pr-2"
              >
                <Skeleton className="h-4 w-3/4" />
                <Skeleton className="h-4 w-1/2" />
              </div>
            )}
            {isOpen && node.children && node.children.length > 0 && renderNodes(node.children, depth + 1)}
          </div>
        );
      }

      const isSelected = normalizeRepoPath(activeFile) === normalizeRepoPath(node.path);
      return (
        <button
          key={node.id || node.path}
          type="button"
          onClick={() => openFile(node.path)}
          style={{ paddingLeft: `${24 + depth * 12}px` }}
          className={cn(
            'flex w-full items-center gap-1.5 rounded-md py-1.5 pr-2 text-left text-xs transition-colors',
            isSelected
              ? 'bg-accent text-accent-foreground font-medium'
              : 'text-muted-foreground hover:bg-muted hover:text-foreground'
          )}
        >
          <FileCode className="size-3.5 shrink-0" />
          <span className="truncate font-mono">{node.name}</span>
        </button>
      );
    });

  if (treeQuery.isError) {
    return (
      <ErrorState
        message="Unable to load repository file tree."
        onRetry={() => treeQuery.refetch()}
      />
    );
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h1 className="font-heading text-xl font-bold tracking-tight">
            Project Explorer
          </h1>
          <p className="text-xs text-muted-foreground">
            Browse repository files, inspect source code, and review grounded module
            explanations.
          </p>
        </div>

        {/* Mobile/Tablet Panel Switcher */}
        <div className="flex items-center gap-1 rounded-lg bg-muted p-1 lg:hidden">
          {(['files', 'code', 'ai'] as const).map((tab) => (
            <button
              key={tab}
              type="button"
              onClick={() => setMobilePanel(tab)}
              className={cn(
                'flex-1 rounded-md px-3 py-1.5 text-xs font-medium capitalize transition-colors',
                mobilePanel === tab
                  ? 'bg-card text-foreground shadow-xs'
                  : 'text-muted-foreground'
              )}
            >
              {tab === 'ai' ? 'Explanation' : tab}
            </button>
          ))}
        </div>
      </div>

      {/* B7-HF Historical Snapshot Preview Banner */}
      {isHistoricalPreview && activeSnap && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-amber-500/40 bg-amber-500/10 px-4 py-2.5 text-xs">
          <div className="flex items-start gap-2.5">
            <History className="mt-0.5 size-4 shrink-0 text-amber-600 dark:text-amber-400" />
            <div className="space-y-0.5">
              <div className="font-semibold text-foreground">
                Historical file preview:{' '}
                <span className="font-mono">
                  {activeSnap.commit_sha
                    ? activeSnap.commit_sha.slice(0, 7)
                    : activeSnap.snapshot_tag}
                </span>
              </div>
              <p className="text-muted-foreground">
                Repository intelligence and AI analysis still reflect the latest ingested snapshot.
              </p>
            </div>
          </div>
          <Button
            size="sm"
            variant="outline"
            onClick={() => selectLatestMutation.mutate()}
            disabled={selectLatestMutation.isPending}
          >
            Return to latest snapshot
          </Button>
        </div>
      )}

      {/* Three-Panel Workspace */}
      <div className="grid grid-cols-1 overflow-hidden rounded-xl border border-border bg-card lg:h-[680px] lg:grid-cols-12">
        {/* Panel 1: File Explorer */}
        <section
          aria-label="File Explorer"
          className={cn(
            'flex flex-col border-b border-border lg:col-span-3 lg:border-b-0 lg:border-r',
            mobilePanel === 'files' ? 'flex h-[520px] lg:h-full' : 'hidden lg:flex'
          )}
        >
          <div className="border-b border-border p-2.5">
            <div className="relative">
              <Search className="absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" />
              <Input
                value={fileSearch}
                onChange={(e) => setFileSearch(e.target.value)}
                placeholder="Filter files..."
                className="h-8 pl-8 pr-7 text-xs"
              />
              {fileSearch && (
                <button
                  type="button"
                  onClick={() => setFileSearch('')}
                  aria-label="Clear file filter"
                  className="absolute right-2 top-1/2 -translate-y-1/2 text-muted-foreground hover:text-foreground"
                >
                  <X className="size-3.5" />
                </button>
              )}
            </div>
          </div>
          <ScrollArea className="flex-1 p-2">
            {treeQuery.isLoading || (Boolean(debouncedSearch) && searchTreeQuery.isLoading) ? (
              <div className="space-y-2 p-2">
                <Skeleton className="h-5 w-3/4" />
                <Skeleton className="h-5 w-2/3" />
                <Skeleton className="h-5 w-4/5" />
              </div>
            ) : Boolean(debouncedSearch) && searchTreeQuery.isError ? (
              <div className="p-3 text-center text-xs text-destructive space-y-2">
                <p>Unable to search repository files.</p>
                <Button
                  type="button"
                  variant="outline"
                  size="xs"
                  onClick={() => searchTreeQuery.refetch()}
                >
                  Retry
                </Button>
              </div>
            ) : (treeQuery.data?.length ?? 0) === 0 ? (
              <p className="px-3 py-6 text-center text-xs text-muted-foreground">
                No indexed files found in this repository yet.
              </p>
            ) : displayedTree.length === 0 ? (
              <p className="px-3 py-6 text-center text-xs text-muted-foreground">
                No files match &ldquo;{fileSearch}&rdquo;.
              </p>
            ) : (
              <div className="space-y-0.5">{renderNodes(displayedTree)}</div>
            )}
          </ScrollArea>
        </section>

        {/* Panel 2: Code Viewer */}
        <section
          aria-label="Code Viewer"
          className={cn(
            'flex min-w-0 flex-col border-b border-border lg:col-span-6 lg:border-b-0 lg:border-r',
            mobilePanel === 'code' ? 'flex h-[560px] lg:h-full' : 'hidden lg:flex'
          )}
        >
          {/* Tabs Bar */}
          <div className="flex items-center justify-between gap-2 border-b border-border bg-muted/30 px-2 py-1.5">
            <div className="flex min-w-0 flex-1 items-center gap-1 overflow-x-auto">
              {openTabs.map((tabPath) => {
                const fileName = tabPath.split('/').pop() ?? tabPath;
                const active = normalizeRepoPath(tabPath) === normalizeRepoPath(activeFile);
                return (
                  <div
                    key={tabPath}
                    onClick={() => openFile(tabPath)}
                    role="tab"
                    aria-selected={active}
                    tabIndex={0}
                    title={tabPath}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') openFile(tabPath);
                    }}
                    className={cn(
                      'group flex items-center gap-1.5 rounded-md border px-2.5 py-1 text-xs font-mono cursor-pointer whitespace-nowrap shrink-0',
                      active
                        ? 'border-border bg-card text-foreground font-medium'
                        : 'border-transparent text-muted-foreground hover:bg-muted'
                    )}
                  >
                    <span>{fileName}</span>
                    {openTabs.length > 1 && (
                      <button
                        type="button"
                        onClick={(e) => closeTab(tabPath, e)}
                        aria-label={`Close ${fileName}`}
                        className="rounded p-0.5 text-muted-foreground hover:bg-muted hover:text-foreground"
                      >
                        <X className="size-3" />
                      </button>
                    )}
                  </div>
                );
              })}
            </div>

            <Button
              type="button"
              variant="ghost"
              size="xs"
              onClick={handleCopyCode}
              disabled={!activeFileData?.content}
              className="shrink-0"
            >
              {copied ? (
                <>
                  <Check className="mr-1 size-3.5 text-emerald-500" />
                  Copied
                </>
              ) : (
                <>
                  <Copy className="mr-1 size-3.5" />
                  Copy
                </>
              )}
            </Button>
          </div>

          {/* File Path Breadcrumb & Metadata */}
          {activeFile && (
            <div className="flex items-center justify-between gap-2 border-b border-border bg-background/60 px-3 py-1 text-[11px] text-muted-foreground">
              <span className="truncate font-mono">{activeFile}</span>
              {activeFileData && (
                <div className="flex items-center gap-2 shrink-0">
                  <span className="rounded bg-muted px-1.5 py-0.5 font-mono text-[10px] text-foreground">
                    {activeFileData.language}
                  </span>
                  {activeFileData.lineCount !== undefined && activeFileData.lineCount > 0 && (
                    <span>{activeFileData.lineCount} lines</span>
                  )}
                  {activeFileData.sizeBytes !== undefined && (
                    <span>{(activeFileData.sizeBytes / 1024).toFixed(1)} KB</span>
                  )}
                </div>
              )}
            </div>
          )}

          {/* Symbols Strip */}
          {activeFileData && activeFileData.symbols.length > 0 && (
            <div className="flex items-center gap-1.5 overflow-x-auto border-b border-border px-3 py-1.5 text-xs">
              <span className="text-[11px] font-medium text-muted-foreground shrink-0">
                Symbols:
              </span>
              {activeFileData.symbols.map((sym) => (
                <button
                  key={sym.id}
                  type="button"
                  onClick={() => {
                    setSelectedSymbol(sym);
                    jumpToLine(sym.startLine);
                  }}
                  className={cn(
                    'rounded px-2 py-0.5 font-mono text-[11px] transition-colors whitespace-nowrap shrink-0',
                    selectedSymbol?.id === sym.id
                      ? 'bg-primary text-primary-foreground'
                      : 'bg-muted text-foreground hover:bg-accent'
                  )}
                >
                  {sym.name} (L{sym.startLine})
                </button>
              ))}
            </div>
          )}

          {/* Monaco Code Editor */}
          <div className="relative flex-1 min-h-0 flex flex-col">
            {!activeFile ? (
              <div className="flex flex-1 items-center justify-center p-6">
                <EmptyState
                  icon={<FileCode className="size-6" />}
                  title="Select a file to inspect"
                  description="Choose any file from the repository tree on the left to view its source code and symbols."
                />
              </div>
            ) : fileQuery.isLoading || (fileQuery.isFetching && !activeFileData) ? (
              <div className="p-4 space-y-2">
                <Skeleton className="h-4 w-1/2" />
                <Skeleton className="h-4 w-3/4" />
                <Skeleton className="h-4 w-2/3" />
              </div>
            ) : fileQuery.isError ? (
              <div className="p-6">
                <ErrorState
                  message={
                    fileQuery.error instanceof Error
                      ? fileQuery.error.message
                      : 'Could not load file contents.'
                  }
                  onRetry={() => fileQuery.refetch()}
                />
              </div>
            ) : !activeFileData ? (
              <div className="p-4 space-y-2">
                <Skeleton className="h-4 w-1/2" />
                <Skeleton className="h-4 w-3/4" />
              </div>
            ) : activeFileData.isBinary ? (
              <div className="flex flex-1 flex-col items-center justify-center gap-2 p-6 text-center">
                <FileWarning className="size-8 text-muted-foreground" />
                <p className="text-sm font-medium text-foreground">
                  Binary file preview not supported
                </p>
                <p className="text-xs text-muted-foreground max-w-md">
                  {activeFileData.path} ({activeFileData.sizeBytes ?? 0} bytes) is a binary or non-text file.
                </p>
              </div>
            ) : !activeFileData.sourceAvailable ? (
              <div className="flex flex-1 flex-col items-center justify-center gap-3 p-6 text-center">
                <AlertTriangle className="size-8 text-amber-500" />
                <p className="text-sm font-medium text-foreground">
                  Source content unavailable
                </p>
                <p className="text-xs text-muted-foreground max-w-md">
                  {activeFileData.sourceUnavailableReason ||
                    `File metadata is indexed for ${activeFileData.path}, but the raw source file is not currently on disk. Re-sync the repository from Overview to restore full file contents.`}
                </p>
                {id && (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={() => navigate(getRepositoryRoute(id))}
                  >
                    Go to Overview to Re-sync
                  </Button>
                )}
              </div>
            ) : (
              <>
                {activeFileData.isTruncated && (
                  <div className="flex items-center gap-2 border-b border-amber-500/30 bg-amber-500/10 px-3 py-1.5 text-[11px] text-amber-700 dark:text-amber-300">
                    <AlertTriangle className="size-3.5 shrink-0" />
                    <span>
                      Large file truncated to 512 KB / 5,000 lines for smooth browser performance.
                    </span>
                  </div>
                )}
                {activeFileData.content === '' && (
                  <div className="flex items-center gap-2 border-b border-border bg-muted/30 px-3 py-1.5 text-[11px] text-muted-foreground">
                    <span>This file is empty (0 bytes).</span>
                  </div>
                )}
                <div className="flex-1 min-h-[360px] h-full">
                  <Editor
                    height="100%"
                    path={`${snapshotScope}:${activeFileData.path}`}
                    language={activeFileData.language ?? 'plaintext'}
                    value={activeFileData.content ?? ''}
                    theme={theme === 'dark' ? 'vs-dark' : 'vs'}
                    onMount={(editor) => {
                      editorRef.current = editor;
                      if (pendingLine !== null && pendingLine !== undefined && pendingLine !== '') {
                        const handled = applyLineJump(pendingLine, activeFileData.lineCount);
                        if (handled) {
                          setPendingLine(null);
                        }
                      }
                    }}
                    options={{
                      readOnly: true,
                      minimap: { enabled: false },
                      fontSize: 13,
                      fontFamily: 'JetBrains Mono, monospace',
                      lineNumbers: 'on',
                      scrollBeyondLastLine: false,
                      padding: { top: 12, bottom: 12 },
                      automaticLayout: true,
                    }}
                  />
                </div>
              </>
            )}
          </div>
        </section>

        {/* Panel 3: AI Explanation */}
        <section
          aria-label="AI Explanation"
          className={cn(
            'flex flex-col lg:col-span-3',
            mobilePanel === 'ai' ? 'flex h-[520px] lg:h-full' : 'hidden lg:flex'
          )}
        >
          <div className="flex items-center justify-between border-b border-border px-4 py-2.5">
            <div className="flex items-center gap-1.5">
              <Sparkles className="size-3.5 text-primary" />
              <h2 className="text-xs font-semibold text-foreground">
                Code Intelligence
              </h2>
            </div>
            {activeFileData && (
              <ConfidenceBadge confidence={activeFileData.confidence} />
            )}
          </div>

          <ScrollArea className="flex-1 p-4">
            {fileQuery.isLoading || !activeFileData ? (
              <div className="space-y-3">
                <Skeleton className="h-4 w-full" />
                <Skeleton className="h-20 w-full" />
                <Skeleton className="h-16 w-full" />
              </div>
            ) : (
              <div className="space-y-5 text-xs">
                <div className="space-y-1.5">
                  <p className="font-mono text-[11px] text-muted-foreground break-all">
                    {activeFileData.path}
                  </p>
                  <p className="leading-relaxed text-foreground">
                    {activeFileData.explanation}
                  </p>
                </div>

                {selectedSymbol && (
                  <div className="rounded-lg border border-primary/30 bg-accent/40 p-3 space-y-1.5">
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-mono font-semibold text-foreground">
                        {selectedSymbol.name}
                      </span>
                      <ConfidenceBadge confidence={selectedSymbol.confidence} />
                    </div>
                    <p className="text-[11px] text-muted-foreground capitalize">
                      {selectedSymbol.kind} · Lines {selectedSymbol.startLine}–
                      {selectedSymbol.endLine}
                    </p>
                    <p className="leading-relaxed text-foreground">
                      {selectedSymbol.summary}
                    </p>
                  </div>
                )}

                {activeFileData.sourceReferences.length > 0 && (
                  <div className="space-y-2">
                    <h3 className="font-semibold text-foreground">
                      Source References
                    </h3>
                    <div className="space-y-1">
                      {activeFileData.sourceReferences.map((ref) => (
                        <button
                          key={`${ref.label}-${ref.line}`}
                          type="button"
                          onClick={() => {
                            jumpToLine(ref.line);
                            setMobilePanel('code');
                          }}
                          className="flex w-full items-center justify-between rounded-md border border-border px-2.5 py-1.5 text-left hover:bg-muted transition-colors"
                        >
                          <span className="text-foreground truncate">
                            {ref.label}
                          </span>
                          <span className="font-mono text-[11px] text-primary shrink-0 ml-2">
                            L{ref.line}
                          </span>
                        </button>
                      ))}
                    </div>
                  </div>
                )}

                <div className="space-y-2">
                  <h3 className="font-semibold text-foreground">Related Files</h3>
                  {activeFileData.relatedFiles.length === 0 ? (
                    <p className="text-[11px] text-muted-foreground">
                      No internal module connections detected for this file.
                    </p>
                  ) : (
                    <div className="space-y-1">
                      {activeFileData.relatedFiles.map((relPath) => (
                        <button
                          key={relPath}
                          type="button"
                          onClick={() => openFile(relPath)}
                          className="block w-full truncate rounded-md border border-border px-2.5 py-1.5 text-left font-mono text-[11px] text-primary hover:bg-muted transition-colors"
                        >
                          {relPath}
                        </button>
                      ))}
                    </div>
                  )}
                </div>

                <div className="space-y-2">
                  <h3 className="font-semibold text-foreground">
                    Detected Imports
                  </h3>
                  {activeFileData.dependencies.length === 0 ? (
                    <p className="text-[11px] text-muted-foreground">
                      No imports detected in this file.
                    </p>
                  ) : (
                    <ul className="space-y-1 font-mono text-[11px] text-muted-foreground">
                      {activeFileData.dependencies.map((dep) => (
                        <li key={dep} className="truncate">
                          · {dep}
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              </div>
            )}
          </ScrollArea>
        </section>
      </div>
    </div>
  );
}
