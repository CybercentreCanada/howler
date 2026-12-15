import { Box, Stack, useTheme, type SxProps, type Theme } from '@mui/material';
import { ParameterContext } from 'components/app/providers/ParameterProvider';
import { RecordContext } from 'components/app/providers/RecordProvider';
import RecordContextMenu from 'components/elements/record/RecordContextMenu';
import useRecordSelection from 'components/hooks/useRecordSelection';
import type { Case } from 'models/entities/generated/Case';
import type { Event } from 'models/entities/generated/Event';
import type { Hit } from 'models/entities/generated/Hit';
import type { ElementType, MouseEvent, ReactNode } from 'react';
import { Fragment, useCallback } from 'react';
import { Link, useNavigate } from 'react-router';
import { useContextSelector } from 'use-context-selector';
import { grey } from '@mui/material/colors';

export type RecordListItem = Hit | Event | Case;

type RecordListProps<T> = {
  items: T[];
  getItemKey: (item: T) => string;
  getItemId: (item: T) => string;
  isSelectable: (item: T) => boolean;
  renderItem: (item: T, wrapRecord: (content: ReactNode, sx?: SxProps<Theme>) => ReactNode) => ReactNode;
  getNavigationTarget?: (item: T) => string | undefined;
  getNavigationLabel?: (item: T) => string;
  onAuxClick?: (event: MouseEvent<HTMLElement>, item: T) => void;
  contextMenuComponent?: ElementType;
  selectOnPlainClick?: boolean;
  showFilterActions?: boolean;
};

const RecordList = <T,>({
  items,
  getItemKey,
  getItemId,
  isSelectable,
  renderItem,
  getNavigationTarget,
  getNavigationLabel,
  onAuxClick,
  contextMenuComponent,
  selectOnPlainClick = true,
  showFilterActions = true
}: RecordListProps<T>) => {
  const theme = useTheme();
  const navigate = useNavigate();
  const selectedRecords = useContextSelector(RecordContext, ctx => ctx.selectedRecords);
  const selected = useContextSelector(ParameterContext, ctx => ctx.selected);
  const selectableItems = items.filter(isSelectable).map(item => ({ howler: { id: getItemId(item) } }));
  const { onClick } = useRecordSelection(selectableItems);

  const getSelectedId = useCallback((event: React.MouseEvent<HTMLDivElement, globalThis.MouseEvent>) => {
    const target = event.target as HTMLElement;
    return target.closest<HTMLElement>('[data-record-id]')?.dataset.recordId;
  }, []);

  const renderedItems = items.map(item => {
    const id = getItemId(item);
    const selectable = isSelectable(item);
    const selectedRecord = selectable && selectedRecords.some(record => record.howler.id === id);
    const isPrimarySelected = selectable && selected === id;

    const href = getNavigationTarget?.(item);
    const wrapRecord = (content: ReactNode, sx?: SxProps<Theme>): ReactNode => {
      if (!selectable && !href) {
        return content;
      }

      const handleClick = (event: React.MouseEvent<HTMLElement>) => {
        const target = event.target as HTMLElement;
        if (target.closest('a,button,input,select,textarea,[role="button"]')) {
          return;
        }

        if (event.ctrlKey || event.shiftKey) {
          if (selectable) {
            onClick(event, { howler: { id } });
          }
          return;
        }

        if (selectable && selectOnPlainClick) {
          onClick(event, { howler: { id } });
          return;
        }

        if (href) {
          void navigate(href);
        }
      };

      const rowSx: SxProps<Theme> = [
        {
          position: 'relative',
          display: 'block',
          mb: 2,
          cursor: 'pointer',
          color: 'inherit',
          textDecoration: 'none',
          '& span,p,h6': { cursor: 'text' },
          '& > .MuiPaper-root': {
            border: '4px solid transparent',
            boxShadow: '0px 0px 0px 0px transparent',
            transition: theme.transitions.create(['border-color', 'box-shadow'])
          },
          '& .MuiCardContent-root': { p: 1, pb: 1 },
          '& .MuiCardContent-root:last-child': { paddingBottom: 'inherit' }
        },
        ...(Array.isArray(sx) ? sx : sx ? [sx] : []),
        ...(selectedRecord
          ? [{ '& > .MuiPaper-root': { borderColor: grey[500], boxShadow: `0px 0px 5px 2px ${grey[500]}` } }]
          : []),
        ...(isPrimarySelected
          ? [
              {
                '& > .MuiPaper-root': {
                  borderColor: 'primary.main',
                  boxShadow: `0px 0px 5px 2px ${theme.palette.primary.main}`
                }
              }
            ]
          : [])
      ];

      const sharedProps = {
        'data-record-id': selectable ? id : undefined,
        onClick: handleClick,
        onContextMenu: selectable ? undefined : (event: React.MouseEvent<HTMLElement>) => event.stopPropagation(),
        onAuxClick: (event: React.MouseEvent<HTMLElement>) => {
          const target = event.target as HTMLElement;
          if (!target.closest('a,button,input,select,textarea,[role="button"]')) {
            onAuxClick?.(event, item);
          }
        },
        sx: rowSx
      };

      return (
        <Box {...sharedProps}>
          {content}
          {href && (
            <Box
              component={Link}
              to={href}
              aria-label={getNavigationLabel?.(item) ?? id}
              onClick={event => {
                if (selectable && (event.ctrlKey || event.shiftKey)) {
                  event.preventDefault();
                  onClick(event, { howler: { id } });
                }
              }}
              sx={{
                position: 'absolute',
                width: '1px',
                height: '1px',
                p: 0,
                m: '-1px',
                overflow: 'hidden',
                clip: 'rect(0, 0, 0, 0)',
                whiteSpace: 'nowrap',
                border: 0,
                '&:focus': {
                  position: 'static',
                  width: 'auto',
                  height: 'auto',
                  p: 0.5,
                  m: 0,
                  overflow: 'visible',
                  clip: 'auto',
                  whiteSpace: 'normal'
                }
              }}
            >
              {getNavigationLabel?.(item) ?? id}
            </Box>
          )}
        </Box>
      );
    };

    const content = renderItem(item, wrapRecord);
    const key = getItemKey(item);

    return (
      <Fragment key={key}>
        {selectable || getNavigationTarget?.(item) ? (
          content
        ) : (
          <Box onContextMenu={event => event.stopPropagation()}>{content}</Box>
        )}
      </Fragment>
    );
  });

  return (
    <RecordContextMenu
      getSelectedId={getSelectedId}
      Component={contextMenuComponent}
      showFilterActions={showFilterActions}
    >
      {contextMenuComponent ? renderedItems : <Stack>{renderedItems}</Stack>}
    </RecordContextMenu>
  );
};

export default RecordList;
