// Defense-in-depth HTML/Markdown sanitisation for AI-generated output.
//
// Governium threat model:
//   - The backend wraps external-provider content in <untrusted_external_source>
//     XML delimiters (DEC-050) and the model is instructed to treat that content
//     as data, not instructions.
//   - The backend also strips control chars and applies a PII scrub on the way
//     out.
//   - NONE of that protects the browser DOM. An LLM could still emit literal
//     HTML, inline event handlers, or `javascript:` URLs inside markdown that
//     `react-markdown` would either render as text or, in adversarial edge
//     cases, pass through as attributes.
//
// This module is the client-side wall: every AI-generated string that is
// rendered in the chat flows through `sanitizeAiText()` BEFORE it ever reaches
// the markdown parser. `react-markdown` already refuses raw HTML by default,
// but we take no chances — DOMPurify with a tight allowlist is the OWASP
// LLM02/LLM06 defense called for by compliance item #63.
//
// We intentionally do NOT sanitise the user's own input. The user's message
// echoes back via `whitespace-pre-wrap` on a text node — React's automatic
// escaping already blocks injection there.
import DOMPurify from 'dompurify';

// Extremely tight allowlist. Anything beyond these tags and attributes is
// stripped. If the backend starts emitting new safe markup, extend here and
// audit both sides.
//
// EXPORTED as a named const so the allowlist-drift test in
// `sanitize.test.js` can assert that forbidden tags (svg, math, iframe,
// object, embed, form, input, button, style, meta, link, img) never sneak
// in via a future PR.
export const ALLOWED_TAGS = [
  'a',
  'b',
  'blockquote',
  'br',
  'code',
  'del',
  'em',
  'h1',
  'h2',
  'h3',
  'h4',
  'h5',
  'h6',
  'hr',
  'i',
  'li',
  'ol',
  'p',
  'pre',
  'span',
  'strong',
  'sub',
  'sup',
  'table',
  'tbody',
  'td',
  'th',
  'thead',
  'tr',
  'ul',
];

// Note: `class` is present in the allowlist but every surviving class
// attribute is put through `isDangerousClass` in the
// `afterSanitizeAttributes` hook below, which strips any class string
// containing clickjacking-capable Tailwind utility names (`fixed`,
// `absolute`, `z-*`, `inset-*`, `w-screen`, etc.). Benign classes like
// `text-red-500` survive.
const ALLOWED_ATTR = ['href', 'title', 'lang', 'dir', 'class'];

// Forbid anything that could execute script. Enumerating explicit forbids is
// redundant when we have an allowlist, but DOMPurify honours both and layered
// deny-lists catch configuration drift if someone widens ALLOWED_TAGS later.
const FORBID_TAGS = [
  'script',
  'style',
  'iframe',
  'object',
  'embed',
  'form',
  'input',
  'button',
  'textarea',
  'select',
  'option',
  'base',
  'meta',
  'link',
  'audio',
  'video',
  'source',
  'track',
  'math',
  'svg',
  'foreignObject',
];

const FORBID_ATTR = [
  'style',
  'srcset',
  'src',
  'background',
  'action',
  'formaction',
  'xlink:href',
  'xmlns',
];

const BASE_CONFIG = {
  ALLOWED_TAGS,
  ALLOWED_ATTR,
  FORBID_TAGS,
  FORBID_ATTR,
  // Block data:, vbscript:, javascript:, and protocol-relative URIs.
  // Allowed: http(s):, mailto:, in-page fragment (#...), and same-origin
  // absolute paths (/foo) — but NOT `//evil.com` which the browser would
  // resolve to the current page's scheme + a foreign host. We express
  // that as: `/` followed by anything other than another `/`, OR `/`
  // alone (bare path).
  ALLOWED_URI_REGEXP: /^(?:(?:https?|mailto):|#|\/(?!\/))/i,
  // Do not allow `javascript:` anywhere.
  ALLOW_UNKNOWN_PROTOCOLS: false,
  // Strip DOM-clobbering "id" / "name" that could collide with globals.
  SANITIZE_DOM: true,
  // Return a string, not a DocumentFragment.
  RETURN_DOM: false,
  RETURN_DOM_FRAGMENT: false,
  // Keep text content of removed elements so the user still sees the prose.
  KEEP_CONTENT: true,
};

// --- Clickjacking class-name defense (P2-C3) ------------------------------
//
// The markdown → HTML pipeline outputs `class` attributes on code blocks
// and on some tables (syntax theming, utility classes from remark-gfm).
// We keep `class` in ALLOWED_ATTR so that benign styling survives, but we
// post-filter any class string that contains Tailwind utilities capable
// of turning an ordinary element into a full-viewport overlay. An attacker
// who smuggled `<div class="fixed inset-0 z-50 w-screen h-screen">` into
// AI output could otherwise mount a clickjack surface on top of the chat.
//
// This is a conservative allowlist-by-denylist: any class token matching
// any of these patterns causes the WHOLE `class` attribute to be
// stripped. That is loud and simple. If it turns out to be too aggressive
// in practice, the fallback is to strip `class` from the allowlist
// entirely — the AI never needs to style its own output; we style via
// markdown + our own CSS.
const _CLICKJACK_CLASS_PATTERNS = [
  /(^|\s)fixed(\s|$)/i,
  /(^|\s)absolute(\s|$)/i,
  /(^|\s)sticky(\s|$)/i,
  /(^|\s)z-\d+(\s|$)/i,
  /(^|\s)inset-/i,
  /(^|\s)top-/i,
  /(^|\s)left-/i,
  /(^|\s)bottom-/i,
  /(^|\s)right-/i,
  /(^|\s)w-screen(\s|$)/i,
  /(^|\s)h-screen(\s|$)/i,
  /(^|\s)min-w-screen(\s|$)/i,
  /(^|\s)min-h-screen(\s|$)/i,
];

// Exported so sanitize.test.js can assert the list stays in sync with
// whatever Tailwind considers clickjack-capable if the stack ever moves.
export function isDangerousClass(classValue) {
  if (!classValue || typeof classValue !== 'string') return false;
  return _CLICKJACK_CLASS_PATTERNS.some((pattern) => pattern.test(classValue));
}

// One-time hook: force any surviving <a> element to open in a new tab with
// noopener noreferrer, AND strip dangerous class attributes. This mitigates
// reverse-tabnabbing on allowed URLs and clickjacking on AI-authored class
// strings. The hook is attached on module import and runs for every
// sanitize() call.
let _hookInstalled = false;
function ensureLinkHook() {
  if (_hookInstalled || typeof DOMPurify.addHook !== 'function') return;
  DOMPurify.addHook('afterSanitizeAttributes', (node) => {
    // Anti-tabnabbing on every anchor, regardless of original attributes.
    if (node.tagName === 'A') {
      node.setAttribute('target', '_blank');
      node.setAttribute('rel', 'noopener noreferrer');
    }
    // Clickjack defense on every class attribute (P2-C3).
    if (
      typeof node.hasAttribute === 'function' &&
      node.hasAttribute('class')
    ) {
      const classValue = node.getAttribute('class');
      if (isDangerousClass(classValue)) {
        node.removeAttribute('class');
      }
    }
  });
  _hookInstalled = true;
}

// --- DEC-050: user-visible trust boundary for external-provider content ---
//
// Backend search tools wrap attacker-influenced text (title, snippet, URL,
// citation, provider, section) in `<untrusted_external_source provider="...">
// ... </untrusted_external_source>` delimiters before handing it to the LLM.
// That wrapping is a PROMPT-INJECTION defense: the model is instructed to
// treat the wrapped content as data, not instructions.
//
// The model, being helpful, will often faithfully echo that wrapper back
// into its reply. Without the transform below, the end user would see the
// raw XML tags in their chat — ugly, and it obscures the fact that the
// content came from outside the Governium trust boundary.
//
// This transform converts each wrapped block into a Markdown blockquote
// with a "⚠ External source (<provider>):" label, which:
//   1. Gives the user a visual cue that the content is not first-party.
//   2. Is a proper Markdown construct that sanitizeAiText+react-markdown
//      render safely as a blockquote (no injection surface of its own).
//   3. Is applied BEFORE DOMPurify.sanitize, so any closing angle bracket
//      smuggled inside the wrapper body is still subject to the allowlist.
//
// Provider name is validated against the same regex the backend enforces
// (`^[a-z0-9_]+$`). A wrapper without `provider="..."` or with a provider
// that fails the regex renders as "External source (unknown)" — we never
// interpolate untrusted attribute text into the output.
const _UNTRUSTED_WRAPPER_RE = /<untrusted_external_source(?:\s+provider="([^"]*)")?>([\s\S]*?)<\/untrusted_external_source>/gi;
const _PROVIDER_NAME_RE = /^[a-z0-9_]+$/;

function replaceUntrustedWrapper(rawContent) {
  if (typeof rawContent !== 'string') return '';
  return rawContent.replace(_UNTRUSTED_WRAPPER_RE, (_match, rawProvider, body) => {
    const provider =
      rawProvider && _PROVIDER_NAME_RE.test(rawProvider) ? rawProvider : 'unknown';
    const quoted = body
      .trim()
      .split('\n')
      .map((line) => `> ${line}`)
      .join('\n');
    return `\n\n> **⚠ External source (${provider}):**\n${quoted}\n\n`;
  });
}

/**
 * Sanitise a block of AI-generated text that is about to be handed to
 * react-markdown. Returns a plain string. A null / undefined / non-string
 * input returns an empty string — we never pass raw objects to the renderer.
 *
 * Transform order (do not reorder):
 *   1. `replaceUntrustedWrapper` — DEC-050 visual trust boundary. Happens
 *      FIRST so that if the transform itself is ever bypassed (e.g. a
 *      malformed wrapper that doesn't match the regex), the raw text still
 *      falls through to DOMPurify and is sanitised as normal markdown.
 *   2. `DOMPurify.sanitize` — OWASP LLM02/LLM06 defense (compliance #63).
 *
 * @param {string} text - AI-generated markdown/plain text
 * @returns {string} sanitised text with unsafe HTML stripped
 */
export function sanitizeAiText(text) {
  if (text == null) return '';
  if (typeof text !== 'string') {
    try {
      text = String(text);
    } catch {
      return '';
    }
  }
  ensureLinkHook();
  const withTrustBoundary = replaceUntrustedWrapper(text);
  return DOMPurify.sanitize(withTrustBoundary, BASE_CONFIG);
}

/**
 * Sanitise a short plain label (e.g. a TIER tag extracted from a response).
 * Strips ALL HTML — only the text content survives.
 *
 * @param {string} text
 * @returns {string}
 */
export function sanitizePlainLabel(text) {
  if (text == null) return '';
  if (typeof text !== 'string') {
    try {
      text = String(text);
    } catch {
      return '';
    }
  }
  return DOMPurify.sanitize(text, {
    ALLOWED_TAGS: [],
    ALLOWED_ATTR: [],
    KEEP_CONTENT: true,
  });
}
