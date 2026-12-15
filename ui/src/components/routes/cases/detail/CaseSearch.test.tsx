/// <reference types="vitest" />
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { HowlerSearchResponse } from 'api/search';
import type { FuzzySearchItem } from 'api/v2/fuzzy';
import { setupContextSelectorMock, setupLocalStorageMock } from 'tests/mocks';
import { createMockCase, createMockEvent, createMockHit } from 'tests/utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';

// ---------------------------------------------------------------------------
// Setup common mocks
// ---------------------------------------------------------------------------

setupContextSelectorMock();
const mockLocalStorage = setupLocalStorageMock();

const mockFuzzyPost = vi.hoisted(() => vi.fn());
const mockCaseGet = vi.hoisted(() => vi.fn());
const mockLoadRecords = vi.hoisted(() => vi.fn());
const mockRecordListProps = vi.hoisted(() => ({ current: [] as Array<Record<string, any>> }));

vi.mock('api', () => ({
  default: {
    v2: {
      fuzzy: {
        post: (...args: unknown[]) => mockFuzzyPost(...args)
      },
      case: { get: (caseId: string) => mockCaseGet(caseId) }
    }
  }
}));

// Stub cards; the RecordContext wrapper verifies CaseSearch hydrates fuzzy hits/events.
vi.mock('components/elements/hit/HitCard', () => ({
  default: ({ id }: { id?: string }) => <div id={`hit-card-${id}`}>Hit {id}</div>
}));
vi.mock('components/elements/event/EventCard', () => ({
  default: ({ id }: { id?: string }) => <div id={`event-card-${id}`}>Event {id}</div>
}));
vi.mock('components/elements/case/CaseCard', () => ({
  default: ({ caseId }: { caseId?: string }) => <div id={`case-card-${caseId}`}>Case {caseId}</div>
}));

vi.mock('components/elements/record/RecordList', () => ({
  default: ({
    items,
    getItemKey,
    getItemId,
    isSelectable,
    renderItem,
    getNavigationTarget,
    getNavigationLabel,
    ...props
  }: any) => {
    mockRecordListProps.current.push(props);
    return (
      <div>
        {items.map((item: any) => (
          <Fragment key={getItemKey(item)}>
            {renderItem(item, (content: React.ReactNode) => {
              const target = getNavigationTarget(item);
              return (
                <div data-record-id={isSelectable(item) ? getItemId(item) : undefined}>
                  {content}
                  {target && <a href={target} aria-label={getNavigationLabel(item)} />}
                </div>
              );
            })}
          </Fragment>
        ))}
      </div>
    );
  }
}));

// ---------------------------------------------------------------------------
// Import after mocks
// ---------------------------------------------------------------------------
import { ParameterContext } from 'components/app/providers/ParameterProvider';
import { RecordContext } from 'components/app/providers/RecordProvider';
import i18n from 'i18n';
import { Fragment, useState } from 'react';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter, Outlet, Route, Routes } from 'react-router';
import CaseSearch from './CaseSearch';

const parentCase = createMockCase({
  case_id: 'parent-case',
  items: [
    { type: 'case', id: 'child-1-item', name: 'child-one', value: 'child-1' } as any,
    { type: 'case', id: 'child-2-item', name: 'child-two', value: 'child-2' } as any,
    { type: 'hit', id: 'hit-123', value: 'hit-123' } as any,
    { type: 'event', id: 'event-456', value: 'event-456' } as any
  ]
});

// Helper to make a response object
const makeResponse = (
  overrides?: Partial<HowlerSearchResponse<FuzzySearchItem>>
): HowlerSearchResponse<FuzzySearchItem> => ({
  items: [],
  offset: 0,
  rows: 25,
  total: 0,
  ...overrides
});

describe('CaseSearch', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockLocalStorage.clear();
    mockRecordListProps.current = [];
    mockLoadRecords.mockReset();
    mockCaseGet.mockImplementation(async (caseId: string) =>
      caseId === 'child-1'
        ? createMockCase({
            case_id: 'child-1',
            items: [{ type: 'hit', id: 'child-hit-item', name: 'child-hit', value: 'nested-hit' } as any]
          })
        : undefined
    );
  });

  const MakeWrapper = ({ children }: { children: React.ReactNode }) => {
    const [query, setQuery] = useState('');
    const [indexes] = useState<string[]>([]);
    return (
      <MemoryRouter initialEntries={['/case']}>
        <I18nextProvider i18n={i18n as any}>
          <ParameterContext.Provider value={{ indexes, query, setQuery } as any}>
            <RecordContext.Provider value={{ records: {}, selectedRecords: [], loadRecords: mockLoadRecords } as any}>
              <Routes>
                <Route path="/case" element={<Outlet context={parentCase} />}>
                  <Route index element={children} />
                </Route>
              </Routes>
            </RecordContext.Provider>
          </ParameterContext.Provider>
        </I18nextProvider>
      </MemoryRouter>
    );
  };

  it('renders SearchTotal and pagination after a successful search', async () => {
    const hit = createMockHit({ howler: { id: 'hit-1' } });
    const event = createMockEvent({ howler: { id: 'event-1' } });

    mockFuzzyPost.mockResolvedValueOnce(
      makeResponse({ items: [hit as any, event as any], total: 100, rows: 25, offset: 0 })
    );

    render(<CaseSearch />, { wrapper: MakeWrapper });

    // Trigger search by clicking the button in FuzzySearchBar
    // First, type a query into the input and click the search icon
    const user = userEvent.setup();
    const input = screen.getByTestId('fuzzy-search-input') as HTMLInputElement;
    await user.type(input, 'howler.id:*');
    await user.click(screen.getByTestId('fuzzy-search-button'));

    await waitFor(() => {
      // Total text appears
      expect(screen.getByText(/Showing 1 to 2 of 100 results/)).toBeInTheDocument();
      // Pagination navigation renders
      expect(screen.getByRole('navigation')).toBeInTheDocument();
    });
  });

  it('calls fuzzy search with default indexes when none selected', async () => {
    mockFuzzyPost.mockResolvedValueOnce(makeResponse({ items: [], total: 0 }));

    render(<CaseSearch />, { wrapper: MakeWrapper });

    const user = userEvent.setup();
    const input = screen.getByTestId('fuzzy-search-input') as HTMLInputElement;
    await user.type(input, 'test');
    await user.click(screen.getByTestId('fuzzy-search-button'));

    await waitFor(() => {
      expect(mockFuzzyPost).toHaveBeenCalledTimes(1);
      const arg = mockFuzzyPost.mock.calls[0][0] as any;
      expect(arg.query).toBe('test');
      expect(arg.rows).toBe(25);
      expect(arg.offset).toBe(0);
      expect(arg.indexes).toEqual(['case', 'hit', 'event']);
      // When indexes array is empty, CaseSearch uses defaults
      // Filters are included when case context exists; exact text is implementation detail
    });
  });

  it('renders appropriate cards for hit, event and case items', async () => {
    const hit = { ...createMockHit({ howler: { id: 'hit-123' } }), _score: 1 } as any;
    const event = { ...createMockEvent({ howler: { id: 'event-456' } }), _score: 1 } as any;
    const caseItem: FuzzySearchItem = { __index: 'case', case_id: 'case-789', _score: 1 } as any;

    mockFuzzyPost.mockResolvedValueOnce(makeResponse({ items: [hit, event, caseItem], total: 3, offset: 0 }));

    render(<CaseSearch />, { wrapper: MakeWrapper });

    const user = userEvent.setup();
    const input = screen.getByTestId('fuzzy-search-input') as HTMLInputElement;
    await user.type(input, 'anything');
    await user.click(screen.getByTestId('fuzzy-search-button'));

    await waitFor(() => {
      expect(screen.getByTestId('hit-card-hit-123')).toBeInTheDocument();
      expect(screen.getByTestId('event-card-event-456')).toBeInTheDocument();
      expect(screen.getByTestId('case-card-case-789')).toBeInTheDocument();
    });

    expect(screen.getAllByRole('link').map(link => link.getAttribute('href'))).toEqual([
      '/cases/parent-case/hit-123',
      '/cases/parent-case/event-456',
      '/cases/case-789'
    ]);
    expect(mockLoadRecords).toHaveBeenCalledWith([hit, event]);
    expect(mockCaseGet).not.toHaveBeenCalled();
    expect(mockRecordListProps.current[0]).toHaveProperty('selectOnPlainClick', false);
    expect(mockRecordListProps.current[0]).toHaveProperty('showFilterActions', false);
  });

  it('updates offset via pagination and re-runs search', async () => {
    // First response with 100 total and 25 rows; clicking page 2 should set offset=25
    mockFuzzyPost
      .mockResolvedValueOnce(makeResponse({ items: [], total: 100, rows: 25, offset: 0 }))
      .mockResolvedValueOnce(makeResponse({ items: [], total: 100, rows: 25, offset: 25 }));

    render(<CaseSearch />, { wrapper: MakeWrapper });

    const user = userEvent.setup();
    const input = screen.getByTestId('fuzzy-search-input') as HTMLInputElement;
    await user.type(input, 'page');
    await user.click(screen.getByTestId('fuzzy-search-button'));

    await waitFor(() => {
      expect(screen.getByRole('navigation')).toBeInTheDocument();
    });

    await user.click(screen.getByText('2'));

    await waitFor(() => {
      // Second call should include offset 25
      const second = mockFuzzyPost.mock.calls[1][0] as any;
      expect(second.offset).toBe(25);
    });
  });

  it('shows error text when search fails', async () => {
    mockFuzzyPost.mockRejectedValueOnce(new Error('Boom'));

    render(<CaseSearch />, { wrapper: MakeWrapper });
    const user = userEvent.setup();
    const input = screen.getByTestId('fuzzy-search-input') as HTMLInputElement;
    await user.type(input, 'bad');
    await user.click(screen.getByTestId('fuzzy-search-button'));

    await waitFor(() => {
      expect(screen.getByText('Boom')).toBeInTheDocument();
    });
  });

  it('links fuzzy results in a child case through the child case item path', async () => {
    const childHit = { ...createMockHit({ howler: { id: 'nested-hit', related: ['child-1'] } }), _score: 1 } as any;
    mockFuzzyPost.mockResolvedValueOnce(makeResponse({ items: [childHit], total: 1 }));

    render(<CaseSearch />, { wrapper: MakeWrapper });
    expect(mockCaseGet).not.toHaveBeenCalled();

    const user = userEvent.setup();
    await user.type(screen.getByTestId('fuzzy-search-input'), 'child hit');
    await user.click(screen.getByTestId('fuzzy-search-button'));

    expect(await screen.findByRole('link', { name: /Open Hit nested-hit/ })).toHaveAttribute(
      'href',
      '/cases/parent-case/child-one/child-hit'
    );
  });

  it('navigates a child-case fuzzy card using its parent case item path', async () => {
    const childCase: FuzzySearchItem = {
      __index: 'case',
      case_id: 'child-1',
      title: 'Child case',
      _score: 1
    };
    mockFuzzyPost.mockResolvedValueOnce(makeResponse({ items: [childCase], total: 1 }));

    render(<CaseSearch />, { wrapper: MakeWrapper });

    const user = userEvent.setup();
    await user.type(screen.getByTestId('fuzzy-search-input'), 'child case');
    await user.click(screen.getByTestId('fuzzy-search-button'));

    expect(await screen.findByRole('link', { name: 'Open item Child case' })).toHaveAttribute(
      'href',
      '/cases/parent-case/child-one'
    );
  });
});
