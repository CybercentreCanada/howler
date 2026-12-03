import { AutoAwesome, HelpOutline, Stop } from '@mui/icons-material';
import {
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  LinearProgress,
  Popover,
  Stack,
  TextField,
  Typography
} from '@mui/material';
import api from 'api';
import { ApiConfigContext } from 'components/app/providers/ApiConfigProvider';
import TuiIconButton from 'components/elements/addons/buttons/CustomIconButton';
import Markdown from 'components/elements/display/Markdown';
import useMySnackbar from 'components/hooks/useMySnackbar';
import type { FC, KeyboardEvent } from 'react';
import { memo, useCallback, useContext, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

export type AiQueryButtonProps = {
  query: string;
  setQuery: (query: string) => void;
  disabled?: boolean;
  size?: 'small' | 'medium';
};

const AiQueryButton: FC<AiQueryButtonProps> = ({ query, setQuery, disabled = false, size = 'medium' }) => {
  const { t } = useTranslation();
  const { config } = useContext(ApiConfigContext);
  const { showErrorMessage } = useMySnackbar();

  const controller = useRef<AbortController | null>(null);
  const currentQuery = useRef(query);
  const [anchorEl, setAnchorEl] = useState<HTMLElement | null>(null);
  const [prompt, setPrompt] = useState('');
  const [generating, setGenerating] = useState(false);
  const [explanation, setExplanation] = useState<{ query: string; text: string } | null>(null);
  const [showExplanation, setShowExplanation] = useState(false);

  useEffect(() => {
    currentQuery.current = query;
  }, [query]);

  useEffect(() => () => controller.current?.abort(), []);

  const generate = useCallback(async () => {
    if (!prompt.trim() || generating) {
      return;
    }

    const original = query;
    const abort = new AbortController();
    controller.current = abort;
    setAnchorEl(null);
    setGenerating(true);

    try {
      const result = await api.v2.ai.lucene.post({ prompt: prompt.trim(), query: original }, abort.signal);

      // Don't overwrite a query the analyst changed while waiting
      if (result && currentQuery.current === original) {
        setQuery(result.query);
        setExplanation(result.explanation ? { query: result.query, text: result.explanation } : null);
      }
    } catch (error) {
      if (!abort.signal.aborted) {
        showErrorMessage(t('hit.search.ai.error', { reason: (error as Error).message }));
      }
    } finally {
      controller.current = null;
      setGenerating(false);
    }
  }, [generating, prompt, query, setQuery, showErrorMessage, t]);

  const onKeyDown = useCallback(
    (event: KeyboardEvent) => {
      if (event.key === 'Enter' && !event.shiftKey) {
        event.preventDefault();
        void generate();
      }
    },
    [generate]
  );

  if (!config.configuration?.features.ai_lucene) {
    return null;
  }

  return (
    <>
      <TuiIconButton
        id="ai-query-button"
        disabled={disabled && !generating}
        tooltip={generating ? t('hit.search.ai.stop') : t('hit.search.ai.button')}
        onClick={event => (generating ? controller.current?.abort() : setAnchorEl(event.currentTarget))}
        color={generating ? 'error' : 'primary'}
        progress={generating}
        clickableWithProgress
        transparent
        sx={{ ml: 1, alignSelf: 'start', flexShrink: 0 }}
        size={size}
      >
        {generating ? <Stop sx={{ fontSize: '20px' }} /> : <AutoAwesome sx={{ fontSize: '20px' }} />}
      </TuiIconButton>
      {!generating && explanation?.query === query && (
        <TuiIconButton
          id="ai-query-explanation-button"
          tooltip={t('hit.search.ai.explanation')}
          onClick={() => setShowExplanation(true)}
          transparent
          sx={{ ml: 1, alignSelf: 'start', flexShrink: 0 }}
          size={size}
        >
          <HelpOutline sx={{ fontSize: '20px' }} />
        </TuiIconButton>
      )}
      {generating && (
        <LinearProgress
          id="ai-query-progress"
          sx={theme => ({
            position: 'absolute',
            left: 0,
            right: 0,
            bottom: 0,
            borderBottomLeftRadius: theme.shape.borderRadius,
            borderBottomRightRadius: theme.shape.borderRadius
          })}
        />
      )}
      <Popover
        open={!!anchorEl}
        anchorEl={anchorEl}
        onClose={() => setAnchorEl(null)}
        anchorOrigin={{ vertical: 'bottom', horizontal: 'right' }}
        transformOrigin={{ vertical: 'top', horizontal: 'right' }}
      >
        <Stack spacing={1} sx={{ p: 2, width: 420, maxWidth: '90vw' }}>
          <TextField
            id="ai-query-prompt"
            label={t('hit.search.ai.prompt')}
            placeholder={t('hit.search.ai.placeholder')}
            value={prompt}
            onChange={event => setPrompt(event.target.value)}
            onKeyDown={onKeyDown}
            multiline
            minRows={2}
            maxRows={6}
            fullWidth
            size="small"
          />
          <Typography variant="caption" color="text.secondary">
            {t('hit.search.ai.help')}
          </Typography>
          <Button
            id="ai-query-generate"
            variant="contained"
            startIcon={<AutoAwesome />}
            disabled={!prompt.trim()}
            onClick={() => void generate()}
            sx={{ alignSelf: 'end' }}
          >
            {t('hit.search.ai.generate')}
          </Button>
        </Stack>
      </Popover>
      <Dialog open={showExplanation} onClose={() => setShowExplanation(false)} maxWidth="md" fullWidth>
        <DialogTitle>{t('hit.search.ai.explanation.title')}</DialogTitle>
        <DialogContent id="ai-query-explanation">
          <Markdown md={explanation?.text ?? ''} disableLinks untrusted />
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setShowExplanation(false)}>{t('close')}</Button>
        </DialogActions>
      </Dialog>
    </>
  );
};

export default memo(AiQueryButton);
