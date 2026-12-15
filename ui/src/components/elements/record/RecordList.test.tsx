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

const renderList = (overrides: Record<string, any> = {}) =>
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
            renderItem={(record, wrapRecord) =>
              wrapRecord(
                record.__index === 'case' ? (
                  <>
                    <span>{record.title}</span>
                    <a href="/participants" aria-label="Open participant">
                      Participant
                    </a>
                  </>
                ) : (
                  <>
                    <a
                      href={`/mitre/${record.howler.id}`}
                      aria-label={`Technique ${record.howler.id}`}
                      onClick={e => {
                        e.preventDefault();
                        mockInnerLinkClick();
                      }}
                    >
                      Technique
                    </a>
                    <span id={`card-${record.howler.id}`}>{record.howler.id}</span>
                  </>
                )
              )
            }
            showFilterActions={false}
            {...overrides}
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
    expect(screen.getByText('Case one').closest('[data-record-id]')).toBeNull();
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
    renderList({
      items: [hit],
      getItemKey: (record: any) => record.howler.id,
      getItemId: (record: any) => record.howler.id,
      isSelectable: () => true,
      getNavigationTarget: undefined,
      renderItem: (_record: any, wrapRecord: any) => wrapRecord(<span>Plain hit row</span>)
    });

    const recordRow = screen.getByText('Plain hit row').closest('[data-record-id]');
    expect(recordRow).not.toHaveAttribute('role');
    expect(recordRow).not.toHaveAttribute('tabindex');
  });

  it.each([
    ['CaseCard link', () => screen.getByRole('link', { name: 'Open case case-1' }), '/cases/case-1'],
    ['case record link', () => screen.getByRole('link', { name: 'Open hit hit-1' }), '/cases/parent/hit-1'],
    ['record row body', () => screen.getByText('hit-1'), '/cases/parent/hit-1']
  ])('navigates %s without selecting on plain click', async (_label, getTarget, expectedPath) => {
    const user = userEvent.setup();
    renderList();

    await user.click(getTarget());

    expect(screen.getByText(expectedPath)).toBeInTheDocument();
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

  it('opens the row navigation target in a new tab on middle-clicking the body', () => {
    const open = vi.spyOn(window, 'open').mockImplementation(() => null);
    renderList();

    fireEvent(screen.getByText('hit-1'), new MouseEvent('auxclick', { bubbles: true, button: 1 }));

    expect(open).toHaveBeenCalledWith('/cases/parent/hit-1', '_blank', 'noopener,noreferrer');

    open.mockClear();
    fireEvent(
      screen.getByRole('link', { name: 'Technique hit-1' }),
      new MouseEvent('auxclick', { bubbles: true, button: 1 })
    );

    expect(open).not.toHaveBeenCalled();
    open.mockRestore();
  });

  it('leaves middle-click handling to the supplied callback and ignores embedded controls', () => {
    const open = vi.spyOn(window, 'open').mockImplementation(() => null);
    const onAuxClick = vi.fn();
    renderList({ onAuxClick });

    fireEvent(screen.getByText('hit-1'), new MouseEvent('auxclick', { bubbles: true, button: 1 }));

    expect(onAuxClick).toHaveBeenCalledWith(expect.objectContaining({ button: 1 }), hit);
    expect(open).not.toHaveBeenCalled();

    onAuxClick.mockClear();
    fireEvent(
      screen.getByRole('link', { name: 'Technique hit-1' }),
      new MouseEvent('auxclick', { bubbles: true, button: 1 })
    );

    expect(onAuxClick).not.toHaveBeenCalled();
    expect(open).not.toHaveBeenCalled();
    open.mockRestore();
  });
});
