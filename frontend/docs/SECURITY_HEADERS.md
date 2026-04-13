# Governium Frontend — Security Headers Specification

**Owner:** frontend-engineer
**Consumer:** infra-engineer (CloudFront `aws_cloudfront_response_headers_policy`)
**Compliance:** whitepaper v1.3 #79 (CloudFront CSP / HSTS / framing / MIME /
Referrer-Policy) + #63 (DOMPurify for LLM02/LLM06) + #67 (Price Class 100, no
source maps).
**Status:** SPEC — not yet wired into Terraform. Phase 2 infra task.

---

## 1. Why this lives in the frontend tree

CloudFront response-header policy is infra territory, but the exact values
depend on what the SPA ships (inline styles, script origins, fetch targets,
image protocols). This doc is the single source of truth for those values.
`infrastructure/governium-infra/modules/cloudfront/` should consume it
verbatim; any divergence is a bug to file against this doc first, not against
the Terraform.

A **subset** of the CSP is also injected as a `<meta http-equiv="Content-Security-Policy">`
tag into the **production built** `dist/index.html` by the `csp-prod-only`
Vite plugin in `vite.config.js`. The meta tag is defense-in-depth only: the
authoritative CSP is the HTTP response header set at the CloudFront edge.
When the HTTP header and the meta tag disagree, **the HTTP header wins**.

The meta tag is **only** present in production builds (`command === 'build'`).
It does NOT appear in `index.html` source and is not injected by `vite dev` /
`vite preview`, because a strict `script-src 'self'` in dev would block
Vite HMR and the WebSocket client.

### Directives NOT in the meta tag (and why)

Per the CSP spec, the following directives are **ignored by browsers when
set via `<meta>` tags** — they only take effect as HTTP response headers:

- `frame-ancestors` — live ONLY in the CloudFront response headers policy.
- `upgrade-insecure-requests` — live ONLY in the CloudFront response headers policy.

Do not add these to the meta-tag CSP in `vite.config.js`; they do nothing
there and clutter the policy.

### Cognito domain templating (S12)

`connect-src` used to include the wildcard
`https://*.auth.eu-central-1.amazoncognito.com`. As of FE-Fix-2 the
`csp-prod-only` Vite plugin templates the exact domain from
`VITE_COGNITO_DOMAIN` at build time. If the env var is missing at build,
the plugin logs a warning and falls back to the wildcard so a preview build
still loads — infra-engineer must ensure `VITE_COGNITO_DOMAIN` is plumbed
into every production build.

---

## 2. Authoritative CSP

```
default-src 'self';
script-src 'self';
style-src 'self' 'unsafe-inline';
img-src 'self' data:;
font-src 'self' data:;
connect-src 'self' https://api-dev.governium.ai https://*.auth.eu-central-1.amazoncognito.com;
frame-ancestors 'none';
base-uri 'self';
form-action 'self';
object-src 'none';
upgrade-insecure-requests
```

Directive-by-directive justification:

| Directive | Value | Why |
|---|---|---|
| `default-src` | `'self'` | Deny-by-default. Every other directive below is an explicit widening. |
| `script-src` | `'self'` | All JS comes from our origin. No inline scripts, no external CDNs. We do NOT use `'unsafe-inline'` or `'unsafe-eval'`. |
| `style-src` | `'self' 'unsafe-inline'` | Tailwind ships JIT-compiled CSS as `<style>` injections during dev and inlines hashed classes in prod. Nonces are not viable because the bundle is pre-rendered at build time, not per-request. `'unsafe-inline'` is a documented Tailwind limitation. When Vite/Tailwind ships a stable nonce strategy (tracked upstream), revisit. |
| `img-src` | `'self' data:` | Own-origin images only, plus `data:` for inline favicon SVG and small base64-encoded assets emitted by Vite. |
| `font-src` | `'self' data:` | Same rationale as `img-src`. No third-party font CDNs. |
| `connect-src` | `'self' https://api-dev.governium.ai https://*.auth.eu-central-1.amazoncognito.com` | Chat API endpoint + Cognito Hosted UI `/oauth2/token` endpoint. **Per environment**: dev uses `api-dev.`, staging `api-staging.`, prod `api.` — infra Terraform should template this. |
| `frame-ancestors` | `'none'` | Clickjacking defense. Equivalent to `X-Frame-Options: DENY`. |
| `base-uri` | `'self'` | Prevents `<base>` tag injection redirecting relative URLs. |
| `form-action` | `'self'` | Forms only post to our own origin. |
| `object-src` | `'none'` | Kill `<object>`, `<embed>`, `<applet>`. |
| `upgrade-insecure-requests` | — | Any `http://` URL in the DOM is upgraded to `https://` before the request is issued. |

Explicitly NOT included (with reasoning):

- `report-uri` / `report-to` — TODO for Phase 4 cycle 2. Requires a reporting
  endpoint that we have not yet decided on (Sentry? CloudWatch?). Wire up as
  soon as the reporting sink exists.
- `worker-src` — we do not ship a service worker; leave default.
- `require-trusted-types-for 'script'` — Trusted Types is a nice-to-have but
  requires a policy definition that `react-markdown` does not currently
  implement. Deferred.

---

## 3. Other headers CloudFront must set

| Header | Value | Why |
|---|---|---|
| `Strict-Transport-Security` | `max-age=63072000; includeSubDomains; preload` | HSTS two years with preload eligibility. Requires TLS across the whole `governium.ai` zone — coordinate with infra-engineer before preload submission. |
| `X-Content-Type-Options` | `nosniff` | MIME sniffing defense. |
| `X-Frame-Options` | `DENY` | Belt for the CSP `frame-ancestors 'none'` above. Some older browsers only honour one. |
| `Referrer-Policy` | `strict-origin-when-cross-origin` | Leak the minimum referrer info. Same as the meta tag. |
| `Permissions-Policy` | `accelerometer=(), camera=(), geolocation=(), gyroscope=(), microphone=(), payment=(), usb=()` | Disable all powerful APIs. The app does not use them. |
| `Cross-Origin-Opener-Policy` | `same-origin` | Process isolation — mitigates Spectre-class cross-origin attacks. |
| `Cross-Origin-Resource-Policy` | `same-origin` | Only same-origin pages can embed our resources. |
| `Cross-Origin-Embedder-Policy` | `require-corp` | Enables COOP benefits. Check this against any third-party embed before enabling in prod — COEP can break embeds from other origins. |

Headers that must NOT be set (or must be stripped upstream):

- `Server` header — CloudFront auto-emits a minimal one; make sure any Lambda@Edge
  does not add a verbose `Server: ...` value.
- `X-Powered-By` — must be absent.
- `Access-Control-Allow-Origin: *` — never. CORS uses a strict allowlist on the
  API Gateway, not CloudFront.

---

## 4. Subresource Integrity (SRI)

Current status: **N/A — not applicable to this bundle.**

Every runtime asset is self-hosted under `./assets/*` alongside `index.html`
on CloudFront. The browser only loads scripts from the same origin; there is
no third-party CDN asset to pin. The `default-src 'self'` directive above
guarantees that no unknown-origin script can be loaded without an explicit
CSP widening.

If a third-party script is ever introduced (e.g. an analytics pixel, a map
widget), wire `vite-plugin-sri` into `vite.config.js` and pin the hash. Until
then, SRI tags would be dead code.

---

## 5. Verification

Suggested tests (Phase 4 cycle 2):

1. `curl -sI https://<cloudfront-domain>/` and verify every header listed in
   §3 is present, and the CSP in §2 matches exactly.
2. Run the built `index.html` through
   [csp-evaluator.withgoogle.com](https://csp-evaluator.withgoogle.com/).
   Expected: no "high severity" findings.
3. Load the app in the browser and open DevTools → Console. No CSP violation
   reports for any in-app action (send message, open sidebar, open ToS,
   open Privacy, sign in).
4. `securityheaders.com` grade: target A or A+.

---

## 6. Ownership summary

- **Frontend edits to this doc:** frontend-engineer.
- **Terraform implementation:** infra-engineer. The Terraform must cite this
  file by path (`claude_architect_lab/frontend/docs/SECURITY_HEADERS.md`) in
  a comment so a future reviewer knows where the values come from.
- **CSP violations in production:** security-auditor fires and routes the
  finding back to frontend-engineer if the fix is in the bundle (e.g. an
  inline style that should be extracted) or to infra-engineer if the fix is
  in the CloudFront policy.
