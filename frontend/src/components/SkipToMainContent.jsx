// SkipToMainContent.jsx — WCAG 2.1 §2.4.1 Bypass Blocks.
//
// A skip link is the first tab-stop on the page. When focused it becomes
// visible and lets keyboard / screen-reader users jump past the sidebar
// and page chrome directly to the `<main>` content region. When not
// focused it is visually hidden (sr-only) but still in the DOM so the
// screen reader can announce it.
//
// Implementation note: the obvious `href="#main-content"` does NOT work
// under `HashRouter`, because the router owns the fragment and navigating
// to `#main-content` clobbers the route. We instead wire an `onClick`
// that preventDefault's and programmatically focuses the landmark by id.
// `tabindex="-1"` is added on the fly if the target isn't already
// focusable so `main.focus()` actually moves the caret.
//
// Targets: any element with id="main-content" (every routed page renders
// that id on its top-level <main>).

export default function SkipToMainContent() {
  const onClick = (e) => {
    e.preventDefault();
    const main = document.getElementById('main-content');
    if (main) {
      if (!main.hasAttribute('tabindex')) {
        main.setAttribute('tabindex', '-1');
      }
      main.focus({ preventScroll: false });
      main.scrollIntoView({ block: 'start' });
    }
  };
  return (
    <a
      href="#"
      onClick={onClick}
      className="sr-only focus:not-sr-only focus:absolute focus:top-2 focus:left-2 focus:z-50 focus:bg-amber-500 focus:text-white focus:px-4 focus:py-2 focus:rounded"
    >
      Skip to main content
    </a>
  );
}
