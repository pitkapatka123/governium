import json
import logging
from datetime import datetime

logger = logging.getLogger(__name__)


def generate_notice(classification_json: str) -> str:
    """
    Generate a bilingual contractual notice draft from classification data.

    All project-specific details (project name, contractor, location,
    contract standard) come from the classification_json — populated by
    the model from search results over the client's ingested contract.
    If any field is missing, a generic placeholder is used (multi-tenant
    safe; no brand-specific defaults).

    Ref: ADR #6 — zero hardcoded contract-standard content.
    Ref: Whitepaper Phase 5 — parameterize system prompt / notice templates.
    """
    try:
        data = json.loads(classification_json) if isinstance(classification_json, str) else classification_json
    except (json.JSONDecodeError, TypeError) as e:
        logger.error("Invalid classification JSON for notice generation: %s", e)
        return json.dumps({"error": "Invalid classification data."})

    clause = data.get("clause", "N/A")
    notice_type = data.get("notice_type", "Formal Notice")
    notice_type_bg = data.get("notice_type_bg", "Официално уведомление")
    due_date = data.get("due_date")
    days_remaining = data.get("days_remaining")
    summary = data.get("summary", "")
    summary_bg = data.get("summary_bg", "")
    primary_action = data.get("primary_action", "")
    primary_action_bg = data.get("primary_action_bg", "")
    responsible_level = data.get("responsible_level", "")
    deadline_urgency = data.get("deadline_urgency", data.get("urgency", ""))

    # Project details — from classification_json (model fills from search results)
    project_name = data.get("project_name", "[Project Name per Contract Data]")
    project_name_bg = data.get("project_name_bg", "[Наименование на проекта съгласно Договорните данни]")
    contractor_name = data.get("contractor_name", "[Contractor Name per Contract Data]")
    contractor_name_bg = data.get("contractor_name_bg", "[Наименование на Изпълнителя съгласно Договорните данни]")
    location = data.get("location", "[Location per Contract Data]")
    location_bg = data.get("location_bg", "[Местоположение съгласно Договорните данни]")
    contract_desc = data.get("contract_description", "[Contract Description per Contract Data]")
    contract_desc_bg = data.get("contract_description_bg", "[Описание на договора съгласно Договорните данни]")
    # Contract standard (e.g. "Red Book 1999", "MDB 2010", or whatever the
    # ingested contract identifies itself as). Must come from the model's
    # classification output, which must in turn come from search_contract
    # results. No brand-specific default here.
    contract_type = data.get("contract_type", "[Contract Standard per Contract Data]")
    contract_type_bg = data.get("contract_type_bg", "[Договорен стандарт съгласно Договорните данни]")

    today = datetime.now().date().isoformat()
    today_bg = datetime.now().date().strftime("%d.%m.%Y")
    ref_number = f"NOTICE/{clause.replace('.', '-')}/{today}"

    # Handle None due_date (clauses without fixed deadlines like 11.1)
    if due_date and due_date != "TO BE DETERMINED":
        try:
            due_date_bg = datetime.strptime(due_date, "%Y-%m-%d").strftime("%d.%m.%Y")
        except (ValueError, TypeError):
            due_date_bg = str(due_date)
        deadline_line_en = f"The deadline for response/action is: {due_date} ({days_remaining} days remaining)."
        deadline_line_bg = f"Крайният срок за отговор/действие е: {due_date_bg} (остават {days_remaining} дни)."
    else:
        deadline_line_en = "No fixed contractual deadline applies. Prompt action is required per the Contract."
        deadline_line_bg = "Няма фиксиран договорен срок. Необходимо е незабавно действие съгласно Договора."

    copies_to, copies_to_bg = "Contract Manager", "Договорен мениджър"
    if responsible_level == "Technical":
        copies_to, copies_to_bg = "Technical Manager", "Технически ръководител"
    elif responsible_level == "Site":
        copies_to, copies_to_bg = "Site Manager", "Ръководител на обекта"
    elif responsible_level == "Commissioning":
        copies_to, copies_to_bg = "Commissioning Manager", "Ръководител пуск и наладка"

    notice_en = f"""=====================================================
FORMAL NOTICE UNDER {contract_type.upper()}
=====================================================

Project:    {project_name}
Contract:   {contract_desc}
Location:   {location}

Date:       {today}
Reference:  {ref_number}

-----------------------------------------------------
TO:         Employer's Representative
            [Name and Address per Contract Data]

FROM:       Contractor
            {contractor_name}

SUBJECT:    {notice_type}
            Sub-clause {clause} — {contract_type}
-----------------------------------------------------

Dear Sir/Madam,

We hereby give notice pursuant to Sub-clause {clause} of the
Conditions of Contract ({contract_type}) in relation to the
following matter:

EVENT DESCRIPTION:
{summary}

CONTRACTUAL BASIS:
This notice is issued in accordance with Sub-clause {clause}
of the General Conditions. The Contractor reserves all rights
under the Contract in respect of this matter.

REQUIRED ACTION:
{primary_action}

DEADLINE:
This notice is submitted within the contractual time limit.
{deadline_line_en}

URGENCY LEVEL: {deadline_urgency}

The Contractor requests the Employer's Representative to
acknowledge receipt of this notice and respond within the
time limits prescribed under the Contract.

Yours faithfully,

_______________________________
[Authorized Signatory]
[Name and Title]
For and on behalf of the Contractor
{contractor_name}

_______________________________
[Contract Manager / PMO Lead]
[Name and Title]

Copies to:
- Project Manager
- Contract File
- {copies_to}
====================================================="""

    notice_bg = f"""=====================================================
ОФИЦИАЛНО УВЕДОМЛЕНИЕ ПО {contract_type_bg.upper()}
=====================================================

Проект:       {project_name_bg}
Договор:      {contract_desc_bg}
Местоположение: {location_bg}

Дата:         {today_bg}
Референция:   {ref_number}

-----------------------------------------------------
ДО:           Представител на Работодателя
              [Име и адрес съгласно Договорните данни]

ОТ:           Изпълнител
              {contractor_name_bg}

ОТНОСНО:      {notice_type_bg}
              Подклауза {clause} — {contract_type_bg}
-----------------------------------------------------

Уважаеми господине/госпожо,

С настоящото уведомяваме на основание подклауза {clause}
от Условията на договора ({contract_type_bg}) относно следния
въпрос:

ОПИСАНИЕ НА СЪБИТИЕТО:
{summary_bg if summary_bg else summary}

ДОГОВОРНО ОСНОВАНИЕ:
Настоящото уведомление се издава в съответствие с подклауза
{clause} от Общите условия. Изпълнителят запазва всичките си
права по Договора във връзка с този въпрос.

НЕОБХОДИМО ДЕЙСТВИЕ:
{primary_action_bg if primary_action_bg else primary_action}

КРАЕН СРОК:
Настоящото уведомление е подадено в рамките на договорния срок.
{deadline_line_bg}

НИВО НА СПЕШНОСТ: {deadline_urgency}

Изпълнителят отправя искане до Представителя на Работодателя
да потвърди получаването на настоящото уведомление и да отговори
в рамките на сроковете, предвидени по Договора.

С уважение,

_______________________________
[Упълномощен подписващ]
[Име и длъжност]
От името на Изпълнителя
{contractor_name_bg}

_______________________________
[Договорен мениджър / Ръководител ПМО]
[Име и длъжност]

Копия до:
- Ръководител проект
- Договорно досие
- {copies_to_bg}
====================================================="""

    logger.info("Generated notice %s for clause %s, due_date=%s, urgency=%s",
                ref_number, clause, due_date, deadline_urgency)

    return json.dumps({
        "notice_en": notice_en.strip(),
        "notice_bg": notice_bg.strip(),
        "reference_number": ref_number,
        "generated_date": today,
        "clause": clause,
        "status": "DRAFT — requires review and authorized signature before sending",
        "status_bg": "ЧЕРНОВА — изисква преглед и подпис от упълномощено лице преди изпращане"
    }, ensure_ascii=False)
