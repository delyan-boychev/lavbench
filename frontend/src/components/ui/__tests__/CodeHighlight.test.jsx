import React from 'react';
import { describe, it, expect } from 'vitest';
import { render } from '@testing-library/react';
import CodeHighlight from '../CodeHighlight';

describe('CodeHighlight', () => {
  it('colours Python tokens with the Prism classes', () => {
    const { container } = render(<CodeHighlight code={'def run():\n    return 1'} />);
    expect(container.querySelector('.token.keyword')).toHaveTextContent('def');
    expect(container.querySelector('.token.function')).toHaveTextContent('run');
    expect(container.querySelector('code')).toHaveTextContent('def run(): return 1');
  });

  it('shows markup in the code as text, never as elements', () => {
    const code = '"<script>alert(1)</script>" + \'<img src=x onerror="alert(2)">\' & 1 > 0';
    const { container } = render(<CodeHighlight code={code} />);
    const block = container.querySelector('code');
    expect(block.querySelector('script, img')).toBeNull();
    expect(block.textContent).toBe(code);
  });
});
