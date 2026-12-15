import { fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ParameterContext } from 'components/app/providers/ParameterProvider';
import { RecordContext } from 'components/app/providers/RecordProvider';
import { MemoryRouter, useLocation } from 'react-router';
import { createMockCase, createMockEvent, createMockHit } from 'tests/utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const mockOnClick = vi.hoisted(() => vi.fn());
const mockInnerLinkClick = vi.hoisted(() => vi.fn());
const mockUseRecordSelection = vi.hoisted(() => vi.fn((_items: unknown[]) => ({ onClick: mockOnClick })));

vi.mock('components/hooks/useRecordSelection', () => ({
  default: (items: unknown[]) => mockUseRecordSelection(items)
}));

vi.mock('components/elements/record/RecordContextMenu', () => ({
  default: ({ children, showFilterActions, getSelectedId }: any) => (
    <div
      id="record-context-menu"
      data-filter-actions={showFilterActions}
      onContextMenu={event => {
        event.currentTarget.dataset.selectedId = getSelectedId(event);
      }}
    >
      {children}
    </div>
  )
}));

import RecordList from './RecordList';

const hit = createMockHit({ howler: { id: 'hit-1' } });
const event = createMockEvent({ howler: { id: 'event-1' } });
const caseRecord = createMockCase({ case_id: 'case-1', title: 'Case one' });

const CurrentPath = () => {
  const { pathname } = useLocation();
  return <span id="current-path">{pathname}</span>;
};

const renderList = () =>
  render(
    <MemoryRouter>
      <RecordContext.Provider value={{ selectedRecords: [] } as any}>
        <ParameterContext.Provider value={{ selected: null } as any}>
          <RecordList
            items={[caseRecord, hit, event]}
            getItemKey={record =>
              record.__index === 'case' ? `case:${record.case_id}` : `${record.__index}:${record.howler.id}`
            }
            getItemId={record => (record.__index === 'case' ? record.case_id! : record.howler.id)}
            isSelectable={record => record.__index !== 'case'}
            getNavigationTarget={record =>
              record.__index === 'case' ? `/cases/${record.case_id}` : `/cases/parent/${record.howler.id}`
            }
            getNavigationLabel={record =>
              `Open ${record.__index} ${record.__index === 'case' ? record.case_id : record.howler.id}`
            }
            selectOnPlainClick={false}
            renderItem={(record, wrapRecord) => {
              if (record.__index === 'case') {
                return wrapRecord(
                  <>
                    <span>{record.title}</span>
                    <a href="/participants" aria-label="Open participant">
                      Participant
                    </a>
                  </>
                );
              }

              return wrapRecord(
                <>
                  <a
                    href={`/mitre/${record.howler.id}`}
                    aria-label={`Technique ${record.howler.id}`}
                    onClick={event => {
                      event.preventDefault();
                      mockInnerLinkClick();
                    }}
                  >
                    Technique
                  </a>
                  <span id={`card-${record.howler.id}`}>{record.howler.id}</span>
                </>
              );
            }}
            showFilterActions={false}
          />
          <CurrentPath />
        </ParameterContext.Provider>
      </RecordContext.Provider>
    </MemoryRouter>
  );

describe('RecordList', () => {
  beforeEach(() => {
    mockOnClick.mockReset();
    mockInnerLinkClick.mockReset();
    mockUseRecordSelection.mockClear();
  });

  it('preserves mixed item order and exposes accessible case navigation links', () => {
    renderList();

    expect(screen.getAllByRole('link').map(link => link.getAttribute('href'))).toEqual([
      '/participants',
      '/cases/case-1',
      '/mitre/hit-1',
      '/cases/parent/hit-1',
      '/mitre/event-1',
      '/cases/parent/event-1'
    ]);
    expect(screen.getByRole('link', { name: 'Open case case-1' })).toBeInTheDocument();
    expect(screen.getByText('Case one')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Open case case-1' })).not.toContainElement(
      screen.getByRole('link', { name: 'Open participant' })
    );
    expect(screen.getByRole('link', { name: 'Open hit hit-1' })).not.toContainElement(
      screen.getByRole('link', { name: 'Technique hit-1' })
    );
  });

  it('passes page-local record identities to selection and hides query-changing menu actions', () => {
    renderList();

    expect(mockUseRecordSelection).toHaveBeenCalledWith([{ howler: { id: 'hit-1' } }, { howler: { id: 'event-1' } }]);
    expect(screen.getByTestId('record-context-menu')).toHaveAttribute('data-filter-actions', 'false');
  });

  it('sends modified clicks on record links through the shared selection handler', () => {
    renderList();

    fireEvent.click(screen.getByRole('link', { name: 'Open hit hit-1' }), { ctrlKey: true });

    expect(mockOnClick).toHaveBeenCalledWith(expect.objectContaining({ ctrlKey: true }), { howler: { id: 'hit-1' } });
    expect(screen.getByText('/')).toBeInTheDocument();
  });

  it('resolves the clicked record for the context menu', () => {
    renderList();

    fireEvent.contextMenu(screen.getByText('hit-1'));

    expect(screen.getByTestId('record-context-menu')).toHaveAttribute('data-selected-id', 'hit-1');
  });

  it('does not make a non-link hit row a keyboard button', () => {
    render(
      <MemoryRouter>
        <RecordContext.Provider value={{ selectedRecords: [] } as any}>
          <ParameterContext.Provider value={{ selected: null } as any}>
            <RecordList
              items={[hit]}
              getItemKey={record => record.howler.id}
              getItemId={record => record.howler.id}
              isSelectable={() => true}
              renderItem={(_record, wrapRecord) => wrapRecord(<span>Plain hit row</span>)}
            />
          </ParameterContext.Provider>
        </RecordContext.Provider>
      </MemoryRouter>
    );

    const recordRow = screen.getByText('Plain hit row').closest('[data-record-id]');
    expect(recordRow).not.toHaveAttribute('role');
    expect(recordRow).not.toHaveAttribute('tabindex');
  });

  it('navigates CaseCard links without selection side effects', async () => {
    const user = userEvent.setup();
    renderList();

    await user.click(screen.getByRole('link', { name: 'Open case case-1' }));

    expect(screen.getByText('/cases/case-1')).toBeInTheDocument();
    expect(mockOnClick).not.toHaveBeenCalled();
    expect(screen.getByText('Case one').closest('[data-record-id]')).toBeNull();
  });

  it('navigates case record links without selecting the record on plain click', async () => {
    const user = userEvent.setup();
    renderList();

    await user.click(screen.getByRole('link', { name: 'Open hit hit-1' }));

    expect(screen.getByText('/cases/parent/hit-1')).toBeInTheDocument();
    expect(mockOnClick).not.toHaveBeenCalled();
  });

  it('navigates by clicking the record row without selecting or double-navigating', async () => {
    const user = userEvent.setup();
    renderList();

    await user.click(screen.getByText('hit-1'));

    expect(screen.getByText('/cases/parent/hit-1')).toBeInTheDocument();
    expect(mockOnClick).not.toHaveBeenCalled();
  });

  it('preserves inner HitOutline links without navigating or selecting the case row', () => {
    renderList();
    const techniqueLink = screen.getByRole('link', { name: 'Technique hit-1' });

    fireEvent.click(techniqueLink);

    expect(techniqueLink).toHaveAttribute('href', '/mitre/hit-1');
    expect(mockInnerLinkClick).toHaveBeenCalledOnce();
    expect(screen.getByText('/')).toBeInTheDocument();
    expect(mockOnClick).not.toHaveBeenCalled();
  });
});
