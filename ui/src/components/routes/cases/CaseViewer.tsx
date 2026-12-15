import { InfoOutlined, ViewSidebar } from '@mui/icons-material';
import { Box, IconButton, Stack, Tooltip } from '@mui/material';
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
        <Tooltip title={t('page.cases.panes.items_shortcut')}>
          <IconButton
            aria-label={t('page.cases.panes.items')}
            aria-controls={itemsOpen ? 'case-items-pane' : undefined}
            aria-keyshortcuts="Alt+Shift+1"
            aria-pressed={itemsOpen}
            color={itemsOpen ? 'primary' : 'default'}
            onClick={() => setItemsOpen(!itemsOpen)}
          >
            <ViewSidebar />
          </IconButton>
        </Tooltip>
        <CaseSidebarNavigation caseId={caseId} iconsOnly />
      </Stack>
      {itemsOpen && (
        <>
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
            onResize={setItemsWidth}
          />
        </>
      )}
      <Box sx={{ maxHeight: 'calc(100vh - 64px)', minWidth: 200, flex: 1, overflow: 'auto' }}>
        <ErrorBoundary>
          <Outlet context={_case} />
        </ErrorBoundary>
      </Box>
      {detailsOpen && (
        <>
          <CasePaneSplitter
            label={t('page.cases.panes.resize_details')}
            controls="case-details-pane"
            width={detailsWidth}
            min={240}
            max={600}
            side="right"
            onResize={setDetailsWidth}
          />
          <Box id="case-details-pane" sx={{ width: detailsWidth, flexShrink: 0, minWidth: 0 }}>
            <CaseDetails case={_case} />
          </Box>
        </>
      )}
      <Stack sx={{ flexShrink: 0, position: 'sticky', right: 0, zIndex: 2, bgcolor: 'background.paper' }}>
        <Tooltip title={t('page.cases.panes.details_shortcut')}>
          <IconButton
            aria-label={t('page.cases.panes.details')}
            aria-controls={detailsOpen ? 'case-details-pane' : undefined}
            aria-keyshortcuts="Alt+Shift+2"
            aria-pressed={detailsOpen}
            color={detailsOpen ? 'primary' : 'default'}
            onClick={() => setDetailsOpen(!detailsOpen)}
          >
            <InfoOutlined />
          </IconButton>
        </Tooltip>
      </Stack>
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
