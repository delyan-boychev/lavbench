import React from 'react';
import { describe, it, expect } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import CodePreview from '../CodePreview';

const cells = [
  { id: 1, type: 'code', source: 'x = 1' },
  { id: 2, type: 'code', source: 'print(x)', output: '1' },
];

describe('CodePreview', () => {
  it('shows a saved output only once its cell is expanded', () => {
    render(<CodePreview cells={cells} />);
    expect(screen.queryByTestId('cell-output')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: /Cell \[0\]/ }));
    expect(screen.queryByTestId('cell-output')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /Cell \[1\]/ }));
    expect(screen.getByTestId('cell-output')).toHaveTextContent('1');
  });

  it('offers no selection unless asked', () => {
    render(<CodePreview cells={cells} />);
    expect(screen.queryAllByRole('checkbox')).toHaveLength(0);
  });
});
