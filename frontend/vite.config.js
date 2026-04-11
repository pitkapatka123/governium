/// <reference types="vitest" />
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// Phase 4 hardening notes:
//   - Production bundles DO NOT emit sourcemaps (compliance #67 — "source
//     maps may expose code"). `build.sourcemap = false` is the default,
//     set it explicitly so a future refactor cannot silently turn them on.
//   - Subresource Integrity (SRI) is N/A for this build: every runtime
//     asset is self-hosted under `./assets/*` alongside `index.html` on
//     CloudFront. The browser only loads scripts from the same origin;
//     there is no third-party CDN asset to pin. If a third-party script
//     is ever added, wire `vite-plugin-sri` or equivalent here and pin the
//     hash. Until then, the CloudFront Response Headers Policy enforces
//     `default-src 'self'` which blocks unknown-origin assets entirely.
//   - `base: './'` so the built SPA can be served from a subdirectory.
//   - WSL2: NTFS on /mnt/c doesn't support atomic renames. Keep Vite's
//     dep cache on the Linux filesystem.
export default defineConfig({
  plugins: [react()],
  base: './',
  cacheDir: '/tmp/vite-governium',
  build: {
    sourcemap: false,
    // Hash every asset so the CloudFront cache policy can be
    // immutable+long TTL without risking stale clients.
    rollupOptions: {
      output: {
        entryFileNames: 'assets/[name]-[hash].js',
        chunkFileNames: 'assets/[name]-[hash].js',
        assetFileNames: 'assets/[name]-[hash][extname]',
      },
    },
  },
  // Vitest configuration. `environment: 'jsdom'` gives the sanitize tests a
  // real DOM (DOMPurify requires it) and the useAuth tests a window with
  // `crypto.subtle` / `sessionStorage`. `env` seeds the Vite env vars that
  // useAuth.js captures into module-level consts at load time — without
  // these, the Cognito config is empty strings and tests fail.
  test: {
    environment: 'jsdom',
    globals: false,
    setupFiles: [],
    env: {
      VITE_COGNITO_USER_POOL_ID: 'eu-central-1_TESTPOOL',
      VITE_COGNITO_CLIENT_ID: 'test-client-id',
      VITE_COGNITO_DOMAIN: 'test.auth.eu-central-1.amazoncognito.com',
      VITE_COGNITO_REGION: 'eu-central-1',
    },
  },
});
