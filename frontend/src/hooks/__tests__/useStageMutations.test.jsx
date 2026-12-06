import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import api from '../../services/ApiService';
import { useExtendEnd } from '../useStageMutations';

vi.mock('../../services/ApiService', () => ({ default: { post: vi.fn() } }));

function setup() {
  const client = new QueryClient();
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { client, wrapper };
}

describe('useExtendEnd', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.post.mockResolvedValue({ ok: true, status: 200, data: {} });
  });

  it.each([
    ['s1', '/challenges/c1/stages/s1/extension'],
    [null, '/challenges/c1/extension'],
  ])(
    'extends stage %s through its route and refreshes what shows the end',
    async (stageId, url) => {
      const { client, wrapper } = setup();
      const invalidate = vi.spyOn(client, 'invalidateQueries');
      const { result } = renderHook(() => useExtendEnd(), { wrapper });
      await act(() =>
        result.current.mutateAsync({
          challengeId: 'c1',
          stageId,
          end_time: 'x',
          reason: 'because',
        }),
      );
      expect(api.post).toHaveBeenCalledWith(url, { end_time: 'x', reason: 'because' });
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ['admin-challenges'] });
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ['environment', 'c1'] });
    },
  );
});
