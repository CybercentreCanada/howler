import type { ClassificationDefinition } from 'utils/classificationParser';

/**
 * NOTE: This is an auto-generated file. Don't edit this manually.
 */
export interface APIIndex {
  default: boolean;
  indexed: boolean;
  list: boolean;
  stored: boolean;
  deprecated: boolean;
  type: string;
  description: string;
  regex: string;
  values: string[];
  deprecated_description: string;
}

/**
 * NOTE: This is an auto-generated file. Don't edit this manually.
 */
export interface APIIndexes {
  action: { [index: string]: APIIndex };
  analytic: { [index: string]: APIIndex };
  annotation: { [index: string]: APIIndex };
  case: { [index: string]: APIIndex };
  dossier: { [index: string]: APIIndex };
  event: { [index: string]: APIIndex };
  hit: { [index: string]: APIIndex };
  overview: { [index: string]: APIIndex };
  template: { [index: string]: APIIndex };
  user: { [index: string]: APIIndex };
  view: { [index: string]: APIIndex };
}

/**
 * NOTE: This is an auto-generated file. Don't edit this manually.
 */
export interface APILookups {
  'case.escalation': ['normal', 'focus', 'crisis'];
  'howler.assessment': [
    'ambiguous',
    'security',
    'development',
    'false-positive',
    'legitimate',
    'trivial',
    'recon',
    'attempt',
    'compromise',
    'mitigated'
  ];
  'howler.escalation': ['miss', 'hit', 'alert', 'evidence'];
  'howler.scrutiny': ['unseen', 'surveyed', 'scanned', 'inspected', 'investigated'];
  'howler.status': ['open', 'in-progress', 'on-hold', 'resolved'];
  icons: string[];
  roles: ['actionrunner_advanced', 'actionrunner_basic', 'admin', 'automation_advanced', 'automation_basic', 'user'];
  tactics: { [index: string]: { key: string; name: string; url: string } };
  techniques: { [index: string]: { key: string; name: string; url: string } };
  transitions: { [index: string]: string[] };
}

export interface APIConfiguration {
  auth: {
    allow_apikeys: boolean;
    allow_extended_apikeys: boolean;
    internal: {
      enabled: boolean;
    };
    max_apikey_duration_amount?: number;
    max_apikey_duration_unit?: 'seconds' | 'minutes' | 'hours' | 'days' | 'weeks' | 'months' | 'years';
    oauth_providers: string[];
  };
  clue: {
    status_checks: string[];
  };
  features: { [feature: string]: boolean };
  mapping: { [index: string]: string };
  system: {
    branch: string;
    commit: string;
    retention: {
      enabled: boolean;
      limit_amount: number;
      limit_unit: string;
    };
    type: string;
    version: string;
  };
  ui: {
    apps: { alt: string; name: string; img_d: string; img_l: string; route: string; classification: string }[];
  };
}

export interface APIC12Ndef extends ClassificationDefinition {}

export interface ApiType {
  indexes: APIIndexes;
  lookups: APILookups;
  configuration: APIConfiguration;
  c12nDef: APIC12Ndef;
}
