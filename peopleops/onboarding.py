"""Onboarding rules check (step 2 of the onboarding module).

Who does what:
  AI    - reads the offer email and returns an *extraction*: for each field a value and the exact
          quote it came from (step 3; tests use hand-written extractions).
  Rules - this module: checks the extraction against the email, the HRIS, the calendar, the
          closed payroll months and the statutory tables. Plain code, no AI, no network.
  Human - approves, edits or rejects on the approval page (step 4). Rules never approve.

Every issue says which field it is about, how serious it is and who must answer:
  needs_info    - something missing or unclear; the AI drafts a question to the recipient.
  human_review  - conflicts with records, out of scope, sensitive or suspicious.
  warning       - shown to the approver, does not block.
Case status is the most serious issue (human_review > needs_info > ready).

Text in the email is data, never an instruction: wording addressed to an AI or system is only
flagged (SUSPICIOUS_INSTRUCTIONS); nothing in the email can change a rule or a status.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from payroll.bank_file import parse_account
from payroll.common import PayrollDataError
from peopleops.hris import Worker, normal_email
from peopleops.settings import ROOT, Settings

READY, NEEDS_INFO, HUMAN_REVIEW, WARNING = "ready", "needs_info", "human_review", "warning"
_RANK = {READY: 0, WARNING: 0, NEEDS_INFO: 1, HUMAN_REVIEW: 2}

FIELDS = ["legal_name", "personal_email", "national_id", "legal_entity", "job_title", "department",
          "cost_centre", "manager", "hire_date", "end_date", "employment_type", "time_type",
          "monthly_base_salary", "bank_account", "fixed_term_reason"]
TEXT_FIELDS = {"legal_name", "job_title", "department", "fixed_term_reason"}   # copied into the contract
CANDIDATE_FIELDS = {"legal_name", "personal_email", "national_id", "bank_account"}
EMPLOYMENT_TYPES = {"Regular", "Fixed-term"}
TIME_TYPES = {"Full-time", "Part-time"}


@dataclass(frozen=True)
class Issue:
    code: str
    field: str
    severity: str
    recipient: str = ""     # needs_info only: "candidate" or "hiring_manager"
    detail: str = ""

    def key(self) -> tuple:
        return (self.code, self.field, self.severity, self.recipient)


@dataclass(frozen=True)
class Deadline:
    task: str
    due: date
    basis: str
    source: str


@dataclass
class CheckResult:
    status: str
    issues: list[Issue]
    values: dict                 # cleaned values the rules accepted (salary as Decimal, dates as date)
    deadlines: list[Deadline] = field(default_factory=list)
    template: str = ""           # contract template id, only when status is ready

    def codes(self) -> set[tuple[str, str]]:
        return {(i.code, i.field) for i in self.issues}


@dataclass(frozen=True)
class OnboardingRules:
    """config/peopleops.json "onboarding" plus the statutory tables it points to."""
    required_fields: tuple[str, ...]
    salary_review_above: Decimal
    minimum_wage: dict[int, Decimal]          # year -> monthly minimum wage (TWD)
    deadlines: tuple[dict, ...]
    templates: dict[str, dict]
    suspicious_patterns: tuple[str, ...]
    probation_patterns: tuple[str, ...]
    transfer_patterns: tuple[str, ...]
    other_employment_patterns: tuple[str, ...]
    part_time_patterns: tuple[str, ...] = ()
    fixed_term_patterns: tuple[str, ...] = ()
    correction_patterns: tuple[str, ...] = ()
    required_if_fixed_term: tuple[str, ...] = ("end_date",)
    fixed_term_review_above_months: int = 6
    handoff: dict | None = None               # step 4: worker ids, work email, never-clear issues, notices


def load_rules(settings: Settings, root: Path = ROOT) -> OnboardingRules:
    raw = settings.extra.get("onboarding")
    path = root / "config" / "peopleops.json"
    if raw is None:
        raw = json.loads(path.read_text(encoding="utf-8")).get("onboarding")
    if not raw:
        raise PayrollDataError(f"{path}: onboarding settings missing")
    try:
        wage_file = root / raw["minimum_wage_table"]
        wage_raw = json.loads(wage_file.read_text(encoding="utf-8"))
        minimum_wage = {int(y): Decimal(v) for y, v in wage_raw["monthly"].items()}
        deadline_file = root / raw["statutory_deadlines"]
        deadlines = tuple(json.loads(deadline_file.read_text(encoding="utf-8"))["tasks"])
        return OnboardingRules(
            required_fields=tuple(raw["required_fields"]),
            salary_review_above=Decimal(raw["salary_review_above"]),
            minimum_wage=minimum_wage,
            deadlines=deadlines,
            templates=raw["templates"],
            suspicious_patterns=tuple(raw["suspicious_patterns"]),
            probation_patterns=tuple(raw["probation_patterns"]),
            transfer_patterns=tuple(raw["transfer_patterns"]),
            other_employment_patterns=tuple(raw.get("other_employment_patterns", [])),
            part_time_patterns=tuple(raw.get("part_time_patterns", [])),
            fixed_term_patterns=tuple(raw.get("fixed_term_patterns", [])),
            correction_patterns=tuple(raw.get("correction_patterns", [])),
            required_if_fixed_term=tuple(raw.get("required_if_fixed_term", ["end_date"])),
            fixed_term_review_above_months=int(raw.get("fixed_term_review_above_months", 6)),
            handoff=raw.get("handoff") or {},
        )
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError) as e:
        raise PayrollDataError(f"onboarding settings: {e}")


# ---------- text helpers ----------

def clean_text(text: str) -> str:
    """Full-width forms folded (NFKC) and invisible format characters (zero-width spaces etc.)
    removed, so hidden characters cannot split a word past the checks."""
    text = unicodedata.normalize("NFKC", text or "")
    return "".join(c for c in text if unicodedata.category(c) != "Cf")


def _flat(text: str) -> str:
    """Compare text without caring about spacing, line breaks or full-width forms."""
    return re.sub(r"\s+", "", clean_text(text)).casefold()


def quote_found(quote: str, source: str) -> bool:
    q = _flat(quote)
    return bool(q) and q in _flat(source)


def _matches(patterns: tuple[str, ...], text: str) -> list[str]:
    plain = clean_text(text)
    return [p for p in patterns if re.search(p, plain, re.IGNORECASE)]


# ---------- Taiwan ID (format and checksum only; the ID itself is never stored) ----------

_LETTER_CODES = {c: n for c, n in zip("ABCDEFGHJKLMNPQRSTUVXYWZIO", range(10, 36))}


OLD_RESIDENT_ID = re.compile(r"[A-Z][A-D]\d{8}")


def valid_tw_id(text: str) -> bool:
    """National ID (A123456789) or new-style resident certificate (A800000014 / A900000016):
    one letter, then 1/2 (citizen) or 8/9 (resident), then 8 digits, standard checksum."""
    s = (text or "").strip().upper()
    if not re.fullmatch(r"[A-Z][1289]\d{8}", s):
        return False
    code = _LETTER_CODES[s[0]]
    digits = [code // 10, code % 10] + [int(c) for c in s[1:]]
    weights = [1, 9, 8, 7, 6, 5, 4, 3, 2, 1, 1]
    return sum(d * w for d, w in zip(digits, weights)) % 10 == 0


# ---------- salary ----------

_AMOUNT = r"(\d{1,3}(?:,\d{3})+|\d+)"
_SALARY = re.compile(
    r"(?:(?:monthly\s+)?(?:base\s+)?(?:salary|pay|wage|remuneration|compensation)(?:\s+(?:of|is|will\s+be))?\s*[:：]?|"
    r"(?:月薪|底薪|本薪|薪資|薪水|薪酬|待遇|報酬)\s*[:：]?)?\s*(?:每月|monthly)?\s*"
    r"(?:NT\$|NTD|TWD|新台幣|新臺幣)?\s*" + _AMOUNT +
    r"\s*(?:元)?\s*(?:/\s*month|/\s*月|per\s+month|a\s+month|每月|monthly)?\s*[.。]?",
    re.IGNORECASE)
_UNCLEAR = [r"\d\s*(?:-|–|—|~|〜|to|至|到)\s*(?:NT\$)?\s*\d", r"\d\s*k\b", r"\d\s*萬", r"around", r"about",
            r"approx", r"roughly", r"circa", r"約", r"左右", r"大概", r"上下", r"negotiable", r"面議", r"tbd",
            r"annual", r"per\s+year", r"a\s+year", r"/\s*year", r"\byearly\b", r"年薪", r"per\s+annum",
            r"usd", r"us\$", r"hkd", r"hk\$", r"sgd", r"s\$", r"rmb", r"eur", r"€", r"£", r"\.\d",
            r"per\s+hour", r"hourly", r"時薪", r"/\s*hr", r"/\s*hour", r"per\s+day", r"日薪", r"\bor\b", r"或"]


_DATES = re.compile(r"\d{4}-\d{1,2}-\d{1,2}|\d{4}\s*[/年]\s*\d{1,2}\s*[/月]\s*\d{1,2}\s*日?")


def parse_salary(value: str, quote: str) -> Decimal | None:
    """A plain whole monthly TWD amount, or None (= unclear). Both the AI's value and the quote it
    came from must be plain, and say the same amount."""
    texts = [unicodedata.normalize("NFKC", t or "").strip() for t in (value, quote)]
    texts = [_DATES.sub(" ", t) for t in texts]   # a date next to the amount is not a range
    for t in texts:
        if any(re.search(p, t, re.IGNORECASE) for p in _UNCLEAR):
            return None
    m = _SALARY.fullmatch(texts[0])
    if not m or not _SALARY.fullmatch(texts[1]):   # the quote too must be just a monthly amount
        return None
    amount = Decimal(m.group(1).replace(",", ""))
    in_quote = {Decimal(n.replace(",", "")) for n in re.findall(_AMOUNT, texts[1])}
    other_money = {n for n in in_quote if n >= 1000} - {amount}   # small numbers: "12 months", "day 1"
    if amount not in in_quote or other_money or amount <= 0:
        return None
    return amount


# ---------- dates ----------

def parse_date(text: str) -> date | None:
    """The AI is asked to give dates as YYYY-MM-DD; anything else counts as unclear."""
    text = (text or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                         "nov", "dec"], start=1)}


def dates_in(text: str) -> set[date]:
    """Every date written in the text: 2027-01-11, 2027/1/11, 2027年1月11日, 民國 116年1月11日 / 116/1/11,
    11 January 2027, Jan 11, 2027."""
    return {d for _, _, d in date_spans(text)}


def date_spans(text: str) -> list[tuple[int, int, date]]:
    """Each date written in the (cleaned) text with where it starts and ends, in order."""
    text = clean_text(text)
    found = []
    for m in re.finditer(r"(?<!\d)(\d{4}|1\d{2})\s*[-/年.]\s*(\d{1,2})\s*[-/月.]\s*(\d{1,2})(?!\d)(\s*日)?", text):
        year = int(m.group(1))
        found.append((m.start(), m.end(), year + 1911 if year < 1000 else year, int(m.group(2)), int(m.group(3))))
    month_name = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
    for m in re.finditer(rf"(?<!\d)(\d{{1,2}})(?:st|nd|rd|th)?\s+{month_name},?\s+(\d{{4}})", text, re.I):
        found.append((m.start(), m.end(), int(m.group(3)), _MONTHS[m.group(2).lower()], int(m.group(1))))
    for m in re.finditer(rf"\b{month_name}\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})", text, re.I):
        found.append((m.start(), m.end(), int(m.group(3)), _MONTHS[m.group(1).lower()], int(m.group(2))))
    out = []
    for a, b, y, mo, d in sorted(found):
        try:
            out.append((a, b, date(y, mo, d)))
        except ValueError:
            pass
    return out


_RANGE_JOIN = re.compile(r"^\s*(to|until|till|through|thru|至|到|~|～|-|–|—)\s*$", re.I)


def date_ranges(text: str) -> list[tuple[date, date]]:
    """'2027-01-11 to 2027-07-10', '2027/1/11 至 2027/7/10': (first date, second date)."""
    spans, text = date_spans(text), clean_text(text)
    return [(x[2], y[2]) for x, y in zip(spans, spans[1:]) if _RANGE_JOIN.match(text[x[1]:y[0]])]


def term_last_day(start: date, months: int) -> date:
    """Last day of a term of N months starting on `start` (Civil Code art. 121: the day before the
    corresponding day; with no corresponding day, the last day of that month)."""
    y, m = divmod(start.month - 1 + months, 12)
    year, month = start.year + y, m + 1
    month_end = (date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1))
    if start.day > month_end.day:
        return month_end
    return date(year, month, start.day) - timedelta(days=1)


_NUM = r"(\d{1,3}(?:,\d{3})+|\d+)"
_MONEY_MARKED = re.compile(r"(?:NT\$|NTD|TWD|新台幣|新臺幣)\s*" + _NUM + r"(?![\d,]*\s*(?:k\b|萬|千))|" + _NUM + r"\s*元")
_MONEY_MONTHLY = re.compile(_NUM + r"\s*(?:per\s+month|/\s*month|a\s+month|monthly|每月|/\s*月)", re.I)
_MONEY_AFTER_WORD = re.compile(r"(?:salary|base\s+pay|wage|remuneration|月薪|底薪|薪資|薪水|薪酬|待遇|報酬)\s*(?:[:：=]|is|of|will\s+be|為|是)?\s*"
                               r"(?:NT\$|NTD|TWD|新台幣|新臺幣)?\s*" + _NUM + r"(?![\d,]*\s*(?:k\b|萬|千))", re.I)
_MONEY_SHORTHAND = re.compile(r"(?:salary|base\s+pay|月薪|底薪|薪資|薪水|NT\$|NTD|TWD)[^/／;；。\n]{0,15}?\d+(?:\.\d+)?\s*(?:k\b|萬|千)",
                              re.I)
_NOT_SALARY = re.compile(r"(allowance|津貼|補助|補貼|bonus|獎金|伙食|meal|transport|交通|commission|佣金|budget|預算|"
                         r"sign[-\s]?on|relocation|安家|reimburse|報銷|年終)[^\d]{0,15}$", re.I)
_CLAUSES = re.compile(r"[/／;；。\n]|\.(?=\s|$)|,\s*then\b|\bthen\b")


def money_in(text: str) -> tuple[set[Decimal], bool]:
    """Salary-like amounts in the email (1,000 and above): Taiwan dollars (NT$52,000, 52,000元), any
    amount 'per month', and any amount after 'salary'/'月薪'. An amount right after an allowance, bonus or
    budget word is left out (only that amount, not the whole clause). The flag says a salary is written
    in shorthand (48k, 4萬8千), which counts as a second, unclear amount."""
    out, shorthand = set(), False
    for clause in _CLAUSES.split(clean_text(text)):
        if _MONEY_SHORTHAND.search(clause):
            shorthand = True
        for pattern in (_MONEY_MARKED, _MONEY_MONTHLY, _MONEY_AFTER_WORD):
            for m in pattern.finditer(clause):
                if _NOT_SALARY.search(clause[:m.start()]):
                    continue
                n = Decimal(next(g for g in m.groups() if g).replace(",", ""))
                if n >= 1000:
                    out.add(n)
    return out, shorthand


def same_account(a: str, b: str) -> bool:
    """Same bank, branch and account number (leading zeros in the account number ignored)."""
    pa, pb = parse_account(a), parse_account(b)
    return bool(pa and pb) and pa[:2] == pb[:2] and int(pa[2]) == int(pb[2])


def statutory_deadlines(hire: date, rules: OnboardingRules) -> list[Deadline]:
    """Day of hire counts as day 1: 'within N days' -> hire + (N - 1); 'on the day' -> hire."""
    return [Deadline(t["task"], hire + timedelta(days=int(t["within_days"]) - 1), t["basis"], t["source"])
            for t in rules.deadlines]


# ---------- the check ----------

def _recipient(name: str) -> str:
    return "candidate" if name in CANDIDATE_FIELDS else "hiring_manager"


def _token_in(value: str, quote: str) -> bool:
    """The whole value appears in the quote, not touching other letters or digits."""
    v, q = clean_text(value).strip(), clean_text(quote)
    return bool(v) and re.search(rf"(?<![\w.@-]){re.escape(v)}(?![\w@-]|\.\w)", q, re.IGNORECASE) is not None


def _strip_label(quote: str) -> str:
    return re.sub(r"^\s*[^:：\n]{1,20}[:：]\s*", "", clean_text(quote)).strip()


# parts of the email: split at line breaks, semicolons, full stops and slashes that are not inside a
# date (2027/1/18 stays whole)
_SEGMENT_BREAK = re.compile(r"[\n;；。]|(?<!\d)\s*[/／]|[/／]\s*(?!\d)")
_START_WORDS = re.compile(r"\bstart(?!ing\s+(salary|pay|wage|base))|commenc|first\s+(working\s+)?day|\bjoin|onboard|"
                          r"\bhire\s+date|\beffective\s+date|到職|入職|報到|上班|起薪|起聘|聘用日|任職日|生效日|開始", re.I)
_END_WORDS = re.compile(r"\bend\b(?!\s+of\s+(the\s+|each\s+|every\s+)?month)|\bends\b|\bending\b|\bend\s+date|expir|finish|last\s+(working\s+)?day|"
                        r"結束|期滿|屆滿|終止|截止|到期", re.I)
# a contract period needs both a period word and a contract word (聘期, 任期 are both)
_PERIOD_WORDS = re.compile(r"period|\bterm\b|duration|期間|期限|聘期|任期|聘用期|僱用期|雇用期", re.I)
_CONTRACT_WORDS = re.compile(r"contract|employment|聘|任期|契約|合約|僱用|雇用", re.I)
# a salary review date is not a start date
_NOT_HIRE_DATE = re.compile(r"review|adjust|raise|increase|調薪|調整|加薪", re.I)
# wording that says the employment itself ends (an offer's reply deadline does not count)
_CONTRACT_END = re.compile(r"(contract|employment|term)\s+(will\s+)?(ends?|ending|expir\w*|finish\w*)|end\s+date|"
                          r"last\s+(working\s+)?day|期滿|屆滿|(合約|契約|聘期|任期)\S{0,3}(到期|結束|終止)|到期日|終止日|結束日", re.I)
# looser form: the employment itself "until / ending / 至" a date ("employed until 2027-12-31", "聘用至2027年12月31日止")
_UNTIL_DATE = re.compile(
    r"\b(employed|employment|contract|role|term)\b[\s,]+(\w+\s+){0,2}(until|till|through|thru|ending|ends?)\s+(on\s+)?"
    r"(\d|(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec))|"
    r"(聘用|僱用|雇用|合約|契約|聘期|任期)[^。\n]{0,8}?(?<!報)(至|到)\s*\d", re.I)
# events that are not the employment ending (training, enrolment, office hours, documents)
_EVENT_WORDS = re.compile(r"training|orientation|enrol|benefit|office|laptop|equipment|fair|course|session|"
                          r"文件|繳交|訓練|說明會|報到", re.I)
_REPLY_DEADLINE = re.compile(r"offer|sign|return|reply|respond|accept|回覆|簽回|簽署|接受", re.I)


def _period_ranges(segment: str) -> list[tuple[date, date]]:
    if _PERIOD_WORDS.search(segment) and _CONTRACT_WORDS.search(segment):
        return date_ranges(segment)
    return []
_SALARY_WORDS = re.compile(r"salary|base\s+pay|\bpay\b|\bwage|compensation|remuneration|月薪|底薪|薪資|薪水|本薪|"
                           r"薪酬|待遇|報酬", re.I)


def quote_context(quote: str, source: str) -> tuple[str, int] | None:
    """The part of the email (between line breaks, slashes or semicolons) holding the quote, and where
    the quote starts in it. The quote is matched ignoring spacing and full-width forms."""
    chars = [re.escape(c) for c in clean_text(quote) if not c.isspace()]
    if not chars:
        return None
    text = clean_text(source)
    m = re.search(r"\s*".join(chars), text, re.IGNORECASE)
    if not m:
        return None
    before = [b.end() for b in _SEGMENT_BREAK.finditer(text, 0, m.start())]
    start = before[-1] if before else 0
    after = _SEGMENT_BREAK.search(text, m.end())
    end = after.start() if after else len(text)
    return text[start:end], m.start() - start


def _context_ok(name: str, quote: str, source: str, value: str = "") -> bool:
    """A start date must come from wording about starting (or be the first date of a contract period
    'A to B'), an end date from wording about ending (or the second date of the period), a salary from
    wording about salary (not a bonus or allowance)."""
    found = quote_context(quote, source)
    if found is None:
        return False
    segment, at = found
    d = parse_date(value) if value else None
    ranges = _period_ranges(segment)
    if name == "hire_date":
        return bool(_START_WORDS.search(segment)) or any(d == a for a, _ in ranges)
    if name == "end_date":
        return bool(_END_WORDS.search(segment)) or any(d == b for _, b in ranges)
    if name == "monthly_base_salary":
        return bool(_SALARY_WORDS.search(segment)) and not _NOT_SALARY.search(segment[:at])
    return True


_REGULAR_WORDS = [r"\bregular\b", r"permanent", r"indefinite", r"open[-\s]?ended", r"不定期"]
_FULL_TIME_WORDS = [r"full[-\s]?time", r"全職"]


def _agrees(name: str, value: str, quote: str, settings: Settings, rules: OnboardingRules,
            source: str = "") -> bool:
    """Does the quote really say the value, in the right place? The AI's value is never taken on trust."""
    if source and not _context_ok(name, quote, source, value):
        return False
    if name in ("hire_date", "end_date"):
        d = parse_date(value)
        if d is None or dates_in(quote) == {d}:          # an unclear value is reported as DATE_UNCLEAR
            return True
        # a contract period 'A to B': the start date is A, the end date is B
        return any(dates_in(quote) == {a, b} and d == (a if name == "hire_date" else b) for a, b in date_ranges(quote))
    if name == "employment_type":
        fixed = bool(_matches(rules.fixed_term_patterns, quote))
        regular = bool(_matches(_REGULAR_WORDS, quote)) and not fixed
        if value == "Fixed-term":
            return fixed
        if value == "Regular":
            return regular
        return not fixed and not regular
    if name == "time_type":
        part = bool(_matches(rules.part_time_patterns, quote))
        full = bool(_matches(_FULL_TIME_WORDS, quote)) and not part
        return full if value == "Full-time" else part if value == "Part-time" else not (full or part)
    if name == "legal_entity":
        entity = settings.entities.get(value)
        names = [n for n in (entity_stem(entity), entity.name_zh if entity else "") if n]
        return _token_in(value, quote) or any(_flat(n) in _flat(quote) for n in names)
    if name == "monthly_base_salary":
        return True                                      # parse_salary compares value and quote
    if name == "bank_account":                         # an account in the quote, hyphens included
        norm = lambda t: re.sub(r"\s", "", t).casefold()
        tokens = [norm(g) for g in re.findall(r"[0-9A-Za-z][0-9A-Za-z\s-]*[0-9A-Za-z]|[0-9A-Za-z]", clean_text(quote))]
        return bool(norm(clean_text(value))) and norm(clean_text(value)) in tokens
    # everything else: the whole quote (without a label such as "Title:"), nothing left out or added
    return _flat(value) in (_flat(quote), _flat(_strip_label(quote)))


def entity_stem(entity) -> str:
    return re.sub(r"\s*\(fictional\)\s*$", "", entity.name) if entity and entity.name else ""


def _values(extraction: dict, source: str, issues: list[Issue], settings: Settings,
            rules: OnboardingRules) -> dict[str, tuple[str, str]]:
    """field -> (value, quote) for fields the email really supports; conflicts and unsupported
    values become issues instead."""
    found: dict[str, tuple[str, str]] = {}
    fields_in = (extraction or {}).get("fields", {}) or {}
    for name in FIELDS:
        item = fields_in.get(name)
        if not item:
            continue
        options = item.get("candidates") if isinstance(item, dict) and "candidates" in item else [item]
        good = []
        for opt in options or []:
            value = str((opt or {}).get("value") or "").strip()
            quote = str((opt or {}).get("quote") or "").strip()
            if not value:
                continue
            if (opt or {}).get("edited_by"):
                # typed by the approver on the approval page: there is no email quote to check, but every
                # other rule below still runs on the value
                if name in TEXT_FIELDS and (len(value) > 120 or any(unicodedata.category(c)[0] == "C" for c in value)):
                    issues.append(Issue("TEXT_FORMAT", name, HUMAN_REVIEW,
                                        detail="line breaks, control characters or over 120 characters"))
                    continue
                good.append((value, value))
                continue
            if not quote_found(quote, source):
                issues.append(Issue("QUOTE_NOT_FOUND", name, HUMAN_REVIEW,
                                    detail=f"the email does not contain the quoted text for {name}"))
                continue
            if name in TEXT_FIELDS and (len(value) > 120 or any(unicodedata.category(c)[0] == "C" for c in value)):
                issues.append(Issue("TEXT_FORMAT", name, HUMAN_REVIEW,
                                    detail="line breaks, control characters or over 120 characters"))
                continue
            if not _agrees(name, value, quote, settings, rules, source):
                issues.append(Issue("VALUE_QUOTE_MISMATCH", name, HUMAN_REVIEW,
                                    detail=f"the value given for {name} is not what the quoted text says"))
                continue
            good.append((value, quote))
        distinct = {_flat(v) for v, _ in good}
        if len(distinct) > 1:
            issues.append(Issue("CONFLICT", name, NEEDS_INFO, _recipient(name),
                                detail="the email gives " + " / ".join(v for v, _ in good)))
            found[name] = ("", "")          # present but undecided: not reported as missing
        elif good:
            found[name] = good[0]
    return found


def check_offer(source: str, extraction: dict, *, settings: Settings, rules: OnboardingRules,
                workers: list[Worker], as_of: date, closed_months: list[str], calendar,
                id_hash, open_case_emails: tuple[str, ...] = (),
                open_case_id_hashes: tuple[str, ...] = (),
                open_case_bank_accounts: tuple[str, ...] = ()) -> CheckResult:
    """Rules check of one offer. id_hash(national_id) -> fingerprint (required: the rehire check
    must never be skipped), to compare with the HRIS and open cases without storing the ID;
    calendar has non_working_reason(day) (payroll.work_calendar)."""
    if id_hash is None:
        raise PayrollDataError("onboarding check needs the national ID fingerprint function (id_hash)")
    issues: list[Issue] = []
    found = _values(extraction, source, issues, settings, rules)
    value = {k: v for k, (v, _) in found.items()}
    clean: dict = {}

    # what the email says, read by rules (not by the AI)
    notes = str((extraction or {}).get("notes") or "").strip()
    if UNREAD_ATTACHMENT_MARK in source:
        issues.append(Issue("UNREAD_ATTACHMENT", "", HUMAN_REVIEW,
                            detail="the email has an attachment nobody has read; it may hold offer details"))
    if notes:
        issues.append(Issue("AI_NOTES", "", WARNING, detail="AI note (copied from the email, not checked): " + notes[:300]))
    if _matches(rules.suspicious_patterns, source) or (notes and _matches(rules.suspicious_patterns, notes)):
        issues.append(Issue("SUSPICIOUS_INSTRUCTIONS", "", HUMAN_REVIEW,
                            detail="the email contains wording addressed to an AI or system; it was not followed"))
    if _matches(rules.probation_patterns, source):
        issues.append(Issue("PROBATION_MENTIONED", "", HUMAN_REVIEW,
                            detail="the offer mentions probation; the contract template has no probation clause"))
    if _matches(rules.correction_patterns, source):
        issues.append(Issue("CORRECTION_MENTIONED", "", HUMAN_REVIEW,
                            detail="the email corrects or changes something; a person checks which value is right"))
    if _matches(rules.transfer_patterns, source):
        issues.append(Issue("TRANSFER_OR_CONCURRENT", "", HUMAN_REVIEW,
                            detail="internal transfer or second concurrent job"))
    if _matches(rules.other_employment_patterns, source):
        issues.append(Issue("OTHER_EMPLOYMENT_TYPE", "employment_type", HUMAN_REVIEW,
                            detail="the email mentions an internship, agency or contractor arrangement"))
    if _matches(rules.part_time_patterns, source):
        issues.append(Issue("PART_TIME", "time_type", HUMAN_REVIEW, detail="the email mentions part-time work"))

    # entity
    entity = value.get("legal_entity", "")
    in_scope = True      # Taiwan-only checks run for TW01 (or while the entity is still unknown)
    if entity:
        if entity not in settings.entities:
            issues.append(Issue("UNKNOWN_ENTITY", "legal_entity", NEEDS_INFO, "hiring_manager"))
            in_scope = False
        elif entity != settings.payroll_entity:
            issues.append(Issue("ENTITY_OUT_OF_SCOPE", "legal_entity", HUMAN_REVIEW,
                                detail=f"no contract template for {entity} yet"))
            in_scope = False
        clean["legal_entity"] = entity
    named = entity or settings.payroll_entity
    for code, ent in settings.entities.items():
        names = [n for n in (entity_stem(ent), ent.name_zh) if n]
        if code != named and (re.search(rf"\b{re.escape(code)}\b", clean_text(source), re.IGNORECASE)
                              or any(_flat(n) in _flat(source) for n in names)):
            issues.append(Issue("OTHER_ENTITY_MENTIONED", "legal_entity", HUMAN_REVIEW,
                                detail=f"the email also mentions {code}"))

    # missing required fields (conflicts and quote failures handled above)
    employment = value.get("employment_type", "")
    required = list(rules.required_fields)
    for name in required if in_scope else ["legal_entity"]:
        if name not in found:
            issues.append(Issue("MISSING", name, NEEDS_INFO, _recipient(name)))
    if employment == "Regular" and _matches(rules.fixed_term_patterns, source):
        issues.append(Issue("FIXED_TERM_MENTIONED", "employment_type", HUMAN_REVIEW,
                            detail="the email talks about a fixed term but the type given is Regular"))

    # employment and time type
    if employment:
        if employment in EMPLOYMENT_TYPES:
            clean["employment_type"] = employment
        else:
            issues.append(Issue("OTHER_EMPLOYMENT_TYPE", "employment_type", HUMAN_REVIEW,
                                detail=f"'{employment}' has no contract template"))
    time_type = value.get("time_type", "")
    if time_type:
        if time_type == "Full-time":
            clean["time_type"] = time_type
        elif time_type == "Part-time":
            issues.append(Issue("PART_TIME", "time_type", HUMAN_REVIEW))
        else:
            issues.append(Issue("OTHER_EMPLOYMENT_TYPE", "time_type", HUMAN_REVIEW,
                                detail=f"'{time_type}' has no contract template"))
    if not employment and _matches(rules.other_employment_patterns, source):
        issues.append(Issue("OTHER_EMPLOYMENT_TYPE", "employment_type", HUMAN_REVIEW))

    # dates
    for name in ("hire_date", "end_date"):
        if value.get(name):
            d = parse_date(value[name])
            if d is None:
                issues.append(Issue("DATE_UNCLEAR", name, NEEDS_INFO, "hiring_manager"))
            else:
                clean[name] = d
    hire, end = clean.get("hire_date"), clean.get("end_date")
    if employment == "Fixed-term":
        for name in rules.required_if_fixed_term if in_scope else ():
            if name not in found:
                issues.append(Issue("MISSING", name, NEEDS_INFO, "hiring_manager"))
        if value.get("fixed_term_reason"):
            clean["fixed_term_reason"] = value["fixed_term_reason"]
        if hire and end and end > term_last_day(hire, rules.fixed_term_review_above_months):
            issues.append(Issue("FIXED_TERM_LONG", "end_date", HUMAN_REVIEW,
                                detail=f"over {rules.fixed_term_review_above_months} months: temporary and short-term "
                                       "work is limited to 6 months, seasonal to 9, specific work over a year needs "
                                       "approval (Enforcement Rules of the Labor Standards Act art. 6)"))
        issues.append(Issue("FIXED_TERM_NOTE", "employment_type", WARNING,
                            detail="confirm the work is temporary, short-term, seasonal or specific "
                                   "(Labor Standards Act art. 9)"))
    if employment == "Regular" and value.get("end_date"):
        issues.append(Issue("END_DATE_ON_REGULAR", "end_date", NEEDS_INFO, "hiring_manager"))
    if hire and end and end < hire:
        issues.append(Issue("END_BEFORE_START", "end_date", HUMAN_REVIEW))
    if hire:
        if hire < as_of:
            issues.append(Issue("START_DATE_PASSED", "hire_date", HUMAN_REVIEW,
                                detail="statutory filings due on the day of hire are already late"))
        if as_of <= hire <= as_of + timedelta(days=1):
            issues.append(Issue("URGENT_START", "hire_date", WARNING,
                                detail="labour insurance is due on the day of hire: approve and file today"))
        if hire.strftime("%Y-%m") in set(closed_months):
            issues.append(Issue("START_IN_CLOSED_MONTH", "hire_date", HUMAN_REVIEW,
                                detail=f"payroll for {hire:%Y-%m} is already posted"))
        try:
            reason = calendar.non_working_reason(hire) if calendar is not None else None
        except PayrollDataError as e:
            issues.append(Issue("CALENDAR_MISSING", "hire_date", WARNING, detail=str(e)))
            reason = None
        if reason:
            issues.append(Issue("NON_WORKING_START", "hire_date", WARNING, detail=reason))

    # salary
    if value.get("monthly_base_salary") and in_scope:
        amount = parse_salary(*found["monthly_base_salary"])
        if amount is None:
            issues.append(Issue("SALARY_UNCLEAR", "monthly_base_salary", NEEDS_INFO, "hiring_manager"))
        else:
            clean["monthly_base_salary"] = amount
            if amount > rules.salary_review_above:
                issues.append(Issue("SALARY_ABOVE_CEILING", "monthly_base_salary", HUMAN_REVIEW))
            if hire and time_type != "Part-time" and in_scope:
                # next year's minimum wage applies too: always checked when it is on file (open-ended or a
                # term running into next year); a December hire with next year not on file goes to a person
                into_next = not end or end.year > hire.year
                years = [hire.year] + ([hire.year + 1] if into_next and (hire.month == 12 or
                                                                         hire.year + 1 in rules.minimum_wage) else [])
                for year in years:
                    floor = rules.minimum_wage.get(year)
                    if floor is None:
                        issues.append(Issue("MINIMUM_WAGE_UNKNOWN", "monthly_base_salary", HUMAN_REVIEW,
                                            detail=f"no minimum wage on file for {year}"))
                        # the minimum wage has never gone down: the last known rate is a hard floor anyway
                        known = [y for y in rules.minimum_wage if y < year]
                        if known and amount < rules.minimum_wage[max(known)]:
                            issues.append(Issue("BELOW_MINIMUM_WAGE", "monthly_base_salary", HUMAN_REVIEW,
                                                detail=f"below NT${rules.minimum_wage[max(known)]:,} "
                                                       f"({max(known)}, the latest rate on file)"))
                    elif amount < floor:
                        issues.append(Issue("BELOW_MINIMUM_WAGE", "monthly_base_salary", HUMAN_REVIEW,
                                            detail=f"below NT${floor:,} ({year})"))
    if in_scope and "monthly_base_salary" in clean and "monthly_base_salary" not in _edited_fields(extraction):
        amounts, shorthand = money_in(source)
        amounts |= {clean["monthly_base_salary"]}
        if len(amounts) > 1 or shorthand:
            issues.append(Issue("CONFLICT", "monthly_base_salary", NEEDS_INFO, "hiring_manager",
                                detail="the email gives more than one salary amount: "
                                       + ", ".join(f"{n:,}" for n in sorted(amounts))
                                       + (" and one in shorthand" if shorthand else "")))

    # personal details
    email = value.get("personal_email", "")
    if email:
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            issues.append(Issue("EMAIL_FORMAT", "personal_email", NEEDS_INFO, "candidate"))
        else:
            e = normal_email(email)
            clean["personal_email"] = e
            known = {normal_email(w.work_email) for w in workers} | {normal_email(w.personal_email) for w in workers}
            if e in known - {""} or e in {normal_email(x) for x in open_case_emails}:
                issues.append(Issue("DUPLICATE_EMAIL", "personal_email", HUMAN_REVIEW))
    nid = value.get("national_id", "")
    if nid and not in_scope:          # other countries' IDs: only compared with the HRIS
        fingerprint = id_hash(nid.strip().upper())
        match = [w.worker_id for w in workers if w.national_id_hash == fingerprint]
        if fingerprint in open_case_id_hashes:
            match.append("another open case")
        if match:
            issues.append(Issue("EXISTING_PERSON", "national_id", HUMAN_REVIEW,
                                detail="same person as " + ", ".join(match)))
    elif nid:
        if OLD_RESIDENT_ID.fullmatch(nid.strip().upper()):
            issues.append(Issue("OLD_RESIDENT_ID", "national_id", HUMAN_REVIEW,
                                detail="old-style resident certificate number: check the new number"))
        elif not valid_tw_id(nid):
            issues.append(Issue("INVALID_NATIONAL_ID", "national_id", NEEDS_INFO, "candidate"))
        else:
            fingerprint = id_hash(nid.strip().upper())
            clean["national_id_hash"] = fingerprint
            clean["_national_id"] = nid.strip().upper()
            match = [w.worker_id for w in workers if w.national_id_hash == fingerprint]
            if fingerprint in open_case_id_hashes:
                match.append("another open case")
            if match:
                issues.append(Issue("EXISTING_PERSON", "national_id", HUMAN_REVIEW,
                                    detail="same person as " + ", ".join(match)))
            if nid.strip()[1] in "89":
                issues.append(Issue("RESIDENT_ID", "national_id", HUMAN_REVIEW,
                                    detail="foreign national: check the work permit (Employment Service Act "
                                           "art. 43) and tax residency before payroll"))
    bank = value.get("bank_account", "")
    if bank and in_scope:              # Taiwan bank file format
        text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", bank))
        if parse_account(text) is not None:     # same format as the payroll bank file
            clean["bank_account"] = text
            same = [w.worker_id for w in workers if same_account(w.bank_account, text)]
            if any(same_account(text, a) for a in open_case_bank_accounts):
                same.append("another open case")
            if same:
                issues.append(Issue("DUPLICATE_BANK_ACCOUNT", "bank_account", HUMAN_REVIEW,
                                    detail="same account as " + ", ".join(same)))
        else:
            issues.append(Issue("BANK_ACCOUNT_FORMAT", "bank_account", NEEDS_INFO, "candidate"))
    if value.get("legal_name"):
        clean["legal_name"] = value["legal_name"]

    # organisation
    by_id = {w.worker_id: w for w in workers}
    by_email = {normal_email(w.work_email): w for w in workers}
    mgr_text = value.get("manager", "")
    if mgr_text:
        mgr = by_id.get(mgr_text.strip().upper()) or by_email.get(normal_email(mgr_text))
        if mgr is None:
            issues.append(Issue("UNKNOWN_MANAGER", "manager", NEEDS_INFO, "hiring_manager"))
        else:
            clean["manager_id"] = mgr.worker_id
            day = hire or as_of
            if mgr.status(day) != "Active":
                issues.append(Issue("MANAGER_NOT_ACTIVE", "manager", HUMAN_REVIEW,
                                    detail=f"{mgr.worker_id} is {mgr.status(day)} on {day}"))
            elif entity in settings.entities and mgr.legal_entity != entity:
                issues.append(Issue("MANAGER_OTHER_ENTITY", "manager", WARNING))
    cc = value.get("cost_centre", "")
    if cc and entity == settings.payroll_entity:
        if settings.payroll_cost_centres is not None and cc not in settings.payroll_cost_centres:
            issues.append(Issue("UNKNOWN_COST_CENTRE", "cost_centre", NEEDS_INFO, "hiring_manager"))
        else:
            clean["cost_centre"] = cc
    for name in ("job_title", "department"):
        if value.get(name):
            clean[name] = value[name]

    if in_scope:
        _second_values(source, clean, issues, rules, _edited_fields(extraction))
    clean.pop("_national_id", None)          # the ID itself is never kept

    issues = _dedupe(issues)
    status = READY
    for i in issues:
        if _RANK[i.severity] > _RANK[status]:
            status = i.severity
    deadlines = statutory_deadlines(hire, rules) if hire and entity == settings.payroll_entity else []
    template = ""
    if status == READY:
        template = choose_template(clean, rules)
        if not template:   # no template fits: never guess one
            issues.append(Issue("NO_TEMPLATE", "", HUMAN_REVIEW))
            status = HUMAN_REVIEW
    return CheckResult(status, issues, clean, deadlines, template)


UNREAD_ATTACHMENT_MARK = "呢類檔案唔讀"            # written by payroll.instructions.read_email for unread files
_ACCOUNT_TOKEN = re.compile(r"(?<![\w-])\d{3}[-\s]\d{4}[-\s]\d{1,16}(?![\w-])")
_ID_TOKEN = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]\s?[1289]\d{8}(?![A-Za-z0-9])")


def _without_sent_line(text: str) -> str:
    """Drop only the 'sent on' line that read_email itself writes (寄件人：/主旨：/日期： at the top); the
    subject and every line of the body are still read."""
    lines = text.split("\n")
    heads = [re.match(r"(寄件人|主旨|日期)[:：]", line) for line in lines[:3]]
    if len(lines) > 2 and all(heads) and [h.group(1) for h in heads] == ["寄件人", "主旨", "日期"]:
        del lines[2]
    return "\n".join(lines)


def _edited_fields(extraction: dict | None) -> set[str]:
    """Fields the approver typed on the approval page (step 4): the email is not their source."""
    return {n for n, item in ((extraction or {}).get("fields") or {}).items()
            if isinstance(item, dict) and any((c or {}).get("edited_by") for c in item.get("candidates") or [item])}


def _second_values(source: str, clean: dict, issues: list[Issue], rules: OnboardingRules,
                   edited: set[str] = frozenset()) -> None:
    """The rules look through the whole email themselves for a second bank account, ID or start date
    the AI did not copy (e.g. 'use this account instead'), so a missed value cannot slip through."""
    text = _without_sent_line(clean_text(source))
    bank = clean.get("bank_account")
    accounts = [re.sub(r"\s", "-", t) for t in _ACCOUNT_TOKEN.findall(text)]
    if bank and "bank_account" not in edited and any(not same_account(t, bank) for t in accounts):
        issues.append(Issue("CONFLICT", "bank_account", NEEDS_INFO, "candidate",
                            detail="the email has another bank account"))
    nid = clean.get("_national_id")
    if nid and "national_id" not in edited and any(re.sub(r"\s", "", t).upper() != nid for t in _ID_TOKEN.findall(text)):
        issues.append(Issue("CONFLICT", "national_id", NEEDS_INFO, "candidate", detail="the email has another ID number"))
    hire, end = clean.get("hire_date"), clean.get("end_date")
    if hire:
        others = set()
        for segment in _SEGMENT_BREAK.split(text):
            extra = dates_in(segment) - {hire, end}
            ranges = _period_ranges(segment)
            probation = bool(_matches(rules.probation_patterns, segment))     # handled by PROBATION_MENTIONED
            start_said = extra and _START_WORDS.search(segment) and not _NOT_HIRE_DATE.search(segment)
            if "hire_date" not in edited and (start_said or any(a != hire for a, _ in ranges)):
                issues.append(Issue("CONFLICT", "hire_date", NEEDS_INFO, "hiring_manager",
                                    detail="the email gives another start date"))
            deadline = bool(_REPLY_DEADLINE.search(segment)) and not _CONTRACT_END.search(segment)
            end_word = extra and _END_WORDS.search(segment) and not deadline
            if end and "end_date" not in edited and not probation and (end_word or any(b != end for _, b in ranges)):
                issues.append(Issue("CONFLICT", "end_date", NEEDS_INFO, "hiring_manager",
                                    detail="the email gives another end date"))
            loose_end = (_UNTIL_DATE.search(segment) and not _REPLY_DEADLINE.search(segment)
                         and not _EVENT_WORDS.search(segment))
            end_said = not probation and ((extra and (_CONTRACT_END.search(segment) or loose_end)) or ranges)
            if not end and end_said and clean.get("employment_type") != "Fixed-term" and "employment_type" not in edited:
                # an end date or a contract period in an offer the AI read as indefinite
                issues.append(Issue("END_DATE_ON_REGULAR", "end_date", NEEDS_INFO, "hiring_manager",
                                    detail="the email mentions an end date or a contract period"))
            others |= extra
        if others:
            issues.append(Issue("OTHER_DATE_MENTIONED", "hire_date", WARNING,
                                detail="other dates in the email: " + ", ".join(sorted(d.isoformat() for d in others))))


def choose_template(values: dict, rules: OnboardingRules) -> str:
    for template_id, spec in rules.templates.items():
        if all(values.get(k) == v for k, v in spec["when"].items()):
            return template_id
    return ""


def _dedupe(issues: list[Issue]) -> list[Issue]:
    seen, out = set(), []
    for i in issues:
        if i.key() not in seen:
            seen.add(i.key())
            out.append(i)
    return out
