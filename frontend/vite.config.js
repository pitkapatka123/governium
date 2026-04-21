/// <reference types="vitest" />
import { defineConfig, loadEnv } from 'vite';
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
//
// The env object is passed in from the caller (loaded via Vite's `loadEnv`),
// NOT read from `process.env`. `.env.production` is loaded by Vite for the
// `import.meta.env` replacement pass, but it does NOT populate `process.env`.
// Before this refactor the plugin read `process.env.VITE_COGNITO_DOMAIN` and
// always saw `undefined` unless CI exported the var into the shell — so every
// built `index.html` shipped the wildcard fallback even when `.env.production`
// had the exact domain. Now the plugin reads the loaded env directly.
function cspProdOnly(command, env) {
  return {
    name: 'csp-prod-only',
    transformIndexHtml: {
      order: 'pre',
      handler(html) {
        if (command !== 'build') return html;

        const rawCognitoDomain =
          (env && env.VITE_COGNITO_DOMAIN) || process.env.VITE_COGNITO_DOMAIN || '';
        let cognitoSource;
        if (rawCognitoDomain) {
          cognitoSource = `https://${rawCognitoDomain}`;
        } else {
          cognitoSource = 'https://*.auth.eu-central-1.amazoncognito.com';
          // eslint-disable-next-line no-console
          console.warn(
            '[vite csp-prod-only] VITE_COGNITO_DOMAIN not set — falling back ' +
              'to wildcard in CSP connect-src. Set VITE_COGNITO_DOMAIN in ' +
              '.env.production or the build environment to narrow the allowlist.'
          );
        }

        // Per-environment API host. Defaults to the dev host so local
        // builds still work; infra-engineer passes VITE_API_BASE_URL or
        // similar into the per-env build.
        const apiSource =
          (env && env.VITE_API_BASE_URL) ||
          process.env.VITE_API_BASE_URL ||
          'https://api-dev.governium.ai';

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

export default defineConfig(({ command, mode }) => {
  // `loadEnv` reads `.env`, `.env.local`, `.env.{mode}`, `.env.{mode}.local`
  // in the root dir (here cwd). The third arg is a prefix filter; `''` means
  // "load all keys, not just VITE_*". We pass the result into cspProdOnly so
  // the CSP plugin sees `VITE_COGNITO_DOMAIN` / `VITE_API_BASE_URL` from the
  // same `.env.production` file that Vite's `import.meta.env` replacement
  // uses — they stay in sync by construction instead of by CI-shell
  // convention. Prior to this, the plugin only read `process.env.*` which
  // Vite does NOT populate from `.env.*` files, so every prod build shipped
  // the wildcard-fallback CSP even when the env file had exact values.
  const env = loadEnv(mode, process.cwd(), '');
  return {
    plugins: [react(), cspProdOnly(command, env)],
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
    // Vitest configuration. `environment: 'jsdom'` gives the sanitize tests
    // a real DOM (DOMPurify requires it) and the useAuth tests a window with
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
  };
});
