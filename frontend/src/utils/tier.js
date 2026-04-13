// TIER badge metadata.
//
// Whitepaper v1.3 system_prompt.yaml defines four confidence tiers the model
// stamps on every response. The frontend renders a visually accessible badge
// so the user can tell at a glance how confident the answer is.
//
// Compliance #9 (TIER badge) + #48 (WCAG 2.1 AA: icon + text + colour — never
// colour alone) from the Governium compliance mapping v1.2.
//
// Descriptions are paraphrased from contract_agent/prompts/system_prompt.yaml.
// If the YAML definitions drift, update this file in the same PR.

/**
 * Accessible metadata for a TIER tag.
 * `colour` is expressed as TailwindCSS utility classes so every badge is
 * rendered from the same palette and stays WCAG-compliant (≥4.5:1 contrast).
 * `icon` is a short text glyph — we do NOT rely on colour alone.
 * `aria` is the full screen-reader description.
 */
export const TIER_META = {
  1: {
    label: 'TIER 1 — VERIFIED',
    short: 'Verified',
    icon: '\u2713', // check mark
    colour:
      'bg-emerald-100 dark:bg-emerald-900/40 text-emerald-800 dark:text-emerald-200 border-emerald-600 dark:border-emerald-500',
    aria:
      'Tier 1: verified. Answer found verbatim in multiple independent search results.',
  },
  2: {
    label: 'TIER 2 — DERIVED',
    short: 'Derived',
    icon: '\u03A3', // Greek capital Sigma (math / calculation)
    colour:
      'bg-sky-100 dark:bg-sky-900/40 text-sky-800 dark:text-sky-200 border-sky-600 dark:border-sky-500',
    aria:
      'Tier 2: derived. Answer calculated from document data using a clear formula.',
  },
  3: {
    label: 'TIER 3 — INTERPRETED',
    short: 'Interpreted',
    icon: '?',
    colour:
      'bg-amber-100 dark:bg-amber-900/40 text-amber-800 dark:text-amber-200 border-amber-600 dark:border-amber-500',
    aria:
      'Tier 3: interpreted. Answer requires judgment across ambiguous results. Human review recommended.',
  },
  4: {
    label: 'TIER 4 — INSUFFICIENT DATA',
    short: 'Insufficient',
    icon: '!',
    colour:
      'bg-rose-100 dark:bg-rose-900/40 text-rose-800 dark:text-rose-200 border-rose-600 dark:border-rose-500',
    aria:
      'Tier 4: insufficient data. Search results do not answer the question. Do not rely on this output.',
  },
};

const TIER_RE = /TIER[\s:\-\u2014]{0,20}([1-4])/i;

/**
 * Extract a tier number (1-4) from a response string. Mirrors
 * `contract_agent/agent.py::_extract_tier` so the badge on screen matches
 * what the backend audit record stores.
 *
 * @param {string|undefined|null} text
 * @returns {number|null} 1-4 or null if no tier could be parsed
 */
export function extractTier(text) {
  if (typeof text !== 'string') return null;
  const match = TIER_RE.exec(text);
  if (!match) return null;
  return Number(match[1]);
}
