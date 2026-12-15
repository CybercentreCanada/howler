import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { describe, expect, it } from 'vitest';
import CaseSidebarNavigation from './CaseSidebarNavigation';

describe('CaseSidebarNavigation previews', () => {
  it('keeps the text-only, filtered navigation preview without live links', () => {
    render(
      <MemoryRouter>
        <CaseSidebarNavigation sections={['search', 'observables', 'timeline']} />
      </MemoryRouter>
    );
    expect(screen.getByText('page.cases.search')).toBeInTheDocument();
    expect(screen.getByText('page.cases.observables')).toBeInTheDocument();
    expect(screen.getByText('page.cases.timeline')).toBeInTheDocument();
    expect(screen.queryByText('page.cases.dashboard')).not.toBeInTheDocument();
    expect(screen.queryByRole('link')).not.toBeInTheDocument();
  });
});
