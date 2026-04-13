// PrivacyPolicy.jsx — Phase 4 compliance items #17 + #47 (whitepaper v1.3).
//
// Like TermsOfService.jsx, this is a STRUCTURED PLACEHOLDER. Section
// headings enumerate the items the GDPR Art.13/14 privacy notice must
// contain (controller, purposes, recipients, transfers, retention, rights,
// supervisory authority). Section bodies are the single sentence
// "This section pending legal review." until counsel reviews and signs off.
//
// Do NOT populate with drafted legal content without a signed-off review.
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

export default function PrivacyPolicy() {
  return (
    <main
      id="main-content"
      className="min-h-full overflow-y-auto bg-white dark:bg-gray-900 px-6 py-8"
    >
      <div className="max-w-3xl mx-auto">
        {/* Draft banner — non-dismissible */}
        <div
          role="alert"
          aria-labelledby="privacy-draft-banner"
          className="mb-6 px-4 py-3 border-2 border-amber-500 bg-amber-100 dark:bg-amber-950/60 text-amber-900 dark:text-amber-200 rounded-lg"
        >
          <p
            id="privacy-draft-banner"
            className="font-bold uppercase tracking-wide"
          >
            Draft — not legal advice — pending legal review
          </p>
          <p className="text-sm mt-1">
            This document is a placeholder. It is not enforceable, has not
            been reviewed by counsel, and does not constitute the privacy
            notice required by GDPR Art.13/14. Contact{' '}
            <span className="whitespace-nowrap">dpo@governium.ai</span> for the
            operative policy.
          </p>
        </div>

        <header className="mb-8">
          <h1 className="text-2xl font-bold text-gray-900 dark:text-white">
            Privacy Policy
          </h1>
          <p className="text-sm text-gray-500 dark:text-gray-400 mt-1">
            Governium — Contract Management Platform
          </p>
        </header>

        <Section id="privacy-controller" title="1. Data Controller and Contact Details">
          <p>{PENDING}</p>
        </Section>
        <Section id="privacy-dpo" title="2. Data Protection Officer">
          <p>{PENDING}</p>
        </Section>
        <Section id="privacy-collected" title="3. Personal Data We Collect">
          <p>{PENDING}</p>
        </Section>
        <Section id="privacy-purposes" title="4. Purposes of Processing">
          <p>{PENDING}</p>
        </Section>
        <Section id="privacy-legal-basis" title="5. Legal Basis (GDPR Art.6)">
          <p>{PENDING}</p>
        </Section>
        <Section id="privacy-recipients" title="6. Recipients and Processors">
          <p>{PENDING}</p>
        </Section>
        <Section id="privacy-transfers" title="7. International Transfers (GDPR Art.44-46)">
          <p>{PENDING}</p>
        </Section>
        <Section id="privacy-retention" title="8. Retention Periods">
          <p>{PENDING}</p>
        </Section>
        <Section
          id="privacy-rights"
          title="9. Your Rights Under GDPR Art.15-22"
        >
          <p>{PENDING}</p>
          <ul className="list-disc pl-5 mt-2 text-xs text-gray-600 dark:text-gray-400">
            <li>Right of access (Art.15)</li>
            <li>Right to rectification (Art.16)</li>
            <li>Right to erasure / "right to be forgotten" (Art.17)</li>
            <li>Right to restriction of processing (Art.18)</li>
            <li>Right to data portability (Art.20)</li>
            <li>Right to object (Art.21)</li>
            <li>
              Right not to be subject to automated decision-making (Art.22)
            </li>
          </ul>
        </Section>
        <Section id="privacy-automated" title="10. Automated Decision-Making and AI">
          <p>{PENDING}</p>
        </Section>
        <Section id="privacy-cookies" title="11. Cookies and Similar Technologies">
          <p>{PENDING}</p>
        </Section>
        <Section id="privacy-security" title="12. Security of Processing (GDPR Art.32)">
          <p>{PENDING}</p>
        </Section>
        <Section id="privacy-supervisory" title="13. Supervisory Authority (КЗЛД, Bulgaria)">
          <p>{PENDING}</p>
        </Section>
        <Section id="privacy-changes" title="14. Changes to This Notice">
          <p>{PENDING}</p>
        </Section>
        <Section id="privacy-law" title="15. Governing Law (European Union / Republic of Bulgaria)">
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
