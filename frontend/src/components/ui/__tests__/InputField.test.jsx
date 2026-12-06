import React from 'react';
import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import InputField from '../InputField';

describe('InputField Component', () => {
  it('renders input with label and placeholder', () => {
    render(
      <InputField label="Username" placeholder="Enter username" value="" onChange={() => {}} />,
    );
    expect(screen.getByLabelText('Username')).toBeInTheDocument();
    expect(screen.getByPlaceholderText('Enter username')).toBeInTheDocument();
  });

  it('renders asterisk when required is true', () => {
    render(<InputField label="Email" required={true} value="" onChange={() => {}} />);
    expect(screen.getByText('*')).toBeInTheDocument();
  });

  it('displays hint text when provided', () => {
    render(
      <InputField
        label="Password"
        hint="Must be at least 8 characters"
        value=""
        onChange={() => {}}
      />,
    );
    expect(screen.getByText('Must be at least 8 characters')).toBeInTheDocument();
  });

  it('triggers onChange handler when value changes', () => {
    const handleChange = vi.fn();
    render(<InputField label="Name" value="" onChange={handleChange} />);

    const input = screen.getByLabelText('Name');
    fireEvent.change(input, { target: { value: 'John' } });

    expect(handleChange).toHaveBeenCalledTimes(1);
  });

  it('respects the disabled state', () => {
    render(<InputField label="Disabled Input" disabled={true} value="" onChange={() => {}} />);
    expect(screen.getByLabelText('Disabled Input')).toBeDisabled();
  });

  it('uses custom id when provided', () => {
    render(<InputField label="Custom ID Input" id="my-unique-id" value="" onChange={() => {}} />);
    const input = screen.getByLabelText('Custom ID Input');
    expect(input).toHaveAttribute('id', 'my-unique-id');
  });

  it('generates unique fallback ids when no id is provided', () => {
    render(
      <>
        <InputField label="Repeated Label" value="" onChange={() => {}} />
        <InputField label="Repeated Label" value="" onChange={() => {}} />
      </>,
    );
    const [firstInput, secondInput] = screen.getAllByLabelText('Repeated Label');

    expect(firstInput.id).toBeTruthy();
    expect(secondInput.id).toBeTruthy();
    expect(firstInput.id).not.toBe(secondInput.id);
  });

  it('shows a server error under the field instead of the hint', () => {
    render(
      <InputField
        label="Work space"
        hint="10 to 98 GiB"
        error="Work space must be between 10 and 98 GiB."
        value="5"
        onChange={() => {}}
      />,
    );
    const input = screen.getByLabelText('Work space');
    const message = screen.getByText('Work space must be between 10 and 98 GiB.');
    expect(input).toHaveAttribute('aria-invalid', 'true');
    expect(input).toHaveAttribute('aria-describedby', message.id);
    expect(screen.queryByText('10 to 98 GiB')).not.toBeInTheDocument();
  });
  it('writes code in a monospace box without spell checking', () => {
    const { rerender } = render(
      <InputField label="Requirements" multiline monospace value="" onChange={() => {}} />,
    );
    const box = screen.getByLabelText('Requirements');
    expect(box).toHaveClass('font-mono');
    expect(box).toHaveAttribute('spellcheck', 'false');
    rerender(<InputField label="Requirements" multiline value="" onChange={() => {}} />);
    expect(screen.getByLabelText('Requirements')).toHaveClass('font-sans');
    expect(screen.getByLabelText('Requirements')).not.toHaveAttribute('spellcheck');
  });
});
