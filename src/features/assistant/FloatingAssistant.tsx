import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertCircle,
  FileCode2,
  GripHorizontal,
  Loader2,
  Maximize2,
  MessageSquareCode,
  MessageSquarePlus,
  Minimize2,
  RotateCcw,
  Send,
  Sparkles,
  Trash2,
  X,
} from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import { Link } from "react-router-dom";
import remarkGfm from "remark-gfm";
import { toast } from "sonner";
import { ConfidenceBadge } from "@/components/common/ConfidenceBadge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { ScrollArea } from "@/components/ui/scroll-area";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  clampPosition,
  getResponsivePanelSize,
  normalizeAssistantError,
  prependUniqueConversation,
  removeConversationFromList,
  resolveConversationsForRepo,
} from "@/features/assistant/assistantUtils";
import { getRepositoryRoute } from "@/constants/routes";
import { cn } from "@/lib/utils";
import { assistantService } from "@/services";
import type { AssistantConversation } from "@/types";

interface FloatingAssistantProps {
  repositoryId: string;
  repositoryName?: string;
}

export function FloatingAssistant({
  repositoryId,
  repositoryName,
}: FloatingAssistantProps) {
  const queryClient = useQueryClient();

  const [isOpen, setIsOpen] = useState(false);
  const [isExpanded, setIsExpanded] = useState(false);
  const [activeConvId, setActiveConvId] = useState<string>("");
  const [promptInput, setPromptInput] = useState("");
  const [sendError, setSendError] = useState<string | null>(null);
  const [lastFailedPrompt, setLastFailedPrompt] = useState<string | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [position, setPosition] = useState<{ x: number; y: number } | null>(
    null,
  );
  const [isDragging, setIsDragging] = useState(false);

  const dragOffsetRef = useRef<{ dx: number; dy: number }>({ dx: 0, dy: 0 });
  const bottomRef = useRef<HTMLDivElement>(null);

  const [panelSize, setPanelSize] = useState<{ width: number; height: number }>(
    () => getResponsivePanelSize(false),
  );

  // Listen for custom open event from overview/quick actions
  useEffect(() => {
    const handleOpenEvent = () => setIsOpen(true);
    window.addEventListener("repomind:open-assistant", handleOpenEvent);
    return () =>
      window.removeEventListener("repomind:open-assistant", handleOpenEvent);
  }, []);

  // Recompute responsive panel size on expand/resize
  useEffect(() => {
    const updateSizeAndClamp = () => {
      const nextSize = getResponsivePanelSize(isExpanded);
      setPanelSize(nextSize);
      setPosition((prev) => {
        if (!prev) {
          if (typeof window === "undefined") return prev;
          return clampPosition(
            window.innerWidth - nextSize.width - 20,
            window.innerHeight - nextSize.height - 20,
            nextSize.width,
            nextSize.height,
          );
        }
        return clampPosition(prev.x, prev.y, nextSize.width, nextSize.height);
      });
    };

    if (isOpen) {
      updateSizeAndClamp();
    }
    window.addEventListener("resize", updateSizeAndClamp);
    return () => window.removeEventListener("resize", updateSizeAndClamp);
  }, [isOpen, isExpanded]);

  // Reset active conversation when switching repositories
  useEffect(() => {
    setActiveConvId("");
    setSendError(null);
    setLastFailedPrompt(null);
  }, [repositoryId]);

  const convQuery = useQuery({
    queryKey: ["assistant-conversations", repositoryId],
    queryFn: () => assistantService.getConversations(repositoryId),
    enabled: isOpen,
  });

  const suggestionsQuery = useQuery({
    queryKey: ["assistant-suggestions", repositoryId],
    queryFn: () => assistantService.getSuggestedQuestions(repositoryId),
    enabled: isOpen,
  });

  const scopedConversations = resolveConversationsForRepo(
    convQuery.data,
    repositoryId,
  );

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
    if (isOpen) {
      bottomRef.current?.scrollIntoView({ behavior: "smooth" });
    }
  }, [isOpen, activeConversation?.messages.length]);

  const sendMutation = useMutation({
    mutationFn: async (text: string) => {
      let convId = activeConvId;
      if (!convId) {
        if (assistantService.createConversation) {
          const created =
            await assistantService.createConversation(repositoryId);
          convId = created.id;
        } else {
          convId = `conv-${repositoryId}-${Date.now()}`;
        }
        setActiveConvId(convId);
      }
      const reply = await assistantService.sendMessage(repositoryId, convId, text);
      if (!reply.content || !reply.content.trim()) {
        throw new Error("The AI provider returned an empty response. Please retry.");
      }
      return { convId, text, reply };
    },
    onSuccess: ({ convId, text, reply }) => {
      setSendError(null);
      setLastFailedPrompt(null);
      setPromptInput("");

      const userTurn = {
        id: `user-${Date.now()}`,
        role: "user" as const,
        content: text,
        timestamp: new Date().toISOString(),
      };

      queryClient.setQueryData(
        ["assistant-conversations", repositoryId],
        (old: AssistantConversation[] | undefined) => {
          const list = old ?? [];
          const existing = list.find((c) => c.id === convId);
          if (existing) {
            return list.map((c) =>
              c.id === convId
                ? {
                    ...c,
                    updatedAt: reply.timestamp || new Date().toISOString(),
                    messages: [...c.messages, userTurn, reply],
                  }
                : c
            );
          }
          return [
            {
              id: convId,
              repositoryId,
              title: text.slice(0, 45) + (text.length > 45 ? "..." : ""),
              updatedAt: reply.timestamp || new Date().toISOString(),
              messages: [userTurn, reply],
            },
            ...list,
          ];
        }
      );

      queryClient.invalidateQueries({
        queryKey: ["assistant-conversations", repositoryId],
      });
    },
    onError: (err, text) => {
      setLastFailedPrompt(text);
      setSendError(normalizeAssistantError(err));
    },
  });

  const createConvMutation = useMutation({
    mutationFn: async () => {
      if (assistantService.createConversation) {
        return assistantService.createConversation(repositoryId);
      }
      return {
        id: `conv-${repositoryId}-${Date.now()}`,
        repositoryId,
        title: "New repository inquiry",
        updatedAt: new Date().toISOString(),
        messages: [],
      } satisfies AssistantConversation;
    },
    onSuccess: async (newConv) => {
      await queryClient.cancelQueries({
        queryKey: ["assistant-conversations", repositoryId],
      });
      queryClient.setQueryData(
        ["assistant-conversations", repositoryId],
        (old: AssistantConversation[] | undefined) =>
          prependUniqueConversation(old, newConv),
      );
      setActiveConvId(newConv.id);
      setSendError(null);
      setLastFailedPrompt(null);
      setConfirmDeleteId(null);
    },
    onError: (err) => {
      toast.error(
        err instanceof Error ? err.message : "Unable to create conversation.",
      );
    },
  });

  const deleteConvMutation = useMutation({
    mutationFn: async (conversationId: string) => {
      if (!assistantService.deleteConversation) {
        throw new Error("Conversation deletion is not supported.");
      }
      await assistantService.deleteConversation(repositoryId, conversationId);
      return conversationId;
    },
    onSuccess: async (deletedId) => {
      await queryClient.cancelQueries({
        queryKey: ["assistant-conversations", repositoryId],
      });
      let nextActive = activeConvId;
      queryClient.setQueryData(
        ["assistant-conversations", repositoryId],
        (old: AssistantConversation[] | undefined) => {
          const { nextConversations, nextActiveConvId } =
            removeConversationFromList(old, deletedId, activeConvId);
          nextActive = nextActiveConvId;
          return nextConversations;
        },
      );
      setActiveConvId(nextActive);
      setConfirmDeleteId(null);
      setSendError(null);
      toast.success("Conversation deleted.");
    },
    onError: (err) => {
      setConfirmDeleteId(null);
      toast.error(
        err instanceof Error ? err.message : "Unable to delete conversation.",
      );
    },
  });

  const handleNewConversation = () => {
    if (createConvMutation.isPending) return;
    if (activeConversation && activeConversation.messages.length === 0) {
      setSendError(null);
      setLastFailedPrompt(null);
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

  const handleDragStart = useCallback(
    (e: React.PointerEvent<HTMLDivElement>) => {
      // Only start drag from primary pointer/mouse button and not on interactive controls
      if (e.pointerType === "mouse" && e.button !== 0) return;
      if ((e.target as HTMLElement).closest("button, a, input, select")) return;
      if (!position) return;

      e.preventDefault();
      dragOffsetRef.current = {
        dx: e.clientX - position.x,
        dy: e.clientY - position.y,
      };
      setIsDragging(true);
    },
    [position],
  );

  useEffect(() => {
    if (!isDragging) return;

    const prevUserSelect = document.body.style.userSelect;
    document.body.style.userSelect = "none";

    const handlePointerMove = (e: PointerEvent) => {
      const next = clampPosition(
        e.clientX - dragOffsetRef.current.dx,
        e.clientY - dragOffsetRef.current.dy,
        panelSize.width,
        panelSize.height,
      );
      setPosition(next);
    };

    const handlePointerUp = () => {
      setIsDragging(false);
    };

    window.addEventListener("pointermove", handlePointerMove);
    window.addEventListener("pointerup", handlePointerUp);
    window.addEventListener("pointercancel", handlePointerUp);
    return () => {
      document.body.style.userSelect = prevUserSelect;
      window.removeEventListener("pointermove", handlePointerMove);
      window.removeEventListener("pointerup", handlePointerUp);
      window.removeEventListener("pointercancel", handlePointerUp);
    };
  }, [isDragging, panelSize.width, panelSize.height]);

  if (!isOpen) {
    return (
      <Button
        type="button"
        onClick={() => setIsOpen(true)}
        aria-label="Open AI Repository Assistant"
        className="fixed bottom-5 right-5 z-40 h-11 gap-2 rounded-full px-4 shadow-lg"
      >
        <MessageSquareCode className="size-4" />
        <span className="hidden sm:inline text-xs font-semibold">Ask AI</span>
      </Button>
    );
  }

  return (
    <div
      role="dialog"
      aria-label="Floating AI Repository Assistant"
      style={
        position
          ? {
              left: `${position.x}px`,
              top: `${position.y}px`,
              width: `${panelSize.width}px`,
              height: `${panelSize.height}px`,
            }
          : {
              width: `${panelSize.width}px`,
              height: `${panelSize.height}px`,
              right: "16px",
              bottom: "16px",
            }
      }
      className={cn(
        "fixed z-50 flex flex-col overflow-hidden rounded-xl border border-border bg-card text-card-foreground shadow-2xl",
        isDragging && "select-none ring-2 ring-primary/40",
      )}
    >
      {/* Draggable Header */}
      <div
        onPointerDown={handleDragStart}
        className="flex shrink-0 items-center justify-between gap-2 border-b border-border bg-muted/40 px-3 py-2.5 cursor-grab active:cursor-grabbing touch-none select-none"
      >
        <div className="flex min-w-0 items-center gap-2">
          <GripHorizontal className="size-4 shrink-0 text-muted-foreground" />
          <Sparkles className="size-4 shrink-0 text-primary" />
          <div className="min-w-0">
            <p className="truncate text-xs font-semibold text-foreground">
              AI Assistant
            </p>
            {repositoryName && (
              <p className="truncate text-[10px] text-muted-foreground">
                {repositoryName}
              </p>
            )}
          </div>
        </div>

        <div className="flex items-center gap-1 shrink-0">
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            disabled={createConvMutation.isPending}
            onClick={handleNewConversation}
            title="New conversation"
            aria-label="New conversation"
          >
            <MessageSquarePlus className="size-3.5" />
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            onClick={() => setIsExpanded((prev) => !prev)}
            title={isExpanded ? "Compact size" : "Expand size"}
            aria-label={isExpanded ? "Compact size" : "Expand size"}
            className="hidden sm:inline-flex"
          >
            {isExpanded ? (
              <Minimize2 className="size-3.5" />
            ) : (
              <Maximize2 className="size-3.5" />
            )}
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            onClick={() => setIsOpen(false)}
            title="Close assistant"
            aria-label="Close assistant"
          >
            <X className="size-3.5" />
          </Button>
        </div>
      </div>

      {/* Conversation Switcher */}
      {scopedConversations.length > 0 && (
        <div className="flex shrink-0 items-center gap-1.5 border-b border-border bg-background/60 px-3 py-1.5">
          {scopedConversations.length > 1 ? (
            <Select
              value={activeConvId}
              onValueChange={(val) => {
                setActiveConvId(val);
                setConfirmDeleteId(null);
              }}
            >
              <SelectTrigger className="h-7 flex-1 text-xs">
                <SelectValue placeholder="Select conversation" />
              </SelectTrigger>
              <SelectContent>
                {scopedConversations.map((conv) => (
                  <SelectItem key={conv.id} value={conv.id} className="text-xs">
                    <span className="truncate">{conv.title}</span>
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          ) : (
            <span className="min-w-0 flex-1 truncate text-xs text-muted-foreground">
              {activeConversation?.title}
            </span>
          )}
          {activeConversation && (
            confirmDeleteId === activeConversation.id ? (
              <div className="flex items-center gap-1 shrink-0">
                <Button
                  type="button"
                  variant="destructive"
                  size="xs"
                  disabled={deleteConvMutation.isPending}
                  onClick={() => deleteConvMutation.mutate(activeConversation.id)}
                  className="h-6 px-1.5 text-[10px]"
                >
                  {deleteConvMutation.isPending ? "..." : "Delete"}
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
                aria-label="Delete active conversation"
                title="Delete conversation"
                onClick={() => setConfirmDeleteId(activeConversation.id)}
                className="h-6 w-6 shrink-0 text-muted-foreground hover:text-destructive"
              >
                <Trash2 className="size-3.5" />
              </Button>
            )
          )}
        </div>
      )}

      {/* Messages Area */}
      <ScrollArea className="flex-1 min-h-0 p-3 [&_[data-radix-scroll-area-viewport]>div]:!block">
        <div className="space-y-3 min-w-0 max-w-full">
          {convQuery.isLoading ? (
            <div className="flex items-center justify-center py-10 text-xs text-muted-foreground gap-2">
              <Loader2 className="size-4 animate-spin text-primary" />
              <span>Loading conversations...</span>
            </div>
          ) : convQuery.isError ? (
            <div className="rounded-lg border border-destructive/40 bg-destructive/10 p-3 text-xs text-destructive space-y-2">
              <p>Unable to load assistant conversations.</p>
              <Button
                type="button"
                variant="outline"
                size="xs"
                onClick={() => convQuery.refetch()}
              >
                <RotateCcw className="mr-1 size-3" />
                Retry
              </Button>
            </div>
          ) : !activeConversation ||
            activeConversation.messages.length === 0 ? (
            <div className="rounded-lg border border-dashed border-border bg-muted/20 p-4 text-center space-y-1.5">
              <Sparkles className="mx-auto size-5 text-primary" />
              <p className="text-xs font-semibold text-foreground">
                Ask anything about this repository
              </p>
              <p className="text-[11px] text-muted-foreground">
                Answers are grounded in indexed source code with clickable file
                citations.
              </p>
            </div>
          ) : (
            activeConversation.messages.map((msg) => (
              <div
                key={msg.id}
                className={cn(
                  "flex flex-col gap-1",
                  msg.role === "user" ? "items-end" : "items-start",
                )}
              >
                <div
                  className={cn(
                    "max-w-[92%] min-w-0 overflow-hidden rounded-lg border px-3 py-2 text-xs space-y-2",
                    msg.role === "user"
                      ? "border-primary/30 bg-primary text-primary-foreground"
                      : "border-border bg-background text-foreground",
                  )}
                >
                  {msg.role === "assistant" && msg.confidence && (
                    <div className="flex items-center justify-between gap-2 border-b border-border pb-1">
                      <span className="text-[10px] font-semibold text-muted-foreground">
                        RepoMind AI
                      </span>
                      <ConfidenceBadge confidence={msg.confidence} />
                    </div>
                  )}

                  {msg.role === "assistant" ? (
                    <div className="min-w-0 max-w-full text-xs leading-relaxed break-words space-y-1.5 [&_h1]:font-heading [&_h1]:text-sm [&_h1]:font-bold [&_h1]:pt-1 [&_h2]:font-heading [&_h2]:text-xs [&_h2]:font-bold [&_h2]:pt-1.5 [&_h3]:text-xs [&_h3]:font-semibold [&_h3]:pt-1 [&_p]:leading-relaxed [&_ul]:list-disc [&_ul]:pl-4 [&_ul]:space-y-0.5 [&_ol]:list-decimal [&_ol]:pl-4 [&_ol]:space-y-0.5 [&_code]:rounded [&_code]:bg-muted [&_code]:px-1 [&_code]:py-0.5 [&_code]:font-mono [&_code]:text-[11px] [&_code]:break-all [&_pre]:my-1.5 [&_pre]:max-w-full [&_pre]:overflow-x-auto [&_pre]:rounded-md [&_pre]:border [&_pre]:border-border [&_pre]:bg-muted/60 [&_pre]:p-2.5 [&_pre_code]:bg-transparent [&_pre_code]:p-0 [&_pre_code]:break-normal [&_table]:block [&_table]:max-w-full [&_table]:overflow-x-auto [&_table]:border-collapse [&_th]:border [&_th]:border-border [&_th]:bg-muted/40 [&_th]:px-2 [&_th]:py-1 [&_th]:text-left [&_td]:border [&_td]:border-border [&_td]:px-2 [&_td]:py-1">
                      <ReactMarkdown remarkPlugins={[remarkGfm]}>
                        {msg.content}
                      </ReactMarkdown>
                    </div>
                  ) : (
                    <p className="leading-relaxed whitespace-pre-wrap break-words">
                      {msg.content}
                    </p>
                  )}

                  {msg.citations && msg.citations.length > 0 && (
                    <div className="flex flex-wrap gap-1 pt-1">
                      {msg.citations.map((cit, citIdx) => (
                        <Link
                          key={`${cit.filePath}-${cit.startLine}-${citIdx}`}
                          to={`${getRepositoryRoute(repositoryId, "explorer")}?file=${encodeURIComponent(cit.filePath)}${cit.startLine ? `&line=${cit.startLine}` : ''}`}
                          className="inline-flex items-center gap-1 rounded border border-border bg-card px-1.5 py-0.5 font-mono text-[10px] text-primary hover:bg-muted transition-colors max-w-full"
                        >
                          <FileCode2 className="size-2.5 shrink-0" />
                          <span className="truncate max-w-[180px]">
                            {cit.filePath}:{cit.startLine}
                          </span>
                        </Link>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            ))
          )}

          {sendMutation.isPending && (
            <div className="flex items-center gap-2 text-xs text-muted-foreground py-1">
              <Loader2 className="size-3.5 animate-spin text-primary" />
              <span>Analyzing repository context...</span>
            </div>
          )}

          {sendError && (
            <div
              role="alert"
              className="rounded-lg border border-destructive/40 bg-destructive/10 p-2.5 text-xs text-destructive space-y-2"
            >
              <div className="flex items-start gap-2">
                <AlertCircle className="size-3.5 shrink-0 mt-0.5" />
                <span className="break-words">{sendError}</span>
              </div>
              <div className="flex items-center gap-1.5">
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
                    <RotateCcw className="mr-1 size-3" />
                    Retry
                  </Button>
                )}
                <Button
                  type="button"
                  variant="ghost"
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

      {/* Suggestions & Input */}
      <div className="shrink-0 border-t border-border bg-muted/20 p-2.5 space-y-2">
        {suggestionsQuery.data && suggestionsQuery.data.length > 0 && (
          <div className="flex flex-wrap items-center gap-1.5">
            {suggestionsQuery.data.slice(0, 3).map((q) => (
              <button
                key={q}
                type="button"
                disabled={sendMutation.isPending}
                onClick={() => sendMutation.mutate(q)}
                title={q}
                className="max-w-full truncate rounded border border-border bg-card px-2 py-1 text-[11px] text-muted-foreground hover:border-primary/50 hover:text-foreground transition-colors text-left"
              >
                {q}
              </button>
            ))}
          </div>
        )}

        <form onSubmit={handleSubmit} className="flex items-center gap-1.5">
          <Input
            value={promptInput}
            onChange={(e) => setPromptInput(e.target.value)}
            placeholder="Ask about this repository..."
            disabled={sendMutation.isPending}
            className="h-8 flex-1 bg-card text-xs"
          />
          <Button
            type="submit"
            size="icon-sm"
            disabled={!promptInput.trim() || sendMutation.isPending}
            aria-label="Send message"
          >
            <Send className="size-3.5" />
          </Button>
        </form>
      </div>
    </div>
  );
}
