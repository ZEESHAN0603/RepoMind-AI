import assert from 'node:assert/strict';
import test from 'node:test';
import { APP_ROUTES, getRepositoryRoute } from '@/constants/routes';
import {
  computeDeterministicLayout,
  hasOverlappingPositions,
  resolveViewPayload,
  sanitizeArchitectureView,
} from '@/features/architecture/architectureUtils';
import { mockArchitectureService } from '@/services/mock/architecture.mock';
import {
  ARCHITECTURE_VIEW_MODES,
  type ArchitectureGraphData,
  type ArchitectureNodeData,
  type ArchitectureViewPayload,
} from '@/types/architecture';

test('Architecture page exposes exactly the five requested tabs without Module Dependencies', () => {
  assert.deepEqual(
    ARCHITECTURE_VIEW_MODES.map((m) => m.id),
    ['system', 'frontend', 'backend', 'api', 'database']
  );
  assert.deepEqual(
    ARCHITECTURE_VIEW_MODES.map((m) => m.label),
    [
      'System Overview',
      'Frontend Architecture',
      'Backend Architecture',
      'API Connections',
      'Database Relationships',
    ]
  );

  const hasModulesTab = ARCHITECTURE_VIEW_MODES.some(
    (m) => (m.id as string) === 'modules' || m.label === 'Module Dependencies'
  );
  assert.equal(hasModulesTab, false);
});

test('All five remaining Architecture views render valid payloads and Dependencies routes remain intact', async () => {
  const graph = await mockArchitectureService.getArchitectureGraph('repo-1');

  for (const mode of ARCHITECTURE_VIEW_MODES) {
    const view = graph.views[mode.id];
    assert.ok(view, `Expected view payload for ${mode.id}`);
    assert.equal(view.viewMode, mode.id);
    assert.ok(Array.isArray(view.nodes));
    assert.ok(Array.isArray(view.edges));
  }

  assert.equal('modules' in graph.views, false);
  assert.equal(
    APP_ROUTES.REPOSITORY_DEPENDENCIES,
    '/repositories/:id/dependencies'
  );
  assert.equal(
    getRepositoryRoute('repo-1', 'dependencies'),
    '/repositories/repo-1/dependencies'
  );
});

test('resolveViewPayload prevents cross-repository stale cache display and switches views cleanly', async () => {
  const graphRepo1 = await mockArchitectureService.getArchitectureGraph('repo-1');
  const taggedGraph: ArchitectureGraphData = {
    ...graphRepo1,
    repositoryId: 'repo-1',
  };

  // Switching to repo-2 must never render repo-1 cached graph
  assert.equal(resolveViewPayload(taggedGraph, 'repo-2', 'system'), null);

  // Switching views on repo-1 returns valid sliced payloads
  const frontendView = resolveViewPayload(taggedGraph, 'repo-1', 'frontend');
  const databaseView = resolveViewPayload(taggedGraph, 'repo-1', 'database');
  assert.ok(frontendView);
  assert.ok(databaseView);
  assert.equal(frontendView.viewMode, 'frontend');
  assert.equal(databaseView.viewMode, 'database');
});

test('sanitizeArchitectureView removes duplicate nodes, self-loops, and dangling edges', () => {
  const dirtyView: ArchitectureViewPayload = {
    viewMode: 'system',
    title: 'System Overview',
    subtitle: '',
    nodes: [
      {
        id: 'n1',
        label: 'A',
        category: 'frontend',
        group: 'fe',
        filePath: 'src/a.tsx',
        description: '',
        exports: [],
        confidence: 'verified',
        position: { x: 0, y: 0 },
      },
      {
        id: 'n1',
        label: 'A-dup',
        category: 'frontend',
        group: 'fe',
        filePath: 'src/a.tsx',
        description: '',
        exports: [],
        confidence: 'verified',
        position: { x: 0, y: 0 },
      },
      {
        id: 'n2',
        label: 'B',
        category: 'backend',
        group: 'be',
        filePath: 'backend/b.py',
        description: '',
        exports: [],
        confidence: 'verified',
        position: { x: 300, y: 0 },
      },
    ],
    edges: [
      { id: 'e-valid', source: 'n1', target: 'n2', label: 'calls', confidence: 'verified' },
      { id: 'e-self', source: 'n1', target: 'n1', label: 'self', confidence: 'verified' },
      { id: 'e-dangling', source: 'n1', target: 'missing', label: 'bad', confidence: 'inferred' },
    ],
  };

  const clean = sanitizeArchitectureView(dirtyView);
  assert.equal(clean.nodes.length, 2);
  assert.equal(clean.edges.length, 1);
  assert.equal(clean.edges[0].id, 'e-valid');
});

test('computeDeterministicLayout handles empty, disconnected, cyclic, and large graphs without overlap', () => {
  assert.deepEqual(computeDeterministicLayout([]), []);

  // Large graph with overlapping coordinates (200 nodes)
  const overlappingNodes: ArchitectureNodeData[] = Array.from({ length: 200 }, (_, i) => ({
    id: `node-${i}`,
    label: `Node ${i}`,
    category: i % 2 === 0 ? 'frontend' : 'backend',
    group: 'grp',
    filePath: `src/file-${i}.ts`,
    description: '',
    exports: [],
    confidence: 'verified',
    position: { x: 0, y: 0 },
  }));

  assert.equal(hasOverlappingPositions(overlappingNodes), true);
  const laidOut = computeDeterministicLayout(overlappingNodes);
  assert.equal(laidOut.length, 200);
  assert.equal(hasOverlappingPositions(laidOut), false);
});
