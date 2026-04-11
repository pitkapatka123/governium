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
const ALLOWED_TAGS = [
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
  // Block data: and vbscript: URIs; allow http/https/mailto.
  ALLOWED_URI_REGEXP: /^(?:(?:https?|mailto):|#|\/)/i,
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

// One-time hook: force any surviving <a> element to open in a new tab with
// noopener noreferrer. This mitigates reverse-tabnabbing even on URLs we allow.
// The hook is attached on module import and runs for every sanitize() call.
let _hookInstalled = false;
function ensureLinkHook() {
  if (_hookInstalled || typeof DOMPurify.addHook !== 'function') return;
  DOMPurify.addHook('afterSanitizeAttributes', (node) => {
    if (node.tagName === 'A') {
      node.setAttribute('target', '_blank');
      node.setAttribute('rel', 'noopener noreferrer');
    }
  });
  _hookInstalled = true;
}

/**
 * Sanitise a block of AI-generated text that is about to be handed to
 * react-markdown. Returns a plain string. A null / undefined / non-string
 * input returns an empty string — we never pass raw objects to the renderer.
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
  return DOMPurify.sanitize(text, BASE_CONFIG);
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
