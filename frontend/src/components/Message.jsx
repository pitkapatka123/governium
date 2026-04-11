// Message.jsx — renders a single chat message (user or assistant).
//
// Phase 4 hardening:
//   - Every AI-generated string flows through `sanitizeAiText()` (DOMPurify)
//     BEFORE react-markdown parses it. react-markdown refuses raw HTML by
//     default, but DOMPurify is the OWASP LLM02/LLM06 defense called out in
//     compliance item #63. Defense in depth.
//   - TIER badge rendered from backend metadata or parsed from the response
//     body (#9, #48). The badge is the full icon+colour+text combo so it is
//     readable by users with colour-vision deficiency.
//   - ЗУТ Чл.162 warning rendered when the backend stamps technical_scope
//     on the message. This is defensive wiring — the backend may not emit
//     that flag yet (see TODO in Zut162Warning.jsx).
//   - Semantic region: each message is wrapped in an <article> so screen
//     readers can navigate message-to-message with the rotor.
//   - User avatars / typing indicators in ChatArea.jsx are decorative and
//     already aria-hidden.
//
// Phase 4 perf (FE-Fix-2):
//   - `sanitizeAiText` is memoized via `useMemo` on `message.content` so a
//     parent re-render does not force an O(N) DOMPurify pass for every
//     message in the transcript on every keystroke.
//   - `React.memo` wraps the component so a parent re-render with identical
//     `message` props is a no-op. Messages are effectively immutable once
//     appended (the chat history is append-only), so memoization is safe.
//   - `react-syntax-highlighter` (P02) is lazy-loaded via `React.lazy` so
//     ~400 KB of Prism grammars stay out of the initial bundle. The vast
//     majority of chat turns have zero code blocks; paying for Prism on
//     every page load was cold-start tax for the few that do.
import { lazy, memo, Suspense, useMemo } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import AiDisclosure from './AiDisclosure';
import CopyButton from './CopyButton';
import TierBadge from './TierBadge';
import Zut162Warning from './Zut162Warning';
import { sanitizeAiText } from '../utils/sanitize';
import { extractTier } from '../utils/tier';

// P02: lazy-load Prism + one-dark. Both wrapped in a single async import so
// they arrive in the same chunk (otherwise Rollup would split them into
// two). The default export from `react-syntax-highlighter` is the whole
// module — we pick `Prism` off it. `one-dark` is a nested default export.
const LazySyntaxHighlighter = lazy(async () => {
  const [syntaxMod, themeMod] = await Promise.all([
    import('react-syntax-highlighter'),
    import('react-syntax-highlighter/dist/esm/styles/prism/one-dark'),
  ]);
  const Prism = syntaxMod.Prism;
  const oneDark = themeMod.default;
  // Return a component that closes over the style. React.lazy only accepts
  // a component as default export, so we wrap Prism in a thin forwarder.
  return {
    default: function SyntaxHighlighterWithTheme(props) {
      return <Prism style={oneDark} {...props} />;
    },
  };
});

// Plain-text fallback shown while the syntax highlighter chunk is loading.
// Keeps the layout stable (monospace, same border radius) so there is no
// visible layout thrash when the highlighter arrives.
function CodeBlockFallback({ children }) {
  return (
    <pre
      className="rounded-lg bg-gray-900 text-gray-100 p-3 text-[0.8125rem] overflow-x-auto font-mono"
      aria-busy="true"
    >
      <code>{children}</code>
    </pre>
  );
}

function Message({ message }) {
  const isUser = message.role === 'user';

  // P04: Hoist BOTH memos above any early return so hook order stays
  // stable across renders when `role` flips (which it realistically
  // never does, but React's hook-order rule is unconditional).
  const safeContent = useMemo(
    () => (isUser ? '' : sanitizeAiText(message.content)),
    [isUser, message.content]
  );

  const tierNum = useMemo(
    () => (isUser ? null : (message.tier ?? extractTier(safeContent))),
    [isUser, message.tier, safeContent]
  );

  if (isUser) {
    return (
      <article aria-label="Your message" className="flex justify-end py-4">
        <div className="max-w-[85%] px-4 py-2.5 rounded-2xl bg-blue-700 text-white text-sm leading-relaxed whitespace-pre-wrap">
          {message.content}
        </div>
      </article>
    );
  }

  // Assistant message.
  const technicalScope = Boolean(message.technical_scope);

  // P2-C1: the old render stamped `message.ai_disclosure` as a
  // JSON-stringified `data-` attribute. Nothing downstream reads it, and
  // it exposes AI metadata in DOM inspectors for no benefit. Removed.
  return (
    <article aria-label="Assistant message" className="flex gap-3 py-4">
      <div
        aria-hidden="true"
        className="w-8 h-8 rounded-full bg-emerald-100 dark:bg-emerald-900 flex items-center justify-center flex-shrink-0"
      >
        <span className="text-xs font-bold text-emerald-800 dark:text-emerald-200">
          AI
        </span>
      </div>
      <div className="flex-1 min-w-0">
        {/* Compliance hooks — order matters: AI disclosure first, then
            ЗУТ warning, then tier badge, then the response body. */}
        {message.ai_disclosure && (
          <AiDisclosure disclosure={message.ai_disclosure} />
        )}
        <Zut162Warning active={technicalScope} />
        {tierNum != null && (
          <div className="mb-2">
            <TierBadge tier={tierNum} />
          </div>
        )}

        <div className="markdown-content text-sm leading-relaxed text-gray-900 dark:text-gray-100">
          <ReactMarkdown
            remarkPlugins={[remarkGfm]}
            // `skipHtml` is the belt; DOMPurify is the braces. react-markdown
            // with skipHtml={true} refuses ANY raw HTML element — even if an
            // attacker somehow smuggled one past the sanitiser, it would be
            // rendered as literal text.
            skipHtml
            components={{
              pre({ children }) {
                return <>{children}</>;
              },
              code({ className, children, ...props }) {
                const match = /language-(\w+)/.exec(className || '');
                const codeString = String(children).replace(/\n$/, '');
                const isBlock = match || codeString.includes('\n');

                if (isBlock) {
                  return (
                    <Suspense fallback={<CodeBlockFallback>{codeString}</CodeBlockFallback>}>
                      <LazySyntaxHighlighter
                        language={match?.[1] || 'text'}
                        PreTag="div"
                        customStyle={{
                          borderRadius: '0.5rem',
                          fontSize: '0.8125rem',
                        }}
                      >
                        {codeString}
                      </LazySyntaxHighlighter>
                    </Suspense>
                  );
                }

                return (
                  <code className={className} {...props}>
                    {children}
                  </code>
                );
              },
              a({ children, href, ...props }) {
                // Every rendered link opens in a new tab with noopener —
                // the sanitiser's afterSanitizeAttributes hook already does
                // this for raw HTML links, but react-markdown's own parser
                // emits <a> elements from markdown [text](url) syntax, so we
                // enforce it here too.
                return (
                  <a
                    {...props}
                    href={href}
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    {children}
                  </a>
                );
              },
            }}
          >
            {safeContent}
          </ReactMarkdown>
        </div>
        <div className="mt-1">
          <CopyButton text={message.content} />
        </div>
      </div>
    </article>
  );
}

export default memo(Message);
