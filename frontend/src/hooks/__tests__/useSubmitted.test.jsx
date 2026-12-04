import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { useSubmitted } from '../useSubmitted';

const { mockNavigate } = vi.hoisted(() => ({ mockNavigate: vi.fn() }));

vi.mock('react-router', async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mockNavigate,
}));

describe('useSubmitted', () => {
  let client;

  beforeEach(() => {
    vi.clearAllMocks();
    client = new QueryClient();
  });

  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );

  it('refreshes the task list and runs left, then opens My submissions', () => {
    const invalidate = vi.spyOn(client, 'invalidateQueries');
    const { result } = renderHook(() => useSubmitted('c1', 't1'), { wrapper });

    result.current('s9');

    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['submissions', 't1'] });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['my-status', 'c1'] });
    expect(mockNavigate).toHaveBeenCalledWith('/challenges/c1/submissions', {
      state: { submissionId: 's9', submitted: true },
    });
  });
});
