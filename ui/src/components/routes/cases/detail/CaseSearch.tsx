import { Box, Skeleton, Stack, Typography } from '@mui/material';
import { PageCenter } from '@tui/core';
import api from 'api';
import type { HowlerSearchResponse } from 'api/search';
import type { FuzzySearchItem } from 'api/v2/fuzzy';
import { ParameterContext } from 'components/app/providers/ParameterProvider';
import { RecordContext } from 'components/app/providers/RecordProvider';
import SearchPagination from 'components/elements/addons/search/SearchPagination';
import SearchTotal from 'components/elements/addons/search/SearchTotal';
import CaseCard from 'components/elements/case/CaseCard';
import EventCard from 'components/elements/event/EventCard';
import HitCard from 'components/elements/hit/HitCard';
import { HitLayout } from 'components/elements/hit/HitLayout';
import RecordList, { type RecordListItem } from 'components/elements/record/RecordList';
import FuzzySearchBar from 'components/elements/search/FuzzySearchBar';
import { useMyLocalStorageItem } from 'components/hooks/useMyLocalStorage';
import type { Case } from 'models/entities/generated/Case';
import type { FC } from 'react';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useOutletContext } from 'react-router';
import { useContextSelector } from 'use-context-selector';
import { StorageKey } from 'utils/constants';
import { isCase, isEvent, isHit } from 'utils/typeUtils';
import { buildPathFromID } from '../utils';

const CaseSearch: FC = () => {
  const { t } = useTranslation();
  const parentCase = useOutletContext<Case>();

  const indexes = useContextSelector(ParameterContext, ctx => ctx.indexes) ?? [];
  const query = useContextSelector(ParameterContext, ctx => ctx.query);
  const loadRecords = useContextSelector(RecordContext, ctx => ctx.loadRecords);
  const parentCaseId = parentCase?.case_id;
  const parentCaseItems = useMemo(() => parentCase?.items ?? [], [parentCase?.items]);

  const [hitLayout] = useMyLocalStorageItem<HitLayout>(StorageKey.HIT_LAYOUT, HitLayout.NORMAL);

  const [loading, setLoading] = useState(false);
  const [response, setResponse] = useState<HowlerSearchResponse<FuzzySearchItem>>();
  const [error, setError] = useState<string | null>(null);
  const [offset, setOffset] = useState(0);
  const [relatedChildCases, setRelatedChildCases] = useState<Case[]>([]);

  const caseIds = useMemo(
    () =>
      [parentCaseId, ...parentCaseItems.filter(item => item.type === 'case').map(item => item.value)].filter(
        (id): id is string => !!id
      ),
    [parentCaseId, parentCaseItems]
  );
  const handleSearch = useCallback(
    async (_query: string, _indexes: string[]) => {
      setLoading(true);
      setError(null);

      try {
        // If no indexes specified, search across all types
        const searchIndexes = _indexes.length > 0 ? _indexes : ['case', 'hit', 'event'];

        // Add case_id to the filters to scope the search to this case and its sub-cases
        const filters = parentCaseId
          ? [`case_id:(${caseIds.join(' OR ')}) OR howler.related:(${caseIds.join(' OR ')})`]
          : [];

        const searchResponse = await api.v2.fuzzy.post({
          query: _query,
          indexes: searchIndexes,
          rows: 25,
          filters,
          offset
        });
        if (!searchResponse) {
          setResponse(undefined);
          return;
        }

        const childCaseIds = new Set(
          parentCaseItems
            .filter(item => item.type === 'case')
            .map(item => item.value)
            .filter((id): id is string => !!id)
        );
        const relatedChildCaseIds = [
          ...new Set(
            searchResponse.items.flatMap(record =>
              isHit(record) || isEvent(record)
                ? parentCaseItems.some(item => item.type === record.__index && item.value === record.howler.id)
                  ? []
                  : (record.howler.related ?? []).filter(id => childCaseIds.has(id))
                : []
            )
          )
        ];
        const childCases = await Promise.all(
          relatedChildCaseIds.map(async childCaseId => {
            try {
              return await api.v2.case.get(childCaseId);
            } catch {
              return undefined;
            }
          })
        );

        setRelatedChildCases(childCases.filter((childCase): childCase is Case => !!childCase));
        loadRecords(searchResponse.items.filter(record => isHit(record) || isEvent(record)));
        setResponse(searchResponse);
      } catch (err: any) {
        setError(err.message || 'An error occurred while searching.');
        setResponse(undefined);
      } finally {
        setLoading(false);
      }
    },
    [caseIds, loadRecords, offset, parentCaseId, parentCaseItems]
  );

  const getNavigationTarget = useCallback(
    (record: RecordListItem) => {
      if (isCase(record)) {
        if (!record.case_id) {
          return undefined;
        }

        const caseItem = parentCaseItems.find(item => item.type === 'case' && item.value === record.case_id);
        return caseItem?.id && caseItem.name && parentCaseId
          ? `/cases/${parentCaseId}/${buildPathFromID(parentCase!, caseItem.id)}`
          : `/cases/${record.case_id}`;
      }

      const caseItem = parentCaseItems.find(item => item.type === record.__index && item.value === record.howler.id);
      if (caseItem?.id && parentCaseId) {
        return `/cases/${parentCaseId}/${buildPathFromID(parentCase!, caseItem.id)}`;
      }

      const childCase = relatedChildCases.find(child =>
        child.items?.some(item => item.type === record.__index && item.value === record.howler.id)
      );
      const childCaseItem = childCase?.items?.find(
        item => item.type === record.__index && item.value === record.howler.id
      );
      const childCaseReference = parentCaseItems.find(
        item => item.type === 'case' && item.value === childCase?.case_id
      );

      if (childCase && childCase.case_id && childCaseItem?.id) {
        const childPath = buildPathFromID(childCase, childCaseItem.id);
        if (childCaseReference?.id && childCaseReference.name && parentCaseId && parentCase) {
          return `/cases/${parentCaseId}/${buildPathFromID(parentCase, childCaseReference.id)}/${childPath}`;
        }

        return `/cases/${childCase.case_id}/${childPath}`;
      }

      return `/${record.__index}s/${record.howler.id}`;
    },
    [parentCase, parentCaseId, parentCaseItems, relatedChildCases]
  );

  useEffect(() => {
    if (query) {
      void handleSearch(query, indexes);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [indexes, offset]);

  return (
    <PageCenter maxWidth="lg" textAlign="left">
      <Stack spacing={1}>
        <FuzzySearchBar onSearch={handleSearch} loading={loading} />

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
              limit={response.rows}
              offset={response.offset}
              onChange={nextOffset => setOffset(nextOffset)}
            />
          </Stack>
        )}
        {error && (
          <Typography color="error" sx={{ mb: 2 }}>
            {error}
          </Typography>
        )}
        {loading ? (
          <Skeleton variant="rounded" height={430} />
        ) : (
          response && (
            <RecordList
              items={response.items}
              getItemKey={record =>
                isCase(record) ? `case:${record.case_id ?? ''}` : `${record.__index}:${record.howler.id}`
              }
              getItemId={record => (isCase(record) ? (record.case_id ?? '') : record.howler.id)}
              isSelectable={record => isHit(record) || isEvent(record)}
              getNavigationTarget={getNavigationTarget}
              getNavigationLabel={record =>
                isCase(record)
                  ? `${t('page.cases.sidebar.item.open')} ${record.title ?? record.case_id}`
                  : `${t(`${record.__index}.open`)} ${record.howler.id}`
              }
              showFilterActions={false}
              selectOnPlainClick={false}
              renderItem={(record, wrapRecord) => {
                if (isHit(record)) {
                  return wrapRecord(<HitCard id={record.howler.id} layout={hitLayout} />);
                }
                if (isEvent(record)) {
                  return wrapRecord(<EventCard id={record.howler.id} event={record} />);
                }
                if (isCase(record)) {
                  return wrapRecord(<CaseCard caseId={record.case_id!} case={record} />);
                }
                return null;
              }}
            />
          )
        )}
      </Stack>
    </PageCenter>
  );
};

export default CaseSearch;
