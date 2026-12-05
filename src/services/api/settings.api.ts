import type { SettingsService } from './intelligence.service';
import type { AppSettings } from '@/types';
import { apiFetch } from './client';

const SETTINGS_STORAGE_KEY = 'repomind-app-settings';

const DEFAULT_SETTINGS: AppSettings = {
  profile: {
    name: 'Developer Workspace',
    email: 'developer@repomind.dev',
    role: 'Lead Architect',
    avatarInitials: 'DW',
  },
  providers: {
    primaryProvider: 'nvidia',
    nvidiaBaseUrl: 'https://integrate.api.nvidia.com/v1',
    nvidiaConfigured: false,
    nvidiaStatus: 'unconfigured',
  },
  models: {
    generationModel: 'nvidia/nemotron-3.5-super-vl-120b-a12b',
    embeddingModel: 'nvidia/nemotron-3.5-embed-1b',
    rerankModel: 'nvidia/nemotron-3.5-rerank-1b',
    temperature: 0.2,
    maxContextTokens: 4096,
  },
  preferences: {
    defaultBranch: 'main',
    autoAnalyzeOnConnect: true,
    includeDevDependencies: true,
  },
};

export class ApiSettingsService implements SettingsService {
  async getSettings(): Promise<AppSettings> {
    let settings: AppSettings = structuredClone(DEFAULT_SETTINGS);

    if (typeof window !== 'undefined') {
      try {
        const raw = window.localStorage.getItem(SETTINGS_STORAGE_KEY);
        if (raw) {
          const parsed = JSON.parse(raw);
          settings = {
            ...settings,
            profile: { ...settings.profile, ...(parsed.profile || {}) },
            providers: {
              ...settings.providers,
              primaryProvider: 'nvidia',
              nvidiaBaseUrl: parsed.providers?.nvidiaBaseUrl || settings.providers.nvidiaBaseUrl,
            },
            models: {
              ...settings.models,
              ...(parsed.models || {}),
              generationModel: settings.models.generationModel,
              embeddingModel: settings.models.embeddingModel,
              rerankModel: settings.models.rerankModel,
            },
            preferences: { ...settings.preferences, ...(parsed.preferences || {}) },
          };
        }
      } catch {
        // Keep defaults
      }
    }

    // Query live backend AI health
    try {
      const res = await apiFetch('/health/ai-providers');
      if (res.ok) {
        const data = await res.json();
        const nvidiaInfo = data.providers?.nvidia;

        settings.providers.primaryProvider = 'nvidia';
        if (data.chat_model) {
          settings.models.generationModel = data.chat_model;
        }
        if (data.embedding_model) {
          settings.models.embeddingModel = data.embedding_model;
        }
        if (data.rerank_model) {
          settings.models.rerankModel = data.rerank_model;
        }

        if (nvidiaInfo) {
          const isConfigured = nvidiaInfo.status !== 'not_configured';
          settings.providers.nvidiaConfigured = isConfigured;
          settings.providers.nvidiaStatus = nvidiaInfo.is_available
            ? 'connected'
            : isConfigured
              ? 'unreachable'
              : 'unconfigured';
        }
      }
    } catch {
      // Backend might be offline; return stored settings
    }

    return settings;
  }

  async updateSettings(partial: Partial<AppSettings>): Promise<AppSettings> {
    const current = await this.getSettings();
    const updated: AppSettings = {
      ...current,
      ...partial,
      profile: { ...current.profile, ...partial.profile },
      providers: { ...current.providers, ...partial.providers, primaryProvider: 'nvidia' },
      models: { ...current.models, ...partial.models },
      preferences: { ...current.preferences, ...partial.preferences },
    };

    if (typeof window !== 'undefined') {
      window.localStorage.setItem(SETTINGS_STORAGE_KEY, JSON.stringify(updated));
    }

    return updated;
  }

  async testProviderConnection(
    provider: 'nvidia'
  ): Promise<{ ok: boolean; latencyMs: number; message: string }> {
    try {
      const res = await apiFetch('/health/ai-providers');
      if (!res.ok) {
        return {
          ok: false,
          latencyMs: 0,
          message: `Health check failed with status ${res.status}: ${res.statusText}`,
        };
      }

      const data = await res.json();
      const info = data.providers?.[provider];

      if (!info) {
        return {
          ok: false,
          latencyMs: 0,
          message: `Provider '${provider}' not found in backend configuration.`,
        };
      }

      return {
        ok: info.is_available,
        latencyMs: info.latency_ms || 0,
        message: info.is_available
          ? `Connected to NVIDIA NIM (${info.latency_ms}ms latency). Active models: ${info.available_models?.slice(0, 3).join(', ') || 'ready'}`
          : info.error_message || 'Could not connect to NVIDIA NIM provider.',
      };
    } catch (err) {
      return {
        ok: false,
        latencyMs: 0,
        message: `Network error connecting to backend health check: ${err instanceof Error ? err.message : String(err)}`,
      };
    }
  }
}

export const apiSettingsService = new ApiSettingsService();
