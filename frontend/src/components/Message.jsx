import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { Prism as SyntaxHighlighter } from 'react-syntax-highlighter';
import { oneDark } from 'react-syntax-highlighter/dist/esm/styles/prism';
import AiDisclosure from './AiDisclosure';
import CopyButton from './CopyButton';

export default function Message({ message }) {
  const isUser = message.role === 'user';

  if (isUser) {
    return (
      <div className="flex justify-end py-4">
        <div className="max-w-[85%] px-4 py-2.5 rounded-2xl bg-blue-600 text-white text-sm leading-relaxed whitespace-pre-wrap">
          {message.content}
        </div>
      </div>
    );
  }

  return (
    <div
      className="flex gap-3 py-4"
      data-ai-disclosure={
        message.ai_disclosure ? JSON.stringify(message.ai_disclosure) : undefined
      }
    >
      <div className="w-8 h-8 rounded-full bg-emerald-100 dark:bg-emerald-900 flex items-center justify-center flex-shrink-0">
        <span className="text-xs font-bold text-emerald-700 dark:text-emerald-300">
          AI
        </span>
      </div>
      <div className="flex-1 min-w-0">
        {message.ai_disclosure && (
          <AiDisclosure disclosure={message.ai_disclosure} />
        )}
        <div className="markdown-content text-sm leading-relaxed text-gray-800 dark:text-gray-200">
          <ReactMarkdown
            remarkPlugins={[remarkGfm]}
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
            }}
          >
            {message.content}
          </ReactMarkdown>
        </div>
        <div className="mt-1">
          <CopyButton text={message.content} />
        </div>
      </div>
    </div>
  );
}
