import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';
import { describe, expect, it } from 'vitest';
import CaseSidebarNavigation from './CaseSidebarNavigation';

describe('CaseSidebarNavigation', () => {
  it('renders icon-only links and marks the active nested section', () => {
    render(
      <MemoryRouter initialEntries={['/cases/example/search/results']}>
        <CaseSidebarNavigation caseId="example" />
      </MemoryRouter>
    );

    const search = screen.getByRole('link', { name: 'page.cases.search' });
    expect(search).toHaveAttribute('href', '/cases/example/search');
    expect(search).toHaveAttribute('aria-current', 'page');
    expect(screen.getByRole('link', { name: 'page.cases.dashboard' })).toHaveAttribute('href', '/cases/example');
    expect(screen.queryByText('page.cases.search')).not.toBeInTheDocument();
  });

  it('renders a filtered icon-only navigation preview with tooltips and without live links', async () => {
    const user = userEvent.setup();
    render(
      <MemoryRouter>
        <CaseSidebarNavigation sections={['search', 'observables', 'timeline']} />
      </MemoryRouter>
    );
    expect(screen.getByRole('button', { name: 'page.cases.search' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'page.cases.observables' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'page.cases.timeline' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'page.cases.dashboard' })).not.toBeInTheDocument();
    expect(screen.queryByText('page.cases.search')).not.toBeInTheDocument();
    expect(screen.queryByRole('link')).not.toBeInTheDocument();

    await user.hover(screen.getByRole('button', { name: 'page.cases.search' }));
    expect(await screen.findByRole('tooltip', { name: 'page.cases.search' })).toBeInTheDocument();
  });
});
