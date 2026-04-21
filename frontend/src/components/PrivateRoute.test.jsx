// PrivateRoute.test.jsx — route-guard behaviour for the three useAuth states.
//
// The guard is tiny (three branches), but those branches gate the entire
// chat surface. A regression that silently inverts `configured` or
// `isAuthenticated` would hide an auth bypass or lock authenticated users
// out. Prior to this file, the `configured=false` branch of useAuth was
// never exercised in test — all 41 useAuth tests run with vitest's injected
// VITE_COGNITO_* env vars populated, so `configured` is always true there.
//
// We mock `../hooks/useAuth` directly rather than manipulate env vars so
// each case is explicit. The three cases are:
//
//   1. configured=false → redirect to /login (misconfigured-build path).
//   2. configured=true, isAuthenticated=false → redirect to /login (normal
//      unauth path).
//   3. configured=true, isAuthenticated=true → render children (happy path).
//
// We assert via sentinel text rendered inside a MemoryRouter so the test
// exercises the real <Navigate> component and react-router matching, not a
// mock of it. A failed redirect would render CHAT_SHOWN instead of
// LOGIN_SHOWN (or vice versa), which gives a clear failure signal.
import { describe, test, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, cleanup } from '@testing-library/react';
import { MemoryRouter, Routes, Route } from 'react-router-dom';

vi.mock('../hooks/useAuth', () => ({
  useAuth: vi.fn(),
}));

import { useAuth } from '../hooks/useAuth';
import PrivateRoute from './PrivateRoute';

function renderGuarded(initialEntries = ['/']) {
  return render(
    <MemoryRouter initialEntries={initialEntries}>
      <Routes>
        <Route
          path="/"
          element={
            <PrivateRoute>
              <p>CHAT_SHOWN</p>
            </PrivateRoute>
          }
        />
        <Route path="/login" element={<p>LOGIN_SHOWN</p>} />
      </Routes>
    </MemoryRouter>
  );
}

beforeEach(() => {
  vi.mocked(useAuth).mockReset();
});

afterEach(() => {
  // @testing-library/react's auto-cleanup relies on a globals-aware test
  // runner (jest's afterEach). Vitest with `globals: false` (see
  // vite.config.js) does NOT auto-cleanup, so the rendered DOM leaks
  // across tests in the same file and `getByText` finds duplicates. We
  // explicitly call `cleanup` to unmount between tests.
  cleanup();
});

describe('PrivateRoute', () => {
  test('redirects to /login when Cognito is not configured', () => {
    vi.mocked(useAuth).mockReturnValue({
      configured: false,
      isAuthenticated: false,
    });
    renderGuarded();
    expect(screen.getByText('LOGIN_SHOWN')).toBeTruthy();
    expect(screen.queryByText('CHAT_SHOWN')).toBeNull();
  });

  test('redirects to /login when user is not authenticated', () => {
    vi.mocked(useAuth).mockReturnValue({
      configured: true,
      isAuthenticated: false,
    });
    renderGuarded();
    expect(screen.getByText('LOGIN_SHOWN')).toBeTruthy();
    expect(screen.queryByText('CHAT_SHOWN')).toBeNull();
  });

  test('renders children when configured and authenticated', () => {
    vi.mocked(useAuth).mockReturnValue({
      configured: true,
      isAuthenticated: true,
    });
    renderGuarded();
    expect(screen.getByText('CHAT_SHOWN')).toBeTruthy();
    expect(screen.queryByText('LOGIN_SHOWN')).toBeNull();
  });
});
