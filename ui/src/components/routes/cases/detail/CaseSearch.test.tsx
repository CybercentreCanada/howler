/// <reference types="vitest" />
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { HowlerSearchResponse } from 'api/search';
import type { FuzzySearchItem } from 'api/v2/fuzzy';
import type { Item } from 'models/entities/generated/Item';
import MockLocalStorage from 'tests/MockLocalStorage';
import { createMockCase, createMockEvent, createMockHit } from 'tests/utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';

// ---------------------------------------------------------------------------
// Setup common mocks
// ---------------------------------------------------------------------------

const mockLocalStorage: Storage = new MockLocalStorage() as any;
Object.defineProperty(window, 'localStorage', { value: mockLocalStorage, writable: true });

const mockFuzzyPost = vi.hoisted(() => vi.fn());
const mockCaseGet = vi.hoisted(() => vi.fn());
const mockDispatchApi = vi.hoisted(() => vi.fn());
const mockUseCase = vi.hoisted(() => vi.fn());
const mockSetSelected = vi.hoisted(() => vi.fn());
const mockSocket = vi.hoisted(() => ({
  addListener: vi.fn(),
  removeListener: vi.fn(),
  emit: vi.fn(),
  open: false,
  fetchViewers: vi.fn().mockResolvedValue(undefined)
}));
const mockRecordContextMenuProps = vi.hoisted(() => ({ current: [] as Array<Record<string, any>> }));

vi.mock('api', () => ({
  default: {
    v2: {
      fuzzy: {
        post: (...args: unknown[]) => mockFuzzyPost(...args)
      },
      case: { get: (caseId: string) => mockCaseGet(caseId) },
      search: { post: (_indexes: string[], body: unknown) => body }
    }
  }
}));

vi.mock('components/hooks/useMyApi', () => ({
  default: () => ({ dispatchApi: mockDispatchApi })
}));

// Keep the shared list and router real; only stub its unrelated context-menu actions.
vi.mock('components/elements/record/RecordContextMenu', () => ({
  default: ({ children, ...props }: any) => {
    mockRecordContextMenuProps.current.push(props);
    return <div id="search-results">{children}</div>;
  }
}));

// Keep HitCard's real cache selector and getRecord effect while stubbing visual children.
vi.mock('components/elements/display/HowlerCard', () => ({
  default: ({ children, id }: any) => <div id={id}>{children}</div>
}));
vi.mock('components/elements/hit/HitBanner', () => ({
  default: () => null
}));
vi.mock('components/elements/hit/HitLabels', () => ({
  default: () => null
}));
vi.mock('components/elements/hit/HitOutline', () => ({
  default: () => null
}));
vi.mock('components/elements/event/EventCard', () => ({
  default: ({ id, event }: any) => (
    <div id={`event-card-${id}`} data-event-id={event?.howler?.id}>
      Event {id}
    </div>
  )
}));
vi.mock('components/elements/case/CaseCard', () => ({
  default: ({ caseId }: { caseId?: string }) => <div id={`case-card-${caseId}`}>Case {caseId}</div>
}));

vi.mock('components/routes/404', () => ({ default: () => <div id="case-item-not-found">Not found</div> }));
vi.mock('components/routes/hits/search/InformationPane', () => ({
  default: ({ selected }: { selected: string }) => <div id="information-pane">{selected}</div>
}));
vi.mock('./CaseDashboard', () => ({
  default: ({ caseId }: { caseId?: string }) => <div id="case-dashboard">{caseId}</div>
}));
vi.mock('./MarkdownPage', () => ({ default: () => <div id="markdown-page" /> }));
vi.mock('./CaseSidebar', () => ({ default: () => null }));
vi.mock('./CaseDetails', () => ({ default: () => null }));
vi.mock('../hooks/useCase', () => ({
  default: (...args: unknown[]) => mockUseCase(...args)
}));

// ---------------------------------------------------------------------------
// Import after mocks
// ---------------------------------------------------------------------------
import { ParameterContext } from 'components/app/providers/ParameterProvider';
import { useRecordContextSelector } from 'components/app/providers/RecordProvider';
import RecordProvider from 'components/app/providers/RecordProvider';
import { SocketContext } from 'components/app/providers/SocketProvider';
import i18n from 'i18n';
import { useEffect, useState, type ReactNode } from 'react';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter, Route, Routes } from 'react-router';
import CaseViewer from '../CaseViewer';
import CaseSearch from './CaseSearch';
import ItemPage from './ItemPage';

const parentCase = createMockCase({
  case_id: 'parent-case',
  items: [
    { type: 'case', id: 'child-1-item', name: 'child-one', value: 'child-1' },
    { type: 'case', id: 'child-2-item', value: 'child-2' },
    { type: 'hit', id: 'hit-123', value: 'hit-123' },
    { type: 'event', id: 'event-456', value: 'event-456' }
  ]
});

const makeChildCase = (caseId: string, itemId: string, recordId: string) =>
  createMockCase({
    case_id: caseId,
    items: [{ type: 'hit', id: itemId, name: recordId, value: recordId } satisfies Item]
  });

let routeCases: Record<string, ReturnType<typeof createMockCase>> = {};

const HydrateRecord = ({ recordId }: { recordId: string }) => {
  const getRecord = useRecordContextSelector(context => context.getRecord);

  useEffect(() => {
    void getRecord(recordId);
  }, [getRecord, recordId]);

  return null;
};

const CachedRecordProbe = () => {
  const record = useRecordContextSelector(context => context.records['hit-123']);
  return (
    <span
      id="cached-record-probe"
      data-record-id={(record as any)?.howler?.id}
      data-hydrated-value={(record as any)?.howler?.data?.[0]}
    />
  );
};

const CachedEventProbe = () => {
  const event = useRecordContextSelector(context => context.records['standalone-event']);
  return <span id="cached-event-probe" data-event-id={(event as any)?.howler?.id} />;
};

const FetchRecordButton = () => {
  const getRecord = useRecordContextSelector(context => context.getRecord);
  return <button onClick={() => void getRecord('hit-123')}>Fetch record</button>;
};

const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(resolvePromise => {
    resolve = resolvePromise;
  });
  return { promise, resolve };
};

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
  let initialEntries = ['/cases/parent-case/search'];

  beforeEach(() => {
    vi.clearAllMocks();
    mockLocalStorage.clear();
    mockRecordContextMenuProps.current = [];
    initialEntries = ['/cases/parent-case/search'];
    mockDispatchApi.mockImplementation(async (request: any) => {
      if (typeof request?.query === 'string' && request.query.startsWith('howler.id:')) {
        return { items: [createMockHit({ howler: { id: request.query.slice('howler.id:'.length) } })] };
      }

      return request;
    });
    routeCases = {
      'parent-case': parentCase,
      'child-1': makeChildCase('child-1', 'child-hit-item', 'nested-hit'),
      'child-2': makeChildCase('child-2', 'child-hit-2-item', 'nested-hit-2')
    };
    mockCaseGet.mockImplementation(async (caseId: string) => routeCases[caseId]);
    mockUseCase.mockImplementation(({ caseId }: { caseId: string }) => ({
      case: routeCases[caseId],
      update: vi.fn(),
      loading: false,
      missing: false
    }));
  });

  const MakeWrapper = ({ children }: { children: ReactNode }) => {
    const [query, setQuery] = useState('');
    const [indexes] = useState<string[]>([]);
    return (
      <MemoryRouter initialEntries={initialEntries}>
        <I18nextProvider i18n={i18n as any}>
          <ParameterContext.Provider
            value={{ indexes, query, setQuery, selected: null, setSelected: mockSetSelected } as any}
          >
            <SocketContext.Provider value={mockSocket as any}>
              <RecordProvider>
                <Routes>
                  {/* Match App.tsx case/detail paths with its real CaseViewer and wildcard ItemPage. */}
                  <Route path="/cases/:id" element={<CaseViewer />}>
                    <Route path="search" element={children} />
                    <Route path="*" element={<ItemPage />} />
                  </Route>
                  <Route path="/hits/:id" element={<div id="hit-detail-route" />} />
                  <Route path="*" element={<div id="router-not-found" />} />
                </Routes>
              </RecordProvider>
            </SocketContext.Provider>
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
      expect(screen.getByRole('navigation', { name: 'pagination navigation' })).toBeInTheDocument();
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
      expect(screen.getByTestId('hit-123')).toBeInTheDocument();
      expect(screen.getByTestId('event-card-event-456')).toBeInTheDocument();
      expect(screen.getByTestId('case-card-case-789')).toBeInTheDocument();
    });

    expect(
      within(screen.getByTestId('search-results'))
        .getAllByRole('link')
        .map(link => link.getAttribute('href'))
    ).toEqual(['/cases/parent-case/hit-123', '/cases/parent-case/event-456', '/cases/case-789']);
    expect(mockCaseGet).not.toHaveBeenCalled();
    expect(mockRecordContextMenuProps.current.at(-1)).toHaveProperty('showFilterActions', false);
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

    const pagination = await screen.findByRole('navigation', { name: 'pagination navigation' });
    await user.click(within(pagination).getByRole('button', { name: 'Go to page 2' }));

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

  it.each([
    [
      'nested hit in a child case',
      { ...createMockHit({ howler: { id: 'nested-hit', related: ['child-1'] } }), _score: 1 } as any,
      /Open Hit nested-hit/,
      '/cases/parent-case/child-one/nested-hit'
    ],
    [
      'child-case card',
      { __index: 'case', case_id: 'child-1', title: 'Child case', _score: 1 } as FuzzySearchItem,
      'Open item Child case',
      '/cases/parent-case/child-one'
    ],
    [
      'nameless child-case card',
      { __index: 'case', case_id: 'child-2', title: 'Unnamed child', _score: 1 } as FuzzySearchItem,
      'Open item Unnamed child',
      '/cases/parent-case/child-2'
    ]
  ])('links %s through its parent case item path', async (_label, item, linkName, expectedHref) => {
    mockFuzzyPost.mockResolvedValueOnce(makeResponse({ items: [item], total: 1 }));

    render(<CaseSearch />, { wrapper: MakeWrapper });
    const user = userEvent.setup();
    await user.type(screen.getByTestId('fuzzy-search-input'), 'child');
    await user.click(screen.getByTestId('fuzzy-search-button'));

    const link = await screen.findByRole('link', { name: linkName });
    expect(link).toHaveAttribute('href', expectedHref);

    await user.click(link);
    if ((item as FuzzySearchItem).__index === 'case') {
      expect(await screen.findByTestId('case-dashboard')).toHaveTextContent((item as any).case_id);
    } else {
      expect(await screen.findByTestId('information-pane')).toHaveTextContent('nested-hit');
    }
  });

  it('does not replace an already hydrated record in the shared cache with a fuzzy result', async () => {
    const hydratedHit = createMockHit({ howler: { id: 'hit-123', data: ['hydrated-payload'] } });
    mockDispatchApi.mockResolvedValue({ items: [hydratedHit] });
    mockFuzzyPost.mockResolvedValueOnce(
      makeResponse({ items: [{ __index: 'hit', howler: { id: 'hit-123' }, _score: 1 } as any], total: 1 })
    );

    render(
      <>
        <CaseSearch />
        <HydrateRecord recordId="hit-123" />
        <CachedRecordProbe />
      </>,
      { wrapper: MakeWrapper }
    );

    await waitFor(() => {
      expect(screen.getByTestId('cached-record-probe')).toHaveAttribute('data-hydrated-value', 'hydrated-payload');
    });

    const user = userEvent.setup();
    await user.type(screen.getByTestId('fuzzy-search-input'), 'cached hit');
    await user.click(screen.getByTestId('fuzzy-search-button'));

    expect(await screen.findByRole('link', { name: /Open Hit hit-123/ })).toBeInTheDocument();
    expect(screen.getByTestId('cached-record-probe')).toHaveAttribute('data-hydrated-value', 'hydrated-payload');
    expect(mockDispatchApi).toHaveBeenCalledTimes(1);
  });

  it('fetches an uncached fuzzy hit once through the real HitCard and RecordProvider', async () => {
    const hydratedHit = createMockHit({ howler: { id: 'hit-123', data: ['hydrated-payload'] } });
    mockDispatchApi.mockResolvedValue({ items: [hydratedHit] });
    mockFuzzyPost.mockResolvedValueOnce(
      makeResponse({ items: [{ __index: 'hit', howler: { id: 'hit-123' }, _score: 1 } as any], total: 1 })
    );

    render(
      <>
        <CaseSearch />
        <CachedRecordProbe />
      </>,
      { wrapper: MakeWrapper }
    );
    const user = userEvent.setup();
    await user.type(screen.getByTestId('fuzzy-search-input'), 'uncached');
    await user.click(screen.getByTestId('fuzzy-search-button'));

    await waitFor(() => {
      expect(screen.getByTestId('cached-record-probe')).toHaveAttribute('data-hydrated-value', 'hydrated-payload');
    });
    expect(mockDispatchApi).toHaveBeenCalledTimes(1);
    expect(mockDispatchApi.mock.calls[0][0]).toMatchObject({ query: 'howler.id:hit-123' });
  });

  it('shares an in-flight full-record request when a fuzzy hit is rendered', async () => {
    const hydratedHit = createMockHit({ howler: { id: 'hit-123', data: ['hydrated-payload'] } });
    const fullRecordRequest = deferred<{ items: ReturnType<typeof createMockHit>[] }>();
    mockDispatchApi.mockReturnValue(fullRecordRequest.promise);
    mockFuzzyPost.mockResolvedValueOnce(
      makeResponse({ items: [{ __index: 'hit', howler: { id: 'hit-123' }, _score: 1 } as any], total: 1 })
    );

    render(
      <>
        <CaseSearch />
        <FetchRecordButton />
        <CachedRecordProbe />
      </>,
      { wrapper: MakeWrapper }
    );
    const user = userEvent.setup();
    await user.click(screen.getByRole('button', { name: 'Fetch record' }));
    await waitFor(() => expect(mockDispatchApi).toHaveBeenCalledTimes(1));

    await user.type(screen.getByTestId('fuzzy-search-input'), 'in flight');
    await user.click(screen.getByTestId('fuzzy-search-button'));
    expect(await screen.findByRole('link', { name: /Open Hit hit-123/ })).toBeInTheDocument();
    expect(screen.getByTestId('cached-record-probe')).not.toHaveAttribute('data-record-id');
    expect(mockDispatchApi).toHaveBeenCalledTimes(1);

    fullRecordRequest.resolve({ items: [hydratedHit] });
    await waitFor(() => {
      expect(screen.getByTestId('cached-record-probe')).toHaveAttribute('data-hydrated-value', 'hydrated-payload');
    });
    expect(mockDispatchApi).toHaveBeenCalledTimes(1);
  });

  it('confirms the parent-case wildcard cannot resolve nested records through a nameless ref', async () => {
    initialEntries = ['/cases/parent-case/child-2/nested-hit-2'];

    render(<CaseSearch />, { wrapper: MakeWrapper });

    expect(await screen.findByTestId('case-item-not-found')).toBeInTheDocument();
  });

  it('preserves standalone event navigation fallback', async () => {
    const event = { ...createMockEvent({ howler: { id: 'standalone-event' } }), _score: 1 } as any;
    mockFuzzyPost.mockResolvedValueOnce(makeResponse({ items: [event], total: 1 }));

    render(
      <>
        <CaseSearch />
        <CachedEventProbe />
      </>,
      { wrapper: MakeWrapper }
    );
    const user = userEvent.setup();
    await user.type(screen.getByTestId('fuzzy-search-input'), 'event');
    await user.click(screen.getByTestId('fuzzy-search-button'));

    expect(await screen.findByTestId('event-card-standalone-event')).toHaveAttribute(
      'data-event-id',
      'standalone-event'
    );
    expect(screen.getByTestId('cached-event-probe')).toHaveAttribute('data-event-id', 'standalone-event');
    expect(screen.getByRole('link', { name: 'Open Event standalone-event' })).toHaveAttribute(
      'href',
      '/events/standalone-event'
    );
  });

  it('routes nested records through a nameless child case reference using its case ID', async () => {
    mockFuzzyPost.mockResolvedValueOnce(
      makeResponse({
        items: [{ ...createMockHit({ howler: { id: 'nested-hit-2', related: ['child-2'] } }), _score: 1 } as any],
        total: 1
      })
    );

    render(<CaseSearch />, { wrapper: MakeWrapper });
    const user = userEvent.setup();
    await user.type(screen.getByTestId('fuzzy-search-input'), 'nested');
    await user.click(screen.getByTestId('fuzzy-search-button'));

    const link = await screen.findByRole('link', { name: /Open Hit nested-hit-2/ });
    expect(link).toHaveAttribute('href', '/cases/child-2/nested-hit-2');
    await user.click(link);
    expect(await screen.findByTestId('information-pane')).toHaveTextContent('nested-hit-2');
  });
});
