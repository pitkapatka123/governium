// PrivateRoute.jsx — auth guard for routes that require a valid Cognito session.
//
// Wraps the chat surface so unauthenticated users are redirected to `/login`
// before any API call is attempted. Prior to this component, `/` and the
// wildcard route mounted the chat UI for anyone, and the user only discovered
// they were unauthenticated when the first `fetch` to `/chat` failed with
// "failed to fetch" (CORS preflight rejected / 401 depending on backend state).
//
// Behaviour: synchronous snapshot via `useAuth` (backed by
// `useSyncExternalStore`) → redirect to `/login` if Cognito is not configured
// or the user is not authenticated, else render `children`. No loading state
// is needed because `useSyncExternalStore` reads are synchronous at render
// time — there is no async resolution gap between mount and the first auth
// snapshot. `replace` is used on the `<Navigate>` so the unauthenticated
// history entry does not pollute back/forward navigation.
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
