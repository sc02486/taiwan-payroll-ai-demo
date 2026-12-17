"""Onboarding step 3: the letter asking for missing or unclear details.

Rules decide WHAT to ask and WHOM (from the needs_info issues of the rules check). The AI only
rewrites the question list as a short, polite email; its draft is used only if it passes the checks
below, otherwise a plain letter built by code is used. Every letter is a draft: nothing is sent
automatically, a person sends it.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from payroll.common import PayrollDataError
from payroll.instructions import MODEL
from peopleops.onboarding import CANDIDATE_FIELDS, FIELDS, HUMAN_REVIEW, NEEDS_INFO, CheckResult, Issue, clean_text

DRAFT_STATUS = "Draft - not sent"
MAX_LETTER = 1200
RECIPIENTS = ("candidate", "hiring_manager")

LABELS = {"legal_name": "full legal name", "personal_email": "personal email", "national_id": "national ID number",
          "bank_account": "bank account", "hire_date": "start date", "end_date": "end date",
          "employment_type": "contract type", "time_type": "full-time or part-time",
          "monthly_base_salary": "monthly base salary", "job_title": "job title", "department": "department",
          "cost_centre": "cost centre", "manager": "manager", "legal_entity": "employing company",
          "fixed_term_reason": "reason for the fixed term"}

QUESTIONS = {
    "MISSING": "Please tell us the {label}.",
    "CONFLICT": "The offer gives more than one {label}. Which one is correct?",
    "SALARY_UNCLEAR": "Please confirm the {label} as one whole monthly amount in New Taiwan dollars.",
    "DATE_UNCLEAR": "Please confirm the {label} as a full date (year, month and day).",
    "INVALID_NATIONAL_ID": "The {label} does not look valid. Please check it and send it again.",
    "BANK_ACCOUNT_FORMAT": "Please send the {label} as bank code, branch code and account number.",
    "EMAIL_FORMAT": "The {label} does not look valid. Please send it again.",
    "UNKNOWN_MANAGER": "We could not find the {label} in our records. Who will this person report to?",
    "UNKNOWN_COST_CENTRE": "We could not find the {label}. Which cost centre should we use?",
    "END_DATE_ON_REGULAR": "The offer is an indefinite contract but gives an {label}. Is it a fixed-term contract?",
    "UNKNOWN_ENTITY": "We could not find the {label}. Which group company is hiring?",
}

# ID numbers and bank accounts are never collected by email (advanced practice: a secure form;
# the usual industry practice is to ask the new hire to reply by email)
SECURE_FIELDS = ("national_id", "bank_account")
SECURE_FORM = "Please use the secure onboarding form we will send separately, not email."
SECURE_FORM_WORDS = "secure onboarding form"

_FORBIDDEN = [r"https?://", r"\bwww\.", r"[\w.+-]+@[\w-]+\.[\w.]+",
              r"\b[\w-]+\.(com|net|org|io|tw|hk|co|info|biz|me|app|xyz|ly|link|site|online)\b",
              r"\b[\w-]+\.[\w-]+/",                                                   # domain-like links
              r"[\[(]\s*(at|dot)\s*[\])]", r"\b\w+\s+at\s+[\w-]+\s+dot\s+\w+",                # "name at site dot com"
              r"date\s+of\s+birth", r"birth\s*day", r"home\s+address", r"(?<!email )\baddress\b", r"\bphoto", r"ID\s+card",
              r"passport", r"生日", r"地址", r"照片", r"護照", r"身分證(影本|正本)",                      # personal data not asked
              r"guarantee", r"fully\s+approved", r"\bapproved\b", r"保證",                            # promises
              r"password", r"\bPIN\b", r"\bOTP\b",
              r"one[-\s]?time\s+(pass)?code", r"verification\s+code", r"\bpay(ment)?\b", r"\btransfer\s+(money|funds)",
              r"\bbank\s+transfer\b", r"\bdeposit\b", r"\bfees?\b", r"密碼", r"驗證碼"]
# words a letter to the candidate must not contain (internal or other people's details)
_NOT_FOR_CANDIDATE = [r"salary", r"cost\s+centre", r"cost\s+center", r"\bmanager\b", r"薪", r"主管", r"經理",
                      r"成本中心"]
_PRIORITY = {"CONFLICT": 0, "MISSING": 2}       # specific codes (1) beat MISSING; CONFLICT beats all


@dataclass(frozen=True)
class Question:
    field: str
    code: str
    text: str


@dataclass
class Letter:
    recipient: str
    case_ref: str
    fields_asked: list[str]
    body: str
    source: str                    # "ai" or "template"
    status: str = DRAFT_STATUS
    note: str = ""


def questions_for(issues: list[Issue], recipient: str) -> list[Question]:
    """One question per field for this recipient, from needs_info issues only, in field order.
    Two issues on one field: CONFLICT, then a specific code, then MISSING."""
    best: dict[str, Issue] = {}
    for i in issues:
        if i.severity != NEEDS_INFO or i.recipient != recipient:
            continue
        if i.code not in QUESTIONS or i.field not in LABELS:
            raise PayrollDataError(f"no question wording for {i.code} / {i.field}")
        if (i.field in CANDIDATE_FIELDS) != (recipient == "candidate"):
            raise PayrollDataError(f"{i.field} must not be asked of the {recipient}")
        if i.field not in best or _PRIORITY.get(i.code, 1) < _PRIORITY.get(best[i.field].code, 1):
            best[i.field] = i
    return [Question(f, best[f].code, QUESTIONS[best[f].code].format(label=LABELS[f])
                     + (" " + SECURE_FORM if f in SECURE_FIELDS else ""))
            for f in FIELDS if f in best]


def safe_name(name: str) -> str:
    """The name used in a letter. A name that does not look like a plain person's name (digits, @, /,
    :, dots, over 40 characters, line breaks) is dropped and the letter starts "Hello," instead, so
    nothing odd copied from the email reaches the AI or the letter."""
    name = clean_text(name or "").strip()
    return name if re.fullmatch(r"[^\d@/:.\n\r\t<>]{1,40}", name) else ""


def template_letter(recipient: str, name: str, case_ref: str, questions: list[Question]) -> str:
    greeting = f"Dear {name}," if recipient == "candidate" and name else "Hello,"
    about = "your offer" if recipient == "candidate" else f"the offer for {name}" if name else "this offer"
    lines = [greeting, "", f"Thank you. To finish setting up {about} (reference {case_ref}), we need a few details:", ""]
    lines += [f"- {q.text}" for q in questions]
    lines += ["", "Please reply to this email. Thank you.", "", "People Operations"]
    return "\n".join(lines)


def check_draft(draft: str, questions: list[Question], name: str, case_ref: str,
                recipient: str = "hiring_manager") -> list[str]:
    """Why an AI draft cannot be used (empty list = it can)."""
    if any(unicodedata.category(c) in ("Cf", "Cc", "Co", "Cs") and c not in "\n\r\t" for c in draft or ""):
        return ["contains invisible or control characters"]
    text = clean_text(draft).strip()
    problems = []
    if not text:
        return ["empty draft"]
    asked = {q.field for q in questions}
    for f, label in LABELS.items():
        if f in asked or (f == "manager" and recipient == "hiring_manager"):
            continue
        if re.search(r"\b" + re.escape(label) + r"\b", text, re.IGNORECASE):
            problems.append(f"mentions the {label}, which was not asked")
    if asked & set(SECURE_FIELDS) and SECURE_FORM_WORDS not in text.casefold():
        problems.append("does not point to the secure onboarding form")
    if recipient == "candidate" and any(re.search(p, text, re.IGNORECASE) for p in _NOT_FOR_CANDIDATE):
        problems.append("mentions internal details (salary, cost centre or manager) to the candidate")
    if any(code in text for code in QUESTIONS) or re.search(r"\b[A-Z]{3,}_[A-Z_]+\b", text):
        problems.append("contains an internal issue code")
    if len(text) > MAX_LETTER:
        problems.append(f"longer than {MAX_LETTER} characters")
    for q in questions:
        if LABELS[q.field].casefold() not in text.casefold():
            problems.append(f"does not ask for the {LABELS[q.field]}")
    stripped = text.replace(case_ref, "") if case_ref else text
    if name:
        stripped = stripped.replace(name, "")
    if re.search(r"\d", stripped):            # only the name and the case reference may carry digits
        problems.append("contains numbers")
    for p in _FORBIDDEN:
        if re.search(p, text, re.IGNORECASE):
            problems.append("contains a link, an email address, asks for secrets, payment or personal data, "
                            "or makes a promise")
            break
    return problems


LETTER_PROMPT = """Rewrite the questions below as a short, polite email in plain English for a Taiwan HR team.
Ask every question, use each field name as given, add nothing else: no numbers, no links, no email
addresses, no requests for passwords, codes, payment or other personal data, no promises. If an
ID number or bank account is asked, say it must be given through the secure onboarding form we will
send separately, not by email. If no name is given, start with "Hello,". Keep it under 150 words.
Reply with the email text only."""


def draft_letter(recipient: str, name: str, case_ref: str, issues: list[Issue], client=None,
                 model: str = MODEL) -> Letter | None:
    """The draft letter for one recipient, or None if there is nothing to ask them."""
    if recipient not in RECIPIENTS:
        raise PayrollDataError(f"unknown recipient {recipient}")
    name = safe_name(name)
    qs = questions_for(issues, recipient)
    if not qs:
        return None
    fields = [q.field for q in qs]
    template = template_letter(recipient, name, case_ref, qs)
    if client is None:
        return Letter(recipient, case_ref, fields, template, "template", note="no AI client: template letter")
    ask = (f"Recipient: {'the candidate' if recipient == 'candidate' else 'the hiring manager'}\n"
           f"Name: {name or '(none - greet with Hello,)'}\nCase reference: {case_ref}\nQuestions:\n" + "\n".join(f"- {q.text}" for q in qs))
    try:
        response = client.beta.messages.create(
            model=model, max_tokens=1000, betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            output_config={"effort": "low"}, system=LETTER_PROMPT,
            messages=[{"role": "user", "content": ask}])
        if response.stop_reason in ("refusal", "max_tokens"):
            raise PayrollDataError(f"AI stopped: {response.stop_reason}")
        draft = next((b.text for b in response.content if getattr(b, "type", "") == "text"), "").strip()
    except Exception as e:  # any AI failure -> the plain letter, never a half-made one
        return Letter(recipient, case_ref, fields, template, "template", note=f"AI draft not used: {e}")
    problems = check_draft(draft, qs, name, case_ref, recipient)
    if problems:
        return Letter(recipient, case_ref, fields, template, "template",
                      note="AI draft not used: " + "; ".join(problems))
    return Letter(recipient, case_ref, fields, draft, "ai")


def draft_letters(name: str, case_ref: str, issues: list[Issue], client=None, model: str = MODEL) -> list[Letter]:
    """Draft letters for everyone who has something to answer (candidate first). Never sends anything."""
    return [letter for r in RECIPIENTS
            if (letter := draft_letter(r, name, case_ref, issues, client, model)) is not None]


def letters_for_case(result: CheckResult, case_ref: str, client=None, model: str = MODEL) -> list[Letter]:
    """The letters for a checked case. None while the case is with a person for review (human_review):
    they decide first, so nobody is asked questions that may not matter."""
    if result.status == HUMAN_REVIEW:
        return []
    return draft_letters(str(result.values.get("legal_name") or ""), case_ref, result.issues, client, model)
