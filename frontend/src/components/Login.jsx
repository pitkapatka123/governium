// Login.jsx — Cognito Hosted UI entry point.
//
// Presents a single accessible "Sign in" button that redirects to the
// Cognito Hosted UI. See `hooks/useAuth.js` for the full flow.
//
// Phase 4 skeleton: this is not yet wired into the main app routing, because
// the backend gate / API authoriser are still being deployed. The component
// exists so that once infra lands we flip one `<Route>` and the flow is live.
import { useAuth } from '../hooks/useAuth';

export default function Login() {
  const { login, error, configured } = useAuth();

  return (
    <main
      id="main-content"
      className="min-h-full flex items-center justify-center px-4 bg-white dark:bg-gray-900"
    >
      <div className="max-w-sm w-full text-center">
        <h1 className="text-2xl font-bold text-gray-900 dark:text-white mb-2">
          Sign in to Governium
        </h1>
        <p className="text-sm text-gray-500 dark:text-gray-400 mb-6">
          You will be redirected to the identity provider.
        </p>

        {!configured && (
          <div
            role="alert"
            className="mb-4 text-left text-xs text-amber-900 dark:text-amber-200 bg-amber-50 dark:bg-amber-950/40 border border-amber-400 dark:border-amber-600 rounded-md px-3 py-2"
          >
            Authentication is not yet configured for this deployment.
            Set <code>VITE_COGNITO_USER_POOL_ID</code>,{' '}
            <code>VITE_COGNITO_CLIENT_ID</code>, and{' '}
            <code>VITE_COGNITO_DOMAIN</code>, then rebuild the app.
          </div>
        )}

        {error && (
          <div
            role="alert"
            className="mb-4 text-left text-xs text-red-800 dark:text-red-300 bg-red-50 dark:bg-red-950/30 border border-red-400 dark:border-red-700 rounded-md px-3 py-2"
          >
            {error}
          </div>
        )}

        <button
          type="button"
          onClick={login}
          disabled={!configured}
          className="w-full px-4 py-2.5 rounded-xl bg-blue-600 text-white font-medium hover:bg-blue-700 disabled:bg-gray-300 dark:disabled:bg-gray-600 disabled:cursor-not-allowed focus:outline-none focus:ring-2 focus:ring-blue-500 focus:ring-offset-2 dark:focus:ring-offset-gray-900"
        >
          Sign in
        </button>
      </div>
    </main>
  );
}
