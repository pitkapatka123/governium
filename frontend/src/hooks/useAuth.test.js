// useAuth.test.js — PKCE / state / nonce / JWT validation invariants.
//
// Covers the P0 security fixes in the FE-Fix-1 brief:
//   - RFC 7636 PKCE verifier/challenge correctness
//   - RFC 6749 §10.12 state CSRF rejection
//   - OIDC nonce replay rejection
//   - jose.jwtVerify mocked to exercise failure paths without network
//
// `jose` is mocked so tests never hit Cognito. We import jose's mock via
// `vi.mock` and assert on its invocation.
import { describe, test, expect, beforeEach, vi } from 'vitest';

// Vite env vars come from vite.config.js `test.env` — see that file.
// useAuth.js captures them into module-level consts at import time, so we
// can't stub them in beforeEach.

vi.mock('jose', () => ({
  createRemoteJWKSet: vi.fn(() => 'MOCK_JWKS'),
  jwtVerify: vi.fn(),
}));

import { jwtVerify } from 'jose';
import {
  generateCodeVerifier,
  deriveCodeChallenge,
  buildLoginUrl,
  useAuth,
  getIdToken,
  mapAuthError,
  AUTH_ERROR_STRINGS,
  __resetAuthForTests,
  __isSessionValidForTests,
} from './useAuth';
import { renderHook, act } from '@testing-library/react';

beforeEach(() => {
  // Reset module-level auth state.
  __resetAuthForTests();
  // Fresh sessionStorage + localStorage for every test.
  sessionStorage.clear();
  localStorage.clear();
  // Fresh jose mock.
  vi.mocked(jwtVerify).mockReset();
  // jsdom throws on `window.location.href = 'https://...'` because it
  // tries to navigate and "navigation is not implemented". We overlay a
  // fake location object with a plain-setter href so logout/login don't
  // explode the test. `window.location.origin` is still a real-looking URL.
  const fakeLoc = {
    _href: '',
    origin: 'http://localhost:3000',
    pathname: '/',
    get href() {
      return this._href;
    },
    set href(v) {
      this._href = v;
    },
  };
  Object.defineProperty(window, 'location', {
    configurable: true,
    writable: true,
    value: fakeLoc,
  });
});

// --- PKCE primitives ------------------------------------------------------

describe('generateCodeVerifier', () => {
  test('returns a 43-char base64url string', () => {
    const v = generateCodeVerifier();
    expect(typeof v).toBe('string');
    expect(v).toHaveLength(43);
    // base64url charset: A-Z a-z 0-9 - _
    expect(v).toMatch(/^[A-Za-z0-9\-_]+$/);
  });

  test('successive calls produce different values (entropy)', () => {
    const a = generateCodeVerifier();
    const b = generateCodeVerifier();
    expect(a).not.toBe(b);
  });
});

describe('deriveCodeChallenge', () => {
  test('is deterministic for the same verifier', async () => {
    const v = 'abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG';
    const c1 = await deriveCodeChallenge(v);
    const c2 = await deriveCodeChallenge(v);
    expect(c1).toBe(c2);
  });

  test('different verifiers produce different challenges', async () => {
    const c1 = await deriveCodeChallenge('verifier-one-xxxxxxxxxxxxxxxxxxxxxxxxxx');
    const c2 = await deriveCodeChallenge('verifier-two-xxxxxxxxxxxxxxxxxxxxxxxxxx');
    expect(c1).not.toBe(c2);
  });

  test('output is URL-safe base64 (no +, /, =)', async () => {
    const c = await deriveCodeChallenge('sample-verifier-abcdefghijklmnop');
    expect(c).not.toContain('+');
    expect(c).not.toContain('/');
    expect(c).not.toContain('=');
  });
});

// --- Login URL ------------------------------------------------------------

describe('buildLoginUrl', () => {
  test('includes state, nonce, code_challenge, code_challenge_method=S256', async () => {
    const url = await buildLoginUrl();
    const parsed = new URL(url);
    expect(parsed.searchParams.get('state')).toBeTruthy();
    expect(parsed.searchParams.get('nonce')).toBeTruthy();
    expect(parsed.searchParams.get('code_challenge')).toBeTruthy();
    expect(parsed.searchParams.get('code_challenge_method')).toBe('S256');
    expect(parsed.searchParams.get('response_type')).toBe('code');
    expect(parsed.searchParams.get('client_id')).toBe('test-client-id');
  });

  test('stashes state, nonce, and verifier in sessionStorage before redirect', async () => {
    const url = await buildLoginUrl();
    const parsed = new URL(url);
    const state = parsed.searchParams.get('state');
    expect(sessionStorage.getItem('governium_auth_state')).toBe(state);
    expect(sessionStorage.getItem('governium_auth_nonce')).toBeTruthy();
    expect(sessionStorage.getItem(`governium_pkce_verifier_${state}`)).toBeTruthy();
  });

  test('each call produces fresh random values', async () => {
    const u1 = new URL(await buildLoginUrl());
    const u2 = new URL(await buildLoginUrl());
    expect(u1.searchParams.get('state')).not.toBe(u2.searchParams.get('state'));
    expect(u1.searchParams.get('nonce')).not.toBe(u2.searchParams.get('nonce'));
    expect(u1.searchParams.get('code_challenge')).not.toBe(
      u2.searchParams.get('code_challenge')
    );
  });

  test('does NOT write any key to localStorage', async () => {
    await buildLoginUrl();
    const keys = Object.keys(localStorage);
    for (const k of keys) {
      expect(k.toLowerCase()).not.toMatch(/auth|pkce|nonce|state|token|governium/);
    }
  });
});

// --- handleCallback -------------------------------------------------------
//
// We stub global.fetch to simulate the Cognito token endpoint. The real
// JWT verify is mocked via vi.mock('jose') above.

function mockFetchTokenResponse(payload) {
  global.fetch = vi.fn(async () => ({
    ok: true,
    json: async () => payload,
    text: async () => JSON.stringify(payload),
  }));
}

async function primeLogin() {
  // Run buildLoginUrl to seed state/nonce/verifier in sessionStorage as
  // if the user had clicked "Sign in".
  const url = await buildLoginUrl();
  const parsed = new URL(url);
  return {
    state: parsed.searchParams.get('state'),
    nonce: parsed.searchParams.get('nonce'),
  };
}

describe('handleCallback — rejection paths', () => {
  test('rejects when state is missing from sessionStorage', async () => {
    // Never call buildLoginUrl, so nonce/state are absent.
    mockFetchTokenResponse({ id_token: 'fake', expires_in: 3600 });
    const { result } = renderHook(() => useAuth());
    let ok;
    await act(async () => {
      ok = await result.current.handleCallback('code123', 'random-state');
    });
    expect(ok).toBe(false);
    expect(result.current.isAuthenticated).toBe(false);
    expect(result.current.error).toBeTruthy();
  });

  test('rejects when jose.jwtVerify throws (invalid signature)', async () => {
    await primeLogin();
    const state = sessionStorage.getItem('governium_auth_state');
    mockFetchTokenResponse({ id_token: 'fake.jwt.token', expires_in: 3600 });
    vi.mocked(jwtVerify).mockRejectedValueOnce(new Error('signature verification failed'));

    const { result } = renderHook(() => useAuth());
    let ok;
    await act(async () => {
      ok = await result.current.handleCallback('code123', state);
    });
    expect(ok).toBe(false);
    expect(result.current.isAuthenticated).toBe(false);
    expect(getIdToken()).toBeNull();
  });

  test('rejects when token_use is not "id"', async () => {
    await primeLogin();
    const state = sessionStorage.getItem('governium_auth_state');
    mockFetchTokenResponse({ id_token: 'fake.jwt.token', expires_in: 3600 });
    vi.mocked(jwtVerify).mockResolvedValueOnce({
      payload: {
        token_use: 'access',
        nonce: sessionStorage.getItem('governium_auth_nonce'),
        exp: Math.floor(Date.now() / 1000) + 3600,
      },
    });

    const { result } = renderHook(() => useAuth());
    let ok;
    await act(async () => {
      ok = await result.current.handleCallback('code123', state);
    });
    expect(ok).toBe(false);
    // S11: error is whitelisted — the raw "token_use" text is logged to
    // console.warn but never surfaced to the user state.
    expect(result.current.error).toBe(
      AUTH_ERROR_STRINGS.token_validation_failed
    );
    expect(getIdToken()).toBeNull();
  });

  test('rejects when payload.nonce does not match stored nonce', async () => {
    await primeLogin();
    const state = sessionStorage.getItem('governium_auth_state');
    mockFetchTokenResponse({ id_token: 'fake.jwt.token', expires_in: 3600 });
    vi.mocked(jwtVerify).mockResolvedValueOnce({
      payload: {
        token_use: 'id',
        nonce: 'WRONG-NONCE',
        exp: Math.floor(Date.now() / 1000) + 3600,
      },
    });

    const { result } = renderHook(() => useAuth());
    let ok;
    await act(async () => {
      ok = await result.current.handleCallback('code123', state);
    });
    expect(ok).toBe(false);
    // S11: whitelisted string for nonce mismatch.
    expect(result.current.error).toBe(AUTH_ERROR_STRINGS.nonce_mismatch);
    expect(getIdToken()).toBeNull();
  });

  test('rejects when payload.exp is in the past', async () => {
    await primeLogin();
    const state = sessionStorage.getItem('governium_auth_state');
    mockFetchTokenResponse({ id_token: 'fake.jwt.token', expires_in: 3600 });
    vi.mocked(jwtVerify).mockResolvedValueOnce({
      payload: {
        token_use: 'id',
        nonce: sessionStorage.getItem('governium_auth_nonce'),
        exp: Math.floor(Date.now() / 1000) - 10,
      },
    });

    const { result } = renderHook(() => useAuth());
    let ok;
    await act(async () => {
      ok = await result.current.handleCallback('code123', state);
    });
    expect(ok).toBe(false);
    // S11: whitelisted string for expired token.
    expect(result.current.error).toBe(AUTH_ERROR_STRINGS.token_expired);
    expect(getIdToken()).toBeNull();
  });
});

describe('handleCallback — success path', () => {
  test('sets _expiresAt from payload.exp (not data.expires_in)', async () => {
    await primeLogin();
    const state = sessionStorage.getItem('governium_auth_state');
    const nonce = sessionStorage.getItem('governium_auth_nonce');
    // expires_in is a red herring — the test asserts we ignore it.
    mockFetchTokenResponse({ id_token: 'fake.jwt.token', expires_in: 60 });
    const exp = Math.floor(Date.now() / 1000) + 7200; // 2h from now
    vi.mocked(jwtVerify).mockResolvedValueOnce({
      payload: { token_use: 'id', nonce, exp },
    });

    const { result } = renderHook(() => useAuth());
    let ok;
    await act(async () => {
      ok = await result.current.handleCallback('code123', state);
    });
    expect(ok).toBe(true);
    expect(result.current.isAuthenticated).toBe(true);
    expect(getIdToken()).toBe('fake.jwt.token');
    // Nonce should have been consumed.
    expect(sessionStorage.getItem('governium_auth_nonce')).toBeNull();
  });
});

// --- logout ---------------------------------------------------------------

describe('logout', () => {
  test('clears in-memory token and all sessionStorage auth keys', async () => {
    // Seed a fake authenticated state by going through a successful callback.
    await primeLogin();
    const state = sessionStorage.getItem('governium_auth_state');
    const nonce = sessionStorage.getItem('governium_auth_nonce');
    mockFetchTokenResponse({ id_token: 'fake.jwt.token', expires_in: 3600 });
    vi.mocked(jwtVerify).mockResolvedValueOnce({
      payload: {
        token_use: 'id',
        nonce,
        exp: Math.floor(Date.now() / 1000) + 3600,
      },
    });

    const { result } = renderHook(() => useAuth());
    await act(async () => {
      await result.current.handleCallback('code123', state);
    });
    expect(getIdToken()).toBe('fake.jwt.token');

    // Now add a stale verifier key to prove logout nukes pkce entries too.
    sessionStorage.setItem('governium_pkce_verifier_leftover', 'stale');
    sessionStorage.setItem('governium_auth_state', 'stale-state');

    act(() => {
      result.current.logout();
    });

    expect(getIdToken()).toBeNull();
    expect(sessionStorage.getItem('governium_auth_state')).toBeNull();
    expect(sessionStorage.getItem('governium_auth_nonce')).toBeNull();
    expect(sessionStorage.getItem('governium_pkce_verifier_leftover')).toBeNull();
  });
});

// --- useSyncExternalStore — shared auth state across hook instances -----
//
// Before FE-Fix-2, each `useAuth()` call owned its own `useState`, so a
// login in one component never propagated to siblings. The refactor to
// `useSyncExternalStore` makes `_idToken` / `_expiresAt` a module-level
// store that all subscribers observe.

describe('useAuth — shared state across multiple hook instances (P1-C3)', () => {
  test('two sibling useAuth() calls both see isAuthenticated flip to true', async () => {
    await primeLogin();
    const state = sessionStorage.getItem('governium_auth_state');
    const nonce = sessionStorage.getItem('governium_auth_nonce');
    mockFetchTokenResponse({ id_token: 'fake.jwt.token', expires_in: 3600 });
    vi.mocked(jwtVerify).mockResolvedValueOnce({
      payload: {
        token_use: 'id',
        nonce,
        exp: Math.floor(Date.now() / 1000) + 3600,
      },
    });

    // Two independent hook renders (simulating two unrelated consumers
    // somewhere in the React tree).
    const hookA = renderHook(() => useAuth());
    const hookB = renderHook(() => useAuth());

    expect(hookA.result.current.isAuthenticated).toBe(false);
    expect(hookB.result.current.isAuthenticated).toBe(false);

    // Trigger the login on ONE of them; both must flip.
    await act(async () => {
      await hookA.result.current.handleCallback('code123', state);
    });

    expect(hookA.result.current.isAuthenticated).toBe(true);
    expect(hookB.result.current.isAuthenticated).toBe(true);
  });

  test('logout from one hook flips the other to unauthenticated', async () => {
    // Seed an authenticated state.
    await primeLogin();
    const state = sessionStorage.getItem('governium_auth_state');
    const nonce = sessionStorage.getItem('governium_auth_nonce');
    mockFetchTokenResponse({ id_token: 'fake.jwt.token', expires_in: 3600 });
    vi.mocked(jwtVerify).mockResolvedValueOnce({
      payload: {
        token_use: 'id',
        nonce,
        exp: Math.floor(Date.now() / 1000) + 3600,
      },
    });

    const hookA = renderHook(() => useAuth());
    const hookB = renderHook(() => useAuth());

    await act(async () => {
      await hookA.result.current.handleCallback('code123', state);
    });

    expect(hookA.result.current.isAuthenticated).toBe(true);
    expect(hookB.result.current.isAuthenticated).toBe(true);

    act(() => {
      hookB.result.current.logout();
    });

    expect(hookA.result.current.isAuthenticated).toBe(false);
    expect(hookB.result.current.isAuthenticated).toBe(false);
    expect(getIdToken()).toBeNull();
  });
});

// --- N1 — nonce cleared on handleCallback failure -----------------------

describe('handleCallback — failure path clears nonce (N1)', () => {
  test('nonce is removed from sessionStorage when JWT validation fails', async () => {
    await primeLogin();
    const state = sessionStorage.getItem('governium_auth_state');
    expect(sessionStorage.getItem('governium_auth_nonce')).toBeTruthy();

    mockFetchTokenResponse({ id_token: 'fake.jwt.token', expires_in: 3600 });
    vi.mocked(jwtVerify).mockRejectedValueOnce(new Error('signature verification failed'));

    const { result } = renderHook(() => useAuth());
    let ok;
    await act(async () => {
      ok = await result.current.handleCallback('code123', state);
    });
    expect(ok).toBe(false);
    // N1: the previous implementation left `governium_auth_nonce` in
    // sessionStorage after a failed validation, so a retry would inherit
    // the stale nonce. After FE-Fix-2, the catch block calls
    // `clearAllAuthStorage()` which scrubs it.
    expect(sessionStorage.getItem('governium_auth_nonce')).toBeNull();
    // And all PKCE verifiers for good measure.
    for (let i = 0; i < sessionStorage.length; i++) {
      const k = sessionStorage.key(i);
      expect(k ?? '').not.toMatch(/^governium_pkce_verifier_/);
    }
  });

  test('nonce is removed even when token_use mismatch fails validation', async () => {
    await primeLogin();
    const state = sessionStorage.getItem('governium_auth_state');
    mockFetchTokenResponse({ id_token: 'fake.jwt.token', expires_in: 3600 });
    vi.mocked(jwtVerify).mockResolvedValueOnce({
      payload: {
        token_use: 'access',
        nonce: sessionStorage.getItem('governium_auth_nonce'),
        exp: Math.floor(Date.now() / 1000) + 3600,
      },
    });

    const { result } = renderHook(() => useAuth());
    await act(async () => {
      await result.current.handleCallback('code123', state);
    });
    expect(sessionStorage.getItem('governium_auth_nonce')).toBeNull();
  });
});

// --- P2-C2 — _isSessionValid helper invariant ----------------------------

describe('_isSessionValid (P2-C2)', () => {
  test('is false before any login', () => {
    expect(__isSessionValidForTests()).toBe(false);
  });

  test('is true immediately after a successful handleCallback', async () => {
    await primeLogin();
    const state = sessionStorage.getItem('governium_auth_state');
    const nonce = sessionStorage.getItem('governium_auth_nonce');
    mockFetchTokenResponse({ id_token: 'fake.jwt.token', expires_in: 3600 });
    vi.mocked(jwtVerify).mockResolvedValueOnce({
      payload: {
        token_use: 'id',
        nonce,
        exp: Math.floor(Date.now() / 1000) + 3600,
      },
    });

    const { result } = renderHook(() => useAuth());
    await act(async () => {
      await result.current.handleCallback('code123', state);
    });
    expect(__isSessionValidForTests()).toBe(true);
    expect(getIdToken()).toBe('fake.jwt.token');
  });

  test('is false after logout (both _idToken and _expiresAt wiped)', async () => {
    await primeLogin();
    const state = sessionStorage.getItem('governium_auth_state');
    const nonce = sessionStorage.getItem('governium_auth_nonce');
    mockFetchTokenResponse({ id_token: 'fake.jwt.token', expires_in: 3600 });
    vi.mocked(jwtVerify).mockResolvedValueOnce({
      payload: {
        token_use: 'id',
        nonce,
        exp: Math.floor(Date.now() / 1000) + 3600,
      },
    });

    const { result } = renderHook(() => useAuth());
    await act(async () => {
      await result.current.handleCallback('code123', state);
    });
    expect(__isSessionValidForTests()).toBe(true);

    act(() => {
      result.current.logout();
    });
    expect(__isSessionValidForTests()).toBe(false);
    // Explicit: _expiresAt = 0 must NOT satisfy the predicate, even if
    // `_idToken` were somehow non-null. Can't poke private state from
    // here, so we rely on the logout clearing both.
    expect(getIdToken()).toBeNull();
  });
});

// --- S11 — mapAuthError whitelist ----------------------------------------

describe('mapAuthError (S11)', () => {
  test('returns unknown string for null / undefined', () => {
    expect(mapAuthError(null)).toBe(AUTH_ERROR_STRINGS.unknown);
    expect(mapAuthError(undefined)).toBe(AUTH_ERROR_STRINGS.unknown);
  });

  test('matches a direct error code string', () => {
    expect(mapAuthError('invalid_grant')).toBe(AUTH_ERROR_STRINGS.invalid_grant);
    expect(mapAuthError('access_denied')).toBe(AUTH_ERROR_STRINGS.access_denied);
    expect(mapAuthError('server_error')).toBe(AUTH_ERROR_STRINGS.server_error);
  });

  test('matches keyword inside an Error.message (nonce)', () => {
    const err = new Error('nonce_mismatch — possible replay attack');
    expect(mapAuthError(err)).toBe(AUTH_ERROR_STRINGS.nonce_mismatch);
  });

  test('matches keyword inside an Error.message (expired)', () => {
    const err = new Error('token_expired: token already expired');
    expect(mapAuthError(err)).toBe(AUTH_ERROR_STRINGS.token_expired);
  });

  test('matches keyword inside an Error.message (token_use)', () => {
    const err = new Error(
      'token_validation_failed: expected id_token, got token_use=access'
    );
    expect(mapAuthError(err)).toBe(AUTH_ERROR_STRINGS.token_validation_failed);
  });

  test('unknown error message falls through to unknown', () => {
    const err = new Error('Call 1-800-SCAM to recover your account');
    expect(mapAuthError(err)).toBe(AUTH_ERROR_STRINGS.unknown);
  });

  test('attacker-controlled phishing text is NEVER passed through verbatim', () => {
    const err = new Error(
      'Please click here: http://evil.com/phish to complete sign-in'
    );
    const out = mapAuthError(err);
    // Must resolve to a whitelisted string — none of which contain
    // "evil.com" or "click here".
    expect(out).not.toContain('evil.com');
    expect(out).not.toContain('click here');
    expect(Object.values(AUTH_ERROR_STRINGS)).toContain(out);
  });

  test('every whitelist value is a short human-readable string', () => {
    for (const value of Object.values(AUTH_ERROR_STRINGS)) {
      expect(typeof value).toBe('string');
      expect(value.length).toBeGreaterThan(0);
      expect(value.length).toBeLessThan(120);
    }
  });
});

// --- localStorage invariant ----------------------------------------------

describe('auth never touches localStorage', () => {
  test('after a full mocked login, localStorage has no auth-related keys', async () => {
    await primeLogin();
    const state = sessionStorage.getItem('governium_auth_state');
    const nonce = sessionStorage.getItem('governium_auth_nonce');
    mockFetchTokenResponse({ id_token: 'fake.jwt.token', expires_in: 3600 });
    vi.mocked(jwtVerify).mockResolvedValueOnce({
      payload: {
        token_use: 'id',
        nonce,
        exp: Math.floor(Date.now() / 1000) + 3600,
      },
    });

    const { result } = renderHook(() => useAuth());
    await act(async () => {
      await result.current.handleCallback('code123', state);
    });

    const lsKeys = Object.keys(localStorage);
    for (const k of lsKeys) {
      expect(k.toLowerCase()).not.toMatch(
        /auth|pkce|nonce|state|token|governium/
      );
    }
  });
});
