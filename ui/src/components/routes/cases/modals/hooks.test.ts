import { renderHook } from '@testing-library/react';
import type { Case } from 'models/entities/generated/Case';
import { describe, expect, it } from 'vitest';
import { useFolderOptions } from './hooks';
import type { FolderOption } from './types';

describe('useFolderOptions', () => {
  it('sorts folder paths by displayed label, ignoring case', () => {
    const selectedCase: Case = {
      __index: 'case',
      items: [
        { id: 'z', type: 'folder', name: 'zebra' },
        { id: 'child', type: 'folder', name: 'child', parent: 'a' },
        { id: 'a', type: 'folder', name: 'Apple' },
        { id: 'b', type: 'folder', value: 'banana' },
        { type: 'folder', name: 'No ID' },
        { id: 'hit', type: 'hit', name: 'Ignored' }
      ]
    };

    const { result } = renderHook(() => useFolderOptions(selectedCase));

    expect(result.current).toEqual([
      { id: 'a', label: 'Apple' },
      { id: 'child', label: 'Apple/child' },
      { id: 'b', label: 'banana' },
      { id: 'z', label: 'zebra' }
    ]);
  });

  it('updates options when the selected case changes or is cleared', () => {
    const firstCase: Case = { __index: 'case', items: [{ id: 'one', type: 'folder', name: 'One' }] };
    const secondCase: Case = { __index: 'case', items: [{ id: 'two', type: 'folder', name: 'Two' }] };
    const { result, rerender } = renderHook<FolderOption[], { selectedCase: Case | null }>(
      ({ selectedCase }) => useFolderOptions(selectedCase),
      {
        initialProps: { selectedCase: firstCase }
      }
    );

    expect(result.current).toEqual([{ id: 'one', label: 'One' }]);
    rerender({ selectedCase: secondCase });
    expect(result.current).toEqual([{ id: 'two', label: 'Two' }]);
    rerender({ selectedCase: null });
    expect(result.current).toEqual([]);
  });
});
