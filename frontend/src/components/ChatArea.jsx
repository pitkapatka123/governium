import { useRef, useEffect } from 'react';
import { useChatContext } from '../context/ChatContext';
import Message from './Message';
import EmptyState from './EmptyState';

export default function ChatArea({ isLoading, error, retry, onSend }) {
  const { messages } = useChatContext();
  const bottomRef = useRef(null);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages, isLoading]);

  if (messages.length === 0 && !isLoading) {
    return <EmptyState onSend={onSend} />;
  }

  return (
    <div className="flex-1 overflow-y-auto chat-scroll">
      <div className="max-w-3xl mx-auto px-4 py-6">
        {messages.map((msg, i) => (
          <Message key={`${msg.timestamp}-${i}`} message={msg} />
        ))}

        {/* Typing indicator */}
        {isLoading && (
          <div className="flex gap-3 py-4">
            <div className="w-8 h-8 rounded-full bg-emerald-100 dark:bg-emerald-900 flex items-center justify-center flex-shrink-0">
              <span className="text-xs font-bold text-emerald-700 dark:text-emerald-300">
                AI
              </span>
            </div>
            <div className="flex items-center gap-1 pt-2">
              <span
                className="w-2 h-2 bg-gray-400 dark:bg-gray-500 rounded-full animate-bounce"
                style={{ animationDelay: '0ms' }}
              />
              <span
                className="w-2 h-2 bg-gray-400 dark:bg-gray-500 rounded-full animate-bounce"
                style={{ animationDelay: '150ms' }}
              />
              <span
                className="w-2 h-2 bg-gray-400 dark:bg-gray-500 rounded-full animate-bounce"
                style={{ animationDelay: '300ms' }}
              />
            </div>
          </div>
        )}

        {/* Error with retry */}
        {error && (
          <div className="flex gap-3 py-4">
            <div className="w-8 h-8 rounded-full bg-red-100 dark:bg-red-900/50 flex items-center justify-center flex-shrink-0">
              <span className="text-xs font-bold text-red-700 dark:text-red-300">
                !
              </span>
            </div>
            <div className="flex-1">
              <p className="text-sm text-red-600 dark:text-red-400">
                {error.message}
              </p>
              <button
                onClick={retry}
                className="mt-2 text-sm font-medium text-red-600 dark:text-red-400 hover:text-red-700 dark:hover:text-red-300 underline"
              >
                Retry
              </button>
            </div>
          </div>
        )}

        <div ref={bottomRef} />
      </div>
    </div>
  );
}
