// SkipToMainContent.jsx — WCAG 2.1 §2.4.1 Bypass Blocks.
//
// A skip link is the first tab-stop on the page. When focused it becomes
// visible and lets keyboard/screen-reader users jump past the sidebar and
// page chrome directly to the main content region. When not focused it is
// visually hidden but still in the DOM so the screen reader can announce it.
//
// Targets: any element with id="main-content" (every routed page renders
// that id on its top-level <main>).

export default function SkipToMainContent() {
  return (
    <a
      href="#main-content"
      className="sr-only focus:not-sr-only focus:fixed focus:top-2 focus:left-2 focus:z-50 focus:px-3 focus:py-2 focus:rounded focus:bg-blue-600 focus:text-white focus:outline-none focus:ring-2 focus:ring-blue-300"
    >
      Skip to main content
    </a>
  );
}
