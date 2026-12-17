/* eslint-disable react/no-children-prop */
import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { AppDrawerContext } from 'components/app/providers/AppDrawerProvider';
import { ApiConfigContext } from 'components/app/providers/ApiConfigProvider';
import { ModalContext } from 'components/app/providers/ModalProvider';
import { ParameterContext } from 'components/app/providers/ParameterProvider';
import RecordProvider, { RecordContext } from 'components/app/providers/RecordProvider';
import { RecordSearchContext } from 'components/app/providers/RecordSearchProvider';
import { SocketContext } from 'components/app/providers/SocketProvider';
import { ViewContext } from 'components/app/providers/ViewProvider';
import HitActions from 'components/elements/hit/HitActions';
import { createElement, Fragment, type FC, type PropsWithChildren, type ReactNode } from 'react';
import { MemoryRouter } from 'react-router';
import { createMockEvent, createMockHit } from 'tests/utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { Event } from 'models/entities/generated/Event';
import type { Hit } from 'models/entities/generated/Hit';
import { useContextSelector } from 'use-context-selector';
import { buildFilters } from './CaseTimeline';

// ---------------------------------------------------------------------------
// Pure logic tests
// ---------------------------------------------------------------------------

describe('buildFilters', () => {
  it('returns an empty array when both lists are empty', () => {
    expect(buildFilters([], [])).toEqual([]);
  });

  it('builds a tactic filter', () => {
    const result = buildFilters([{ id: 'TA0001', name: 'Initial Access', kind: 'tactic' }], []);
    expect(result).toEqual(['threat.tactic.id:(TA0001)']);
  });

  it('builds a technique filter', () => {
    const result = buildFilters([{ id: 'T1059', name: 'Command Scripting', kind: 'technique' }], []);
    expect(result).toEqual(['threat.technique.id:(T1059)']);
  });

  it('OR-combines multiple tactics in one clause', () => {
    const result = buildFilters(
      [
        { id: 'TA0001', name: 'Initial Access', kind: 'tactic' },
        { id: 'TA0002', name: 'Execution', kind: 'tactic' }
      ],
      []
    );
    expect(result).toEqual(['threat.tactic.id:(TA0001 OR TA0002)']);
  });

  it('emits separate clauses for tactics and techniques', () => {
    const result = buildFilters(
      [
        { id: 'TA0001', name: 'Initial Access', kind: 'tactic' },
        { id: 'T1059', name: 'Command Scripting', kind: 'technique' }
      ],
      []
    );
    expect(result).toContain('threat.tactic.id:(TA0001)');
    expect(result).toContain('threat.technique.id:(T1059)');
    expect(result).toHaveLength(2);
  });

  it('builds an escalation filter', () => {
    const result = buildFilters([], ['evidence', 'hit']);
    expect(result).toEqual(['howler.escalation:(evidence OR hit)']);
  });

  it('combines mitre and escalation filters', () => {
    const result = buildFilters([{ id: 'TA0001', name: 'Initial Access', kind: 'tactic' }], ['evidence']);
    expect(result).toHaveLength(2);
    expect(result).toContain('threat.tactic.id:(TA0001)');
    expect(result).toContain('howler.escalation:(evidence)');
  });
});

// ---------------------------------------------------------------------------
// Component rendering tests
// ---------------------------------------------------------------------------

const mockDispatchApi = vi.fn();
const mockRecordListProps = vi.hoisted(() => ({ current: [] as Array<Record<string, any>> }));
const renderRealCards = vi.hoisted(() => ({ current: false }));

vi.mock('components/hooks/useMyApi', () => ({
  default: () => ({ dispatchApi: mockDispatchApi })
}));

vi.mock('components/app/providers/SocketProvider', async () => {
  const { createContext } = await vi.importActual<typeof import('react')>('react');
  return { SocketContext: createContext(null) };
});

vi.mock('components/app/providers/RecordSearchProvider', async () => {
  const { createContext } = await vi.importActual<typeof import('use-context-selector')>('use-context-selector');
  return { RecordSearchContext: createContext(null) };
});

vi.mock('@tui/core', () => ({
  addTranslations: vi.fn(),
  PageContent: ({ children }: PropsWithChildren) => <>{children}</>,
  useAppUser: () => ({ user: { username: 'alice', email: 'alice@example.test' } })
}));

vi.mock('components/app/hooks/useMatchers', () => ({
  default: () => ({ getMatchingAnalytic: async () => undefined })
}));

vi.mock('components/hooks/useMyLocalStorage', async importOriginal => {
  const actual = await importOriginal<typeof import('components/hooks/useMyLocalStorage')>();
  return {
    ...actual,
    useMyLocalStorageProvider: () => ({ values: {}, set: vi.fn() })
  };
});

vi.mock('components/hooks/useMySnackbar', () => ({
  default: () => ({ showWarningMessage: vi.fn() })
}));

vi.mock('react-pluggable', async importOriginal => {
  const actual = await importOriginal<typeof import('react-pluggable')>();
  return { ...actual, usePluginStore: () => ({ executeFunction: () => [] }) };
});

vi.mock('components/app/drawers/AssignUserDrawer', () => ({ default: () => null }));

vi.mock('components/elements/display/modals/RationaleModal', () => ({ default: () => null }));

vi.mock('components/elements/record/RecordList', () => ({
  default: ({
    items,
    getItemKey,
    getItemId,
    renderItem,
    getNavigationTarget,
    getNavigationLabel,
    contextMenuComponent: ListRoot = 'ol',
    ...props
  }: any) => {
    mockRecordListProps.current.push({ ...props, contextMenuComponent: ListRoot === 'ol' ? undefined : ListRoot });
    return (
      <ListRoot id="timeline-record-list">
        {items.map((item: any) => (
          <Fragment key={getItemKey(item)}>
            {renderItem(item, (content: ReactNode) => (
              <a
                href={getNavigationTarget(item)}
                aria-label={getNavigationLabel(item)}
                data-record-id={getItemId(item)}
              >
                {content}
              </a>
            ))}
          </Fragment>
        ))}
      </ListRoot>
    );
  }
}));

vi.mock('../hooks/useCase', () => ({
  default: ({ case: c }: any) => ({ case: c, update: vi.fn(), loading: false, missing: false })
}));

vi.mock('react-router', async () => {
  const actual = await vi.importActual('react-router');
  return { ...actual, useOutletContext: () => undefined };
});

vi.mock('components/elements/hit/HitCard', async importOriginal => {
  const actual = await importOriginal<typeof import('components/elements/hit/HitCard')>();
  return {
    ...actual,
    default: (props: any) =>
      renderRealCards.current ? createElement(actual.default, props) : <div>{`HitCard:${props.id}`}</div>
  };
});

vi.mock('components/elements/event/EventCard', async importOriginal => {
  const actual = await importOriginal<typeof import('components/elements/event/EventCard')>();
  return {
    ...actual,
    default: (props: any) =>
      renderRealCards.current ? createElement(actual.default, props) : <div>{`EventCard:${props.id}`}</div>
  };
});

// Keep the real card selectors while simplifying their unrelated visual children.
vi.mock('components/elements/display/HowlerCard', () => ({
  default: ({ children }: PropsWithChildren) => <div>{children}</div>
}));

vi.mock('components/elements/hit/HitBanner', () => ({
  default: ({ hit }: { hit: Hit }) => (
    <div>
      <div>{`HitCard:${hit.howler.id}`}</div>
      <div>{`Status: ${hit.howler.status ?? ''}`}</div>
      <div>{`Assessment: ${hit.howler.assessment ?? 'none'}`}</div>
      <div>{`Assignee: ${hit.howler.assignment ?? 'unassigned'}`}</div>
    </div>
  )
}));

vi.mock('components/elements/hit/HitOutline', () => ({ default: () => null }));

vi.mock('components/elements/hit/HitLabels', () => ({ default: () => null }));

vi.mock('components/elements/event/EventPreview', () => ({
  default: ({ event }: { event: Event }) => (
    <div>
      <div>{`EventCard:${event.howler.id}`}</div>
      <div>{`Event message: ${event.message ?? ''}`}</div>
    </div>
  )
}));

vi.mock('components/elements/hit/actions/DropdownActions', () => ({
  default: ({ actions }: { actions: Array<{ name?: string; actionFunction: () => void | Promise<void> }> }) => (
    <div>
      {actions.map(action => (
        <button key={action.name} onClick={() => void action.actionFunction()}>
          {action.name}
        </button>
      ))}
    </div>
  )
}));

// Return the request object rather than a Promise so dispatchApi's first
// argument is JSON-serialisable (JSON.stringify(Promise) === '{}').
vi.mock('api', () => ({
  default: {
    v2: {
      search: {
        post: (_indexes: any, request: any) => request ?? {},
        facet: {
          post: (_indexes: any, request: any) => request ?? {}
        }
      }
    },
    hit: {
      transition: {
        post: (id: string, body: any) => ({ transitionRequest: { id, body } })
      }
    }
  }
}));

const mockLoadRecords = vi.fn();

const mockConfig = {
  lookups: {
    tactics: { TA0001: { key: 'TA0001', name: 'Initial Access', url: '' } },
    techniques: { T1059: { key: 'T1059', name: 'Command Scripting', url: '' } }
  }
} as any;

const mockCase = {
  case_id: 'case-001',
  items: [
    { type: 'hit', value: 'hit-1', path: 'hits/hit-1' },
    { type: 'event', value: 'obs-1', path: 'events/obs-1' }
  ]
} as any;

const Wrapper: FC<PropsWithChildren> = ({ children }) => (
  <ApiConfigContext.Provider value={{ loaded: false, config: mockConfig, setConfig: vi.fn() }}>
    <RecordContext.Provider value={{ records: {}, loadRecords: mockLoadRecords } as any}>
      <MemoryRouter initialEntries={['/cases/case-001/timeline']}>{children}</MemoryRouter>
    </RecordContext.Provider>
  </ApiConfigContext.Provider>
);

const mockConfigWithUrls = {
  lookups: {
    tactics: { TA0001: { key: 'TA0001', name: 'Initial Access', url: 'https://attack.mitre.org/tactics/TA0001' } },
    techniques: {
      T1059: { key: 'T1059', name: 'Command Scripting', url: 'https://attack.mitre.org/techniques/T1059' }
    }
  }
} as any;

const WrapperWithUrl: FC<PropsWithChildren> = ({ children }) => (
  <ApiConfigContext.Provider value={{ loaded: false, config: mockConfigWithUrls, setConfig: vi.fn() }}>
    <RecordContext.Provider value={{ records: {}, loadRecords: mockLoadRecords } as any}>
      <MemoryRouter initialEntries={['/cases/case-001/timeline']}>{children}</MemoryRouter>
    </RecordContext.Provider>
  </ApiConfigContext.Provider>
);

const actionConfig = {
  ...mockConfig,
  lookups: {
    ...mockConfig.lookups,
    transitions: {
      open: ['start', 'assign_to_other'],
      'in-progress': ['start', 'assign_to_other']
    },
    'howler.assessment': ['malicious']
  }
};

const IntegrationWrapper: FC<PropsWithChildren> = ({ children }) => (
  <ApiConfigContext.Provider value={{ loaded: true, config: actionConfig, setConfig: vi.fn() }}>
    <SocketContext.Provider value={{ addListener: vi.fn(), removeListener: vi.fn() } as any}>
      <RecordProvider>
        <AppDrawerContext.Provider
          value={
            {
              open: (props: any) => props.children.props.onAssigned('bob'),
              close: vi.fn(),
              props: { titleKey: '', children: null }
            } as any
          }
        >
          <ModalContext.Provider
            value={
              {
                showModal: (content: any) => {
                  content.props.onSubmit('test rationale');
                  return vi.fn();
                }
              } as any
            }
          >
            <ParameterContext.Provider value={{ selected: null, setSelected: vi.fn() } as any}>
              <ViewContext.Provider value={{ getCurrentViews: async () => [] } as any}>
                <RecordSearchContext.Provider value={{ response: null } as any}>
                  <MemoryRouter initialEntries={['/cases/case-001/timeline']}>{children}</MemoryRouter>
                </RecordSearchContext.Provider>
              </ViewContext.Provider>
            </ParameterContext.Provider>
          </ModalContext.Provider>
        </AppDrawerContext.Provider>
      </RecordProvider>
    </SocketContext.Provider>
  </ApiConfigContext.Provider>
);

const UpdateEventInCache: FC<{ event: Event }> = ({ event }) => {
  const updateRecord = useContextSelector(RecordContext, ctx => ctx.updateRecord);

  return (
    <button onClick={() => updateRecord({ ...event, message: 'Updated event message' })} type="button">
      Update event
    </button>
  );
};

const CachedHitState: FC<{ id: string }> = ({ id }) => {
  const hit = useContextSelector(RecordContext, ctx => ctx.records[id] as Hit | undefined);

  return (
    <div>
      <div>{`Cache status: ${hit?.howler.status ?? 'missing'}`}</div>
      <div>{`Cache assessment: ${hit?.howler.assessment ?? 'none'}`}</div>
      <div>{`Cache assignee: ${hit?.howler.assignment ?? 'unassigned'}`}</div>
    </div>
  );
};

const CaseTimeline = (await import('./CaseTimeline')).default;

// Reusable mock response factories
const mockFacetResponse = {
  'threat.tactic.id': { TA0001: 1 },
  'threat.technique.id': { T1059: 1 },
  'howler.escalation': { evidence: 2, hit: 1 }
};

const mockSearchResponse = (
  items = [
    createMockHit({ howler: { id: 'hit-1' }, event: { created: '2024-01-01T00:00:00Z' } }),
    createMockEvent({ howler: { id: 'obs-1' } })
  ]
) => ({ items, total: items.length, rows: items.length, offset: 0 });

describe('CaseTimeline component', () => {
  beforeEach(() => {
    mockDispatchApi.mockReset();
    mockLoadRecords.mockClear();
    mockRecordListProps.current = [];
    renderRealCards.current = false;
  });

  it('renders loading skeletons while the search is pending', () => {
    mockDispatchApi.mockReturnValue(new Promise(() => {})); // never resolves

    render(<CaseTimeline case={mockCase} />, { wrapper: Wrapper });

    expect(document.querySelectorAll('.MuiSkeleton-root').length).toBeGreaterThan(0);
  });

  it('shows the empty state when no entries are returned', async () => {
    mockDispatchApi.mockResolvedValueOnce(mockFacetResponse).mockResolvedValueOnce(mockSearchResponse([]));

    render(<CaseTimeline case={mockCase} />, { wrapper: Wrapper });

    await screen.findByText('page.cases.timeline.empty');
  });

  it('renders HitCard for hit entries and EventCard for event entries', async () => {
    mockDispatchApi.mockResolvedValueOnce(mockFacetResponse).mockResolvedValueOnce(mockSearchResponse());

    render(<CaseTimeline case={mockCase} />, { wrapper: Wrapper });

    expect(await screen.findByText('HitCard:hit-1')).toBeTruthy();
    expect(screen.getByText('EventCard:obs-1')).toBeTruthy();
  });

  it('renders initial records and reflects HitActions and cache updates for hits and events', async () => {
    const initialHit = createMockHit({
      howler: { id: 'hit-1', status: 'open', assignment: 'alice' }
    });
    const startedHit: Hit = { ...initialHit, howler: { ...initialHit.howler, status: 'in-progress' } };
    const assessedHit: Hit = {
      ...startedHit,
      howler: { ...startedHit.howler, assessment: 'malicious' }
    };
    const assignedHit: Hit = { ...assessedHit, howler: { ...assessedHit.howler, assignment: 'bob' } };
    const initialEvent = createMockEvent({ howler: { id: 'obs-1' }, message: 'Original event message' });

    mockDispatchApi
      .mockResolvedValueOnce(mockFacetResponse)
      .mockResolvedValueOnce(mockSearchResponse([initialHit, initialEvent]))
      .mockResolvedValueOnce(startedHit)
      .mockResolvedValueOnce(assessedHit)
      .mockResolvedValueOnce(assignedHit);

    renderRealCards.current = true;
    render(
      <>
        <CaseTimeline case={mockCase} />
        <HitActions hit={initialHit} />
        <CachedHitState id="hit-1" />
        <UpdateEventInCache event={initialEvent} />
      </>,
      { wrapper: IntegrationWrapper }
    );

    expect(await screen.findByText('Status: open')).toBeTruthy();
    expect(screen.getByText('Assessment: none')).toBeTruthy();
    expect(screen.getByText('Assignee: alice')).toBeTruthy();
    expect(screen.getByText('Event message: Original event message')).toBeTruthy();
    expect(mockDispatchApi).toHaveBeenCalledTimes(2);

    await userEvent.click(screen.getByRole('button', { name: 'start' }));
    expect(await screen.findByText('Cache status: in-progress')).toBeTruthy();
    expect(await screen.findByText('Status: in-progress')).toBeTruthy();

    await userEvent.click(screen.getByRole('button', { name: 'malicious' }));
    expect(await screen.findByText('Cache assessment: malicious')).toBeTruthy();
    expect(await screen.findByText('Assessment: malicious')).toBeTruthy();

    await userEvent.click(screen.getByRole('button', { name: 'assign_to_other' }));
    expect(await screen.findByText('Cache assignee: bob')).toBeTruthy();
    expect(await screen.findByText('Assignee: bob')).toBeTruthy();

    await userEvent.click(screen.getByRole('button', { name: 'Update event' }));
    expect(await screen.findByText('Event message: Updated event message')).toBeTruthy();
  });

  it('renders the formatted event.created timestamp for hits', async () => {
    mockDispatchApi
      .mockResolvedValueOnce(mockFacetResponse)
      .mockResolvedValueOnce(
        mockSearchResponse([createMockHit({ howler: { id: 'hit-1' }, event: { created: '2024-06-15T12:34:56Z' } })])
      );

    render(<CaseTimeline case={mockCase} />, { wrapper: Wrapper });

    await screen.findByText(/2024-06-15/);
  });

  it('falls back to entry.timestamp when event.created is absent', async () => {
    const entry = createMockHit({ howler: { id: 'hit-1' } });
    (entry as any).timestamp = '2024-03-10T08:00:00Z';
    delete (entry as any).event;

    mockDispatchApi.mockResolvedValueOnce(mockFacetResponse).mockResolvedValueOnce(mockSearchResponse([entry]));

    render(<CaseTimeline case={mockCase} />, { wrapper: Wrapper });

    await screen.findByText(/2024-03-10/);
  });

  it('calls loadRecords with the search results', async () => {
    const items = [createMockHit({ howler: { id: 'hit-1' } })];
    mockDispatchApi.mockResolvedValueOnce(mockFacetResponse).mockResolvedValueOnce(mockSearchResponse(items));

    render(<CaseTimeline case={mockCase} />, { wrapper: Wrapper });

    await screen.findByText('HitCard:hit-1');

    expect(mockLoadRecords).toHaveBeenCalledWith(items);
  });

  it('provides accessible case navigation and hides query actions for timeline records', async () => {
    mockDispatchApi.mockResolvedValueOnce(mockFacetResponse).mockResolvedValueOnce(mockSearchResponse());

    render(<CaseTimeline case={mockCase} />, { wrapper: Wrapper });

    expect(await screen.findByRole('link', { name: 'hit.open hit-1' })).toHaveAttribute(
      'href',
      '/cases/case-001/hit-1'
    );
    expect(screen.getByRole('link', { name: 'event.open obs-1' })).toHaveAttribute('href', '/cases/case-001/obs-1');
    expect(mockRecordListProps.current[0]).toHaveProperty('showFilterActions', false);
    expect(mockRecordListProps.current[0].contextMenuComponent).toBeTypeOf('function');
    expect(screen.getByTestId('timeline-record-list').firstElementChild?.tagName).toBe('LI');
  });

  it('renders MITRE autocomplete with options derived from the facet response', async () => {
    mockDispatchApi.mockResolvedValueOnce(mockFacetResponse).mockResolvedValueOnce(mockSearchResponse());

    render(<CaseTimeline case={mockCase} />, { wrapper: Wrapper });

    await screen.findByText('HitCard:hit-1');

    expect(screen.getByRole('combobox', { name: /page.cases.timeline.filter.mitre/i })).toBeTruthy();
  });

  it('renders escalation autocomplete pre-populated with "evidence"', async () => {
    mockDispatchApi.mockResolvedValueOnce(mockFacetResponse).mockResolvedValueOnce(mockSearchResponse());

    render(<CaseTimeline case={mockCase} />, { wrapper: Wrapper });

    await screen.findByText('HitCard:hit-1');

    // "evidence" chip should be pre-selected as a tag
    expect(screen.getByText('evidence')).toBeTruthy();
  });

  it('re-fetches with an escalation filter when a new escalation is selected', async () => {
    mockDispatchApi
      .mockResolvedValueOnce(mockFacetResponse)
      .mockResolvedValueOnce(mockSearchResponse())
      .mockResolvedValueOnce(mockSearchResponse());

    render(<CaseTimeline case={mockCase} />, { wrapper: Wrapper });
    await screen.findByText('HitCard:hit-1');

    const escalationInput = screen.getByRole('combobox', { name: /page.cases.timeline.filter.escalation/i });
    await act(async () => {
      await userEvent.click(escalationInput);
    });

    const option = await screen.findByRole('option', { name: /\bhit\b/i });
    await act(async () => {
      await userEvent.click(option);
    });

    // The third dispatchApi call should carry a filter containing "hit"
    const thirdCallArgs = mockDispatchApi.mock.calls[2];
    expect(JSON.stringify(thirdCallArgs[0])).toContain('hit');
  });

  it('re-fetches when a MITRE tactic is selected', async () => {
    mockDispatchApi
      .mockResolvedValueOnce(mockFacetResponse)
      .mockResolvedValueOnce(mockSearchResponse())
      .mockResolvedValueOnce(mockSearchResponse());

    render(<CaseTimeline case={mockCase} />, { wrapper: Wrapper });
    await screen.findByText('HitCard:hit-1');

    const mitreInput = screen.getByRole('combobox', { name: /page.cases.timeline.filter.mitre/i });
    await act(async () => {
      await userEvent.click(mitreInput);
    });

    const tacticOption = await screen.findByRole('option', { name: /TA0001/i });
    await act(async () => {
      await userEvent.click(tacticOption);
    });

    const thirdCallArgs = mockDispatchApi.mock.calls[2];
    expect(JSON.stringify(thirdCallArgs[0])).toContain('TA0001');
  });

  it('passes the case item ids in the base query on every search call', async () => {
    mockDispatchApi.mockResolvedValueOnce(mockFacetResponse).mockResolvedValueOnce(mockSearchResponse());

    render(<CaseTimeline case={mockCase} />, { wrapper: Wrapper });
    await screen.findByText('HitCard:hit-1');

    const searchCallArg = mockDispatchApi.mock.calls[1][0];
    expect(JSON.stringify(searchCallArg)).toContain('hit-1');
    expect(JSON.stringify(searchCallArg)).toContain('obs-1');
  });

  it('renders nothing when _case is not yet available', () => {
    const emptyCaseWrapper: FC<PropsWithChildren> = ({ children }) =>
      createElement(
        ApiConfigContext.Provider,
        { value: { loaded: true, config: mockConfig, setConfig: vi.fn() }, children: null },
        createElement(
          RecordContext.Provider,
          { value: { records: {}, loadRecords: mockLoadRecords } as any, children: null },
          createElement(MemoryRouter, null, children)
        )
      );

    const { container } = render(<CaseTimeline />, { wrapper: emptyCaseWrapper });
    expect(container.firstChild).toBeNull();
  });

  it('renders nothing and skips fetching when the case has no items', () => {
    mockDispatchApi.mockResolvedValue({});

    render(<CaseTimeline case={{ case_id: 'empty', items: [] } as any} />, { wrapper: Wrapper });

    expect(mockDispatchApi).not.toHaveBeenCalled();
  });

  describe('tactic and technique inline entries', () => {
    it('renders the technique ID link for a hit with threat.technique', async () => {
      mockDispatchApi
        .mockResolvedValueOnce(mockFacetResponse)
        .mockResolvedValueOnce(
          mockSearchResponse([createMockHit({ howler: { id: 'hit-1' }, threat: { technique: { id: 'T1059' } } })])
        );

      render(<CaseTimeline case={mockCase} />, { wrapper: Wrapper });

      expect(await screen.findByText('T1059')).toBeTruthy();
    });

    it('renders the tactic ID link for a hit with threat.tactic', async () => {
      mockDispatchApi
        .mockResolvedValueOnce(mockFacetResponse)
        .mockResolvedValueOnce(
          mockSearchResponse([createMockHit({ howler: { id: 'hit-1' }, threat: { tactic: { id: 'TA0001' } } })])
        );

      render(<CaseTimeline case={mockCase} />, { wrapper: Wrapper });

      expect(await screen.findByText('TA0001')).toBeTruthy();
    });

    it('renders both technique and tactic ID links when the entry has both threat fields', async () => {
      mockDispatchApi.mockResolvedValueOnce(mockFacetResponse).mockResolvedValueOnce(
        mockSearchResponse([
          createMockHit({
            howler: { id: 'hit-1' },
            threat: { technique: { id: 'T1059' }, tactic: { id: 'TA0001' } }
          })
        ])
      );

      render(<CaseTimeline case={mockCase} />, { wrapper: Wrapper });

      await screen.findByText('T1059');
      expect(screen.getByText('TA0001')).toBeTruthy();
    });

    it('does not render tactic or technique links when threat data is absent', async () => {
      mockDispatchApi
        .mockResolvedValueOnce(mockFacetResponse)
        .mockResolvedValueOnce(mockSearchResponse([createMockHit({ howler: { id: 'hit-1' } })]));

      render(<CaseTimeline case={mockCase} />, { wrapper: Wrapper });

      await screen.findByText('HitCard:hit-1');
      expect(screen.queryByText('T1059')).toBeNull();
      expect(screen.queryByText('TA0001')).toBeNull();
    });

    it('sets href on the technique link from config.lookups.techniques.url', async () => {
      mockDispatchApi
        .mockResolvedValueOnce(mockFacetResponse)
        .mockResolvedValueOnce(
          mockSearchResponse([createMockHit({ howler: { id: 'hit-1' }, threat: { technique: { id: 'T1059' } } })])
        );

      render(<CaseTimeline case={mockCase} />, { wrapper: WrapperWithUrl });

      const link = await screen.findByText('T1059');
      expect(link.getAttribute('href')).toBe('https://attack.mitre.org/techniques/T1059');
      expect(screen.getByRole('link', { name: 'hit.open hit-1' })).not.toContainElement(link);
    });

    it('sets href on the tactic link from config.lookups.tactics.url', async () => {
      mockDispatchApi
        .mockResolvedValueOnce(mockFacetResponse)
        .mockResolvedValueOnce(
          mockSearchResponse([createMockHit({ howler: { id: 'hit-1' }, threat: { tactic: { id: 'TA0001' } } })])
        );

      render(<CaseTimeline case={mockCase} />, { wrapper: WrapperWithUrl });

      const link = await screen.findByText('TA0001');
      expect(link.getAttribute('href')).toBe('https://attack.mitre.org/tactics/TA0001');
    });

    describe('tooltip content', () => {
      beforeEach(() => {
        vi.useFakeTimers({ shouldAdvanceTime: true });
      });

      afterEach(() => {
        vi.useRealTimers();
      });

      it('shows a tooltip with technique ID and name on hover', async () => {
        mockDispatchApi
          .mockResolvedValueOnce(mockFacetResponse)
          .mockResolvedValueOnce(
            mockSearchResponse([createMockHit({ howler: { id: 'hit-1' }, threat: { technique: { id: 'T1059' } } })])
          );

        render(<CaseTimeline case={mockCase} />, { wrapper: Wrapper });

        const link = await screen.findByText('T1059');

        await act(async () => {
          await userEvent.hover(link);
        });

        const tooltip = await screen.findByRole('tooltip');
        expect(tooltip.textContent).toContain('T1059: Command Scripting');
      });

      it('shows a tooltip with tactic ID and name on hover', async () => {
        mockDispatchApi
          .mockResolvedValueOnce(mockFacetResponse)
          .mockResolvedValueOnce(
            mockSearchResponse([createMockHit({ howler: { id: 'hit-1' }, threat: { tactic: { id: 'TA0001' } } })])
          );

        render(<CaseTimeline case={mockCase} />, { wrapper: Wrapper });

        const link = await screen.findByText('TA0001');

        await act(async () => {
          await userEvent.hover(link);
        });

        const tooltip = await screen.findByRole('tooltip');
        expect(tooltip.textContent).toContain('TA0001: Initial Access');
      });
    });
  });
});
