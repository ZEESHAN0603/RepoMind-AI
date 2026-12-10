import type { CommitUpdateRecord, RepositoryUpdatesData } from '@/types';

const GIT_SHA_REGEX = /^[0-9a-f]{7,40}$/i;

export type SyncStatusKind =
  | 'synchronized'
  | 'update_available'
  | 'stale'
  | 'remote_unavailable'
  | 'unlinked';

export interface CommitDisplayInfo {
  shortLabel: string;
  fullSha: string | null;
  isGitSha: boolean;
  tooltip: string;
}

export interface SyncStatusInfo {
  kind: SyncStatusKind;
  label: string;
  detail: string | null;
}

export function isValidGitSha(value: string | null | undefined): boolean {
  if (!value) return false;
  return GIT_SHA_REGEX.test(value.trim());
}

export function formatShortSha(value: string | null | undefined): string | null {
  if (!isValidGitSha(value)) return null;
  return value!.trim().slice(0, 7);
}

export function isZipRepository(sourceType: string | null | undefined): boolean {
  if (!sourceType) return false;
  return sourceType.toLowerCase().includes('zip');
}

export function isUnlinkedRepository(
  sourceType: string | null | undefined
): boolean {
  if (!sourceType) return false;
  const normalized = sourceType.toLowerCase();
  return (
    normalized.includes('zip') ||
    normalized === 'local' ||
    normalized === 'manual'
  );
}

export function getAnalyzedCommitDisplay(
  data: Pick<
    RepositoryUpdatesData,
    'currentAnalyzedSha' | 'sourceType' | 'commits'
  >
): CommitDisplayInfo {
  const fullSha = isValidGitSha(data.currentAnalyzedSha)
    ? data.currentAnalyzedSha!.trim()
    : null;

  if (fullSha) {
    return {
      shortLabel: fullSha.slice(0, 7),
      fullSha,
      isGitSha: true,
      tooltip: `Full commit SHA: ${fullSha}`,
    };
  }

  if (isZipRepository(data.sourceType)) {
    const hasRuns = data.commits.length > 0;
    return {
      shortLabel: hasRuns ? 'ZIP Snapshot' : 'Not Analyzed',
      fullSha: null,
      isGitSha: false,
      tooltip: 'Uploaded ZIP archive (no Git commit SHA)',
    };
  }

  return {
    shortLabel: 'Not Analyzed',
    fullSha: null,
    isGitSha: false,
    tooltip: 'No analyzed commit SHA recorded yet',
  };
}

export function getRemoteCommitDisplay(
  data: Pick<
    RepositoryUpdatesData,
    'latestRemoteSha' | 'remoteCheckFailed' | 'remoteCheckError' | 'sourceType'
  >
): CommitDisplayInfo {
  if (data.remoteCheckFailed) {
    return {
      shortLabel: 'Unavailable',
      fullSha: null,
      isGitSha: false,
      tooltip:
        data.remoteCheckError ||
        'Unable to verify latest remote commit from GitHub',
    };
  }

  if (isUnlinkedRepository(data.sourceType)) {
    return {
      shortLabel: 'No Remote',
      fullSha: null,
      isGitSha: false,
      tooltip: 'ZIP or local repository without a linked Git remote',
    };
  }

  const fullSha = isValidGitSha(data.latestRemoteSha)
    ? data.latestRemoteSha!.trim()
    : null;

  if (fullSha) {
    return {
      shortLabel: fullSha.slice(0, 7),
      fullSha,
      isGitSha: true,
      tooltip: `Full remote SHA: ${fullSha}`,
    };
  }

  return {
    shortLabel: 'Unavailable',
    fullSha: null,
    isGitSha: false,
    tooltip: 'Latest remote commit reference is unavailable',
  };
}

export function getTimelineCommitDisplay(
  commit: Pick<
    CommitUpdateRecord,
    'sha' | 'shortSha' | 'isGitHubCommit' | 'htmlUrl' | 'runId'
  >
): CommitDisplayInfo {
  const fullSha = isValidGitSha(commit.sha) ? commit.sha.trim() : null;
  const looksLikeGitCommit = Boolean(
    fullSha && (commit.isGitHubCommit || commit.htmlUrl || fullSha.length === 40)
  );

  if (fullSha && (looksLikeGitCommit || !commit.runId)) {
    return {
      shortLabel: fullSha.slice(0, 7),
      fullSha,
      isGitSha: true,
      tooltip: `Full commit SHA: ${fullSha}`,
    };
  }

  const fallbackId = (commit.runId || commit.shortSha || commit.sha || 'run')
    .trim()
    .slice(0, 7);

  return {
    shortLabel: `Run ${fallbackId}`,
    fullSha: null,
    isGitSha: false,
    tooltip: `Analysis run ID: ${commit.runId || commit.sha}`,
  };
}

export function getSyncStatusInfo(
  data: Pick<
    RepositoryUpdatesData,
    | 'currentAnalyzedSha'
    | 'latestRemoteSha'
    | 'hasPendingUpdates'
    | 'remoteCheckFailed'
    | 'remoteCheckError'
    | 'sourceType'
  >
): SyncStatusInfo {
  if (data.remoteCheckFailed) {
    return {
      kind: 'remote_unavailable',
      label: 'Remote Check Unavailable',
      detail: data.remoteCheckError ?? null,
    };
  }

  if (isUnlinkedRepository(data.sourceType)) {
    return {
      kind: 'unlinked',
      label: isZipRepository(data.sourceType)
        ? 'ZIP Snapshot · No Remote'
        : 'Unlinked · Non-GitHub',
      detail: 'Remote Git synchronization is not applicable for this source.',
    };
  }

  const remoteSha = isValidGitSha(data.latestRemoteSha)
    ? data.latestRemoteSha!.trim().toLowerCase()
    : null;

  if (!remoteSha) {
    return {
      kind: 'remote_unavailable',
      label: 'Remote State Unavailable',
      detail: 'Latest remote commit reference could not be determined.',
    };
  }

  const analyzedSha = isValidGitSha(data.currentAnalyzedSha)
    ? data.currentAnalyzedSha!.trim().toLowerCase()
    : null;

  if (!analyzedSha) {
    return {
      kind: 'stale',
      label: 'Stale · Analysis Needed',
      detail: 'Repository has not been analyzed against the latest remote commit.',
    };
  }

  if (data.hasPendingUpdates || analyzedSha !== remoteSha) {
    return {
      kind: 'update_available',
      label: 'Update Available · Analysis Ready',
      detail: null,
    };
  }

  return {
    kind: 'synchronized',
    label: 'Synchronized',
    detail: null,
  };
}
