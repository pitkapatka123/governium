// Zut162Warning.jsx — Bulgarian Spatial Development Act, Art.162
//
// Whitepaper v1.3 §19 ("ЗУТ Чл.162 Author Supervision") and compliance item
// #31. Under Bulgarian law the original project designer has the exclusive
// right to supervise construction and approve/reject any deviations from
// their design. No other party — including this AI assistant — may propose,
// authorise, or modify design decisions.
//
// Phase 2 prompt rules already instruct the model to include this disclaimer
// on every design-related output. This component is the visible, accessible
// surface of that warning, so a user never mistakes an AI comment on a
// design document for an authoritative supervisory decision.
//
// Phase 4 wiring:
//   <Zut162Warning active={message.technical_scope} />
//
// P2-C5: `active` defaults to `false`. The previous default was `true`,
// which meant any caller that forgot to thread the prop would unilaterally
// show the warning on every message — the exact opposite of the intent
// (only show it when backend has stamped `technical_scope`). A default of
// `false` makes the opt-in semantics obvious.
//
// TODO(backend): the query Lambda does not yet emit a `technical_scope`
// boolean on responses. Until it does, the chat surface conditionally renders
// this banner when the message metadata carries that flag. When the backend
// starts stamping it, no frontend change is required.

export default function Zut162Warning({ active = false, className = '' }) {
  if (!active) return null;
  return (
    <div
      role="note"
      aria-label="Bulgarian Spatial Development Act Article 162 warning"
      className={`mb-2 px-3 py-2 border-l-4 border-orange-500 bg-orange-50 dark:bg-orange-950/30 text-[12px] leading-relaxed text-orange-900 dark:text-orange-200 rounded-r ${className}`}
    >
      <p className="font-semibold mb-1" lang="bg">
        &#9888;&#65039; Предупреждение по ЗУТ Чл.162
      </p>
      <p lang="bg">
        Техническата работа по чл.162 от ЗУТ изисква участието на лицензиран
        технически ръководител. Този инструмент не замества професионалната
        правоспособност и не може да одобрява промени в проектната
        документация.
      </p>
      <p className="mt-1 italic text-orange-800 dark:text-orange-300">
        (Bulgarian Spatial Development Act, Art.162: technical supervision
        requires a licensed technical manager. This tool does not substitute
        professional authority and cannot approve changes to design
        documentation.)
      </p>
    </div>
  );
}
