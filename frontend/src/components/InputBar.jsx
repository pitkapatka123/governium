// InputBar.jsx — textarea + send button for composing messages.
//
// Phase 4 a11y:
//   - Textarea has an explicit <label> (visually hidden) and aria-describedby
//     pointing at the "press Enter to send" hint so screen readers announce
//     both the purpose and the keybinding.
//   - Send button has an aria-label (it is icon-only).
//   - Focus ring uses Tailwind focus utilities for keyboard users.
//   - Contrast on placeholder text raised from gray-400 → gray-500 light to
//     meet WCAG 1.4.3 for secondary text.
import { useId, useState, useRef } from 'react';

export default function InputBar({ onSend, isLoading }) {
  const [text, setText] = useState('');
  const textareaRef = useRef(null);
  const labelId = useId();
  const hintId = useId();

  const handleSend = () => {
    if (text.trim() && !isLoading) {
      onSend(text);
      setText('');
      if (textareaRef.current) {
        textareaRef.current.style.height = 'auto';
      }
    }
  };

  const handleKeyDown = (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      handleSend();
    }
  };

  const handleChange = (e) => {
    setText(e.target.value);
    const el = e.target;
    el.style.height = 'auto';
    el.style.height = `${Math.min(el.scrollHeight, 160)}px`;
  };

  return (
    <div className="border-t border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 px-4 py-3">
      <div className="max-w-3xl mx-auto flex items-end gap-3">
        <label id={labelId} htmlFor="governium-input" className="sr-only">
          Message input
        </label>
        <textarea
          id="governium-input"
          ref={textareaRef}
          value={text}
          onChange={handleChange}
          onKeyDown={handleKeyDown}
          placeholder="Ask about your contract..."
          aria-labelledby={labelId}
          aria-describedby={hintId}
          rows={1}
          disabled={isLoading}
          className="flex-1 resize-none rounded-xl border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-800 px-4 py-2.5 text-sm text-gray-900 dark:text-gray-100 placeholder-gray-500 dark:placeholder-gray-400 focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent max-h-40 overflow-y-auto"
        />
        <button
          type="button"
          onClick={handleSend}
          disabled={!text.trim() || isLoading}
          aria-label="Send message"
          className="flex-shrink-0 w-10 h-10 flex items-center justify-center rounded-xl bg-blue-700 text-white hover:bg-blue-800 disabled:bg-gray-300 dark:disabled:bg-gray-600 disabled:cursor-not-allowed transition-colors focus:outline-none focus:ring-2 focus:ring-blue-500 focus:ring-offset-2 dark:focus:ring-offset-gray-900"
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
              d="M5 12h14M12 5l7 7-7 7"
            />
          </svg>
        </button>
      </div>
      <p
        id={hintId}
        className="sr-only"
      >
        Press Enter to send. Shift plus Enter inserts a new line.
      </p>
    </div>
  );
}
