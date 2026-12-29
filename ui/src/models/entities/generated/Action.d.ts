import type { Operation } from './Operation';

/**
 * NOTE: This is an auto-generated file. Don't edit this manually.
 */
export interface Action {
  action_id?: string;
  admins?: string[];
  members?: string[];
  name?: string;
  operations?: Operation[];
  owner?: string;
  query?: string;
  triggers?: string[];
}
