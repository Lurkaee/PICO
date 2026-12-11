import React from 'react';

export type BadgeVariant =
  | 'neutral'
  | 'success'
  | 'warning'
  | 'danger'
  | 'info'
  | 'public'
  | 'internal'
  | 'sensitive'
  | 'secret';

export interface BadgeProps {
  children: React.ReactNode;
  variant?: BadgeVariant;
  size?: 'sm' | 'md';
  className?: string;
  dot?: boolean;
}

const variantClasses: Record<BadgeVariant, string> = {
  neutral: 'badge-neutral',
  success: 'badge-success',
  warning: 'badge-warning',
  danger: 'badge-danger',
  info: 'badge-info',
  public: 'badge-public',
  internal: 'badge-internal',
  sensitive: 'badge-sensitive',
  secret: 'badge-secret',
};

const sizeClasses: Record<'sm' | 'md', string> = {
  sm: 'badge-sm',
  md: 'badge-md',
};

export const Badge = React.forwardRef<HTMLSpanElement, BadgeProps>(
  ({ children, variant = 'neutral', size = 'md', className = '', dot = false }, ref) => {
    return (
      <span
        ref={ref}
        className={`badge ${variantClasses[variant]} ${sizeClasses[size]} ${dot ? 'badge-dot' : ''} ${className}`}
      >
        {dot && <span className="badge-dot-indicator" aria-hidden="true" />}
        {children}
      </span>
    );
  }
);

Badge.displayName = 'Badge';