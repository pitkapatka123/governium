// ChatContext.jsx — in-memory chat state + lightweight conversation list.
//
// S09 policy (DEC-054-candidate — in-memory conversation policy):
//   Conversation MESSAGES are held in React memory only. They are NOT
//   written to localStorage. The previous implementation persisted every
//   message body under `governium_msgs_<conversation_id>`, which:
//     - leaked PII across browser sessions (messages sometimes contain
//       addresses, contract numbers, names — compliance #17 / GDPR),
//     - survived the `/gdpr/erase` call because the erase endpoint scrubs
//       server-side state only,
//     - quietly consumed localStorage quota on long-running deployments.
//
//   The user decided (option d): in-memory only in the short term; a
//   future opt-in toggle will let a signed-in user persist their history
//   server-side. Until the backend exposes the persistence endpoints +
//   the user opts in explicitly, refresh loses the active conversation.
//   The conversation LIST (titles + ids + createdAt) is still persisted
//   locally so the sidebar survives refresh, because that metadata is
//   non-sensitive.
//
//   TODO(DEC-054-candidate): when the backend ships `/conversations` CRUD
//   endpoints and the UI has a "Save my conversations" opt-in toggle, add
//   a fetch-on-mount path here that (a) checks the toggle and (b) hydrates
//   `messages` from the server. Until then, keep messages in memory.
//
//   The old `governium_msgs_*` keys from previous deploys are proactively
//   purged on app mount so the stale PII does not live on forever in the
//   user's browser.
//
// Performance (P05):
//   The provider value used to be a fresh object literal on every render,
//   so every state change rippled into every consumer even if that
//   consumer only needed a single field. `useMemo` stabilizes the value
//   identity so unchanged fields do not force consumer re-renders.
import {
  createContext,
  useContext,
  useState,
  useEffect,
  useCallback,
  useMemo,
} from 'react';

const ChatContext = createContext();

const KEYS = {
  CONVERSATIONS: 'governium_conversations',
  ACTIVE: 'governium_active',
  DARK: 'governium_dark',
  // Legacy per-message key prefix — no longer WRITTEN, but old values are
  // proactively cleaned up on mount (see `purgeLegacyMessageKeys`).
  legacyMsgs: (id) => `governium_msgs_${id}`,
  legacyMsgsPrefix: 'governium_msgs_',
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

// S09: wipe every legacy `governium_msgs_*` key from prior deploys. We do
// this on mount rather than as a migration step because there is no
// backend endpoint to move them to yet — the right answer is to delete
// them. A signed-in user who wants persistence can re-run the
// opt-in-toggle pathway once it ships.
function purgeLegacyMessageKeys() {
  try {
    const toRemove = [];
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i);
      if (k && k.startsWith(KEYS.legacyMsgsPrefix)) {
        toRemove.push(k);
      }
    }
    for (const k of toRemove) localStorage.removeItem(k);
  } catch {
    // localStorage can throw in private mode or with quota errors.
    // Nothing we can do; swallow.
  }
}

export function ChatProvider({ children }) {
  const [conversations, setConversations] = useState(() =>
    load(KEYS.CONVERSATIONS, [])
  );
  const [activeId, setActiveId] = useState(
    () => localStorage.getItem(KEYS.ACTIVE) || null
  );
  // S09: messages start EMPTY on every mount. No hydration from
  // localStorage. Long-term persistence is a server-side opt-in.
  const [messages, setMessages] = useState([]);
  const [darkMode, setDarkMode] = useState(
    () => localStorage.getItem(KEYS.DARK) === 'true'
  );

  // S09: purge legacy per-message keys on mount. One-shot cleanup.
  useEffect(() => {
    purgeLegacyMessageKeys();
  }, []);

  // Persist conversation LIST metadata (titles, ids, createdAt). Never
  // write message bodies.
  useEffect(() => {
    localStorage.setItem(KEYS.CONVERSATIONS, JSON.stringify(conversations));
  }, [conversations]);

  // Persist active conversation id so the sidebar selection survives a
  // refresh — even though messages don't.
  useEffect(() => {
    if (activeId) localStorage.setItem(KEYS.ACTIVE, activeId);
    else localStorage.removeItem(KEYS.ACTIVE);
  }, [activeId]);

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
    const id = generateId();
    setConversations((prev) => [
      { id, title: 'New conversation', createdAt: Date.now() },
      ...prev,
    ]);
    setActiveId(id);
    setMessages([]);
    return id;
  }, []);

  const switchConversation = useCallback(
    (id) => {
      if (id === activeId) return;
      // S09: switching conversations does NOT load old messages from
      // storage — they live in memory for the ACTIVE conversation only.
      // Switching effectively abandons the previous conversation's
      // in-memory state. When server-side persistence ships, this is
      // where the fetch-on-switch goes.
      setActiveId(id);
      setMessages([]);
    },
    [activeId]
  );

  const deleteConversation = useCallback(
    (id) => {
      setConversations((prev) => prev.filter((c) => c.id !== id));
      // S09: also scrub any leftover legacy key for this id, in case an
      // older client wrote it before this release shipped.
      try {
        localStorage.removeItem(KEYS.legacyMsgs(id));
      } catch {
        /* ignore */
      }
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

  // P05: stabilize the provider value. Callbacks are all memoized via
  // `useCallback` above, so the only identities that churn are the state
  // values themselves.
  const value = useMemo(
    () => ({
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
    }),
    [
      conversations,
      activeId,
      messages,
      darkMode,
      createConversation,
      switchConversation,
      deleteConversation,
      updateConversationTitle,
      addMessage,
    ]
  );

  return <ChatContext.Provider value={value}>{children}</ChatContext.Provider>;
}

export function useChatContext() {
  const ctx = useContext(ChatContext);
  if (!ctx) throw new Error('useChatContext must be used within ChatProvider');
  return ctx;
}
