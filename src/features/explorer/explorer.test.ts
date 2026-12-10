import assert from 'node:assert/strict';
import test from 'node:test';
import {
  findDefaultFile,
  findNodeByPath,
  getAncestorFolderList,
  getAncestorFolders,
  mergeTreeChildren,
  validateLineNumber,
} from './explorerUtils';
import { ApiExplorerService } from '@/services/api/explorer.api';
import { useExplorerStore } from '@/stores/explorer.store';
import type { RepositoryFileNode } from '@/types';

test('nested paths and similarly named files resolve without prefix collisions', () => {
  const rootTree: RepositoryFileNode[] = [
    {
      id: 'dir:src',
      name: 'src',
      path: 'src',
      type: 'folder',
      hasChildren: true,
    },
    {
      id: 'file:readme',
      name: 'README.md',
      path: 'README.md',
      type: 'file',
    },
  ];

  const srcChildren: RepositoryFileNode[] = [
    {
      id: 'dir:src/utils',
      name: 'utils',
      path: 'src/utils',
      type: 'folder',
      hasChildren: true,
    },
    {
      id: 'dir:src/utils-extra',
      name: 'utils-extra',
      path: 'src/utils-extra',
      type: 'folder',
      hasChildren: true,
    },
    {
      id: 'file:src/utils.ts',
      name: 'utils.ts',
      path: 'src/utils.ts',
      type: 'file',
    },
  ];

  const utilsChildren: RepositoryFileNode[] = [
    {
      id: 'file:src/utils/index.ts',
      name: 'index.ts',
      path: 'src/utils/index.ts',
      type: 'file',
    },
  ];

  const afterSrc = mergeTreeChildren(rootTree, 'src', srcChildren);
  const afterUtils = mergeTreeChildren(afterSrc, 'src/utils', utilsChildren);

  assert.equal(findNodeByPath(afterUtils, 'src/utils/index.ts')?.name, 'index.ts');
  assert.equal(findNodeByPath(afterUtils, 'src/utils.ts')?.name, 'utils.ts');
  assert.equal(findNodeByPath(afterUtils, 'src/utils-extra')?.children, undefined);

  assert.deepEqual(getAncestorFolderList('src/utils/index.ts'), [
    'src',
    'src/utils',
  ]);
  assert.deepEqual(getAncestorFolders('src/utils/index.ts'), {
    src: true,
    'src/utils': true,
  });
  assert.equal(findDefaultFile(afterUtils), 'README.md');
});

test('explorer store preserves file selection per repository and isolates across repos', () => {
  useExplorerStore.getState().setRepoState('repo-1', {
    activeFile: 'src/main.py',
    openTabs: ['README.md', 'src/main.py'],
    expandedFolders: { src: true },
  });
  useExplorerStore.getState().setRepoState('repo-2', {
    activeFile: 'app/server.ts',
    openTabs: ['app/server.ts'],
    expandedFolders: { app: true },
  });

  assert.equal(useExplorerStore.getState().getRepoState('repo-1').activeFile, 'src/main.py');
  assert.equal(useExplorerStore.getState().getRepoState('repo-2').activeFile, 'app/server.ts');
  assert.deepEqual(useExplorerStore.getState().getRepoState('repo-3').openTabs, []);
});

test('line navigation validates and clamps out-of-range lines safely', () => {
  assert.deepEqual(validateLineNumber('42', 100), {
    line: 42,
    wasClamped: false,
    isInvalid: false,
  });
  assert.deepEqual(validateLineNumber('250', 100), {
    line: 100,
    wasClamped: true,
    isInvalid: false,
  });
  assert.deepEqual(validateLineNumber('0', 100), {
    line: null,
    wasClamped: false,
    isInvalid: true,
  });
  assert.deepEqual(validateLineNumber('-5', 100), {
    line: null,
    wasClamped: false,
    isInvalid: true,
  });
  assert.deepEqual(validateLineNumber('abc', 100), {
    line: null,
    wasClamped: false,
    isInvalid: true,
  });
  assert.deepEqual(validateLineNumber(null, 100), {
    line: null,
    wasClamped: false,
    isInvalid: false,
  });
});

test('ApiExplorerService handles historical snapshot isolation, large/missing files, and abort signals', async () => {
  const originalFetch = globalThis.fetch;
  const calls: Array<{ url: string; signal?: AbortSignal | null }> = [];

  try {
    // 1. Historical snapshot uses /snapshots/{id}/files/content and never falls back to latest on 404
    globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      calls.push({ url, signal: init?.signal });
      if (url.includes('/snapshots/snap-1/files/content') && url.includes('missing.py')) {
        return new Response(JSON.stringify({ detail: 'File not found in snapshot' }), {
          status: 404,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.includes('/snapshots/snap-1/files/content')) {
        return new Response(
          JSON.stringify({
            path: 'app.py',
            content: 'print("v1")\n',
            is_binary: false,
            is_truncated: false,
            size_bytes: 12,
            line_count: 1,
            snapshot_id: 'snap-1',
            commit_sha: 'abc1234',
            snapshot_context: 'historical_preview',
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } }
        );
      }
      if (url.includes('/files/content') && url.includes('huge.log')) {
        return new Response(
          JSON.stringify({
            path: 'huge.log',
            content: 'truncated...',
            is_binary: false,
            is_truncated: true,
            source_available: true,
            size_bytes: 900000,
            line_count: 5000,
            symbols: [],
            imports: [],
            related_files: [],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } }
        );
      }
      return new Response(JSON.stringify({ detail: 'Unexpected call' }), { status: 500 });
    }) as typeof fetch;

    const service = new ApiExplorerService();

    const histOk = await service.getFileIntelligence('repo-1', 'app.py', {
      snapshotId: 'snap-1',
    });
    assert.equal(histOk.content, 'print("v1")\n');
    assert.equal(histOk.snapshotContext, 'historical_preview');
    assert.equal(histOk.snapshotId, 'snap-1');

    await assert.rejects(
      () => service.getFileIntelligence('repo-1', 'missing.py', { snapshotId: 'snap-1' }),
      /File not found in snapshot/
    );
    // Ensure it never fell back to /repositories/repo-1/files/content
    assert.equal(
      calls.some((c) => c.url === '/api/v1/repositories/repo-1/files/content?path=missing.py'),
      false
    );

    const largeRes = await service.getFileIntelligence('repo-1', 'huge.log');
    assert.equal(largeRes.isTruncated, true);
    assert.equal(largeRes.lineCount, 5000);

    // 2. Rapid selection cancellation forwards AbortSignal
    const controller = new AbortController();
    controller.abort();
    globalThis.fetch = (async (_input: RequestInfo | URL, init?: RequestInit) => {
      assert.equal(init?.signal?.aborted, true);
      throw new DOMException('Aborted', 'AbortError');
    }) as typeof fetch;

    await assert.rejects(
      () =>
        service.getFileIntelligence('repo-1', 'rapid.py', {
          signal: controller.signal,
        }),
      (err: Error) => err.name === 'AbortError'
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});
