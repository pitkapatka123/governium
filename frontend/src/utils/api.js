const API_URL = import.meta.env.VITE_API_URL;

export async function sendChatMessage(sessionId, message) {
  if (!API_URL) {
    throw new Error(
      'API URL not configured. Set VITE_API_URL in your .env file.'
    );
  }

  const response = await fetch(API_URL, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ session_id: sessionId, message }),
  });

  if (!response.ok) {
    const text = await response.text().catch(() => '');
    throw new Error(text || `Request failed with status ${response.status}`);
  }

  return response.json();
}
