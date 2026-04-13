// TermsOfService.jsx — Phase 4 compliance item #47 (whitepaper v1.3).
//
// This is a STRUCTURED PLACEHOLDER, not legal copy. Every section body is
// intentionally the single sentence "This section pending legal review." The
// banner at the top of the page is non-dismissible and must survive any
// future styling pass until the legal review is complete.
//
// Do NOT replace the placeholder text with drafted legal content without a
// signed-off review. The compliance map (#47) calls for "Publish ToS and
// Privacy Policy after legal review" — until that happens, this page exists
// only to (a) reserve the route, (b) document the required section
// structure, and (c) advertise the non-ready state to any user who follows
// a footer link.
import { Link } from 'react-router-dom';

function Section({ id, title, children }) {
  return (
    <section aria-labelledby={id} className="mb-6">
      <h2
        id={id}
        className="text-lg font-semibold text-gray-900 dark:text-gray-100 mb-2"
      >
        {title}
      </h2>
      <div className="text-sm text-gray-700 dark:text-gray-300">{children}</div>
    </section>
  );
}

const PENDING = 'This section pending legal review.';

export default function TermsOfService() {
  return (
    <main
      id="main-content"
      className="min-h-full overflow-y-auto bg-white dark:bg-gray-900 px-6 py-8"
    >
      <div className="max-w-3xl mx-auto">
        {/* Draft banner — non-dismissible */}
        <div
          role="alert"
          aria-labelledby="tos-draft-banner"
          className="mb-6 px-4 py-3 border-2 border-amber-500 bg-amber-100 dark:bg-amber-950/60 text-amber-900 dark:text-amber-200 rounded-lg"
        >
          <p
            id="tos-draft-banner"
            className="font-bold uppercase tracking-wide"
          >
            Draft — not legal advice — pending legal review
          </p>
          <p className="text-sm mt-1">
            This document is a placeholder. It is not enforceable, has not
            been reviewed by counsel, and must not be relied upon. Contact
            legal@governium.ai for the operative terms.
          </p>
        </div>

        <header className="mb-8">
          <h1 className="text-2xl font-bold text-gray-900 dark:text-white">
            Terms of Service
          </h1>
          <p className="text-sm text-gray-500 dark:text-gray-400 mt-1">
            Governium — Contract Management Platform
          </p>
        </header>

        <Section id="tos-acceptance" title="1. Acceptance of Terms">
          <p>{PENDING}</p>
        </Section>
        <Section id="tos-service" title="2. Description of the Service">
          <p>{PENDING}</p>
        </Section>
        <Section id="tos-eligibility" title="3. Eligibility and Account">
          <p>{PENDING}</p>
        </Section>
        <Section id="tos-permitted" title="4. Permitted Use">
          <p>{PENDING}</p>
        </Section>
        <Section id="tos-prohibited" title="5. Prohibited Use">
          <p>{PENDING}</p>
        </Section>
        <Section id="tos-ai-disclosure" title="6. AI-Generated Content Disclosure">
          <p>{PENDING}</p>
        </Section>
        <Section id="tos-limitation" title="7. Limitation of Liability">
          <p>{PENDING}</p>
        </Section>
        <Section id="tos-indemnity" title="8. Indemnification">
          <p>{PENDING}</p>
        </Section>
        <Section id="tos-ip" title="9. Intellectual Property">
          <p>{PENDING}</p>
        </Section>
        <Section id="tos-termination" title="10. Termination">
          <p>{PENDING}</p>
        </Section>
        <Section id="tos-law" title="11. Governing Law (European Union / Republic of Bulgaria)">
          <p>{PENDING}</p>
        </Section>
        <Section id="tos-disputes" title="12. Dispute Resolution">
          <p>{PENDING}</p>
        </Section>
        <Section id="tos-contact" title="13. Contact">
          <p>{PENDING}</p>
        </Section>

        <p className="mt-8 text-sm">
          <Link
            to="/"
            className="text-blue-600 dark:text-blue-400 underline focus:outline-none focus:ring-2 focus:ring-blue-500 rounded"
          >
            &larr; Back to the app
          </Link>
        </p>
      </div>
    </main>
  );
}
