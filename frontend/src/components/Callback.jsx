// Callback.jsx — OAuth 2.0 authorization-code callback handler.
//
// The Cognito Hosted UI redirects here as `#/callback?code=...&state=...`.
//
// Security order-of-operations (P0, do not reorder):
//   1. Read `code` + `state` + `error` from the URL search params.
//   2. **Immediately** scrub the URL (`navigate(pathname, { replace: true })`)
//      so the `code` does not:
//        (a) sit in the browser history across back/forward navigations,
//        (b) get double-submitted if the user reloads the callback page,
//        (c) leak into a screenshot / screen-share / analytics beacon.
//   3. Handle an OAuth `error=...` short-circuit.
//   4. Reject if `code` or `state` is missing.
//   5. Compare `state` against `sessionStorage.governium_auth_state`. On
//      mismatch, set failed and STOP — do NOT call `handleCallback`. This
//      is the RFC 6749 §10.12 anti-CSRF invariant.
//   6. On match, remove the stored state (one-shot) and call
//      `handleCallback(code, state)` which runs the token exchange, JWT
//      validation, and nonce check (see `useAuth.js`).
//
// Accessibility: the live region (`aria-live="polite"`) announces status
// changes to screen readers so blind users know whether the sign-in
// succeeded without re-inspecting the page.
import { useEffect, useState } from 'react';
import { useNavigate, useLocation } from 'react-router-dom';
import { useAuth } from '../hooks/useAuth';

export default function Callback() {
  const { handleCallback } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const [status, setStatus] = useState('Completing sign-in…');
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    const params = new URLSearchParams(location.search);
    const code = params.get('code');
    const state = params.get('state');
    const errorCode = params.get('error');

    // Step 2: scrub BEFORE anything else that could fail. Even if the
    // exchange errors out, we want the code out of the URL bar.
    if (code || errorCode) {
      navigate(location.pathname, { replace: true });
    }

    if (errorCode) {
      setFailed(true);
      setStatus(`Sign-in failed: ${errorCode}`);
      return;
    }
    if (!code || !state) {
      setFailed(true);
      setStatus('Missing code or state — aborting');
      return;
    }

    const storedState = sessionStorage.getItem('governium_auth_state');
    if (!storedState || state !== storedState) {
      setFailed(true);
      setStatus('State mismatch — possible CSRF, aborting');
      return;
    }
    // One-shot: remove the state after successful comparison so a later
    // replay with the same `code` (which Cognito would reject anyway)
    // cannot revalidate.
    sessionStorage.removeItem('governium_auth_state');

    let cancelled = false;
    handleCallback(code, state)
      .then((ok) => {
        if (cancelled) return;
        if (ok) {
          setStatus('Signed in. Redirecting…');
          navigate('/', { replace: true });
        } else {
          setFailed(true);
          setStatus('Sign-in failed. Please try again.');
        }
      })
      .catch((err) => {
        if (cancelled) return;
        setFailed(true);
        setStatus(`Sign-in failed: ${err.message || String(err)}`);
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  return (
    <main
      id="main-content"
      className="min-h-full flex items-center justify-center px-4 bg-white dark:bg-gray-900"
    >
      <div className="max-w-sm w-full text-center">
        <h1 className="text-xl font-semibold text-gray-900 dark:text-white mb-2">
          Signing in
        </h1>
        <p
          aria-live="polite"
          className="text-sm text-gray-600 dark:text-gray-400"
        >
          {status}
        </p>
        {failed && (
          <button
            type="button"
            onClick={() => navigate('/login', { replace: true })}
            className="mt-4 px-4 py-2 text-sm rounded-lg bg-blue-600 text-white hover:bg-blue-700 focus:outline-none focus:ring-2 focus:ring-blue-500"
          >
            Return to sign-in
          </button>
        )}
      </div>
    </main>
  );
}
