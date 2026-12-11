/**
 * Centralized typed API client for PICO Backend.
 *
 * Implements server-side operator session binding with CSRF headers.
 * Never stores approval secrets in the client.
 */

import { isTauri, invoke } from '@tauri-apps/api/core';
import {
  Conversation,
  Message,
  OperatorSessionState,
  PerceptionStatus,
  ProceduralMemoryItem,
  SchedulerMetrics,
  SemanticFact,
  StepVerificationRecord,
  SystemHealth,
  ToolCapability,
  ToolExecution,
  ToolExecutionListEnvelope,
  WorkflowCompensation,
  WorkflowCreatePayload,
  WorkflowRun,
  WorkflowSynthesizeRequest,
  WorkflowSynthesizeResponse,
  WorkingMemoryItem,
  MemoryStatusResponse,
} from '../types';

import {
  ApiError,
  AuthenticationError,
  NetworkError,
  ProviderUnavailableError,
  TimeoutError,
} from './errors';

export * from './errors';

let currentCsrfToken: string | null = null;

export type PicoProfile = 'browser-development' | 'managed-desktop' | 'packaged-production';

export function getPicoProfile(): PicoProfile {
  const profile = (import.meta.env.VITE_PICO_PROFILE || import.meta.env.MODE) as PicoProfile;
  if (!profile || !['browser-development', 'managed-desktop', 'packaged-production'].includes(profile)) {
    throw new ApiError({
      message: `Invalid or missing PICO profile: ${profile || 'undefined'}`,
      status: 500,
      detail: `Permitted profiles are: browser-development, managed-desktop, packaged-production`,
    });
  }

  // Conflict check: browser-development cannot run inside Tauri host
  if (profile === 'browser-development' && isTauri()) {
    throw new ApiError({
      message: 'Profile conflict: browser-development profile cannot be used within Tauri host',
      status: 500,
      detail: 'Tauri environment detected while configured for browser-development profile',
    });
  }

  return profile;
}

export function setCsrfToken(token: string | null): void {
  currentCsrfToken = token;
}

export function getCsrfToken(): string | null {
  return currentCsrfToken;
}

export interface RequestOptions extends RequestInit {
  timeoutMs?: number;
}

async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const headers = new Headers(options.headers || {});
  headers.set('Accept', 'application/json');

  if (options.body && !(options.body instanceof FormData)) {
    headers.set('Content-Type', 'application/json');
  }

  // Include CSRF token on mutating requests if present
  const method = (options.method || 'GET').toUpperCase();
  if (currentCsrfToken && ['POST', 'PUT', 'PATCH', 'DELETE'].includes(method)) {
    headers.set('X-CSRF-Token', currentCsrfToken);
  }

  const timeoutMs = options.timeoutMs ?? 15000;
  const controller = new AbortController();
  let timedOut = false;

  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);

  let combinedSignal: AbortSignal = controller.signal;
  if (options.signal) {
    if (options.signal.aborted) {
      clearTimeout(timer);
      throw new Error('Request aborted');
    }
    options.signal.addEventListener('abort', () => controller.abort(), { once: true });
  }

  let response: Response;
  try {
    response = await fetch(path, {
      ...options,
      headers,
      credentials: 'same-origin',
      signal: combinedSignal,
    });
  } catch (err: unknown) {
    clearTimeout(timer);
    if (timedOut) {
      throw new TimeoutError(`Request to ${path} timed out after ${timeoutMs}ms`);
    }
    if (options.signal?.aborted) {
      throw err;
    }
    throw new NetworkError(
      err instanceof Error ? err.message : 'Network connection failed or backend unreachable'
    );
  } finally {
    clearTimeout(timer);
  }

  if (!response.ok) {
    let errorDetail = `HTTP ${response.status} ${response.statusText}`;
    let errorCode: string | undefined;
    try {
      const err = await response.json();
      errorDetail = err.detail || errorDetail;
      errorCode = err.code;
    } catch {
      // not JSON
    }

    if (response.status === 401 || response.status === 403) {
      throw new AuthenticationError(response.status as 401 | 403, errorDetail);
    }
    if (response.status === 503) {
      throw new ProviderUnavailableError(errorDetail, errorCode);
    }
    if (response.status === 504) {
      throw new TimeoutError(errorDetail);
    }

    throw new ApiError({
      message: errorDetail,
      status: response.status,
      statusText: response.statusText,
      detail: errorDetail,
      code: errorCode,
    });
  }

  // Handle empty bodies (204) and reject HTML fallback documents on JSON API paths
  if (response.status === 204) {
    return {} as T;
  }
  const contentType = response.headers.get('content-type');
  if (contentType && contentType.includes('application/json')) {
    return (await response.json()) as T;
  }
  if (contentType && contentType.includes('text/html')) {
    throw new ApiError({
      message: `Unexpected HTML response for API route ${path}`,
      status: 502,
      detail: 'API endpoint returned HTML instead of JSON',
    });
  }
  return {} as T;
}

export const api = {
  // --- Operator Session ---
  async getOperatorSession(): Promise<OperatorSessionState> {
    const res = await request<OperatorSessionState>('/api/operator/session');
    if (res.csrf_token) {
      setCsrfToken(res.csrf_token);
    }
    return res;
  },

  async pairOperator(code: string): Promise<OperatorSessionState> {
    const profile = getPicoProfile();

    if (profile === 'managed-desktop' || profile === 'packaged-production') {
      if (!isTauri()) {
        throw new ApiError({
          message: `Tauri native bridge unavailable in ${profile} profile`,
          status: 500,
          detail: `${profile} requires Tauri native IPC and cannot fall back to browser HTTP`,
        });
      }

      // In managed desktop companion mode, dispatch via verified native bridge IPC.
      // The native host verifies the Core peer socket, computes per-request v2 HMAC proof,
      // retains session cookies and CSRF tokens strictly in volatile native memory,
      // and returns only sanitized status without releasing credentials to WebView JavaScript.
      // On failure, fails closed without falling back to direct browser fetch.
      const rawRes = await invoke<string>('pico_pair_operator', { code });
      const parsed = typeof rawRes === 'string' ? JSON.parse(rawRes) : rawRes;
      return {
        paired: parsed.status === 'paired',
        approver: parsed.approver || 'local_operator',
      };
    }

    const res = await request<{ status: string; csrf_token: string; expires_at: string; approver: string }>(
      '/api/operator/pair',
      {
        method: 'POST',
        body: JSON.stringify({ code }),
      }
    );
    setCsrfToken(res.csrf_token);
    return {
      paired: true,
      approver: res.approver,
      expires_at: res.expires_at,
      csrf_token: res.csrf_token,
    };
  },

  async logoutOperator(): Promise<void> {
    await request('/api/operator/logout', { method: 'POST' });
    setCsrfToken(null);
  },

  // --- Conversations & Messages ---
  async listConversations(): Promise<Conversation[]> {
    return request<Conversation[]>('/api/conversations');
  },

  async createConversation(title?: string): Promise<Conversation> {
    return request<Conversation>('/api/conversations', {
      method: 'POST',
      body: JSON.stringify({ title: title || 'New Conversation' }),
    });
  },

  async getConversation(id: string): Promise<Conversation> {
    return request<Conversation>(`/api/conversations/${id}`);
  },

  async getMessages(conversationId: string, limit = 50, offset = 0): Promise<Message[]> {
    return request<Message[]>(`/api/conversations/${conversationId}/messages?limit=${limit}&offset=${offset}`);
  },

  // --- Perception Subsystem ---
  async getPerceptionStatus(): Promise<PerceptionStatus> {
    return request<PerceptionStatus>('/api/perception/status');
  },

  async startAudioSession(userConsent = true, conversationId?: string): Promise<{ session_id: string; status: string }> {
    const payload: { user_consent: boolean; conversation_id?: string } = { user_consent: userConsent };
    if (conversationId) {
      payload.conversation_id = conversationId;
    }
    return request('/api/perception/audio/session/start', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  async stopAudioSession(sessionId: string): Promise<{ session_id: string; transcription?: string; status: string }> {
    return request(`/api/perception/audio/session/${sessionId}/stop`, { method: 'POST' });
  },

  async cancelAudioSession(sessionId: string): Promise<{ session_id: string; status: string }> {
    return request(`/api/perception/audio/session/${sessionId}/cancel`, { method: 'POST' });
  },

  async deliverAudioTranscript(sessionId: string, conversationId: string): Promise<{
    session_id: string;
    conversation_id: string;
    message_id: string;
    transcription: string;
    data_classification: string;
    delivered: boolean;
    created_at: string;
  }> {
    return request(`/api/perception/audio/session/${sessionId}/deliver`, {
      method: 'POST',
      body: JSON.stringify({ conversation_id: conversationId }),
    });
  },

  async getAudioSessionStatus(sessionId: string): Promise<{
    session_id: string;
    state: 'capturing' | 'processing' | 'completed' | 'cancelled' | 'failed' | string;
    started_at: string;
    completed_at: string | null;
    microphone_active: boolean;
    source_device: string;
  }> {
    return request(`/api/perception/audio/session/${sessionId}`);
  },

  // --- Memory Subsystem ---
  async getMemoryStatus(): Promise<MemoryStatusResponse> {
    return request<MemoryStatusResponse>('/api/memory/status');
  },

  async getWorkingMemory(sessionId = 'default'): Promise<WorkingMemoryItem[]> {
    return request<WorkingMemoryItem[]>(`/api/memory/working?session_id=${encodeURIComponent(sessionId)}`);
  },

  async getSemanticFacts(limit = 50, offset = 0): Promise<SemanticFact[]> {
    return request<SemanticFact[]>(`/api/memory/facts?limit=${limit}&offset=${offset}`);
  },

  async searchSemanticFacts(query: string, limit = 10): Promise<SemanticFact[]> {
    return request<SemanticFact[]>(`/api/memory/facts/search?query=${encodeURIComponent(query)}&limit=${limit}`);
  },

  async forgetSemanticFact(factId: string): Promise<{ forgotten: boolean }> {
    return request(`/api/memory/facts/${factId}`, { method: 'DELETE' });
  },

  async getProceduralMemory(limit = 50, offset = 0): Promise<ProceduralMemoryItem[]> {
    return request<ProceduralMemoryItem[]>(`/api/memory/procedures?limit=${limit}&offset=${offset}`);
  },

  // --- Workflows ---
  async synthesizeWorkflow(payload: WorkflowSynthesizeRequest): Promise<WorkflowSynthesizeResponse> {
    return request<WorkflowSynthesizeResponse>('/api/workflows/synthesize', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  async submitWorkflow(payload: WorkflowCreatePayload): Promise<WorkflowRun> {
    return request<WorkflowRun>('/api/workflows', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  async listWorkflows(limit = 20, offset = 0): Promise<WorkflowRun[]> {
    const res = await request<{ items: WorkflowRun[]; total: number }>(`/api/workflows?limit=${limit}&offset=${offset}`);
    return res.items || [];
  },

  async getWorkflow(workflowId: string): Promise<WorkflowRun> {
    return request<WorkflowRun>(`/api/workflows/${workflowId}`);
  },

  async advanceWorkflow(workflowId: string): Promise<WorkflowRun> {
    return request<WorkflowRun>(`/api/workflows/${workflowId}/advance`, { method: 'POST' });
  },

  async cancelWorkflow(workflowId: string, reason?: string): Promise<WorkflowRun> {
    return request<WorkflowRun>(
      `/api/workflows/${workflowId}/cancel`,
      {
        method: 'POST',
        body: JSON.stringify({ reason: reason || 'Cancelled by operator via workflow UI' }),
      }
    );
  },

  async getWorkflowVerifications(workflowId: string): Promise<StepVerificationRecord[]> {
    return request<StepVerificationRecord[]>(`/api/workflows/${workflowId}/verifications`);
  },

  async compensateWorkflow(workflowId: string, reason?: string): Promise<WorkflowRun> {
    return request<WorkflowRun>(
      `/api/workflows/${workflowId}/compensate`,
      {
        method: 'POST',
        body: JSON.stringify({ reason: reason || 'Compensated by operator via workflow UI' }),
      }
    );
  },

  async getWorkflowCompensations(workflowId: string): Promise<WorkflowCompensation[]> {
    return request<WorkflowCompensation[]>(`/api/workflows/${workflowId}/compensations`);
  },

  // --- Tool Capabilities & Executions ---
  async listCapabilities(): Promise<ToolCapability[]> {
    return request<ToolCapability[]>('/api/tools/capabilities');
  },

  async listExecutions(
    statusFilter?: string,
    limit = 50,
    offset = 0
  ): Promise<ToolExecutionListEnvelope | ToolExecution[]> {
    const url = `/api/tools/executions?limit=${limit}&offset=${offset}${statusFilter ? `&status=${encodeURIComponent(statusFilter)}` : ''}`;
    const res = await request<ToolExecutionListEnvelope>(url);
    return {
      items: res.items || [],
      total: typeof res.total === 'number' ? res.total : (res.items || []).length,
      limit: typeof res.limit === 'number' ? res.limit : limit,
      offset: typeof res.offset === 'number' ? res.offset : offset,
    };
  },

  async getExecution(executionId: string): Promise<ToolExecution> {
    return request<ToolExecution>(`/api/tools/executions/${executionId}`);
  },

  async executeExecution(executionId: string): Promise<ToolExecution> {
    return request<ToolExecution>(`/api/tools/executions/${executionId}/execute`, {
      method: 'POST',
    });
  },

  async approveExecution(executionId: string, notes?: string, approver?: string): Promise<ToolExecution> {
    return request<ToolExecution>(`/api/tools/executions/${executionId}/approve`, {
      method: 'POST',
      body: JSON.stringify({
        notes: notes || 'Approved via PICO desktop interface',
        approver: approver || undefined,
      }),
    });
  },

  async cancelExecution(executionId: string, reason?: string): Promise<ToolExecution> {
    return request<ToolExecution>(
      `/api/tools/executions/${executionId}/cancel${reason ? `?reason=${encodeURIComponent(reason)}` : ''}`,
      { method: 'POST' }
    );
  },

  // --- Diagnostics & System Status ---
  async getHealth(): Promise<SystemHealth> {
    const profile = getPicoProfile();

    if (profile === 'managed-desktop' || profile === 'packaged-production') {
      if (!isTauri()) {
        throw new ApiError({
          message: `Tauri native bridge unavailable in ${profile} profile`,
          status: 500,
          detail: `${profile} requires Tauri native IPC and cannot fall back to browser HTTP`,
        });
      }

      // In managed desktop companion mode, dispatch via verified native bridge IPC.
      // Dispatches GET /health with X-Pico-Bridge-Proof: v2 over the verified same-socket loopback connection.
      // On failure, fails closed without falling back to direct browser fetch.
      const rawRes = await invoke<string>('pico_get_system_status');
      return typeof rawRes === 'string' ? JSON.parse(rawRes) : rawRes;
    }

    return request<SystemHealth>('/health');
  },

  async getSchedulerStatus(): Promise<{ enabled: boolean; active_local: number; active_cloud: number; queue_depth: number }> {
    return request('/api/scheduler/status');
  },

  async getSchedulerMetrics(): Promise<SchedulerMetrics> {
    return request<SchedulerMetrics>('/api/scheduler/metrics');
  },

  // --- Windows Desktop Auto-Start (Milestone P11.2.4) ---
  async getAutoStartStatus(): Promise<{ enabled: boolean; executable_path: string | null; matches_current_exe: boolean }> {
    if (!isTauri()) {
      return { enabled: false, executable_path: null, matches_current_exe: false };
    }
    return invoke<{ enabled: boolean; executable_path: string | null; matches_current_exe: boolean }>('pico_get_autostart_status');
  },

  async setAutoStart(enabled: boolean): Promise<{ enabled: boolean; executable_path: string | null; matches_current_exe: boolean }> {
    if (!isTauri()) {
      return { enabled: false, executable_path: null, matches_current_exe: false };
    }
    return invoke<{ enabled: boolean; executable_path: string | null; matches_current_exe: boolean }>('pico_set_autostart', { enabled });
  },
};
