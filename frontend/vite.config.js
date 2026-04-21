/// <reference types="vitest" />
import { createHash } from 'node:crypto';
import { defineConfig, loadEnv } from 'vite';
import react from '@vitejs/plugin-react';

// Helper: safely extract `scheme://host[:port]` from a possibly-full URL so
// the result is a CSP-friendly origin source (no path). Returns null if the
// input is empty or unparseable. Used by the csp-prod-only plugin to avoid
// emitting path-qualified CSP source expressions, which trigger exact-path
// matching in browsers and reject legitimate sub-path fetches.
function toOriginOrNull(maybeUrl) {
  if (!maybeUrl) return null;
  try {
    return new URL(maybeUrl).origin;
  } catch {
    return null;
  }
}

// Compute the CSP `'sha256-...'` source expression for an inline-script body.
// Per CSP Level 3 §6.6.2.4 ("Matching Integrity Metadata"), the hash MUST be
// taken over the EXACT bytes between `<script>` and `</script>` — including
// leading/trailing whitespace — so the body parameter must NOT be stripped
// before hashing. `createHash('sha256').update(body).digest('base64')` matches
// the browser's subresource-integrity algorithm.
function cspSha256InlineScript(body) {
  const digest = createHash('sha256').update(body, 'utf8').digest('base64');
  return `'sha256-${digest}'`;
}

// Scan the HTML template for inline `<script>...</script>` blocks (i.e.
// script tags WITHOUT `src=`) and return the SHA-256 CSP source expressions
// for each. Whitelist-by-construction: we hash only what is literally in the
// committed template, so a future inline script addition that nobody
// audited would either (a) produce a new hash that CI snapshots can flag,
// or (b) be blocked at runtime if the plugin somehow misses it. We prefer
// fail-closed: silently falling back to `'unsafe-inline'` is NOT OK.
function extractInlineScriptHashes(html) {
  const hashes = [];
  // Match `<script ...>BODY</script>` where the opening tag has NO `src=`.
  // Non-greedy body capture. Tolerate attributes (e.g. nonce/integrity) on
  // the opening tag for future-proofing — we just reject src-bearing tags.
  const re = /<script\b([^>]*)>([\s\S]*?)<\/script>/gi;
  let match;
  while ((match = re.exec(html)) !== null) {
    const attrs = match[1] || '';
    const body = match[2];
    if (/\bsrc\s*=/i.test(attrs)) continue; // external script — covered by 'self'
    if (body.length === 0) continue; // empty tag, no hash needed
    hashes.push(cspSha256InlineScript(body));
  }
  return hashes;
}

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
//
// S17 follow-up (post-Pass-1 F01 fix): CSP `connect-src` sources are
// origin-granularity. Per CSP Level 3 §6.6.2.8, when a source expression
// carries a non-slash-terminated path component, the browser performs an
// EXACT path match. `VITE_API_BASE_URL` is a full URL including the
// `/dev` API Gateway stage path, so a literal interpolation would produce
// `https://we4afdbhv8.../dev` as the source expression. The actual fetch
// target is `https://we4afdbhv8.../dev/chat` which does NOT match `/dev`
// under exact-match semantics, so every chat request would be CSP-rejected
// at runtime. The fix: derive `new URL(apiBaseUrl).origin` so only the
// scheme+host goes into the CSP source expression. The fetch code in
// `utils/api.js` still uses the full URL (it needs the path); only the
// CSP derivation is origin-only.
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
          // Cognito domain env is historically a bare hostname. Normalise
          // through new URL() so a future env that accidentally ships a
          // trailing path still collapses to origin-only.
          cognitoSource = toOriginOrNull(`https://${rawCognitoDomain}`) ||
            `https://${rawCognitoDomain}`;
        } else {
          cognitoSource = 'https://*.auth.eu-central-1.amazoncognito.com';
          // eslint-disable-next-line no-console
          console.warn(
            '[vite csp-prod-only] VITE_COGNITO_DOMAIN not set — falling back ' +
              'to wildcard in CSP connect-src. Set VITE_COGNITO_DOMAIN in ' +
              '.env.production or the build environment to narrow the allowlist.'
          );
        }

        // Per-environment API base URL. We derive the ORIGIN (scheme+host)
        // for CSP — CSP source expressions with a path do exact path match,
        // so interpolating the full URL (with `/dev` stage suffix) would
        // reject every `/dev/chat` fetch at runtime.
        //
        // If VITE_API_BASE_URL is not set at build time, we OMIT an
        // API-specific source entirely and only emit the fixed Cognito +
        // JWKS + `'self'` sources. A preview build without an API can still
        // load the SPA; the chat path itself will fail on its own (no API
        // URL to fetch from), which is the desired behaviour — it is
        // preferable to an over-broad stale fallback origin silently
        // shipping in production CSP.
        const rawApi =
          (env && env.VITE_API_BASE_URL) ||
          process.env.VITE_API_BASE_URL ||
          '';
        const apiOrigin = toOriginOrNull(rawApi);
        if (rawApi && !apiOrigin) {
          // eslint-disable-next-line no-console
          console.warn(
            `[vite csp-prod-only] VITE_API_BASE_URL (${rawApi}) is not a ` +
              'parseable URL — omitting from CSP connect-src. Chat requests ' +
              'will fail at runtime until this is fixed.'
          );
        } else if (!rawApi) {
          // eslint-disable-next-line no-console
          console.warn(
            '[vite csp-prod-only] VITE_API_BASE_URL not set — CSP connect-src ' +
              'will not include an API origin. Chat requests will fail at ' +
              'runtime until .env.production (or build env) is configured.'
          );
        }

        // IMPORTANT: do NOT include `frame-ancestors` or
        // `upgrade-insecure-requests` — they are ignored by browsers in
        // meta tags. Both live ONLY in the CloudFront response headers
        // policy (see docs/SECURITY_HEADERS.md §3).
        const connectSrcSources = ["'self'"];
        if (apiOrigin) connectSrcSources.push(apiOrigin);
        connectSrcSources.push('https://cognito-idp.eu-central-1.amazonaws.com');
        connectSrcSources.push(cognitoSource);

        // Inline-script hashes (CSP Level 3). The OAuth-callback bootstrap
        // in index.html runs BEFORE the React bundle loads, so it must be
        // inline + synchronous. We hash its body at build time and inject
        // the `'sha256-...'` source into `script-src`, keeping the policy
        // strict ('unsafe-inline' remains forbidden). A future edit to the
        // inline script auto-rehashes; a new inline script will be picked
        // up automatically by the scanner.
        const scriptSrcSources = ["'self'", ...extractInlineScriptHashes(html)];

        const csp = [
          "default-src 'self'",
          `script-src ${scriptSrcSources.join(' ')}`,
          "style-src 'self' 'unsafe-inline'",
          "img-src 'self' data:",
          "font-src 'self' data:",
          `connect-src ${connectSrcSources.join(' ')}`,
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
