// ChatArea.jsx — scrollable chat transcript.
//
// Phase 4 a11y:
//   - The transcript is a `role="log"` with `aria-live="polite"` so screen
//     readers announce new assistant messages as they stream in, without
//     interrupting a user who is still typing (which `assertive` would do).
//   - The typing indicator is decorative only (aria-hidden).
//   - The error state is wrapped in `role="alert"` so assistive tech picks
//     it up immediately — retry is a real button with explicit label.
import { useRef, useEffect } from 'react';
import { useChatContext } from '../context/ChatContext';
import Message from './Message';
import EmptyState from './EmptyState';

export default function ChatArea({ isLoading, error, retry, onSend }) {
  const { messages } = useChatContext();
  const bottomRef = useRef(null);
  // P06: track previous message count. The old effect fired on every
  // `isLoading` flip and on every `messages` reference change, which
  // caused a smooth-scroll animation during streaming updates and on
  // typing-indicator toggles. Now we only scroll when the transcript
  // actually grows.
  const prevLenRef = useRef(messages.length);

  useEffect(() => {
    if (messages.length > prevLenRef.current) {
      bottomRef.current?.scrollIntoView({ behavior: 'smooth' });
    }
    prevLenRef.current = messages.length;
  }, [messages.length]);

  if (messages.length === 0 && !isLoading) {
    return <EmptyState onSend={onSend} />;
  }

  return (
    <div className="flex-1 overflow-y-auto chat-scroll">
      <div
        role="log"
        aria-live="polite"
        aria-relevant="additions text"
        aria-label="Conversation transcript"
        className="max-w-3xl mx-auto px-4 py-6"
      >
        {messages.map((msg, i) => (
          <Message key={`${msg.timestamp}-${i}`} message={msg} />
        ))}

        {/* Typing indicator */}
        {isLoading && (
          <div
            className="flex gap-3 py-4"
            aria-hidden="true"
          >
            <div className="w-8 h-8 rounded-full bg-emerald-100 dark:bg-emerald-900 flex items-center justify-center flex-shrink-0">
              <span className="text-xs font-bold text-emerald-800 dark:text-emerald-200">
                AI
              </span>
            </div>
            <div className="flex items-center gap-1 pt-2">
              <span
                className="w-2 h-2 bg-gray-500 dark:bg-gray-400 rounded-full animate-bounce"
                style={{ animationDelay: '0ms' }}
              />
              <span
                className="w-2 h-2 bg-gray-500 dark:bg-gray-400 rounded-full animate-bounce"
                style={{ animationDelay: '150ms' }}
              />
              <span
                className="w-2 h-2 bg-gray-500 dark:bg-gray-400 rounded-full animate-bounce"
                style={{ animationDelay: '300ms' }}
              />
            </div>
          </div>
        )}
        {isLoading && (
          <p className="sr-only" aria-live="polite">
            Assistant is composing a reply.
          </p>
        )}

        {/* Error with retry */}
        {error && (
          <div role="alert" className="flex gap-3 py-4">
            <div
              aria-hidden="true"
              className="w-8 h-8 rounded-full bg-red-100 dark:bg-red-900/60 flex items-center justify-center flex-shrink-0"
            >
              <span className="text-xs font-bold text-red-800 dark:text-red-200">
                !
              </span>
            </div>
            <div className="flex-1">
              <p className="text-sm text-red-700 dark:text-red-300">
                {error.message}
              </p>
              <button
                type="button"
                onClick={retry}
                aria-label="Retry sending the previous message"
                className="mt-2 text-sm font-medium text-red-700 dark:text-red-300 hover:text-red-800 dark:hover:text-red-200 underline focus:outline-none focus:ring-2 focus:ring-red-500 rounded"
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
