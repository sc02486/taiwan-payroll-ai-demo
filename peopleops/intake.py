"""Onboarding step 3: one offer email from start to finish.

read the email (code) -> AI copies values with quotes -> rules check everything -> draft letters.
If the AI step fails, the case goes to a person (human_review) with the reason; nothing is guessed.
Nothing is written to the HRIS or sent here: that needs a person's approval (step 4).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from payroll.instructions import read_email
from peopleops.letters import Letter, letters_for_case
from peopleops.onboarding import HUMAN_REVIEW, CheckResult, Issue, check_offer


@dataclass
class Case:
    case_ref: str
    file_name: str
    sender: str
    subject: str
    email_text: str
    extraction: dict | None
    result: CheckResult
    letters: list[Letter] = field(default_factory=list)


def prepare_case(raw_email: bytes, file_name: str, extract_fn: Callable[[str], dict], case_ref: str,
                 *, letter_client=None, **check_kwargs) -> Case:
    """extract_fn gets the email text the AI may read and returns the extraction in rules format
    (claude_extract_offer, or a recorded extraction in the demo). check_kwargs go to check_offer."""
    email = read_email(raw_email)
    try:
        extraction = extract_fn(email.text)
    except Exception as e:      # the AI step failed: a person reads the email instead
        result = CheckResult(HUMAN_REVIEW, [Issue("AI_EXTRACTION_FAILED", "", HUMAN_REVIEW,
                                                  detail=f"AI could not read this email: {e}")], {}, [], "")
        return Case(case_ref, file_name, email.sender, email.subject, email.text, None, result, [])
    result = check_offer(email.text, extraction, **check_kwargs)
    return Case(case_ref, file_name, email.sender, email.subject, email.text, extraction, result,
                letters_for_case(result, case_ref, letter_client))
