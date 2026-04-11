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
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { Prism as SyntaxHighlighter } from 'react-syntax-highlighter';
import { oneDark } from 'react-syntax-highlighter/dist/esm/styles/prism';
import AiDisclosure from './AiDisclosure';
import CopyButton from './CopyButton';
import TierBadge from './TierBadge';
import Zut162Warning from './Zut162Warning';
import { sanitizeAiText } from '../utils/sanitize';
import { extractTier } from '../utils/tier';

export default function Message({ message }) {
  const isUser = message.role === 'user';

  if (isUser) {
    return (
      <article
        aria-label="Your message"
        className="flex justify-end py-4"
      >
        <div className="max-w-[85%] px-4 py-2.5 rounded-2xl bg-blue-700 text-white text-sm leading-relaxed whitespace-pre-wrap">
          {message.content}
        </div>
      </article>
    );
  }

  // Assistant message. Sanitise BEFORE markdown parse.
  const safeContent = sanitizeAiText(message.content);

  // Prefer backend-stamped tier; fall back to parsing the body. The backend
  // audit record uses the same regex (agent.py::_extract_tier).
  const tierNum = message.tier ?? extractTier(safeContent);
  const technicalScope = Boolean(message.technical_scope);

  return (
    <article
      aria-label="Assistant message"
      className="flex gap-3 py-4"
      data-ai-disclosure={
        message.ai_disclosure ? JSON.stringify(message.ai_disclosure) : undefined
      }
    >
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
                    <SyntaxHighlighter
                      style={oneDark}
                      language={match?.[1] || 'text'}
                      PreTag="div"
                      customStyle={{
                        borderRadius: '0.5rem',
                        fontSize: '0.8125rem',
                      }}
                    >
                      {codeString}
                    </SyntaxHighlighter>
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
