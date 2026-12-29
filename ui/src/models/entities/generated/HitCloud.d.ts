import type { CloudAccount } from './CloudAccount';
import type { Instance } from './Instance';
import type { Machine } from './Machine';
import type { Project } from './Project';
import type { Service } from './Service';

/**
 * NOTE: This is an auto-generated file. Don't edit this manually.
 */
export interface HitCloud {
  account?: CloudAccount;
  /** @deprecated Instead of using this more general field, use a platform-specific field. For more information, see [Disambiguated Cloud Ontology](https://confluence.devtools.cse-cst.gc.ca/display/DASI2/Disambiguated+Cloud+Ontology) */
  availability_zone?: string;
  instance?: Instance;
  machine?: Machine;
  project?: Project;
  provider?: string;
  region?: string;
  service?: Service;
  /** @deprecated Instead of using this more general field, use a platform-specific field. For more information, see [Disambiguated Cloud Ontology](https://confluence.devtools.cse-cst.gc.ca/display/DASI2/Disambiguated+Cloud+Ontology) */
  tenant_id?: string;
}
