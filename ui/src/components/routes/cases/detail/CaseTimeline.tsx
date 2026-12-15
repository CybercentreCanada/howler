import { FilterList } from '@mui/icons-material';
import { Autocomplete, Box, Chip, Divider, Skeleton, Stack, TextField, Tooltip, Typography } from '@mui/material';
import api from 'api';
import { ApiConfigContext } from 'components/app/providers/ApiConfigProvider';
import { RecordContext } from 'components/app/providers/RecordProvider';
import EventCard from 'components/elements/event/EventCard';
import HitCard from 'components/elements/hit/HitCard';
import { HitLayout } from 'components/elements/hit/HitLayout';
import RecordList from 'components/elements/record/RecordList';
import useMyApi from 'components/hooks/useMyApi';
import dayjs from 'dayjs';
import { capitalize } from 'lodash-es';
import type { Case } from 'models/entities/generated/Case';
import type { Event } from 'models/entities/generated/Event';
import type { Hit } from 'models/entities/generated/Hit';
import {
  memo,
  useContext,
  useEffect,
  useMemo,
  useState,
  type FC,
  type MouseEventHandler,
  type PropsWithChildren
} from 'react';
import { useTranslation } from 'react-i18next';
import { useOutletContext } from 'react-router';
import { useContextSelector } from 'use-context-selector';
import { isHit } from 'utils/typeUtils';
import { getEscalationColor } from 'utils/utils';
import useCase from '../hooks/useCase';
import { buildPathFromID } from '../utils';

interface MitreOption {
  id: string;
  name: string;
  kind: 'tactic' | 'technique';
}

type TimelineListRootProps = PropsWithChildren<{
  id?: string;
  onContextMenu?: MouseEventHandler<HTMLElement>;
}>;

const TimelineListRoot: FC<TimelineListRootProps> = ({ children, ...props }) => (
  <Stack
    component="ol"
    spacing={0}
    sx={{ px: 2, py: 1, listStyle: 'none', m: 0, overflow: 'auto', flex: 1, minHeight: 0 }}
    {...props}
  >
    {children}
  </Stack>
);

// builds the additional filters for the lucene query
export const buildFilters = (mitre: MitreOption[], escalations: string[]): string[] => {
  const filters: string[] = [];

  const tacticIds = mitre.filter(o => o.kind === 'tactic').map(o => o.id);
  const techniqueIds = mitre.filter(o => o.kind === 'technique').map(o => o.id);

  if (tacticIds.length) {
    filters.push(`threat.tactic.id:(${tacticIds.join(' OR ')})`);
  }

  if (techniqueIds.length) {
    filters.push(`threat.technique.id:(${techniqueIds.join(' OR ')})`);
  }

  if (escalations.length) {
    filters.push(`howler.escalation:(${escalations.join(' OR ')})`);
  }

  return filters;
};

const CaseTimeline: FC<{ case?: Case; caseId?: string }> = ({ case: providedCase, caseId }) => {
  const { t } = useTranslation();
  const { dispatchApi } = useMyApi();
  const { config } = useContext(ApiConfigContext);
  const routeCase = useOutletContext<Case>();
  const { case: _case } = useCase({ case: providedCase ?? routeCase, caseId });
  const loadRecords = useContextSelector(RecordContext, ctx => ctx.loadRecords);

  const [mitreOptions, setMitreOptions] = useState<MitreOption[]>([]);
  const [escalationOptions, setEscalationOptions] = useState<string[]>([]);
  const [displayedEntries, setDisplayedEntries] = useState<(Hit | Event)[]>([]);
  const [loading, setLoading] = useState(false);
  const [selectedMitres, setSelectedMitres] = useState<MitreOption[]>([]);
  const [selectedEscalations, setSelectedEscalations] = useState<string[]>(['evidence']);

  const ids = useMemo(
    () =>
      (_case?.items ?? [])
        .filter(item => item.type && ['hit', 'event'].includes(item.type))
        .map(item => item.value)
        .filter((value): value is string => !!value),
    [_case]
  );

  const getItemId = (value: string) => _case!.items?.find(item => item.value === value)?.id;

  useEffect(() => {
    if (ids.length < 1) {
      return;
    }

    void dispatchApi(
      api.v2.search.facet.post(['hit', 'event'], {
        fields: ['threat.tactic.id', 'threat.technique.id', 'howler.escalation'],
        filters: [`howler.id:(${ids.join(' OR ')})`]
      }),
      { throwError: false }
    ).then(result => {
      if (!result) {
        return;
      }

      setEscalationOptions(Object.keys(result['howler.escalation'] ?? {}) as string[]);

      const tactics: MitreOption[] = Object.keys(result['threat.tactic.id'] ?? {}).map(tactic => ({
        id: tactic,
        name: config.lookups?.tactics?.[tactic]?.name ?? tactic,
        kind: 'tactic'
      }));

      const techniques: MitreOption[] = Object.keys(result['threat.technique.id'] ?? {}).map(technique => ({
        id: technique,
        name: config.lookups?.techniques?.[technique]?.name ?? technique,
        kind: 'technique'
      }));

      setMitreOptions([...tactics, ...techniques]);
    });
  }, [config.lookups?.tactics, config.lookups?.techniques, dispatchApi, ids]);

  useEffect(() => {
    if (!ids.length) {
      setDisplayedEntries([]);
      return;
    }

    setLoading(true);

    const filters = buildFilters(selectedMitres, selectedEscalations);

    void dispatchApi(
      api.v2.search.post<Hit | Event>(['hit', 'event'], {
        query: `howler.id:(${ids.join(' OR ')})`,
        sort: 'event.created asc',
        rows: ids.length,
        filters
      }),
      { throwError: false }
    ).then(response => {
      setLoading(false);

      if (!response) {
        return;
      }

      loadRecords(response.items);
      setDisplayedEntries(response.items);
    });
  }, [ids, selectedMitres, selectedEscalations, dispatchApi, loadRecords]);

  if (!_case) {
    return null;
  }

  return (
    <Stack spacing={0} sx={{ height: '100%' }}>
      <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap" sx={{ p: 1, gap: 1 }}>
        <Tooltip title={t('page.cases.timeline.filter.label')}>
          <FilterList fontSize="small" color="action" />
        </Tooltip>

        <Autocomplete
          multiple
          size="small"
          options={mitreOptions}
          value={selectedMitres}
          onChange={(_e, values) => setSelectedMitres(values)}
          getOptionLabel={opt => `${opt.id} - ${opt.name}`}
          isOptionEqualToValue={(opt, val) => opt.id === val.id}
          groupBy={opt => capitalize(opt.kind)}
          renderTags={(value, getTagProps) =>
            value.map((opt, index) => (
              <Chip {...getTagProps({ index })} key={opt.id} size="small" label={opt.id} color="primary" />
            ))
          }
          renderInput={params => (
            <TextField {...params} label={t('page.cases.timeline.filter.mitre')} sx={{ minWidth: 260 }} />
          )}
          noOptionsText={t('page.cases.timeline.filter.mitre.empty')}
        />
        <Autocomplete
          multiple
          size="small"
          options={escalationOptions}
          value={selectedEscalations}
          onChange={(_e, value) => setSelectedEscalations(value)}
          getOptionLabel={opt => t(`howler.escalation.${opt}`, opt)}
          renderTags={(value, getTagProps) =>
            value.map((opt, index) => (
              <Chip {...getTagProps({ index })} key={opt} size="small" label={opt} color={getEscalationColor(opt)} />
            ))
          }
          renderInput={params => (
            <TextField {...params} label={t('page.cases.timeline.filter.escalation')} sx={{ minWidth: 220 }} />
          )}
          noOptionsText={t('page.cases.timeline.filter.escalation.empty')}
        />
      </Stack>
      <Divider />
      {loading ? (
        <Stack spacing={2} sx={{ px: 2, py: 1 }}>
          {[0, 1, 2].map(i => (
            <Stack key={i} direction="row" width="100%" spacing={1}>
              <Skeleton variant="text" width={120} height={24} />

              <Skeleton variant="rounded" height={120} sx={{ flex: 1 }} />
            </Stack>
          ))}
        </Stack>
      ) : displayedEntries.length === 0 ? (
        <Box sx={{ pt: 4, textAlign: 'center' }}>
          <Typography color="textSecondary">{t('page.cases.timeline.empty')}</Typography>
        </Box>
      ) : (
        <RecordList
          items={displayedEntries}
          getItemKey={entry => entry.howler.id}
          getItemId={entry => entry.howler.id}
          isSelectable={() => true}
          showFilterActions={false}
          selectOnPlainClick={false}
          contextMenuComponent={TimelineListRoot}
          getNavigationTarget={entry =>
            `/cases/${_case.case_id}/${buildPathFromID(_case, getItemId(entry.howler.id) ?? entry.howler.id)}`
          }
          getNavigationLabel={entry => `${t(isHit(entry) ? 'hit.open' : 'event.open')} ${entry.howler.id}`}
          renderItem={(entry, wrapRecord) => (
            <Stack component="li" spacing={1} sx={{ pb: 1 }}>
              <Stack direction="row" spacing={2} alignItems="flex-start">
                <Stack spacing={0.5} alignItems="end" onContextMenu={event => event.stopPropagation()}>
                  <Typography variant="caption" color="text.secondary" sx={{ whiteSpace: 'nowrap' }}>
                    {dayjs(entry.event?.created ?? entry.timestamp).format('YYYY-MM-DD HH:mm:ss')}
                  </Typography>
                  {entry.threat?.technique?.id && (
                    <Tooltip
                      title={`${entry.threat.technique.id}: ${config.lookups?.techniques?.[entry.threat.technique.id]?.name ?? t('unknown')}`}
                    >
                      <Typography
                        component={config.lookups?.techniques?.[entry.threat.technique.id]?.url ? 'a' : 'span'}
                        href={config.lookups?.techniques?.[entry.threat.technique.id]?.url}
                        variant="caption"
                        color="text.secondary"
                        sx={{ whiteSpace: 'nowrap' }}
                      >
                        {entry.threat.technique.id}
                      </Typography>
                    </Tooltip>
                  )}

                  {entry.threat?.tactic?.id && (
                    <Tooltip
                      title={`${entry.threat.tactic.id}: ${config.lookups?.tactics?.[entry.threat.tactic.id]?.name ?? t('unknown')}`}
                    >
                      <Typography
                        component={config.lookups?.tactics?.[entry.threat.tactic.id]?.url ? 'a' : 'span'}
                        href={config.lookups?.tactics?.[entry.threat.tactic.id]?.url}
                        variant="caption"
                        color="text.secondary"
                        sx={{ whiteSpace: 'nowrap' }}
                      >
                        {entry.threat.tactic.id}
                      </Typography>
                    </Tooltip>
                  )}
                </Stack>
                <Box sx={{ flex: 1, minWidth: 0, textDecoration: 'none', position: 'relative' }}>
                  {wrapRecord(
                    isHit(entry) ? (
                      <HitCard id={entry.howler.id} hit={entry} layout={HitLayout.DENSE} readOnly />
                    ) : (
                      <EventCard id={entry.howler.id} event={entry} />
                    ),
                    { mb: 0, width: '100%' }
                  )}
                </Box>
              </Stack>
              <Divider flexItem />
            </Stack>
          )}
        />
      )}
    </Stack>
  );
};

export default memo(CaseTimeline);
