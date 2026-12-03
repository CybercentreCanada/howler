import { hpost, joinAllUri } from 'api';
import { uri as parentUri } from 'api/v2/ai';

export type AiLuceneRequest = {
  prompt: string;
  query?: string;
};

export type AiLuceneResponse = {
  query: string;
  explanation: string;
};

export const uri = () => {
  return joinAllUri(parentUri(), 'lucene');
};

export const post = (request: AiLuceneRequest, signal?: AbortSignal) => {
  return hpost<AiLuceneResponse>(uri(), request, {}, undefined, signal);
};
