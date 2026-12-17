import { CalendarMonth, Dashboard, Dataset, Rule, Search } from '@mui/icons-material';
import { IconButton, Stack, Tooltip } from '@mui/material';
import type { FC } from 'react';
import { useTranslation } from 'react-i18next';
import { Link, useLocation } from 'react-router';

const NAV_ITEMS = [
  { id: 'dashboard', Icon: Dashboard, label: 'page.cases.dashboard', path: '', fontSize: 'small' },
  { id: 'search', Icon: Search, label: 'page.cases.search', path: 'search', fontSize: 'small' },
  { id: 'observables', Icon: Dataset, label: 'page.cases.observables', path: 'observables', fontSize: 'small' },
  { id: 'timeline', Icon: CalendarMonth, label: 'page.cases.timeline', path: 'timeline', fontSize: 'small' },
  { id: 'rules', Icon: Rule, label: 'page.cases.rules', path: 'rules', fontSize: 'medium' }
] as const;

export type CaseNavigationSection = (typeof NAV_ITEMS)[number]['id'];

interface CaseSidebarNavigationProps {
  caseId?: string;
  sections?: CaseNavigationSection[];
}

const CaseSidebarNavigation: FC<CaseSidebarNavigationProps> = ({
  caseId,
  sections = NAV_ITEMS.map(item => item.id)
}) => {
  const { t } = useTranslation();
  const location = useLocation();
  return (
    <Stack>
      {NAV_ITEMS.filter(item => sections.includes(item.id)).map(({ id, Icon, label, path, fontSize }) => {
        const basePath = `/cases/${caseId + (path ? `/${path}` : '')}`;
        const active =
          !!caseId && (location.pathname === basePath || (!!path && location.pathname.startsWith(`${basePath}/`)));
        return (
          <Tooltip key={id} title={t(label)} placement="right">
            <IconButton
              component={caseId ? Link : 'button'}
              to={caseId ? basePath : undefined}
              aria-label={t(label)}
              aria-current={active ? 'page' : undefined}
              sx={{
                borderRadius: 0,
                borderLeft: active ? '3px solid' : '3px solid transparent',
                borderColor: active ? 'primary.main' : 'transparent'
              }}
            >
              <Icon fontSize={fontSize} />
            </IconButton>
          </Tooltip>
        );
      })}
    </Stack>
  );
};

export default CaseSidebarNavigation;
