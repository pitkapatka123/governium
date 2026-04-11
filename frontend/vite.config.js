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
//   - `manualChunks`: vendor code splits so returning users get cache hits
//     on vendor bundles across deploys — the app chunk churns on every
//     commit, but React, react-markdown, etc. rarely change. Each chunk
//     goes into its own hashed file in `assets/`.
//   - `csp-prod-only`: inject the production CSP meta tag at build time
//     (command === 'build') so that `vite dev` / `vite preview` are not
//     broken by a restrictive `script-src 'self'` that blocks HMR. The
//     meta tag is a defense-in-depth fallback; the authoritative CSP is
//     set via CloudFront Response Headers Policy — see
//     `frontend/docs/SECURITY_HEADERS.md`.
//
// CSP meta-tag limitations we deliberately work around:
//   - `frame-ancestors` is IGNORED by browsers in meta tags per CSP spec;
//     it only works in HTTP headers. We do not include it here; CloudFront
//     owns that directive.
//   - `upgrade-insecure-requests` is IGNORED by browsers in meta tags per
//     CSP spec. Same — CloudFront owns it.
//
// S12: the `connect-src` Cognito domain is templated from
// `VITE_COGNITO_DOMAIN` at build time so prod ships the exact domain rather
// than the `*.auth.eu-central-1.amazoncognito.com` wildcard. If the env var
// is not set at build time (e.g. unconfigured preview build), we fall back
// to the wildcard and emit a build-time warning so CI cannot silently ship
// an over-broad CSP.
function cspProdOnly(command) {
  return {
    name: 'csp-prod-only',
    transformIndexHtml: {
      order: 'pre',
      handler(html) {
        if (command !== 'build') return html;

        const rawCognitoDomain = process.env.VITE_COGNITO_DOMAIN || '';
        let cognitoSource;
        if (rawCognitoDomain) {
          cognitoSource = `https://${rawCognitoDomain}`;
        } else {
          cognitoSource = 'https://*.auth.eu-central-1.amazoncognito.com';
          // eslint-disable-next-line no-console
          console.warn(
            '[vite csp-prod-only] VITE_COGNITO_DOMAIN not set — falling back ' +
              'to wildcard in CSP connect-src. Set VITE_COGNITO_DOMAIN in the ' +
              'build environment to narrow the allowlist.'
          );
        }

        // Per-environment API host. Defaults to the dev host so local
        // builds still work; infra-engineer passes VITE_API_BASE_URL or
        // similar into the per-env build.
        const apiSource =
          process.env.VITE_API_BASE_URL || 'https://api-dev.governium.ai';

        // IMPORTANT: do NOT include `frame-ancestors` or
        // `upgrade-insecure-requests` — they are ignored by browsers in
        // meta tags. Both live ONLY in the CloudFront response headers
        // policy (see docs/SECURITY_HEADERS.md §3).
        const csp = [
          "default-src 'self'",
          "script-src 'self'",
          "style-src 'self' 'unsafe-inline'",
          "img-src 'self' data:",
          "font-src 'self' data:",
          `connect-src 'self' ${apiSource} https://cognito-idp.eu-central-1.amazonaws.com ${cognitoSource}`,
          "object-src 'none'",
          "base-uri 'self'",
          "form-action 'self'",
        ].join('; ');

        const meta = `<meta http-equiv="Content-Security-Policy" content="${csp}">`;
        // Insert directly before </head>. If </head> is missing (which
        // would be a malformed template), silently skip rather than
        // double-inject.
        if (html.includes('</head>')) {
          return html.replace('</head>', `    ${meta}\n  </head>`);
        }
        return html;
      },
    },
  };
}

export default defineConfig(({ command }) => ({
  plugins: [react(), cspProdOnly(command)],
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
        // P01: split vendor deps into long-cached chunks. The app entry
        // chunk churns on every commit; these vendor chunks rarely do.
        // Keep the groups small and aligned to actual bundle boundaries —
        // we do NOT group everything under a single 'vendor' chunk because
        // that would re-download Prism grammars every time React ships.
        manualChunks: {
          react: ['react', 'react-dom', 'react-router-dom'],
          markdown: ['react-markdown', 'remark-gfm'],
          syntax: ['react-syntax-highlighter'],
          sanitize: ['dompurify'],
          auth: ['jose'],
        },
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
}));
