import type { Lead } from './Lead';
import type { Pivot } from './Pivot';

/**
 * NOTE: This is an auto-generated file. Don't edit this manually.
 */
export interface Dossier {
  admins?: string[];
  dossier_id?: string;
  leads?: Lead[];
  members?: string[];
  owner?: string;
  pivots?: Pivot[];
  query?: string;
  title?: string;
  type?: string;
}
