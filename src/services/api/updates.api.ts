import type { UpdatesService } from './intelligence.service';
import type {
  CommitUpdateRecord,
  RepositoryUpdatesData,
  UpdateRunDetail,
} from '@/types';
import { apiFetch } from './client';

export class ApiUpdatesService implements UpdatesService {
  async getRepositoryUpdates(
    repositoryId: string,
    page = 1,
    perPage = 20
  ): Promise<RepositoryUpdatesData> {
    const res = await apiFetch(
      `/repositories/${repositoryId}/updates/history?page=${page}&per_page=${perPage}`
    );

    if (!res.ok) {
      if (res.status === 404) {
        return {
          repositoryId,
          currentAnalyzedSha: 'latest',
          latestRemoteSha: 'latest',
          hasPendingUpdates: false,
          totalRuns: 0,
          commitHistoryPage: page,
          commitHistoryPerPage: perPage,
          hasMoreCommits: false,
          commits: [],
          activeRunDetail: null,
        };
      }
      throw new Error(`Failed to load repository update history: ${res.statusText}`);
    }

    const raw = await res.json();
    const commits: CommitUpdateRecord[] = [];
    const seenShas = new Set<string>();
    const commitBySha = new Map<string, any>();

    for (const c of raw.commit_history || []) {
      if (c.sha) {
        commitBySha.set(c.sha, c);
      }
    }

    if (page === 1) {
      for (const run of raw.update_runs || []) {
        const target = run.target_version;
        const sha = run.target_commit_sha || target?.commit_sha || run.id;
        seenShas.add(sha);
        const matchedGh = commitBySha.get(sha);
        const isGitHubCommit = Boolean(
          run.is_github_commit ||
            matchedGh ||
            (target?.source_type === 'github_commit' && Boolean(run.target_commit_sha || target?.commit_sha))
        );
        const message =
          target?.commit_message ||
          matchedGh?.message ||
          (isGitHubCommit ? `GitHub commit ${sha.slice(0, 7)}` : `Update analysis run ${run.id.slice(0, 8)}`);
        const author =
          target?.author_name ||
          matchedGh?.author_name ||
          (isGitHubCommit ? 'GitHub Author' : 'RepoMind Analysis');
        const timestamp =
          target?.commit_timestamp ||
          matchedGh?.author_date ||
          run.analyzed_at ||
          run.created_at;

        commits.push({
          runId: run.id,
          updateType: 'analyzed_run',
          isGitHubCommit,
          sha,
          shortSha: sha.slice(0, 7),
          message,
          author,
          timestamp,
          htmlUrl: run.commit_html_url ?? matchedGh?.html_url ?? null,
          analysisStatus:
            run.status === 'completed'
              ? 'completed'
              : run.status === 'failed'
                ? 'failed'
                : 'pending',
          impactSummary: `${run.total_files_changed} files changed, ${run.total_symbols_changed} symbols analyzed (+${run.total_additions}/-${run.total_deletions})`,
          changedFiles: [],
        });
      }
    }

    for (const c of raw.commit_history || []) {
      const sha = c.sha;
      if (!sha || seenShas.has(sha)) continue;
      seenShas.add(sha);
      commits.push({
        runId: c.analyzed_run_id || undefined,
        updateType: c.analyzed_run_id ? 'analyzed_run' : 'github_commit',
        isGitHubCommit: true,
        sha,
        shortSha: c.short_sha || sha.slice(0, 7),
        message: c.message || 'Commit message unavailable',
        author: c.author_name || 'GitHub Author',
        timestamp: c.author_date || new Date().toISOString(),
        htmlUrl: c.html_url ?? null,
        analysisStatus: c.analyzed_run_id ? 'completed' : 'pending',
        impactSummary: c.analyzed_run_id
          ? 'Analyzed update run'
          : 'Pending GitHub commit (not yet analyzed)',
        changedFiles: [],
      });
    }

    commits.sort((a, b) => {
      const ta = Date.parse(a.timestamp || '') || 0;
      const tb = Date.parse(b.timestamp || '') || 0;
      return tb - ta;
    });

    // Fetch the latest run detail if available
    let activeRunDetail: UpdateRunDetail | null = null;
    if (page === 1 && raw.update_runs && raw.update_runs.length > 0) {
      try {
        activeRunDetail = await this.getUpdateRunDetail(repositoryId, raw.update_runs[0].id);
        if (activeRunDetail && commits.length > 0) {
          const matching = commits.find((c) => c.runId === activeRunDetail?.id);
          if (matching) {
            matching.changedFiles = activeRunDetail.fileChanges;
          }
        }
      } catch {
        // ignore
      }
    }

    return {
      repositoryId,
      currentAnalyzedSha: raw.current_commit_sha || (commits[0]?.shortSha ?? 'main'),
      latestRemoteSha: raw.latest_remote_sha || (commits[0]?.shortSha ?? 'main'),
      hasPendingUpdates: raw.has_pending_updates ?? false,
      remoteCheckFailed: raw.remote_check_failed ?? false,
      remoteCheckError: raw.remote_check_error ?? null,
      remoteRetryAfterSeconds: raw.remote_retry_after_seconds ?? null,
      remoteResetAt: raw.remote_reset_at ?? null,
      totalRuns: raw.total_runs ?? commits.length,
      commitHistoryPage: raw.commit_history_page ?? page,
      commitHistoryPerPage: raw.commit_history_per_page ?? perPage,
      hasMoreCommits: raw.has_more_commits ?? false,
      commits,
      activeRunDetail,
    };
  }

  async triggerIncrementalReindex(
    repositoryId: string,
    targetCommitSha?: string
  ): Promise<RepositoryUpdatesData> {
    const res = await apiFetch(`/repositories/${repositoryId}/updates/analyze`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({
        include_ai_summary: true,
        ...(targetCommitSha ? { target_commit_sha: targetCommitSha } : {}),
      }),
    });

    if (!res.ok) {
      const errJson = await res.json().catch(() => null);
      throw new Error(
        errJson?.detail ||
          errJson?.error?.message ||
          `Failed to trigger incremental analysis: ${res.statusText}`
      );
    }

    return this.getRepositoryUpdates(repositoryId);
  }

  async getUpdateRunDetail(repositoryId: string, runId: string): Promise<UpdateRunDetail> {
    const res = await apiFetch(`/repositories/${repositoryId}/updates/${runId}`);

    if (!res.ok) {
      throw new Error(`Failed to load update run ${runId}`);
    }

    const data = await res.json();
    return {
      id: data.id,
      repositoryId: data.repository_id,
      baseVersionId: data.base_version_id,
      targetVersionId: data.target_version_id,
      baseCommitSha: data.base_commit_sha,
      targetCommitSha: data.target_commit_sha,
      status: data.status,
      stats: {
        filesChanged: data.stats?.files_changed ?? data.total_files_changed ?? 0,
        additions: data.stats?.additions ?? data.total_additions ?? 0,
        deletions: data.stats?.deletions ?? data.total_deletions ?? 0,
        symbolsChanged: data.stats?.symbols_changed ?? data.total_symbols_changed ?? 0,
        endpointsAffected: data.stats?.endpoints_affected ?? 0,
      },
      impactMetrics: {
        directlyChanged: data.impact_metrics?.directly_changed ?? 0,
        directlyAffected: data.impact_metrics?.directly_affected ?? 0,
        indirectlyAffected: data.impact_metrics?.indirectly_affected ?? 0,
        potentiallyAffected: data.impact_metrics?.potentially_affected ?? 0,
        unknown: data.impact_metrics?.unknown ?? 0,
      },
      impactSummary: data.impact_summary || {},
      aiSummaryMarkdown: data.ai_summary_markdown,
      aiSummaryStatus: data.ai_summary_status,
      analyzedAt: data.analyzed_at,
      createdAt: data.created_at,
      fileChanges: (data.file_changes || []).map((f: any) => ({
        path: f.path,
        oldPath: f.old_path,
        changeType: f.change_type,
        fileCategory: f.file_category,
        additions: f.additions,
        deletions: f.deletions,
        diffPatch: f.diff_patch,
        summary: f.summary || `${f.change_type} ${f.path}`,
      })),
      symbolChanges: (data.symbol_changes || []).map((s: any) => ({
        id: s.id,
        symbolName: s.symbol_name,
        symbolType: s.symbol_type,
        scope: s.scope,
        changeType: s.change_type,
        oldSignature: s.old_signature,
        newSignature: s.new_signature,
        evidence: s.evidence || {},
      })),
      impactRecords: (data.impact_records || []).map((r: any) => ({
        id: r.id,
        affectedType: r.affected_type,
        affectedIdentifier: r.affected_identifier,
        affectedPath: r.affected_path,
        impactLevel: r.impact_level,
        evidenceReason: r.evidence_reason,
        depth: r.depth,
      })),
    };
  }

  async getCommitChanges(repositoryId: string, commitSha: string) {
    const res = await apiFetch(
      `/repositories/${repositoryId}/updates/commits/${encodeURIComponent(commitSha)}`
    );
    if (!res.ok) {
      const errJson = await res.json().catch(() => null);
      throw new Error(
        errJson?.detail ||
          errJson?.error?.message ||
          `Failed to load commit changes: ${res.statusText}`
      );
    }
    const data = await res.json();
    return {
      sha: data.sha || commitSha,
      shortSha: data.short_sha || commitSha.slice(0, 7),
      message: data.message || '',
      authorName: data.author_name,
      totalAdditions: data.total_additions ?? 0,
      totalDeletions: data.total_deletions ?? 0,
      totalFiles: data.total_files ?? 0,
      fileChanges: (data.file_changes || []).map((f: any) => ({
        path: f.path,
        oldPath: f.old_path,
        changeType: f.change_type,
        fileCategory: f.file_category,
        additions: f.additions ?? 0,
        deletions: f.deletions ?? 0,
        diffPatch: f.diff_patch,
        summary: f.summary,
      })),
    };
  }

  async deleteUpdateRun(repositoryId: string, runId: string): Promise<void> {
    const res = await apiFetch(`/repositories/${repositoryId}/updates/${runId}`, {
      method: 'DELETE',
    });
    if (!res.ok) {
      const errJson = await res.json().catch(() => null);
      throw new Error(
        errJson?.detail ||
          errJson?.error?.message ||
          `Failed to delete update run: ${res.statusText}`
      );
    }
  }

  async generateExplanation(repositoryId: string, runId: string, focus?: string): Promise<string> {
    const res = await apiFetch(`/repositories/${repositoryId}/updates/${runId}/explain`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({ focus }),
    });

    if (!res.ok) {
      const errJson = await res.json().catch(() => null);
      throw new Error(
        errJson?.detail ||
          errJson?.error?.message ||
          'Failed to generate AI change explanation'
      );
    }

    const data = await res.json();
    return data.ai_summary_markdown;
  }
}

export const apiUpdatesService = new ApiUpdatesService();
