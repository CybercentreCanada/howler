/// <reference types="vitest" />
import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { sanitizeMultilineLucene } from 'utils/stringUtils';
import { describe, expect, it, vi } from 'vitest';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key })
}));

import { OpenInSearchButton } from './QueryBuilderControls';

describe('OpenInSearchButton', () => {
  it.each([
    'howler.analytic:/case[ #]42/ AND howler.status:open',
    'howler.analytic:"A&B+C" # note\nAND howler.status:open'
  ])('opens the search with the query the editor executes: %j', query => {
    render(
      <MemoryRouter>
        <OpenInSearchButton query={query} hasResponse />
      </MemoryRouter>
    );

    const url = new URL(screen.getByRole('link').getAttribute('href')!, window.location.origin);
    expect(url.searchParams.get('query')).toBe(sanitizeMultilineLucene(query));
    expect(url.hash).toBe('');
  });
});
