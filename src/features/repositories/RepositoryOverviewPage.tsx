import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Activity,
  BookOpen,
  ExternalLink,
  Folder,
  FolderTree,
  GitBranch,
  GitCommit,
  GitCompare,
  Lock,
  MessageSquareCode,
  Network,
  RefreshCw,
  Share2,
} from 'lucide-react';
import { Link, useParams } from 'react-router-dom';
import { toast } from 'sonner';
import { ConfidenceBadge } from '@/components/common/ConfidenceBadge';
import { ErrorState } from '@/components/common/ErrorState';
import { StatusText } from '@/components/common/StatusText';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card';
import { Skeleton } from '@/components/ui/skeleton';
import { getRepositoryRoute } from '@/constants/routes';
import { apiFetch } from '@/services/api/client';
import { explorerService, repositoryService } from '@/services';
import type { RepositoryFileNode } from '@/types';
import { formatRelativeTime } from '@/utils/formatters';

interface BackendSnapshotItem {
  id: string;
  repository_id: string;
  commit_sha?: string | null;
  commit_message?: string | null;
  commit_author?: string | null;
  commit_timestamp?: string | null;
  snapshot_tag: string;
  storage_provider: string;
  archive_size_bytes: number;
  file_count: number;
  status: string;
  completed_at?: string | null;
  created_at: string;
  is_latest: boolean;
  is_active: boolean;
  eligible_for_pruning: boolean;
  retention_reason?: string | null;
}

function renderFolderPreview(nodes: RepositoryFileNode[], depth = 0) {
  return nodes.slice(0, 6).map((node) => (
    <div key={node.id} style={{ paddingLeft: `${depth * 14}px` }}>
      <div className="flex items-center gap-2 py-1 text-xs text-foreground">
        {node.type === 'folder' ? (
          <Folder className="size-3.5 text-primary shrink-0" />
        ) : (
          <span className="size-1.5 rounded-full bg-muted-foreground/60 ml-1 mr-1 shrink-0" />
        )}
        <span className="font-mono truncate">{node.name}</span>
      </div>
      {node.children && depth < 1 && renderFolderPreview(node.children, depth + 1)}
    </div>
  ));
}

export function RepositoryOverviewPage() {
  const { id = 'repo-cloud-gateway' } = useParams<{ id: string }>();
  const queryClient = useQueryClient();

  const overviewQuery = useQuery({
    queryKey: ['repository-overview', id],
    queryFn: () => repositoryService.getRepositoryOverview(id),
    refetchInterval: (query) => {
      const status = query.state.data?.repository.status;
      return status === 'analyzing' || status === 'pending' ? 3000 : false;
    },
  });

  const syncMutation = useMutation({
    mutationFn: () => {
      if (!repositoryService.syncRepository) {
        throw new Error('Re-sync is not supported by this repository provider.');
      }
      return repositoryService.syncRepository(id);
    },
    onSuccess: () => {
      toast.success('Repository re-sync started. Refreshing index in the background.');
      queryClient.invalidateQueries({ queryKey: ['repository-overview', id] });
      queryClient.invalidateQueries({ queryKey: ['file-tree', id] });
      queryClient.invalidateQueries({ queryKey: ['file-tree-preview', id] });
      queryClient.invalidateQueries({ queryKey: ['file-intelligence', id] });
      queryClient.invalidateQueries({ queryKey: ['execution-workspace', id] });
    },
    onError: (err: unknown) => {
      toast.error(err instanceof Error ? err.message : 'Failed to start repository re-sync.');
    },
  });

  const treeQuery = useQuery({
    queryKey: ['file-tree-preview', id],
    queryFn: () => explorerService.getFileTree(id, 2),
  });

  const snapshotsQuery = useQuery<BackendSnapshotItem[]>({
    queryKey: ['repository-snapshots', id],
    queryFn: async () => {
      const res = await apiFetch(`/repositories/${id}/snapshots`);
      if (res.status === 403) {
        throw new Error('Permission denied: you do not have access to repository snapshots.');
      }
      if (!res.ok) {
        throw new Error('Unable to load repository snapshot history.');
      }
      return res.json();
    },
  });

  const [previewPath, setPreviewPath] = useState('');
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [isLoadingPreview, setIsLoadingPreview] = useState(false);
  const [previewResult, setPreviewResult] = useState<{
    path: string;
    content: string;
    is_binary: boolean;
    is_truncated: boolean;
    line_count: number;
    snapshot_id: string;
    commit_sha?: string | null;
    snapshot_tag: string;
    notice: string;
  } | null>(null);

  const selectSnapshotMutation = useMutation({
    mutationFn: async (snapshotId: string) => {
      const res = await apiFetch(`/repositories/${id}/snapshots/${snapshotId}/select`, {
        method: 'POST',
      });
      if (!res.ok) {
        const err = await res.json().catch(() => null);
        throw new Error(err?.error?.message || err?.detail || 'Failed to select historical file preview.');
      }
      return res.json();
    },
    onSuccess: () => {
      toast.success('Historical file preview selected.');
      setPreviewResult(null);
      setPreviewError(null);
      queryClient.invalidateQueries({ queryKey: ['repository-snapshots', id] });
      queryClient.invalidateQueries({ queryKey: ['file-intelligence', id] });
    },
    onError: (err: unknown) => {
      toast.error(err instanceof Error ? err.message : 'Failed to select historical file preview.');
    },
  });

  const selectLatestMutation = useMutation({
    mutationFn: async () => {
      const res = await apiFetch(`/repositories/${id}/snapshots/select-latest`, {
        method: 'POST',
      });
      if (!res.ok) {
        const err = await res.json().catch(() => null);
        throw new Error(err?.error?.message || err?.detail || 'Failed to return to latest snapshot.');
      }
      return res.json();
    },
    onSuccess: () => {
      toast.success('Returned to latest snapshot.');
      setPreviewResult(null);
      setPreviewError(null);
      setPreviewPath('');
      queryClient.invalidateQueries({ queryKey: ['repository-snapshots', id] });
      queryClient.invalidateQueries({ queryKey: ['file-intelligence', id] });
    },
    onError: (err: unknown) => {
      toast.error(err instanceof Error ? err.message : 'Failed to return to latest snapshot.');
    },
  });

  const handlePreviewFile = async (snapshotId: string) => {
    const trimmed = previewPath.trim();
    if (!trimmed) {
      setPreviewError('Enter a repository file path to preview.');
      return;
    }
    setIsLoadingPreview(true);
    setPreviewError(null);
    setPreviewResult(null);
    try {
      const res = await apiFetch(
        `/repositories/${id}/snapshots/${snapshotId}/files/content?path=${encodeURIComponent(trimmed)}`
      );
      if (!res.ok) {
        const err = await res.json().catch(() => null);
        throw new Error(err?.error?.message || err?.detail || 'Failed to load historical file preview.');
      }
      const data = await res.json();
      setPreviewResult(data);
    } catch (err: unknown) {
      setPreviewError(err instanceof Error ? err.message : 'Failed to load historical file preview.');
    } finally {
      setIsLoadingPreview(false);
    }
  };

  const pruneDryRunMutation = useMutation({
    mutationFn: async () => {
      const res = await apiFetch(`/repositories/${id}/snapshots/prune?dry_run=true`, {
        method: 'POST',
      });
      if (!res.ok) {
        throw new Error('Failed to evaluate snapshot retention.');
      }
      return res.json() as Promise<{ eligible_count: number }>;
    },
    onSuccess: (data) => {
      toast.info(`Retention dry-run: ${data.eligible_count} snapshot(s) eligible for pruning.`);
      queryClient.invalidateQueries({ queryKey: ['repository-snapshots', id] });
    },
    onError: (err: unknown) => {
      toast.error(err instanceof Error ? err.message : 'Retention preview failed.');
    },
  });

  if (overviewQuery.isError) {
    return (
      <ErrorState
        message={
          overviewQuery.error instanceof Error
            ? overviewQuery.error.message
            : 'Failed to load repository overview.'
        }
        onRetry={() => overviewQuery.refetch()}
      />
    );
  }

  if (overviewQuery.isLoading || !overviewQuery.data) {
    return (
      <div className="space-y-6">
        <Skeleton className="h-24 w-full" />
        <div className="grid grid-cols-1 gap-4 md:grid-cols-4">
          <Skeleton className="h-24 w-full" />
          <Skeleton className="h-24 w-full" />
          <Skeleton className="h-24 w-full" />
          <Skeleton className="h-24 w-full" />
        </div>
        <Skeleton className="h-64 w-full" />
      </div>
    );
  }

  const { repository, recentCommits, importantModules, dependencyStats } =
    overviewQuery.data;

  const quickLinks = [
    {
      label: 'Project Explorer',
      desc: 'Browse files, symbols & code explanations',
      to: getRepositoryRoute(id, 'explorer'),
      icon: FolderTree,
    },
    {
      label: 'Architecture Graph',
      desc: 'Interactive module & boundary map',
      to: getRepositoryRoute(id, 'architecture'),
      icon: Network,
    },
    {
      label: 'Execution Tracing',
      desc: 'Step-by-step caller & callee flows',
      to: getRepositoryRoute(id, 'execution'),
      icon: Activity,
    },
    {
      label: 'Dependencies',
      desc: 'Imports & circular cycle analysis',
      to: getRepositoryRoute(id, 'dependencies'),
      icon: Share2,
    },
    {
      label: 'Updates',
      desc: 'Commit diffs & incremental indexing',
      to: getRepositoryRoute(id, 'updates'),
      icon: GitCompare,
    },
    {
      label: 'Documentation',
      desc: 'Markdown & Mermaid technical specs',
      to: getRepositoryRoute(id, 'docs'),
      icon: BookOpen,
    },
  ];

  return (
    <div className="space-y-6">
      {/* Header Summary */}
      <div className="flex flex-col gap-4 rounded-xl border border-border bg-card p-5 lg:flex-row lg:items-start lg:justify-between">
        <div className="space-y-2 min-w-0">
          <div className="flex flex-wrap items-center gap-2.5">
            <h1 className="font-heading text-2xl font-bold tracking-tight">
              {repository.owner}/{repository.name}
            </h1>
            {repository.isPrivate && (
              <span className="inline-flex items-center gap-1 text-xs text-muted-foreground">
                <Lock className="size-3.5" /> Private
              </span>
            )}
            <StatusText status={repository.status} />
          </div>
          <p className="max-w-3xl text-sm text-muted-foreground">
            {repository.description}
          </p>
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 pt-1 text-xs text-muted-foreground">
            <span className="inline-flex items-center gap-1 font-mono">
              <GitBranch className="size-3.5" /> {repository.branch}
            </span>
            <span className="inline-flex items-center gap-1 font-mono">
              <GitCommit className="size-3.5" /> {repository.commitSha}
            </span>
            <span>Analyzed {formatRelativeTime(repository.lastAnalyzed)}</span>
            {repository.sourceType === 'github' && (
              <a
                href={repository.url}
                target="_blank"
                rel="noreferrer"
                className="inline-flex items-center gap-1 text-primary hover:underline"
              >
                <span>GitHub URL</span>
                <ExternalLink className="size-3" />
              </a>
            )}
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2 shrink-0">
          <Button asChild size="sm">
            <Link to={getRepositoryRoute(id, 'explorer')}>
              <FolderTree className="mr-1.5 size-4" />
              Open Explorer
            </Link>
          </Button>
          {repository.sourceType === 'github' && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={syncMutation.isPending || repository.status === 'analyzing'}
              onClick={() => syncMutation.mutate()}
            >
              <RefreshCw
                className={`mr-1.5 size-4 ${syncMutation.isPending || repository.status === 'analyzing' ? 'animate-spin' : ''}`}
              />
              {syncMutation.isPending || repository.status === 'analyzing'
                ? 'Syncing...'
                : 'Re-sync'}
            </Button>
          )}
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => window.dispatchEvent(new CustomEvent('repomind:open-assistant'))}
          >
            <MessageSquareCode className="mr-1.5 size-4" />
            Ask Assistant
          </Button>
        </div>
      </div>

      {/* Stats Strip */}
      <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        <Card>
          <CardHeader className="pb-1.5">
            <CardTitle className="text-xs font-medium text-muted-foreground">
              Total Files / Folders
            </CardTitle>
          </CardHeader>
          <CardContent className="font-mono text-xl font-bold tabular-nums">
            {repository.fileCount}{' '}
            <span className="text-sm font-normal text-muted-foreground">
              / {repository.folderCount} folders
            </span>
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="pb-1.5">
            <CardTitle className="text-xs font-medium text-muted-foreground">
              Primary Language
            </CardTitle>
          </CardHeader>
          <CardContent className="text-xl font-bold">
            {repository.language}
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="pb-1.5">
            <CardTitle className="text-xs font-medium text-muted-foreground">
              Detected Frameworks
            </CardTitle>
          </CardHeader>
          <CardContent className="text-sm font-medium text-foreground">
            {repository.frameworks.join(' · ')}
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="pb-1.5">
            <CardTitle className="text-xs font-medium text-muted-foreground">
              Dependency Summary
            </CardTitle>
          </CardHeader>
          <CardContent className="text-xs text-muted-foreground space-y-0.5 tabular-nums">
            <p className="font-mono text-sm font-semibold text-foreground">
              {dependencyStats.internalModules} internal ·{' '}
              {dependencyStats.externalPackages} external
            </p>
            <p className="text-amber-600 dark:text-amber-400">
              {dependencyStats.circularCycles} circular cycle(s) flagged
            </p>
          </CardContent>
        </Card>
      </div>

      {/* Quick Feature Links */}
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
        {quickLinks.map((item) => {
          const Icon = item.icon;
          return (
            <Link
              key={item.to}
              to={item.to}
              className="group flex items-start gap-3 rounded-lg border border-border bg-card p-3.5 hover:border-primary/50 hover:bg-muted/30 transition-colors"
            >
              <Icon className="mt-0.5 size-4 text-primary shrink-0" />
              <div className="min-w-0">
                <p className="text-sm font-semibold text-foreground group-hover:text-primary transition-colors">
                  {item.label}
                </p>
                <p className="text-xs text-muted-foreground">{item.desc}</p>
              </div>
            </Link>
          );
        })}
      </div>

      {/* Detailed Panels */}
      <div className="grid grid-cols-1 gap-6 lg:grid-cols-12">
        <div className="space-y-6 lg:col-span-7">
          <Card>
            <CardHeader>
              <CardTitle className="text-base">Important Modules</CardTitle>
              <CardDescription>
                Key files and architectural entry points identified in repository index
              </CardDescription>
            </CardHeader>
            <CardContent className="divide-y divide-border p-0">
              {importantModules.length === 0 ? (
                <p className="px-6 py-4 text-xs text-muted-foreground">
                  Open Architecture or Dependencies to inspect module-level entry points.
                </p>
              ) : (
                importantModules.map((mod) => (
                <div
                  key={mod.path}
                  className="flex flex-col gap-2 px-6 py-3.5 sm:flex-row sm:items-center sm:justify-between"
                >
                  <div className="min-w-0 space-y-0.5">
                    <div className="flex items-center gap-2">
                      <Link
                        to={`${getRepositoryRoute(id, 'explorer')}?file=${encodeURIComponent(mod.path)}`}
                        className="text-sm font-semibold text-foreground hover:text-primary"
                      >
                        {mod.name}
                      </Link>
                      <ConfidenceBadge confidence={mod.confidence} />
                    </div>
                    <p className="font-mono text-xs text-muted-foreground truncate">
                      {mod.path} · {mod.symbolCount} symbols
                    </p>
                    <p className="text-xs text-muted-foreground">{mod.role}</p>
                  </div>
                </div>
              ))
              )}
            </CardContent>
          </Card>

          <Card>
            <CardHeader className="flex flex-row items-center justify-between gap-2">
              <div>
                <CardTitle className="text-base">Snapshot History</CardTitle>
                <CardDescription>
                  Immutable snapshots, commit context, and retention eligibility
                </CardDescription>
              </div>
              <Button
                variant="outline"
                size="xs"
                onClick={() => pruneDryRunMutation.mutate()}
                disabled={pruneDryRunMutation.isPending}
              >
                Preview Retention
              </Button>
            </CardHeader>
            <CardContent className="space-y-2.5">
              {snapshotsQuery.isLoading ? (
                <Skeleton className="h-24 w-full" />
              ) : snapshotsQuery.isError ? (
                <p className="text-xs text-destructive">
                  {snapshotsQuery.error instanceof Error
                    ? snapshotsQuery.error.message
                    : 'Unable to load snapshot history.'}
                </p>
              ) : !snapshotsQuery.data || snapshotsQuery.data.length === 0 ? (
                <p className="text-xs text-muted-foreground">
                  No persistent snapshots recorded for this repository yet.
                </p>
              ) : (() => {
                const activeSnap = snapshotsQuery.data.find((s) => s.is_active) ?? null;
                const isHistoricalPreview = Boolean(activeSnap && !activeSnap.is_latest);
                return (
                  <div className="space-y-3">
                    {isHistoricalPreview && activeSnap && (
                      <div className="space-y-2 rounded-md border border-amber-500/40 bg-amber-500/10 p-3 text-xs">
                        <div className="flex flex-wrap items-center justify-between gap-2">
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
                          <Button
                            size="sm"
                            variant="outline"
                            onClick={() => selectLatestMutation.mutate()}
                            disabled={selectLatestMutation.isPending}
                          >
                            Return to latest snapshot
                          </Button>
                        </div>
                        <div className="flex flex-wrap items-center gap-2 pt-1">
                          <input
                            type="text"
                            value={previewPath}
                            onChange={(e) => setPreviewPath(e.target.value)}
                            placeholder="path/to/file.py"
                            className="h-8 min-w-[200px] flex-1 rounded-md border border-border bg-background px-2.5 font-mono text-xs text-foreground"
                          />
                          <Button
                            size="sm"
                            variant="secondary"
                            onClick={() => handlePreviewFile(activeSnap.id)}
                            disabled={isLoadingPreview}
                          >
                            {isLoadingPreview ? 'Loading...' : 'Preview file'}
                          </Button>
                        </div>
                        {previewError && (
                          <p className="text-xs text-destructive">{previewError}</p>
                        )}
                        {previewResult && (
                          <div className="space-y-1 rounded border border-border bg-background p-2">
                            <div className="flex items-center justify-between text-[11px] text-muted-foreground">
                              <span className="font-mono">{previewResult.path}</span>
                              <span>{previewResult.line_count} lines</span>
                            </div>
                            <pre className="max-h-56 overflow-auto whitespace-pre-wrap font-mono text-[11px] text-foreground">
                              {previewResult.is_binary ? '[Binary file]' : previewResult.content}
                            </pre>
                          </div>
                        )}
                      </div>
                    )}
                    {snapshotsQuery.data.slice(0, 6).map((snap) => (
                      <div
                        key={snap.id}
                        className="flex items-center justify-between gap-3 rounded-md border border-border bg-muted/20 p-2.5"
                      >
                        <div className="min-w-0 space-y-0.5">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className="font-mono text-xs font-medium text-foreground">
                              {snap.commit_sha ? snap.commit_sha.slice(0, 7) : snap.snapshot_tag}
                            </span>
                            <Badge variant="outline" className="text-[10px]">
                              {snap.status}
                            </Badge>
                            {snap.is_latest && (
                              <Badge variant="outline" className="text-[10px]">
                                Latest
                              </Badge>
                            )}
                            {snap.is_active && !snap.is_latest && (
                              <Badge variant="secondary" className="text-[10px]">
                                Historical file preview
                              </Badge>
                            )}
                            {snap.eligible_for_pruning && (
                              <Badge variant="destructive" className="text-[10px]">
                                Prune Eligible
                              </Badge>
                            )}
                          </div>
                          <p className="text-xs text-muted-foreground truncate">
                            {snap.commit_message || `${snap.storage_provider} · ${snap.file_count} files`}
                          </p>
                          <p className="text-[11px] text-muted-foreground">
                            {snap.commit_author ? `${snap.commit_author} · ` : ''}
                            {formatRelativeTime(snap.commit_timestamp || snap.completed_at || snap.created_at)}
                          </p>
                        </div>
                        {snap.status === 'completed' && !snap.is_active && !snap.is_latest && (
                          <Button
                            variant="outline"
                            size="xs"
                            disabled={selectSnapshotMutation.isPending}
                            onClick={() => selectSnapshotMutation.mutate(snap.id)}
                          >
                            Preview files
                          </Button>
                        )}
                        {snap.is_latest && isHistoricalPreview && (
                          <Button
                            variant="outline"
                            size="xs"
                            disabled={selectLatestMutation.isPending}
                            onClick={() => selectLatestMutation.mutate()}
                          >
                            Use latest
                          </Button>
                        )}
                      </div>
                    ))}
                  </div>
                );
              })()}
            </CardContent>
          </Card>

          <Card>
            <CardHeader className="flex flex-row items-center justify-between">
              <div>
                <CardTitle className="text-base">Recent Commits</CardTitle>
                <CardDescription>Latest indexed repository snapshot</CardDescription>
              </div>
              <Button asChild variant="ghost" size="sm">
                <Link to={getRepositoryRoute(id, 'updates')}>
                  View Updates
                </Link>
              </Button>
            </CardHeader>
            <CardContent className="divide-y divide-border p-0">
              {recentCommits.map((commit) => (
                <div
                  key={commit.sha}
                  className="flex items-start justify-between gap-4 px-6 py-3"
                >
                  <div className="min-w-0">
                    <p className="text-sm font-medium text-foreground truncate">
                      {commit.message}
                    </p>
                    <p className="text-xs text-muted-foreground">
                      {commit.author} · {commit.filesChanged} files changed ·{' '}
                      {formatRelativeTime(commit.date)}
                    </p>
                  </div>
                  <span className="font-mono text-xs text-muted-foreground shrink-0">
                    {commit.sha}
                  </span>
                </div>
              ))}
            </CardContent>
          </Card>
        </div>

        <div className="space-y-6 lg:col-span-5">
          <Card>
            <CardHeader>
              <CardTitle className="text-base">Language Breakdown</CardTitle>
            </CardHeader>
            <CardContent className="space-y-3">
              {Object.entries(repository.languages).map(([lang, pct]) => (
                <div key={lang} className="space-y-1">
                  <div className="flex justify-between text-xs">
                    <span className="font-medium text-foreground">{lang}</span>
                    <span className="font-mono text-muted-foreground tabular-nums">
                      {pct}%
                    </span>
                  </div>
                  <div className="h-1.5 w-full overflow-hidden rounded-full bg-muted">
                    <div
                      className="h-full bg-primary"
                      style={{ width: `${pct}%` }}
                    />
                  </div>
                </div>
              ))}
            </CardContent>
          </Card>

          <Card>
            <CardHeader className="flex flex-row items-center justify-between gap-2">
              <div>
                <CardTitle className="text-base">Snapshot History</CardTitle>
                <CardDescription>
                  Immutable snapshots, commit context, and retention eligibility
                </CardDescription>
              </div>
              <Button
                variant="outline"
                size="xs"
                onClick={() => pruneDryRunMutation.mutate()}
                disabled={pruneDryRunMutation.isPending}
              >
                Preview Retention
              </Button>
            </CardHeader>
            <CardContent className="space-y-2.5">
              {snapshotsQuery.isLoading ? (
                <Skeleton className="h-24 w-full" />
              ) : snapshotsQuery.isError ? (
                <p className="text-xs text-destructive">
                  {snapshotsQuery.error instanceof Error
                    ? snapshotsQuery.error.message
                    : 'Unable to load snapshot history.'}
                </p>
              ) : !snapshotsQuery.data || snapshotsQuery.data.length === 0 ? (
                <p className="text-xs text-muted-foreground">
                  No persistent snapshots recorded for this repository yet.
                </p>
              ) : (() => {
                const activeSnap = snapshotsQuery.data.find((s) => s.is_active) ?? null;
                const isHistoricalPreview = Boolean(activeSnap && !activeSnap.is_latest);
                return (
                  <div className="space-y-3">
                    {isHistoricalPreview && activeSnap && (
                      <div className="space-y-2 rounded-md border border-amber-500/40 bg-amber-500/10 p-3 text-xs">
                        <div className="flex flex-wrap items-center justify-between gap-2">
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
                          <Button
                            size="sm"
                            variant="outline"
                            onClick={() => selectLatestMutation.mutate()}
                            disabled={selectLatestMutation.isPending}
                          >
                            Return to latest snapshot
                          </Button>
                        </div>
                        <div className="flex flex-wrap items-center gap-2 pt-1">
                          <input
                            type="text"
                            value={previewPath}
                            onChange={(e) => setPreviewPath(e.target.value)}
                            placeholder="path/to/file.py"
                            className="h-8 min-w-[200px] flex-1 rounded-md border border-border bg-background px-2.5 font-mono text-xs text-foreground"
                          />
                          <Button
                            size="sm"
                            variant="secondary"
                            onClick={() => handlePreviewFile(activeSnap.id)}
                            disabled={isLoadingPreview}
                          >
                            {isLoadingPreview ? 'Loading...' : 'Preview file'}
                          </Button>
                        </div>
                        {previewError && (
                          <p className="text-xs text-destructive">{previewError}</p>
                        )}
                        {previewResult && (
                          <div className="space-y-1 rounded border border-border bg-background p-2">
                            <div className="flex items-center justify-between text-[11px] text-muted-foreground">
                              <span className="font-mono">{previewResult.path}</span>
                              <span>{previewResult.line_count} lines</span>
                            </div>
                            <pre className="max-h-56 overflow-auto whitespace-pre-wrap font-mono text-[11px] text-foreground">
                              {previewResult.is_binary ? '[Binary file]' : previewResult.content}
                            </pre>
                          </div>
                        )}
                      </div>
                    )}
                    {snapshotsQuery.data.slice(0, 6).map((snap) => (
                      <div
                        key={snap.id}
                        className="flex items-center justify-between gap-3 rounded-md border border-border bg-muted/20 p-2.5"
                      >
                        <div className="min-w-0 space-y-0.5">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className="font-mono text-xs font-medium text-foreground">
                              {snap.commit_sha ? snap.commit_sha.slice(0, 7) : snap.snapshot_tag}
                            </span>
                            <Badge variant="outline" className="text-[10px]">
                              {snap.status}
                            </Badge>
                            {snap.is_latest && (
                              <Badge variant="outline" className="text-[10px]">
                                Latest
                              </Badge>
                            )}
                            {snap.is_active && !snap.is_latest && (
                              <Badge variant="secondary" className="text-[10px]">
                                Historical file preview
                              </Badge>
                            )}
                            {snap.eligible_for_pruning && (
                              <Badge variant="destructive" className="text-[10px]">
                                Prune Eligible
                              </Badge>
                            )}
                          </div>
                          <p className="text-xs text-muted-foreground truncate">
                            {snap.commit_message || `${snap.storage_provider} · ${snap.file_count} files`}
                          </p>
                          <p className="text-[11px] text-muted-foreground">
                            {snap.commit_author ? `${snap.commit_author} · ` : ''}
                            {formatRelativeTime(snap.commit_timestamp || snap.completed_at || snap.created_at)}
                          </p>
                        </div>
                        {snap.status === 'completed' && !snap.is_active && !snap.is_latest && (
                          <Button
                            variant="outline"
                            size="xs"
                            disabled={selectSnapshotMutation.isPending}
                            onClick={() => selectSnapshotMutation.mutate(snap.id)}
                          >
                            Preview files
                          </Button>
                        )}
                        {snap.is_latest && isHistoricalPreview && (
                          <Button
                            variant="outline"
                            size="xs"
                            disabled={selectLatestMutation.isPending}
                            onClick={() => selectLatestMutation.mutate()}
                          >
                            Use latest
                          </Button>
                        )}
                      </div>
                    ))}
                  </div>
                );
              })()}
            </CardContent>
          </Card>

          <Card>
            <CardHeader className="flex flex-row items-center justify-between">
              <div>
                <CardTitle className="text-base">Folder Structure Preview</CardTitle>
                <CardDescription>Top-level project layout</CardDescription>
              </div>
              <Button asChild variant="outline" size="xs">
                <Link to={getRepositoryRoute(id, 'explorer')}>Browse All</Link>
              </Button>
            </CardHeader>
            <CardContent>
              {treeQuery.isLoading ? (
                <Skeleton className="h-32 w-full" />
              ) : (
                <div className="rounded-md border border-border bg-muted/30 p-3">
                  {renderFolderPreview(treeQuery.data ?? [])}
                </div>
              )}
            </CardContent>
          </Card>
        </div>
      </div>
    </div>
  );
}
