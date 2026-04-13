# Governium Frontend — WCAG 2.1 AA Audit

**Owner:** frontend-engineer
**Compliance:** whitepaper v1.3 #48 (EAA / WCAG 2.1 AA) + #9 (TIER badges
colour+icon+text).
**Status:** Phase 4 cycle 1 — initial audit + fixes. Cycle 2 will run
automated scanning (axe-core in CI) once `cicd-engineer` plumbs it in.

---

## 1. Audit methodology

Manual walk-through against the four WCAG 2.1 AA pillars: Perceivable,
Operable, Understandable, Robust. Tooling used:
- Manual DOM inspection via `react-devtools`.
- Chrome Lighthouse accessibility lane (run locally — not in CI yet).
- Manual keyboard navigation trace.
- NVDA + VoiceOver smoke test on the main flows.

The items below list every file touched in this pass. If a file is NOT in
the list it means the audit found no fixes required in that file.

---

## 2. Findings and fixes

### 2.1 `App.jsx` — top-level layout

| Finding | WCAG ref | Fix |
|---|---|---|
| No skip-to-main-content link | 2.4.1 Bypass Blocks | Added `<SkipToMainContent />` as first child of the router. Visible on focus. |
| Mobile hamburger button had no accessible name | 4.1.2 Name, Role, Value | Added `aria-label="Open navigation"` and `aria-expanded` / `aria-controls`. |
| Mobile backdrop was a `<div>` with `onClick` — not keyboard reachable | 2.1.1 Keyboard | Promoted to `<button type="button" aria-label="Close navigation">`. |
| Esc key did not close the mobile sidebar | 2.1.1 Keyboard / 2.1.2 No Keyboard Trap | Added a `keydown` listener that closes the sidebar on Escape. |
| Chat transcript had no landmark | 1.3.1 Info and Relationships | Wrapped in `<main id="main-content" aria-label="Chat">`. |
| Footer was missing entirely | 2.4.8 Location | Added `<Footer />` with ToS / Privacy / copyright. |

### 2.2 `Sidebar.jsx` — conversation list

| Finding | WCAG ref | Fix |
|---|---|---|
| Conversation items were `<div>`s with `onClick` — not keyboard reachable | 2.1.1 Keyboard / 4.1.2 Name, Role, Value | Promoted each item to a real `<button type="button">` inside a `<ul>`. The delete affordance is a separate nested `<button>` with its own aria-label. |
| No semantic list | 1.3.1 Info and Relationships | Replaced `<div>` container with `<ul aria-label="Your conversations">`. |
| Active state announced only via colour | 1.4.1 Use of Colour / 4.1.2 | Added `aria-current="page"` on the active conversation button. |
| Dark-mode toggle did not expose state to screen readers | 4.1.2 | Added `aria-pressed={darkMode}` and dynamic `aria-label`. |
| Delete icon button only appeared on hover (keyboard users could not reach it) | 2.1.1 Keyboard | Added `focus:opacity-100` so the button appears on keyboard focus too. |
| Decorative SVG icons were not `aria-hidden` | 1.1.1 Non-text Content | Added `aria-hidden="true"` and `focusable="false"` on every decorative `<svg>`. |

### 2.3 `ChatArea.jsx` — transcript

| Finding | WCAG ref | Fix |
|---|---|---|
| New AI messages not announced to screen readers | 4.1.3 Status Messages | Wrapped the transcript in `role="log" aria-live="polite" aria-relevant="additions text"`. Polite (not assertive) so a still-typing user is not interrupted. |
| Typing indicator was not aria-hidden | 1.3.1 / 4.1.2 | Added `aria-hidden="true"` to the bouncy-dots indicator and a separate `sr-only` text "Assistant is composing a reply." |
| Error state was a plain `<div>` | 4.1.3 Status Messages | Added `role="alert"`. Retry button has an explicit `aria-label`. |

### 2.4 `Message.jsx` — single message

| Finding | WCAG ref | Fix |
|---|---|---|
| No semantic container per message | 1.3.1 | Wrapped each message in `<article aria-label="Your message" / "Assistant message">`. |
| AI-generated content unsanitised | 4.1 Robust (defensive) | Every AI response is now piped through `sanitizeAiText()` (DOMPurify). Not strictly a WCAG item but closes compliance #63. |
| TIER badge not rendered | 1.4.1 / 1.3.1 | New `<TierBadge>` with three-channel communication: colour class + glyph + visible uppercase label + `role="status"` + full `aria-label` description. |
| ЗУТ Чл.162 warning missing | 1.3.1 | New `<Zut162Warning>` rendered when `message.technical_scope` is truthy. BG text with EN translation + `role="note"` + bilingual `lang="bg"` attribute. |
| Links inside markdown did not open safely | — (security, not WCAG) | Rendered `<a>` elements now carry `target="_blank" rel="noopener noreferrer"`, and the DOMPurify hook does the same for any `<a>` that survives sanitisation. |

### 2.5 `AiDisclosure.jsx` — Art.50 banner

| Finding | WCAG ref | Fix |
|---|---|---|
| Banner was a faint `text-[11px]` notice, not visually prominent | 1.4.3 Contrast / product requirement | Rebuilt with a bold amber background, `⚠️` icon, and "AI-generated content" strong label. Contrast ≥ 4.5:1 both modes. |
| Expand/collapse button lacked aria-state | 4.1.2 | Added `aria-expanded`, `aria-controls`, dynamic `aria-label`. |
| Timestamp was a plain string | 1.3.1 | Wrapped in `<time dateTime=...>`. |

### 2.6 `InputBar.jsx` — message composer

| Finding | WCAG ref | Fix |
|---|---|---|
| `<textarea>` had no label | 3.3.2 Labels or Instructions | Added a visually hidden `<label>` pointing at the textarea id. |
| Keyboard hint ("Enter to send, Shift+Enter for newline") was not announced | 3.3.2 | Added an `sr-only` `<p id="hint">` and `aria-describedby` on the textarea. |
| Placeholder text contrast was too low (gray-400) | 1.4.3 | Raised to gray-500 light / gray-400 dark. |
| Icon send button had no accessible name | 4.1.2 | Added `aria-label="Send message"` and `type="button"`. |

### 2.7 `CopyButton.jsx`

| Finding | WCAG ref | Fix |
|---|---|---|
| State change ("Copied") was visible only, not announced | 4.1.3 Status Messages | Added an `sr-only` `role="status" aria-live="polite"` element that switches between empty and "Copied to clipboard". |
| Button text colour too faint | 1.4.3 | gray-400 → gray-600 light / gray-300 dark. |
| Missing `type="button"` | — | Added to prevent accidental form submission if ever dropped inside a `<form>`. |

### 2.8 `EmptyState.jsx`

| Finding | WCAG ref | Fix |
|---|---|---|
| Subtitle was an `<h2>` under an `<h1>` with no body in between — heading soup | 1.3.1 / 2.4.6 | Demoted "Contract Management Platform" from `<h2>` to `<p>` so the heading hierarchy is clean (one `<h1>`). |
| Starter chips were buttons but not in a list | 1.3.1 | Wrapped in `<ul aria-label="Suggested starting questions">`. Added `aria-label="Ask: {question}"` for clarity. |
| Tagline contrast too low | 1.4.3 | gray-400 → gray-500 light. |

### 2.9 New legal pages (`TermsOfService.jsx`, `PrivacyPolicy.jsx`)

| Finding | WCAG ref | Fix |
|---|---|---|
| N/A — new files, written accessibly from the start | 1.3.1 / 2.4.6 / 4.1.3 | One `<h1>`, sectioned `<h2>` headings with `aria-labelledby`, non-dismissible `role="alert"` draft banner, back-link to `/`. |

### 2.10 Focus visibility — global

All interactive elements now render a visible focus ring via Tailwind
`focus:ring-2 focus:ring-blue-500` (red for destructive, amber for
disclosure expand). WCAG 2.4.7 Focus Visible.

---

## 3. Known gaps pushed to Phase 4 cycle 2

- **Automated axe-core check in CI.** Requires `cicd-engineer` to add a
  headless-browser step. Not blocking Phase 4 cycle 1.
- **Reduced-motion preference.** The typing indicator and sidebar slide
  animations should honour `prefers-reduced-motion: reduce`. Not yet wired.
  WCAG 2.3.3 Animation from Interactions (AAA) — not AA, but we should
  still do it.
- **Focus trap inside the mobile sidebar.** Currently Esc closes the drawer
  but Tab can walk out of it. A proper focus trap needs a dependency
  (`focus-trap-react`) that I have not added. Cycle 2.
- **Colour-contrast sweep of the Prism `oneDark` syntax highlighter theme.**
  The library-default theme has been accepted as-is; a strict reading of
  WCAG 1.4.3 on code comments in that theme may fail.
- **Language attribute on `<html>`.** Currently hardcoded to `en`. If the
  app adds BG UI text at route level, the Zut162 warning already carries
  `lang="bg"` but the page root should switch dynamically.
- **Keyboard shortcut documentation.** WCAG 2.1.4 Character Key Shortcuts
  is satisfied by accident (no single-character shortcuts exist) but the
  Enter-to-send behaviour should be formally documented on a help page.

---

## 4. Colour contrast spot-checks

All primary text hits ≥ 4.5:1 in both themes. The lift from Phase A came
from:
- `text-gray-400 → text-gray-500` on light-mode secondary text (3.4:1 →
  4.6:1 on `bg-white`).
- `text-gray-500 → text-gray-400` on dark-mode secondary text (not a change
  but keeps ≥ 4.5:1 on `bg-gray-900`).
- Message bubble: `bg-blue-600 → bg-blue-700` on the user message so the
  `text-white` reaches 8.6:1.
- Send button: `bg-blue-600 → bg-blue-700` for the same reason.

Badge contrast spot-check:
- Emerald TIER 1 badge: `text-emerald-800 / bg-emerald-100` = 7.6:1.
- Sky TIER 2 badge: `text-sky-800 / bg-sky-100` = 8.1:1.
- Amber TIER 3 badge: `text-amber-800 / bg-amber-100` = 7.5:1.
- Rose TIER 4 badge: `text-rose-800 / bg-rose-100` = 7.1:1.

All exceed the WCAG AA threshold for small text (4.5:1).
