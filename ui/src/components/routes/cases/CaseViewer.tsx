import { useAppUser } from '@tui/core';
import { SocketContext } from 'components/app/providers/SocketProvider';
import type { HowlerUser } from 'models/entities/HowlerUser';
import { memo, useContext, useEffect, type FC } from 'react';
import { useParams } from 'react-router';
import NotFoundPage from '../404';
import ErrorBoundary from '../ErrorBoundary';
import CasePaneLayout from './CasePaneLayout';
import useCase from './hooks/useCase';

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
