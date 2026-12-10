/// <reference types="vitest" />
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { ApiConfigContext } from 'components/app/providers/ApiConfigProvider';
import type { FC } from 'react';
import { useState } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const mockLucenePost = vi.hoisted(() => vi.fn());
const mockShowErrorMessage = vi.hoisted(() => vi.fn());

vi.mock('api', () => ({
  default: { v2: { ai: { lucene: { post: mockLucenePost } } } }
}));

vi.mock('components/hooks/useMySnackbar', () => ({
  default: () => ({ showErrorMessage: mockShowErrorMessage })
}));

vi.mock('components/elements/display/Markdown', () => ({
  default: ({ md }: any) => <div id="explanation-markdown">{md}</div>
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, options?: { reason?: string }) => (options ? `${key}: ${options.reason}` : key)
  })
}));

import AiQueryButton from './AiQueryButton';

const Harness: FC<{ enabled?: boolean }> = ({ enabled = true }) => {
  const [query, setQuery] = useState('howler.status:open');

  return (
    <ApiConfigContext.Provider
      value={{
        config: { configuration: { features: { ai_lucene: enabled } } as any },
        setConfig: vi.fn(),
        loaded: true
      }}
    >
      <div id="current-query">{query}</div>
      <button id="edit-query" onClick={() => setQuery('edited:query')}>
        edit
      </button>
      <AiQueryButton query={query} setQuery={setQuery} />
    </ApiConfigContext.Provider>
  );
};

const submitPrompt = (prompt: string) => {
  fireEvent.click(screen.getByTestId('ai-query-button'));
  fireEvent.change(screen.getByRole('textbox'), { target: { value: prompt } });
  fireEvent.keyDown(screen.getByRole('textbox'), { key: 'Enter' });
};

describe('AiQueryButton', () => {
  beforeEach(() => {
    mockLucenePost.mockReset();
    mockShowErrorMessage.mockReset();
  });

  it('is hidden when AI query generation is disabled', () => {
    render(<Harness enabled={false} />);

    expect(screen.queryByTestId('ai-query-button')).not.toBeInTheDocument();
  });

  it('applies the generated query and shows its explanation', async () => {
    mockLucenePost.mockResolvedValue({ query: 'howler.escalation:alert', explanation: 'Alerts use escalation.' });

    render(<Harness />);
    submitPrompt(' escalated alerts ');

    expect(screen.getByTestId('ai-query-progress')).toBeInTheDocument();
    expect(screen.getByTestId('ai-query-button')).toHaveAccessibleName('hit.search.ai.stop');
    await waitFor(() => expect(screen.getByTestId('current-query')).toHaveTextContent('howler.escalation:alert'));
    expect(mockLucenePost).toHaveBeenCalledWith(
      { prompt: 'escalated alerts', query: 'howler.status:open' },
      expect.any(AbortSignal)
    );
    expect(screen.queryByTestId('ai-query-progress')).not.toBeInTheDocument();

    expect(screen.getByTestId('ai-query-button')).toHaveAccessibleName('hit.search.ai.button');
    expect(screen.getByTestId('ai-query-explanation-button')).toHaveAccessibleName('hit.search.ai.explanation');
    fireEvent.click(screen.getByTestId('ai-query-explanation-button'));
    expect(await screen.findByTestId('explanation-markdown')).toHaveTextContent('Alerts use escalation.');

    fireEvent.click(screen.getByTestId('edit-query'));
    expect(screen.queryByTestId('ai-query-explanation-button')).not.toBeInTheDocument();
  });

  it('keeps a query the analyst edited while waiting', async () => {
    let finish: (result: unknown) => void = () => undefined;
    mockLucenePost.mockReturnValue(new Promise(resolve => (finish = resolve)));

    render(<Harness />);
    submitPrompt('anything');
    fireEvent.click(screen.getByTestId('edit-query'));
    finish({ query: 'howler.escalation:alert', explanation: '' });

    await waitFor(() => expect(screen.queryByTestId('ai-query-progress')).not.toBeInTheDocument());
    expect(screen.getByTestId('current-query')).toHaveTextContent('edited:query');
  });

  it('reports errors and stays silent when stopped', async () => {
    mockLucenePost.mockRejectedValueOnce(new Error('Try rephrasing your request.'));

    render(<Harness />);
    submitPrompt('anything');

    await waitFor(() =>
      expect(mockShowErrorMessage).toHaveBeenCalledWith('hit.search.ai.error: Try rephrasing your request.')
    );

    mockLucenePost.mockImplementationOnce(
      (_request, signal: AbortSignal) =>
        new Promise((_resolve, reject) => signal.addEventListener('abort', () => reject(new Error('canceled'))))
    );
    submitPrompt('anything');
    fireEvent.click(screen.getByTestId('ai-query-button'));

    await waitFor(() => expect(screen.queryByTestId('ai-query-progress')).not.toBeInTheDocument());
    expect(mockShowErrorMessage).toHaveBeenCalledTimes(1);
  });
});
