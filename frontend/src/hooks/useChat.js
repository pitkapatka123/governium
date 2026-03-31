import { useState, useCallback } from 'react';
import { useChatContext } from '../context/ChatContext';
import { sendChatMessage } from '../utils/api';

export function useChat() {
  const {
    activeId,
    messages,
    createConversation,
    updateConversationTitle,
    addMessage,
  } = useChatContext();

  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState(null);

  const callApi = useCallback(
    async (sessionId, text) => {
      setIsLoading(true);
      setError(null);
      try {
        const data = await sendChatMessage(sessionId, text);
        addMessage({
          role: 'assistant',
          content: data.content,
          ai_disclosure: data.ai_disclosure,
          timestamp: Date.now(),
        });
      } catch (err) {
        setError({ message: err.message, retryText: text, sessionId });
      } finally {
        setIsLoading(false);
      }
    },
    [addMessage]
  );

  const sendMessage = useCallback(
    async (text) => {
      const trimmed = text.trim();
      if (!trimmed || isLoading) return;

      let sessionId = activeId;
      if (!sessionId) {
        sessionId = createConversation();
      }

      const isFirst =
        !activeId || messages.filter((m) => m.role === 'user').length === 0;

      addMessage({ role: 'user', content: trimmed, timestamp: Date.now() });

      if (isFirst) {
        updateConversationTitle(sessionId, trimmed.slice(0, 80));
      }

      await callApi(sessionId, trimmed);
    },
    [
      activeId,
      messages,
      isLoading,
      createConversation,
      updateConversationTitle,
      addMessage,
      callApi,
    ]
  );

  const retry = useCallback(() => {
    if (error) {
      callApi(error.sessionId, error.retryText);
    }
  }, [error, callApi]);

  return { sendMessage, isLoading, error, retry };
}
