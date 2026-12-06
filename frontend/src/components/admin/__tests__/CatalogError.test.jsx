import React from 'react';
import { describe, it, expect, vi } from 'vitest';
import { fireEvent, screen } from '@testing-library/react';
import { renderWithProviders } from '../../../test-utils';
import CatalogError from '../CatalogError';

describe('CatalogError', () => {
  it('says the environment cannot change now and retries the catalog', () => {
    const refetch = vi.fn();
    renderWithProviders(<CatalogError catalog={{ refetch }} />);
    expect(screen.getByRole('alert')).toHaveTextContent(
      'Could not load the environment choices from nanoColab',
    );
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });
});
