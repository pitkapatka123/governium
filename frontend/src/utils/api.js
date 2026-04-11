// api.js — thin wrapper around the Governium backend HTTP API.
//
// Phase 4 changes:
//   - Reads `VITE_API_BASE_URL` (preferred) as well as legacy `VITE_API_URL`
//     so the /chat path can be composed relative to the new api-dev domain
//     set up by the infra-engineer.
//   - Stamps `Authorization: Bearer <id_token>` from the in-memory Cognito
//     token if one is present. The backend route is public during Phase 4
//     development; the header is added defensively so the flag-flip is free
//     once the Lambda authoriser is deployed.
//   - Never reads or writes tokens to localStorage / sessionStorage.
import { getIdToken } from '../hooks/useAuth';

const BASE_URL =
  import.meta.env.VITE_API_BASE_URL || import.meta.env.VITE_API_URL || '';

function buildUrl(path) {
  if (!BASE_URL) {
    throw new Error(
      'API URL not configured. Set VITE_API_BASE_URL in your .env file.'
    );
  }
  // Allow both a full URL in VITE_API_URL (legacy) and a base + path pair.
  if (/^https?:\/\//i.test(BASE_URL) && !path.startsWith('/')) {
    return BASE_URL;
  }
  return `${BASE_URL.replace(/\/$/, '')}${path}`;
}

function buildHeaders(extra = {}) {
  const headers = { 'Content-Type': 'application/json', ...extra };
  const token = getIdToken();
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  return headers;
}

export async function sendChatMessage(sessionId, message) {
  const url = buildUrl('/chat');
  const response = await fetch(url, {
    method: 'POST',
    headers: buildHeaders(),
    body: JSON.stringify({ session_id: sessionId, message }),
    // Never send credentials — we use bearer tokens, not cookies, and
    // `include` would trip CORS unnecessarily.
    credentials: 'omit',
  });

  if (!response.ok) {
    const text = await response.text().catch(() => '');
    throw new Error(text || `Request failed with status ${response.status}`);
  }

  return response.json();
}
