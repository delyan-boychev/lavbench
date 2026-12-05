import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import FileUploader from '../FileUploader';

function createFile(name, _size = 1024, type = 'text/plain') {
  return new File(['test'], name, { type });
}

describe('FileUploader Component', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders label, description, and required badge', () => {
    render(<FileUploader label="Upload Files" description="Select your files" required />);

    expect(screen.getByText('Upload Files')).toBeInTheDocument();
    expect(screen.getByText('Select your files')).toBeInTheDocument();
    expect(screen.getByText('*')).toBeInTheDocument();
  });

  it('accepts file selection via input change', () => {
    const handleChange = vi.fn();
    const files = [createFile('test.txt')];
    render(<FileUploader onChange={handleChange} />);

    const fileInput = document.querySelector('input[type="file"]');
    fireEvent.change(fileInput, { target: { files } });

    expect(handleChange).toHaveBeenCalled();
  });

  it('displays selected file names', () => {
    const files = [createFile('document.pdf'), createFile('image.png')];
    render(<FileUploader files={files} />);

    expect(screen.getByText('document.pdf')).toBeInTheDocument();
    expect(screen.getByText('image.png')).toBeInTheDocument();
  });

  it('calls onChange when files change', () => {
    const handleChange = vi.fn();
    const files = [createFile('test.txt')];
    render(<FileUploader onChange={handleChange} />);

    const fileInput = document.querySelector('input[type="file"]');
    fireEvent.change(fileInput, { target: { files } });

    expect(handleChange).toHaveBeenCalled();
  });

  it('respects maxFiles limit', () => {
    const files = [createFile('file1.txt'), createFile('file2.txt'), createFile('file3.txt')];
    const handleChange = vi.fn();
    render(<FileUploader onChange={handleChange} maxFiles={2} multiple />);

    const fileInput = document.querySelector('input[type="file"]');
    fireEvent.change(fileInput, { target: { files } });

    expect(handleChange).toHaveBeenCalled();
    const result = handleChange.mock.calls[0][0];
    const merged = result([]);
    expect(merged.length).toBeLessThanOrEqual(2);
  });

  it('warns in a notice once the file limit is reached', () => {
    render(
      <FileUploader files={[createFile('a.txt'), createFile('b.txt')]} maxFiles={2} multiple />,
    );
    expect(
      screen.getByText('Maximum of 2 files reached. Remove some to add new ones.'),
    ).toHaveClass('text-amber-300');
  });

  it('names the missing required files in a warning badge', () => {
    render(<FileUploader label="Files" requiredFiles={['labels.parquet']} />);
    expect(screen.getByText('Missing: labels.parquet')).toHaveClass('rounded-full');
  });

  it('shows existing files with delete button', () => {
    const existingFiles = [
      { filename: 'existing1.txt', size_bytes: 2048 },
      { filename: 'existing2.txt', size_bytes: 4096 },
    ];

    render(<FileUploader existingFiles={existingFiles} />);

    expect(screen.getByText('existing1.txt')).toBeInTheDocument();
    expect(screen.getByText('existing2.txt')).toBeInTheDocument();
    const deleteButtons = screen.getAllByText('Delete');
    expect(deleteButtons).toHaveLength(2);
  });

  it('removes existing file on delete button click', () => {
    const handleRemoveExisting = vi.fn();
    const existingFiles = [{ filename: 'existing1.txt', size_bytes: 2048 }];

    render(<FileUploader existingFiles={existingFiles} onRemoveExisting={handleRemoveExisting} />);

    fireEvent.click(screen.getByText('Delete'));

    expect(handleRemoveExisting).toHaveBeenCalledWith('existing1.txt');
  });

  it('accepts the same file picked twice in a row', () => {
    const handleChange = vi.fn();
    const file = createFile('train.csv');
    render(<FileUploader onChange={handleChange} />);

    const fileInput = document.querySelector('input[type="file"]');
    const setValue = vi.spyOn(fileInput, 'value', 'set');
    fireEvent.change(fileInput, { target: { files: [file] } });
    expect(setValue).toHaveBeenCalledWith('');
    fireEvent.change(fileInput, { target: { files: [file] } });

    expect(handleChange).toHaveBeenCalledTimes(2);
    expect(handleChange).toHaveBeenLastCalledWith([file]);
  });

  it('adds dropped files without duplicating names already selected', () => {
    const existing = createFile('train.csv');
    const dropped = [createFile('train.csv'), createFile('test.csv')];
    let next;
    const handleChange = vi.fn((update) => {
      next = update([existing]);
    });
    render(<FileUploader multiple files={[existing]} onChange={handleChange} />);

    const zone = document.querySelector('input[type="file"]').closest('label');
    fireEvent.drop(zone, { dataTransfer: { types: ['Files'], files: dropped } });

    expect(handleChange).toHaveBeenCalledTimes(1);
    expect(next.map((f) => f.name)).toEqual(['train.csv', 'test.csv']);
  });

  it('validates required files', () => {
    render(<FileUploader required />);

    const hiddenInput = document.querySelector('input[type="text"][required]');
    expect(hiddenInput).toBeInTheDocument();
    expect(hiddenInput).toHaveAttribute('aria-hidden', 'true');
  });
});
