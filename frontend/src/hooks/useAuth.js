// useAuth.js — Cognito Hosted UI Authorization-Code-with-PKCE flow.
//
// Compliance context:
//   - #80 (Session Cookies): Cognito Hosted UI issues HttpOnly session cookies
//     in its own domain; our SPA holds only the short-lived ID token in
//     memory. We NEVER persist tokens to localStorage / sessionStorage because
//     an XSS bug would let an attacker exfiltrate them. A browser refresh
//     intentionally forces re-auth — that is the correct trade-off until the
//     backend exposes a refresh-token exchange endpoint.
//   - #65 (CORS): API Gateway will be configured to accept governium.ai only.
//   - #79 (CSP): the Hosted UI origin (`https://*.auth.eu-central-1.amazoncognito.com`)
//     must be in the CSP connect-src allowlist for the token exchange to work.
//
// Configuration comes from Vite env vars compiled into the bundle. Nothing
// here is secret — the Cognito public client has no client secret when the
// SPA application type is "Public client". See frontend/.env.example.
//
// TODO: token refresh. Currently a browser refresh clears the in-memory token
// and sends the user back through the Hosted UI. The long-term answer is a
// backend `/auth/refresh` endpoint that exchanges the refresh token from an
// HttpOnly cookie and returns a new ID token. Phase 5.
import { useCallback, useEffect, useState } from 'react';

const USER_POOL_ID = import.meta.env.VITE_COGNITO_USER_POOL_ID || '';
const CLIENT_ID = import.meta.env.VITE_COGNITO_CLIENT_ID || '';
const DOMAIN = import.meta.env.VITE_COGNITO_DOMAIN || '';

// Module-level in-memory token store. Deliberately NOT in React state —
// multiple hook instances share one token, and we do not want the token
// to survive component unmount/remount via a persistence layer.
let _idToken = null;
let _expiresAt = 0;

function redirectUri() {
  // `window.location.origin` avoids hardcoding the env. For the HashRouter we
  // use, `/callback` is handled by the `Callback.jsx` component mounted at
  // the `#/callback` hash route.
  return `${window.location.origin}/#/callback`;
}

function cognitoConfigured() {
  return Boolean(USER_POOL_ID && CLIENT_ID && DOMAIN);
}

function buildLoginUrl() {
  const params = new URLSearchParams({
    client_id: CLIENT_ID,
    response_type: 'code',
    scope: 'openid email',
    redirect_uri: redirectUri(),
  });
  return `https://${DOMAIN}/login?${params.toString()}`;
}

function buildLogoutUrl() {
  const params = new URLSearchParams({
    client_id: CLIENT_ID,
    logout_uri: window.location.origin,
  });
  return `https://${DOMAIN}/logout?${params.toString()}`;
}

async function exchangeCodeForToken(code) {
  if (!cognitoConfigured()) {
    throw new Error('Cognito is not configured. Set VITE_COGNITO_* env vars.');
  }
  const body = new URLSearchParams({
    grant_type: 'authorization_code',
    client_id: CLIENT_ID,
    code,
    redirect_uri: redirectUri(),
  });
  const response = await fetch(`https://${DOMAIN}/oauth2/token`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: body.toString(),
  });
  if (!response.ok) {
    const text = await response.text().catch(() => '');
    throw new Error(text || `Token exchange failed (${response.status})`);
  }
  const data = await response.json();
  if (!data.id_token) {
    throw new Error('Cognito response missing id_token');
  }
  return data;
}

export function useAuth() {
  const [isAuthenticated, setIsAuthenticated] = useState(
    () => _idToken !== null && Date.now() < _expiresAt
  );
  const [error, setError] = useState(null);

  // Periodically check expiry so we flip to unauthenticated when the token
  // lapses instead of waiting for the next API call to fail.
  useEffect(() => {
    const t = setInterval(() => {
      if (_idToken && Date.now() >= _expiresAt) {
        _idToken = null;
        _expiresAt = 0;
        setIsAuthenticated(false);
      }
    }, 30_000);
    return () => clearInterval(t);
  }, []);

  const login = useCallback(() => {
    if (!cognitoConfigured()) {
      setError('Cognito is not configured. Set VITE_COGNITO_* env vars.');
      return;
    }
    window.location.href = buildLoginUrl();
  }, []);

  const logout = useCallback(() => {
    _idToken = null;
    _expiresAt = 0;
    setIsAuthenticated(false);
    if (cognitoConfigured()) {
      window.location.href = buildLogoutUrl();
    }
  }, []);

  const handleCallback = useCallback(async (code) => {
    setError(null);
    try {
      const data = await exchangeCodeForToken(code);
      _idToken = data.id_token;
      // `expires_in` is seconds from now. Subtract 60s as a clock-skew guard.
      const expiresInMs = (Number(data.expires_in || 3600) - 60) * 1000;
      _expiresAt = Date.now() + Math.max(expiresInMs, 60_000);
      setIsAuthenticated(true);
      return true;
    } catch (err) {
      setError(err.message || String(err));
      return false;
    }
  }, []);

  return {
    isAuthenticated,
    error,
    login,
    logout,
    handleCallback,
    configured: cognitoConfigured(),
  };
}

/**
 * Synchronous accessor for the in-memory ID token. Used by the API client to
 * stamp `Authorization: Bearer {token}` on outgoing requests without making
 * the API client a React hook consumer.
 */
export function getIdToken() {
  if (!_idToken || Date.now() >= _expiresAt) return null;
  return _idToken;
}
