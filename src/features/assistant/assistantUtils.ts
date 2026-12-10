import type { AssistantConversation } from '@/types/assistant';

export const COMPACT_SIZE = { width: 420, height: 540 };
export const EXPANDED_SIZE = { width: 580, height: 680 };
export const VIEWPORT_MARGIN = 12;

export function getResponsivePanelSize(
  isExpanded: boolean,
  viewportWidth?: number,
  viewportHeight?: number
): { width: number; height: number } {
  const target = isExpanded ? EXPANDED_SIZE : COMPACT_SIZE;
  const vw =
    viewportWidth ??
    (typeof window !== 'undefined' ? window.innerWidth : target.width + VIEWPORT_MARGIN * 2);
  const vh =
    viewportHeight ??
    (typeof window !== 'undefined' ? window.innerHeight : target.height + VIEWPORT_MARGIN * 2);

  return {
    width: Math.min(target.width, Math.max(280, vw - VIEWPORT_MARGIN * 2)),
    height: Math.min(target.height, Math.max(360, vh - VIEWPORT_MARGIN * 2)),
  };
}

export function clampPosition(
  x: number,
  y: number,
  width: number,
  height: number,
  viewportWidth?: number,
  viewportHeight?: number
): { x: number; y: number } {
  const vw =
    viewportWidth ??
    (typeof window !== 'undefined' ? window.innerWidth : width + VIEWPORT_MARGIN * 2);
  const vh =
    viewportHeight ??
    (typeof window !== 'undefined' ? window.innerHeight : height + VIEWPORT_MARGIN * 2);

  const maxX = Math.max(VIEWPORT_MARGIN, vw - width - VIEWPORT_MARGIN);
  const maxY = Math.max(VIEWPORT_MARGIN, vh - height - VIEWPORT_MARGIN);

  return {
    x: Math.min(Math.max(VIEWPORT_MARGIN, x), maxX),
    y: Math.min(Math.max(VIEWPORT_MARGIN, y), maxY),
  };
}

/**
 * Ensures conversations displayed in the assistant belong strictly to the active repository.
 */
export function resolveConversationsForRepo(
  conversations: ReadonlyArray<AssistantConversation> | undefined,
  repositoryId: string
): AssistantConversation[] {
  if (!conversations || conversations.length === 0) return [];
  return conversations.filter((c) => !c.repositoryId || c.repositoryId === repositoryId);
}

/**
 * Normalizes provider/network errors into safe, actionable assistant UI error messages.
 */
export function normalizeAssistantError(err: unknown): string {
  if (err instanceof Error && err.message.trim()) {
    return err.message.trim();
  }
  return 'Failed to generate assistant response. Please try again.';
}

/**
 * Prepends a newly created conversation without duplicating an existing ID.
 */
export function prependUniqueConversation(
  conversations: ReadonlyArray<AssistantConversation> | undefined,
  newConv: AssistantConversation
): AssistantConversation[] {
  return [newConv, ...(conversations ?? []).filter((c) => c.id !== newConv.id)];
}

/**
 * Removes a deleted conversation and computes the next active conversation ID.
 */
export function removeConversationFromList(
  conversations: ReadonlyArray<AssistantConversation> | undefined,
  deletedId: string,
  currentActiveId: string
): { nextConversations: AssistantConversation[]; nextActiveConvId: string } {
  const nextConversations = (conversations ?? []).filter((c) => c.id !== deletedId);
  const nextActiveConvId =
    currentActiveId === deletedId
      ? (nextConversations[0]?.id ?? '')
      : currentActiveId;
  return { nextConversations, nextActiveConvId };
}
