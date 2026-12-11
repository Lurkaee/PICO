import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';

const mockInvoke = vi.fn();
const mockIsTauri = vi.fn();
const eventHandlers: Record<string, (event: { payload: unknown }) => void> = {};

vi.mock('@tauri-apps/api/core', () => ({
  isTauri: () => mockIsTauri(),
  invoke: (...args: unknown[]) => mockInvoke(...args),
}));

vi.mock('@tauri-apps/api/event', () => ({
  listen: vi.fn((eventName: string, handler: (event: { payload: unknown }) => void) => {
    eventHandlers[eventName] = handler;
    return Promise.resolve(() => {
      delete eventHandlers[eventName];
    });
  }),
}));

vi.mock('../api/client', () => ({
  api: {
    getHealth: vi.fn().mockResolvedValue({ status: 'ok' }),
    getOperatorSession: vi.fn().mockResolvedValue({ paired: false }),
    listConversations: vi.fn().mockResolvedValue([]),
    listExecutions: vi.fn().mockResolvedValue({ total: 0, items: [] }),
  },
}));

import { App } from '../App';

describe('Tray Desktop Explanation Consumer (P11.5)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    Object.keys(eventHandlers).forEach((k) => delete eventHandlers[k]);
    mockIsTauri.mockReturnValue(true);
  });

  it('retrieves retained tray explanation on mount when Command Center opens after tray action', async () => {
    mockInvoke.mockImplementation((cmd: string) => {
      if (cmd === 'pico_get_last_desktop_explanation') {
        return Promise.resolve({
          Ok: JSON.stringify({
            observation_summary: 'Observed 120 chars via WinRT OCR.',
            explanation: 'The window shows HTTP 503 Service Unavailable.',
            uncertainty_note: 'Grounded in local CPU OCR text only.',
          }),
        });
      }
      return Promise.resolve(null);
    });

    render(<App />);

    const banner = await screen.findByTestId('tray-desktop-explanation-banner');
    expect(banner).toHaveTextContent('The window shows HTTP 503 Service Unavailable.');
    expect(banner).toHaveTextContent('Observed 120 chars via WinRT OCR.');

    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
    await waitFor(() => {
      expect(mockInvoke).toHaveBeenCalledWith('pico_clear_last_desktop_explanation');
    });
  });

  it('displays cancellation error events received while Command Center is open', async () => {
    mockInvoke.mockResolvedValue(null);
    render(<App />);

    await waitFor(() => {
      expect(eventHandlers['pico://desktop-observation-cancelled']).toBeDefined();
    });

    eventHandlers['pico://desktop-observation-cancelled']({
      payload: { Err: 'Cancellation failed: Intent already completed' },
    });

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Cancellation failed: Intent already completed');
  });
});
