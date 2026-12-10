import assert from 'node:assert/strict';
import test from 'node:test';
import {
  getDocumentationEmptyState,
  isDocumentStale,
  resolveDocumentsForRepo,
} from '@/features/documentation/documentationUtils';
import type { DocumentationDocument } from '@/types/documentation';

const makeDoc = (
  repoId: string,
  type: string,
  status: DocumentationDocument['status'] = 'draft'
): DocumentationDocument => ({
  id: `${repoId}-${type}`,
  repositoryId: repoId,
  type,
  title: `${type} title`,
  description: `${type} desc`,
  content: `# ${type}`,
  status,
  confidence: 'verified',
  versionNumber: 1,
  lastUpdated: '2026-12-10T00:00:00Z',
});

test('resolveDocumentsForRepo isolates documentation state across repository switches', () => {
  const repo1Docs = [makeDoc('repo-1', 'readme'), makeDoc('repo-1', 'api')];
  assert.equal(resolveDocumentsForRepo(repo1Docs, 'repo-1').length, 2);
  assert.equal(resolveDocumentsForRepo(repo1Docs, 'repo-2').length, 0);
  assert.equal(resolveDocumentsForRepo(undefined, 'repo-1').length, 0);
});

test('isDocumentStale detects stale/outdated status accurately', () => {
  assert.equal(isDocumentStale(makeDoc('repo-1', 'readme', 'stale')), true);
  assert.equal(isDocumentStale(makeDoc('repo-1', 'readme', 'approved')), false);
  assert.equal(isDocumentStale(makeDoc('repo-1', 'readme', 'draft')), false);
  assert.equal(isDocumentStale(null), false);
});

test('getDocumentationEmptyState handles empty repo, missing section, and generating states', () => {
  const emptyRepo = getDocumentationEmptyState([], 'readme', 'README Overview', false);
  assert.equal(emptyRepo.isRepoEmpty, true);
  assert.equal(emptyRepo.actionLabel, 'Generate All Documentation');

  const missingSection = getDocumentationEmptyState(
    [makeDoc('repo-1', 'readme')],
    'api',
    'API Reference',
    false
  );
  assert.equal(missingSection.isRepoEmpty, false);
  assert.equal(missingSection.actionLabel, 'Generate Section');

  const generating = getDocumentationEmptyState([], 'readme', 'README Overview', true);
  assert.equal(generating.actionLabel, 'Generating...');
});
