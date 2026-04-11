// Footer.jsx — minimal app footer linking legal pages.
//
// Compliance hook: the legal pages are stubs pending legal review (#17, #47),
// but the footer is always visible so a user (or auditor) can always reach
// the draft banners and see the non-ready state.
import { Link } from 'react-router-dom';

export default function Footer() {
  return (
    <footer
      aria-label="Site footer"
      className="flex items-center justify-center gap-3 px-4 py-2 text-[11px] text-gray-500 dark:text-gray-400 border-t border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900"
    >
      <Link
        to="/tos"
        className="hover:text-gray-700 dark:hover:text-gray-200 underline underline-offset-2 focus:outline-none focus:ring-2 focus:ring-blue-500 rounded"
      >
        Terms of Service
      </Link>
      <span aria-hidden="true">|</span>
      <Link
        to="/privacy"
        className="hover:text-gray-700 dark:hover:text-gray-200 underline underline-offset-2 focus:outline-none focus:ring-2 focus:ring-blue-500 rounded"
      >
        Privacy Policy
      </Link>
      <span aria-hidden="true">|</span>
      <span>&copy; 2026 Governium</span>
    </footer>
  );
}
