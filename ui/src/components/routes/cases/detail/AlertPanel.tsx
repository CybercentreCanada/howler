import { Divider, Pagination, Skeleton, Stack, Typography } from '@mui/material';
import HitCard from 'components/elements/hit/HitCard';
import { HitLayout } from 'components/elements/hit/HitLayout';
import RecordList from 'components/elements/record/RecordList';
import { chunk, uniq } from 'lodash-es';
import type { Case } from 'models/entities/generated/Case';
import type { Item } from 'models/entities/generated/Item';
import { useMemo, useState, type FC } from 'react';
import { useTranslation } from 'react-i18next';
import { buildPathFromID } from '../utils';

const AlertPanel: FC<{ case: Case }> = ({ case: _case }) => {
  const { t } = useTranslation();

  const [alertPage, setAlertPage] = useState(1);

  const alertPages = useMemo(
    () => chunk(uniq((_case?.items ?? []).filter(item => item.type === 'hit')), 5),
    [_case?.items]
  );
  const currentPage = Math.min(alertPage, Math.max(alertPages.length, 1));
  const pageItems = alertPages[currentPage - 1] ?? [];

  if (!_case) {
    return <Skeleton height={240} />;
  }

  return (
    <Stack spacing={1}>
      <Stack direction="row">
        <Typography flex={1} variant="h4">
          {t('page.cases.dashboard.alerts')}
        </Typography>

        <Pagination count={alertPages.length} page={currentPage} onChange={(_, page) => setAlertPage(page)} />
      </Stack>
      <Divider />
      <RecordList
        items={pageItems}
        getItemKey={item => item.id ?? item.value ?? ''}
        getItemId={item => item.value ?? ''}
        isSelectable={item => item.type === 'hit' && !!item.value}
        showFilterActions={false}
        selectOnPlainClick={false}
        getNavigationTarget={item => {
          if (!item.id) {
            return undefined;
          }

          return `/cases/${_case.case_id}/${buildPathFromID(_case, item.id)}`;
        }}
        getNavigationLabel={item => `${t('hit.open')} ${item.value ?? ''}`}
        renderItem={(item: Item, wrapRecord) =>
          item.type === 'hit' ? wrapRecord(<HitCard layout={HitLayout.DENSE} id={item.value!} lazy />) : null
        }
      />
    </Stack>
  );
};

export default AlertPanel;
