import React from 'react';

export type InputType = 'text' | 'search' | 'email' | 'password' | 'number';

export interface InputProps extends Omit<React.InputHTMLAttributes<HTMLInputElement>, 'size'> {
  label?: string;
  helperText?: string;
  error?: string;
  size?: 'sm' | 'md' | 'lg';
  leftIcon?: React.ReactNode;
  rightIcon?: React.ReactNode;
  type?: InputType;
}

export const Input = React.forwardRef<HTMLInputElement, InputProps>(
  (
    {
      label,
      helperText,
      error,
      size = 'md',
      leftIcon,
      rightIcon,
      type = 'text',
      className = '',
      id,
      disabled,
      required,
      ...props
    },
    ref
  ) => {
    const inputId = id || React.useId();
    const helperId = helperText ? `${inputId}-helper` : undefined;
    const errorId = error ? `${inputId}-error` : undefined;

    const sizeClasses: Record<'sm' | 'md' | 'lg', string> = {
      sm: 'input-sm',
      md: 'input-md',
      lg: 'input-lg',
    };

    const describedBy = [helperId, errorId].filter(Boolean).join(' ') || undefined;

    return (
      <div className={`input-wrapper ${sizeClasses[size]} ${className}`}>
        {label && (
          <label htmlFor={inputId} className="input-label">
            {label}
            {required && <span className="input-required" aria-hidden="true">*</span>}
          </label>
        )}
        <div className="input-inner">
          {leftIcon && <span className="input-icon input-icon-left" aria-hidden="true">{leftIcon}</span>}
          <input
            ref={ref}
            id={inputId}
            type={type}
            disabled={disabled}
            required={required}
            className={`input ${error ? 'input-error' : ''}`}
            aria-invalid={error ? 'true' : 'false'}
            aria-describedby={describedBy}
            {...props}
          />
          {rightIcon && <span className="input-icon input-icon-right" aria-hidden="true">{rightIcon}</span>}
        </div>
        {error && (
          <p id={errorId} className="input-error-text" role="alert">
            {error}
          </p>
        )}
        {helperText && !error && (
          <p id={helperId} className="input-helper-text">
            {helperText}
          </p>
        )}
      </div>
    );
  }
);

Input.displayName = 'Input';