// Callback.jsx — OAuth 2.0 authorization-code callback handler.
//
// The Cognito Hosted UI redirects here as `#/callback?code=...`. We read the
// code from the query string, hand it to `useAuth().handleCallback()`, and
// either bounce to `/` on success or show an error with a retry link.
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
    const errParam = params.get('error');
    if (errParam) {
      setStatus(`Sign-in failed: ${errParam}`);
      setFailed(true);
      return;
    }
    if (!code) {
      setStatus('No authorization code in callback URL.');
      setFailed(true);
      return;
    }
    let cancelled = false;
    handleCallback(code).then((ok) => {
      if (cancelled) return;
      if (ok) {
        setStatus('Signed in. Redirecting…');
        navigate('/', { replace: true });
      } else {
        setStatus('Sign-in failed. Please try again.');
        setFailed(true);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [handleCallback, location.search, navigate]);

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
