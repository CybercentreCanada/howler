import { ErrorOutline } from '@mui/icons-material';
import { Alert, AlertTitle, Box, LinearProgress, Stack, Tooltip, Typography, useMediaQuery } from '@mui/material';
import { AppListEmpty, PageCenter } from '@tui/core';
import { ParameterContext } from 'components/app/providers/ParameterProvider';
import { RecordSearchContext } from 'components/app/providers/RecordSearchProvider';
import FlexOne from 'components/elements/addons/layout/FlexOne';
import FlexPort from 'components/elements/addons/layout/FlexPort';
import VSBox from 'components/elements/addons/layout/vsbox/VSBox';
import VSBoxContent from 'components/elements/addons/layout/vsbox/VSBoxContent';
import VSBoxHeader from 'components/elements/addons/layout/vsbox/VSBoxHeader';
import SearchPagination from 'components/elements/addons/search/SearchPagination';
import SearchTotal from 'components/elements/addons/search/SearchTotal';
import HowlerCard from 'components/elements/display/HowlerCard';
import EventCard from 'components/elements/event/EventCard';
import HitCard from 'components/elements/hit/HitCard';
import { HitLayout } from 'components/elements/hit/HitLayout';
import RecordList, { type RecordListItem } from 'components/elements/record/RecordList';
import { useMyLocalStorageItem } from 'components/hooks/useMyLocalStorage';
import type { FC } from 'react';
import React, { memo, useCallback } from 'react';
import { isMobile } from 'react-device-detect';
import { useTranslation } from 'react-i18next';
import { useContextSelector } from 'use-context-selector';
import { StorageKey } from 'utils/constants';
import { isCase, isEvent, isHit } from 'utils/typeUtils';
import QuerySettings from './QuerySettings';
import RecordQuery from './RecordQuery';
import SearchActionMenu from './shared/SearchActionMenu';

const SearchPane: FC = () => {
  const { t } = useTranslation();

  const query = useContextSelector(ParameterContext, ctx => ctx.query);
  const setOffset = useContextSelector(ParameterContext, ctx => ctx.setOffset);

  const triggerSearch = useContextSelector(RecordSearchContext, ctx => ctx.search);
  const searching = useContextSelector(RecordSearchContext, ctx => ctx.searching);
  const response = useContextSelector(RecordSearchContext, ctx => ctx.response);
  const error = useContextSelector(RecordSearchContext, ctx => ctx.error);

  const searchPaneWidth = useMyLocalStorageItem(StorageKey.SEARCH_PANE_WIDTH, null)[0];
  const pageCount = useMyLocalStorageItem(StorageKey.PAGE_COUNT, 25)[0];
  const [hitLayout] = useMyLocalStorageItem<HitLayout>(StorageKey.HIT_LAYOUT, HitLayout.NORMAL);
  const layout: HitLayout = isMobile ? HitLayout.COMFY : hitLayout;

  const verticalSorters = useMediaQuery('(max-width: 1919px)') || (searchPaneWidth ?? Number.MAX_SAFE_INTEGER) < 900;

  const checkMiddleClick = useCallback((event: React.MouseEvent<HTMLElement>, record: RecordListItem) => {
    if (event.button === 1 && !isCase(record)) {
      window.open(`${window.origin}/hits/${record.howler.id}`, '_blank');
      event.stopPropagation();
      event.preventDefault();
    }
  }, []);

  return (
    <FlexPort id="hitscrollbar">
      <PageCenter textAlign="left" mt={0} mb={6} ml={0} mr={0} maxWidth="1500px">
        <VSBox top={0}>
          <Stack ml={-1} mr={-1} sx={{ '& .overflowingContentWidgets > *': { zIndex: '2000 !important' } }} spacing={1}>
            <Stack direction="row" spacing={1} alignItems="center">
              <Typography
                sx={{ color: 'text.secondary', fontSize: '0.9em', fontStyle: 'italic', mb: 0.5 }}
                variant="body2"
              >
                {t('hit.search.prompt')}
              </Typography>
              {error && (
                <Tooltip title={`${t('route.advanced.error')}: ${error}`}>
                  <ErrorOutline fontSize="small" color="error" />
                </Tooltip>
              )}
              <FlexOne />
              <SearchActionMenu query={query!} />
            </Stack>
          </Stack>

          <VSBoxHeader ml={-3} mr={-3} px={2} pb={1} sx={{ zIndex: 989 }}>
            <Stack sx={{ pt: 1 }}>
              <Stack sx={{ position: 'relative', flex: 1 }}>
                <RecordQuery searching={searching} triggerSearch={triggerSearch} />
                {searching && (
                  <LinearProgress
                    sx={theme => ({
                      position: 'absolute',
                      left: 0,
                      right: 0,
                      bottom: 0,
                      borderBottomLeftRadius: theme.shape.borderRadius,
                      borderBottomRightRadius: theme.shape.borderRadius
                    })}
                  />
                )}
              </Stack>

              <QuerySettings verticalSorters={verticalSorters} boxSx={{ position: 'relative', pt: 1.5 }} />
            </Stack>

            {response && (
              <Stack direction="row" alignItems="center" sx={{ pt: 1 }}>
                <SearchTotal
                  total={response.total}
                  pageLength={response.items.length}
                  offset={response.offset}
                  sx={theme => ({ color: theme.palette.text.secondary, fontSize: '0.9em', fontStyle: 'italic' })}
                />
                <Box flex={1} />
                <SearchPagination
                  total={response.total}
                  limit={pageCount}
                  offset={response.offset}
                  onChange={nextOffset => setOffset(nextOffset)}
                />
              </Stack>
            )}
          </VSBoxHeader>
          <VSBoxContent mr={-1} ml={-1} mt={1}>
            {!response ? (
              <AppListEmpty />
            ) : (
              <RecordList
                items={response.items}
                getItemKey={record => record.howler.id}
                getItemId={record => record.howler.id}
                isSelectable={record => isHit(record) || isEvent(record)}
                onAuxClick={checkMiddleClick}
                renderItem={(record, wrapRecord) => {
                  const content = (
                    <>
                      {isHit(record) && <HitCard id={record.howler.id} layout={layout} />}
                      {isEvent(record) && <EventCard id={record.howler.id} event={record} />}
                      {!isHit(record) && !isEvent(record) && (
                        <HowlerCard tabIndex={0} sx={{ position: 'relative' }}>
                          <Alert variant="outlined" severity="error">
                            <AlertTitle>{t('hit.search.record.invalid')}</AlertTitle>
                          </Alert>
                        </HowlerCard>
                      )}
                    </>
                  );

                  return isHit(record) || isEvent(record) ? wrapRecord(content) : content;
                }}
              />
            )}
          </VSBoxContent>
        </VSBox>
      </PageCenter>
    </FlexPort>
  );
};

export default memo(SearchPane);
