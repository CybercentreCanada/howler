import { ChevronLeft, ChevronRight } from '@mui/icons-material';
import { Box, Collapse, Divider, Fab, IconButton, Stack, Tooltip } from '@mui/material';
import { useAppUser } from '@tui/core';
import { SocketContext } from 'components/app/providers/SocketProvider';
import useLocalStorageItem from 'components/hooks/useLocalStorageItem';
import type { HowlerUser } from 'models/entities/HowlerUser';
import type { Case } from 'models/entities/generated/Case';
import { memo, useContext, useEffect, type FC } from 'react';
import { useTranslation } from 'react-i18next';
import { Outlet, useParams } from 'react-router';
import { MY_LOCAL_STORAGE_PREFIX } from 'utils/constants';
import NotFoundPage from '../404';
import ErrorBoundary from '../ErrorBoundary';
import CaseDetails from './detail/CaseDetails';
import CaseSidebar from './detail/CaseSidebar';
import CaseSidebarNavigation from './detail/CaseSidebarNavigation';
import CasePaneSplitter from './detail/CasePaneSplitter';
import useCase from './hooks/useCase';

const CasePaneLayout: FC<{ case: Case; caseId?: string; update: (updatedCase: Case) => void; username: string }> = ({
  case: _case,
  caseId,
  update,
  username
}) => {
  const { t } = useTranslation();
  const prefix = `${MY_LOCAL_STORAGE_PREFIX}.casePanes.${encodeURIComponent(username)}`;
  const [itemsOpen, setItemsOpen] = useLocalStorageItem(`${prefix}.itemsOpen`, true);
  const [detailsOpen, setDetailsOpen] = useLocalStorageItem(`${prefix}.detailsOpen`, true);
  const [storedItemsWidth, setItemsWidth] = useLocalStorageItem(`${prefix}.itemsWidth`, 350);
  const [storedDetailsWidth, setDetailsWidth] = useLocalStorageItem(`${prefix}.detailsWidth`, 300);
  const itemsWidth = Number.isFinite(storedItemsWidth) ? Math.max(220, Math.min(600, storedItemsWidth)) : 350;
  const detailsWidth = Number.isFinite(storedDetailsWidth) ? Math.max(240, Math.min(600, storedDetailsWidth)) : 300;

  useEffect(() => {
    const onKeyDown = (event: globalThis.KeyboardEvent) => {
      const target = event.target;
      if (
        event.defaultPrevented ||
        event.repeat ||
        !event.altKey ||
        !event.shiftKey ||
        event.ctrlKey ||
        event.metaKey ||
        (target instanceof Element &&
          target.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"]), [role="textbox"]'))
      ) {
        return;
      }
      if (event.code === 'Digit1') {
        event.preventDefault();
        setItemsOpen(!itemsOpen);
      } else if (event.code === 'Digit2') {
        event.preventDefault();
        setDetailsOpen(!detailsOpen);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [itemsOpen, detailsOpen, setItemsOpen, setDetailsOpen]);

  return (
    <Stack direction="row" height="100%" minWidth={0} sx={{ overflowX: 'auto' }}>
      <Stack
        component="nav"
        aria-label={t('page.cases.panes.navigation')}
        sx={{
          flexShrink: 0,
          borderRight: 1,
          borderColor: 'divider',
          position: 'sticky',
          left: 0,
          zIndex: 2,
          bgcolor: 'background.paper'
        }}
      >
        <CaseSidebarNavigation caseId={caseId} iconsOnly />
        <Box sx={{ flexGrow: 1 }} />
        <Divider />
        <Tooltip title={t('page.cases.panes.items_shortcut')} placement="right">
          <IconButton
            aria-label={t('page.cases.panes.items')}
            aria-controls={itemsOpen ? 'case-items-pane' : undefined}
            aria-keyshortcuts="Alt+Shift+1"
            aria-pressed={itemsOpen}
            onClick={() => setItemsOpen(!itemsOpen)}
            sx={{ borderRadius: 0, minHeight: theme => theme.spacing(6) }}
          >
            <ChevronRight
              sx={theme => ({
                transform: itemsOpen ? 'rotate(180deg)' : undefined,
                transition: theme.transitions.create('transform', {
                  easing: theme.transitions.easing.sharp,
                  duration: itemsOpen
                    ? theme.transitions.duration.leavingScreen
                    : theme.transitions.duration.enteringScreen
                })
              })}
            />
          </IconButton>
        </Tooltip>
      </Stack>
      <Collapse in={itemsOpen} orientation="horizontal" unmountOnExit sx={{ flexShrink: 0, height: '100%' }}>
        <Stack direction="row" height="100%">
          <Box id="case-items-pane" sx={{ width: itemsWidth, flexShrink: 0, minWidth: 0 }}>
            <CaseSidebar case={_case} update={update} />
          </Box>
          <CasePaneSplitter
            label={t('page.cases.panes.resize_items')}
            controls="case-items-pane"
            width={itemsWidth}
            min={220}
            max={600}
            side="left"
            active={itemsOpen}
            onResize={setItemsWidth}
          />
        </Stack>
      </Collapse>
      <Box
        sx={{
          flex: 1,
          minWidth: 200,
          maxHeight: 'calc(100vh - 64px)',
          position: 'relative',
          display: 'flex',
          flexDirection: 'column'
        }}
      >
        {!detailsOpen && (
          <Tooltip title={t('page.cases.panes.details_shortcut')} placement="left">
            <Fab
              size="small"
              color="primary"
              aria-label={t('page.cases.panes.details')}
              aria-keyshortcuts="Alt+Shift+2"
              aria-pressed={detailsOpen}
              onClick={() => setDetailsOpen(!detailsOpen)}
              sx={theme => ({
                position: 'absolute',
                top: theme.spacing(1),
                right: theme.spacing(1),
                zIndex: 2
              })}
            >
              <ChevronLeft />
            </Fab>
          </Tooltip>
        )}
        <Box sx={{ flex: 1, overflow: 'auto' }}>
          <ErrorBoundary>
            <Outlet context={_case} />
          </ErrorBoundary>
        </Box>
      </Box>
      <Collapse in={detailsOpen} orientation="horizontal" unmountOnExit sx={{ flexShrink: 0, height: '100%' }}>
        <Stack direction="row" height="100%">
          <CasePaneSplitter
            label={t('page.cases.panes.resize_details')}
            controls="case-details-pane"
            width={detailsWidth}
            min={240}
            max={600}
            side="right"
            active={detailsOpen}
            onResize={setDetailsWidth}
          />
          <Box id="case-details-pane" sx={{ width: detailsWidth, flexShrink: 0, minWidth: 0 }}>
            <CaseDetails
              case={_case}
              headerAction={
                detailsOpen ? (
                  <Tooltip title={t('page.cases.panes.details_shortcut')} placement="left">
                    <IconButton
                      aria-label={t('page.cases.panes.details')}
                      aria-controls="case-details-pane"
                      aria-keyshortcuts="Alt+Shift+2"
                      aria-pressed={detailsOpen}
                      onClick={() => setDetailsOpen(!detailsOpen)}
                    >
                      <ChevronLeft
                        sx={theme => ({
                          transform: 'rotate(180deg)',
                          transition: theme.transitions.create('transform', {
                            easing: theme.transitions.easing.sharp,
                            duration: theme.transitions.duration.leavingScreen
                          })
                        })}
                      />
                    </IconButton>
                  </Tooltip>
                ) : null
              }
            />
          </Box>
        </Stack>
      </Collapse>
    </Stack>
  );
};

const CaseViewer: FC = () => {
  const params = useParams();
  const { case: _case, missing, update } = useCase({ caseId: params.id });
  const { emit, open, fetchViewers } = useContext(SocketContext);
  const { user } = useAppUser<HowlerUser>();

  useEffect(() => {
    if (!params.id) {
      return;
    }

    void fetchViewers(params.id);

    if (open) {
      emit({
        broadcast: false,
        action: 'viewing',
        id: params.id
      });

      return () => {
        emit({
          broadcast: false,
          action: 'stop_viewing',
          id: params.id
        });
      };
    }
  }, [emit, params.id, open, fetchViewers]);

  if (missing) {
    return <NotFoundPage />;
  }

  return (
    <ErrorBoundary>
      <CasePaneLayout
        key={user?.username}
        username={user?.username ?? ''}
        caseId={params.id}
        case={_case}
        update={updatedCase => update(updatedCase, false)}
      />
    </ErrorBoundary>
  );
};

export default memo(CaseViewer);
