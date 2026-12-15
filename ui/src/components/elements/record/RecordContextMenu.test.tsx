// @ts-nocheck
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent, { type UserEvent } from '@testing-library/user-event';
import type * as TuiCore from '@tui/core';
import { omit } from 'lodash-es';
import { act, type PropsWithChildren } from 'react';
import { setupContextSelectorMock } from 'tests/mocks';
import { vi } from 'vitest';

// Mock API
vi.mock('api', { spy: true });

setupContextSelectorMock();

// Mock useAppUser hook
const mockUseAppUser = vi.hoisted(() =>
  vi.fn(() => ({
    user: {
      username: 'test-user',
      roles: ['automation_basic', 'actionrunner_basic']
    }
  }))
);
vi.mock('@tui/core', async () => {
  const actual = await vi.importActual<typeof TuiCore>('@tui/core');
  return { ...actual, useAppUser: mockUseAppUser };
});

// Mock react-router
const mockNavigate = vi.fn();
vi.mock('react-router', async () => {
  const actual = await vi.importActual('react-router');
  return {
    ...actual,
    useNavigate: () => mockNavigate,
    Link: ({ to, children, ...props }) => (
      <a href={to} {...props}>
        {children}
      </a>
    )
  };
});

// Mock custom hooks
const mockAssess = vi.hoisted(() => vi.fn());
const mockVote = vi.hoisted(() => vi.fn());
const mockTransitionFunction = vi.hoisted(() => vi.fn());
const mockAvailableTransitions = vi.hoisted(() => [
  {
    type: 'action',
    name: 'escalate',
    actionFunction: mockTransitionFunction,
    i18nKey: 'hit.actions.escalate'
  }
]);

vi.mock('components/hooks/useHitActions', () => ({
  default: vi.fn(() => ({
    availableTransitions: mockAvailableTransitions,
    canVote: true,
    canAssess: true,
    assess: mockAssess,
    vote: mockVote
  }))
}));

const mockGetMatchingAnalytic = vi.hoisted(() => vi.fn());
const mockGetMatchingTemplate = vi.hoisted(() => vi.fn());
vi.mock('components/app/hooks/useMatchers', () => ({
  default: vi.fn(() => ({
    getMatchingAnalytic: mockGetMatchingAnalytic,
    getMatchingTemplate: mockGetMatchingTemplate
  }))
}));

const mockShowModal = vi.fn();
const mockDispatchApi = vi.fn();
vi.mock('components/hooks/useMyApi', () => ({
  default: vi.fn(() => ({
    dispatchApi: mockDispatchApi
  }))
}));

const mockExecuteAction = vi.hoisted(() => vi.fn());
vi.mock('components/routes/action/useMyActionFunctions', () => ({
  default: vi.fn(() => ({
    executeAction: mockExecuteAction
  }))
}));

// Mock context providers

// Mock plugin store
const mockPluginStoreExecuteFunction = vi.hoisted(() => vi.fn(() => []));
vi.mock('react-pluggable', () => ({
  usePluginStore: () => ({
    executeFunction: mockPluginStoreExecuteFunction
  })
}));

vi.mock('plugins/store', () => ({
  default: {
    plugins: ['plugin1']
  }
}));

vi.mock('components/routes/cases/modals/AddToCaseModal', () => ({
  default: () => null
}));

// Mock MUI components
vi.mock('@mui/material', async () => {
  const actual: any = await vi.importActual('@mui/material');
  return {
    ...actual,
    Menu: ({ children, open, onClose, ...props }) =>
      open ? (
        <div
          tabIndex={0}
          role="menu"
          onClick={onClose}
          {...omit(props, ['sx', 'slotProps', 'MenuListProps', 'anchorOrigin', 'anchorEl'])}
        >
          {children}
        </div>
      ) : null,
    MenuItem: ({ children, onClick, disabled, component, to, ...props }) => {
      const Component = component || 'div';
      return (
        <Component
          tabIndex={0}
          role="menuitem"
          onClick={onClick}
          aria-disabled={disabled}
          href={to}
          {...omit(props, ['sx', 'component'])}
        >
          {children}
        </Component>
      );
    },
    Fade: ({ children, in: inProp }) => (inProp ? <>{children}</> : null),
    ListItemIcon: ({ children }) => <div>{children}</div>,
    ListItemText: ({ children }) => <div>{children}</div>,
    Divider: () => <hr />,
    Box: ({ children, ...props }) => <div {...omit(props, ['sx'])}>{children}</div>
  };
});

// Import component after mocks
import { ApiConfigContext } from 'components/app/providers/ApiConfigProvider';
import { ModalContext } from 'components/app/providers/ModalProvider';
import { ParameterContext } from 'components/app/providers/ParameterProvider';
import { RecordContext, type RecordContextType } from 'components/app/providers/RecordProvider';
import i18n from 'i18n';
import type { Hit } from 'models/entities/generated/Hit';
import { I18nextProvider } from 'react-i18next';
import { createMockAction, createMockAnalytic, createMockHit, createMockTemplate } from 'tests/utils';
import { DEFAULT_QUERY } from 'utils/constants';
import RecordContextMenu from './RecordContextMenu';

const mockGetSelectedId = vi.fn(() => 'test-hit-1');
const mockConfig = {
  lookups: {
    'howler.assessment': ['legitimate', 'false_positive', 'unrelated']
  }
};

const mockApiContext = { config: mockConfig };
const mockRecordContext: Partial<RecordContextType> = {
  records: {
    'test-hit-1': createMockHit()
  },
  selectedRecords: [] as Hit[]
};
const mockParameterContext = { query: DEFAULT_QUERY, setQuery: vi.fn(), addFilter: vi.fn() };

// Test wrapper
const Wrapper = ({ children }: PropsWithChildren) => {
  return (
    <I18nextProvider i18n={i18n as any}>
      <ApiConfigContext.Provider value={mockApiContext as any}>
        <ModalContext.Provider value={{ showModal: mockShowModal } as any}>
          <RecordContext.Provider value={mockRecordContext as any}>
            <ParameterContext.Provider value={mockParameterContext as any}>{children}</ParameterContext.Provider>
          </RecordContext.Provider>
        </ModalContext.Provider>
      </ApiConfigContext.Provider>
    </I18nextProvider>
  );
};

describe('HitContextMenu', () => {
  let user: UserEvent;
  let rerender: ReturnType<typeof render>['rerender'];

  beforeEach(() => {
    user = userEvent.setup();

    vi.clearAllMocks();

    // Reset context to clean state
    mockRecordContext.selectedRecords.length = 0;
    mockRecordContext.records = {
      'test-hit-1': createMockHit()
    };
    mockGetSelectedId.mockReturnValue('test-hit-1');
    mockParameterContext.query = DEFAULT_QUERY;

    mockGetMatchingAnalytic.mockResolvedValue(createMockAnalytic());
    mockGetMatchingTemplate.mockResolvedValue(createMockTemplate());

    rerender = render(
      <Wrapper>
        <RecordContextMenu getSelectedId={mockGetSelectedId}>
          <div>Test Content</div>
        </RecordContextMenu>
      </Wrapper>
    ).rerender;
  });

  describe('Context Menu Initialization', () => {
    it('should open menu on right-click', async () => {
      const contextMenuWrapper = screen.getByText('Test Content').parentElement;
      await user.pointer({ keys: '[MouseRight]', target: contextMenuWrapper });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });
    });

    it('should call getSelectedId with mouse event on right-click', async () => {
      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(mockGetSelectedId).toHaveBeenCalled();
        expect((mockGetSelectedId.mock.calls as string[][])[0][0]).toBeInstanceOf(Object);
      });
    });

    it('should close menu when clicking on it', async () => {
      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      act(() => {
        const menu = screen.getByRole('menu');
        void user.click(menu);
      });

      await waitFor(() => {
        expect(screen.queryByRole('menu')).not.toBeInTheDocument();
      });
    });

    it('should close and reopen when right-clicking while menu is open', async () => {
      const contextMenuWrapper = screen.getByText('Test Content').parentElement;

      act(() => {
        // Open menu
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      act(() => {
        // Right-click again
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.queryByRole('menu')).not.toBeInTheDocument();
      });
    });

    it('should not retain the previous record actions when a context click has no record id', async () => {
      const contextMenuWrapper = screen.getByText('Test Content').parentElement;

      fireEvent.contextMenu(contextMenuWrapper);

      await waitFor(() => {
        const openHitItem = screen
          .getAllByRole('menuitem')
          .find(item => item.textContent?.toLowerCase().includes('open hit'));
        expect(openHitItem).toHaveAttribute('aria-disabled', 'false');
      });

      await user.click(screen.getByRole('menu'));
      await waitFor(() => expect(screen.queryByRole('menu')).not.toBeInTheDocument());

      mockGetSelectedId.mockReturnValue(undefined);
      fireEvent.contextMenu(contextMenuWrapper);

      await waitFor(() => {
        const openHitItem = screen
          .getAllByRole('menuitem')
          .find(item => item.textContent?.toLowerCase().includes('open hit'));
        expect(openHitItem).toHaveAttribute('aria-disabled', 'true');
      });
    });

    it('should render base menu items', async () => {
      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getAllByText(/open/i)).toHaveLength(2);
      });
    });

    it('should disable "Open Hit" when hit is null', async () => {
      act(() => {
        mockRecordContext.records['test-hit-1'] = null;

        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        const menuItems = screen.getAllByRole('menuitem');
        const openHitItem = menuItems.find(item => item.textContent?.toLowerCase().includes('open hit'));

        expect(openHitItem).toHaveAttribute('aria-disabled', 'true');
      });
    });

    it('should fetch actions from API on menu open', async () => {
      const mockActions = [createMockAction()];
      mockDispatchApi.mockResolvedValue({ items: mockActions });

      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(mockDispatchApi).toHaveBeenCalledWith(expect.anything(), expect.objectContaining({ throwError: false }));
      });
    });

    it('should hide query-changing filter actions when requested by a case list', async () => {
      mockGetMatchingTemplate.mockResolvedValue(createMockTemplate({ keys: ['howler.detection'] }));

      rerender(
        <Wrapper>
          <RecordContextMenu getSelectedId={mockGetSelectedId} showFilterActions={false}>
            <div>Test Content</div>
          </RecordContextMenu>
        </Wrapper>
      );

      fireEvent.contextMenu(screen.getByText('Test Content').parentElement);

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      expect(screen.queryByText('Exclude By')).not.toBeInTheDocument();
      expect(screen.queryByText('Include By')).not.toBeInTheDocument();
    });
  });

  describe('Action Type Submenus', () => {
    it('should show assessment submenu on hover when canAssess is true', async () => {
      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      const assessmentMenuItem = screen.getByText('Assess');
      expect(assessmentMenuItem).toBeInTheDocument();

      act(() => {
        fireEvent.mouseEnter(assessmentMenuItem);
      });

      await waitFor(() => {
        expect(screen.getByTestId('assessment-submenu')).toBeInTheDocument();
      });
    });

    it('should filter assessments by analytic valid_assessments', async () => {
      mockGetMatchingAnalytic.mockResolvedValue(
        createMockAnalytic({
          triage_settings: {
            valid_assessments: ['legitimate'],
            skip_rationale: false
          }
        })
      );

      rerender(
        <Wrapper>
          <RecordContextMenu getSelectedId={mockGetSelectedId}>
            <div>Test Content</div>
          </RecordContextMenu>
        </Wrapper>
      );

      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      act(() => {
        const assessmentMenuItem = screen.getByText('Assess');
        fireEvent.mouseEnter(assessmentMenuItem);
      });

      await waitFor(() => {
        const submenu = screen.getByTestId('assessment-submenu');
        expect(submenu).toBeInTheDocument();
        expect(submenu.textContent).toContain('Legitimate');
        expect(submenu.textContent).not.toContain('False_positive');
      });
    });

    it('should show vote submenu when canVote is true', async () => {
      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      const voteMenuItem = screen.getByText('Vote');
      expect(voteMenuItem).toBeInTheDocument();

      act(() => {
        fireEvent.mouseEnter(voteMenuItem);
      });

      await waitFor(() => {
        expect(screen.getByTestId('vote-submenu')).toBeInTheDocument();
      });
    });

    it('should show transition submenu with available transitions', async () => {
      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      const actionMenuItem = screen.getByText('Run Action');
      expect(actionMenuItem).toBeInTheDocument();

      act(() => {
        fireEvent.mouseEnter(actionMenuItem);
      });

      await waitFor(() => {
        const submenu = screen.getByTestId('actions-submenu');
        expect(submenu).toBeInTheDocument();
        expect(submenu.textContent).toContain('Test Action');
      });
    });

    it('should show custom actions submenu with fetched actions', async () => {
      const mockActions = [
        createMockAction({ action_id: 'action-1', name: 'Custom Action 1' }),
        createMockAction({ action_id: 'action-2', name: 'Custom Action 2' })
      ];
      mockDispatchApi.mockResolvedValue({ items: mockActions });

      rerender(
        <Wrapper>
          <RecordContextMenu getSelectedId={mockGetSelectedId}>
            <div>Test Content</div>
          </RecordContextMenu>
        </Wrapper>
      );
      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(mockDispatchApi).toHaveBeenCalled();
      });

      const actionsMenuItem = screen.getByText('Run Action');
      expect(actionsMenuItem).toBeInTheDocument();

      act(() => {
        fireEvent.mouseEnter(actionsMenuItem);
      });

      await waitFor(() => {
        const submenu = screen.getByTestId('actions-submenu');
        expect(submenu).toBeInTheDocument();
        expect(submenu.textContent).toContain('Custom Action 1');
        expect(submenu.textContent).toContain('Custom Action 2');
      });
    });

    it('should hide submenu on mouse leave', async () => {
      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      const assessmentMenuItem = screen.getByText('Assess');
      act(() => {
        fireEvent.mouseEnter(assessmentMenuItem);
      });

      await waitFor(() => {
        expect(screen.getByTestId('assessment-submenu')).toBeInTheDocument();
      });

      act(() => {
        fireEvent.mouseLeave(assessmentMenuItem);
      });

      await waitFor(() => {
        expect(screen.queryByTestId('assessment-submenu')).toBeNull();
      });
    });

    it('should disable custom actions menu when no actions are available', async () => {
      mockDispatchApi.mockResolvedValueOnce({ items: [] });

      rerender(
        <Wrapper>
          <RecordContextMenu getSelectedId={mockGetSelectedId}>
            <div>Test Content</div>
          </RecordContextMenu>
        </Wrapper>
      );

      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        const actionsMenuItem = screen.getByTestId('actions-menu-item');
        expect(actionsMenuItem).toHaveAttribute('aria-disabled', 'true');
      });
    });
  });

  describe('Action Execution', () => {
    it('should call assess with selected assessment', async () => {
      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      act(() => {
        const assessmentMenuItem = screen.getByText('Assess');
        fireEvent.mouseEnter(assessmentMenuItem);
      });

      await waitFor(() => {
        expect(screen.getByTestId('assessment-submenu')).toBeInTheDocument();
      });

      await act(async () => {
        const legitimateOption = screen.getByText('Legitimate');
        await user.click(legitimateOption);
      });

      await waitFor(() => {
        expect(mockAssess).toHaveBeenCalledWith('legitimate', false);
      });
    });

    it('should call assess with skip_rationale from analytic settings', async () => {
      mockGetMatchingAnalytic.mockResolvedValue(
        createMockAnalytic({
          triage_settings: {
            valid_assessments: ['legitimate'],
            skip_rationale: true
          }
        })
      );

      rerender(
        <Wrapper>
          <RecordContextMenu getSelectedId={mockGetSelectedId}>
            <div>Test Content</div>
          </RecordContextMenu>
        </Wrapper>
      );

      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      act(() => {
        const assessmentMenuItem = screen.getByText('Assess');
        fireEvent.mouseEnter(assessmentMenuItem);
      });

      await waitFor(() => {
        expect(screen.getByTestId('assessment-submenu')).toBeInTheDocument();
      });

      const legitimateOption = screen.getByText('Legitimate');
      await user.click(legitimateOption);

      await waitFor(() => {
        expect(mockAssess).toHaveBeenCalledWith('legitimate', true);
      });
    });

    it('should call vote with lowercased vote option', async () => {
      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      act(() => {
        const voteMenuItem = screen.getByText('Vote');
        fireEvent.mouseEnter(voteMenuItem);
      });

      await waitFor(() => {
        expect(screen.getByTestId('vote-submenu')).toBeInTheDocument();
      });

      const upvoteOption = screen.getByText('Benign');
      await user.click(upvoteOption);

      await waitFor(() => {
        expect(mockVote).toHaveBeenCalledWith('benign');
      });
    });

    it('should call transition actionFunction on click', async () => {
      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      act(() => {
        const actionsMenuItem = screen.getByText('Run Action');
        fireEvent.mouseEnter(actionsMenuItem);
      });

      await waitFor(() => {
        expect(screen.getByTestId('actions-submenu').childNodes[0]).not.toBeEmptyDOMElement();
      });

      await act(async () => {
        const escalateOption = screen.getByText('Custom Action 1');
        await user.click(escalateOption);
      });

      await waitFor(() => {
        expect(mockExecuteAction).toHaveBeenCalled();
      });
    });

    it('should call executeAction with action_id and hit query for a single hit', async () => {
      const mockActions = [createMockAction({ action_id: 'action-1', name: 'Custom Action' })];
      mockDispatchApi.mockResolvedValue({ items: mockActions });

      rerender(
        <Wrapper>
          <RecordContextMenu getSelectedId={mockGetSelectedId}>
            <div>Test Content</div>
          </RecordContextMenu>
        </Wrapper>
      );

      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      let actionsMenuItem: HTMLElement;
      await waitFor(() => {
        actionsMenuItem = screen.getByText('Run Action');
        expect(actionsMenuItem).toBeInTheDocument();
      });

      act(() => {
        fireEvent.mouseEnter(actionsMenuItem);
      });

      await waitFor(() => {
        expect(screen.getByTestId('actions-submenu')).toBeInTheDocument();
      });

      await act(async () => {
        const customActionOption = screen.getByText('Custom Action');
        await user.click(customActionOption);
      });

      await waitFor(() => {
        expect(mockExecuteAction).toHaveBeenCalledWith('action-1', 'howler.id:(test-hit-1)');
      });
    });

    it('should call executeAction with combined hit query when multiple hits are selected', async () => {
      const mockActions = [createMockAction({ action_id: 'action-1', name: 'Custom Action' })];
      mockDispatchApi.mockResolvedValue({ items: mockActions });

      const hit1 = createMockHit({ howler: { id: 'hit-1' } });
      const hit2 = createMockHit({ howler: { id: 'hit-2' } });
      const hit3 = createMockHit({ howler: { id: 'hit-3' } });

      mockRecordContext.records['hit-1'] = hit1;
      mockRecordContext.records['hit-2'] = hit2;
      mockRecordContext.records['hit-3'] = hit3;
      mockRecordContext.selectedRecords = [hit1, hit2, hit3];
      mockGetSelectedId.mockReturnValue('hit-1');

      rerender(
        <Wrapper>
          <RecordContextMenu getSelectedId={mockGetSelectedId}>
            <div>Test Content</div>
          </RecordContextMenu>
        </Wrapper>
      );

      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      let actionsMenuItem: HTMLElement;
      await waitFor(() => {
        actionsMenuItem = screen.getByText('Run Action');
        expect(actionsMenuItem).toBeInTheDocument();
      });

      act(() => {
        fireEvent.mouseEnter(actionsMenuItem);
      });

      await waitFor(() => {
        expect(screen.getByTestId('actions-submenu')).toBeInTheDocument();
      });

      await act(async () => {
        const customActionOption = screen.getByText('Custom Action');
        await user.click(customActionOption);
      });

      await waitFor(() => {
        expect(mockExecuteAction).toHaveBeenCalledWith('action-1', 'howler.id:(hit-1 OR hit-2 OR hit-3)');
      });
    });

    it('should close menu after action execution', async () => {
      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      act(() => {
        const voteMenuItem = screen.getByText('Vote');
        fireEvent.mouseEnter(voteMenuItem);
      });

      await waitFor(() => {
        expect(screen.getByTestId('vote-submenu')).toBeInTheDocument();
      });

      await act(async () => {
        const benignOption = screen.getByText('Benign');
        await user.click(benignOption);
      });

      await waitFor(() => {
        expect(screen.queryByRole('menu')).not.toBeInTheDocument();
      });
    });
  });

  describe('Exclusion Filter Functionality', () => {
    beforeEach(() => {
      mockGetMatchingTemplate.mockResolvedValue(
        createMockTemplate({
          keys: ['howler.detection', 'event.id']
        })
      );

      rerender(
        <Wrapper>
          <RecordContextMenu getSelectedId={mockGetSelectedId}>
            <div>Test Content</div>
          </RecordContextMenu>
        </Wrapper>
      );
    });

    it('should render exclusion submenu with template keys', async () => {
      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      await waitFor(() => {
        expect(screen.getByText('Exclude By')).toBeInTheDocument();
      });

      act(() => {
        const excludesMenuItem = screen.getByText('Exclude By');
        fireEvent.mouseEnter(excludesMenuItem);
      });

      await waitFor(() => {
        const submenu = screen.getByTestId('excludes-submenu');
        expect(submenu).toBeInTheDocument();
        expect(submenu.textContent).toContain('howler.detection');
        expect(submenu.textContent).toContain('event.id');
      });
    });

    it('should generate exclusion query for single value', async () => {
      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      act(() => {
        const excludesMenuItem = screen.getByText('Exclude By');
        fireEvent.mouseEnter(excludesMenuItem);
      });

      await waitFor(() => {
        expect(screen.getByTestId('excludes-submenu')).toBeInTheDocument();
      });

      await act(async () => {
        const detectionKey = screen.getByText('howler.detection');
        await user.click(detectionKey);
      });

      await waitFor(() => {
        expect(mockParameterContext.addFilter).toHaveBeenCalledWith('-howler.detection:"Test Detection"');
        expect(mockParameterContext.setQuery).not.toHaveBeenCalled();
      });
    });

    it('should generate exclusion query for array values', async () => {
      mockGetMatchingTemplate.mockResolvedValue(
        createMockTemplate({
          keys: ['howler.outline.indicators']
        })
      );

      rerender(
        <Wrapper>
          <RecordContextMenu getSelectedId={mockGetSelectedId}>
            <div>Test Content</div>
          </RecordContextMenu>
        </Wrapper>
      );

      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        const excludesMenuItem = screen.getByText('Exclude By');
        fireEvent.mouseEnter(excludesMenuItem);
      });

      await waitFor(() => {
        expect(screen.getByTestId('excludes-submenu')).toBeInTheDocument();
      });

      await act(async () => {
        const tagsKey = screen.getByText('howler.outline.indicators');
        await user.click(tagsKey);
      });

      await waitFor(() => {
        expect(mockParameterContext.addFilter).toHaveBeenCalledWith('-howler.outline.indicators:("a" OR "b" OR "c")');
      });
    });

    it('should preserve existing query when adding exclusion', async () => {
      mockParameterContext.query = 'howler.status:open';

      const contextMenuWrapper = screen.getByText('Test Content').parentElement;
      fireEvent.contextMenu(contextMenuWrapper);

      await waitFor(() => {
        const excludesMenuItem = screen.getByText('Exclude By');
        fireEvent.mouseEnter(excludesMenuItem);
      });

      await waitFor(() => {
        expect(screen.getByTestId('excludes-submenu')).toBeInTheDocument();
      });

      await act(async () => {
        const detectionKey = screen.getByText('howler.detection');
        await user.click(detectionKey);
      });

      await waitFor(() => {
        expect(mockParameterContext.addFilter).toHaveBeenCalledWith('-howler.detection:"Test Detection"');
        expect(mockParameterContext.query).toBe('howler.status:open');
        expect(mockParameterContext.setQuery).not.toHaveBeenCalled();
      });
    });

    it('should render outline fields in the exclusion menu when template has no keys', async () => {
      mockGetMatchingTemplate.mockResolvedValue(
        createMockTemplate({
          keys: []
        })
      );

      rerender(
        <Wrapper>
          <RecordContextMenu getSelectedId={mockGetSelectedId}>
            <div>Test Content</div>
          </RecordContextMenu>
        </Wrapper>
      );

      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      expect(screen.getByText('Exclude By')).toBeInTheDocument();

      act(() => {
        fireEvent.mouseEnter(screen.getByText('Exclude By'));
      });

      await waitFor(() => {
        expect(screen.getByTestId('excludes-submenu').textContent).toContain('howler.outline.indicators');
      });
    });

    it('should skip null field values in exclusion menu', async () => {
      act(() => {
        mockRecordContext.records['test-hit-1'].event = {};
      });

      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        const excludesMenuItem = screen.getByText('Exclude By');
        fireEvent.mouseEnter(excludesMenuItem);
      });

      await waitFor(() => {
        const submenu = screen.getByTestId('excludes-submenu');
        expect(submenu).toBeInTheDocument();
        expect(submenu.textContent).toContain('howler.detection');
        expect(submenu.textContent).not.toContain('event.id');
      });
    });
  });

  describe('Inclusion Filter Functionality', () => {
    beforeEach(() => {
      mockGetMatchingTemplate.mockResolvedValue(
        createMockTemplate({
          keys: ['howler.detection', 'event.id']
        })
      );

      rerender(
        <Wrapper>
          <RecordContextMenu getSelectedId={mockGetSelectedId}>
            <div>Test Content</div>
          </RecordContextMenu>
        </Wrapper>
      );
    });

    it('should render inclusion submenu with template keys', async () => {
      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      await waitFor(() => {
        expect(screen.getByText('Include By')).toBeInTheDocument();
      });

      act(() => {
        const includesMenuItem = screen.getByText('Include By');
        fireEvent.mouseEnter(includesMenuItem);
      });

      await waitFor(() => {
        const submenu = screen.getByTestId('includes-submenu');
        expect(submenu).toBeInTheDocument();
        expect(submenu.textContent).toContain('howler.detection');
        expect(submenu.textContent).toContain('event.id');
      });
    });

    it('should generate inclusion query for single value', async () => {
      mockParameterContext.query = 'howler.status:open';
      mockRecordContext.records['test-hit-1'].howler.detection = 'Test "Detection"';
      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      act(() => {
        const includesMenuItem = screen.getByText('Include By');
        fireEvent.mouseEnter(includesMenuItem);
      });

      await waitFor(() => {
        expect(screen.getByTestId('includes-submenu')).toBeInTheDocument();
      });

      await act(async () => {
        const detectionKey = screen.getByText('howler.detection');
        await user.click(detectionKey);
      });

      await waitFor(() => {
        expect(mockParameterContext.addFilter).toHaveBeenCalledWith('howler.detection:"Test \\"Detection\\""');
        expect(mockParameterContext.query).toBe('howler.status:open');
        expect(mockParameterContext.setQuery).not.toHaveBeenCalled();
      });
    });

    it('should generate inclusion query for array values', async () => {
      mockGetMatchingTemplate.mockResolvedValue(
        createMockTemplate({
          keys: ['howler.outline.indicators']
        })
      );

      rerender(
        <Wrapper>
          <RecordContextMenu getSelectedId={mockGetSelectedId}>
            <div>Test Content</div>
          </RecordContextMenu>
        </Wrapper>
      );

      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        const includesMenuItem = screen.getByText('Include By');
        fireEvent.mouseEnter(includesMenuItem);
      });

      await waitFor(() => {
        expect(screen.getByTestId('includes-submenu')).toBeInTheDocument();
      });

      await act(async () => {
        const tagsKey = screen.getByText('howler.outline.indicators');
        await user.click(tagsKey);
      });

      await waitFor(() => {
        expect(mockParameterContext.addFilter).toHaveBeenCalledWith('howler.outline.indicators:("a" OR "b" OR "c")');
      });
    });

    it('should preserve existing query when adding inclusion', async () => {
      mockParameterContext.query = 'howler.status:open';

      const contextMenuWrapper = screen.getByText('Test Content').parentElement;
      fireEvent.contextMenu(contextMenuWrapper);

      await waitFor(() => {
        const includesMenuItem = screen.getByText('Include By');
        fireEvent.mouseEnter(includesMenuItem);
      });

      await waitFor(() => {
        expect(screen.getByTestId('includes-submenu')).toBeInTheDocument();
      });

      await act(async () => {
        const detectionKey = screen.getByText('howler.detection');
        await user.click(detectionKey);
      });

      await waitFor(() => {
        expect(mockParameterContext.addFilter).toHaveBeenCalledWith('howler.detection:"Test Detection"');
        expect(mockParameterContext.query).toBe('howler.status:open');
        expect(mockParameterContext.setQuery).not.toHaveBeenCalled();
      });
    });

    it('should render outline fields in the inclusion menu when template has no keys', async () => {
      mockGetMatchingTemplate.mockResolvedValue(
        createMockTemplate({
          keys: []
        })
      );

      rerender(
        <Wrapper>
          <RecordContextMenu getSelectedId={mockGetSelectedId}>
            <div>Test Content</div>
          </RecordContextMenu>
        </Wrapper>
      );

      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      act(() => {
        fireEvent.mouseEnter(screen.getByText('Include By'));
      });

      await waitFor(() => {
        expect(screen.getByTestId('includes-submenu').textContent).toContain('howler.outline.indicators');
      });

      await act(async () => {
        await user.click(screen.getByText('howler.outline.indicators'));
      });

      expect(mockParameterContext.addFilter).toHaveBeenCalledWith(
        expect.stringContaining('howler.outline.indicators:("a" OR "b" OR "c")')
      );
    });

    it('should skip null field values in inclusion menu', async () => {
      act(() => {
        mockRecordContext.records['test-hit-1'].event = {};
      });

      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        const includesMenuItem = screen.getByText('Include By');
        fireEvent.mouseEnter(includesMenuItem);
      });

      await waitFor(() => {
        const submenu = screen.getByTestId('includes-submenu');
        expect(submenu).toBeInTheDocument();
        expect(submenu.textContent).toContain('howler.detection');
        expect(submenu.textContent).not.toContain('event.id');
      });
    });
  });

  describe('Multiple Hit Selection', () => {
    it('should use selectedRecords when current hit is included', async () => {
      act(() => {
        mockRecordContext.records['hit-1'] = createMockHit({ howler: { id: 'hit-1' } });
        mockRecordContext.records['hit-2'] = createMockHit({ howler: { id: 'hit-2' } });
        mockRecordContext.selectedRecords.push(mockRecordContext.records['hit-1'], mockRecordContext.records['hit-2']);
        mockGetSelectedId.mockReturnValue('hit-1');
      });

      const contextMenuWrapper = screen.getByText('Test Content').parentElement;
      await user.pointer({ keys: '[MouseRight]', target: contextMenuWrapper });

      // The component should use selectedRecords for actions
      // We can verify this indirectly through the useHitActions hook receiving the right data
      expect(screen.getByRole('menu')).toBeInTheDocument();
      expect(mockGetSelectedId).toHaveBeenCalled();
    });

    it('should use only current hit when not in selectedRecords', async () => {
      act(() => {
        mockRecordContext.records['hit-1'] = createMockHit({ howler: { id: 'hit-1' } });
        mockRecordContext.selectedRecords.push(mockRecordContext.records['hit-1']);
        mockGetSelectedId.mockReturnValue('test-hit-1');
      });

      const contextMenuWrapper = screen.getByText('Test Content').parentElement;
      await user.pointer({ keys: '[MouseRight]', target: contextMenuWrapper });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      expect(mockGetSelectedId).toHaveBeenCalled();
    });
  });

  describe('Dynamic Data Loading', () => {
    let contextMenuWrapper: HTMLElement;
    beforeEach(async () => {
      contextMenuWrapper = screen.getByText('Test Content').parentElement;
      await user.pointer({ keys: '[MouseRight]', target: contextMenuWrapper });
    });

    it('should call getMatchingAnalytic when hit has analytic', async () => {
      await waitFor(() => {
        expect(mockGetMatchingAnalytic).toHaveBeenCalledWith(mockRecordContext.records['test-hit-1']);
      });
    });

    it('should call getMatchingTemplate when menu opens', async () => {
      await waitFor(() => {
        expect(mockGetMatchingTemplate).toHaveBeenCalledWith(mockRecordContext.records['test-hit-1']);
      });
    });

    it('should reset state when menu closes', async () => {
      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      act(() => {
        // Hover to show submenu
        const assessmentMenuItem = screen.getByText('Assess');
        fireEvent.mouseEnter(assessmentMenuItem);
      });

      await waitFor(() => {
        expect(screen.getByTestId('assessment-submenu')).toBeInTheDocument();
      });

      await user.click(screen.getByRole('menu'));

      await waitFor(() => {
        expect(screen.queryByRole('menu')).not.toBeInTheDocument();
      });

      act(() => {
        // Reopen to verify state was reset
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
        // Submenu should not be visible without hover
        expect(screen.queryByTestId('assessment-submenu')).toBeNull();
      });
    });
  });

  describe('Edge Cases and Error Handling', () => {
    it('should not crash when hit is null', async () => {
      act(() => {
        mockRecordContext.records = {} as any;
      });

      const contextMenuWrapper = screen.getByText('Test Content').parentElement;
      fireEvent.contextMenu(contextMenuWrapper);

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      expect(screen.queryByRole('menu')).toBeInTheDocument();
    });

    it('should render exclusion menu for outline fields when template is null', async () => {
      mockGetMatchingTemplate.mockResolvedValue(null);

      rerender(
        <Wrapper>
          <RecordContextMenu getSelectedId={mockGetSelectedId}>
            <div>Test Content</div>
          </RecordContextMenu>
        </Wrapper>
      );

      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      expect(screen.getByText('Exclude By')).toBeInTheDocument();
    });

    it('should render inclusion menu for outline fields when template is null', async () => {
      mockGetMatchingTemplate.mockResolvedValue(null);

      rerender(
        <Wrapper>
          <RecordContextMenu getSelectedId={mockGetSelectedId}>
            <div>Test Content</div>
          </RecordContextMenu>
        </Wrapper>
      );

      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      expect(screen.getByText('Include By')).toBeInTheDocument();
    });

    it('should handle API failure gracefully', async () => {
      mockDispatchApi.mockResolvedValue(null);

      rerender(
        <Wrapper>
          <RecordContextMenu getSelectedId={mockGetSelectedId}>
            <div>Test Content</div>
          </RecordContextMenu>
        </Wrapper>
      );

      const contextMenuWrapper = screen.getByText('Test Content').parentElement;
      fireEvent.contextMenu(contextMenuWrapper);

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      const actionsMenuItem = screen.getByTestId('actions-menu-item');
      expect(actionsMenuItem).toHaveAttribute('aria-disabled', 'true');
    });

    it('should not call getMatchingAnalytic or getMatchingTemplate when hit has no analytic', async () => {
      act(() => {
        mockRecordContext.records['test-hit-1'].howler.analytic = null;
      });

      const contextMenuWrapper = screen.getByText('Test Content').parentElement;
      fireEvent.contextMenu(contextMenuWrapper);

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      expect(mockGetMatchingAnalytic).not.toHaveBeenCalled();
    });

    it('should call plugin store with hits array', async () => {
      const contextMenuWrapper = screen.getByText('Test Content').parentElement;
      fireEvent.contextMenu(contextMenuWrapper);

      await waitFor(() => {
        expect(screen.getByRole('menu')).toBeInTheDocument();
      });

      // Plugin store should be called during menu render
      expect(mockPluginStoreExecuteFunction).toHaveBeenCalled();
    });
  });

  describe('Add to Case Menu Item', () => {
    it('should render "Add to Case" item in the menu', async () => {
      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByText('Add to Case')).toBeInTheDocument();
      });
    });

    it('should enable "Add to Case" when a record is present', async () => {
      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        const menuItems = screen.getAllByRole('menuitem');
        const addToCaseItem = menuItems.find(item => item.textContent?.includes('Add to Case'));
        expect(addToCaseItem).toHaveAttribute('aria-disabled', 'false');
      });
    });

    it('should disable "Add to Case" when record is null', async () => {
      act(() => {
        mockRecordContext.records['test-hit-1'] = null;
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        const menuItems = screen.getAllByRole('menuitem');
        const addToCaseItem = menuItems.find(item => item.textContent?.includes('Add to Case'));
        expect(addToCaseItem).toHaveAttribute('aria-disabled', 'true');
      });
    });

    it('should call showModal with an AddToCaseModal element when clicked', async () => {
      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        expect(screen.getByText('Add to Case')).toBeInTheDocument();
      });

      await act(async () => {
        await user.click(screen.getByText('Add to Case'));
      });

      await waitFor(() => {
        expect(mockShowModal).toHaveBeenCalledOnce();
        expect(mockShowModal).toHaveBeenCalledWith(
          expect.objectContaining({ type: expect.any(Function) }),
          expect.objectContaining({ maxHeight: expect.any(String) })
        );
      });
    });
  });

  describe('Role-Based Action Permissions', () => {
    afterEach(() => {
      // Reset to default user with required roles
      mockUseAppUser.mockReturnValue({
        user: {
          username: 'test-user',
          roles: ['automation_basic', 'actionrunner_basic']
        }
      });
    });

    it('should disable actions menu when user lacks required roles', async () => {
      mockUseAppUser.mockReturnValue({
        user: {
          username: 'test-user',
          roles: ['user', 'viewer']
        }
      });

      const mockActions = [createMockAction({ action_id: 'action-1', name: 'Custom Action 1' })];
      mockDispatchApi.mockResolvedValue({ items: mockActions });

      rerender(
        <Wrapper>
          <RecordContextMenu getSelectedId={mockGetSelectedId}>
            <div>Test Content</div>
          </RecordContextMenu>
        </Wrapper>
      );

      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        const actionsMenuItem = screen.getByTestId('actions-menu-item');
        expect(actionsMenuItem).toHaveAttribute('aria-disabled', 'true');
      });
    });

    it('should enable actions menu when user has automation_basic role', async () => {
      mockUseAppUser.mockReturnValue({
        user: {
          username: 'test-user',
          roles: ['automation_basic']
        }
      });

      const mockActions = [createMockAction({ action_id: 'action-1', name: 'Custom Action 1' })];
      mockDispatchApi.mockResolvedValue({ items: mockActions });

      rerender(
        <Wrapper>
          <RecordContextMenu getSelectedId={mockGetSelectedId}>
            <div>Test Content</div>
          </RecordContextMenu>
        </Wrapper>
      );

      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        const actionsMenuItem = screen.getByTestId('actions-menu-item');
        expect(actionsMenuItem).not.toHaveAttribute('aria-disabled', 'true');
      });
    });

    it('should enable actions menu when user has actionrunner_advanced role', async () => {
      mockUseAppUser.mockReturnValue({
        user: {
          username: 'test-user',
          roles: ['actionrunner_advanced']
        }
      });

      const mockActions = [createMockAction({ action_id: 'action-1', name: 'Custom Action 1' })];
      mockDispatchApi.mockResolvedValue({ items: mockActions });

      rerender(
        <Wrapper>
          <RecordContextMenu getSelectedId={mockGetSelectedId}>
            <div>Test Content</div>
          </RecordContextMenu>
        </Wrapper>
      );

      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        const actionsMenuItem = screen.getByTestId('actions-menu-item');
        expect(actionsMenuItem).not.toHaveAttribute('aria-disabled', 'true');
      });
    });

    it('should still disable actions menu when user has roles but no actions available', async () => {
      mockUseAppUser.mockReturnValue({
        user: {
          username: 'test-user',
          roles: ['automation_advanced']
        }
      });
      mockDispatchApi.mockResolvedValue({ items: [] });

      rerender(
        <Wrapper>
          <RecordContextMenu getSelectedId={mockGetSelectedId}>
            <div>Test Content</div>
          </RecordContextMenu>
        </Wrapper>
      );

      act(() => {
        const contextMenuWrapper = screen.getByText('Test Content').parentElement;
        fireEvent.contextMenu(contextMenuWrapper);
      });

      await waitFor(() => {
        const actionsMenuItem = screen.getByTestId('actions-menu-item');
        expect(actionsMenuItem).toHaveAttribute('aria-disabled', 'true');
      });
    });
  });
});
