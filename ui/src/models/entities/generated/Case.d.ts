import type { CaseLog } from './CaseLog';
import type { Enrichment } from './Enrichment';
import type { Item } from './Item';
import type { Rule } from './Rule';
import type { Task } from './Task';

/**
 * NOTE: This is an auto-generated file. Don't edit this manually.
 */
export interface Case {
  case_id?: string;
  classification?: string;
  created?: string;
  end?: string;
  enrichments?: Enrichment[];
  escalation?: string;
  indicators?: string[];
  items?: Item[];
  log?: CaseLog[];
  overview?: string;
  participants?: string[];
  rules?: Rule[];
  start?: string;
  status?: string;
  summary?: string;
  targets?: string[];
  tasks?: Task[];
  threats?: string[];
  title?: string;
  updated?: string;
  visible?: boolean;
  __index: 'case';
}
