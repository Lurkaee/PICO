import React from 'react';
import { describe, it, expect } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { Input } from '../Input';
import '../Input.css';

describe('Input Component', () => {
  it('renders input with label', () => {
    render(<Input label="Username" placeholder="Enter username" />);
    expect(screen.getByLabelText('Username')).toBeInTheDocument();
    expect(screen.getByPlaceholderText('Enter username')).toBeInTheDocument();
  });

  it('renders helper text', () => {
    render(<Input helperText="Enter your username" />);
    expect(screen.getByText('Enter your username')).toBeInTheDocument();
  });

  it('renders error state with aria-invalid', () => {
    render(<Input error="Username is required" />);
    const input = screen.getByRole('textbox');
    expect(input).toHaveAttribute('aria-invalid', 'true');
    expect(screen.getByText('Username is required')).toBeInTheDocument();
  });

  it('applies size classes', () => {
    const { rerender } = render(<Input size="sm" />);
    expect(screen.getByRole('textbox').closest('.input-wrapper')).toHaveClass('input-sm');

    rerender(<Input size="md" />);
    expect(screen.getByRole('textbox').closest('.input-wrapper')).toHaveClass('input-md');

    rerender(<Input size="lg" />);
    expect(screen.getByRole('textbox').closest('.input-wrapper')).toHaveClass('input-lg');
  });

  it('handles disabled state', () => {
    render(<Input disabled />);
    expect(screen.getByRole('textbox')).toBeDisabled();
  });

  it('renders required indicator', () => {
    render(<Input label="Email" required />);
    expect(screen.getByText('*')).toBeInTheDocument();
  });

  it('handles different input types', () => {
    const { rerender } = render(<Input type="email" />);
    expect(screen.getByRole('textbox')).toHaveAttribute('type', 'email');

    rerender(<Input type="password" />);
    const passwordEl = document.querySelector('input[type="password"]');
    expect(passwordEl).toHaveAttribute('type', 'password');

    rerender(<Input type="search" />);
    const searchEl = document.querySelector('input[type="search"]');
    expect(searchEl).toHaveAttribute('type', 'search');
  });

  it('renders left and right icons', () => {
    render(
      <Input leftIcon={<span data-testid="left">@</span>} rightIcon={<span data-testid="right">🔍</span>} />
    );
    expect(screen.getByTestId('left')).toBeInTheDocument();
    expect(screen.getByTestId('right')).toBeInTheDocument();
  });

  it('forwards ref correctly', () => {
    const ref = React.createRef<HTMLInputElement>();
    render(<Input ref={ref} />);
    expect(ref.current).toBeInstanceOf(HTMLInputElement);
  });

  it('handles value changes', () => {
    render(<Input defaultValue="initial" />);
    const input = screen.getByRole('textbox');
    expect(input).toHaveValue('initial');
    fireEvent.change(input, { target: { value: 'updated' } });
    expect(input).toHaveValue('updated');
  });
});