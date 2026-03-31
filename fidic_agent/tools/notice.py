import json
from datetime import datetime


def generate_notice(classification_json: str) -> str:
    try:
        data = json.loads(classification_json) if isinstance(classification_json, str) else classification_json
    except (json.JSONDecodeError, TypeError):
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
    today = datetime.now().date().isoformat()
    today_bg = datetime.now().date().strftime("%d.%m.%Y")
    ref_number = f"FEC-POP/NOTICE/{clause.replace('.', '-')}/{today}"

    # FIX: Handle None due_date (clauses without fixed deadlines like 11.1)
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
FORMAL NOTICE UNDER FIDIC SILVER BOOK (EPC/TURNKEY)
Second Edition 2017
=====================================================

Project:    FEC Popovich — Solar Power Plant 17.082 MWp
Contract:   EPC/Turnkey Contract for Design, Build and
            Commissioning of Photovoltaic Power Plant
Location:   s. Popovich, Byala Municipality, Varna, Bulgaria

Date:       {today}
Reference:  {ref_number}

-----------------------------------------------------
TO:         Employer's Representative
            [Name and Address per Contract Data]

FROM:       Contractor
            [Contractor Name per Contract Data]
            SOLAR PARK POPOVICH AD

SUBJECT:    {notice_type}
            Sub-clause {clause} — FIDIC Silver Book 2017
-----------------------------------------------------

Dear Sir/Madam,

We hereby give notice pursuant to Sub-clause {clause} of the
Conditions of Contract (FIDIC Silver Book, EPC/Turnkey,
Second Edition 2017) in relation to the following matter:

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
SOLAR PARK POPOVICH AD

_______________________________
[Contract Manager / PMO Lead]
[Name and Title]

Copies to:
- Project Manager
- Contract File
- {copies_to}
====================================================="""

    notice_bg = f"""=====================================================
ОФИЦИАЛНО УВЕДОМЛЕНИЕ ПО ФИДИК СРЕБЪРНА КНИГА
(EPC/ПРОЕКТИРАНЕ-СТРОИТЕЛСТВО)
Второ издание 2017
=====================================================

Проект:       ФЕЦ Попович — Соларна електроцентрала 17,082 MWp
Договор:      EPC/Turnkey договор за проектиране, строителство
              и въвеждане в експлоатация на фотоволтаична
              електроцентрала
Местоположение: с. Попович, общ. Бяла, обл. Варна, България

Дата:         {today_bg}
Референция:   {ref_number}

-----------------------------------------------------
ДО:           Представител на Работодателя
              [Име и адрес съгласно Договорните данни]

ОТ:           Изпълнител
              [Наименование на Изпълнителя съгласно Договорните данни]
              СОЛАРЕН ПАРК ПОПОВИЧ АД

ОТНОСНО:      {notice_type_bg}
              Подклауза {clause} — ФИДИК Сребърна книга 2017
-----------------------------------------------------

Уважаеми господине/госпожо,

С настоящото уведомяваме на основание подклауза {clause}
от Условията на договора (ФИДИК Сребърна книга, EPC/Turnkey,
Второ издание 2017) относно следния въпрос:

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
СОЛАРЕН ПАРК ПОПОВИЧ АД

_______________________________
[Договорен мениджър / Ръководител ПМО]
[Име и длъжност]

Копия до:
- Ръководител проект
- Договорно досие
- {copies_to_bg}
====================================================="""

    return json.dumps({
        "notice_en": notice_en.strip(),
        "notice_bg": notice_bg.strip(),
        "reference_number": ref_number,
        "generated_date": today,
        "clause": clause,
        "status": "DRAFT — requires review and authorized signature before sending",
        "status_bg": "ЧЕРНОВА — изисква преглед и подпис от упълномощено лице преди изпращане"
    }, ensure_ascii=False)
