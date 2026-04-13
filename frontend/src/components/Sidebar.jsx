import { useChatContext } from '../context/ChatContext';

export default function Sidebar({ onClose }) {
  const {
    conversations,
    activeId,
    darkMode,
    setDarkMode,
    createConversation,
    switchConversation,
    deleteConversation,
  } = useChatContext();

  const handleNewChat = () => {
    createConversation();
    onClose();
  };

  const handleSelect = (id) => {
    switchConversation(id);
    onClose();
  };

  return (
    <div
      id="governium-sidebar"
      className="h-full flex flex-col bg-gray-50 dark:bg-gray-800 border-r border-gray-200 dark:border-gray-700"
    >
      {/* Header */}
      <div className="p-4 flex items-center gap-3">
        <button
          type="button"
          onClick={handleNewChat}
          aria-label="Start a new conversation"
          className="flex-1 flex items-center justify-center gap-2 px-4 py-2.5 text-sm font-medium text-gray-800 dark:text-gray-100 bg-white dark:bg-gray-700 border border-gray-300 dark:border-gray-600 rounded-lg hover:bg-gray-100 dark:hover:bg-gray-600 transition-colors focus:outline-none focus:ring-2 focus:ring-blue-500"
        >
          <svg
            className="w-4 h-4"
            fill="none"
            stroke="currentColor"
            viewBox="0 0 24 24"
            aria-hidden="true"
            focusable="false"
          >
            <path
              strokeLinecap="round"
              strokeLinejoin="round"
              strokeWidth={2}
              d="M12 4v16m8-8H4"
            />
          </svg>
          New conversation
        </button>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close navigation"
          className="lg:hidden p-2 text-gray-600 hover:text-gray-900 dark:text-gray-300 dark:hover:text-gray-100 focus:outline-none focus:ring-2 focus:ring-blue-500 rounded"
        >
          <svg
            className="w-5 h-5"
            fill="none"
            stroke="currentColor"
            viewBox="0 0 24 24"
            aria-hidden="true"
            focusable="false"
          >
            <path
              strokeLinecap="round"
              strokeLinejoin="round"
              strokeWidth={2}
              d="M6 18L18 6M6 6l12 12"
            />
          </svg>
        </button>
      </div>

      {/* Conversation list */}
      <ul
        aria-label="Your conversations"
        className="flex-1 overflow-y-auto px-2 list-none m-0"
      >
        {conversations.map((conv) => {
          const isActive = conv.id === activeId;
          return (
            <li key={conv.id} className="my-0.5">
              <div
                className={`group flex items-center gap-2 rounded-lg text-sm transition-colors ${
                  isActive
                    ? 'bg-gray-200 dark:bg-gray-600'
                    : 'hover:bg-gray-100 dark:hover:bg-gray-700'
                }`}
              >
                <button
                  type="button"
                  onClick={() => handleSelect(conv.id)}
                  aria-current={isActive ? 'page' : undefined}
                  aria-label={`Open conversation: ${conv.title}`}
                  className={`flex-1 text-left px-3 py-2.5 truncate focus:outline-none focus:ring-2 focus:ring-blue-500 rounded-lg ${
                    isActive
                      ? 'text-gray-900 dark:text-white'
                      : 'text-gray-800 dark:text-gray-200'
                  }`}
                >
                  {conv.title}
                </button>
                <button
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation();
                    deleteConversation(conv.id);
                  }}
                  aria-label={`Delete conversation: ${conv.title}`}
                  className="flex-shrink-0 p-1.5 mr-1 text-gray-500 dark:text-gray-400 hover:text-red-600 dark:hover:text-red-400 focus:outline-none focus:ring-2 focus:ring-red-500 rounded opacity-0 group-hover:opacity-100 focus:opacity-100"
                >
                  <svg
                    className="w-4 h-4"
                    fill="none"
                    stroke="currentColor"
                    viewBox="0 0 24 24"
                    aria-hidden="true"
                    focusable="false"
                  >
                    <path
                      strokeLinecap="round"
                      strokeLinejoin="round"
                      strokeWidth={2}
                      d="M19 7l-.867 12.142A2 2 0 0116.138 21H7.862a2 2 0 01-1.995-1.858L5 7m5 4v6m4-6v6m1-10V4a1 1 0 00-1-1h-4a1 1 0 00-1 1v3M4 7h16"
                    />
                  </svg>
                </button>
              </div>
            </li>
          );
        })}
        {conversations.length === 0 && (
          <li className="px-3 py-8 text-center text-sm text-gray-500 dark:text-gray-400">
            No conversations yet
          </li>
        )}
      </ul>

      {/* Footer */}
      <div className="p-4 border-t border-gray-200 dark:border-gray-700">
        <button
          type="button"
          onClick={() => setDarkMode(!darkMode)}
          aria-pressed={darkMode}
          aria-label={darkMode ? 'Switch to light mode' : 'Switch to dark mode'}
          className="flex items-center gap-2 w-full px-3 py-2 text-sm text-gray-700 dark:text-gray-300 hover:text-gray-900 dark:hover:text-white rounded-lg hover:bg-gray-100 dark:hover:bg-gray-700 transition-colors focus:outline-none focus:ring-2 focus:ring-blue-500"
        >
          {darkMode ? (
            <svg
              className="w-4 h-4"
              fill="none"
              stroke="currentColor"
              viewBox="0 0 24 24"
              aria-hidden="true"
              focusable="false"
            >
              <path
                strokeLinecap="round"
                strokeLinejoin="round"
                strokeWidth={2}
                d="M12 3v1m0 16v1m9-9h-1M4 12H3m15.364 6.364l-.707-.707M6.343 6.343l-.707-.707m12.728 0l-.707.707M6.343 17.657l-.707.707M16 12a4 4 0 11-8 0 4 4 0 018 0z"
              />
            </svg>
          ) : (
            <svg
              className="w-4 h-4"
              fill="none"
              stroke="currentColor"
              viewBox="0 0 24 24"
              aria-hidden="true"
              focusable="false"
            >
              <path
                strokeLinecap="round"
                strokeLinejoin="round"
                strokeWidth={2}
                d="M20.354 15.354A9 9 0 018.646 3.646 9.003 9.003 0 0012 21a9.003 9.003 0 008.354-5.646z"
              />
            </svg>
          )}
          {darkMode ? 'Light mode' : 'Dark mode'}
        </button>
      </div>
    </div>
  );
}
