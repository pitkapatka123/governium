// TierBadge.jsx — whitepaper compliance #9 + #48
//
// Renders a coloured, icon-ed, labelled badge for a response tier (1-4).
// WCAG 2.1 AA: the tier is communicated via three redundant channels —
// colour, icon glyph, and visible text label — plus a full aria-label for
// screen readers. Colour contrast uses Tailwind shades that all exceed
// 4.5:1 against the surrounding card background.
//
// Usage:
//   <TierBadge tier={1} />        // numeric
//   <TierBadge tier="TIER 3" />   // string form also accepted
//
// If the tier is not in {1, 2, 3, 4}, the badge renders null.
import { TIER_META, extractTier } from '../utils/tier';

export default function TierBadge({ tier, className = '' }) {
  // Accept either a numeric tier or the raw response string.
  let num = null;
  if (typeof tier === 'number') {
    num = tier;
  } else if (typeof tier === 'string') {
    num = extractTier(tier);
    if (num === null) {
      // e.g. the backend stamped "BLOCKED" — map to tier 4.
      if (/^blocked$/i.test(tier.trim())) num = 4;
    }
  }

  if (num === null || !TIER_META[num]) return null;
  const meta = TIER_META[num];

  return (
    <span
      role="status"
      aria-label={meta.aria}
      className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-md border text-[11px] font-semibold uppercase tracking-wide ${meta.colour} ${className}`}
    >
      <span aria-hidden="true" className="font-mono">
        {meta.icon}
      </span>
      <span>{meta.label}</span>
    </span>
  );
}
