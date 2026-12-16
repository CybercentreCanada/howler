import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { SocketContext } from 'components/app/providers/SocketProvider';
import type { ReactNode } from 'react';
import { MemoryRouter } from 'react-router';
import { createMockCase } from 'tests/utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';

// ---------------------------------------------------------------------------
// Hoisted mocks
// ---------------------------------------------------------------------------

const mockEmit = vi.hoisted(() => vi.fn());
const mockFetchViewers = vi.hoisted(() => vi.fn().mockResolvedValue(undefined));
const mockOpen = vi.hoisted(() => ({ current: true }));
const mockAddListener = vi.hoisted(() => vi.fn());
const mockRemoveListener = vi.hoisted(() => vi.fn());
const mockParams = vi.hoisted(() => ({ id: 'case-1' }));
const mockDispatchApi = vi.hoisted(() => vi.fn());
const mockUser = vi.hoisted(() => ({ username: 'alice' }));

vi.mock('@tui/core', async () => ({
  ...(await vi.importActual('@tui/core')),
  useAppUser: () => ({ user: mockUser })
}));

// ---------------------------------------------------------------------------
// Module-level mocks
// ---------------------------------------------------------------------------

vi.mock('components/hooks/useMyApi', () => ({
  default: () => ({ dispatchApi: mockDispatchApi })
}));

vi.mock('react-router', async () => {
  const actual = await vi.importActual('react-router');
  return {
    ...actual,
    useParams: () => mockParams,
    Outlet: () => <div id="outlet" />,
    useNavigate: () => vi.fn()
  };
});

vi.mock('api', () => ({
  default: {
    v2: {
      case: {
        get: vi.fn(),
        put: vi.fn()
      }
    }
  }
}));

vi.mock('./detail/CaseDetails', () => ({
  default: ({ case: _case, headerAction }: { case: ReturnType<typeof createMockCase>; headerAction?: ReactNode }) => (
    <div id="case-details">
      {headerAction}
      {_case?.title}
    </div>
  )
}));

vi.mock('./detail/CaseSidebar', () => ({
  default: ({ case: _case }: { case: ReturnType<typeof createMockCase> }) => <div id="case-sidebar">{_case?.title}</div>
}));

// ---------------------------------------------------------------------------
// Import after mocks
// ---------------------------------------------------------------------------

import CaseViewer from './CaseViewer';

// ---------------------------------------------------------------------------
// Provider wrapper – uses the real SocketContext so both CaseViewer and its
// useCase hook share the same context value provided here.
// ---------------------------------------------------------------------------

const createWrapper = () => {
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <MemoryRouter>
      <SocketContext.Provider
        value={
          {
            emit: mockEmit,
            open: mockOpen.current,
            fetchViewers: mockFetchViewers,
            addListener: mockAddListener,
            removeListener: mockRemoveListener,
            status: 1,
            reconnect: vi.fn(),
            viewers: {}
          } as any
        }
      >
        {children}
      </SocketContext.Provider>
    </MemoryRouter>
  );
  return Wrapper;
};

// ---------------------------------------------------------------------------
// Setup
// ---------------------------------------------------------------------------

beforeEach(() => {
  localStorage.clear();
  mockUser.username = 'alice';
  mockEmit.mockClear();
  mockOpen.current = true;
  mockFetchViewers.mockClear().mockResolvedValue(undefined);
  mockAddListener.mockClear();
  mockRemoveListener.mockClear();
  mockDispatchApi.mockReset().mockResolvedValue(createMockCase({ case_id: 'case-1' }));
  mockParams.id = 'case-1';
});

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe('CaseViewer', () => {
  it('resizes splitters with keyboard arrows and keeps widths when reopened', async () => {
    const user = userEvent.setup();
    render(<CaseViewer />, { wrapper: createWrapper() });
    await screen.findByTestId('case-sidebar');
    const items = screen.getByRole('separator', { name: 'page.cases.panes.resize_items' });
    const details = screen.getByRole('separator', { name: 'page.cases.panes.resize_details' });
    items.focus();
    await user.keyboard('{ArrowLeft}');
    details.focus();
    await user.keyboard('{ArrowLeft}');
    expect(items).toHaveAttribute('aria-valuenow', '340');
    expect(details).toHaveAttribute('aria-valuenow', '310');
    await user.click(screen.getByRole('button', { name: 'page.cases.panes.items' }));
    await user.click(screen.getByRole('button', { name: 'page.cases.panes.items' }));
    expect(screen.getByRole('separator', { name: 'page.cases.panes.resize_items' })).toHaveAttribute(
      'aria-valuenow',
      '340'
    );
    screen.getByRole('separator', { name: 'page.cases.panes.resize_items' }).focus();
    await user.keyboard('{Home}');
    expect(screen.getByRole('separator', { name: 'page.cases.panes.resize_items' })).toHaveAttribute(
      'aria-valuenow',
      '220'
    );
    details.focus();
    await user.keyboard('{End}');
    expect(details).toHaveAttribute('aria-valuenow', '600');
    await user.keyboard('{Home}');
    expect(details).toHaveAttribute('aria-valuenow', '240');
  });

  it('keeps pane preferences separate when the signed-in user changes', async () => {
    const user = userEvent.setup();
    const { rerender } = render(<CaseViewer />, { wrapper: createWrapper() });
    await screen.findByTestId('case-sidebar');
    await user.click(screen.getByRole('button', { name: 'page.cases.panes.items' }));
    mockUser.username = 'bob';
    rerender(<CaseViewer />);
    expect(screen.getByTestId('case-sidebar')).toBeInTheDocument();
    mockUser.username = 'alice';
    rerender(<CaseViewer />);
    expect(screen.queryByTestId('case-sidebar')).not.toBeInTheDocument();
  });

  it('toggles panes with shortcuts without intercepting text entry', async () => {
    render(<CaseViewer />, { wrapper: createWrapper() });
    await screen.findByTestId('case-sidebar');
    fireEvent.keyDown(window, { code: 'Digit1', key: '!', altKey: true, shiftKey: true });
    fireEvent.keyDown(window, { code: 'Digit2', key: '@', altKey: true, shiftKey: true });
    await waitFor(() => {
      expect(screen.queryByTestId('case-sidebar')).not.toBeInTheDocument();
      expect(screen.queryByTestId('case-details')).not.toBeInTheDocument();
    });
    const input = document.createElement('input');
    document.body.appendChild(input);
    input.focus();
    fireEvent.keyDown(input, { code: 'Digit1', key: '!', altKey: true, shiftKey: true });
    expect(screen.queryByTestId('case-sidebar')).not.toBeInTheDocument();
    input.remove();
    fireEvent.keyDown(window, { code: 'Digit1', key: '!', altKey: true, shiftKey: true });
    fireEvent.keyDown(window, { code: 'Digit2', key: '@', altKey: true, shiftKey: true });
    expect(await screen.findByTestId('case-sidebar')).toBeInTheDocument();
    expect(await screen.findByTestId('case-details')).toBeInTheDocument();
  });

  it('resizes both panes within bounds and restores widths on return', async () => {
    const { unmount } = render(<CaseViewer />, { wrapper: createWrapper() });
    await waitFor(() => expect(screen.getByTestId('case-sidebar')).toHaveTextContent('Test Case'));
    const items = screen.getByRole('separator', { name: 'page.cases.panes.resize_items' });
    const details = screen.getByRole('separator', { name: 'page.cases.panes.resize_details' });
    expect(items).toHaveAttribute('aria-valuenow', '350');
    expect(details).toHaveAttribute('aria-valuenow', '300');

    fireEvent(items, new MouseEvent('pointerdown', { bubbles: true, clientX: 350, button: 0 }));
    fireEvent(window, new MouseEvent('pointermove', { bubbles: true, clientX: 410, buttons: 1 }));
    expect(items).toHaveAttribute('aria-valuenow', '410');
    expect(document.getElementById('case-items-pane')).toHaveStyle({ width: '410px' });
    fireEvent(window, new MouseEvent('pointermove', { bubbles: true, clientX: 1000, buttons: 1 }));
    fireEvent(window, new MouseEvent('pointerup', { bubbles: true, clientX: 1000 }));
    expect(items).toHaveAttribute('aria-valuenow', '600');

    fireEvent(details, new MouseEvent('pointerdown', { bubbles: true, clientX: 700, button: 0 }));
    fireEvent(window, new MouseEvent('pointermove', { bubbles: true, clientX: 610, buttons: 1 }));
    expect(details).toHaveAttribute('aria-valuenow', '390');
    expect(document.getElementById('case-details-pane')).toHaveStyle({ width: '390px' });
    fireEvent(window, new MouseEvent('pointermove', { bubbles: true, clientX: 1500, buttons: 1 }));
    fireEvent(window, new MouseEvent('pointerup', { bubbles: true, clientX: 1500 }));
    expect(details).toHaveAttribute('aria-valuenow', '240');
    unmount();

    render(<CaseViewer />, { wrapper: createWrapper() });
    await waitFor(() => expect(screen.getByTestId('case-sidebar')).toHaveTextContent('Test Case'));
    expect(screen.getByRole('separator', { name: 'page.cases.panes.resize_items' })).toHaveAttribute(
      'aria-valuenow',
      '600'
    );
    expect(screen.getByRole('separator', { name: 'page.cases.panes.resize_details' })).toHaveAttribute(
      'aria-valuenow',
      '240'
    );
  });

  it('stops resizing after pointer cancellation, missing pointerup, or pane collapse', async () => {
    const user = userEvent.setup();
    render(<CaseViewer />, { wrapper: createWrapper() });
    await screen.findByTestId('case-sidebar');
    let items = screen.getByRole('separator', { name: 'page.cases.panes.resize_items' });
    fireEvent(items, new MouseEvent('pointerdown', { bubbles: true, clientX: 350, button: 0 }));
    fireEvent(window, new MouseEvent('pointermove', { bubbles: true, clientX: 400, buttons: 1 }));
    fireEvent(window, new MouseEvent('pointercancel', { bubbles: true }));
    fireEvent(window, new MouseEvent('pointermove', { bubbles: true, clientX: 500, buttons: 1 }));
    expect(items).toHaveAttribute('aria-valuenow', '400');

    fireEvent(items, new MouseEvent('pointerdown', { bubbles: true, clientX: 400, button: 0 }));
    fireEvent(window, new MouseEvent('pointermove', { bubbles: true, clientX: 450, buttons: 0 }));
    fireEvent(window, new MouseEvent('pointermove', { bubbles: true, clientX: 520, buttons: 1 }));
    expect(items).toHaveAttribute('aria-valuenow', '400');

    fireEvent(items, new MouseEvent('pointerdown', { bubbles: true, clientX: 400, button: 0 }));
    await user.click(screen.getByRole('button', { name: 'page.cases.panes.items' }));
    fireEvent(window, new MouseEvent('pointermove', { bubbles: true, clientX: 500, buttons: 1 }));
    await user.click(screen.getByRole('button', { name: 'page.cases.panes.items' }));
    items = screen.getByRole('separator', { name: 'page.cases.panes.resize_items' });
    expect(items).toHaveAttribute('aria-valuenow', '400');
  });

  it('keeps icon navigation links and their tooltips available when items are collapsed', async () => {
    const user = userEvent.setup();
    render(<CaseViewer />, { wrapper: createWrapper() });
    await screen.findByTestId('case-sidebar');
    await user.click(screen.getByRole('button', { name: 'page.cases.panes.items' }));

    for (const [label, path] of [
      ['dashboard', ''],
      ['search', '/search'],
      ['observables', '/observables'],
      ['timeline', '/timeline'],
      ['rules', '/rules']
    ]) {
      expect(screen.getByRole('link', { name: `page.cases.${label}` })).toHaveAttribute('href', `/cases/case-1${path}`);
    }
    await user.hover(screen.getByRole('link', { name: 'page.cases.search' }));
    expect(await screen.findByRole('tooltip')).toHaveTextContent('page.cases.search');
    await user.click(screen.getByRole('link', { name: 'page.cases.search' }));
    expect(screen.getByRole('link', { name: 'page.cases.search' })).toHaveAttribute('aria-current', 'page');
  });

  it('places the chevron toggle button at the bottom of the navigation rail', async () => {
    const user = userEvent.setup();
    render(<CaseViewer />, { wrapper: createWrapper() });
    await screen.findByTestId('case-sidebar');

    const nav = screen.getByRole('navigation', { name: 'page.cases.panes.navigation' });
    const toggleButton = screen.getByRole('button', { name: 'page.cases.panes.items' });
    const chevron = toggleButton.querySelector('svg[data-testid="ChevronRightIcon"]');

    expect(nav.lastElementChild).toBe(toggleButton);
    expect(nav.querySelector('hr')).toBeInTheDocument();
    expect(chevron).toBeInTheDocument();
    expect(chevron).toHaveStyle({ transform: 'rotate(180deg)' });

    await user.click(toggleButton);
    expect(chevron).not.toHaveStyle({ transform: 'rotate(180deg)' });
  });

  it('places the details toggle inside the panel when open and in a separate right rail when collapsed', async () => {
    const user = userEvent.setup();
    render(<CaseViewer />, { wrapper: createWrapper() });
    await screen.findByTestId('case-details');

    const detailsPane = screen.getByTestId('case-details');
    expect(screen.getByTestId('case-sidebar').closest('.MuiCollapse-root')).toHaveClass('MuiCollapse-horizontal');
    expect(detailsPane.closest('.MuiCollapse-root')).toHaveClass('MuiCollapse-horizontal');
    expect(screen.queryByTestId('case-details-rail')).not.toBeInTheDocument();

    const inPanelToggle = screen.getByRole('button', { name: 'page.cases.panes.details' });
    expect(detailsPane).toContainElement(inPanelToggle);
    expect(inPanelToggle.querySelector('svg[data-testid="ChevronLeftIcon"]')).toHaveStyle({
      transform: 'rotate(180deg)'
    });

    inPanelToggle.focus();
    await user.keyboard('{Enter}');
    await waitFor(() => {
      expect(screen.queryByTestId('case-details')).not.toBeInTheDocument();
    });

    const detailsRail = screen.getByTestId('case-details-rail');
    const railToggle = screen.getByRole('button', { name: 'page.cases.panes.details' });
    expect(detailsRail).toContainElement(railToggle);
    expect(screen.getByTestId('outlet').parentElement).not.toContainElement(detailsRail);
    expect(railToggle).not.toHaveStyle({ position: 'absolute' });
    expect(railToggle).toHaveFocus();
    expect(railToggle.querySelector('svg[data-testid="ChevronLeftIcon"]')).not.toHaveStyle({
      transform: 'rotate(180deg)'
    });

    await user.keyboard('{Enter}');
    const reopenedToggle = await screen.findByRole('button', { name: 'page.cases.panes.details' });
    expect(screen.getByTestId('case-details')).toContainElement(reopenedToggle);
    expect(reopenedToggle).toHaveFocus();
  });

  it('moves focus to the persistent toggle before collapsing a focused pane with shortcuts', async () => {
    render(<CaseViewer />, { wrapper: createWrapper() });
    await screen.findByTestId('case-sidebar');

    const itemsToggle = screen.getByRole('button', { name: 'page.cases.panes.items' });
    const itemsSplitter = screen.getByRole('separator', { name: 'page.cases.panes.resize_items' });
    act(() => {
      itemsSplitter.focus();
    });
    expect(itemsSplitter).toHaveFocus();
    fireEvent.keyDown(window, { code: 'Digit1', key: '!', altKey: true, shiftKey: true });
    await waitFor(() => {
      expect(screen.queryByTestId('case-sidebar')).not.toBeInTheDocument();
    });
    expect(itemsToggle).toHaveFocus();

    fireEvent.keyDown(window, { code: 'Digit1', key: '!', altKey: true, shiftKey: true });
    const sidebar = await screen.findByTestId('case-sidebar');
    const innerControl = document.createElement('button');
    sidebar.appendChild(innerControl);
    act(() => {
      innerControl.focus();
    });
    expect(innerControl).toHaveFocus();
    fireEvent.keyDown(window, { code: 'Digit1', key: '!', altKey: true, shiftKey: true });
    await waitFor(() => {
      expect(screen.queryByTestId('case-sidebar')).not.toBeInTheDocument();
    });
    expect(itemsToggle).toHaveFocus();

    const detailsSplitter = screen.getByRole('separator', { name: 'page.cases.panes.resize_details' });
    act(() => {
      detailsSplitter.focus();
    });
    expect(detailsSplitter).toHaveFocus();
    fireEvent.keyDown(window, { code: 'Digit2', key: '@', altKey: true, shiftKey: true });
    await waitFor(() => {
      expect(screen.queryByTestId('case-details')).not.toBeInTheDocument();
    });
    const railToggle = screen.getByRole('button', { name: 'page.cases.panes.details' });
    expect(railToggle).toHaveFocus();

    fireEvent.keyDown(window, { code: 'Digit2', key: '@', altKey: true, shiftKey: true });
    const detailsPanelToggle = await screen.findByRole('button', { name: 'page.cases.panes.details' });
    expect(detailsPanelToggle).toHaveFocus();

    const outsideButton = document.createElement('button');
    document.body.appendChild(outsideButton);
    act(() => {
      outsideButton.focus();
    });
    fireEvent.keyDown(window, { code: 'Digit2', key: '@', altKey: true, shiftKey: true });
    await waitFor(() => {
      expect(screen.queryByTestId('case-details')).not.toBeInTheDocument();
    });
    expect(outsideButton).toHaveFocus();
    outsideButton.remove();
  });

  it('toggles both panes and restores their collapsed state on return', async () => {
    const user = userEvent.setup();
    const { unmount } = render(<CaseViewer />, { wrapper: createWrapper() });
    await screen.findByTestId('case-sidebar');

    await user.click(screen.getByRole('button', { name: 'page.cases.panes.items' }));
    await user.click(screen.getByRole('button', { name: 'page.cases.panes.details' }));
    await waitFor(() => {
      expect(screen.queryByTestId('case-sidebar')).not.toBeInTheDocument();
      expect(screen.queryByTestId('case-details')).not.toBeInTheDocument();
    });
    unmount();

    render(<CaseViewer />, { wrapper: createWrapper() });
    expect(screen.queryByTestId('case-sidebar')).not.toBeInTheDocument();
    expect(screen.queryByTestId('case-details')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'page.cases.panes.items' }));
    await user.click(screen.getByRole('button', { name: 'page.cases.panes.details' }));
    expect(await screen.findByTestId('case-sidebar')).toBeInTheDocument();
    expect(screen.getByTestId('case-details')).toBeInTheDocument();
  });
  it('fetches viewers on mount', async () => {
    render(<CaseViewer />, { wrapper: createWrapper() });

    await waitFor(() => {
      expect(mockFetchViewers).toHaveBeenCalledWith('case-1');
    });
  });

  it('emits viewing action when socket is open', async () => {
    render(<CaseViewer />, { wrapper: createWrapper() });

    await waitFor(() => {
      expect(mockEmit).toHaveBeenCalledWith({
        broadcast: false,
        action: 'viewing',
        id: 'case-1'
      });
    });
  });

  it('emits stop_viewing on unmount', async () => {
    const { unmount } = render(<CaseViewer />, { wrapper: createWrapper() });

    await waitFor(() => {
      expect(mockEmit).toHaveBeenCalledWith({
        broadcast: false,
        action: 'viewing',
        id: 'case-1'
      });
    });

    mockEmit.mockClear();
    unmount();

    expect(mockEmit).toHaveBeenCalledWith({
      broadcast: false,
      action: 'stop_viewing',
      id: 'case-1'
    });
  });

  it('does not emit viewing when socket is closed', async () => {
    mockOpen.current = false;

    render(<CaseViewer />, { wrapper: createWrapper() });

    await waitFor(() => {
      expect(mockFetchViewers).toHaveBeenCalledWith('case-1');
    });

    expect(mockEmit).not.toHaveBeenCalled();
  });

  it('still fetches viewers when socket is closed', async () => {
    mockOpen.current = false;

    render(<CaseViewer />, { wrapper: createWrapper() });

    await waitFor(() => {
      expect(mockFetchViewers).toHaveBeenCalledWith('case-1');
    });
  });

  it('propagates socket case updates to the sidebar and details', async () => {
    const initialCase = createMockCase({ case_id: 'case-1', title: 'Original title' });
    const updatedCase = createMockCase({ case_id: 'case-1', title: 'Updated title' });
    mockDispatchApi.mockResolvedValue(initialCase);

    render(<CaseViewer />, { wrapper: createWrapper() });

    await waitFor(() => {
      expect(mockAddListener).toHaveBeenCalledOnce();
    });

    await waitFor(() => {
      expect(screen.getByTestId('case-sidebar')).toHaveTextContent('Original title');
    });

    act(() => {
      mockAddListener.mock.calls[0][1]({
        type: 'cases',
        case: updatedCase,
        error: false,
        message: '',
        status: 200
      });
    });

    expect(screen.getByTestId('case-sidebar')).toHaveTextContent('Updated title');
    expect(screen.getByTestId('case-details')).toHaveTextContent('Updated title');
  });
});
