import assert from 'node:assert/strict';
import test from 'node:test';
import { APP_ROUTES, getRepositoryRoute } from '@/constants/routes';
import {
  computeDependencySummary,
  filterDependencyRelationships,
  getDirectAndIndirectNeighbors,
  resolveDependencyData,
} from '@/features/dependencies/dependencyUtils';
import { ARCHITECTURE_VIEW_MODES } from '@/types/architecture';
import type { DependencyAnalysisData } from '@/types/dependency';

const sampleData: DependencyAnalysisData = {
  repositoryId: 'repo-1',
  lastAnalyzed: '2026-12-10T00:00:00Z',
  totalModules: 4,
  totalImports: 3,
  internalCount: 1,
  externalCount: 1,
  circularCount: 1,
  unresolvedCount: 1,
  nodes: [
    {
      id: 'src/a.ts',
      label: 'a.ts',
      filePath: 'src/a.ts',
      nodeType: 'file',
      category: 'internal',
      language: 'TypeScript',
      exportsCount: 1,
      position: { x: 50, y: 50 },
    },
    {
      id: 'src/b.ts',
      label: 'b.ts',
      filePath: 'src/b.ts',
      nodeType: 'file',
      category: 'internal',
      language: 'TypeScript',
      exportsCount: 1,
      position: { x: 330, y: 50 },
    },
    {
      id: 'pkg:react',
      label: 'react',
      filePath: 'pkg:react',
      nodeType: 'package',
      category: 'external',
      language: 'TypeScript',
      exportsCount: 0,
      position: { x: 50, y: 190 },
    },
    {
      id: 'unresolved:./missing',
      label: './missing',
      filePath: 'unresolved:./missing',
      nodeType: 'module',
      category: 'unresolved',
      language: 'TypeScript',
      exportsCount: 0,
      position: { x: 330, y: 190 },
    },
  ],
  relationships: [
    {
      id: 'rel:a->b',
      sourceModule: 'src/a.ts',
      sourcePath: 'src/a.ts',
      targetModule: 'src/b.ts',
      targetPath: 'src/b.ts',
      category: 'circular',
      language: 'TypeScript',
      importSpecifiers: ['helper'],
      confidence: 'verified',
    },
    {
      id: 'rel:a->react',
      sourceModule: 'src/a.ts',
      sourcePath: 'src/a.ts',
      targetModule: 'pkg:react',
      targetPath: 'pkg:react',
      category: 'external',
      language: 'TypeScript',
      importSpecifiers: ['useState'],
      confidence: 'verified',
    },
    {
      id: 'rel:b->missing',
      sourceModule: 'src/b.ts',
      sourcePath: 'src/b.ts',
      targetModule: 'unresolved:./missing',
      targetPath: 'unresolved:./missing',
      category: 'unresolved',
      language: 'TypeScript',
      importSpecifiers: ['MissingThing'],
      confidence: 'verified',
    },
  ],
  cycles: [
    {
      id: 'cycle_1',
      severity: 'low',
      cyclePath: ['src/a.ts', 'src/b.ts', 'src/a.ts'],
      filePaths: ['src/a.ts', 'src/b.ts', 'src/a.ts'],
      affectedCount: 2,
      description: 'a <-> b',
      impact: 'Tight coupling',
      recommendation: 'Extract shared interface',
      confidence: 'verified',
    },
  ],
};

test('resolveDependencyData prevents cross-repository stale cache and deduplicates graph', () => {
  assert.equal(resolveDependencyData(sampleData, 'repo-2'), null);

  const duped: DependencyAnalysisData = {
    ...sampleData,
    nodes: [...sampleData.nodes, sampleData.nodes[0]],
    relationships: [
      ...sampleData.relationships,
      sampleData.relationships[0],
      {
        id: 'rel:self',
        sourceModule: 'src/a.ts',
        sourcePath: 'src/a.ts',
        targetModule: 'src/a.ts',
        targetPath: 'src/a.ts',
        category: 'internal',
        language: 'TypeScript',
        importSpecifiers: [],
        confidence: 'verified',
      },
    ],
  };

  const resolved = resolveDependencyData(duped, 'repo-1');
  assert.ok(resolved);
  assert.equal(resolved.nodes.length, 4);
  assert.equal(resolved.relationships.length, 3);
});

test('filterDependencyRelationships filters by category including unresolved, folder, and search', () => {
  const unresolvedOnly = filterDependencyRelationships(sampleData.relationships, {
    categoryFilter: 'unresolved',
    languageFilter: 'all',
    folderFilter: 'all',
    search: '',
  });
  assert.equal(unresolvedOnly.length, 1);
  assert.equal(unresolvedOnly[0].id, 'rel:b->missing');

  const searchReact = filterDependencyRelationships(sampleData.relationships, {
    categoryFilter: 'all',
    languageFilter: 'all',
    folderFilter: 'src',
    search: 'useState',
  });
  assert.equal(searchReact.length, 1);
  assert.equal(searchReact[0].targetModule, 'pkg:react');
});

test('computeDependencySummary and getDirectAndIndirectNeighbors handle empty and cyclic graphs', () => {
  const emptySummary = computeDependencySummary(null);
  assert.equal(emptySummary.totalModules, 0);
  assert.equal(emptySummary.unresolvedCount, 0);

  const summary = computeDependencySummary(sampleData);
  assert.equal(summary.unresolvedCount, 1);
  assert.equal(summary.circularCount, 1);

  const neighbors = getDirectAndIndirectNeighbors(sampleData.relationships, 'src/a.ts');
  assert.equal(neighbors.outgoing.length, 2);
  assert.deepEqual(neighbors.indirect, ['unresolved:./missing']);
});

test('Dependencies page route remains intact and Architecture tabs remain 5 without Module Dependencies', () => {
  assert.equal(APP_ROUTES.REPOSITORY_DEPENDENCIES, '/repositories/:id/dependencies');
  assert.equal(getRepositoryRoute('repo-1', 'dependencies'), '/repositories/repo-1/dependencies');
  assert.equal(ARCHITECTURE_VIEW_MODES.length, 5);
  assert.equal(
    ARCHITECTURE_VIEW_MODES.some((m) => (m.id as string) === 'modules'),
    false
  );
});
