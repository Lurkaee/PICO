import React from 'react';
import { X, AlertCircle, CheckCircle, Info, Loader2 } from 'lucide-react';

export type ToastType = 'success' | 'warning' | 'danger' | 'info';

export interface ToastProps {
  type: ToastType;
  title: string;
  message?: string;
  onClose: () => void;
  duration?: number;
  action?: {
    label: string;
    onClick: () => void;
  };
}

export const Toast = React.forwardRef<HTMLDivElement, ToastProps>(
  ({ type, title, message, onClose, duration = 5000, action }, ref) => {
    React.useEffect(() => {
      const timer = setTimeout(onClose, duration);
      return () => clearTimeout(timer);
    }, [onClose, duration]);

    const icons = {
      success: <CheckCircle className="toast-icon" />,
      warning: <AlertCircle className="toast-icon" />,
      danger: <AlertCircle className="toast-icon" />,
      info: <Info className="toast-icon" />,
    };

    const variants = {
      success: 'toast-success',
      warning: 'toast-warning',
      danger: 'toast-danger',
      info: 'toast-info',
    };

    return (
      <div
        ref={ref}
        className={`toast ${variants[type]} pio-slide-in-from-right`}
        role="alert"
        aria-live="polite"
      >
        <div className="toast-content">
          <span className="toast-icon-wrapper" aria-hidden="true">{icons[type]}</span>
          <div className="toast-text">
            <p className="toast-title">{title}</p>
            {message && <p className="toast-message">{message}</p>}
          </div>
        </div>
        {action && (
          <button className="toast-action" onClick={action.onClick}>
            {action.label}
          </button>
        )}
        <button className="toast-close" onClick={onClose} aria-label="Dismiss">
          <X className="toast-close-icon" />
        </button>
      </div>
    );
  }
);

Toast.displayName = 'Toast';

export interface BannerProps {
  type: 'info' | 'warning' | 'danger' | 'success';
  title: string;
  message?: string;
  onDismiss?: () => void;
  action?: {
    label: string;
    onClick: () => void;
  };
  className?: string;
}

export const Banner = React.forwardRef<HTMLDivElement, BannerProps>(
  ({ type, title, message, onDismiss, action, className = '' }, ref) => {
    const icons = {
      success: <CheckCircle className="banner-icon" />,
      warning: <AlertCircle className="banner-icon" />,
      danger: <AlertCircle className="banner-icon" />,
      info: <Info className="banner-icon" />,
    };

    const variants = {
      success: 'banner-success',
      warning: 'banner-warning',
      danger: 'banner-danger',
      info: 'banner-info',
    };

    return (
      <div
        ref={ref}
        className={`banner ${variants[type]} pio-slide-in-from-top ${className}`}
        role={type === 'danger' || type === 'warning' ? 'alert' : 'status'}
        aria-live={type === 'danger' || type === 'warning' ? 'assertive' : 'polite'}
      >
        <span className="banner-icon-wrapper" aria-hidden="true">{icons[type]}</span>
        <div className="banner-content">
          <p className="banner-title">{title}</p>
          {message && <p className="banner-message">{message}</p>}
        </div>
        {action && (
          <button className="banner-action" onClick={action.onClick}>
            {action.label}
          </button>
        )}
        {onDismiss && (
          <button className="banner-close" onClick={onDismiss} aria-label="Dismiss">
            <X className="banner-close-icon" />
          </button>
        )}
      </div>
    );
  }
);

Banner.displayName = 'Banner';

export interface ProgressProps {
  value: number;
  max?: number;
  size?: 'sm' | 'md' | 'lg';
  label?: string;
  showValue?: boolean;
  variant?: 'default' | 'success' | 'warning' | 'danger';
  className?: string;
}

export const Progress = React.forwardRef<HTMLDivElement, ProgressProps>(
  ({ value, max = 100, size = 'md', label, showValue = false, variant = 'default', className = '' }, ref) => {
    const percentage = Math.min(Math.max((value / max) * 100, 0), 100);

    const variants = {
      default: 'progress-default',
      success: 'progress-success',
      warning: 'progress-warning',
      danger: 'progress-danger',
    };

    const sizeClasses = {
      sm: 'progress-sm',
      md: 'progress-md',
      lg: 'progress-lg',
    };

    return (
      <div ref={ref} className={`progress ${variants[variant]} ${sizeClasses[size]} ${className}`} role="progressbar" aria-valuenow={value} aria-valuemin={0} aria-valuemax={max} aria-label={label}>
        {label && <div className="progress-label">{label}</div>}
        <div className="progress-track">
          <div
            className="progress-fill"
            style={{ width: `${percentage}%` }}
            aria-hidden="true"
          />
        </div>
        {showValue && <div className="progress-value">{Math.round(percentage)}%</div>}
      </div>
    );
  }
);

Progress.displayName = 'Progress';

export interface SkeletonProps {
  variant?: 'text' | 'circular' | 'rectangular';
  width?: string | number;
  height?: string | number;
  lines?: number;
  className?: string;
}

export const Skeleton = React.forwardRef<HTMLDivElement, SkeletonProps>(
  ({ variant = 'text', width = '100%', height, lines = 1, className = '' }, ref) => {
    const baseStyles: React.CSSProperties = {
      width: typeof width === 'number' ? `${width}px` : width,
      height: typeof height === 'number' ? `${height}px` : height,
    };

    return (
      <div ref={ref} className={`skeleton ${className}`} aria-hidden="true" data-testid="skeleton">
        {variant === 'circular' && (
          <div className="skeleton-circle" style={baseStyles} />
        )}
        {variant === 'rectangular' && (
          <div className="skeleton-rect" style={baseStyles} />
        )}
        {variant === 'text' && (
          <div className="skeleton-text" style={{ ...baseStyles }} data-lines={lines}>
            {Array.from({ length: lines }).map((_, i) => (
              <div key={i} className="skeleton-line" />
            ))}
          </div>
        )}
      </div>
    );
  }
);

Skeleton.displayName = 'Skeleton';

export interface EmptyStateProps {
  icon?: React.ReactNode;
  title: string;
  description?: string;
  action?: {
    label: string;
    onClick: () => void;
  };
  className?: string;
}

export const EmptyState = React.forwardRef<HTMLDivElement, EmptyStateProps>(
  ({ icon, title, description, action, className = '' }, ref) => {
    return (
      <div ref={ref} className={`empty-state ${className}`}>
        {icon && <div className="empty-state-icon" aria-hidden="true">{icon}</div>}
        <p className="empty-state-title">{title}</p>
        {description && <p className="empty-state-description">{description}</p>}
        {action && (
          <button className="empty-state-action btn btn-primary btn-sm" onClick={action.onClick}>
            {action.label}
          </button>
        )}
      </div>
    );
  }
);

EmptyState.displayName = 'EmptyState';

export interface ErrorStateProps {
  icon?: React.ReactNode;
  title: string;
  message?: string;
  onRetry?: () => void;
  retryLabel?: string;
  className?: string;
}

export const ErrorState = React.forwardRef<HTMLDivElement, ErrorStateProps>(
  ({ icon, title, message, onRetry, retryLabel = 'Try again', className = '' }, ref) => {
    return (
      <div ref={ref} className={`error-state ${className}`}>
        {icon && <div className="error-state-icon" aria-hidden="true">{icon}</div>}
        <p className="error-state-title">{title}</p>
        {message && <p className="error-state-message">{message}</p>}
        {onRetry && (
          <button className="error-state-action btn btn-primary btn-sm" onClick={onRetry}>
            <Loader2 className="btn-spinner" />
            {retryLabel}
          </button>
        )}
      </div>
    );
  }
);

ErrorState.displayName = 'ErrorState';