import React from 'react';

export interface CardProps {
  children: React.ReactNode;
  className?: string;
  elevated?: boolean;
  interactive?: boolean;
  selected?: boolean;
  header?: React.ReactNode;
  footer?: React.ReactNode;
  onClick?: () => void;
  as?: React.ElementType;
}

export const Card = React.forwardRef<HTMLDivElement, CardProps>(
  (
    {
      children,
      className = '',
      elevated = false,
      interactive = false,
      selected = false,
      header,
      footer,
      onClick,
    },
    ref
  ) => {
    const handleKeyDown = (e: React.KeyboardEvent) => {
      if (onClick && (e.key === 'Enter' || e.key === ' ')) {
        e.preventDefault();
        onClick();
      }
    };

    const isButton = !!onClick;

    if (isButton) {
      return (
        <button
          ref={ref as React.Ref<HTMLButtonElement>}
          className={`card ${elevated ? 'card-elevated' : ''} ${interactive ? 'card-interactive' : ''} ${selected ? 'card-selected' : ''} ${className}`}
          onClick={onClick}
          onKeyDown={handleKeyDown}
          tabIndex={0}
          role="button"
          aria-pressed={selected}
          type="button"
        >
          {header && <div className="card-header">{header}</div>}
          <div className="card-content">{children}</div>
          {footer && <div className="card-footer">{footer}</div>}
        </button>
      );
    }

    return (
      <div
        ref={ref}
        className={`card ${elevated ? 'card-elevated' : ''} ${interactive ? 'card-interactive' : ''} ${selected ? 'card-selected' : ''} ${className}`}
      >
        {header && <div className="card-header">{header}</div>}
        <div className="card-content">{children}</div>
        {footer && <div className="card-footer">{footer}</div>}
      </div>
    );
  }
);

Card.displayName = 'Card';