import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import { Badge } from '../Badge';
import '../Badge.css';

describe('Badge Component', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders with default neutral variant', () => {
    render(<Badge>Neutral</Badge>);
    expect(screen.getByText('Neutral')).toHaveClass('badge-neutral');
  });

  it('renders semantic variants', () => {
    const { rerender } = render(<Badge variant="success">Success</Badge>);
    expect(screen.getByText('Success')).toHaveClass('badge-success');

    rerender(<Badge variant="warning">Warning</Badge>);
    expect(screen.getByText('Warning')).toHaveClass('badge-warning');

    rerender(<Badge variant="danger">Danger</Badge>);
    expect(screen.getByText('Danger')).toHaveClass('badge-danger');

    rerender(<Badge variant="info">Info</Badge>);
    expect(screen.getByText('Info')).toHaveClass('badge-info');
  });

  it('renders classification variants preserving PICO meanings', () => {
    const { rerender } = render(<Badge variant="public">PUBLIC</Badge>);
    expect(screen.getByText('PUBLIC')).toHaveClass('badge-public');

    rerender(<Badge variant="internal">INTERNAL</Badge>);
    expect(screen.getByText('INTERNAL')).toHaveClass('badge-internal');

    rerender(<Badge variant="sensitive">SENSITIVE</Badge>);
    expect(screen.getByText('SENSITIVE')).toHaveClass('badge-sensitive');

    rerender(<Badge variant="secret">SECRET</Badge>);
    expect(screen.getByText('SECRET')).toHaveClass('badge-secret');
  });

  it('applies size variants', () => {
    const { rerender } = render(<Badge size="sm">Small</Badge>);
    expect(screen.getByText('Small')).toHaveClass('badge-sm');

    rerender(<Badge size="md">Medium</Badge>);
    expect(screen.getByText('Medium')).toHaveClass('badge-md');
  });

  it('renders dot indicator when requested', () => {
    render(<Badge dot>With Dot</Badge>);
    expect(screen.getByText('With Dot')).toHaveClass('badge-dot');
  });

  it('forwards ref correctly', () => {
    const ref = React.createRef<HTMLSpanElement>();
    render(<Badge ref={ref}>Ref Test</Badge>);
    expect(ref.current).toBeInstanceOf(HTMLSpanElement);
  });
});