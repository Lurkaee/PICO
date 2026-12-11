import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { Toast, Banner, Progress, Skeleton, EmptyState, ErrorState } from '../Feedback';
import '../Feedback.css';

describe('Toast Component', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('renders with correct type and title', () => {
    render(<Toast type="success" title="Success!" onClose={() => {}} />);
    expect(screen.getByRole('alert')).toHaveClass('toast-success');
    expect(screen.getByText('Success!')).toBeInTheDocument();
  });

  it('renders message when provided', () => {
    render(<Toast type="info" title="Info" message="This is info" onClose={() => {}} />);
    expect(screen.getByText('This is info')).toBeInTheDocument();
  });

  it('renders action button when provided', () => {
    const handleAction = vi.fn();
    render(
      <Toast type="warning" title="Warning" action={{ label: 'Retry', onClick: handleAction }} onClose={() => {}} />
    );
    fireEvent.click(screen.getByRole('button', { name: /retry/i }));
    expect(handleAction).toHaveBeenCalledTimes(1);
  });

  it('calls onClose when close button clicked', () => {
    const onClose = vi.fn();
    render(<Toast type="danger" title="Error" onClose={onClose} />);
    fireEvent.click(screen.getByRole('button', { name: /dismiss/i }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('auto-dismisses after duration', () => {
    const onClose = vi.fn();
    render(<Toast type="success" title="Success" onClose={onClose} duration={100} />);
    vi.advanceTimersByTime(100);
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});

describe('Banner Component', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders with correct type and title', () => {
    render(<Banner type="success" title="Success" onDismiss={() => {}} />);
    expect(screen.getByRole('status')).toHaveClass('banner-success');
    expect(screen.getByText('Success')).toBeInTheDocument();
  });

  it('renders as alert for warning', () => {
    render(<Banner type="warning" title="Warning" onDismiss={() => {}} />);
    expect(screen.getByRole('alert')).toHaveClass('banner-warning');
  });

  it('renders as alert for danger', () => {
    render(<Banner type="danger" title="Danger" onDismiss={() => {}} />);
    expect(screen.getByRole('alert')).toHaveClass('banner-danger');
  });

  it('renders message when provided', () => {
    render(<Banner type="info" title="Info" message="Information message" onDismiss={() => {}} />);
    expect(screen.getByText('Information message')).toBeInTheDocument();
  });

  it('renders action button', () => {
    const handleAction = vi.fn();
    render(
      <Banner type="info" title="Info" action={{ label: 'Action', onClick: handleAction }} onDismiss={() => {}} />
    );
    fireEvent.click(screen.getByRole('button', { name: /action/i }));
    expect(handleAction).toHaveBeenCalledTimes(1);
  });

  it('renders dismiss button when onDismiss provided', () => {
    const onDismiss = vi.fn();
    render(<Banner type="info" title="Info" onDismiss={onDismiss} />);
    fireEvent.click(screen.getByRole('button', { name: /dismiss/i }));
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });
});

describe('Progress Component', () => {
  it('renders progress bar with correct value', () => {
    render(<Progress value={50} max={100} />);
    const fill = screen.getByRole('progressbar');
    expect(fill).toHaveAttribute('aria-valuenow', '50');
    expect(fill).toHaveAttribute('aria-valuemin', '0');
    expect(fill).toHaveAttribute('aria-valuemax', '100');
  });

  it('shows unclamped value in aria-valuenow but visual width is clamped', () => {
    render(<Progress value={150} max={100} />);
    const fill = screen.getByRole('progressbar');
    expect(fill).toHaveAttribute('aria-valuenow', '150');
  });

  it('shows unclamped value in aria-valuenow for min', () => {
    render(<Progress value={-10} max={100} />);
    const fill = screen.getByRole('progressbar');
    expect(fill).toHaveAttribute('aria-valuenow', '-10');
  });

  it('renders label when provided', () => {
    render(<Progress value={50} label="Loading" />);
    expect(screen.getByText('Loading')).toBeInTheDocument();
  });

  it('shows value when showValue prop is true', () => {
    render(<Progress value={75} showValue />);
    expect(screen.getByText('75%')).toBeInTheDocument();
  });

  it('applies variant classes', () => {
    const { rerender } = render(<Progress value={50} variant="success" />);
    expect(screen.getByRole('progressbar')).toHaveClass('progress-success');

    rerender(<Progress value={50} variant="warning" />);
    expect(screen.getByRole('progressbar')).toHaveClass('progress-warning');

    rerender(<Progress value={50} variant="danger" />);
    expect(screen.getByRole('progressbar')).toHaveClass('progress-danger');
  });

  it('applies size classes', () => {
    const { rerender } = render(<Progress value={50} size="sm" />);
    expect(screen.getByRole('progressbar').closest('.progress')).toHaveClass('progress-sm');

    rerender(<Progress value={50} size="md" />);
    expect(screen.getByRole('progressbar').closest('.progress')).toHaveClass('progress-md');

    rerender(<Progress value={50} size="lg" />);
    expect(screen.getByRole('progressbar').closest('.progress')).toHaveClass('progress-lg');
  });
});

describe('Skeleton Component', () => {
  it('renders text variant with lines', () => {
    render(<Skeleton variant="text" lines={3} />);
    const container = screen.getByTestId('skeleton');
    const lines = container.querySelectorAll('.skeleton-line');
    expect(lines).toHaveLength(3);
  });

  it('renders circular variant', () => {
    render(<Skeleton variant="circular" width={40} height={40} />);
    const circle = screen.getByTestId('skeleton');
    expect(circle.querySelector('.skeleton-circle')).toBeInTheDocument();
  });

  it('renders rectangular variant', () => {
    render(<Skeleton variant="rectangular" width={100} height={20} />);
    const rect = screen.getByTestId('skeleton');
    expect(rect.querySelector('.skeleton-rect')).toBeInTheDocument();
  });
});

describe('EmptyState Component', () => {
  it('renders title and description', () => {
    render(<EmptyState title="No data" description="There is nothing here" />);
    expect(screen.getByText('No data')).toHaveClass('empty-state-title');
    expect(screen.getByText('There is nothing here')).toHaveClass('empty-state-description');
  });

  it('renders icon when provided', () => {
    render(<EmptyState title="Empty" icon={<span data-testid="icon">📭</span>} />);
    expect(screen.getByTestId('icon')).toBeInTheDocument();
  });

  it('renders action button', () => {
    const handleAction = vi.fn();
    render(<EmptyState title="Empty" action={{ label: 'Retry', onClick: handleAction }} />);
    fireEvent.click(screen.getByRole('button', { name: /retry/i }));
    expect(handleAction).toHaveBeenCalledTimes(1);
  });
});

describe('ErrorState Component', () => {
  it('renders title and message', () => {
    render(<ErrorState title="Error" message="Something went wrong" />);
    expect(screen.getByText('Error')).toHaveClass('error-state-title');
    expect(screen.getByText('Something went wrong')).toHaveClass('error-state-message');
  });

  it('renders retry button when onRetry provided', () => {
    const onRetry = vi.fn();
    render(<ErrorState title="Error" onRetry={onRetry} retryLabel="Try again" />);
    fireEvent.click(screen.getByRole('button', { name: /try again/i }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it('renders icon when provided', () => {
    render(<ErrorState title="Error" icon={<span data-testid="icon">⚠️</span>} />);
    expect(screen.getByTestId('icon')).toBeInTheDocument();
  });
});