import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  AlertTriangle,
  ArrowRight,
  Bot,
  Check,
  CheckCircle2,
  ChevronRight,
  Code2,
  Copy,
  Cpu,
  ExternalLink,
  FileCode2,
  FileDiff,
  FileMinus,
  FilePlus,
  GitCommit,
  Layers,
  Loader2,
  Network,
  RefreshCw,
  Search,
  ShieldAlert,
  Sparkles,
  Trash2,
} from 'lucide-react';
import { useMemo, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import { Link, useParams } from 'react-router-dom';
import remarkGfm from 'remark-gfm';
import { toast } from 'sonner';
import { EmptyState } from '@/components/common/EmptyState';
import { ErrorState } from '@/components/common/ErrorState';
import { StatusText } from '@/components/common/StatusText';
import { Button } from '@/components/ui/button';
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { Skeleton } from '@/components/ui/skeleton';
import { cn } from '@/lib/utils';
import { APP_ROUTES } from '@/constants/routes';
import { updatesService } from '@/services';
import type { FileCategoryType, FileChangeType, ImpactLevelType, RepositoryUpdatesData } from '@/types';
import { formatRelativeTime } from '@/utils/formatters';
import {
  getAnalyzedCommitDisplay,
  getRemoteCommitDisplay,
  getSyncStatusInfo,
  getTimelineCommitDisplay,
} from './updatesUtils';

const CHANGE_BADGE: Record<
  FileChangeType,
  { label: string; classes: string; icon: typeof FilePlus }
> = {
  added: {
    label: 'Added',
    classes: 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-400 border-emerald-500/25',
    icon: FilePlus,
  },
  modified: {
    label: 'Modified',
    classes: 'bg-amber-500/10 text-amber-700 dark:text-amber-400 border-amber-500/25',
    icon: FileDiff,
  },
  deleted: {
    label: 'Deleted',
    classes: 'bg-red-500/10 text-red-700 dark:text-red-400 border-red-500/25',
    icon: FileMinus,
  },
  renamed: {
    label: 'Renamed',
    classes: 'bg-purple-500/10 text-purple-700 dark:text-purple-400 border-purple-500/25',
    icon: FileCode2,
  },
};

const IMPACT_LEVEL_BADGE: Record<
  ImpactLevelType,
  { label: string; classes: string }
> = {
  directly_changed: {
    label: 'Directly Changed',
    classes: 'bg-red-500/10 text-red-700 dark:text-red-400 border-red-500/25',
  },
  directly_affected: {
    label: 'Directly Affected',
    classes: 'bg-amber-500/10 text-amber-700 dark:text-amber-400 border-amber-500/25',
  },
  indirectly_affected: {
    label: 'Transitive Dependent',
    classes: 'bg-blue-500/10 text-blue-700 dark:text-blue-400 border-blue-500/25',
  },
  potentially_affected: {
    label: 'Potentially Affected',
    classes: 'bg-purple-500/10 text-purple-700 dark:text-purple-400 border-purple-500/25',
  },
  unknown: {
    label: 'Unknown Impact',
    classes: 'bg-muted text-muted-foreground border-border',
  },
};

type ActiveTab = 'files' | 'symbols' | 'impact' | 'ai_summary';

export function UpdatesPage() {
  const { id = 'repo-cloud-gateway' } = useParams<{ id: string }>();
  const queryClient = useQueryClient();

  const [selectedCommitSha, setSelectedCommitSha] = useState<string | null>(null);
  const [activeTab, setActiveTab] = useState<ActiveTab>('files');
  const [timelineFilter, setTimelineFilter] = useState<'all' | 'analyzed_run' | 'github_commit'>('all');
  const [extraCommits, setExtraCommits] = useState<RepositoryUpdatesData['commits']>([]);
  const [currentPage, setCurrentPage] = useState(1);
  const [hasMoreOverride, setHasMoreOverride] = useState<boolean | null>(null);
  const [isLoadingMore, setIsLoadingMore] = useState(false);
  const [fileSearch, setFileSearch] = useState('');
  const [categoryFilter, setCategoryFilter] = useState<string>('all');
  const [expandedDiffs, setExpandedDiffs] = useState<Record<string, boolean>>({});
  const [copiedShaKey, setCopiedShaKey] = useState<string | null>(null);

  const handleCopySha = async (sha: string, key: string) => {
    try {
      await navigator.clipboard.writeText(sha);
      setCopiedShaKey(key);
      toast.success('Copied full commit SHA');
      window.setTimeout(() => {
        setCopiedShaKey((prev) => (prev === key ? null : prev));
      }, 1500);
    } catch {
      toast.error('Unable to copy commit SHA');
    }
  };

  const updatesQuery = useQuery({
    queryKey: ['repository-updates', id],
    queryFn: () => updatesService.getRepositoryUpdates(id, 1, 20),
  });

  const analyzeMutation = useMutation({
    mutationFn: (targetCommitSha?: string) =>
      updatesService.triggerIncrementalReindex(id, targetCommitSha),
    onSuccess: (updated) => {
      queryClient.setQueryData(['repository-updates', id], updated);
      setExtraCommits([]);
      setCurrentPage(1);
      setHasMoreOverride(null);
      toast.success('Repository update analysis completed successfully.');
    },
    onError: (err) => {
      toast.error(
        err instanceof Error ? err.message : 'Repository update analysis failed.'
      );
    },
  });

  const data = updatesQuery.data;

  const allCommits = useMemo(() => {
    const base = data?.commits ?? [];
    if (extraCommits.length === 0) return base;
    const seen = new Set(base.map((c) => c.sha));
    return [...base, ...extraCommits.filter((c) => !seen.has(c.sha))];
  }, [data?.commits, extraCommits]);

  const analyzedRunsCount = useMemo(
    () => allCommits.filter((c) => Boolean(c.runId)).length,
    [allCommits]
  );

  const githubCommitsCount = useMemo(
    () =>
      allCommits.filter((c) =>
        Boolean(c.isGitHubCommit || c.htmlUrl || c.updateType === 'github_commit')
      ).length,
    [allCommits]
  );

  const filteredTimelineCommits = useMemo(() => {
    if (timelineFilter === 'analyzed_run') {
      return allCommits.filter((c) => Boolean(c.runId));
    }
    if (timelineFilter === 'github_commit') {
      return allCommits.filter((c) =>
        Boolean(c.isGitHubCommit || c.htmlUrl || c.updateType === 'github_commit')
      );
    }
    return allCommits;
  }, [allCommits, timelineFilter]);

  const hasMoreCommits = hasMoreOverride ?? data?.hasMoreCommits ?? false;

  const handleRefreshHistory = async () => {
    setExtraCommits([]);
    setCurrentPage(1);
    setHasMoreOverride(null);
    const res = await updatesQuery.refetch();
    if (!res.isError) {
      toast.success('Repository update history refreshed.');
    }
  };

  const handleLoadMoreCommits = async () => {
    if (isLoadingMore) return;
    setIsLoadingMore(true);
    try {
      const nextPage = currentPage + 1;
      const nextData = await updatesService.getRepositoryUpdates(id, nextPage, 20);
      setExtraCommits((prev) => {
        const seen = new Set(prev.map((c) => c.sha));
        return [...prev, ...nextData.commits.filter((c) => !seen.has(c.sha))];
      });
      setCurrentPage(nextPage);
      setHasMoreOverride(Boolean(nextData.hasMoreCommits));
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to load older commits.');
    } finally {
      setIsLoadingMore(false);
    }
  };

  const deleteRunMutation = useMutation({
    mutationFn: (runId: string) => {
      if (!updatesService.deleteUpdateRun) {
        throw new Error('Delete run is not supported.');
      }
      return updatesService.deleteUpdateRun(id, runId);
    },
    onSuccess: () => {
      toast.success('Analyzed report deleted.');
      setSelectedCommitSha(null);
      queryClient.invalidateQueries({ queryKey: ['repository-updates', id] });
      queryClient.invalidateQueries({ queryKey: ['file-tree', id] });
      queryClient.invalidateQueries({ queryKey: ['file-intelligence', id] });
      queryClient.invalidateQueries({ queryKey: ['execution-workspace', id] });
    },
    onError: (err) => {
      toast.error(err instanceof Error ? err.message : 'Failed to delete analyzed report.');
    },
  });

  const activeCommit = useMemo(() => {
    if (!allCommits.length) return null;
    return allCommits.find((c) => c.sha === selectedCommitSha) ?? filteredTimelineCommits[0] ?? allCommits[0];
  }, [allCommits, filteredTimelineCommits, selectedCommitSha]);

  const selectedRunId = activeCommit?.runId;
  const runDetailQuery = useQuery({
    queryKey: ['update-run-detail', id, selectedRunId],
    queryFn: () => updatesService.getUpdateRunDetail!(id, selectedRunId!),
    enabled: Boolean(
      selectedRunId &&
        updatesService.getUpdateRunDetail &&
        selectedRunId !== data?.activeRunDetail?.id
    ),
  });

  const activeRunDetail =
    selectedRunId && selectedRunId === data?.activeRunDetail?.id
      ? data.activeRunDetail
      : selectedRunId
        ? runDetailQuery.data
        : undefined;

  const needsLiveCommitPreview = Boolean(
    activeCommit?.sha &&
      (activeCommit.isGitHubCommit || activeCommit.updateType === 'github_commit' || Boolean(activeCommit.htmlUrl)) &&
      updatesService.getCommitChanges &&
      (!selectedRunId ||
        (activeRunDetail &&
          activeRunDetail.id === selectedRunId &&
          activeRunDetail.fileChanges.length === 0))
  );

  const commitPreviewQuery = useQuery({
    queryKey: ['commit-changes-preview', id, activeCommit?.sha],
    queryFn: () => updatesService.getCommitChanges!(id, activeCommit!.sha),
    enabled: needsLiveCommitPreview,
    retry: 0,
  });

  const displayedFileChanges = useMemo(() => {
    if (activeRunDetail && activeRunDetail.id === selectedRunId && activeRunDetail.fileChanges.length > 0) {
      return activeRunDetail.fileChanges;
    }
    if (commitPreviewQuery.data?.fileChanges?.length) {
      return commitPreviewQuery.data.fileChanges;
    }
    return activeRunDetail?.fileChanges ?? activeCommit?.changedFiles ?? [];
  }, [activeRunDetail, selectedRunId, commitPreviewQuery.data, activeCommit]);

  // Filtered files
  const filteredFiles = useMemo(() => {
    return displayedFileChanges.filter((f) => {
      const matchesSearch = f.path.toLowerCase().includes(fileSearch.toLowerCase());
      const matchesCategory =
        categoryFilter === 'all' || (f.fileCategory && f.fileCategory === categoryFilter);
      return matchesSearch && matchesCategory;
    });
  }, [displayedFileChanges, fileSearch, categoryFilter]);

  const toggleDiff = (path: string) => {
    setExpandedDiffs((prev) => ({ ...prev, [path]: !prev[path] }));
  };

  if (updatesQuery.isError) {
    return (
      <ErrorState
        message="Unable to load repository updates intelligence."
        onRetry={() => updatesQuery.refetch()}
      />
    );
  }

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h1 className="font-heading text-2xl font-bold tracking-tight">
            Repository Update Intelligence
          </h1>
          <p className="text-sm text-muted-foreground">
            Track code changes, AST symbol mutations, blast-radius ripples, and AI explanations.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={handleRefreshHistory}
            disabled={updatesQuery.isFetching || analyzeMutation.isPending}
            className="w-fit whitespace-nowrap shrink-0"
          >
            <RefreshCw className={cn('mr-1.5 size-4', updatesQuery.isFetching && 'animate-spin')} />
            Refresh History
          </Button>
          <Button
            type="button"
            size="sm"
            onClick={() => analyzeMutation.mutate(undefined)}
            disabled={analyzeMutation.isPending || updatesQuery.isLoading}
            className="w-fit whitespace-nowrap shrink-0"
          >
            {analyzeMutation.isPending ? (
              <>
                <Loader2 className="mr-1.5 size-4 animate-spin" />
                Analyzing Updates...
              </>
            ) : (
              <>
                <Sparkles className="mr-1.5 size-4" />
                Run Update Analysis
              </>
            )}
          </Button>
        </div>
      </div>

      {/* Sync Status Cards */}
      {updatesQuery.isLoading || !data ? (
        <Skeleton className="h-24 w-full" />
      ) : (() => {
        const analyzedDisplay = getAnalyzedCommitDisplay(data);
        const remoteDisplay = getRemoteCommitDisplay(data);
        const syncStatus = getSyncStatusInfo(data);
        return (
          <div className="grid grid-cols-1 gap-4 md:grid-cols-4">
            <Card>
              <CardHeader className="pb-1.5">
                <CardTitle className="text-xs font-medium text-muted-foreground">
                  Currently Analyzed State
                </CardTitle>
              </CardHeader>
              <CardContent className="flex items-center justify-between gap-2">
                <div
                  className="flex items-center gap-2 font-mono text-lg font-bold min-w-0"
                  title={analyzedDisplay.tooltip}
                >
                  <GitCommit className="size-4 shrink-0 text-muted-foreground" />
                  <span className="truncate">{analyzedDisplay.shortLabel}</span>
                </div>
                {analyzedDisplay.fullSha && (
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-xs"
                    onClick={() => handleCopySha(analyzedDisplay.fullSha!, 'analyzed')}
                    aria-label={`Copy full analyzed commit SHA ${analyzedDisplay.fullSha}`}
                    title={`Copy ${analyzedDisplay.fullSha}`}
                  >
                    {copiedShaKey === 'analyzed' ? (
                      <Check className="size-3.5 text-emerald-500" />
                    ) : (
                      <Copy className="size-3.5 text-muted-foreground" />
                    )}
                  </Button>
                )}
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="pb-1.5">
                <CardTitle className="text-xs font-medium text-muted-foreground">
                  Latest Remote Reference
                </CardTitle>
              </CardHeader>
              <CardContent className="flex items-center justify-between gap-2">
                <div
                  className="flex items-center gap-2 font-mono text-lg font-bold min-w-0"
                  title={remoteDisplay.tooltip}
                >
                  <GitCommit className="size-4 shrink-0 text-primary" />
                  <span className="truncate">{remoteDisplay.shortLabel}</span>
                </div>
                {remoteDisplay.fullSha && (
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-xs"
                    onClick={() => handleCopySha(remoteDisplay.fullSha!, 'remote')}
                    aria-label={`Copy full remote commit SHA ${remoteDisplay.fullSha}`}
                    title={`Copy ${remoteDisplay.fullSha}`}
                  >
                    {copiedShaKey === 'remote' ? (
                      <Check className="size-3.5 text-emerald-500" />
                    ) : (
                      <Copy className="size-3.5 text-muted-foreground" />
                    )}
                  </Button>
                )}
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="pb-1.5">
                <CardTitle className="text-xs font-medium text-muted-foreground">
                  Synchronization
                </CardTitle>
              </CardHeader>
              <CardContent>
                {syncStatus.kind === 'remote_unavailable' ? (
                  <div className="space-y-0.5">
                    <span className="inline-flex items-center gap-1.5 text-sm font-semibold text-destructive">
                      <AlertTriangle className="size-4 shrink-0" />
                      {syncStatus.label}
                    </span>
                    {syncStatus.detail && (
                      <p className="text-[11px] text-muted-foreground line-clamp-2">
                        {syncStatus.detail}
                      </p>
                    )}
                  </div>
                ) : syncStatus.kind === 'update_available' || syncStatus.kind === 'stale' ? (
                  <div className="space-y-0.5">
                    <span className="text-sm font-semibold text-amber-600 dark:text-amber-400">
                      {syncStatus.label}
                    </span>
                    {syncStatus.detail && (
                      <p className="text-[11px] text-muted-foreground line-clamp-2">
                        {syncStatus.detail}
                      </p>
                    )}
                  </div>
                ) : syncStatus.kind === 'unlinked' ? (
                  <div className="space-y-0.5">
                    <span className="text-sm font-semibold text-muted-foreground">
                      {syncStatus.label}
                    </span>
                    {syncStatus.detail && (
                      <p className="text-[11px] text-muted-foreground line-clamp-2">
                        {syncStatus.detail}
                      </p>
                    )}
                  </div>
                ) : (
                  <span className="inline-flex items-center gap-1.5 text-sm font-semibold text-emerald-600 dark:text-emerald-400">
                    <CheckCircle2 className="size-4" />
                    {syncStatus.label}
                  </span>
                )}
              </CardContent>
            </Card>

            <Card>
              <CardHeader className="pb-1.5">
                <CardTitle className="text-xs font-medium text-muted-foreground">
                  Blast Radius Impact
                </CardTitle>
              </CardHeader>
              <CardContent className="flex items-center gap-2 text-lg font-bold font-mono">
                <ShieldAlert className="size-4 text-amber-500" />
                {activeRunDetail
                  ? activeRunDetail.impactMetrics.directlyAffected +
                    activeRunDetail.impactMetrics.indirectlyAffected
                  : 0}{' '}
                <span className="text-xs font-normal text-muted-foreground">dependents</span>
              </CardContent>
            </Card>
          </div>
        );
      })()}

      {/* Synchronization Error Banner */}
      {!updatesQuery.isLoading && data?.remoteCheckFailed && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-xs text-amber-800 dark:text-amber-300"
        >
          <div className="flex items-center gap-2 min-w-0 flex-1">
            <AlertTriangle className="size-4 shrink-0" />
            <span className="break-words">
              {data.remoteCheckError ||
                'Unable to synchronize commit history from GitHub. Verify repository permissions or reconnect GitHub in Settings.'}
            </span>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <Button
              type="button"
              variant="outline"
              size="xs"
              onClick={handleRefreshHistory}
              disabled={updatesQuery.isFetching}
            >
              Retry Sync
            </Button>
            <Button type="button" variant="outline" size="xs" asChild>
              <Link to={APP_ROUTES.SETTINGS}>GitHub Settings</Link>
            </Button>
          </div>
        </div>
      )}

      {/* Mutation Error Banner */}
      {analyzeMutation.isError && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-destructive/40 bg-destructive/10 px-4 py-3 text-xs text-destructive"
        >
          <div className="flex items-center gap-2 min-w-0 flex-1">
            <AlertTriangle className="size-4 shrink-0" />
            <span className="break-words">
              {analyzeMutation.error instanceof Error
                ? analyzeMutation.error.message
                : 'Repository update analysis failed.'}
            </span>
          </div>
          <Button
            type="button"
            variant="outline"
            size="xs"
            onClick={() => analyzeMutation.mutate(undefined)}
            disabled={analyzeMutation.isPending}
          >
            Retry
          </Button>
        </div>
      )}

      {/* Main Layout */}
      {!updatesQuery.isLoading && data && allCommits.length === 0 ? (
        <EmptyState
          icon={<GitCommit className="size-5" />}
          title="No updates or commits recorded yet"
          description="No analyzed update runs or GitHub commits were found for this repository. Run an update analysis to inspect the repository state."
          actionLabel="Run Update Analysis"
          onAction={() => analyzeMutation.mutate(undefined)}
        />
      ) : !updatesQuery.isLoading && data && (
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-12">
          {/* Left Column: Timeline */}
          <div className="space-y-3 lg:col-span-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h2 className="text-sm font-semibold text-foreground">Update Timeline</h2>
              <span className="text-xs text-muted-foreground">
                {filteredTimelineCommits.length} item{filteredTimelineCommits.length === 1 ? '' : 's'}
              </span>
            </div>

            <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
              {[
                { key: 'all', label: `All (${allCommits.length})` },
                { key: 'analyzed_run', label: `Analysis Runs (${analyzedRunsCount})` },
                { key: 'github_commit', label: `GitHub Commits (${githubCommitsCount})` },
              ].map((opt) => (
                <button
                  key={opt.key}
                  type="button"
                  onClick={() => setTimelineFilter(opt.key as typeof timelineFilter)}
                  className={cn(
                    'rounded-md border px-2 py-1 font-medium transition-colors',
                    timelineFilter === opt.key
                      ? 'border-primary/40 bg-primary/10 text-primary'
                      : 'border-border bg-card text-muted-foreground hover:text-foreground'
                  )}
                >
                  {opt.label}
                </button>
              ))}
            </div>

            <div className="space-y-2 max-h-[620px] overflow-y-auto pr-1">
              {filteredTimelineCommits.length === 0 ? (
                <div className="rounded-xl border border-dashed p-6 text-center text-xs text-muted-foreground">
                  No entries match this filter.
                </div>
              ) : (
                filteredTimelineCommits.map((commit) => {
                  const isSelected = activeCommit?.sha === commit.sha;
                  const hasRun = Boolean(commit.runId);
                  const isGh = Boolean(
                    commit.isGitHubCommit || commit.htmlUrl || commit.updateType === 'github_commit'
                  );
                  const badgeLabel = hasRun
                    ? isGh
                      ? 'Analyzed Commit'
                      : 'Analysis Run'
                    : 'GitHub Commit';
                  return (
                    <button
                      key={commit.sha}
                      type="button"
                      onClick={() => setSelectedCommitSha(commit.sha)}
                      className={cn(
                        'w-full rounded-xl border p-3.5 text-left transition-colors space-y-1.5',
                        isSelected
                          ? 'border-primary bg-accent/40 shadow-sm'
                          : 'border-border bg-card hover:bg-muted/40'
                      )}
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex items-center gap-1.5">
                          {(() => {
                            const timelineDisplay = getTimelineCommitDisplay(commit);
                            return (
                              <span
                                className="font-mono text-xs font-bold text-primary"
                                title={timelineDisplay.tooltip}
                              >
                                {timelineDisplay.shortLabel}
                              </span>
                            );
                          })()}
                          <span
                            className={cn(
                              'rounded px-1.5 py-0.5 text-[10px] font-medium border',
                              hasRun
                                ? 'bg-indigo-500/10 text-indigo-600 dark:text-indigo-400 border-indigo-500/25'
                                : 'bg-muted text-muted-foreground border-border'
                            )}
                          >
                            {badgeLabel}
                          </span>
                        </div>
                        <StatusText status={commit.analysisStatus} />
                      </div>
                      <p className="text-xs font-medium text-foreground line-clamp-3 break-words">
                        {commit.message}
                      </p>
                      <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-muted-foreground pt-1">
                        <span className="truncate">{commit.author}</span>
                        <span className="shrink-0">{formatRelativeTime(commit.timestamp)}</span>
                      </div>
                    </button>
                  );
                })
              )}

              {hasMoreCommits && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={handleLoadMoreCommits}
                  disabled={isLoadingMore}
                  className="w-full text-xs"
                >
                  {isLoadingMore ? (
                    <>
                      <Loader2 className="mr-1.5 size-3.5 animate-spin" />
                      Loading older commits...
                    </>
                  ) : (
                    'Load More Commits'
                  )}
                </Button>
              )}
            </div>
          </div>

          {/* Right Column: Multi-tab Explorer or Commit Detail */}
          <div className="lg:col-span-8 space-y-4">
            {activeCommit && !activeCommit.runId ? (
              <Card>
                <CardHeader className="border-b border-border pb-3">
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div className="space-y-1 min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="rounded bg-muted px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">
                          GitHub Commit
                        </span>
                        <span className="font-mono text-xs text-muted-foreground">
                          {activeCommit.sha}
                        </span>
                      </div>
                      <CardTitle className="text-base whitespace-pre-wrap break-words pt-1">
                        {activeCommit.message}
                      </CardTitle>
                      <CardDescription className="text-xs">
                        Author: {activeCommit.author} · {formatRelativeTime(activeCommit.timestamp)}
                      </CardDescription>
                    </div>
                    <div className="flex items-center gap-2 shrink-0">
                      {activeCommit.htmlUrl && (
                        <Button asChild variant="outline" size="xs">
                          <a href={activeCommit.htmlUrl} target="_blank" rel="noreferrer">
                            View on GitHub
                            <ExternalLink className="ml-1 size-3" />
                          </a>
                        </Button>
                      )}
                      <Button
                        type="button"
                        size="xs"
                        variant="outline"
                        onClick={() => analyzeMutation.mutate(activeCommit.sha)}
                        disabled={analyzeMutation.isPending}
                      >
                        {analyzeMutation.isPending ? (
                          <Loader2 className="mr-1 size-3 animate-spin" />
                        ) : (
                          <Sparkles className="mr-1 size-3" />
                        )}
                        Save Full Report
                      </Button>
                    </div>
                  </div>
                </CardHeader>
                <CardContent className="p-4 space-y-3">
                  {commitPreviewQuery.isLoading ? (
                    <div className="space-y-2 py-4">
                      <Skeleton className="h-10 w-full" />
                      <Skeleton className="h-10 w-full" />
                    </div>
                  ) : commitPreviewQuery.isError ? (
                    <div className="rounded-lg border border-dashed p-4 text-center text-xs text-muted-foreground">
                      {commitPreviewQuery.error instanceof Error
                        ? commitPreviewQuery.error.message
                        : 'Unable to load commit diff from GitHub.'}
                    </div>
                  ) : displayedFileChanges.length === 0 ? (
                    <div className="rounded-lg border border-dashed p-4 text-center text-xs text-muted-foreground">
                      No file changes returned for this commit.
                    </div>
                  ) : (
                    <div className="divide-y divide-border border rounded-xl overflow-hidden">
                      {displayedFileChanges.map((file) => {
                        const badge = CHANGE_BADGE[file.changeType] ?? CHANGE_BADGE.modified;
                        const Icon = badge.icon;
                        const isExpanded = !!expandedDiffs[file.path];
                        return (
                          <div key={file.path} className="p-3 space-y-2">
                            <div className="flex items-center justify-between gap-2">
                              <div className="flex items-center gap-2 min-w-0">
                                <span
                                  className={cn(
                                    'inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[10px] font-medium shrink-0',
                                    badge.classes
                                  )}
                                >
                                  <Icon className="size-3" />
                                  {badge.label}
                                </span>
                                <span className="font-mono text-xs font-semibold truncate">
                                  {file.path}
                                </span>
                              </div>
                              <div className="flex items-center gap-3 shrink-0 font-mono text-xs">
                                <span className="text-emerald-600 dark:text-emerald-400">
                                  +{file.additions}
                                </span>
                                <span className="text-destructive">-{file.deletions}</span>
                                {file.diffPatch ? (
                                  <Button
                                    variant="ghost"
                                    size="xs"
                                    onClick={() => toggleDiff(file.path)}
                                    className="h-6 px-1.5 text-[10px]"
                                  >
                                    {isExpanded ? 'Hide Diff' : 'View Diff'}
                                  </Button>
                                ) : (
                                  <span className="rounded border border-border bg-muted/50 px-1.5 py-0.5 text-[10px] text-muted-foreground">
                                    No Patch
                                  </span>
                                )}
                              </div>
                            </div>
                            <p className="text-xs text-muted-foreground">{file.summary}</p>
                            {isExpanded && file.diffPatch && (
                              <pre className="p-3 bg-muted/60 rounded-lg font-mono text-[11px] overflow-x-auto leading-relaxed border border-border/60">
                                {file.diffPatch}
                              </pre>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  )}
                </CardContent>
              </Card>
            ) : activeCommit && (
              <Card>
                <CardHeader className="border-b border-border pb-3">
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div className="min-w-0 flex-1">
                      {(() => {
                        const activeDisplay = getTimelineCommitDisplay(activeCommit);
                        return (
                          <CardTitle className="text-base flex flex-wrap items-center gap-2">
                            <span>
                              {activeDisplay.isGitSha
                                ? `Commit ${activeDisplay.shortLabel} Analysis`
                                : `Analysis ${activeDisplay.shortLabel}`}
                            </span>
                            {activeDisplay.fullSha && (
                              <>
                                <span
                                  className="font-mono text-xs font-normal text-muted-foreground"
                                  title={activeDisplay.tooltip}
                                >
                                  ({activeDisplay.shortLabel})
                                </span>
                                <Button
                                  type="button"
                                  variant="ghost"
                                  size="icon-xs"
                                  onClick={() => handleCopySha(activeDisplay.fullSha!, 'active-detail')}
                                  aria-label={`Copy full commit SHA ${activeDisplay.fullSha}`}
                                  title={`Copy ${activeDisplay.fullSha}`}
                                >
                                  {copiedShaKey === 'active-detail' ? (
                                    <Check className="size-3.5 text-emerald-500" />
                                  ) : (
                                    <Copy className="size-3.5 text-muted-foreground" />
                                  )}
                                </Button>
                              </>
                            )}
                          </CardTitle>
                        );
                      })()}
                      <CardDescription className="mt-1 whitespace-pre-wrap break-words">
                        {activeCommit.message}
                      </CardDescription>
                    </div>
                    <div className="flex items-center gap-2 shrink-0">
                      {activeCommit.htmlUrl && (
                        <Button asChild variant="ghost" size="xs">
                          <a href={activeCommit.htmlUrl} target="_blank" rel="noreferrer">
                            GitHub
                            <ExternalLink className="ml-1 size-3" />
                          </a>
                        </Button>
                      )}
                      {activeCommit.runId && (
                        <Button
                          type="button"
                          variant="ghost"
                          size="xs"
                          onClick={() => deleteRunMutation.mutate(activeCommit.runId!)}
                          disabled={deleteRunMutation.isPending}
                          className="text-destructive hover:text-destructive"
                          title="Delete this analyzed report"
                        >
                          <Trash2 className="size-3.5" />
                        </Button>
                      )}
                      <StatusText status={activeCommit.analysisStatus} />
                    </div>
                  </div>

                  {/* Tabs */}
                  <div className="flex items-center gap-2 pt-3 border-t border-border/50 mt-3 overflow-x-auto">
                    <button
                      type="button"
                      onClick={() => setActiveTab('files')}
                      className={cn(
                        'inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition-colors',
                        activeTab === 'files'
                          ? 'bg-primary text-primary-foreground'
                          : 'bg-muted/50 text-muted-foreground hover:bg-muted'
                      )}
                    >
                      <FileDiff className="size-3.5" />
                      Changed Files ({filteredFiles.length})
                    </button>

                    <button
                      type="button"
                      onClick={() => setActiveTab('symbols')}
                      className={cn(
                        'inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition-colors',
                        activeTab === 'symbols'
                          ? 'bg-primary text-primary-foreground'
                          : 'bg-muted/50 text-muted-foreground hover:bg-muted'
                      )}
                    >
                      <Code2 className="size-3.5" />
                      Changed Symbols ({activeRunDetail?.symbolChanges.length ?? 0})
                    </button>

                    <button
                      type="button"
                      onClick={() => setActiveTab('impact')}
                      className={cn(
                        'inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition-colors',
                        activeTab === 'impact'
                          ? 'bg-primary text-primary-foreground'
                          : 'bg-muted/50 text-muted-foreground hover:bg-muted'
                      )}
                    >
                      <Network className="size-3.5" />
                      Blast Radius ({activeRunDetail?.impactRecords.length ?? 0})
                    </button>

                    <button
                      type="button"
                      onClick={() => setActiveTab('ai_summary')}
                      className={cn(
                        'inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium transition-colors',
                        activeTab === 'ai_summary'
                          ? 'bg-primary text-primary-foreground'
                          : 'bg-muted/50 text-muted-foreground hover:bg-muted'
                      )}
                    >
                      <Sparkles className="size-3.5" />
                      AI Summary & Risks
                    </button>
                  </div>
                </CardHeader>

                <CardContent className="p-4">
                  {/* TAB 1: Changed Files */}
                  {activeTab === 'files' && (
                    <div className="space-y-3">
                      <div className="flex flex-col sm:flex-row gap-2 sm:items-center justify-between">
                        <div className="relative flex-1 max-w-sm">
                          <Search className="absolute left-2.5 top-2.5 size-3.5 text-muted-foreground" />
                          <Input
                            placeholder="Search changed files..."
                            value={fileSearch}
                            onChange={(e) => setFileSearch(e.target.value)}
                            className="pl-8 h-8 text-xs"
                          />
                        </div>

                        <div className="flex items-center gap-1 overflow-x-auto text-[11px]">
                          {['all', 'source', 'config', 'manifest', 'documentation'].map((cat) => (
                            <button
                              key={cat}
                              type="button"
                              onClick={() => setCategoryFilter(cat)}
                              className={cn(
                                'px-2 py-1 rounded border capitalize transition-colors',
                                categoryFilter === cat
                                  ? 'bg-secondary text-secondary-foreground font-semibold border-secondary'
                                  : 'text-muted-foreground border-transparent hover:bg-muted'
                              )}
                            >
                              {cat}
                            </button>
                          ))}
                        </div>
                      </div>

                      <div className="divide-y divide-border border rounded-xl overflow-hidden">
                        {filteredFiles.length === 0 ? (
                          <div className="p-6 text-center text-xs text-muted-foreground">
                            No changed files match your filter.
                          </div>
                        ) : (
                          filteredFiles.map((file) => {
                            const badge = CHANGE_BADGE[file.changeType] ?? CHANGE_BADGE.modified;
                            const Icon = badge.icon;
                            const isExpanded = !!expandedDiffs[file.path];

                            return (
                              <div key={file.path} className="p-3 space-y-2">
                                <div className="flex items-center justify-between gap-2">
                                  <div className="flex items-center gap-2 min-w-0">
                                    <span
                                      className={cn(
                                        'inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[10px] font-medium shrink-0',
                                        badge.classes
                                      )}
                                    >
                                      <Icon className="size-3" />
                                      {badge.label}
                                    </span>
                                    <span className="font-mono text-xs font-semibold truncate">
                                      {file.path}
                                    </span>
                                  </div>

                                  <div className="flex items-center gap-3 shrink-0 font-mono text-xs">
                                    <span className="text-emerald-600 dark:text-emerald-400">
                                      +{file.additions}
                                    </span>
                                    <span className="text-destructive">-{file.deletions}</span>
                                    {file.diffPatch ? (
                                      <Button
                                        variant="ghost"
                                        size="xs"
                                        onClick={() => toggleDiff(file.path)}
                                        className="h-6 px-1.5 text-[10px]"
                                      >
                                        {isExpanded ? 'Hide Diff' : 'View Diff'}
                                      </Button>
                                    ) : (
                                      <span
                                        className="rounded border border-border bg-muted/50 px-1.5 py-0.5 text-[10px] text-muted-foreground"
                                        title="GitHub did not provide a text diff patch (binary file, rename without edits, or patch size limit exceeded)."
                                      >
                                        No Patch
                                      </span>
                                    )}
                                  </div>
                                </div>

                                <p className="text-xs text-muted-foreground">{file.summary}</p>

                                {isExpanded && file.diffPatch && (
                                  <pre className="p-3 bg-muted/60 rounded-lg font-mono text-[11px] overflow-x-auto leading-relaxed border border-border/60">
                                    {file.diffPatch}
                                  </pre>
                                )}
                              </div>
                            );
                          })
                        )}
                      </div>
                    </div>
                  )}

                  {/* TAB 2: Changed Symbols */}
                  {activeTab === 'symbols' && (
                    <div className="space-y-3">
                      {!activeRunDetail?.symbolChanges.length ? (
                        <div className="p-8 text-center text-xs text-muted-foreground">
                          No symbol changes (functions, classes, endpoints) were extracted for this update run.
                        </div>
                      ) : (
                        <div className="space-y-2">
                          {activeRunDetail.symbolChanges.map((sym) => (
                            <div
                              key={sym.id}
                              className="p-3 border rounded-xl bg-card/60 space-y-1.5"
                            >
                              <div className="flex items-center justify-between gap-2">
                                <div className="flex items-center gap-2">
                                  <span className="font-mono text-xs font-bold text-foreground">
                                    {sym.symbolName}
                                  </span>
                                  <span className="text-[10px] px-1.5 py-0.5 rounded bg-muted text-muted-foreground">
                                    {sym.symbolType}
                                  </span>
                                  {sym.scope && (
                                    <span className="text-[10px] text-muted-foreground">
                                      in scope {sym.scope}
                                    </span>
                                  )}
                                </div>
                                <span
                                  className={cn(
                                    'text-[10px] uppercase font-bold px-1.5 py-0.5 rounded border',
                                    sym.changeType === 'added'
                                      ? 'text-emerald-600 border-emerald-500/20 bg-emerald-500/10'
                                      : sym.changeType === 'deleted'
                                      ? 'text-red-600 border-red-500/20 bg-red-500/10'
                                      : 'text-amber-600 border-amber-500/20 bg-amber-500/10'
                                  )}
                                >
                                  {sym.changeType}
                                </span>
                              </div>

                              {sym.newSignature && (
                                <div className="font-mono text-[11px] bg-muted/50 p-2 rounded border border-border/40">
                                  {sym.oldSignature && sym.changeType === 'modified' && (
                                    <div className="text-muted-foreground line-through opacity-70">
                                      {sym.oldSignature}
                                    </div>
                                  )}
                                  <div className="text-foreground">{sym.newSignature}</div>
                                </div>
                              )}
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                  )}

                  {/* TAB 3: Blast Radius Impact */}
                  {activeTab === 'impact' && (
                    <div className="space-y-4">
                      {/* Metrics Summary */}
                      {activeRunDetail && (
                        <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
                          <div className="p-3 border rounded-xl bg-card">
                            <span className="text-[11px] text-muted-foreground">Directly Changed</span>
                            <div className="text-lg font-bold font-mono">
                              {activeRunDetail.impactMetrics.directlyChanged}
                            </div>
                          </div>
                          <div className="p-3 border rounded-xl bg-card">
                            <span className="text-[11px] text-muted-foreground">Direct Callers/Deps</span>
                            <div className="text-lg font-bold font-mono text-amber-600 dark:text-amber-400">
                              {activeRunDetail.impactMetrics.directlyAffected}
                            </div>
                          </div>
                          <div className="p-3 border rounded-xl bg-card">
                            <span className="text-[11px] text-muted-foreground">Transitive Chain</span>
                            <div className="text-lg font-bold font-mono text-blue-600 dark:text-blue-400">
                              {activeRunDetail.impactMetrics.indirectlyAffected}
                            </div>
                          </div>
                          <div className="p-3 border rounded-xl bg-card">
                            <span className="text-[11px] text-muted-foreground">Potential Impacts</span>
                            <div className="text-lg font-bold font-mono text-purple-600 dark:text-purple-400">
                              {activeRunDetail.impactMetrics.potentiallyAffected}
                            </div>
                          </div>
                        </div>
                      )}

                      {/* List */}
                      <div className="space-y-2">
                        {!activeRunDetail?.impactRecords.length ? (
                          <div className="p-8 text-center text-xs text-muted-foreground">
                            No downstream impact records identified for this update run.
                          </div>
                        ) : (
                          activeRunDetail.impactRecords.map((rec) => {
                            const badge =
                              IMPACT_LEVEL_BADGE[rec.impactLevel] ?? IMPACT_LEVEL_BADGE.unknown;
                            return (
                              <div
                                key={rec.id}
                                className="p-3 border rounded-xl bg-card/60 flex items-center justify-between gap-3 text-xs"
                              >
                                <div className="space-y-1 min-w-0">
                                  <div className="flex items-center gap-2">
                                    <span className="font-mono font-bold text-foreground truncate">
                                      {rec.affectedIdentifier}
                                    </span>
                                    <span className="text-[10px] px-1.5 py-0.5 rounded bg-muted text-muted-foreground">
                                      {rec.affectedType}
                                    </span>
                                  </div>
                                  <p className="text-[11px] text-muted-foreground">
                                    {rec.evidenceReason}
                                  </p>
                                </div>

                                <span
                                  className={cn(
                                    'inline-flex items-center rounded border px-2 py-0.5 text-[10px] font-medium shrink-0',
                                    badge.classes
                                  )}
                                >
                                  {badge.label}
                                </span>
                              </div>
                            );
                          })
                        )}
                      </div>
                    </div>
                  )}

                  {/* TAB 4: AI Summary & Risks */}
                  {activeTab === 'ai_summary' && (
                    <div className="space-y-4">
                      {activeRunDetail?.aiSummaryMarkdown ? (
                        <div className="prose prose-sm dark:prose-invert max-w-none p-4 rounded-xl border bg-muted/20">
                          <ReactMarkdown remarkPlugins={[remarkGfm]}>
                            {activeRunDetail.aiSummaryMarkdown}
                          </ReactMarkdown>
                        </div>
                      ) : (
                        <div className="p-8 text-center space-y-3">
                          <Bot className="size-8 mx-auto text-muted-foreground opacity-60" />
                          <p className="text-xs text-muted-foreground">
                            No AI summary generated for this run yet.
                          </p>
                          <Button
                            size="sm"
                            variant="outline"
                            onClick={() => analyzeMutation.mutate(activeCommit?.sha)}
                            disabled={analyzeMutation.isPending}
                          >
                            <Sparkles className="size-3.5 mr-1.5" />
                            Generate Grounded Explanation
                          </Button>
                        </div>
                      )}
                    </div>
                  )}
                </CardContent>
              </Card>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
