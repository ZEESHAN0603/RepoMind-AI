import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  AlertCircle,
  Check,
  Copy,
  FileCode2,
  GitBranch,
  Loader2,
  MessageSquarePlus,
  Send,
  Sparkles,
  Trash2,
} from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import ReactMarkdown from 'react-markdown';
import { Link, useParams } from 'react-router-dom';
import remarkGfm from 'remark-gfm';
import { toast } from 'sonner';
import { ConfidenceBadge } from '@/components/common/ConfidenceBadge';
import { ErrorState } from '@/components/common/ErrorState';
import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { ScrollArea } from '@/components/ui/scroll-area';
import { Skeleton } from '@/components/ui/skeleton';
import {
  normalizeAssistantError,
  prependUniqueConversation,
  removeConversationFromList,
  resolveConversationsForRepo,
} from '@/features/assistant/assistantUtils';
import { getRepositoryRoute } from '@/constants/routes';
import { cn } from '@/lib/utils';
import { assistantService, repositoryService } from '@/services';
import type { AssistantConversation } from '@/types';
import { formatRelativeTime } from '@/utils/formatters';

export function AssistantPage() {
  const { id = 'repo-cloud-gateway' } = useParams<{ id: string }>();
  const queryClient = useQueryClient();

  const [activeConvId, setActiveConvId] = useState<string>('');
  const [promptInput, setPromptInput] = useState('');
  const [sendError, setSendError] = useState<string | null>(null);
  const [lastFailedPrompt, setLastFailedPrompt] = useState<string | null>(null);
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const bottomRef = useRef<HTMLDivElement>(null);
  const promptInputRef = useRef<HTMLInputElement>(null);

  const repoQuery = useQuery({
    queryKey: ['repository', id],
    queryFn: () => repositoryService.getRepository(id),
  });

  const convQuery = useQuery({
    queryKey: ['assistant-conversations', id],
    queryFn: () => assistantService.getConversations(id),
  });

  const suggestionsQuery = useQuery({
    queryKey: ['assistant-suggestions', id],
    queryFn: () => assistantService.getSuggestedQuestions(id),
  });

  useEffect(() => {
    setActiveConvId('');
    setSendError(null);
    setLastFailedPrompt(null);
    setConfirmDeleteId(null);
  }, [id]);

  const scopedConversations = resolveConversationsForRepo(convQuery.data, id);

  useEffect(() => {
    if (
      scopedConversations.length > 0 &&
      !scopedConversations.some((c) => c.id === activeConvId)
    ) {
      setActiveConvId(scopedConversations[0].id);
    }
  }, [scopedConversations, activeConvId]);

  const activeConversation =
    scopedConversations.find((c) => c.id === activeConvId) ?? null;

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [activeConversation?.messages.length]);

  const createConvMutation = useMutation({
    mutationFn: async () => {
      if (assistantService.createConversation) {
        return assistantService.createConversation(id);
      }
      return {
        id: `conv-${id}-${Date.now()}`,
        repositoryId: id,
        title: 'New repository inquiry',
        updatedAt: new Date().toISOString(),
        messages: [],
      } satisfies AssistantConversation;
    },
    onSuccess: async (newConv) => {
      await queryClient.cancelQueries({
        queryKey: ['assistant-conversations', id],
      });
      queryClient.setQueryData(
        ['assistant-conversations', id],
        (old: AssistantConversation[] | undefined) =>
          prependUniqueConversation(old, newConv)
      );
      setActiveConvId(newConv.id);
      setSendError(null);
      setLastFailedPrompt(null);
      setConfirmDeleteId(null);
      promptInputRef.current?.focus();
    },
    onError: (err) => {
      toast.error(
        err instanceof Error ? err.message : 'Unable to create conversation.'
      );
    },
  });

  const deleteConvMutation = useMutation({
    mutationFn: async (conversationId: string) => {
      if (!assistantService.deleteConversation) {
        throw new Error('Conversation deletion is not supported.');
      }
      await assistantService.deleteConversation(id, conversationId);
      return conversationId;
    },
    onSuccess: async (deletedId) => {
      await queryClient.cancelQueries({
        queryKey: ['assistant-conversations', id],
      });
      let nextActive = activeConvId;
      queryClient.setQueryData(
        ['assistant-conversations', id],
        (old: AssistantConversation[] | undefined) => {
          const { nextConversations, nextActiveConvId } =
            removeConversationFromList(old, deletedId, activeConvId);
          nextActive = nextActiveConvId;
          return nextConversations;
        }
      );
      setActiveConvId(nextActive);
      setConfirmDeleteId(null);
      setSendError(null);
      toast.success('Conversation deleted.');
    },
    onError: (err) => {
      setConfirmDeleteId(null);
      toast.error(
        err instanceof Error ? err.message : 'Unable to delete conversation.'
      );
    },
  });

  const sendMutation = useMutation({
    mutationFn: async (text: string) => {
      let convId = activeConvId;
      if (!convId) {
        if (assistantService.createConversation) {
          const created = await assistantService.createConversation(id);
          convId = created.id;
        } else {
          convId = `conv-${id}-${Date.now()}`;
        }
        setActiveConvId(convId);
      }
      const reply = await assistantService.sendMessage(id, convId, text);
      return { convId, text, reply };
    },
    onSuccess: async ({ convId, text, reply }) => {
      setSendError(null);
      setLastFailedPrompt(null);
      setPromptInput('');
      await queryClient.cancelQueries({
        queryKey: ['assistant-conversations', id],
      });
      queryClient.setQueryData(
        ['assistant-conversations', id],
        (old: AssistantConversation[] | undefined) => {
          const list = old ?? [];
          const userTurn = {
            id: `user-${Date.now()}`,
            role: 'user' as const,
            content: text,
            timestamp: new Date().toISOString(),
          };
          const existing = list.find((c) => c.id === convId);
          if (existing) {
            return list.map((c) =>
              c.id === convId
                ? {
                    ...c,
                    title:
                      c.title === 'New repository inquiry' && c.messages.length === 0
                        ? text.slice(0, 45) + (text.length > 45 ? '...' : '')
                        : c.title,
                    updatedAt: reply.timestamp || new Date().toISOString(),
                    messages: [...c.messages, userTurn, reply],
                  }
                : c
            );
          }
          return [
            {
              id: convId,
              repositoryId: id,
              title: text.slice(0, 45) + (text.length > 45 ? '...' : ''),
              updatedAt: reply.timestamp || new Date().toISOString(),
              messages: [userTurn, reply],
            },
            ...list,
          ];
        }
      );
      queryClient.invalidateQueries({
        queryKey: ['assistant-conversations', id],
      });
    },
    onError: (err, text) => {
      setLastFailedPrompt(text);
      setSendError(normalizeAssistantError(err));
    },
  });

  const handleNewConversation = () => {
    if (createConvMutation.isPending) return;
    if (activeConversation && activeConversation.messages.length === 0) {
      setSendError(null);
      setLastFailedPrompt(null);
      promptInputRef.current?.focus();
      return;
    }
    createConvMutation.mutate();
  };

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = promptInput.trim();
    if (!trimmed || sendMutation.isPending) return;
    setSendError(null);
    sendMutation.mutate(trimmed);
  };

  const handleCopy = async (msgId: string, text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedId(msgId);
      toast.success('Response copied to clipboard.');
      setTimeout(() => setCopiedId(null), 1600);
    } catch {
      toast.error('Unable to copy response.');
    }
  };

  if (convQuery.isError) {
    return (
      <ErrorState
        message="Unable to load AI Assistant workspace."
        onRetry={() => convQuery.refetch()}
      />
    );
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h1 className="font-heading text-2xl font-bold tracking-tight">
            Repository AI Assistant
          </h1>
          <p className="text-sm text-muted-foreground">
            Ask repository-specific questions with file path and line number citations.
          </p>
        </div>
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={createConvMutation.isPending}
          onClick={handleNewConversation}
          className="w-fit whitespace-nowrap shrink-0"
        >
          {createConvMutation.isPending ? (
            <Loader2 className="mr-1.5 size-4 animate-spin" />
          ) : (
            <MessageSquarePlus className="mr-1.5 size-4" />
          )}
          New Conversation
        </Button>
      </div>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
        {/* Conversation History & Context */}
        <aside className="space-y-3 lg:col-span-3">
          {repoQuery.data && (
            <div className="rounded-lg border border-border bg-card p-3.5 space-y-1.5 text-xs">
              <p className="font-medium text-muted-foreground">Active Context</p>
              <p className="font-semibold text-foreground truncate">
                {repoQuery.data.owner}/{repoQuery.data.name}
              </p>
              <p className="flex items-center gap-1.5 font-mono text-[11px] text-muted-foreground">
                <GitBranch className="size-3" />
                {repoQuery.data.branch} · {repoQuery.data.commitSha}
              </p>
            </div>
          )}

          <div className="rounded-lg border border-border bg-card p-2.5 space-y-1">
            <p className="px-2 py-1 text-xs font-semibold text-muted-foreground">
              Conversations
            </p>
            {convQuery.isLoading ? (
              <Skeleton className="h-20 w-full" />
            ) : scopedConversations.length === 0 ? (
              <p className="px-2 py-3 text-xs text-muted-foreground">
                No conversations yet. Start a new inquiry.
              </p>
            ) : (
              scopedConversations.map((conv) => (
                <div
                  key={conv.id}
                  className={cn(
                    'group flex items-center gap-1 rounded-md px-1.5 py-1 transition-colors',
                    conv.id === activeConvId
                      ? 'bg-accent text-accent-foreground'
                      : 'text-muted-foreground hover:bg-muted hover:text-foreground'
                  )}
                >
                  <button
                    type="button"
                    onClick={() => {
                      setActiveConvId(conv.id);
                      setConfirmDeleteId(null);
                      setSendError(null);
                    }}
                    className={cn(
                      'min-w-0 flex-1 rounded px-1 py-1 text-left text-xs',
                      conv.id === activeConvId && 'font-medium'
                    )}
                  >
                    <p className="truncate">{conv.title}</p>
                    <p className="mt-0.5 text-[11px] opacity-75 tabular-nums">
                      {formatRelativeTime(conv.updatedAt)}
                    </p>
                  </button>
                  {confirmDeleteId === conv.id ? (
                    <div className="flex items-center gap-1 shrink-0">
                      <Button
                        type="button"
                        variant="destructive"
                        size="xs"
                        disabled={deleteConvMutation.isPending}
                        onClick={() => deleteConvMutation.mutate(conv.id)}
                        className="h-6 px-1.5 text-[10px]"
                      >
                        {deleteConvMutation.isPending ? '...' : 'Delete'}
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        size="xs"
                        disabled={deleteConvMutation.isPending}
                        onClick={() => setConfirmDeleteId(null)}
                        className="h-6 px-1.5 text-[10px]"
                      >
                        Cancel
                      </Button>
                    </div>
                  ) : (
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon-xs"
                      aria-label={`Delete conversation ${conv.title}`}
                      title="Delete conversation"
                      onClick={(e) => {
                        e.stopPropagation();
                        setConfirmDeleteId(conv.id);
                      }}
                      className="h-6 w-6 shrink-0 text-muted-foreground hover:text-destructive"
                    >
                      <Trash2 className="size-3.5" />
                    </Button>
                  )}
                </div>
              ))
            )}
          </div>
        </aside>

        {/* Chat Area */}
        <Card className="flex h-[620px] flex-col overflow-hidden lg:col-span-9">
          <ScrollArea className="flex-1 p-4 sm:p-5">
            <div className="space-y-5">
              {(!activeConversation || activeConversation.messages.length === 0) && (
                <div className="rounded-lg border border-dashed border-border bg-muted/20 p-6 text-center space-y-3">
                  <Sparkles className="mx-auto size-6 text-primary" />
                  <div className="space-y-1">
                    <h2 className="text-sm font-semibold text-foreground">
                      Start a repository-grounded inquiry
                    </h2>
                    <p className="mx-auto max-w-md text-xs text-muted-foreground">
                      Select a suggested question below or ask about modules, auth
                      flows, circular dependencies, or API boundaries.
                    </p>
                  </div>
                </div>
              )}

              {activeConversation?.messages.map((msg) => (
                <div
                  key={msg.id}
                  className={cn(
                    'flex flex-col gap-2',
                    msg.role === 'user' ? 'items-end' : 'items-start'
                  )}
                >
                  <div
                    className={cn(
                      'max-w-[92%] sm:max-w-[85%] rounded-xl border px-4 py-3 text-sm space-y-3',
                      msg.role === 'user'
                        ? 'border-primary/30 bg-primary text-primary-foreground'
                        : 'border-border bg-background text-foreground'
                    )}
                  >
                    {msg.role === 'assistant' && (
                      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border pb-2">
                        <div className="flex items-center gap-2">
                          <span className="text-xs font-semibold text-foreground">
                            RepoMind AI Assistant
                          </span>
                          {msg.confidence && (
                            <ConfidenceBadge confidence={msg.confidence} />
                          )}
                        </div>
                        <Button
                          type="button"
                          variant="ghost"
                          size="xs"
                          onClick={() => handleCopy(msg.id, msg.content)}
                          className="h-6 px-2 text-xs"
                        >
                          {copiedId === msg.id ? (
                            <>
                              <Check className="mr-1 size-3 text-emerald-500" />
                              Copied
                            </>
                          ) : (
                            <>
                              <Copy className="mr-1 size-3" />
                              Copy
                            </>
                          )}
                        </Button>
                      </div>
                    )}

                    {msg.role === 'assistant' ? (
                      <div className="prose prose-sm dark:prose-invert max-w-none text-xs sm:text-sm leading-relaxed break-words">
                        <ReactMarkdown remarkPlugins={[remarkGfm]}>
                          {msg.content}
                        </ReactMarkdown>
                      </div>
                    ) : (
                      <p className="text-xs sm:text-sm leading-relaxed whitespace-pre-wrap">
                        {msg.content}
                      </p>
                    )}

                    {msg.codeBlock && (
                      <div className="overflow-hidden rounded-lg border border-border bg-card">
                        <div className="border-b border-border bg-muted/40 px-3 py-1.5 font-mono text-[11px] text-muted-foreground">
                          {msg.codeBlock.filePath}
                        </div>
                        <pre className="overflow-x-auto p-3 font-mono text-xs text-foreground">
                          <code>{msg.codeBlock.code}</code>
                        </pre>
                      </div>
                    )}

                    {msg.citations && msg.citations.length > 0 && (
                      <div className="flex flex-wrap items-center gap-1.5 pt-1">
                        <span className="text-[11px] text-muted-foreground mr-1">
                          Citations:
                        </span>
                        {msg.citations.map((cit) => (
                          <Link
                            key={`${cit.filePath}-${cit.startLine}`}
                            to={`${getRepositoryRoute(id, 'explorer')}?file=${encodeURIComponent(cit.filePath)}${cit.startLine ? `&line=${cit.startLine}` : ''}`}
                            className="inline-flex items-center gap-1 rounded-md border border-border bg-card px-2 py-0.5 font-mono text-[11px] text-primary hover:bg-muted transition-colors"
                          >
                            <FileCode2 className="size-3 shrink-0" />
                            <span>
                              {cit.filePath}:{cit.startLine}–{cit.endLine}
                            </span>
                          </Link>
                        ))}
                      </div>
                    )}
                  </div>
                </div>
              ))}

              {sendMutation.isPending && (
                <div className="flex items-center gap-2 text-xs text-muted-foreground">
                  <Loader2 className="size-4 animate-spin text-primary" />
                  <span>Analyzing repository context and generating grounded answer...</span>
                </div>
              )}

              {sendError && (
                <div
                  role="alert"
                  className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-destructive/40 bg-destructive/10 px-4 py-3 text-xs text-destructive"
                >
                  <div className="flex items-center gap-2 min-w-0 flex-1">
                    <AlertCircle className="size-4 shrink-0" />
                    <span className="break-words">{sendError}</span>
                  </div>
                  <div className="flex items-center gap-1.5 shrink-0">
                    {lastFailedPrompt && (
                      <Button
                        type="button"
                        variant="outline"
                        size="xs"
                        disabled={sendMutation.isPending}
                        onClick={() => {
                          setSendError(null);
                          sendMutation.mutate(lastFailedPrompt);
                        }}
                      >
                        Retry
                      </Button>
                    )}
                    <Button
                      type="button"
                      variant="outline"
                      size="xs"
                      onClick={() => {
                        setSendError(null);
                        setLastFailedPrompt(null);
                      }}
                    >
                      Dismiss
                    </Button>
                  </div>
                </div>
              )}

              <div ref={bottomRef} />
            </div>
          </ScrollArea>

          {/* Suggested Questions + Input Bar */}
          <div className="border-t border-border bg-muted/20 p-3 space-y-2.5">
            {suggestionsQuery.data && (
              <div className="flex items-center gap-1.5 overflow-x-auto pb-1">
                {suggestionsQuery.data.map((q) => (
                  <button
                    key={q}
                    type="button"
                    disabled={sendMutation.isPending}
                    onClick={() => sendMutation.mutate(q)}
                    className="rounded-md border border-border bg-card px-2.5 py-1 text-xs text-muted-foreground hover:border-primary/50 hover:text-foreground transition-colors whitespace-nowrap shrink-0"
                  >
                    {q}
                  </button>
                ))}
              </div>
            )}

            <form onSubmit={handleSubmit} className="flex items-center gap-2">
              <Input
                ref={promptInputRef}
                value={promptInput}
                onChange={(e) => setPromptInput(e.target.value)}
                placeholder="Ask about architecture, auth flow, circular imports, or modules..."
                disabled={sendMutation.isPending}
                className="flex-1 bg-card"
              />
              <Button
                type="submit"
                size="sm"
                disabled={!promptInput.trim() || sendMutation.isPending}
                className="shrink-0"
              >
                <Send className="mr-1.5 size-3.5" />
                Send
              </Button>
            </form>
          </div>
        </Card>
      </div>
    </div>
  );
}
