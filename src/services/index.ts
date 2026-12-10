import type {
  ArchitectureService,
  AssistantService,
  AuthService,
  DependencyService,
  DocumentationService,
  ExecutionService,
  ExplorerService,
  SettingsService,
  UpdatesService,
} from "./api/intelligence.service";
import type { RepositoryService } from "./api/repository.service";
import { apiRepositoryService } from "./api/repository.api";
import { apiAssistantService } from "./api/assistant.api";
import { apiArchitectureService } from "./api/architecture.api";
import { apiExecutionService } from "./api/execution.api";
import { apiDependencyService } from "./api/dependency.api";
import { apiUpdatesService } from "./api/updates.api";
import { apiDocumentationService } from "./api/documentation.api";
import { apiAuthService } from "./api/auth.api";
import { apiExplorerService } from "./api/explorer.api";
import { apiSettingsService } from "./api/settings.api";

// Service registry: Real API services backed by FastAPI backend endpoints
export const repositoryService: RepositoryService = apiRepositoryService;
export const explorerService: ExplorerService = apiExplorerService;
export const architectureService: ArchitectureService = apiArchitectureService;
export const executionService: ExecutionService = apiExecutionService;
export const dependencyService: DependencyService = apiDependencyService;
export const updatesService: UpdatesService = apiUpdatesService;
export const documentationService: DocumentationService =
  apiDocumentationService;
export const assistantService: AssistantService = apiAssistantService;
export const settingsService: SettingsService = apiSettingsService;
export const authService: AuthService = apiAuthService;
