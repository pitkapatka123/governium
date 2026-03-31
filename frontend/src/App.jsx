import { useState } from 'react';
import { HashRouter } from 'react-router-dom';
import { ChatProvider } from './context/ChatContext';
import Sidebar from './components/Sidebar';
import ChatArea from './components/ChatArea';
import InputBar from './components/InputBar';
import { useChat } from './hooks/useChat';

function AppLayout() {
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const { sendMessage, isLoading, error, retry } = useChat();

  return (
    <div className="h-full flex dark:bg-gray-900">
      {/* Mobile overlay */}
      {sidebarOpen && (
        <div
          className="fixed inset-0 bg-black/50 z-20 lg:hidden"
          onClick={() => setSidebarOpen(false)}
        />
      )}

      {/* Sidebar */}
      <div
        className={`fixed inset-y-0 left-0 z-30 w-72 transform transition-transform duration-200 lg:relative lg:translate-x-0 ${
          sidebarOpen ? 'translate-x-0' : '-translate-x-full'
        }`}
      >
        <Sidebar onClose={() => setSidebarOpen(false)} />
      </div>

      {/* Main area */}
      <div className="flex-1 flex flex-col min-w-0">
        {/* Mobile header */}
        <div className="lg:hidden flex items-center h-12 px-4 border-b border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900">
          <button
            onClick={() => setSidebarOpen(true)}
            className="p-1 text-gray-600 dark:text-gray-400 hover:text-gray-900 dark:hover:text-white"
          >
            <svg
              className="w-6 h-6"
              fill="none"
              stroke="currentColor"
              viewBox="0 0 24 24"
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
            FEC Popovich
          </span>
        </div>

        <ChatArea
          isLoading={isLoading}
          error={error}
          retry={retry}
          onSend={sendMessage}
        />
        <InputBar onSend={sendMessage} isLoading={isLoading} />
      </div>
    </div>
  );
}

export default function App() {
  return (
    <HashRouter>
      <ChatProvider>
        <AppLayout />
      </ChatProvider>
    </HashRouter>
  );
}
