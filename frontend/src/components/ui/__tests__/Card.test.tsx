import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { Card } from '../Card';
import '../Card.css';

describe('Card Component', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders as div by default', () => {
    render(<Card>Card content</Card>);
    expect(screen.getByText('Card content')).toBeInTheDocument();
    expect(screen.getByText('Card content').parentElement?.tagName).toBe('DIV');
  });

  it('renders as button when onClick provided', () => {
    render(<Card onClick={() => {}}>Interactive card</Card>);
    expect(screen.getByRole('button', { name: /interactive card/i })).toBeInTheDocument();
  });

  it('applies elevated variant', () => {
    render(<Card elevated>Elevated</Card>);
    expect(screen.getByText('Elevated').parentElement).toHaveClass('card-elevated');
  });

  it('applies interactive variant', () => {
    render(<Card interactive>Interactive</Card>);
    expect(screen.getByText('Interactive').parentElement).toHaveClass('card-interactive');
  });

  it('applies selected variant', () => {
    render(<Card selected>Selected</Card>);
    expect(screen.getByText('Selected').parentElement).toHaveClass('card-selected');
  });

  it('renders header and footer', () => {
    render(
      <Card header={<h3>Header</h3>} footer={<span>Footer</span>}>
        Content
      </Card>
    );
    expect(screen.getByText('Header')).toBeInTheDocument();
    expect(screen.getByText('Footer')).toBeInTheDocument();
    expect(screen.getByText('Content')).toBeInTheDocument();
  });

  it('handles keyboard activation for interactive cards', () => {
    const handleClick = vi.fn();
    render(<Card onClick={handleClick}>Clickable</Card>);
    const btn = screen.getByRole('button');
    fireEvent.keyDown(btn, { key: 'Enter' });
    expect(handleClick).toHaveBeenCalledTimes(1);
    fireEvent.keyDown(btn, { key: ' ' });
    expect(handleClick).toHaveBeenCalledTimes(2);
  });

  it('does not activate on other keys', () => {
    const handleClick = vi.fn();
    render(<Card onClick={handleClick}>Clickable</Card>);
    fireEvent.keyDown(screen.getByRole('button'), { key: 'Tab' });
    expect(handleClick).not.toHaveBeenCalled();
  });

  it('sets aria-pressed for selected interactive cards', () => {
    render(<Card onClick={() => {}} selected>Selected</Card>);
    expect(screen.getByRole('button')).toHaveAttribute('aria-pressed', 'true');
  });

  it('forwards ref correctly', () => {
    const ref = React.createRef<HTMLDivElement>();
    render(<Card ref={ref}>Ref Test</Card>);
    expect(ref.current).toBeInstanceOf(HTMLDivElement);
  });
});