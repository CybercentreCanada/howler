import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, useNavigate, useRoutes } from 'react-router';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const mockSearch = vi.hoisted(() => vi.fn(() => 'event-search'));
const mockDispatchApi = vi.hoisted(() => vi.fn());

vi.mock('api', () => ({ default: { v2: { search: { post: mockSearch } } } }));
vi.mock('components/hooks/useMyApi', () => ({ default: () => ({ dispatchApi: mockDispatchApi }) }));
vi.mock('components/elements/ObjectDetails', () => ({
  default: ({ obj }: { obj: { message: string } }) => <div>{obj.message}</div>
}));
vi.mock('components/routes/404', () => ({ default: () => <div>Not found</div> }));

import EventRoute from './EventRoute';

const TestRoutes = () =>
  useRoutes([
    { path: '/events/:id', element: <EventRoute /> },
    { path: '*', element: <div>Unmatched route</div> }
  ]);

const NavigateToSecondEvent = () => {
  const navigate = useNavigate();
  return <button onClick={() => void navigate('/events/event-2')}>Next event</button>;
};

describe('event route', () => {
  beforeEach(() => {
    mockSearch.mockClear();
    mockDispatchApi.mockReset();
  });

  it('opens the event identified by the URL using the event viewer', async () => {
    mockDispatchApi.mockResolvedValueOnce({ items: [{ message: 'Event details' }] });

    render(
      <MemoryRouter initialEntries={['/events/event-123']}>
        <TestRoutes />
      </MemoryRouter>
    );

    expect(await screen.findByText('Event details')).toBeInTheDocument();
    expect(mockSearch).toHaveBeenCalledWith('event', { query: 'howler.id:event-123', rows: 1 });
    expect(mockDispatchApi).toHaveBeenCalledWith('event-search', { throwError: false });
  });

  it.each([{ items: [] }, undefined])('shows not found when no event is returned', async result => {
    mockDispatchApi.mockResolvedValueOnce(result);
    render(
      <MemoryRouter initialEntries={['/events/missing']}>
        <TestRoutes />
      </MemoryRouter>
    );

    expect(await screen.findByText('Not found')).toBeInTheDocument();
  });

  it('does not show an earlier response after navigating to another event', async () => {
    let resolveFirst!: (result: { items: { message: string }[] }) => void;
    const first = new Promise<{ items: { message: string }[] }>(resolve => {
      resolveFirst = resolve;
    });
    mockDispatchApi.mockReturnValueOnce(first).mockResolvedValueOnce({ items: [{ message: 'Second event' }] });

    render(
      <MemoryRouter initialEntries={['/events/event-1']}>
        <NavigateToSecondEvent />
        <TestRoutes />
      </MemoryRouter>
    );
    await userEvent.click(screen.getByRole('button', { name: 'Next event' }));
    expect(await screen.findByText('Second event')).toBeInTheDocument();

    await act(async () => resolveFirst({ items: [{ message: 'First event' }] }));
    expect(screen.getByText('Second event')).toBeInTheDocument();
    expect(screen.queryByText('First event')).not.toBeInTheDocument();
  });
});
