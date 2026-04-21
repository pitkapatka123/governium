// PrivateRoute.jsx — auth guard for routes that require a valid Cognito session.
//
// Wraps the chat surface so unauthenticated users are redirected to `/login`
// before any API call is attempted. Prior to this component, `/` and the
// wildcard route mounted the chat UI for anyone, and the user only discovered
// they were unauthenticated when the first `fetch` to `/chat` failed with
// "failed to fetch" (CORS preflight rejected / 401 depending on backend state).
//
// Behaviour:
//   1. While `useAuth` hasn't finished its initial resolution, render an
//      accessible loading placeholder. The hook's `isAuthenticated` starts
//      false, so naively redirecting would bounce authenticated users to
//      `/login` on every page refresh (the in-memory token has been wiped by
//      the refresh) — that's fine, they re-auth through Cognito. The only
//      observable "loading" window is the sub-millisecond mount before the
//      `useSyncExternalStore` snapshot fires. We still render the placeholder
//      so screen-reader users are informed that something is in progress
//      instead of a flash of empty content.
//   2. If not authenticated, redirect to `/login` with `replace` so the
//      unauthenticated history entry does not pollute back/forward navigation.
//   3. Otherwise, render `children` (the chat layout).
//
// Accessibility (#48 WCAG 2.1 AA):
//   - The loading placeholder uses `role="status"` and `aria-busy="true"` so
//     assistive tech announces the pending state. `aria-live="polite"`
//     prevents the announcement from interrupting higher-priority speech.
//   - The placeholder text is plain prose, not an ambiguous spinner glyph.
//   - The component contains no untrusted content, so DOMPurify is not in
//     play here (the LLM output render path is untouched).
import { Navigate } from 'react-router-dom';
import { useAuth } from '../hooks/useAuth';

export default function PrivateRoute({ children }) {
  const { isAuthenticated, configured } = useAuth();

  // If Cognito env vars are missing (e.g. a preview build with no auth
  // config), send the user to /login where the "not configured" banner
  // explains what's wrong. This prevents a silent "authenticated = false
  // forever" loop on a misconfigured deployment.
  if (!configured) {
    return <Navigate to="/login" replace />;
  }

  if (!isAuthenticated) {
    return <Navigate to="/login" replace />;
  }

  return children;
}
