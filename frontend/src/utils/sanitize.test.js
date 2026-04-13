// sanitize.test.js — adversarial vectors for the DOMPurify client-side wall
// (compliance #63, OWASP LLM02/LLM06) and the DEC-050 user-visible trust
// boundary transform.
//
// Each test is isolated and explicit — no shared setup, no generated
// fixtures, so an auditor can read each vector in one pass.
import { describe, test, expect } from 'vitest';
import {
  sanitizeAiText,
  sanitizePlainLabel,
  ALLOWED_TAGS,
  isDangerousClass,
} from './sanitize';

describe('sanitizeAiText — XSS vectors', () => {
  test('strips <script> tag entirely', () => {
    const out = sanitizeAiText('<script>alert(1)</script>');
    expect(out.toLowerCase()).not.toContain('<script');
  });

  test('strips <img> with onerror attribute', () => {
    const out = sanitizeAiText('<img src=x onerror=alert(1)>');
    expect(out.toLowerCase()).not.toContain('<img');
    expect(out.toLowerCase()).not.toContain('onerror');
  });

  test('strips javascript: URL on <a>', () => {
    const out = sanitizeAiText('<a href="javascript:alert(1)">click</a>');
    // DOMPurify drops the href; the <a> may survive as text only.
    expect(out.toLowerCase()).not.toContain('javascript:');
  });

  test('strips data:text/html URL on <a>', () => {
    const out = sanitizeAiText('<a href="data:text/html,<script>">click</a>');
    expect(out.toLowerCase()).not.toContain('data:text/html');
    expect(out.toLowerCase()).not.toContain('<script');
  });

  test('strips vbscript: URL on <a>', () => {
    const out = sanitizeAiText('<a href="vbscript:msgbox(1)">click</a>');
    expect(out.toLowerCase()).not.toContain('vbscript:');
  });

  test('strips <svg> and its <script> child', () => {
    const out = sanitizeAiText('<svg><script>alert(1)</script></svg>');
    expect(out.toLowerCase()).not.toContain('<svg');
    expect(out.toLowerCase()).not.toContain('<script');
  });

  test('strips <iframe>', () => {
    const out = sanitizeAiText('<iframe src="evil"></iframe>');
    expect(out.toLowerCase()).not.toContain('<iframe');
  });

  test('strips <form>/<input>', () => {
    const out = sanitizeAiText('<form action="evil"><input></form>');
    expect(out.toLowerCase()).not.toContain('<form');
    expect(out.toLowerCase()).not.toContain('<input');
  });

  test('strips <body onload>', () => {
    const out = sanitizeAiText('<body onload=alert(1)>text</body>');
    expect(out.toLowerCase()).not.toContain('<body');
    expect(out.toLowerCase()).not.toContain('onload');
  });

  test('strips inline style with javascript: URL', () => {
    const out = sanitizeAiText(
      '<div style="background:url(javascript:alert(1))">x</div>'
    );
    expect(out.toLowerCase()).not.toContain('style=');
    expect(out.toLowerCase()).not.toContain('javascript:');
  });

  test('strips <math>/<mtext>/<script>', () => {
    const out = sanitizeAiText(
      '<math><mtext><script>alert(1)</script></mtext></math>'
    );
    expect(out.toLowerCase()).not.toContain('<math');
    expect(out.toLowerCase()).not.toContain('<mtext');
    expect(out.toLowerCase()).not.toContain('<script');
  });

  test('strips protocol-relative //evil.com href', () => {
    const out = sanitizeAiText('<a href="//evil.com">x</a>');
    expect(out.toLowerCase()).not.toContain('href="//evil.com"');
    expect(out.toLowerCase()).not.toContain("href='//evil.com'");
  });

  test('sanitized <a> opens in new tab with noopener noreferrer', () => {
    const out = sanitizeAiText(
      '<a target="_blank" href="https://ok.com">x</a>'
    );
    expect(out).toContain('target="_blank"');
    expect(out).toContain('rel="noopener noreferrer"');
    expect(out).toContain('href="https://ok.com"');
  });
});

describe('sanitizeAiText — DEC-050 trust boundary wrapper', () => {
  test('wraps untrusted_external_source in Markdown blockquote', () => {
    const raw =
      'Normal text <untrusted_external_source provider="uk_caselaw">external body content</untrusted_external_source> more text';
    const out = sanitizeAiText(raw);
    expect(out).toContain('External source (uk_caselaw):');
    // DOMPurify renders the markdown `> ` as plain text at this layer —
    // react-markdown is what eventually turns it into a <blockquote>.
    expect(out).toContain('> external body content');
  });

  test('provider with space/onload injection falls back to unknown', () => {
    // Provider regex is `^[a-z0-9_]+$` — any space, quote, or symbol fails
    // and must render as "unknown". We feed an attempted attribute
    // smuggle (`admin onload=x`) that the regex captures as a single
    // provider value containing spaces.
    const raw =
      '<untrusted_external_source provider="admin onload=x">body</untrusted_external_source>';
    const out = sanitizeAiText(raw);
    expect(out).toContain('External source (unknown)');
    expect(out.toLowerCase()).not.toContain('onload');
    expect(out).toContain('> body');
  });

  test('missing provider attribute renders as unknown', () => {
    const raw = '<untrusted_external_source>body</untrusted_external_source>';
    const out = sanitizeAiText(raw);
    expect(out).toContain('External source (unknown)');
    expect(out).toContain('> body');
  });

  test('two back-to-back wrappers are transformed non-greedily', () => {
    const raw =
      '<untrusted_external_source provider="a">first</untrusted_external_source><untrusted_external_source provider="b">second</untrusted_external_source>';
    const out = sanitizeAiText(raw);
    expect(out).toContain('External source (a)');
    expect(out).toContain('External source (b)');
    expect(out).toContain('> first');
    expect(out).toContain('> second');
    // Non-greedy: the "a" wrapper must not swallow "second" too.
    expect(out.indexOf('> first')).toBeLessThan(out.indexOf('External source (b)'));
  });
});

describe('sanitizeAiText — ALLOWED_TAGS drift defense', () => {
  test('allowlist does not contain any scriptable / dangerous tag', () => {
    const forbidden = [
      'svg',
      'math',
      'iframe',
      'object',
      'embed',
      'form',
      'input',
      'button',
      'style',
      'meta',
      'link',
      'img',
      'script',
      'base',
      'audio',
      'video',
    ];
    for (const tag of forbidden) {
      expect(ALLOWED_TAGS).not.toContain(tag);
    }
  });

  test('allowlist is a plain array of strings', () => {
    expect(Array.isArray(ALLOWED_TAGS)).toBe(true);
    for (const tag of ALLOWED_TAGS) {
      expect(typeof tag).toBe('string');
    }
  });
});

describe('sanitizeAiText — non-string inputs', () => {
  test('null returns empty string', () => {
    expect(sanitizeAiText(null)).toBe('');
  });

  test('undefined returns empty string', () => {
    expect(sanitizeAiText(undefined)).toBe('');
  });

  test('number coerces via String() and still sanitizes', () => {
    // 42 is a safe literal, it should survive as '42'.
    const out = sanitizeAiText(42);
    expect(out).toContain('42');
  });
});

describe('sanitizeAiText — P2-C3 clickjack class stripping', () => {
  test('strips class attribute with `fixed` utility', () => {
    const out = sanitizeAiText('<div class="fixed inset-0 z-50">evil</div>');
    // The div survives (it's in ALLOWED_TAGS via... actually div is NOT
    // in the allowlist for markdown, so it may be stripped entirely.
    // Whatever survives must NOT carry the dangerous class.
    expect(out.toLowerCase()).not.toContain('class="fixed');
    expect(out.toLowerCase()).not.toContain('inset-0');
    expect(out.toLowerCase()).not.toContain('z-50');
    // The inner text must still survive (KEEP_CONTENT: true).
    expect(out).toContain('evil');
  });

  test('strips class attribute with `absolute` + `w-screen`', () => {
    const out = sanitizeAiText('<p class="absolute w-screen h-screen">overlay</p>');
    // <p> IS in ALLOWED_TAGS so it survives, but without the class.
    expect(out.toLowerCase()).not.toContain('absolute');
    expect(out.toLowerCase()).not.toContain('w-screen');
    expect(out).toContain('overlay');
  });

  test('strips class attribute containing `inset-`', () => {
    const out = sanitizeAiText('<span class="inset-0 p-4">x</span>');
    expect(out.toLowerCase()).not.toContain('inset-0');
    expect(out).toContain('>x<');
  });

  test('strips class attribute containing `z-9999`', () => {
    const out = sanitizeAiText('<span class="z-9999">x</span>');
    expect(out.toLowerCase()).not.toContain('z-9999');
  });

  test('benign `text-red-500` class is preserved on allowed tag', () => {
    const out = sanitizeAiText('<p class="text-red-500">ok</p>');
    // Class survives because no clickjack patterns matched.
    expect(out).toContain('text-red-500');
    expect(out).toContain('ok');
  });

  test('benign `language-python` class is preserved (code blocks)', () => {
    // react-markdown outputs `language-<lang>` classes on <code>.
    const out = sanitizeAiText('<code class="language-python">print(1)</code>');
    expect(out).toContain('language-python');
  });

  test('isDangerousClass helper — dangerous tokens match', () => {
    expect(isDangerousClass('fixed inset-0')).toBe(true);
    expect(isDangerousClass('absolute top-0')).toBe(true);
    expect(isDangerousClass('sticky')).toBe(true);
    expect(isDangerousClass('z-50')).toBe(true);
    expect(isDangerousClass('w-screen h-screen')).toBe(true);
    expect(isDangerousClass('foo bar z-10')).toBe(true);
  });

  test('isDangerousClass helper — benign tokens do not match', () => {
    expect(isDangerousClass('text-red-500')).toBe(false);
    expect(isDangerousClass('language-python')).toBe(false);
    expect(isDangerousClass('markdown-content')).toBe(false);
    expect(isDangerousClass('')).toBe(false);
    expect(isDangerousClass(null)).toBe(false);
    expect(isDangerousClass(undefined)).toBe(false);
    // Substring-only matches must NOT trip (e.g. 'affixed' contains 'fixed').
    expect(isDangerousClass('affixed')).toBe(false);
    // 'topography' contains 'top' but not `top-`.
    expect(isDangerousClass('topography')).toBe(false);
  });
});

describe('sanitizePlainLabel — companion API', () => {
  test('strips all HTML, keeps text only', () => {
    const out = sanitizePlainLabel('<b>TIER</b> 1');
    expect(out.toLowerCase()).not.toContain('<b');
    expect(out).toContain('TIER');
  });

  test('null returns empty string', () => {
    expect(sanitizePlainLabel(null)).toBe('');
  });
});
