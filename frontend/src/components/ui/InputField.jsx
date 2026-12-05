import React, { useState, useRef, useEffect, useId } from 'react';
import { useTranslation } from 'react-i18next';

export default function InputField({
  label,
  type = 'text',
  value,
  onChange,
  placeholder = '',
  required = false,
  disabled = false,
  className = '',
  hint = '',
  id = '',
  multiline = false,
  rows = 4,
  monospace = false,
  min = undefined,
  max = undefined,
  error = '',
  autoComplete = undefined,
  endAdornment = null,
}) {
  const { t } = useTranslation();
  const [missing, setMissing] = useState(false);
  const inputRef = useRef(null);
  const fallbackId = useId();
  const inputId = id || fallbackId;

  useEffect(() => {
    if (value) setMissing(false); // eslint-disable-line react-hooks/set-state-in-effect
  }, [value]);

  const handleInvalid = (e) => {
    e.preventDefault();
    setMissing(true);
  };

  // A message from the server (error) wins over the browser's required check
  const message = error || (missing ? t('common.required_field_input') : '');
  const errorId = `${inputId}-error`;
  const sharedClassName = `surface-input ${
    message ? '!border-rose-500/60 !ring-1 !ring-rose-500/30' : ''
  }`;
  const errorProps = message ? { 'aria-invalid': true, 'aria-describedby': errorId } : {};

  return (
    <div className={`flex flex-col gap-1.5 ${className}`}>
      {label && (
        <label htmlFor={inputId} className="text-xs font-semibold text-slate-300">
          {label}
          {required && <span className="text-rose-500 ml-1">*</span>}
        </label>
      )}
      {multiline ? (
        <textarea
          ref={inputRef}
          id={inputId}
          rows={rows}
          className={`${sharedClassName} resize-y ${monospace ? 'font-mono' : 'font-sans'}`}
          value={value}
          onChange={onChange}
          placeholder={placeholder}
          required={required}
          disabled={disabled}
          spellCheck={monospace ? false : undefined}
          onInvalid={required ? handleInvalid : undefined}
          {...errorProps}
        />
      ) : (
        // A control inside the field (for example "Show password") sits at its right edge
        <div className={endAdornment ? 'relative' : 'contents'}>
          <input
            ref={inputRef}
            id={inputId}
            type={type}
            className={`${sharedClassName} ${endAdornment ? 'w-full pr-11' : ''}`}
            value={value}
            onChange={onChange}
            placeholder={placeholder}
            required={required}
            disabled={disabled}
            min={min}
            max={max}
            autoComplete={autoComplete}
            onInvalid={required ? handleInvalid : undefined}
            {...errorProps}
          />
          {endAdornment && (
            <div className="absolute inset-y-0 right-1 flex items-center">{endAdornment}</div>
          )}
        </div>
      )}
      {message && (
        <p id={errorId} className="text-[11px] text-rose-400 font-medium animate-fadein">
          {message}
        </p>
      )}
      {!message && hint && <p className="text-[10px] text-slate-400 mt-1 leading-normal">{hint}</p>}
    </div>
  );
}
