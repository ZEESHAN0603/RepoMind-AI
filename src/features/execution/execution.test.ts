import assert from 'node:assert/strict';
import test from 'node:test';
import {
  buildExplorerNodeLink,
  computeNodeVisibilitySets,
  hasValidSourceLocation,
  resolveSelectedNodeDetails,
} from './executionUtils';
import { ApiExecutionService } from '@/services/api/execution.api';
import type { ExecutionEntryGraph, ExecutionFunctionSymbol } from '@/types';

const SAMPLE_FUNCTIONS: ExecutionFunctionSymbol[] = [
  {
    id: 'fn-1',
    name: 'login_endpoint',
    filePath: 'app/api/auth.py',
    lineNumber: 12,
    nodeType: 'api',
    parameters: '(user: str)',
    returnType: 'dict',
    description: 'Auth route handler',
    status: 'verified',
    callers: [],
    callees: ['fn-2'],
    relatedFunctions: ['authenticate'],
    codeSnippet: 'def login_endpoint(user: str): ...',
  },
  {
    id: 'fn-2',
    name: 'authenticate',
    filePath: 'app/services/auth.py',
    lineNumber: 24,
    nodeType: 'function',
    parameters: '(user: str)',
    returnType: 'bool',
    description: 'Authenticates user',
    status: 'verified',
    callers: ['fn-1'],
    callees: [],
    relatedFunctions: ['login_endpoint'],
    codeSnippet: 'def authenticate(user: str): ...',
  },
];

const SAMPLE_TRACE: ExecutionEntryGraph = {
  flow: {
    id: 'flow-1',
    title: 'POST /login',
    triggerType: 'api-endpoint',
    entryPoint: 'POST /login',
    summary: 'Login execution flow',
    rootNodeId: 'fn-1',
    steps: [],
  },
  nodes: SAMPLE_FUNCTIONS.map((f, idx) => ({
    ...f,
    label: f.name,
    position: { x: 50 + idx * 300, y: 80 },
    depth: idx,
  })),
  edges: [
    {
      id: 'e:fn-1->fn-2:14',
      source: 'fn-1',
      target: 'fn-2',
      label: 'calls',
      status: 'verified',
    },
  ],
  isTruncated: false,
};

test('buildExplorerNodeLink builds A1 line navigation URL and rejects missing locations', () => {
  assert.equal(
    buildExplorerNodeLink('repo-1', 'app/services/auth.py', 24),
    '/repositories/repo-1/explorer?file=app%2Fservices%2Fauth.py&line=24'
  );
  assert.equal(hasValidSourceLocation('unknown', 10), false);
  assert.equal(buildExplorerNodeLink('repo-1', 'unknown', 10), null);
  assert.equal(buildExplorerNodeLink('repo-1', '', 5), null);
  assert.equal(buildExplorerNodeLink('repo-1', 'app/main.py', 0), null);
});

test('computeNodeVisibilitySets and resolveSelectedNodeDetails track graph selection', () => {
  const expanded = new Set(['fn-1', 'fn-2']);
  const { visibleNodes, visibleEdges, incomingSet, outgoingSet } =
    computeNodeVisibilitySets(SAMPLE_TRACE, expanded, 'fn-1');

  assert.equal(visibleNodes.length, 2);
  assert.equal(visibleEdges.length, 1);
  assert.equal(incomingSet.size, 0);
  assert.equal(outgoingSet.has('fn-2'), true);

  const selected = resolveSelectedNodeDetails(SAMPLE_TRACE, SAMPLE_FUNCTIONS, 'fn-2');
  assert.equal(selected?.filePath, 'app/services/auth.py');
  assert.equal(selected?.lineNumber, 24);
  assert.equal(resolveSelectedNodeDetails(SAMPLE_TRACE, SAMPLE_FUNCTIONS, 'missing'), null);
});

test('ApiExecutionService preserves workspace metadata and truncation flags', async () => {
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = (async () =>
      new Response(
        JSON.stringify({
          repositoryId: 'repo-1',
          repositoryName: 'TestRepo',
          functions: SAMPLE_FUNCTIONS,
          traces: [{ ...SAMPLE_TRACE, isTruncated: true, truncationReason: 'Trace capped at 50 nodes' }],
          analyzedAt: '2026-12-09T12:00:00Z',
          commitSha: 'abc1234',
          isStale: false,
          isTruncated: true,
          snapshotContext: 'latest',
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } }
      )) as typeof fetch;

    const svc = new ApiExecutionService();
    const ws = await svc.getExecutionWorkspace('repo-1');
    assert.equal(ws.isTruncated, true);
    assert.equal(ws.commitSha, 'abc1234');
    assert.equal(ws.snapshotContext, 'latest');
    assert.equal(ws.traces[0].isTruncated, true);
  } finally {
    globalThis.fetch = originalFetch;
  }
});
