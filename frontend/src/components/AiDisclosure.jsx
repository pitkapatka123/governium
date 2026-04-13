// AiDisclosure.jsx — EU AI Act Art.50 transparency banner.
//
// Every assistant message carries an `ai_disclosure` object stamped by
// compliance.decorate_output (backend). This component is the visible
// surface of that block:
//   - A high-contrast, non-dismissible banner states that the content is
//     AI-generated.
//   - An expandable metadata drawer shows the exact model ID, the generation
//     timestamp, the disclosure standard, and the schema version — all read
//     from the payload, never hardcoded.
//   - Accessibility: the banner is a `role="region"` with aria-label so it
//     shows up in the landmarks rotor; the details toggle uses
//     aria-expanded / aria-controls to announce state to screen readers.
//   - Visual prominence: solid amber background + icon + bold label, not a
//     faint notice. Contrast ≥ 4.5:1 in both light and dark themes.
import { useId, useState } from 'react';

export default function AiDisclosure({ disclosure }) {
  const [expanded, setExpanded] = useState(false);
  const drawerId = useId();

  const formattedDate = disclosure?.generated_at
    ? new Date(disclosure.generated_at).toLocaleString()
    : 'Unknown';

  const model = disclosure?.model || 'unknown model';
  const standard = disclosure?.standard || 'EU AI Act Art.50';
  const version = disclosure?.version || 'unknown';

  return (
    <section
      aria-label="AI transparency disclosure"
      className="mb-2"
    >
      {/* Art.50 banner — non-dismissible */}
      <div
        className={`flex items-center gap-2 px-3 py-2 bg-amber-100 dark:bg-amber-900/60 border border-amber-500 dark:border-amber-400 text-[12px] font-medium text-amber-900 dark:text-amber-100 ${
          expanded ? 'rounded-t-lg' : 'rounded-lg'
        }`}
      >
        <span aria-hidden="true" className="flex-shrink-0 text-base">
          &#9888;&#65039;
        </span>
        <span className="flex-1">
          <strong>AI-generated content.</strong> This response was produced by
          an AI system and is disclosed per EU AI Act Art.50. Review before
          relying on it.
        </span>
        <button
          type="button"
          onClick={() => setExpanded(!expanded)}
          aria-expanded={expanded}
          aria-controls={drawerId}
          aria-label={
            expanded
              ? 'Hide AI disclosure details'
              : 'Show AI disclosure details'
          }
          className="flex-shrink-0 w-6 h-6 flex items-center justify-center rounded-full hover:bg-amber-200 dark:hover:bg-amber-800/70 text-amber-800 dark:text-amber-100 focus:outline-none focus:ring-2 focus:ring-amber-600"
        >
          <span aria-hidden="true">{expanded ? '\u2212' : '+'}</span>
        </button>
      </div>

      {/* Metadata drawer */}
      {expanded && (
        <div
          id={drawerId}
          className="px-3 py-2 border border-t-0 border-amber-500 dark:border-amber-400 bg-amber-50 dark:bg-amber-950/40 rounded-b-lg text-[11px] text-amber-900 dark:text-amber-200 space-y-1"
        >
          <div>
            <span className="font-semibold">Model:</span>{' '}
            <code className="font-mono">{model}</code>
          </div>
          <div>
            <span className="font-semibold">Generated at:</span>{' '}
            <time dateTime={disclosure?.generated_at || ''}>
              {formattedDate}
            </time>
          </div>
          <div>
            <span className="font-semibold">Standard:</span> {standard}
          </div>
          <div>
            <span className="font-semibold">Schema version:</span> {version}
          </div>
        </div>
      )}
    </section>
  );
}
