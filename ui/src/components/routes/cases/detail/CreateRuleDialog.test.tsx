import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

const mockDispatchApi = vi.hoisted(() => vi.fn());

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: 'en' } })
}));

vi.mock('components/hooks/useMyApi', () => ({
  default: () => ({ dispatchApi: mockDispatchApi })
}));

vi.mock('api', () => ({
  default: {
    search: {
      hit: {
        post: vi.fn()
      }
    }
  }
}));

vi.mock('components/routes/advanced/QueryEditor', () => ({
  default: ({ query, setQuery, id }: { query: string; setQuery: (q: string) => void; id?: string }) => (
    <textarea id={id ?? 'query-editor'} value={query} onChange={e => setQuery(e.target.value)} />
  )
}));

vi.mock('components/elements/display/QueryResultText', () => ({
  default: ({ count, query }: { count: number; query: string }) => (
    <div id="query-result-text">
      {count} results for {query}
    </div>
  )
}));

vi.mock('@monaco-editor/react', () => ({
  useMonaco: () => null
}));

vi.mock('@mui/x-date-pickers', () => ({
  LocalizationProvider: ({ children }: any) => <>{children}</>
}));

vi.mock('@mui/x-date-pickers/AdapterDayjs', () => ({
  AdapterDayjs: class {}
}));

vi.mock('components/elements/display/ChipPopper', () => ({
  default: ({ children }: { children: any }) => <>{children}</>
}));

import api from 'api';
import CreateRuleDialog from './CreateRuleDialog';

describe('CreateRuleDialog', () => {
  const defaultProps = {
    open: true,
    onClose: vi.fn(),
    onSubmit: vi.fn().mockResolvedValue(undefined)
  };

  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('renders nothing when closed', () => {
    render(<CreateRuleDialog {...defaultProps} open={false} />);

    expect(screen.queryByTestId('create-rule-dialog')).not.toBeInTheDocument();
  });

  it('renders dialog fields when open', () => {
    render(<CreateRuleDialog {...defaultProps} />);

    expect(screen.getByTestId('create-rule-dialog')).toBeInTheDocument();
    expect(screen.getByTestId('rule-query-editor')).toBeInTheDocument();
    expect(screen.getByTestId('rule-destination-input')).toBeInTheDocument();
    expect(screen.getByTestId('rule-timeframe-input')).toBeInTheDocument();
    expect(screen.getByTestId('rule-no-expiry-checkbox')).toBeInTheDocument();
    expect(screen.getByTestId('rule-expire-after-resolved')).toBeInTheDocument();
    expect(screen.getByRole('combobox')).toBeInTheDocument();
  });

  it('disables submit when query is empty', () => {
    render(<CreateRuleDialog {...defaultProps} />);

    expect(screen.getByTestId('rule-submit-button')).toBeDisabled();
  });

  it('disables submit when destination is empty', async () => {
    const user = userEvent.setup();

    render(<CreateRuleDialog {...defaultProps} />);

    await user.type(screen.getByTestId('rule-query-editor'), 'event.kind:alert');

    expect(screen.getByTestId('rule-submit-button')).toBeDisabled();
  });

  it('enables submit when query, destination are filled and search has been run', async () => {
    const user = userEvent.setup();
    mockDispatchApi.mockResolvedValueOnce({ items: [], total: 5, offset: 0, rows: 0 });
    (api.search.hit.post as ReturnType<typeof vi.fn>).mockReturnValue('search-request');

    render(<CreateRuleDialog {...defaultProps} />);

    await user.type(screen.getByTestId('rule-query-editor'), 'event.kind:alert');

    await user.click(screen.getByTestId('rule-search-button'));

    await user.type(screen.getByTestId('rule-destination-input'), 'alerts/incoming');

    await waitFor(() => {
      expect(screen.getByTestId('rule-submit-button')).not.toBeDisabled();
    });
  });

  it('calls onSubmit with rule data when submitted', async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    mockDispatchApi.mockResolvedValueOnce({ items: [], total: 1, offset: 0, rows: 0 });
    (api.search.hit.post as ReturnType<typeof vi.fn>).mockReturnValue('search-request');

    render(<CreateRuleDialog {...defaultProps} onSubmit={onSubmit} />);

    await user.type(screen.getByTestId('rule-query-editor'), 'event.kind:alert');

    await user.click(screen.getByTestId('rule-search-button'));

    await user.type(screen.getByTestId('rule-destination-input'), 'alerts/incoming');

    await user.click(screen.getByTestId('rule-submit-button'));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({
          query: 'event.kind:alert',
          destination: 'alerts/incoming',
          indexes: ['hit']
        })
      );
    });
  });

  it('calls onClose when cancel is clicked', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();

    render(<CreateRuleDialog {...defaultProps} onClose={onClose} />);

    await user.click(screen.getByText('cancel'));

    expect(onClose).toHaveBeenCalled();
  });

  it('shows search results after triggering search', async () => {
    const user = userEvent.setup();
    mockDispatchApi.mockResolvedValueOnce({ items: [], total: 42, offset: 0, rows: 0 });
    (api.search.hit.post as ReturnType<typeof vi.fn>).mockReturnValue('search-request');

    render(<CreateRuleDialog {...defaultProps} />);

    await user.type(screen.getByTestId('rule-query-editor'), 'event.kind:alert');

    await user.click(screen.getByTestId('rule-search-button'));

    await waitFor(() => {
      expect(screen.getByTestId('query-result-text')).toBeInTheDocument();
      expect(screen.getByText(/42 results/)).toBeInTheDocument();
    });
  });

  it('shows prompt text before search is triggered', () => {
    render(<CreateRuleDialog {...defaultProps} />);

    expect(screen.getByText('hit.search.prompt')).toBeInTheDocument();
    expect(screen.queryByTestId('query-result-text')).not.toBeInTheDocument();
  });

  it('includes timeframe as number when expiry is enabled', async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    mockDispatchApi.mockResolvedValueOnce({ items: [], total: 1, offset: 0, rows: 0 });
    (api.search.hit.post as ReturnType<typeof vi.fn>).mockReturnValue('search-request');

    render(<CreateRuleDialog {...defaultProps} onSubmit={onSubmit} />);

    await user.type(screen.getByTestId('rule-query-editor'), 'event.kind:alert');

    await user.click(screen.getByTestId('rule-search-button'));

    await user.type(screen.getByTestId('rule-destination-input'), 'alerts/incoming');

    await user.click(screen.getByTestId('rule-submit-button'));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({
          timeframe: 14
        })
      );
    });
  });

  it('sets timeframe to undefined when no expiry is checked', async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    mockDispatchApi.mockResolvedValueOnce({ items: [], total: 1, offset: 0, rows: 0 });
    (api.search.hit.post as ReturnType<typeof vi.fn>).mockReturnValue('search-request');

    render(<CreateRuleDialog {...defaultProps} onSubmit={onSubmit} />);

    await user.click(screen.getByTestId('rule-no-expiry-checkbox'));

    await user.type(screen.getByTestId('rule-query-editor'), 'event.kind:alert');

    await user.click(screen.getByTestId('rule-search-button'));

    await user.type(screen.getByTestId('rule-destination-input'), 'alerts/incoming');

    await user.click(screen.getByTestId('rule-submit-button'));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({
          query: 'event.kind:alert',
          destination: 'alerts/incoming',
          timeframe: undefined
        })
      );
    });
  });

  it('includes expire_after_resolved when checkbox is checked', async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    mockDispatchApi.mockResolvedValueOnce({ items: [], total: 1, offset: 0, rows: 0 });
    (api.search.hit.post as ReturnType<typeof vi.fn>).mockReturnValue('search-request');

    render(<CreateRuleDialog {...defaultProps} onSubmit={onSubmit} />);

    await user.click(screen.getByTestId('rule-expire-after-resolved'));

    await user.type(screen.getByTestId('rule-query-editor'), 'event.kind:alert');

    await user.click(screen.getByTestId('rule-search-button'));

    await user.type(screen.getByTestId('rule-destination-input'), 'alerts/incoming');

    await user.click(screen.getByTestId('rule-submit-button'));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({
          timeframe: 14,
          expire_after_resolved: true
        })
      );
    });
  });

  it('defaults to hit index checked', () => {
    render(<CreateRuleDialog {...defaultProps} />);

    // With 'hit' selected by default, its chip appears in the Autocomplete input area
    expect(screen.getAllByText('hit.search.index.hit').length).toBeGreaterThan(0);
    // 'event' is not selected, so its chip should not appear
    expect(screen.queryByText('hit.search.index.event')).not.toBeInTheDocument();
  });

  it('includes both indexes when both are selected', async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    mockDispatchApi.mockResolvedValueOnce({ items: [], total: 1, offset: 0, rows: 0 });
    (api.search.hit.post as ReturnType<typeof vi.fn>).mockReturnValue('search-request');

    render(<CreateRuleDialog {...defaultProps} onSubmit={onSubmit} />);

    // Open the index Autocomplete and select 'event'
    await user.click(screen.getByRole('combobox'));

    await user.click(screen.getByRole('option', { name: 'hit.search.index.event' }));

    await user.type(screen.getByTestId('rule-query-editor'), 'event.kind:alert');

    await user.click(screen.getByTestId('rule-search-button'));

    await user.type(screen.getByTestId('rule-destination-input'), 'alerts/incoming');

    await user.click(screen.getByTestId('rule-submit-button'));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({
          indexes: expect.arrayContaining(['hit', 'event'])
        })
      );
    });
  });

  it('prevents deselecting the last index', async () => {
    const user = userEvent.setup();

    render(<CreateRuleDialog {...defaultProps} />);

    // 'hit' is selected by default; open the dropdown and try to deselect it
    await user.click(screen.getByRole('combobox'));

    await user.click(screen.getByRole('option', { name: 'hit.search.index.hit' }));

    // 'hit' should still be selected because deselecting the last index is prevented
    expect(screen.getAllByText('hit.search.index.hit').length).toBeGreaterThan(0);
  });

  it('defaults triggers to create, requires one, and submits selected triggers', async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn().mockResolvedValue(undefined);
    mockDispatchApi.mockResolvedValueOnce({ items: [], total: 1, offset: 0, rows: 0 });
    (api.search.hit.post as ReturnType<typeof vi.fn>).mockReturnValue('search-request');

    render(<CreateRuleDialog {...defaultProps} onSubmit={onSubmit} />);

    expect(screen.getByTestId('rule-trigger-create')).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByTestId('rule-trigger-promote')).toHaveAttribute('aria-pressed', 'false');

    await user.type(screen.getByTestId('rule-query-editor'), 'howler.assessment:*');
    await user.click(screen.getByTestId('rule-search-button'));
    await user.type(screen.getByTestId('rule-destination-input'), 'actioned/alerts');
    await user.click(screen.getByTestId('rule-trigger-create'));
    expect(screen.getByTestId('rule-submit-button')).toBeDisabled();

    await user.click(screen.getByTestId('rule-trigger-promote'));
    await user.click(screen.getByTestId('rule-trigger-demote'));
    expect(screen.getByTestId('rule-trigger-promote')).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByTestId('rule-trigger-create')).toHaveAttribute('aria-pressed', 'false');
    await user.click(screen.getByTestId('rule-submit-button'));

    await waitFor(() => {
      expect(onSubmit).toHaveBeenCalledWith(
        expect.objectContaining({
          query: 'howler.assessment:*',
          destination: 'actioned/alerts',
          triggers: ['promote', 'demote']
        })
      );
    });
  });
});
