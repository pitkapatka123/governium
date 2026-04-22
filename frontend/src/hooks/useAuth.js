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
//   - Cross-component auth state propagation via React 18
//     `useSyncExternalStore`. Module-level `_listeners` set is notified on
//     every `_idToken` mutation, so sibling components that call `useAuth()`
//     independently all observe the same authentication state (previous
//     design had each hook create its own `useState` snapshot, so sibling
//     components never saw login/logout from each other).
//   - User-visible error strings come from a whitelist (`AUTH_ERROR_STRINGS`)
//     so a reflected Cognito error cannot phish the user with attacker-
//     controlled prose. React text interpolation already escapes HTML, but
//     the attacker could still smuggle a plausible "Call 1-800-SCAM" message
//     into the view. The whitelist closes that.
//
// Compliance context:
//   - #80 (Session Cookies): Cognito Hosted UI issues HttpOnly session
//     cookies in its own domain; our SPA never touches them.
//   - #65 (CORS): API Gateway will be configured to accept governium.ai.
//   - #79 (CSP): the Cognito auth domain must be in `connect-src` for both
//     the token exchange and the JWKS fetch. The exact domain is templated
//     into the CSP at build time via the `csp-prod-only` Vite plugin.
//
// Configuration comes from Vite env vars compiled into the bundle. Nothing
// here is secret — the Cognito public client has no client secret when the
// SPA application type is "Public client". See `frontend/.env.example`.
//
// TODO: token refresh. A browser refresh today clears the in-memory token
// and sends the user back through the Hosted UI. The long-term answer is a
// backend `/auth/refresh` endpoint that exchanges a refresh token from an
// HttpOnly cookie and returns a new ID token. Phase 5.
import { useCallback, useEffect, useState, useSyncExternalStore } from 'react';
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

// --- External store (useSyncExternalStore) -------------------------------
//
// Every component that calls `useAuth()` subscribes through
// `useSyncExternalStore`, so a login / logout / token expiry in one part
// of the tree triggers a re-render in every consumer. Without this, each
// hook instance owned its own `useState(isAuthenticated)` initialised from
// `_idToken` at mount time, and sibling components stayed stale forever.
//
// The listener set is populated by React itself via the subscribe callback
// passed to `useSyncExternalStore`; we never call these callbacks ourselves
// except via `_notifyAuthChange` after mutating `_idToken` / `_expiresAt`.
const _listeners = new Set();

function _notifyAuthChange() {
  // Snapshot the set before iterating in case a listener unsubscribes
  // synchronously during notification (React can batch these).
  for (const listener of Array.from(_listeners)) {
    try {
      listener();
    } catch {
      // Listener errors must not break the notification loop for the
      // other subscribers. React owns these callbacks; if one throws,
      // the framework will surface it the next time the component
      // commits.
    }
  }
}

function _subscribeAuth(listener) {
  _listeners.add(listener);
  return () => {
    _listeners.delete(listener);
  };
}

// P2-C2: the session validity check used to rely on the invariant
// `_idToken !== null && Date.now() < _expiresAt`, which only worked
// because `_expiresAt = 0` makes the comparison false. Wrap in a named
// helper so the invariant is obvious and `_expiresAt > 0` is explicit.
function _isSessionValid() {
  return _idToken !== null && _expiresAt > 0 && Date.now() < _expiresAt;
}

function _getAuthSnapshot() {
  return _isSessionValid();
}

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
  // Clear subscribers too so a test that leaks a listener from the
  // previous run doesn't see phantom notifications.
  _listeners.clear();
}

// Test-only accessor for `_isSessionValid` so the unit test can pin the
// invariant without touching module internals.
export function __isSessionValidForTests() {
  return _isSessionValid();
}

function redirectUri() {
  // OAuth 2.0 RFC 6749 §3.1.2 forbids fragments in redirect_uri, and
  // AWS Cognito's callback_urls allowlist does not accept URIs with `#`.
  // So we send `/callback` (no fragment) and the tiny bootstrap script
  // in index.html converts `/callback?...` → `/#/callback?...` before
  // React mounts, so HashRouter can still route to Callback.jsx.
  return `${window.location.origin}/callback`;
}

function cognitoConfigured() {
  return Boolean(USER_POOL_ID && CLIENT_ID && DOMAIN);
}

// --- Error-string whitelist (S11) -----------------------------------------
//
// The raw error messages that come back from `fetch` / `jose` / Cognito are
// attacker-adjacent — a malicious IdP or a forged token exchange response
// could set the message to arbitrary prose ("Call 1-800-SCAM to recover your
// account"). React's text interpolation escapes HTML so there is no XSS,
// but a phishing lure rendered verbatim in the Login / Callback UI is still
// bad UX and arguably a compliance issue. We map every error we set into
// user-state through a fixed whitelist and log the raw original to
// `console.warn` for developer debugging only.
//
// Keys are i18n-ready — when we ship a proper message catalogue the left
// column becomes the message key.
export const AUTH_ERROR_STRINGS = {
  invalid_grant: 'Sign-in link expired. Please try again.',
  access_denied: 'Sign-in was denied.',
  server_error: 'Authentication server unavailable. Please try again later.',
  temporarily_unavailable: 'Authentication temporarily unavailable.',
  state_mismatch: 'Sign-in integrity check failed. Please try again.',
  nonce_mismatch: 'Sign-in replay check failed. Please try again.',
  token_validation_failed: 'Sign-in token validation failed. Please try again.',
  token_expired: 'Sign-in token already expired. Please try again.',
  missing_code_or_state: 'Sign-in link is incomplete. Please try again.',
  token_exchange_failed: 'Could not complete sign-in. Please try again.',
  not_configured: 'Sign-in is not configured for this deployment.',
  unknown: 'Sign-in failed. Please try again.',
};

// Keyword map used to detect an error key inside a free-form Error.message
// without trusting the text itself. The detection is defensive — if none of
// the keywords match we fall back to `unknown`.
const _ERROR_KEYWORDS = [
  ['invalid_grant', ['invalid_grant', 'invalid grant']],
  ['access_denied', ['access_denied', 'access denied']],
  ['server_error', ['server_error', 'server error']],
  ['temporarily_unavailable', ['temporarily_unavailable', 'temporarily unavailable']],
  ['state_mismatch', ['state_mismatch', 'state mismatch', 'csrf']],
  ['nonce_mismatch', ['nonce_mismatch', 'nonce mismatch', 'replay', 'nonce']],
  ['token_expired', ['token expired', 'already expired', 'expired']],
  ['missing_code_or_state', ['missing authorization code', 'missing code', 'missing nonce']],
  ['token_exchange_failed', ['token exchange', 'pkce verifier missing', 'missing id_token']],
  ['token_validation_failed', ['token_use', 'signature verification', 'jwt', 'validation']],
  ['not_configured', ['cognito is not configured', 'not configured']],
];

export function mapAuthError(err) {
  // Accept a raw key directly (useful when we know the error code).
  if (typeof err === 'string' && AUTH_ERROR_STRINGS[err]) {
    return AUTH_ERROR_STRINGS[err];
  }
  let text = '';
  if (typeof err === 'string') {
    text = err;
  } else if (err && typeof err.message === 'string') {
    text = err.message;
  }
  if (text) {
    const lower = text.toLowerCase();
    for (const [key, keywords] of _ERROR_KEYWORDS) {
      for (const keyword of keywords) {
        if (lower.includes(keyword)) {
          return AUTH_ERROR_STRINGS[key];
        }
      }
    }
  }
  return AUTH_ERROR_STRINGS.unknown;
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
    scope: 'openid email profile',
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
    // Note: we deliberately do NOT surface the raw Cognito error body to
    // the user. The text is logged for developer debugging only; the
    // user-visible message is routed through `mapAuthError`.
    const text = await response.text().catch(() => '');
    if (text) {
      // eslint-disable-next-line no-console
      console.warn('[useAuth] token_exchange raw error:', text);
    }
    throw new Error(`token_exchange_failed (${response.status})`);
  }
  const data = await response.json();
  if (!data.id_token) {
    throw new Error('token_exchange_failed: missing id_token');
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
  const isAuthenticated = useSyncExternalStore(
    _subscribeAuth,
    _getAuthSnapshot,
    _getAuthSnapshot // SSR snapshot; not used, but required for React 18.
  );
  const [error, setError] = useState(null);

  // Periodically check expiry so we flip to unauthenticated when the token
  // lapses instead of waiting for the next API call to fail. Notifying all
  // subscribers is critical — otherwise sibling components would keep
  // rendering as "authenticated" until their own re-render.
  useEffect(() => {
    const t = setInterval(() => {
      if (_idToken && Date.now() >= _expiresAt) {
        _idToken = null;
        _expiresAt = 0;
        _notifyAuthChange();
      }
    }, 30_000);
    return () => clearInterval(t);
  }, []);

  const login = useCallback(async () => {
    if (!cognitoConfigured()) {
      setError(AUTH_ERROR_STRINGS.not_configured);
      return;
    }
    try {
      const url = await buildLoginUrl();
      window.location.href = url;
    } catch (err) {
      // eslint-disable-next-line no-console
      console.warn('[useAuth] login raw error:', err);
      setError(mapAuthError(err));
    }
  }, []);

  const logout = useCallback(() => {
    _idToken = null;
    _expiresAt = 0;
    clearAllAuthStorage();
    _notifyAuthChange();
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
   *   8. On ANY validation failure: in-memory token is cleared, all
   *      transient auth storage is wiped (including `governium_auth_nonce`
   *      — see N1), and `isAuthenticated` is NOT flipped to true.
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
          `token_validation_failed: expected id_token, got token_use=${payload.token_use}`
        );
      }
      if (payload.nonce !== storedNonce) {
        throw new Error('nonce_mismatch — possible replay attack');
      }
      if (!payload.exp || payload.exp * 1000 <= Date.now()) {
        throw new Error('token_expired: token already expired');
      }

      _idToken = data.id_token;
      _expiresAt = payload.exp * 1000;
      // One-shot nonce: remove after successful validation.
      sessionStorage.removeItem('governium_auth_nonce');
      _notifyAuthChange();
      return true;
    } catch (err) {
      // Failure invariant: never keep a partially-accepted token, and
      // never leave transient auth storage behind. N1: the previous
      // implementation cleared `_idToken` and `_expiresAt` on failure but
      // did not clear `governium_auth_nonce`, so a retry would inherit the
      // stale nonce from the previous attempt.
      _idToken = null;
      _expiresAt = 0;
      clearAllAuthStorage();
      // Log raw error for developer debugging, surface whitelisted string
      // to the user (S11).
      // eslint-disable-next-line no-console
      console.warn('[useAuth] handleCallback raw error:', err);
      setError(mapAuthError(err));
      _notifyAuthChange();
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
  if (!_isSessionValid()) return null;
  return _idToken;
}
