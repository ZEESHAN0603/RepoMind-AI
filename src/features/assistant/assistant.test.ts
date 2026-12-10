import assert from 'node:assert/strict';
import test from 'node:test';
import {
  clampPosition,
  getResponsivePanelSize,
  normalizeAssistantError,
  resolveConversationsForRepo,
} from '@/features/assistant/assistantUtils';
import type { AssistantConversation } from '@/types/assistant';

const makeConv = (id: string, repoId: string): AssistantConversation => ({
  id,
  repositoryId: repoId,
  title: `Conv ${id}`,
  updatedAt: '2026-12-10T00:00:00Z',
  messages: [],
});

test('getResponsivePanelSize and clampPosition keep floating assistant accessible on small screens', () => {
  const smallSize = getResponsivePanelSize(true, 320, 568);
  assert.equal(smallSize.width, 296);
  assert.equal(smallSize.height, 544);

  const clamped = clampPosition(500, 900, smallSize.width, smallSize.height, 320, 568);
  assert.equal(clamped.x, 12);
  assert.equal(clamped.y, 12);

  const desktopSize = getResponsivePanelSize(false, 1440, 900);
  assert.equal(desktopSize.width, 420);
  assert.equal(desktopSize.height, 540);
});

test('resolveConversationsForRepo isolates conversations across repository switches', () => {
  const convs = [makeConv('c1', 'repo-1'), makeConv('c2', 'repo-2')];
  const r1 = resolveConversationsForRepo(convs, 'repo-1');
  assert.equal(r1.length, 1);
  assert.equal(r1[0].id, 'c1');
  assert.equal(resolveConversationsForRepo(undefined, 'repo-1').length, 0);
});

test('normalizeAssistantError formats provider errors for retry UI', () => {
  assert.equal(normalizeAssistantError(new Error('Rate limited (429)')), 'Rate limited (429)');
  assert.equal(
    normalizeAssistantError(new Error('   ')),
    'Failed to generate assistant response. Please try again.'
  );
  assert.equal(
    normalizeAssistantError('unknown'),
    'Failed to generate assistant response. Please try again.'
  );
});
