import React, { useState, useEffect, useCallback } from 'react';
import { invoke, isTauri } from '@tauri-apps/api/core';
import { listen } from '@tauri-apps/api/event';
import { api } from './api/client';
import { Conversation, DataClassification, OperatorSessionState } from './types';
import { ConnectivityProvider } from './context/ConnectivityContext';
import { AppLayout, AppTab } from './components/layout/AppLayout';
import { Overview } from './components/overview/Overview';
import { ChatPanel } from './components/chat/ChatPanel';
import { WorkflowTimeline } from './components/workflows/WorkflowTimeline';
import { ApprovalInbox } from './components/approvals/ApprovalInbox';
import { MemoryInspector } from './components/memory/MemoryInspector';
import { SystemStatus } from './components/status/SystemStatus';
import { PairingModal } from './components/operator/PairingModal';
import { CompanionStateMachine, StateRecord } from './companion/stateMachine';

export const App: React.FC = () => {
  const [currentTab, setCurrentTab] = useState<AppTab>('chat');
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [activeConversation, setActiveConversation] = useState<Conversation | null>(null);
  const [classification, setClassification] = useState<DataClassification>('INTERNAL');
  const [sessionState, setSessionState] = useState<OperatorSessionState>({ paired: false });
  const [pendingApprovalsCount, setPendingApprovalsCount] = useState(0);
  const [isPairingModalOpen, setIsPairingModalOpen] = useState(false);

  // P11.2.3 Expressive Companion Presence & State Machine
  const [companionStateMachine] = useState(() => new CompanionStateMachine('offline', 'Initial Core connection pending'));
  const [companionStateRecord, setCompanionStateRecord] = useState<StateRecord>(() => companionStateMachine.getState());
  const [isCompactMode, setIsCompactMode] = useState(false);
  const [isRefreshingHealth, setIsRefreshingHealth] = useState(false);
  const [trayDesktopNotice, setTrayDesktopNotice] = useState<{
    kind: 'explanation' | 'error';
    summary?: string;
    message: string;
    uncertainty?: string;
  } | null>(null);

  const applyNativeDesktopResult = useCallback((raw: unknown) => {
    if (!raw || typeof raw !== 'object') {
      return;
    }
    const record = raw as Record<string, unknown>;
    if (typeof record.Err === 'string') {
      setTrayDesktopNotice({
        kind: 'error',
        message: record.Err,
      });
      return;
    }
    if (typeof record.Ok === 'string') {
      try {
        const parsed = JSON.parse(record.Ok) as Record<string, unknown>;
        setTrayDesktopNotice({
          kind: 'explanation',
          summary: typeof parsed.observation_summary === 'string' ? parsed.observation_summary : undefined,
          message: typeof parsed.explanation === 'string' ? parsed.explanation : record.Ok,
          uncertainty: typeof parsed.uncertainty_note === 'string' ? parsed.uncertainty_note : undefined,
        });
      } catch {
        setTrayDesktopNotice({
          kind: 'explanation',
          message: record.Ok,
        });
      }
    }
  }, []);

  // Subscribe to companion state changes
  useEffect(() => {
    return companionStateMachine.subscribe(setCompanionStateRecord);
  }, [companionStateMachine]);

  const pollHealth = useCallback(async () => {
    const seq = companionStateMachine.nextSequence();
    try {
      setIsRefreshingHealth(true);
      const health = await api.getHealth();
      companionStateMachine.handleHealthResponse(true, health.status, undefined, seq);
    } catch (err: any) {
      companionStateMachine.handleHealthResponse(false, undefined, err?.message || 'Backend offline', seq);
    } finally {
      setIsRefreshingHealth(false);
    }
  }, [companionStateMachine]);

  // Initialize data on mount
  useEffect(() => {
    // 1. Initial health check
    pollHealth();
    const healthInterval = setInterval(pollHealth, 8000);

    // 2. Check operator session status
    api
      .getOperatorSession()
      .then(setSessionState)
      .catch(() => setSessionState({ paired: false }));

    // 3. Fetch conversations
    api
      .listConversations()
      .then((items) => {
        setConversations(items);
        if (items.length > 0 && !activeConversation) {
          setActiveConversation(items[0]);
        }
      })
      .catch(() => {});

    // 4. Check pending approvals count
    const checkApprovals = () => {
      api
        .listExecutions('awaiting_approval', 50)
        .then((items) => {
          const count = Array.isArray(items) ? items.length : items.total;
          setPendingApprovalsCount(count);
        })
        .catch(() => {});
    };
    checkApprovals();
    const interval = setInterval(checkApprovals, 10000);
    return () => {
      clearInterval(interval);
      clearInterval(healthInterval);
    };
  }, [pollHealth]);

  // Retrieve retained tray desktop observation result/error and subscribe to live updates
  useEffect(() => {
    if (!isTauri()) {
      return;
    }
    let cancelled = false;
    invoke<unknown>('pico_get_last_desktop_explanation')
      .then((res) => {
        if (!cancelled && res != null) {
          applyNativeDesktopResult(res);
        }
      })
      .catch(() => {});

    let unlistenExplain: (() => void) | undefined;
    let unlistenCancel: (() => void) | undefined;
    listen<unknown>('pico://desktop-explanation', (event) => {
      applyNativeDesktopResult(event.payload);
    })
      .then((fn) => {
        if (cancelled) fn();
        else unlistenExplain = fn;
      })
      .catch(() => {});

    listen<unknown>('pico://desktop-observation-cancelled', (event) => {
      if (event.payload && typeof event.payload === 'object' && 'Err' in event.payload) {
        applyNativeDesktopResult(event.payload);
      }
    })
      .then((fn) => {
        if (cancelled) fn();
        else unlistenCancel = fn;
      })
      .catch(() => {});

    return () => {
      cancelled = true;
      if (unlistenExplain) unlistenExplain();
      if (unlistenCancel) unlistenCancel();
    };
  }, [applyNativeDesktopResult]);

  const handleNewConversation = () => {
    setActiveConversation(null);
    setCurrentTab('chat');
  };

  const handleConversationCreated = (conv: Conversation) => {
    setConversations((prev) => [conv, ...prev]);
    setActiveConversation(conv);
  };

  const handleReconnected = React.useCallback(() => {
    // Re-verify health and operator session immediately upon confirmed backend recovery
    pollHealth();
    api
      .getOperatorSession()
      .then(setSessionState)
      .catch(() => setSessionState({ paired: false }));

    // Refresh pending approvals
    api
      .listExecutions('awaiting_approval', 50)
      .then((res: any) => {
        const count = Array.isArray(res) ? res.length : (res?.total ?? res?.items?.length ?? 0);
        setPendingApprovalsCount(count);
      })
      .catch(() => {});
  }, [pollHealth]);

  return (
    <ConnectivityProvider onReconnected={handleReconnected}>
      <a href="#main-content" className="skip-to-content">
        Skip to main content
      </a>
      {trayDesktopNotice && (
        <div
          role={trayDesktopNotice.kind === 'error' ? 'alert' : 'status'}
          aria-live="polite"
          data-testid="tray-desktop-explanation-banner"
          style={{
            padding: '0.75rem 1rem',
            borderBottom: '1px solid var(--border-subtle, #334155)',
            background: trayDesktopNotice.kind === 'error' ? 'rgba(185, 28, 28, 0.14)' : 'rgba(14, 165, 233, 0.12)',
            display: 'flex',
            justifyContent: 'space-between',
            alignItems: 'flex-start',
            gap: '1rem',
          }}
        >
          <div>
            <strong>
              {trayDesktopNotice.kind === 'error' ? 'Desktop Observation Notice' : 'Active Window Explanation'}
            </strong>
            {trayDesktopNotice.summary && <div style={{ fontSize: '0.85rem', opacity: 0.85 }}>{trayDesktopNotice.summary}</div>}
            <div style={{ marginTop: '0.25rem' }}>{trayDesktopNotice.message}</div>
            {trayDesktopNotice.uncertainty && (
              <div style={{ fontSize: '0.8rem', opacity: 0.75, marginTop: '0.25rem' }}>
                {trayDesktopNotice.uncertainty}
              </div>
            )}
          </div>
          <button
            type="button"
            onClick={() => {
              setTrayDesktopNotice(null);
              if (isTauri()) {
                invoke('pico_clear_last_desktop_explanation').catch(() => {});
              }
            }}
          >
            Dismiss
          </button>
        </div>
      )}
      <AppLayout
        currentTab={currentTab}
        onTabChange={setCurrentTab}
        conversations={conversations}
        activeConversation={activeConversation}
        onSelectConversation={setActiveConversation}
        onNewConversation={handleNewConversation}
        pendingApprovalsCount={pendingApprovalsCount}
        sessionState={sessionState}
        onOpenPairingModal={() => setIsPairingModalOpen(true)}
        classification={classification}
        companionStateRecord={companionStateRecord}
        isCompactMode={isCompactMode}
        onToggleCompactMode={() => setIsCompactMode((prev) => !prev)}
        onRefreshHealth={pollHealth}
        isRefreshingHealth={isRefreshingHealth}
      >
        {currentTab === 'overview' && <Overview />}

        {currentTab === 'chat' && (
          <ChatPanel
            activeConversation={activeConversation}
            onConversationCreated={handleConversationCreated}
            classification={classification}
            onClassificationChange={setClassification}
          />
        )}

        {currentTab === 'workflows' && <WorkflowTimeline />}

        {currentTab === 'approvals' && (
          <ApprovalInbox
            sessionState={sessionState}
            onOpenPairingModal={() => setIsPairingModalOpen(true)}
          />
        )}

        {currentTab === 'memory' && <MemoryInspector />}

        {currentTab === 'status' && <SystemStatus />}
      </AppLayout>

      <PairingModal
        isOpen={isPairingModalOpen}
        onClose={() => setIsPairingModalOpen(false)}
        sessionState={sessionState}
        onSessionUpdate={(updated) => {
          setSessionState(updated);
          if (updated.paired) {
            setIsPairingModalOpen(false);
          }
        }}
      />
    </ConnectivityProvider>
  );
};
