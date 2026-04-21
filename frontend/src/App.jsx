// App.jsx — top-level layout + router.
//
// Phase 4 changes:
//   - HashRouter now carries multiple routes (chat, /tos, /privacy, /login,
//     /callback). /tos and /privacy are placeholder pages pending legal
//     review (#47, #17).
//   - Skip-to-main-content link is the first tab-stop (WCAG 2.1 §2.4.1).
//   - Persistent Footer renders ToS / Privacy links on every route.
//   - Escape key closes the mobile sidebar (WCAG 2.1.1 Keyboard +
//     2.1.2 No Keyboard Trap).
//   - The mobile-header brand string ("Governium") is marked up as a landmark
//     so screen readers can reach it from the rotor.
//
// Phase 4 perf (FE-Fix-2 / P03):
//   - /tos, /privacy, /login, /callback are lazy-loaded. Normal chat users
//     visit them rarely or never, so shipping them in the initial bundle is
//     cold-start tax for the common case. Each becomes its own small chunk
//     that only downloads when the user navigates to the route.
import { useState, useEffect, lazy, Suspense } from 'react';
import { HashRouter, Routes, Route } from 'react-router-dom';
import { ChatProvider } from './context/ChatContext';
import Sidebar from './components/Sidebar';
import ChatArea from './components/ChatArea';
import InputBar from './components/InputBar';
import Footer from './components/Footer';
import SkipToMainContent from './components/SkipToMainContent';
import PrivateRoute from './components/PrivateRoute';
import { useChat } from './hooks/useChat';

// Lazy routes — these are not on the hot path for the chat experience.
const TermsOfService = lazy(() => import('./pages/TermsOfService'));
const PrivacyPolicy = lazy(() => import('./pages/PrivacyPolicy'));
const Login = lazy(() => import('./components/Login'));
const Callback = lazy(() => import('./components/Callback'));

function ChatLayout() {
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const { sendMessage, isLoading, error, retry } = useChat();

  // Esc closes the mobile sidebar. Keyboard-only users cannot click the
  // backdrop, so we must expose a keyboard exit (WCAG 2.1.1 / 2.1.2).
  useEffect(() => {
    if (!sidebarOpen) return undefined;
    const onKey = (e) => {
      if (e.key === 'Escape') setSidebarOpen(false);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [sidebarOpen]);

  return (
    <div className="h-full flex flex-col dark:bg-gray-900">
      <div className="flex-1 flex min-h-0">
        {/* Mobile overlay */}
        {sidebarOpen && (
          <button
            type="button"
            aria-label="Close navigation"
            className="fixed inset-0 bg-black/50 z-20 lg:hidden"
            onClick={() => setSidebarOpen(false)}
          />
        )}

        {/* Sidebar */}
        <nav
          aria-label="Conversations"
          className={`fixed inset-y-0 left-0 z-30 w-72 transform transition-transform duration-200 lg:relative lg:translate-x-0 ${
            sidebarOpen ? 'translate-x-0' : '-translate-x-full'
          }`}
        >
          <Sidebar onClose={() => setSidebarOpen(false)} />
        </nav>

        {/* Main area */}
        <div className="flex-1 flex flex-col min-w-0">
          {/* Mobile header */}
          <div className="lg:hidden flex items-center h-12 px-4 border-b border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900">
            <button
              type="button"
              aria-label="Open navigation"
              aria-expanded={sidebarOpen}
              aria-controls="governium-sidebar"
              onClick={() => setSidebarOpen(true)}
              className="p-1 text-gray-600 dark:text-gray-400 hover:text-gray-900 dark:hover:text-white focus:outline-none focus:ring-2 focus:ring-blue-500 rounded"
            >
              <svg
                className="w-6 h-6"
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
                  d="M4 6h16M4 12h16M4 18h16"
                />
              </svg>
            </button>
            <span className="ml-3 text-sm font-medium text-gray-700 dark:text-gray-300">
              Governium
            </span>
          </div>

          <main
            id="main-content"
            aria-label="Chat"
            className="flex-1 flex flex-col min-h-0"
          >
            <ChatArea
              isLoading={isLoading}
              error={error}
              retry={retry}
              onSend={sendMessage}
            />
            <InputBar onSend={sendMessage} isLoading={isLoading} />
          </main>
        </div>
      </div>
      <Footer />
    </div>
  );
}

export default function App() {
  return (
    <HashRouter>
      <SkipToMainContent />
      <ChatProvider>
        {/*
         * Suspense fallback must be non-empty for accessibility: during the
         * cold chunk fetch of a lazy route (Login/Callback/TOS/Privacy), a
         * `fallback={null}` produces a blank white screen that screen readers
         * cannot announce. A short `role="status" aria-live="polite"` region
         * lets assistive tech say "Loading…" while the chunk downloads. This
         * is the only route-level loading state we render; once the chunk is
         * resolved, the target component takes over. `useSyncExternalStore`
         * based auth (see PrivateRoute.jsx) is synchronous and needs no
         * equivalent fallback.
         */}
        <Suspense
          fallback={
            <p
              role="status"
              aria-live="polite"
              className="p-4 text-sm text-gray-600 dark:text-gray-400"
            >
              Loading…
            </p>
          }
        >
          <Routes>
            <Route
              path="/"
              element={
                <PrivateRoute>
                  <ChatLayout />
                </PrivateRoute>
              }
            />
            <Route path="/tos" element={<LegalPageShell><TermsOfService /></LegalPageShell>} />
            <Route path="/privacy" element={<LegalPageShell><PrivacyPolicy /></LegalPageShell>} />
            <Route path="/login" element={<LegalPageShell><Login /></LegalPageShell>} />
            <Route path="/callback" element={<LegalPageShell><Callback /></LegalPageShell>} />
            <Route
              path="*"
              element={
                <PrivateRoute>
                  <ChatLayout />
                </PrivateRoute>
              }
            />
          </Routes>
        </Suspense>
      </ChatProvider>
    </HashRouter>
  );
}

// Shell used by all non-chat routes: full-height flex column with the shared
// footer. We do not wrap the ChatLayout in this shell because ChatLayout
// already owns its own Footer placement to keep the input bar pinned.
function LegalPageShell({ children }) {
  return (
    <div className="h-full flex flex-col dark:bg-gray-900">
      <div className="flex-1 overflow-y-auto min-h-0">{children}</div>
      <Footer />
    </div>
  );
}
