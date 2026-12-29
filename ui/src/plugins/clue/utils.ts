import { useClueEnrichSelector } from '@cccsaurora/clue-ui';
import { ApiConfigContext } from 'components/app/providers/ApiConfigProvider';
import type { Event } from 'models/entities/generated/Event';
import type { Hit } from 'models/entities/generated/Hit';
import { useContext } from 'react';

export const useType = (hit?: Hit | Event, field?: string, value?: string) => {
  const guessType = useClueEnrichSelector(ctx => ctx.guessType);

  const { config } = useContext(ApiConfigContext);

  const clue = hit && 'clue' in hit ? (hit.clue as { types?: { field: string; type: string }[] }) : undefined;
  const typeFromHit = clue?.types?.find(mapping => mapping.field === field)?.type;
  if (typeFromHit) {
    return typeFromHit;
  }

  const typeFromConfig = config.configuration?.mapping?.[field!];
  if (typeFromConfig) {
    return typeFromConfig;
  }

  if (value) {
    return guessType(value.toString());
  }

  return null;
};
