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
        <h2 className="text-lg text-gray-500 dark:text-gray-400 mb-1">
          Contract Management Platform
        </h2>
        <p className="text-sm text-gray-400 dark:text-gray-500 mb-8">
          Ask questions about the contract documents you have ingested.
        </p>
        <div className="flex flex-wrap gap-2 justify-center">
          {STARTERS.map((q) => (
            <button
              key={q}
              onClick={() => onSend(q)}
              className="px-4 py-2 text-sm text-gray-600 dark:text-gray-300 bg-gray-100 dark:bg-gray-800 border border-gray-200 dark:border-gray-700 rounded-full hover:bg-gray-200 dark:hover:bg-gray-700 transition-colors"
            >
              {q}
            </button>
          ))}
        </div>
      </div>
    </div>
  );
}
