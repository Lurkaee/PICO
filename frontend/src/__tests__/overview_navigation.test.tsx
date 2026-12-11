import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

vi.mock('@tauri-apps/api/core', () => ({
  isTauri: () => false,
  invoke: vi.fn(),
}));

vi.mock('@tauri-apps/api/event', () => ({
  listen: vi.fn(() => Promise.resolve(() => {})),
}));

vi.mock('../api/client', () => ({
  api: {
    getHealth: vi.fn(),
    getOperatorSession: vi.fn(),
    listConversations: vi.fn(),
    listExecutions: vi.fn(),
    listWorkflows: vi.fn(),
    getMemoryStatus: vi.fn(),
  },
}));

import { App } from '../App';
import { api } from '../api/client';

describe('Overview Navigation Integration', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getHealth).mockResolvedValue({
      status: 'healthy',
      environment: 'local',
      version: '0.1.0',
      timestamp: '2026-12-11T17:00:00Z',
    });
    vi.mocked(api.getOperatorSession).mockResolvedValue({ paired: false });
    vi.mocked(api.listConversations).mockResolvedValue([]);
    vi.mocked(api.listExecutions).mockResolvedValue({
      total: 1,
      limit: 5,
      offset: 0,
      items: [
        {
          id: 'exec_pending_1',
          capability_id: 'filesystem.write_file',
          capability_version: '1.0.0',
          status: 'awaiting_approval',
          input_data: { path: 'notes.md' },
          created_at: '2026-12-11T16:59:00Z',
        },
      ],
    });
    vi.mocked(api.listWorkflows).mockResolvedValue([]);
    vi.mocked(api.getMemoryStatus).mockResolvedValue({
      working_memory_active_items: 3,
      episodic_memory_total_events: 99,
      semantic_memory_total_facts: 17,
      semantic_memory_verified_facts: 12,
      procedural_memory_total: 4,
      procedural_memory_active: 2,
      storage_type: 'sqlite_fts5',
    });
  });

  it('exposes Overview in main navigation alongside all existing tabs and renders live backend metrics on click', async () => {
    const user = userEvent.setup();
    render(<App />);

    const nav = screen.getByRole('navigation', { name: /main navigation/i });
    const overviewBtn = within(nav).getByRole('button', { name: 'Overview' });
    const chatBtn = within(nav).getByRole('button', { name: 'Conversations' });

    expect(within(nav).getByRole('button', { name: 'Workflows & Verification' })).toBeInTheDocument();
    expect(within(nav).getByRole('button', { name: /Approval Inbox/i })).toBeInTheDocument();
    expect(within(nav).getByRole('button', { name: 'Memory Inspector' })).toBeInTheDocument();
    expect(within(nav).getByRole('button', { name: 'System Diagnostics' })).toBeInTheDocument();
    expect(overviewBtn).not.toHaveAttribute('aria-current', 'page');
    expect(chatBtn).toHaveClass('nav-tab-btn-active');

    await user.click(overviewBtn);

    expect(overviewBtn).toHaveClass('nav-tab-btn-active');
    expect(overviewBtn).toHaveAttribute('aria-current', 'page');
    expect(chatBtn).not.toHaveClass('nav-tab-btn-active');

    await waitFor(() => {
      expect(screen.getByRole('heading', { name: 'Overview' })).toBeInTheDocument();
      expect(screen.getByText('filesystem.write_file')).toBeInTheDocument();
    });

    const pulseRegion = screen.getByRole('region', { name: /system pulse metrics/i });
    expect(within(pulseRegion).getByText('Healthy')).toBeInTheDocument();
    // Uses semantic_memory_total_facts (17), not episodic_memory_total_events (99)
    expect(within(pulseRegion).getByText('17')).toBeInTheDocument();
    expect(within(pulseRegion).queryByText('99')).not.toBeInTheDocument();

    // Switching back to Conversations preserves existing navigation behavior
    await user.click(chatBtn);
    expect(chatBtn).toHaveClass('nav-tab-btn-active');
    expect(overviewBtn).not.toHaveClass('nav-tab-btn-active');
    expect(overviewBtn).not.toHaveAttribute('aria-current', 'page');
  });

  it('supports keyboard activation of Overview and does not fabricate healthy metrics when backend calls fail', async () => {
    vi.mocked(api.getHealth).mockRejectedValue(new Error('Service unavailable'));
    vi.mocked(api.getMemoryStatus).mockRejectedValue(new Error('Service unavailable'));
    vi.mocked(api.listExecutions).mockRejectedValue(new Error('Service unavailable'));
    vi.mocked(api.listWorkflows).mockRejectedValue(new Error('Service unavailable'));

    const user = userEvent.setup();
    render(<App />);

    const nav = screen.getByRole('navigation', { name: /main navigation/i });
    const overviewBtn = within(nav).getByRole('button', { name: 'Overview' });
    overviewBtn.focus();
    await user.keyboard('{Enter}');

    expect(overviewBtn).toHaveClass('nav-tab-btn-active');
    await waitFor(() => {
      expect(screen.getByRole('heading', { name: 'Overview' })).toBeInTheDocument();
    });

    const pulseRegion = screen.getByRole('region', { name: /system pulse metrics/i });
    expect(within(pulseRegion).getByText('Unknown')).toBeInTheDocument();
    expect(within(pulseRegion).queryByText('Healthy')).not.toBeInTheDocument();
    expect(within(pulseRegion).getAllByText('0')).toHaveLength(3);
  });
});
