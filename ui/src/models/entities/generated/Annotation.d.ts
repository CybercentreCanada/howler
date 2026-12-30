import type { Descriptor } from './Descriptor';
import type { Efficacy } from './Efficacy';
import type { Entity } from './Entity';
import type { Link } from './Link';
import type { Log } from './Log';
import type { Opinion } from './Opinion';
import type { Presentation } from './Presentation';
import type { Snapshot } from './Snapshot';
import type { Source } from './Source';
import type { Target } from './Target';
import type { Verdict } from './Verdict';

/**
 * NOTE: This is an auto-generated file. Don't edit this manually.
 */
export interface Annotation {
  annotation_id?: string;
  classification?: string;
  context?: string;
  created?: string;
  descriptor?: Descriptor;
  efficacy?: Efficacy;
  entity?: Entity;
  link?: Link;
  log?: Log[];
  modified_by?: string;
  opinion?: Opinion;
  owner?: string;
  presentation?: Presentation;
  rationale?: string;
  snapshot?: Snapshot;
  source?: Source;
  stale?: boolean;
  stale_checked?: string;
  target?: Target;
  timestamp: string;
  value?: string;
  verdicts?: Verdict[];
}
