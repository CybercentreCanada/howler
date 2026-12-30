import type { Aim } from './Aim';
import type { HowlerComment } from './HowlerComment';
import type { HowlerDossier } from './HowlerDossier';
import type { HowlerLink } from './HowlerLink';
import type { Incident } from './Incident';
import type { Labels } from './Labels';
import type { Log } from './Log';
import type { Outline } from './Outline';
import type { Votes } from './Votes';

/**
 * NOTE: This is an auto-generated file. Don't edit this manually.
 */
export interface HitHowler {
  aim?: Aim;
  analytic: string;
  assessment?: string;
  assignment: string;
  comment?: HowlerComment[];
  confidence?: number;
  data?: string[];
  detection?: string;
  dossier?: HowlerDossier[];
  escalation?: string;
  expiry?: string;
  hash: string;
  id: string;
  incidents?: Incident[];
  labels?: Labels;
  links?: HowlerLink[];
  log?: Log[];
  mitigated?: string;
  monitored?: string;
  outline?: Outline;
  rationale?: string;
  related?: string[];
  reliability?: number;
  reported?: string;
  /** @deprecated Use howler.aim.score instead. */
  score?: number;
  scrutiny?: string;
  severity?: number;
  status?: string;
  triaged?: string;
  volume?: number;
  votes?: Votes;
}
