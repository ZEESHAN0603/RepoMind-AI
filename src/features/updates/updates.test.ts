import assert from 'node:assert/strict';
import test from 'node:test';
import {
  formatShortSha,
  getAnalyzedCommitDisplay,
  getRemoteCommitDisplay,
  getSyncStatusInfo,
  getTimelineCommitDisplay,
  isValidGitSha,
} from './updatesUtils';

const FULL_SHA_A = 'a1b2c3d4e5f60718293a4b5c6d7e8f9012345678';
const FULL_SHA_B = 'f9e8d7c6b5a4938271605f4e3d2c1b0a98765432';
const SYNTHETIC_RUN_ID = '3f8a1b2c-4d5e-6f7a-8b9c-0d1e2f3a4b5c';

test('full 40-char Git SHA is shortened to 7 chars while preserving full SHA for copy/tooltip', () => {
  assert.equal(isValidGitSha(FULL_SHA_A), true);
  assert.equal(formatShortSha(FULL_SHA_A), 'a1b2c3d');

  const analyzed = getAnalyzedCommitDisplay({
    currentAnalyzedSha: FULL_SHA_A,
    sourceType: 'github_public',
    commits: [],
  });
  assert.equal(analyzed.shortLabel, 'a1b2c3d');
  assert.equal(analyzed.fullSha, FULL_SHA_A);
  assert.equal(analyzed.isGitSha, true);

  const remote = getRemoteCommitDisplay({
    latestRemoteSha: FULL_SHA_B,
    remoteCheckFailed: false,
    remoteCheckError: null,
    sourceType: 'github_public',
  });
  assert.equal(remote.shortLabel, 'f9e8d7c');
  assert.equal(remote.fullSha, FULL_SHA_B);
  assert.equal(remote.isGitSha, true);
});

test('missing and synthetic run IDs are not presented as Git SHAs', () => {
  assert.equal(isValidGitSha(null), false);
  assert.equal(isValidGitSha('main'), false);
  assert.equal(isValidGitSha('latest'), false);
  assert.equal(isValidGitSha(SYNTHETIC_RUN_ID), false);

  const timelineSynthetic = getTimelineCommitDisplay({
    sha: SYNTHETIC_RUN_ID,
    shortSha: '3f8a1b2',
    isGitHubCommit: false,
    htmlUrl: null,
    runId: SYNTHETIC_RUN_ID,
  });
  assert.equal(timelineSynthetic.isGitSha, false);
  assert.equal(timelineSynthetic.fullSha, null);
  assert.equal(timelineSynthetic.shortLabel, 'Run 3f8a1b2');

  const timelineReal = getTimelineCommitDisplay({
    sha: FULL_SHA_A,
    shortSha: 'a1b2c3d',
    isGitHubCommit: true,
    htmlUrl: 'https://github.com/org/repo/commit/' + FULL_SHA_A,
    runId: SYNTHETIC_RUN_ID,
  });
  assert.equal(timelineReal.isGitSha, true);
  assert.equal(timelineReal.fullSha, FULL_SHA_A);
  assert.equal(timelineReal.shortLabel, 'a1b2c3d');
});

test('ZIP repositories display appropriate non-GitHub state and never Synchronized', () => {
  const analyzedZip = getAnalyzedCommitDisplay({
    currentAnalyzedSha: null,
    sourceType: 'zip_upload',
    commits: [
      {
        runId: SYNTHETIC_RUN_ID,
        sha: SYNTHETIC_RUN_ID,
        shortSha: '3f8a1b2',
        message: 'Initial ZIP upload',
        author: 'RepoMind Analysis',
        timestamp: new Date().toISOString(),
        analysisStatus: 'completed',
        impactSummary: '0 changes',
        changedFiles: [],
      },
    ],
  });
  assert.equal(analyzedZip.shortLabel, 'ZIP Snapshot');
  assert.equal(analyzedZip.isGitSha, false);

  const remoteZip = getRemoteCommitDisplay({
    latestRemoteSha: null,
    remoteCheckFailed: false,
    sourceType: 'zip_upload',
  });
  assert.equal(remoteZip.shortLabel, 'No Remote');

  const syncZip = getSyncStatusInfo({
    currentAnalyzedSha: null,
    latestRemoteSha: null,
    hasPendingUpdates: false,
    remoteCheckFailed: false,
    sourceType: 'zip_upload',
  });
  assert.equal(syncZip.kind, 'unlinked');
  assert.notEqual(syncZip.label, 'Synchronized');
});

test('remote-check failure or missing remote SHA never displays Synchronized', () => {
  const failedStatus = getSyncStatusInfo({
    currentAnalyzedSha: FULL_SHA_A,
    latestRemoteSha: FULL_SHA_A,
    hasPendingUpdates: false,
    remoteCheckFailed: true,
    remoteCheckError: 'GitHub rate limit exceeded',
    sourceType: 'github_public',
  });
  assert.equal(failedStatus.kind, 'remote_unavailable');
  assert.notEqual(failedStatus.label, 'Synchronized');

  const missingRemoteStatus = getSyncStatusInfo({
    currentAnalyzedSha: FULL_SHA_A,
    latestRemoteSha: null,
    hasPendingUpdates: false,
    remoteCheckFailed: false,
    sourceType: 'github_public',
  });
  assert.equal(missingRemoteStatus.kind, 'remote_unavailable');
  assert.notEqual(missingRemoteStatus.label, 'Synchronized');
});

test('update_available, stale, and synchronized states are distinct', () => {
  const stale = getSyncStatusInfo({
    currentAnalyzedSha: null,
    latestRemoteSha: FULL_SHA_B,
    hasPendingUpdates: false,
    remoteCheckFailed: false,
    sourceType: 'github_public',
  });
  assert.equal(stale.kind, 'stale');

  const behind = getSyncStatusInfo({
    currentAnalyzedSha: FULL_SHA_A,
    latestRemoteSha: FULL_SHA_B,
    hasPendingUpdates: true,
    remoteCheckFailed: false,
    sourceType: 'github_public',
  });
  assert.equal(behind.kind, 'update_available');

  const synced = getSyncStatusInfo({
    currentAnalyzedSha: FULL_SHA_A,
    latestRemoteSha: FULL_SHA_A,
    hasPendingUpdates: false,
    remoteCheckFailed: false,
    sourceType: 'github_public',
  });
  assert.equal(synced.kind, 'synchronized');
  assert.equal(synced.label, 'Synchronized');
});
