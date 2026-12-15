import { Skeleton } from '@mui/material';
import api from 'api';
import useMyApi from 'components/hooks/useMyApi';
import NotFoundPage from 'components/routes/404';
import type { Event } from 'models/entities/generated/Event';
import { useEffect, useState } from 'react';
import { useParams, type RouteObject, type UIMatch } from 'react-router';
import EventViewer from './EventViewer';

const EventLoader = ({ id }: { id: string }) => {
  const { dispatchApi } = useMyApi();
  const [event, setEvent] = useState<Event | null>();

  useEffect(() => {
    let active = true;
    void dispatchApi(api.v2.search.post<Event>('event', { query: `howler.id:${id}`, rows: 1 }), {
      throwError: false
    })
      .then(result => {
        if (active) {
          setEvent(result?.items[0] ?? null);
        }
      })
      .catch(() => {
        if (active) {
          setEvent(null);
        }
      });
    return () => {
      active = false;
    };
  }, [dispatchApi, id]);

  if (event === undefined) {
    return <Skeleton height={120} />;
  }
  return event ? <EventViewer event={event} /> : <NotFoundPage />;
};

const EventRoute = () => {
  const { id } = useParams();
  return id ? <EventLoader key={id} id={id} /> : <NotFoundPage />;
};

export const eventRoute: RouteObject = {
  path: 'events/:id',
  element: <EventRoute />,
  handle: {
    breadcrumb: (match: UIMatch) => [{ route: match.pathname, path: match.pathname, i18nKey: 'event.open' }]
  }
};
