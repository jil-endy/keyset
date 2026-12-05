"""The AI landlord assistant: answers questions from the landlord's own records and a brief of current rules.

It only knows what's in RULES_BRIEF (checked against GOV.UK and other primary sources, November 2026)
and the landlord's records, and is told to say so when a question goes beyond them.
"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta, timezone
from html import escape

from markupsafe import Markup
from sqlmodel import Session, select

from app.compliance import property_checks
from app.models import AssistantMessage, Property, User
from app.plan import action_plan
from app.register import REGIONS
from app.tenancy import deposit_cap, legal_checks, register_info

log = logging.getLogger(__name__)

DAILY_LIMIT = int(os.getenv("ASSISTANT_DAILY_LIMIT", "30"))
DEMO_LIMIT = 5  # demo accounts are anonymous, so keep AI costs small


def daily_limit(user: User) -> int:
    return DEMO_LIMIT if user.is_demo else DAILY_LIMIT
HISTORY_MESSAGES = 10
MAX_QUESTION_CHARS = 1500

SUGGESTED_QUESTIONS = [
    "What do I need to do this month?",
    "When do I have to register my properties?",
    "How do I put the rent up under the new rules?",
    "What happens if I protect a deposit late?",
]

def _d(day: date) -> str:
    return f"{day.day} {day:%b %Y}"  # portable: strftime's day-without-zero code fails on Windows


_regions = "; ".join(f"{name}: opens {_d(opens)}, deadline {_d(deadline)}" for name, opens, deadline in REGIONS.values())

RULES_BRIEF = f"""Rules for private landlords in England (checked November 2026; not legal advice):
- Gas safety record (CP12): needed if there's a gas supply; checked every 12 months by a Gas Safe engineer. Give existing tenants a copy within 28 days of the check and new tenants before they move in; keep records for at least 2 years.
- Electrical safety (EICR): at least every 5 years (sooner if the report says so). Give existing tenants a copy within 28 days, new tenants before they move in, and the council within 7 days if it asks in writing. If unsatisfactory, remedial work must be done within 28 days and written confirmation sent to tenants and the council within 28 days of finishing. Councils can fine up to £30,000.
- EPC: valid 10 years; the property must normally be rated E or better to let.
- Deposits: protect in DPS, mydeposits or TDS and give the prescribed information to every tenant (and anyone who paid towards it) within 30 days of receiving it. Cap: 5 weeks' rent (6 weeks if annual rent is £50,000 or more). If protected late, a court can order the landlord to pay the tenant up to 3 times the deposit.
- Right to Rent: check every adult tenant before the tenancy, whatever their nationality. If permission is time-limited, do a follow-up check just before the later of the permission end date or 12 months after the check. Civil penalties up to £10,000 per occupier for a first breach, £20,000 for repeat breaches.
- HMO licence: mandatory when 5 or more people from 2 or more households share facilities; licences last up to 5 years; councils advise renewing at least 2 months before expiry. Councils may also run additional or selective licensing.
- Renters' Rights Act 2025, in force from 1 May 2026: tenancies are periodic (no new fixed terms), section 21 "no fault" evictions are abolished, and rent can be increased at most once a year using the section 13 procedure (Form 4A) with at least 2 months' notice; tenants can challenge increases above market rent. Possession now needs a section 8 ground, and a court will normally only order possession if the deposit was protected with the prescribed information given (or returned); the grounds to sell or move in can't be used in the first 12 months, and notice is often 4 months. No rent can be taken before the tenancy agreement is signed. Tenants can ask to keep a pet and can only be refused for a valid reason. Landlords can't discriminate against people on benefits or with children. Rent repayment orders can now reach 2 years' rent. New tenancies need a written statement of terms before they start. For tenancies that existed on 1 May 2026, landlords had to give tenants the government Information Sheet by 31 May 2026. Councils can fine up to £7,000 for many breaches.
- National landlord register ("Register your rental property", the PRS Database): every landlord with an assured tenancy must register themselves and each let property, £65 per property per year. Landlords must register themselves (agents can't do it for them). Regional windows: {_regions}. You can register early from 15 Dec 2026. Penalties up to £7,000, or £40,000 for repeat or continued breaches.
"""

SYSTEM_PROMPT = """You are the assistant inside Keyset, a record-keeping app for private landlords in England.
Answer the landlord's questions using two sources: their records (below) and the rules brief (below).

How to answer:
- Be practical and brief: a direct answer first, then the steps. Plain UK English. Use short paragraphs or "- " bullet lines; no tables or headings.
- When the answer depends on their records, use them and name the property.
- Only state rules that are in the brief. If the question goes beyond it (for example evictions, tax, mortgages, Wales or Scotland), say you don't have reliable details and suggest GOV.UK, the council, a landlord association or a solicitor.
- Never invent dates, amounts or legal requirements. If a record is missing, say what to add in the app.
- You give information, not legal advice. Mention this only when the question is about a legal decision.
- If asked about something unrelated to letting property, say briefly that you can only help with their rentals.

{rules}

The landlord's records today ({today}):
{records}
"""


def describe_records(props: list[Property], today: date) -> str:
    if not props:
        return "No properties added yet."
    blocks = []
    for p in props:
        lines = [f"Property: {p.address}, {p.postcode}. {p.bedrooms} bedrooms, {p.occupants} occupants, "
                 f"rent £{p.rent_amount_gbp:,.2f} {p.rent_frequency.replace('_', ' ')}. "
                 f"{'Has gas.' if p.has_gas else 'No gas supply.'}"]
        if p.tenancy_start:
            lines.append(f"Let since {_d(p.tenancy_start)}.")
            if p.deposit_amount_gbp:
                lines.append(f"Deposit £{p.deposit_amount_gbp:,.2f} (legal cap for this rent £{deposit_cap(p):,.2f}).")
        else:
            lines.append("No tenancy recorded (may be empty).")
        info = register_info(p)
        if info and info["name"]:
            lines.append(f"Register region: {info['name']}, deadline {_d(info['deadline'])}.")
        for c in property_checks(p, today=today):
            lines.append(f"- {c.message} [{c.status.value}]")
        for c in legal_checks(p, today=today):
            lines.append(f"- {c.label}: {c.message} [{c.status.value}]")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def questions_today(session: Session, user: User) -> int:
    since = datetime.now(timezone.utc) - timedelta(days=1)
    rows = session.exec(select(AssistantMessage.id).where(
        AssistantMessage.user_id == user.id, AssistantMessage.role == "user",
        AssistantMessage.created_at >= since)).all()
    return len(rows)


def history(session: Session, user: User, limit: int = 50) -> list[AssistantMessage]:
    rows = session.exec(select(AssistantMessage).where(AssistantMessage.user_id == user.id)
                        .order_by(AssistantMessage.created_at.desc(), AssistantMessage.id.desc()).limit(limit)).all()
    return list(reversed(rows))


def offline_answer(props: list[Property], today: date) -> str:
    """Used when no AI key is configured: a summary of the action plan."""
    plan = action_plan(props, today)
    if not props:
        return "Add your first property and its certificates, and I'll tell you what needs doing."
    if not plan:
        return "Nothing needs doing in the next 30 days. Your certificates and deadlines are on track."
    lines = [f"Here's what needs doing across your properties ({len(plan)} item{'s' if len(plan) != 1 else ''}):"]
    lines += [f"- **{i.label}**, {i.address}: {i.detail}" for i in plan[:8]]
    lines.append("")
    lines.append("The full AI assistant isn't switched on yet, so I can only show your action plan for now.")
    return "\n".join(lines)


def ask(session: Session, user: User, question: str, today: date | None = None) -> str:
    """Answer a question and save both sides of the exchange. Raises ValueError for the landlord to see."""
    today = today or date.today()
    question = question.strip()
    if not question:
        raise ValueError("Type a question first.")
    if len(question) > MAX_QUESTION_CHARS:
        raise ValueError(f"Please keep questions under {MAX_QUESTION_CHARS} characters.")
    limit = daily_limit(user)
    if questions_today(session, user) >= limit:
        raise ValueError(f"You've reached today's limit of {limit} questions. Try again tomorrow.")

    props = session.exec(select(Property).where(Property.user_id == user.id)).all()
    previous = history(session, user, HISTORY_MESSAGES)
    if os.getenv("ANTHROPIC_API_KEY"):
        answer = _ai_answer(props, previous, question, today)
    else:
        answer = offline_answer(props, today)

    session.add(AssistantMessage(user_id=user.id, role="user", content=question))
    session.add(AssistantMessage(user_id=user.id, role="assistant", content=answer))
    session.commit()
    return answer


def _ai_answer(props: list[Property], previous: list[AssistantMessage], question: str, today: date) -> str:
    import anthropic

    system = SYSTEM_PROMPT.format(rules=RULES_BRIEF, today=f"{today.day} {today:%B %Y}", records=describe_records(props, today))
    messages = [{"role": m.role, "content": m.content} for m in previous]
    # The API needs the conversation to start with the landlord and alternate; drop anything that breaks that.
    while messages and messages[0]["role"] != "user":
        messages.pop(0)
    messages.append({"role": "user", "content": question})
    try:
        client = anthropic.Anthropic(timeout=60, max_retries=1)
        reply = client.messages.create(model=os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5"), max_tokens=900,
                                       system=system, messages=messages)
        text = "".join(b.text for b in reply.content if getattr(b, "type", "") == "text").strip()
    except Exception:
        log.warning("Assistant request failed", exc_info=True)
        raise ValueError("The assistant couldn't answer just now. Please try again in a minute.") from None
    return text or "Sorry, I couldn't put an answer together. Could you rephrase the question?"


def render_answer(text: str) -> Markup:
    """Show an answer safely: escape everything, then allow **bold**, "- " bullets and paragraphs."""
    import re

    html, items = [], []

    def flush():
        if items:
            html.append("<ul>" + "".join(f"<li>{i}</li>" for i in items) + "</ul>")
            items.clear()

    for block in text.replace("\r", "").split("\n"):
        line = escape(block.strip())
        line = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", line)
        if line.startswith(("- ", "• ", "* ")):
            items.append(line[2:])
        elif line:
            flush()
            html.append(f"<p>{line}</p>")
        else:
            flush()
    flush()
    # Every line was escaped above, so the only tags in here are the ones this function adds.
    return Markup("".join(html))  # nosec B704
