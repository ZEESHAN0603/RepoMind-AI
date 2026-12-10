import type {
  AppSettings,
  ArchitectureGraphData,
  AssistantConversation,
  AssistantMessage,
  AuthUser,
  DependencyAnalysisData,
  DocSectionType,
  DocumentationDocument,
  ExecutionExplanationResponse,
  ExecutionFlow,
  ExecutionTraceWorkspace,
  FileIntelligence,
  LoginCredentials,
  RegisterPayload,
  RepositoryFileNode,
  RepositoryUpdatesData,
  UpdateRunDetail,
} from '@/types';

export interface FileTreeOptions {
  maxDepth?: number;
  parentPath?: string;
  search?: string;
  signal?: AbortSignal;
}

export interface FileIntelligenceOptions {
  snapshotId?: string | null;
  signal?: AbortSignal;
}

export interface ExplorerService {
  getFileTree(
    repositoryId: string,
    maxDepthOrOptions?: number | FileTreeOptions
  ): Promise<RepositoryFileNode[]>;
  getFileIntelligence(
    repositoryId: string,
    filePath: string,
    options?: FileIntelligenceOptions
  ): Promise<FileIntelligence>;
}

export interface ArchitectureService {
  getArchitectureGraph(
    repositoryId: string,
    forceRefresh?: boolean
  ): Promise<ArchitectureGraphData>;
}

export interface ExecutionService {
  getExecutionFlows(repositoryId: string): Promise<ExecutionFlow[]>;
  getExecutionWorkspace(repositoryId: string): Promise<ExecutionTraceWorkspace>;
  explainExecutionFlow?(
    repositoryId: string,
    payload: { flowId?: string; symbolId?: string; focusQuestion?: string }
  ): Promise<ExecutionExplanationResponse>;
  analyzeExecution?(repositoryId: string): Promise<any>;
}

export interface DependencyService {
  getDependencyAnalysis(repositoryId: string): Promise<DependencyAnalysisData>;
  refreshDependencyAnalysis(repositoryId: string): Promise<DependencyAnalysisData>;
}

export interface UpdatesService {
  getRepositoryUpdates(
    repositoryId: string,
    page?: number,
    perPage?: number
  ): Promise<RepositoryUpdatesData>;
  triggerIncrementalReindex(
    repositoryId: string,
    targetCommitSha?: string
  ): Promise<RepositoryUpdatesData>;
  getUpdateRunDetail?(repositoryId: string, runId: string): Promise<UpdateRunDetail>;
  getCommitChanges?(repositoryId: string, commitSha: string): Promise<{
    sha: string;
    shortSha: string;
    message: string;
    authorName?: string;
    totalAdditions: number;
    totalDeletions: number;
    totalFiles: number;
    fileChanges: import('@/types').CommitDiffFile[];
  }>;
  deleteUpdateRun?(repositoryId: string, runId: string): Promise<void>;
  generateExplanation?(repositoryId: string, runId: string, focus?: string): Promise<string>;
  compareVersions?(repositoryId: string, baseSha?: string, targetSha?: string): Promise<any>;
}

export interface DocumentationService {
  getDocuments(repositoryId: string): Promise<DocumentationDocument[]>;
  saveDocument(
    repositoryId: string,
    type: DocSectionType,
    content: string
  ): Promise<DocumentationDocument>;
  regenerateDocument(
    repositoryId: string,
    type: DocSectionType
  ): Promise<DocumentationDocument>;
}

export interface AssistantService {
  getConversations(repositoryId: string): Promise<AssistantConversation[]>;
  createConversation?(
    repositoryId: string,
    title?: string
  ): Promise<AssistantConversation>;
  deleteConversation?(
    repositoryId: string,
    conversationId: string
  ): Promise<void>;
  getSuggestedQuestions(repositoryId: string): Promise<string[]>;
  sendMessage(
    repositoryId: string,
    conversationId: string,
    prompt: string
  ): Promise<AssistantMessage>;
}

export interface SettingsService {
  getSettings(): Promise<AppSettings>;
  updateSettings(partial: Partial<AppSettings>): Promise<AppSettings>;
  testProviderConnection(
    provider: 'nvidia'
  ): Promise<{ ok: boolean; latencyMs: number; message: string }>;
}

export interface AuthService {
  login(credentials: LoginCredentials): Promise<AuthUser>;
  loginWithGitHub(): Promise<AuthUser>;
  register(payload: RegisterPayload): Promise<AuthUser>;
  logout(): Promise<void>;
}
