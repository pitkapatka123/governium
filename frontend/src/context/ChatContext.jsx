import {
  createContext,
  useContext,
  useState,
  useEffect,
  useCallback,
} from 'react';

const ChatContext = createContext();

const KEYS = {
  CONVERSATIONS: 'governium_conversations',
  ACTIVE: 'governium_active',
  DARK: 'governium_dark',
  msgs: (id) => `governium_msgs_${id}`,
};

function load(key, fallback) {
  try {
    const v = localStorage.getItem(key);
    return v ? JSON.parse(v) : fallback;
  } catch {
    return fallback;
  }
}

function generateId() {
  return (
    crypto.randomUUID?.() ??
    'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
      const r = (Math.random() * 16) | 0;
      return (c === 'x' ? r : (r & 0x3) | 0x8).toString(16);
    })
  );
}

export function ChatProvider({ children }) {
  const [conversations, setConversations] = useState(() =>
    load(KEYS.CONVERSATIONS, [])
  );
  const [activeId, setActiveId] = useState(
    () => localStorage.getItem(KEYS.ACTIVE) || null
  );
  const [messages, setMessages] = useState(() =>
    activeId ? load(KEYS.msgs(activeId), []) : []
  );
  const [darkMode, setDarkMode] = useState(
    () => localStorage.getItem(KEYS.DARK) === 'true'
  );

  // Persist conversations list
  useEffect(() => {
    localStorage.setItem(KEYS.CONVERSATIONS, JSON.stringify(conversations));
  }, [conversations]);

  // Persist active conversation id
  useEffect(() => {
    if (activeId) localStorage.setItem(KEYS.ACTIVE, activeId);
    else localStorage.removeItem(KEYS.ACTIVE);
  }, [activeId]);

  // Persist messages for active conversation
  useEffect(() => {
    if (activeId) {
      localStorage.setItem(KEYS.msgs(activeId), JSON.stringify(messages));
    }
  }, [activeId, messages]);

  // Persist and apply dark mode
  useEffect(() => {
    localStorage.setItem(KEYS.DARK, String(darkMode));
    document.documentElement.classList.toggle('dark', darkMode);
  }, [darkMode]);

  // Apply dark mode class on mount
  useEffect(() => {
    document.documentElement.classList.toggle('dark', darkMode);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const createConversation = useCallback(() => {
    if (activeId && messages.length > 0) {
      localStorage.setItem(KEYS.msgs(activeId), JSON.stringify(messages));
    }
    const id = generateId();
    setConversations((prev) => [
      { id, title: 'New conversation', createdAt: Date.now() },
      ...prev,
    ]);
    setActiveId(id);
    setMessages([]);
    return id;
  }, [activeId, messages]);

  const switchConversation = useCallback(
    (id) => {
      if (id === activeId) return;
      if (activeId) {
        localStorage.setItem(KEYS.msgs(activeId), JSON.stringify(messages));
      }
      setActiveId(id);
      setMessages(load(KEYS.msgs(id), []));
    },
    [activeId, messages]
  );

  const deleteConversation = useCallback(
    (id) => {
      setConversations((prev) => prev.filter((c) => c.id !== id));
      localStorage.removeItem(KEYS.msgs(id));
      if (id === activeId) {
        setActiveId(null);
        setMessages([]);
      }
    },
    [activeId]
  );

  const updateConversationTitle = useCallback((id, title) => {
    setConversations((prev) =>
      prev.map((c) => (c.id === id ? { ...c, title } : c))
    );
  }, []);

  const addMessage = useCallback((msg) => {
    setMessages((prev) => [...prev, msg]);
  }, []);

  return (
    <ChatContext.Provider
      value={{
        conversations,
        activeId,
        messages,
        darkMode,
        setDarkMode,
        createConversation,
        switchConversation,
        deleteConversation,
        updateConversationTitle,
        addMessage,
        setMessages,
      }}
    >
      {children}
    </ChatContext.Provider>
  );
}

export function useChatContext() {
  const ctx = useContext(ChatContext);
  if (!ctx) throw new Error('useChatContext must be used within ChatProvider');
  return ctx;
}
