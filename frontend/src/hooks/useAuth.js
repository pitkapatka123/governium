// useAuth.js — Cognito Hosted UI sign-in using Authorization Code with PKCE.
//
// Security posture (what this module actually enforces):
//   - Authorization Code with PKCE (RFC 7636). `code_verifier` is 32 random
//     bytes from `crypto.getRandomValues`, base64url-encoded to 43 chars.
//     `code_challenge` = base64url(SHA-256(verifier)), `S256` method only.
//   - Anti-CSRF via `state` parameter (RFC 6749 §10.12). `state` is a
//     `crypto.randomUUID()` stored in `sessionStorage` before redirect and
//     validated by `Callback.jsx` on return; mismatch aborts the flow.
//   - OIDC nonce replay protection (OIDC Core §3.1.2.1). `nonce` is a
//     `crypto.randomUUID()` stored in `sessionStorage`, echoed through
//     Cognito into the ID token, and asserted to match on callback.
//   - JWT signature + claim validation via `jose.jwtVerify` against the
//     Cognito JWKS (remote, cached). We pin `algorithms: ['RS256']` which
//     rejects `alg=none` and the classic HS256-downgrade confusion attack.
//     We also assert `iss`, `aud`, `exp`, `token_use === 'id'`, and nonce
//     equality before flipping `isAuthenticated` to true.
//   - ID token stored in memory only (module-level `_idToken`). PKCE
//     verifier, state, and nonce live in `sessionStorage` — they are
//     short-lived challenges, not bearer credentials, so an XSS that reads
//     them mid-flow gains nothing that a concurrent XSS couldn't do via the
//     in-flight redirect. We never persist the ID token itself.
//
// Compliance context:
//   - #80 (Session Cookies): Cognito Hosted UI issues HttpOnly session
//     cookies in its own domain; our SPA never touches them.
//   - #65 (CORS): API Gateway will be configured to accept governium.ai.
//   - #79 (CSP): the Hosted UI origin
//     (`https://*.auth.eu-central-1.amazoncognito.com`) must be in
//     `connect-src` for both the token exchange and the JWKS fetch.
//
// Configuration comes from Vite env vars compiled into the bundle. Nothing
// here is secret — the Cognito public client has no client secret when the
// SPA application type is "Public client". See `frontend/.env.example`.
//
// TODO: token refresh. A browser refresh today clears the in-memory token
// and sends the user back through the Hosted UI. The long-term answer is a
// backend `/auth/refresh` endpoint that exchanges a refresh token from an
// HttpOnly cookie and returns a new ID token. Phase 5.
import { useCallback, useEffect, useState } from 'react';
import { createRemoteJWKSet, jwtVerify } from 'jose';

const USER_POOL_ID = import.meta.env.VITE_COGNITO_USER_POOL_ID || '';
const CLIENT_ID = import.meta.env.VITE_COGNITO_CLIENT_ID || '';
const DOMAIN = import.meta.env.VITE_COGNITO_DOMAIN || '';
const REGION = import.meta.env.VITE_COGNITO_REGION || 'eu-central-1';

// Module-level in-memory token store. Deliberately NOT in React state —
// multiple hook instances share one token, and we do not want the token
// to survive component unmount/remount via a persistence layer.
let _idToken = null;
let _expiresAt = 0;

// Lazy-initialised remote JWKS. `createRemoteJWKSet` returns a function that
// caches the key set and rotates on `kid` misses, which is what we want: one
// fetch on first login, reused on every subsequent validation.
let _jwks = null;
function getJwks() {
  if (!_jwks) {
    if (!USER_POOL_ID) {
      throw new Error('Cognito USER_POOL_ID not configured — cannot validate JWT');
    }
    const url = new URL(
      `https://cognito-idp.${REGION}.amazonaws.com/${USER_POOL_ID}/.well-known/jwks.json`
    );
    _jwks = createRemoteJWKSet(url);
  }
  return _jwks;
}

// Test-only hook: exported so `useAuth.test.js` can reset module state
// between tests. NOT imported by any production code path.
export function __resetAuthForTests() {
  _idToken = null;
  _expiresAt = 0;
  _jwks = null;
}

function redirectUri() {
  // `window.location.origin` avoids hardcoding the env. For the HashRouter
  // we use, `/callback` is handled by the `Callback.jsx` component mounted
  // at the `#/callback` hash route.
  return `${window.location.origin}/#/callback`;
}

function cognitoConfigured() {
  return Boolean(USER_POOL_ID && CLIENT_ID && DOMAIN);
}

// --- PKCE primitives (RFC 7636) -------------------------------------------

function base64urlEncode(bytes) {
  let bin = '';
  for (let i = 0; i < bytes.length; i++) {
    bin += String.fromCharCode(bytes[i]);
  }
  return btoa(bin)
    .replace(/\+/g, '-')
    .replace(/\//g, '_')
    .replace(/=/g, '');
}

export function generateCodeVerifier() {
  const bytes = new Uint8Array(32);
  crypto.getRandomValues(bytes);
  return base64urlEncode(bytes);
}

export async function deriveCodeChallenge(verifier) {
  const bytes = new TextEncoder().encode(verifier);
  const hash = await crypto.subtle.digest('SHA-256', bytes);
  return base64urlEncode(new Uint8Array(hash));
}

function requireRandomUuid() {
  // `crypto.randomUUID` is standard on all targeted browsers (evergreen
  // Chromium/Firefox/Safari). We refuse to silently fall back to Math.random
  // because that would degrade the state+nonce entropy below RFC 6749's
  // "sufficiently random" requirement.
  if (typeof crypto === 'undefined' || typeof crypto.randomUUID !== 'function') {
    throw new Error(
      'crypto.randomUUID is unavailable — cannot generate secure state/nonce'
    );
  }
  return crypto.randomUUID();
}

// --- Login URL builder ----------------------------------------------------

export async function buildLoginUrl() {
  if (!cognitoConfigured()) {
    throw new Error('Cognito is not configured. Set VITE_COGNITO_* env vars.');
  }
  const state = requireRandomUuid();
  const nonce = requireRandomUuid();
  const verifier = generateCodeVerifier();
  const challenge = await deriveCodeChallenge(verifier);

  // Stash anti-CSRF + anti-replay values BEFORE redirect.
  // The verifier is keyed by `state` so an interleaved login (two tabs)
  // can't steal the wrong verifier on return.
  sessionStorage.setItem('governium_auth_state', state);
  sessionStorage.setItem('governium_auth_nonce', nonce);
  sessionStorage.setItem(`governium_pkce_verifier_${state}`, verifier);

  const params = new URLSearchParams({
    client_id: CLIENT_ID,
    response_type: 'code',
    scope: 'openid email',
    redirect_uri: redirectUri(),
    state,
    nonce,
    code_challenge: challenge,
    code_challenge_method: 'S256',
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

// --- Token exchange -------------------------------------------------------

async function exchangeCodeForToken(code, state) {
  if (!cognitoConfigured()) {
    throw new Error('Cognito is not configured. Set VITE_COGNITO_* env vars.');
  }
  const verifierKey = `governium_pkce_verifier_${state}`;
  const verifier = sessionStorage.getItem(verifierKey);
  if (!verifier) {
    throw new Error('PKCE verifier missing — cannot complete token exchange');
  }
  const body = new URLSearchParams({
    grant_type: 'authorization_code',
    client_id: CLIENT_ID,
    code,
    redirect_uri: redirectUri(),
    code_verifier: verifier,
  });
  const response = await fetch(`https://${DOMAIN}/oauth2/token`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: body.toString(),
  });
  // Always clear the one-shot verifier, even on failure.
  sessionStorage.removeItem(verifierKey);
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

function clearAllAuthStorage() {
  // Clear all governium_auth_* and governium_pkce_verifier_* keys. We
  // enumerate rather than hardcode because PKCE verifiers are keyed by the
  // random `state` value — there's no fixed list to remove.
  try {
    const keys = [];
    for (let i = 0; i < sessionStorage.length; i++) {
      const k = sessionStorage.key(i);
      if (
        k &&
        (k === 'governium_auth_state' ||
          k === 'governium_auth_nonce' ||
          k.startsWith('governium_pkce_verifier_'))
      ) {
        keys.push(k);
      }
    }
    for (const k of keys) sessionStorage.removeItem(k);
  } catch {
    // sessionStorage can throw in private mode; swallow.
  }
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

  const login = useCallback(async () => {
    if (!cognitoConfigured()) {
      setError('Cognito is not configured. Set VITE_COGNITO_* env vars.');
      return;
    }
    try {
      const url = await buildLoginUrl();
      window.location.href = url;
    } catch (err) {
      setError(err.message || String(err));
    }
  }, []);

  const logout = useCallback(() => {
    _idToken = null;
    _expiresAt = 0;
    clearAllAuthStorage();
    setIsAuthenticated(false);
    if (cognitoConfigured()) {
      window.location.href = buildLogoutUrl();
    }
  }, []);

  /**
   * Complete the OAuth authorization-code callback.
   *
   * Validation invariants enforced here (P0 security):
   *   1. State has already been matched by `Callback.jsx` BEFORE this call.
   *      We still read it here because it keys the PKCE verifier lookup.
   *   2. Token exchange uses the PKCE verifier stashed under the state key.
   *   3. The returned ID token is verified with `jose.jwtVerify` against
   *      the Cognito JWKS, pinning `algorithms: ['RS256']` (rejects
   *      `alg=none` and HS256 downgrade), `issuer`, and `audience`.
   *   4. `token_use === 'id'` — refuses an access token substituted for
   *      an ID token.
   *   5. `payload.nonce === storedNonce` — blocks replay of a pre-recorded
   *      ID token from a prior session.
   *   6. `payload.exp * 1000 > Date.now()` — jose already enforces this,
   *      we re-assert as explicit defense-in-depth and to surface a clear
   *      error message.
   *   7. `_expiresAt` is taken from `payload.exp * 1000`, NOT from
   *      `data.expires_in`, because `exp` is signed by Cognito and
   *      `expires_in` is untrusted metadata.
   *   8. On ANY validation failure: in-memory token is cleared, error is
   *      set, and `isAuthenticated` is NOT flipped to true.
   */
  const handleCallback = useCallback(async (code, state) => {
    setError(null);
    try {
      if (!code || !state) {
        throw new Error('Missing authorization code or state');
      }
      const storedNonce = sessionStorage.getItem('governium_auth_nonce');
      if (!storedNonce) {
        throw new Error('Missing nonce — possible replay or expired session');
      }
      const data = await exchangeCodeForToken(code, state);

      const { payload } = await jwtVerify(data.id_token, getJwks(), {
        issuer: `https://cognito-idp.${REGION}.amazonaws.com/${USER_POOL_ID}`,
        audience: CLIENT_ID,
        algorithms: ['RS256'],
      });

      if (payload.token_use !== 'id') {
        throw new Error(
          `Expected id_token, got token_use=${payload.token_use}`
        );
      }
      if (payload.nonce !== storedNonce) {
        throw new Error('Nonce mismatch — possible replay attack');
      }
      if (!payload.exp || payload.exp * 1000 <= Date.now()) {
        throw new Error('Token already expired');
      }

      _idToken = data.id_token;
      _expiresAt = payload.exp * 1000;
      // One-shot nonce: remove after successful validation.
      sessionStorage.removeItem('governium_auth_nonce');
      setIsAuthenticated(true);
      return true;
    } catch (err) {
      // Failure invariant: never keep a partially-accepted token.
      _idToken = null;
      _expiresAt = 0;
      setError(err.message || String(err));
      setIsAuthenticated(false);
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
