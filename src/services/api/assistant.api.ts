import type { AssistantService } from './intelligence.service';
import type { AssistantConversation, AssistantMessage } from '@/types';
import { apiFetch } from './client';

export class ApiAssistantService implements AssistantService {
  async getConversations(repositoryId: string): Promise<AssistantConversation[]> {
    const res = await apiFetch(`/repositories/${repositoryId}/conversations`);
    if (!res.ok) {
      if (res.status === 404) return [];
      throw new Error(`Failed to load conversations: ${res.statusText}`);
    }

    const data = await res.json();
    return Array.isArray(data) ? data : [];
  }

  async createConversation(
    repositoryId: string,
    title?: string
  ): Promise<AssistantConversation> {
    const res = await apiFetch(`/repositories/${repositoryId}/conversations`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(title ? { title } : {}),
    });

    if (!res.ok) {
      const errJson = await res.json().catch(() => null);
      throw new Error(
        errJson?.detail ||
          errJson?.error?.message ||
          `Failed to create conversation: HTTP ${res.status}`
      );
    }

    return await res.json();
  }

  async deleteConversation(
    repositoryId: string,
    conversationId: string
  ): Promise<void> {
    const res = await apiFetch(
      `/repositories/${repositoryId}/conversations/${conversationId}`,
      { method: 'DELETE' }
    );

    if (!res.ok) {
      const errJson = await res.json().catch(() => null);
      throw new Error(
        errJson?.detail ||
          errJson?.error?.message ||
          `Failed to delete conversation: HTTP ${res.status}`
      );
    }
  }

  async getSuggestedQuestions(repositoryId: string): Promise<string[]> {
    const res = await apiFetch(`/repositories/${repositoryId}/chat/suggestions`);
    if (!res.ok) {
      return [
        'How is this repository structured?',
        'What are the primary entry points and modules?',
        'Explain the core dependencies in this codebase.',
      ];
    }

    const data = await res.json();
    return data.suggestions || [];
  }

  async sendMessage(
    repositoryId: string,
    conversationId: string,
    prompt: string
  ): Promise<AssistantMessage> {
    let res: Response;
    try {
      res = await apiFetch(
        `/repositories/${repositoryId}/conversations/${conversationId}/messages`,
        {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({ prompt }),
        }
      );
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      if (msg.toLowerCase().includes('failed to fetch') || msg.toLowerCase().includes('networkerror')) {
        throw new Error(
          'Unable to reach the RepoMind AI backend. The server may be waking up from a cold start or experiencing a network timeout — please retry in a few seconds.'
        );
      }
      throw err;
    }

    if (!res.ok) {
      const errJson = await res.json().catch(() => null);
      throw new Error(errJson?.detail || errJson?.error?.message || `Inference error: HTTP ${res.status}`);
    }

    const rawMsg = await res.json();
    return {
      id: rawMsg.id,
      role: rawMsg.role,
      content: rawMsg.content,
      timestamp: rawMsg.timestamp || new Date().toISOString(),
      confidence: rawMsg.confidence || 'verified',
      citations: rawMsg.citations || [],
      isSampleOutput: false,
    };
  }
}

export const apiAssistantService = new ApiAssistantService();
