export type AIProviderType = 'nvidia';
export type ProviderStatus = 'connected' | 'unreachable' | 'unconfigured';

export interface UserProfile {
  name: string;
  email: string;
  role: string;
  avatarInitials: string;
}

export interface AIProviderSettings {
  primaryProvider: AIProviderType;
  nvidiaBaseUrl: string;
  nvidiaConfigured: boolean;
  nvidiaStatus: ProviderStatus;
}

export interface ModelConfig {
  generationModel: string;
  embeddingModel: string;
  rerankModel: string;
  temperature: number;
  maxContextTokens: number;
}

export interface RepositoryPreferences {
  defaultBranch: string;
  autoAnalyzeOnConnect: boolean;
  includeDevDependencies: boolean;
}

export interface AppSettings {
  profile: UserProfile;
  providers: AIProviderSettings;
  models: ModelConfig;
  preferences: RepositoryPreferences;
}
