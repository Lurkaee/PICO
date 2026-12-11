import React, { useState, useEffect, useRef, useCallback } from 'react';
import {
  Send, Square, AlertTriangle, Shield, Cpu, FileText, GitFork,
  Trash2, Edit3, ArrowUpRight, CheckCircle, X, HelpCircle, Layers,
  Copy, ChevronUp, Bot, User, Loader2, Sparkles
} from 'lucide-react';
import { api } from '../../api/client';
import { streamChat } from '../../api/sse';
import { Conversation, DataClassification, RoutingMetadata, WorkflowSynthesizeResponse, WorkflowCreatePayload } from '../../types';
import { useConnectivity } from '../../context/ConnectivityContext';
import { VoiceControl } from '../voice/VoiceControl';
import { Button } from '../ui/Button';
import { Card } from '../ui/Card';
import { Badge } from '../ui/Badge';
import { Banner } from '../ui/Feedback';
// import { Skeleton } from '../ui/Feedback';
import { EmptyState } from '../ui/Feedback';
import { useScrollReveal } from '../../hooks/useScrollReveal';

interface StreamingMessage {
  id: string;
  content: string;
  role: 'user' | 'assistant';
  timestamp: Date;
  routing_metadata?: RoutingMetadata | null;
  isStreaming: boolean;
  toolExecutions?: Array<{ capability_id: string; status: string; input_data?: any; output_data?: any; error?: string }>;
}

interface ChatPanelProps {
  activeConversation: Conversation | null;
  onConversationCreated: (conversation: Conversation) => void;
  classification: DataClassification;
  onClassificationChange: (classification: DataClassification) => void;
}

export const ChatPanel: React.FC<ChatPanelProps> = ({
  activeConversation,
  onConversationCreated,
  classification,
  onClassificationChange,
}) => {
  const { isBackendReachable, drafts, addDraft, removeDraft } = useConnectivity();
  const [messages, setMessages] = useState<StreamingMessage[]>([]);
  const [input, setInput] = useState('');
  const [loadingHistory, setLoadingHistory] = useState(false);
  const [isStreaming, setIsStreaming] = useState(false);
  const [streamingContent, setStreamingContent] = useState('');
  const [currentRouting, setCurrentRouting] = useState<RoutingMetadata | null>(null);
  const [streamError, setStreamError] = useState<string | null>(null);
  const [ambiguousOutcome, setAmbiguousOutcome] = useState(false);
  const [isCancelled, setIsCancelled] = useState(false);
  const [_synthesizingMessageId, setSynthesizingMessageId] = useState<string | null>(null);
  const [synthesisResponse, setSynthesisResponse] = useState<WorkflowSynthesizeResponse | null>(null);
  const [synthesisError, setSynthesisError] = useState<string | null>(null);
  const [isSubmittingWorkflow, setIsSubmittingWorkflow] = useState(false);
  const [submittedWorkflowId, setSubmittedWorkflowId] = useState<string | null>(null);
  // const [showHistory, setShowHistory] = useState(false);
  const [expandedTools, setExpandedTools] = useState<Set<string>>(new Set());
  const [copiedMessageId, setCopiedMessageId] = useState<string | null>(null);

  const abortControllerRef = useRef<AbortController | null>(null);
  const messagesEndRef = useRef<HTMLDivElement>(null);
  const activeConversationIdRef = useRef<string | null>(activeConversation?.id ?? null);
  const historyRequestIdRef = useRef<number>(0);
  const activeStreamIdRef = useRef<number>(0);
  const streamConversationIdRef = useRef<string | null>(null);
  const synthesisRequestIdRef = useRef<number>(0);
  const submissionRequestIdRef = useRef<number>(0);
  const { ref: scrollRevealRef } = useScrollReveal({ threshold: 0.1 });

  const scrollToBottom = useCallback(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, []);

  useEffect(() => {
    scrollToBottom();
  }, [messages, isStreaming, streamingContent, scrollToBottom]);

  const loadConversationHistory = useCallback(async (targetConvId?: string) => {
    if (!targetConvId || targetConvId !== activeConversationIdRef.current) return;
    const token = ++historyRequestIdRef.current;
    setLoadingHistory(true);
    setStreamError(null);
    try {
      const history = await api.getMessages(targetConvId, 50, 0);
      if (historyRequestIdRef.current === token && activeConversationIdRef.current === targetConvId) {
        const sorted = [...(history || [])].reverse();
        setMessages(sorted.map(msg => ({
          id: msg.id,
          content: msg.content,
          role: msg.role === 'system' ? 'assistant' : msg.role,
          timestamp: new Date(msg.created_at),
          routing_metadata: msg.routing_metadata,
          isStreaming: false,
        })));
        setAmbiguousOutcome(false);
      }
    } catch (err) {
      if (historyRequestIdRef.current === token && activeConversationIdRef.current === targetConvId) {
        setStreamError(`Failed to refresh history: ${err instanceof Error ? err.message : String(err)}`);
      }
    } finally {
      if (historyRequestIdRef.current === token && activeConversationIdRef.current === targetConvId) {
        setLoadingHistory(false);
      }
    }
  }, []);

  // Load message history when active conversation changes
  useEffect(() => {
    activeConversationIdRef.current = activeConversation?.id ?? null;
    historyRequestIdRef.current += 1;
    const currentToken = historyRequestIdRef.current;
    const targetConvId = activeConversation?.id ?? null;

    if (!activeConversation) {
      setMessages([]);
      setIsStreaming(false);
      setStreamingContent('');
      setCurrentRouting(null);
      setIsCancelled(false);
      streamConversationIdRef.current = null;
      synthesisRequestIdRef.current += 1;
      submissionRequestIdRef.current += 1;
      setIsSubmittingWorkflow(false);
      setSynthesizingMessageId(null);
      setSynthesisResponse(null);
      setSynthesisError(null);
      setSubmittedWorkflowId(null);
      return;
    }

    // Immediately filter local messages to retain only those matching the newly active conversation
    const currentConvId = activeConversation.id;
    setMessages((prev) => prev.filter((m) => {
      // Keep messages that belong to the current conversation
      return m.id.includes(`_${currentConvId}_`) || m.id.startsWith(`local_user_${currentConvId}_`) || m.id.startsWith(`asst_${currentConvId}_`) || m.id.startsWith(`asst_interrupted_${currentConvId}_`);
    }));

    let isMounted = true;
    setLoadingHistory(true);
    if (streamConversationIdRef.current !== activeConversation.id) {
      setIsStreaming(false);
      setStreamingContent('');
      setCurrentRouting(null);
      setIsCancelled(false);
    }
    setStreamError(null);
    setAmbiguousOutcome(false);

    api
      .getMessages(activeConversation.id, 50, 0)
      .then((history) => {
        if (isMounted && historyRequestIdRef.current === currentToken && activeConversationIdRef.current === targetConvId) {
          const sorted = [...(history || [])].reverse();
          setMessages((prev) => {
            if (prev.length === 0) return sorted.map(msg => ({
              id: msg.id,
              content: msg.content,
              role: msg.role === 'system' ? 'assistant' : msg.role,
              timestamp: new Date(msg.created_at),
              routing_metadata: msg.routing_metadata,
              isStreaming: false,
            }));
            // const existingIds = new Set(sorted.map((m) => m.id));
            const newLocal = prev.filter(
              (m) => m.id.includes(`_${activeConversation.id}_`) || m.id.startsWith(`local_user_${activeConversation.id}_`) || m.id.startsWith(`asst_${activeConversation.id}_`) || m.id.startsWith(`asst_interrupted_${activeConversation.id}_`)
            );
            return [...sorted.map(msg => ({
              id: msg.id,
              content: msg.content,
              role: msg.role === 'system' ? 'assistant' : msg.role,
              timestamp: new Date(msg.created_at),
              routing_metadata: msg.routing_metadata,
              isStreaming: false,
            })), ...newLocal];
          });
        }
      })
      .catch((err) => {
        if (isMounted && historyRequestIdRef.current === currentToken && activeConversationIdRef.current === targetConvId) {
          setStreamError(`Failed to load history: ${err instanceof Error ? err.message : String(err)}`);
        }
      })
      .finally(() => {
        if (isMounted && historyRequestIdRef.current === currentToken && activeConversationIdRef.current === targetConvId) {
          setLoadingHistory(false);
        }
      });

    return () => {
      isMounted = false;
      synthesisRequestIdRef.current += 1;
      submissionRequestIdRef.current += 1;
      setIsSubmittingWorkflow(false);
      setSynthesizingMessageId(null);
      setSynthesisResponse(null);
      setSynthesisError(null);
      setSubmittedWorkflowId(null);
      if (abortControllerRef.current) {
        abortControllerRef.current.abort();
      }
    };
  }, [activeConversation]);

  const handlePlanWorkflow = useCallback(async (msg: StreamingMessage) => {
    if (!isBackendReachable || isStreaming || _synthesizingMessageId !== null) return;
    const reqId = ++synthesisRequestIdRef.current;
    const targetConvId = msg.id.startsWith('local_') ? msg.id.split('_')[2] : activeConversation?.id;
    if (!targetConvId) return;
    setSynthesizingMessageId(msg.id);
    setSynthesisError(null);
    setSynthesisResponse(null);
    setSubmittedWorkflowId(null);
    try {
      const res = await api.synthesizeWorkflow({
        conversation_id: targetConvId,
        user_message_id: msg.id.replace(/^local_/, ''),
      });
      if (synthesisRequestIdRef.current === reqId && activeConversationIdRef.current === targetConvId) {
        setSynthesisResponse(res);
      }
    } catch (err) {
      if (synthesisRequestIdRef.current === reqId && activeConversationIdRef.current === targetConvId) {
        setSynthesisError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      if (synthesisRequestIdRef.current === reqId) {
        setSynthesizingMessageId(null);
      }
    }
  }, [isBackendReachable, isStreaming, _synthesizingMessageId]);



  const handleSubmitWorkflow = useCallback(async (proposal: WorkflowCreatePayload) => {
    if (!isBackendReachable || isSubmittingWorkflow) return;
    const reqId = ++submissionRequestIdRef.current;
    const targetConvId = activeConversation?.id ?? null;
    setIsSubmittingWorkflow(true);
    setSynthesisError(null);
    try {
      const run = await api.submitWorkflow(proposal);
      if (
        submissionRequestIdRef.current === reqId &&
        activeConversationIdRef.current === targetConvId
      ) {
        setSubmittedWorkflowId(run.id);
      }
    } catch (err) {
      if (
        submissionRequestIdRef.current === reqId &&
        activeConversationIdRef.current === targetConvId
      ) {
        setSynthesisError(`Failed to submit workflow: ${err instanceof Error ? err.message : String(err)}`);
      }
    } finally {
      if (submissionRequestIdRef.current === reqId) {
        setIsSubmittingWorkflow(false);
      }
    }
  }, [isBackendReachable]);

  const handleDismissProposal = useCallback(() => {
    synthesisRequestIdRef.current += 1;
    submissionRequestIdRef.current += 1;
    setIsSubmittingWorkflow(false);
    setSynthesizingMessageId(null);
    setSynthesisResponse(null);
    setSynthesisError(null);
    setSubmittedWorkflowId(null);
  }, []);

  const handleSendMessage = useCallback(async () => {
    const trimmed = input.trim();
    if (!trimmed || isStreaming) return;

    if (!isBackendReachable) {
      addDraft(trimmed, activeConversation?.id, classification);
      setInput('');
      setStreamError('Backend offline. Message preserved as an unsent in-memory draft.');
      return;
    }

    setStreamError(null);
    setIsCancelled(false);
    setAmbiguousOutcome(false);

    let convId = activeConversation?.id;

    if (!convId) {
      try {
        const title = trimmed.slice(0, 30) + (trimmed.length > 30 ? '...' : '');
        const newConv = await api.createConversation(title);
        convId = newConv.id;
        activeConversationIdRef.current = newConv.id;
        streamConversationIdRef.current = newConv.id;
        onConversationCreated(newConv);
      } catch (err) {
        setStreamError(`Failed to initialize session: ${err instanceof Error ? err.message : String(err)}. Message retained in input.`);
        return;
      }
    }

    setInput('');

    const userMessage: StreamingMessage = {
      id: `local_user_${convId}_${Date.now()}`,
      content: trimmed,
      role: 'user',
      timestamp: new Date(),
      isStreaming: false,
    };
    setMessages((prev) => [...prev, userMessage]);

    const streamId = ++activeStreamIdRef.current;
    streamConversationIdRef.current = convId ?? null;
    setIsStreaming(true);
    setStreamingContent('');
    setCurrentRouting(null);

    const controller = new AbortController();
    abortControllerRef.current = controller;

    let accumulated = '';
    let finalRouting: RoutingMetadata | null = null;
    let completionSuccessful = false;

    try {
      await streamChat(
        {
          message: trimmed,
          conversation_id: convId,
          classification,
          stream: true,
        },
        {
          onMeta: (meta) => {
            if (activeConversationIdRef.current !== convId || activeStreamIdRef.current !== streamId) {
              return;
            }
            if (meta.user_message_id) {
              setMessages((prev) =>
                prev.map((m) =>
                  m.id === userMessage.id ? { ...m, id: meta.user_message_id! } : m
                )
              );
            }
            if (meta.provider && meta.model) {
              const routing: RoutingMetadata = {
                provider: meta.provider,
                model: meta.model,
                effective_classification: meta.classification || classification,
                decision_rule: meta.decision_rule,
              };
              setCurrentRouting(routing);
              finalRouting = routing;
            }
          },
          onToken: (token) => {
            accumulated += token;
            if (activeConversationIdRef.current === convId && activeStreamIdRef.current === streamId) {
              setStreamingContent(accumulated);
            }
          },
          onDone: (done) => {
            completionSuccessful = true;
            if (done.routing_metadata) {
              finalRouting = done.routing_metadata;
            }
            if (activeConversationIdRef.current === convId && activeStreamIdRef.current === streamId) {
              if (done.routing_metadata) {
                setCurrentRouting(done.routing_metadata);
              }
              const assistantMessage: StreamingMessage = {
                id: `asst_${convId}_${Date.now()}`,
                // // conversation_id: convId!,
                content: accumulated,
                role: 'assistant',
                timestamp: new Date(),
                routing_metadata: finalRouting,
                isStreaming: false,
              };
              setMessages((prev) => [...prev, assistantMessage]);
              setStreamingContent('');
            }
          },
          onError: (err) => {
            if (activeConversationIdRef.current !== convId || activeStreamIdRef.current !== streamId) {
              return;
            }
            const isNetworkInterruption =
              err.error === 'NetworkError' ||
              err.error === 'TimeoutError' ||
              !isBackendReachable ||
              (err.detail && err.detail.toLowerCase().includes('network'));

            if (isNetworkInterruption) {
              setAmbiguousOutcome(true);
              setStreamError(
                'Stream connection lost. Outcome uncertain: check conversation history before resubmitting. Automatic retry is prevented to protect against duplicate actions.'
              );
            } else {
              setStreamError(err.detail ? `${err.error}: ${err.detail}` : err.error);
            }
          },
        },
        controller.signal
      );
    } catch (err) {
      if (activeConversationIdRef.current === convId && activeStreamIdRef.current === streamId) {
        if (!controller.signal.aborted) {
          setStreamError(err instanceof Error ? err.message : String(err));
        }
      }
    } finally {
      const isCurrentStreamInstance = activeStreamIdRef.current === streamId;
      const isCurrentConv = activeConversationIdRef.current === convId;

      if (isCurrentStreamInstance) {
        setIsStreaming(false);
        streamConversationIdRef.current = null;
        if (abortControllerRef.current === controller) {
          abortControllerRef.current = null;
        }
        setStreamingContent('');
      }

      if (!completionSuccessful && isCurrentConv && isCurrentStreamInstance) {
        const cancelled = controller.signal.aborted;
        if (cancelled) {
          setIsCancelled(true);
        } else {
          setStreamError((previous) => previous || 'Response stream interrupted before completion.');
        }
        if (accumulated) {
          const partialMessage: StreamingMessage = {
            id: `asst_interrupted_${convId}_${Date.now()}`,
            // // conversation_id: convId!,
            content: `${accumulated}\n\n[${cancelled ? 'Generation stopped by user' : 'Response stream interrupted'}]`,
            role: 'assistant',
            timestamp: new Date(),
            routing_metadata: finalRouting,
            isStreaming: false,
          };
          setMessages((prev) => [...prev, partialMessage]);
        }
      }
    }
  }, [input, isStreaming, isBackendReachable, activeConversation, classification, onConversationCreated, addDraft]);

  const handleStopGeneration = useCallback(() => {
    if (abortControllerRef.current) {
      abortControllerRef.current.abort();
    }
  }, []);

  const handleKeyDown = useCallback((e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      handleSendMessage();
    }
  }, [handleSendMessage]);

  const copyToClipboard = useCallback((text: string, messageId: string) => {
    navigator.clipboard.writeText(text);
    setCopiedMessageId(messageId);
    setTimeout(() => setCopiedMessageId(null), 2000);
  }, []);

  const toggleToolExpansion = useCallback((messageId: string) => {
    setExpandedTools((prev) => {
      const next = new Set(prev);
      if (next.has(messageId)) {
        next.delete(messageId);
      } else {
        next.add(messageId);
      }
      return next;
    });
  }, []);

  const getStatusBadge = (status: string) => {
    switch (status) {
      case 'completed': return <Badge variant="success" size="sm">Completed</Badge>;
      case 'running': return <Badge variant="warning" size="sm">Running</Badge>;
      case 'pending': return <Badge variant="info" size="sm">Pending</Badge>;
      case 'failed': return <Badge variant="danger" size="sm">Failed</Badge>;
      default: return <Badge variant="neutral" size="sm">{status}</Badge>;
    }
  };

  const formatToolOutput = (output: any): string => {
    if (!output) return 'No output';
    try {
      return typeof output === 'string' ? output : JSON.stringify(output, null, 2);
    } catch {
      return 'Unable to format output';
    }
  };

  if (!isBackendReachable && messages.length === 0) {
    return (
      <div className="workspace-root" style={{ display: 'flex', flexDirection: 'column', height: '100%' }}>
        <header className="workspace-header">
          <h1 className="workspace-title">Chat</h1>
          <p className="workspace-description">AI-powered conversational interface for workflows, approvals, and system interaction.</p>
        </header>
        <main className="workspace-content" style={{ flex: 1, display: 'flex', flexDirection: 'column' }}>
          <div style={{ padding: 'var(--space-4)', backgroundColor: 'rgba(239, 68, 68, 0.15)', border: '1px solid rgba(239, 68, 68, 0.3)', borderRadius: 'var(--radius-md)', color: '#fca5a5', margin: 'var(--space-4)', display: 'flex', alignItems: 'center', gap: 'var(--space-2)' }}>
            <AlertTriangle style={{ width: 20, height: 20 }} />
            <span>Backend offline — Chat unavailable until connectivity restored.</span>
          </div>
          <div className="pio-slide-in-from-bottom" style={{ padding: 'var(--space-4) var(--space-6)', borderTop: '1px solid var(--border-subtle)', backgroundColor: 'var(--bg-surface-elevated)' }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 'var(--space-3)', gap: 'var(--space-3)' }}>
              <span style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)' }}>Shift + Enter for new line</span>
            </div>
            <div className="pio-flex pio-items-end pio-gap-3">
              <div style={{ flex: 1, minWidth: 0 }}>
                <VoiceControl
                  conversationId={activeConversation?.id}
                  onTranscription={(text) => setInput((prev) => (prev ? `${prev} ${text}` : text))}
                  onDelivered={(delivery) => { void loadConversationHistory(delivery?.conversation_id); }}
                />
                <textarea
                  className="pio-flex-1"
                  rows={1}
                  value={input}
                  onChange={(e) => setInput(e.target.value)}
                  onKeyDown={handleKeyDown}
                  placeholder="Backend is offline — type message to save as local draft..."
                  aria-label="Message input"
                  disabled={isStreaming}
                  style={{
                    width: '100%',
                    minHeight: 44,
                    maxHeight: 200,
                    padding: 'var(--space-3) var(--space-4)',
                    fontSize: 'var(--text-base)',
                    fontFamily: 'var(--font-family)',
                    lineHeight: 'var(--line-height-normal)',
                    backgroundColor: 'var(--bg-surface)',
                    border: '1px solid var(--border-default)',
                    borderRadius: 'var(--radius-lg)',
                    color: 'var(--text-primary)',
                    resize: 'none',
                    transition: 'border-color var(--transition-fast), box-shadow var(--transition-fast)',
                    outline: 'none',
                  }}
                  onFocus={(e) => {
                    e.target.style.borderColor = 'var(--border-focus)';
                    e.target.style.boxShadow = '0 0 0 2px rgba(124, 141, 240, 0.2)';
                  }}
                  onBlur={(e) => {
                    e.target.style.borderColor = 'var(--border-default)';
                    e.target.style.boxShadow = 'none';
                  }}
                />
              </div>
              <div
                onClick={handleSendMessage}
                style={{ display: 'inline-flex' }}
              >
                <Button
                  variant="secondary"
                  size="md"
                  onClick={handleSendMessage}
                  disabled={isStreaming}
                  aria-label="Save as draft"
                  style={{ minWidth: 44, height: 44, padding: 'var(--space-2)', flexShrink: 0 }}
                  className="pio-tap-feedback"
                >
                  <FileText style={{ width: 20, height: 20 }} />
                </Button>
              </div>
            </div>
          </div>
        </main>
      </div>
    );
  }

  return (
    <div className="workspace-root" style={{ display: 'flex', flexDirection: 'column', height: '100%' }}>
      <header className="workspace-header">
        <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 'var(--space-4)', flexWrap: 'wrap' }}>
          <div>
            <h1 className="workspace-title">Chat</h1>
            <p className="workspace-description">AI-powered conversational interface for workflows, approvals, and system interaction.</p>
          </div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-3)' }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)' }}>
              <Shield style={{ width: 16, height: 16, color: 'var(--text-muted)' }} />
              <label htmlFor="classification-select" style={{ fontSize: 'var(--text-sm)', color: 'var(--text-secondary)' }}>
                Data:
              </label>
              <select
                id="classification-select"
                value={classification}
                onChange={(e) => onClassificationChange(e.target.value as DataClassification)}
                style={{
                  backgroundColor: 'var(--bg-surface-elevated)',
                  color: 'var(--text-primary)',
                  border: '1px solid var(--border-default)',
                  borderRadius: 'var(--radius-sm)',
                  padding: 'var(--space-1) var(--space-2)',
                  fontSize: 'var(--text-sm)',
                  cursor: 'pointer',
                  minWidth: 200,
                }}
              >
                <option value="PUBLIC">PUBLIC (Cloud Eligible)</option>
                <option value="INTERNAL">INTERNAL (Local Only)</option>
                <option value="SENSITIVE">SENSITIVE (Strict Local)</option>
                <option value="SECRET">SECRET (Zero Cloud Egress)</option>
              </select>
            </div>

            {currentRouting && (
              <div
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 'var(--space-2)',
                  fontSize: 'var(--text-xs)',
                  color: 'var(--text-secondary)',
                  backgroundColor: 'var(--bg-surface-elevated)',
                  padding: 'var(--space-1) var(--space-2)',
                  borderRadius: 'var(--radius-sm)',
                  border: '1px solid var(--border-subtle)',
                  fontFamily: 'var(--font-mono)',
                }}
              >
                <Cpu style={{ width: 12, height: 12, color: 'var(--primary)' }} />
                <span>{currentRouting.model}</span>
                <span style={{ color: 'var(--text-muted)' }}>•</span>
                <Badge variant={currentRouting.effective_classification.toLowerCase() as any} size="sm">
                  {currentRouting.effective_classification}
                </Badge>
              </div>
            )}
          </div>
        </div>
      </header>

      <main className="workspace-content" style={{ flex: 1, display: 'flex', flexDirection: 'column', overflow: 'hidden' }}>
        <div
          ref={scrollRevealRef}
          className="pio-fade-in"
          style={{ flex: 1, overflow: 'auto', padding: 'var(--space-4) var(--space-6)', display: 'flex', flexDirection: 'column', gap: 'var(--space-4)' }}
          role="log"
          aria-live="polite"
          aria-label="Conversation"
        >
          {loadingHistory && (
            <div style={{ display: 'flex', justifyContent: 'center', padding: 'var(--space-4)', color: 'var(--text-muted)' }}>
              <Loader2 className="pio-spinner" style={{ width: 20, height: 20, marginRight: 'var(--space-2)' }} />
              Loading conversation history...
            </div>
          )}

          {messages.length === 0 && !loadingHistory && (
            <EmptyState
              icon={<Sparkles style={{ width: 48, height: 48, color: 'var(--primary)', opacity: 0.8 }} />}
              title="Start a conversation"
              description="Ask questions, run workflows, or request system information. The assistant can help with approvals, memory queries, and operational tasks."
              action={{ label: 'View History', onClick: () => {} }}
            />
          )}

          {messages.map((msg, index) => (
            <MessageBubble
              key={msg.id}
              message={msg}
              index={index}
              onCopy={copyToClipboard}
              copied={copiedMessageId === msg.id}
              expanded={expandedTools.has(msg.id)}
              onToggleExpand={() => toggleToolExpansion(msg.id)}
              formatToolOutput={formatToolOutput}
              getStatusBadge={getStatusBadge}
              onPlanWorkflow={handlePlanWorkflow}
            />
          ))}

          {isStreaming && (
            <MessageBubble
              message={{
                id: 'streaming',
                content: streamingContent || 'Thinking...',
                role: 'assistant',
                timestamp: new Date(),
                isStreaming: true,
                routing_metadata: currentRouting,
              }}
              index={messages.length}
              onCopy={() => {}}
              copied={false}
              expanded={false}
              onToggleExpand={() => {}}
              formatToolOutput={formatToolOutput}
              getStatusBadge={getStatusBadge}
            />
          )}

          {isCancelled && !isStreaming && (
            <div className="pio-slide-in-from-bottom" style={{ padding: 'var(--space-3) var(--space-4)', color: 'var(--text-muted)', fontSize: 'var(--text-sm)', textAlign: 'center', borderTop: '1px solid var(--border-subtle)', backgroundColor: 'var(--bg-surface-elevated)', borderRadius: 'var(--radius-md)', margin: '0 var(--space-6)' }}>
              Generation stopped by operator.
            </div>
          )}

          {streamError && (
            <Banner
              type="danger"
              title="Error"
              message={streamError}
              className="mx-4"
            />
          )}

          {ambiguousOutcome && (
            <Banner
              type="warning"
              title="Outcome Uncertain"
              message="Outcome uncertain: verify history before repeating your instruction."
              action={{ label: 'Inspect History', onClick: () => loadConversationHistory(activeConversation?.id) }}
              className="mx-4"
            />
          )}

          <div ref={messagesEndRef} />
        </div>

        {drafts.length > 0 && (
          <div
            className="pio-slide-in-from-bottom"
            style={{ padding: 'var(--space-3) var(--space-6)', borderTop: '1px solid var(--border-subtle)', backgroundColor: 'var(--bg-surface-elevated)' }}
            role="region"
            aria-label="In-memory draft outbox"
          >
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 'var(--space-3)' }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)' }}>
                <FileText style={{ width: 16, height: 16, color: 'var(--info)' }} />
                <span style={{ fontWeight: 600, fontSize: 'var(--text-sm)', color: 'var(--text-primary)' }}>
                  In-Memory Drafts ({drafts.length}) — Not Transmitted
                </span>
              </div>
              <span style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)' }}>Memory-only, never auto-sent</span>
            </div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-2)', maxHeight: 130, overflowY: 'auto' }}>
              {drafts.map((d) => (
                <div
                  key={d.id}
                  className="pio-flex pio-items-center pio-justify-between pio-gap-3 pio-p-3"
                  style={{ backgroundColor: 'var(--bg-surface)', border: '1px solid var(--border-subtle)', borderRadius: 'var(--radius-md)' }}
                >
                  <span className="pio-flex-1 pio-truncate pio-text-sm" style={{ color: 'var(--text-secondary)' }}>{d.text}</span>
                  <div className="pio-flex pio-items-center pio-gap-2">
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => { setInput(d.text); removeDraft(d.id); }}
                      aria-label="Load draft into editor"
                    >
                      <Edit3 style={{ width: 14, height: 14, marginRight: 'var(--space-1)' }} />
                      Edit
                    </Button>
                    <Button
                      variant="primary"
                      size="sm"
                      disabled={!isBackendReachable || isStreaming}
                      onClick={() => { removeDraft(d.id); setInput(d.text); }}
                      aria-label={isBackendReachable ? 'Stage draft to send' : 'Backend offline — cannot send'}
                    >
                      <ArrowUpRight style={{ width: 14, height: 14, marginRight: 'var(--space-1)' }} />
                      Stage
                    </Button>
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => removeDraft(d.id)}
                      style={{ color: 'var(--danger)' }}
                      aria-label="Discard draft"
                    >
                      <Trash2 style={{ width: 14, height: 14 }} />
                    </Button>
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}

        {(_synthesizingMessageId !== null && !synthesisResponse && !synthesisError) && (
          <div
            className="pio-slide-in-from-bottom"
            style={{ padding: 'var(--space-4) var(--space-6)', borderTop: '1px solid var(--border-subtle)', backgroundColor: 'var(--bg-surface-elevated)' }}
            role="region"
            aria-label="Workflow planning"
            data-testid="workflow-planning-card"
          >
            <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-3)' }}>
              <Loader2 className="pio-spinner" style={{ width: 20, height: 20, color: 'var(--primary)' }} />
              <span style={{ fontWeight: 500, color: 'var(--text-primary)' }}>Planning workflow...</span>
            </div>
          </div>
        )}

        {(synthesisResponse || synthesisError || submittedWorkflowId) && (
          <div
            className="pio-slide-in-from-bottom"
            style={{ padding: 'var(--space-4) var(--space-6)', borderTop: '1px solid var(--border-subtle)', backgroundColor: 'var(--bg-surface-elevated)' }}
            role="region"
            aria-label="Workflow proposal"
            data-testid="workflow-proposal-card"
          >
            {synthesisError && (
              <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', color: 'var(--danger)', fontSize: 'var(--text-sm)', gap: 'var(--space-2)' }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)' }}>
                  <AlertTriangle style={{ width: 16, height: 16, flexShrink: 0 }} />
                  <span>{synthesisError}</span>
                </div>
                <Button variant="ghost" size="sm" onClick={handleDismissProposal} aria-label="Close">
                  <X style={{ width: 14, height: 14 }} />
                </Button>
              </div>
            )}

            {submittedWorkflowId && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-3)' }}>
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)', color: 'var(--success)' }}>
                    <CheckCircle style={{ width: 18, height: 18 }} />
                    <span style={{ fontWeight: 600, fontSize: 'var(--text-base)' }}>Workflow Submitted Successfully</span>
                  </div>
                  <Button variant="ghost" size="sm" onClick={handleDismissProposal} aria-label="Close">
                    <X style={{ width: 14, height: 14 }} />
                  </Button>
                </div>
                <p style={{ fontSize: 'var(--text-sm)', color: 'var(--text-secondary)' }}>
                  Registered pending workflow run <code>{submittedWorkflowId}</code>. Execution is separate and explicit: switch to the <strong>Workflows</strong> tab to inspect steps, approve consequential actions, and advance execution.
                </p>
                <div style={{ display: 'flex', justifyContent: 'flex-end', marginTop: 'var(--space-2)' }}>
                  <Button variant="secondary" size="sm" onClick={handleDismissProposal}>Done</Button>
                </div>
              </div>
            )}

            {synthesisResponse && !submittedWorkflowId && (
              <div>
                {synthesisResponse.status === 'needs_clarification' && (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-3)' }}>
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)', color: 'var(--warning)' }}>
                        <HelpCircle style={{ width: 18, height: 18 }} />
                        <span style={{ fontWeight: 600, fontSize: 'var(--text-base)' }}>Clarification Required</span>
                      </div>
                      <Button variant="ghost" size="sm" onClick={handleDismissProposal} aria-label="Close">
                        <X style={{ width: 14, height: 14 }} />
                      </Button>
                    </div>
                    <p style={{ fontSize: 'var(--text-sm)', color: 'var(--text-primary)', fontWeight: 500 }}>{synthesisResponse.clarification_question}</p>
                    {synthesisResponse.explanation && <p style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)' }}>{synthesisResponse.explanation}</p>}
                    <div style={{ display: 'flex', justifyContent: 'flex-end', marginTop: 'var(--space-2)' }}>
                      <Button variant="secondary" size="sm" onClick={handleDismissProposal}>Dismiss</Button>
                    </div>
                  </div>
                )}

                {synthesisResponse.status === 'unsupported' && (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-3)' }}>
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)', color: 'var(--danger)' }}>
                        <AlertTriangle style={{ width: 18, height: 18 }} />
                        <span style={{ fontWeight: 600, fontSize: 'var(--text-base)' }}>Workflow Unsupported</span>
                      </div>
                      <Button variant="ghost" size="sm" onClick={handleDismissProposal} aria-label="Close">
                        <X style={{ width: 14, height: 14 }} />
                      </Button>
                    </div>
                    <p style={{ fontSize: 'var(--text-sm)', color: 'var(--text-secondary)' }}>
                      {synthesisResponse.explanation || 'This request cannot be fulfilled by registered capabilities or exceeds system safety boundaries.'}
                    </p>
                    <div style={{ display: 'flex', justifyContent: 'flex-end', marginTop: 'var(--space-2)' }}>
                      <Button variant="secondary" size="sm" onClick={handleDismissProposal}>Dismiss</Button>
                    </div>
                  </div>
                )}


                {synthesisResponse.status === 'ready' && synthesisResponse.workflow_proposal && (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-4)' }}>
                    <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 'var(--space-4)' }}>
                      <div style={{ flex: 1, minWidth: 0 }}>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)', flexWrap: 'wrap' }}>
                          <Layers style={{ width: 18, height: 18, color: 'var(--primary)' }} />
                          <span style={{ fontWeight: 600, fontSize: 'var(--text-lg)', color: 'var(--text-primary)', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
                            {synthesisResponse.workflow_proposal.name}
                          </span>
                          <Badge variant={synthesisResponse.effective_classification.toLowerCase() as any} size="sm">
                            {synthesisResponse.effective_classification}
                          </Badge>
                        </div>
                        <div style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)', marginTop: 'var(--space-1)' }}>
                          Synthesized via {synthesisResponse.selected_profile} ({synthesisResponse.provider}/{synthesisResponse.model_name}) • {synthesisResponse.step_details.length} steps
                        </div>
                      </div>
                      <Button variant="ghost" size="sm" onClick={handleDismissProposal} aria-label="Close">
                        <X style={{ width: 14, height: 14 }} />
                      </Button>
                    </div>


                    {synthesisResponse.explanation && (
                      <p style={{ fontSize: 'var(--text-sm)', color: 'var(--text-secondary)', lineHeight: 'var(--line-height-relaxed)' }}>
                        {synthesisResponse.explanation}
                      </p>
                    )}

                    <Card>
                      <h4 style={{ fontSize: 'var(--text-xs)', fontWeight: 600, color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.05em', marginBottom: 'var(--space-3)' }}>
                        Steps ({synthesisResponse.step_details.length})
                      </h4>
                      <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-3)' }}>
                        {synthesisResponse.step_details.map((step, idx) => (
                          <div
                            key={step.step_key}
                            style={{
                              padding: 'var(--space-3)',
                              backgroundColor: 'var(--bg-surface)',
                              border: '1px solid var(--border-subtle)',
                              borderRadius: 'var(--radius-md)',
                            }}
                          >
                            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 'var(--space-3)', marginBottom: 'var(--space-2)', flexWrap: 'wrap' }}>
                              <span style={{ fontWeight: 600, fontSize: 'var(--text-sm)', color: 'var(--text-primary)' }}>
                                {idx + 1}. {step.step_key} <span style={{ fontWeight: 400, color: 'var(--text-muted)', fontFamily: 'var(--font-mono)' }}>({step.capability_id})</span>
                              </span>
                              <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)' }}>
                                <Badge
                                  variant={step.risk_tier === 'HIGH' ? 'danger' : step.risk_tier === 'MEDIUM' ? 'warning' : 'success'}
                                  size="sm"
                                >
                                  {step.risk_tier}
                                </Badge>
                                {step.consequential && (
                                  <Badge variant="warning" size="sm">Consequential</Badge>
                                )}
                              </div>
                            </div>
                            <p style={{ fontSize: 'var(--text-xs)', color: 'var(--text-secondary)', marginBottom: 'var(--space-2)' }}>
                              {step.capability_description}
                            </p>
                            {step.dependencies.length > 0 && (
                              <p style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)', fontFamily: 'var(--font-mono)' }}>
                                Depends on: {step.dependencies.join(', ')}
                              </p>
                            )}
                          </div>
                        ))}
                      </div>
                    </Card>


                    <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 'var(--space-2)' }}>
                      <Button
                        variant="secondary"
                        size="sm"
                        onClick={handleDismissProposal}
                        disabled={isSubmittingWorkflow}
                      >
                        Discard
                      </Button>
                      <Button
                        variant="primary"
                        size="sm"
                        onClick={() => handleSubmitWorkflow(synthesisResponse.workflow_proposal!)}
                        disabled={isSubmittingWorkflow || !isBackendReachable}
                      >
                        {isSubmittingWorkflow ? 'Submitting...' : 'Submit Workflow'}
                      </Button>
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>
        )}

        <div className="pio-slide-in-from-bottom" style={{ padding: 'var(--space-4) var(--space-6)', borderTop: '1px solid var(--border-subtle)', backgroundColor: 'var(--bg-surface-elevated)' }}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 'var(--space-3)', gap: 'var(--space-3)' }}>
            <span style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)' }}>Shift + Enter for new line</span>
            {isStreaming && (
              <Button
                variant="secondary"
                size="sm"
                onClick={handleStopGeneration}
                className="pio-tap-feedback"
              >
                <Square style={{ width: 14, height: 14, marginRight: 'var(--space-1)', color: 'var(--danger)' }} />
                Stop Generation
              </Button>
            )}
          </div>

          <div className="pio-flex pio-items-end pio-gap-3">
            <div style={{ flex: 1, minWidth: 0 }}>
              <VoiceControl
                conversationId={activeConversation?.id}
                onTranscription={(text) => setInput((prev) => (prev ? `${prev} ${text}` : text))}
                onDelivered={(delivery) => { void loadConversationHistory(delivery?.conversation_id); }}
              />

              <textarea
                className="pio-flex-1"
                rows={1}
                value={input}
                onChange={(e) => setInput(e.target.value)}
                onKeyDown={handleKeyDown}
                placeholder={
                  !isBackendReachable
                    ? 'Backend is offline — type message to save as local draft...'
                    : 'Type your message or instruction to PICO...'
                }
                aria-label="Message input"
                disabled={isStreaming}
                style={{
                  width: '100%',
                  minHeight: 44,
                  maxHeight: 200,
                  padding: 'var(--space-3) var(--space-4)',
                  fontSize: 'var(--text-base)',
                  fontFamily: 'var(--font-family)',
                  lineHeight: 'var(--line-height-normal)',
                  backgroundColor: 'var(--bg-surface)',
                  border: '1px solid var(--border-default)',
                  borderRadius: 'var(--radius-lg)',
                  color: 'var(--text-primary)',
                  resize: 'none',
                  transition: 'border-color var(--transition-fast), box-shadow var(--transition-fast)',
                  outline: 'none',
                }}
                onFocus={(e) => {
                  e.target.style.borderColor = 'var(--border-focus)';
                  e.target.style.boxShadow = '0 0 0 2px rgba(124, 141, 240, 0.2)';
                }}
                onBlur={(e) => {
                  e.target.style.borderColor = 'var(--border-default)';
                  e.target.style.boxShadow = 'none';
                }}
              />
            </div>
            <Button
              variant={!isBackendReachable ? 'secondary' : 'primary'}
              size="md"
              onClick={handleSendMessage}
              disabled={!input.trim() || isStreaming}
              aria-label={!isBackendReachable ? 'Save as draft' : 'Send message'}
              style={{ minWidth: 44, height: 44, padding: 'var(--space-2)', flexShrink: 0 }}
              className="pio-tap-feedback"
            >
              {!isBackendReachable ? (
                <FileText style={{ width: 20, height: 20 }} />
              ) : (
                <Send style={{ width: 20, height: 20 }} />
              )}
            </Button>
          </div>
        </div>
      </main>
    </div>
  );
};


// Message Bubble Component
interface MessageBubbleProps {
  message: StreamingMessage;
  index: number;
  onCopy: (text: string, messageId: string) => void;
  copied: boolean;
  expanded: boolean;
  onToggleExpand: () => void;
  formatToolOutput: (output: any) => string;
  getStatusBadge: (status: string) => React.ReactElement;
  onPlanWorkflow?: (msg: StreamingMessage) => void;
}

const MessageBubble: React.FC<MessageBubbleProps> = ({
  message,
  index,
  onCopy,
  copied,
  expanded,
  onToggleExpand,
  formatToolOutput,
  getStatusBadge,
  onPlanWorkflow,
}) => {
  const avatarIcon = message.role === 'user' ? (
    <User style={{ width: 20, height: 20 }} />
  ) : (
    <Bot style={{ width: 20, height: 20 }} />
  );

  const roleLabel = message.role === 'user' ? 'You' : 'PICO';
  const alignSelf = message.role === 'user' ? 'flex-end' : 'flex-start';
  const bgColor = message.role === 'user' ? 'var(--primary-subtle)' : 'var(--bg-surface-elevated)';
  const borderColor = message.role === 'user' ? 'var(--primary)' : 'var(--border-subtle)';
  const textColor = 'var(--text-primary)';

  return (
    <div
      className={`pio-fade-in pio-stagger-children ${message.isStreaming ? "motion-safe" : ""}`}
      style={{
        display: 'flex',
        flexDirection: 'column',
        alignSelf,
        maxWidth: '85%',
        gap: 'var(--space-2)',
        animationDelay: `${index * 30}ms`,
      }}
    >
      <div
        style={{
          display: 'flex',
          gap: 'var(--space-3)',
          alignItems: 'flex-start',
          flexDirection: message.role === 'user' ? 'row-reverse' : 'row',
        }}
      >
        <div
          style={{
            flexShrink: 0,
            width: 32,
            height: 32,
            borderRadius: 'var(--radius-full)',
            backgroundColor: message.role === 'user' ? 'var(--primary)' : 'var(--bg-surface-hover)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            color: message.role === 'user' ? 'var(--text-inverse)' : 'var(--primary)',
            border: `1px solid ${borderColor}`,
          }}
        >
          {avatarIcon}
        </div>
        <div style={{ flex: 1, minWidth: 0, display: 'flex', flexDirection: 'column', gap: 'var(--space-1)' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)' }}>
            <span style={{ fontWeight: 600, fontSize: 'var(--text-sm)', color: 'var(--text-secondary)' }}>
              {roleLabel}
            </span>
            <span style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)', fontFamily: 'var(--font-mono)' }}>
              {message.timestamp.toLocaleTimeString()}
            </span>
            {message.isStreaming && (
              <span style={{ fontSize: 'var(--text-xs)', color: 'var(--primary)', display: 'flex', alignItems: 'center', gap: 'var(--space-1)' }}>
                <Loader2 className='pio-spinner' style={{ width: 12, height: 12 }} />
                Streaming
              </span>
            )}
            {message.routing_metadata && !message.isStreaming && (
              <>
                <Badge variant={message.routing_metadata.effective_classification.toLowerCase() as any} size='sm'>
                  {message.routing_metadata.effective_classification}
                </Badge>
                <span style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)', fontFamily: 'var(--font-mono)', marginLeft: 'var(--space-1)' }}>
                  {message.routing_metadata.model}
                </span>
              </>
            )}
          </div>
          <div
            className="message-content"
            style={{
              padding: 'var(--space-3) var(--space-4)',
              backgroundColor: bgColor,
              border: `1px solid ${borderColor}`,
              borderRadius: message.role === 'user'
                ? 'var(--radius-lg) var(--radius-lg) var(--radius-sm) var(--radius-lg)'
                : 'var(--radius-lg) var(--radius-lg) var(--radius-lg) var(--radius-sm)',
              color: textColor,
              lineHeight: 'var(--line-height-relaxed)',
              fontSize: 'var(--text-base)',
              whiteSpace: 'pre-wrap',
              wordWrap: 'break-word',
            }}
          >
            {message.content || <span style={{ color: 'var(--text-muted)' }}>...</span>}
          </div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)', marginTop: 'var(--space-1)' }}>
            <Button
              variant='ghost'
              size='sm'
              onClick={() => onCopy(message.content, message.id)}
              aria-label={copied ? 'Copied' : 'Copy message'}
            >
              {copied ? <CheckCircle style={{ width: 14, height: 14 }} /> : <Copy style={{ width: 14, height: 14 }} />}
              <span>{copied ? 'Copied' : 'Copy'}</span>
            </Button>
            {message.toolExecutions && message.toolExecutions.length > 0 && (
              <Button
                variant='ghost'
                size='sm'
                onClick={onToggleExpand}
                aria-expanded={expanded}
                aria-controls={`tools-${message.id}`}
              >
                <Layers style={{ width: 14, height: 14, marginRight: 'var(--space-1)' }} />
                Tools ({message.toolExecutions.length})
              </Button>
            )}
            {message.role === 'user' && !message.isStreaming && !message.toolExecutions?.length && onPlanWorkflow && (
              <Button
                variant="ghost"
                size="sm"
                onClick={() => onPlanWorkflow(message)}
                aria-label={`Plan request ${message.id} as workflow`}
              >
                <GitFork style={{ width: 14, height: 14, marginRight: 'var(--space-1)' }} />
                Plan as Workflow
              </Button>
            )}
          </div>

          {message.toolExecutions && message.toolExecutions.length > 0 && expanded && (
            <div
              id={'tools-' + message.id}
              style={{
                width: '100%',
                marginTop: 'var(--space-2)',
                padding: 'var(--space-3)',
                backgroundColor: 'var(--bg-surface-hover)',
                border: '1px solid var(--border-subtle)',
                borderRadius: 'var(--radius-md)',
                overflow: 'hidden',
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 'var(--space-3)' }}>
                <h4 style={{ fontSize: 'var(--text-xs)', fontWeight: 600, textTransform: 'uppercase', letterSpacing: '0.05em', color: 'var(--text-muted)' }}>
                  Tool Executions
                </h4>
                <Button
                  variant='ghost'
                  size='sm'
                  onClick={onToggleExpand}
                  aria-label='Collapse tool executions'
                >
                  <ChevronUp style={{ width: 14, height: 14 }} />
                </Button>
              </div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--space-3)' }}>
                {message.toolExecutions.map((exec, execIdx) => (
                  <Card key={`${exec.capability_id}-${execIdx}`} elevated interactive={false}>
                    <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 'var(--space-3)', marginBottom: 'var(--space-2)' }}>
                      <div style={{ flex: 1, minWidth: 0 }}>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 'var(--space-2)', marginBottom: 'var(--space-1)' }}>
                          <span style={{ fontWeight: 600, fontSize: 'var(--text-sm)', color: 'var(--text-primary)', fontFamily: 'var(--font-mono)' }}>
                            {exec.capability_id}
                          </span>
                          {getStatusBadge(exec.status)}
                        </div>
                        <span style={{ fontSize: 'var(--text-xs)', color: 'var(--text-muted)', fontFamily: 'var(--font-mono)' }}>
                          {exec.capability_id.slice(0, 12)}...
                        </span>
                      </div>
                    </div>
                    {exec.input_data && (
                      <div style={{ marginBottom: 'var(--space-2)' }}>
                        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 'var(--space-1)' }}>
                          <span style={{ fontSize: 'var(--text-xs)', fontWeight: 600, color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.05em' }}>Input</span>
                          <Button
                            variant='ghost'
                            size='sm'
                            onClick={() => onCopy(typeof exec.input_data === 'string' ? exec.input_data : JSON.stringify(exec.input_data, null, 2), message.id + '-input-' + execIdx)}
                            aria-label='Copy input'
                          >
                            <Copy style={{ width: 12, height: 12 }} />
                          </Button>
                        </div>
                        <pre style={{
                          fontSize: 'var(--text-xs)',
                          fontFamily: 'var(--font-mono)',
                          backgroundColor: 'var(--bg-surface)',
                          padding: 'var(--space-2)',
                          borderRadius: 'var(--radius-sm)',
                          overflow: 'auto',
                          maxHeight: 200,
                          color: 'var(--text-secondary)',
                          whiteSpace: 'pre-wrap',
                          wordWrap: 'break-word',
                        }}>
                          {typeof exec.input_data === 'string' ? exec.input_data : JSON.stringify(exec.input_data, null, 2)}
                        </pre>
                      </div>
                    )}
                    {exec.output_data && (
                      <div>
                        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 'var(--space-1)' }}>
                          <span style={{ fontSize: 'var(--text-xs)', fontWeight: 600, color: 'var(--text-muted)', textTransform: 'uppercase', letterSpacing: '0.05em' }}>Output</span>
                          <Button
                            variant='ghost'
                            size='sm'
                            onClick={() => onCopy(formatToolOutput(exec.output_data), message.id + '-output-' + execIdx)}
                            aria-label='Copy output'
                          >
                            <Copy style={{ width: 12, height: 12 }} />
                          </Button>
                        </div>
                        <pre style={{
                          fontSize: 'var(--text-xs)',
                          fontFamily: 'var(--font-mono)',
                          backgroundColor: 'var(--bg-surface)',
                          padding: 'var(--space-2)',
                          borderRadius: 'var(--radius-sm)',
                          overflow: 'auto',
                          maxHeight: 300,
                          color: 'var(--text-secondary)',
                          whiteSpace: 'pre-wrap',
                          wordWrap: 'break-word',
                        }}>
                          {formatToolOutput(exec.output_data)}
                        </pre>
                      </div>
                    )}
                    {exec.error && (
                      <div style={{ marginTop: 'var(--space-2)', padding: 'var(--space-2)', backgroundColor: 'var(--danger-subtle)', border: '1px solid rgba(239, 68, 68, 0.3)', borderRadius: 'var(--radius-sm)', color: 'var(--danger)' }}>
                        <AlertTriangle style={{ width: 14, height: 14, marginRight: 'var(--space-1)', verticalAlign: 'middle' }} />
                        <span>{exec.error}</span>
                      </div>
                    )}
                  </Card>
                ))}
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
};

export default ChatPanel;
