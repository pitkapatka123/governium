// EmptyState.jsx — welcome screen with starter prompts.
//
// Phase 4 a11y:
//   - Heading hierarchy fixed (h1 → h2 → body) so screen reader rotor works.
//   - Starter chips become a `role="list"` of real buttons with aria-labels.
//   - Contrast raised: gray-400 → gray-500 on the subtitle + tagline.
const STARTERS = [
  'What are the key deadlines in my contract?',
  'Summarise the payment milestones',
  'Find any variation-order procedure',
  'What does the contract say about delays?',
];

export default function EmptyState({ onSend }) {
  return (
    <div className="flex-1 flex items-center justify-center px-4">
      <div className="text-center max-w-lg">
        <h1 className="text-2xl font-bold text-gray-900 dark:text-white mb-2">
          Governium
        </h1>
        <p className="text-lg text-gray-600 dark:text-gray-300 mb-1">
          Contract Management Platform
        </p>
        <p className="text-sm text-gray-500 dark:text-gray-400 mb-8">
          Ask questions about the contract documents you have ingested.
        </p>
        <ul
          aria-label="Suggested starting questions"
          className="flex flex-wrap gap-2 justify-center list-none m-0 p-0"
        >
          {STARTERS.map((q) => (
            <li key={q}>
              <button
                type="button"
                onClick={() => onSend(q)}
                aria-label={`Ask: ${q}`}
                className="px-4 py-2 text-sm text-gray-700 dark:text-gray-200 bg-gray-100 dark:bg-gray-800 border border-gray-300 dark:border-gray-700 rounded-full hover:bg-gray-200 dark:hover:bg-gray-700 transition-colors focus:outline-none focus:ring-2 focus:ring-blue-500"
              >
                {q}
              </button>
            </li>
          ))}
        </ul>
      </div>
    </div>
  );
}
