# SPDX-License-Identifier: FSL-1.1-MIT
"""Deterministic filter — language-agnostic first, keyword fallback second.

Importance is derived in priority order:
  1. Structural precision patterns (numbers+units, versions, errors, links) — any language
  2. NER entities count (handled in pipeline after filter, but flag needs_ner here)
  3. Principle signals — multilingual keyword list
  4. Critical/Important keyword signals — multilingual keyword list
  5. Default: background
"""
import re
import time
from datetime import datetime, timedelta
from typing import Any

# ── Structural / language-agnostic precision patterns ───────────────────────
PRECISION_PATTERNS = {
    "link":    r"https?://[^\s\)\]\"']+",
    "email":   r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}",
    "phone":   r"\+?\d[\d\s\-\(\)]{7,}",
    # Expanded number: with units OR standalone large numbers OR percentages/currencies
    "number":  r"(?:\d+[.,]?\d*\s*(?:MB|GB|KB|TB|ms|µs|ns|s\b|%|руб|rub|\$|€|EUR|USD|RUB)|\d{3,}(?:[.,]\d+)?(?:\s*(?:KB|MB|GB|TB|ms|%))?)|\b\d{2,}\b(?=\s*(?:MB|GB|%|ms))",
    "version": r"\bv?(?:\d+\.\d+(?:\.\d+)?(?:[._-]?(?:alpha|beta|rc|dev|a|b|pre|post|rev)\d*)?|release[_-]?\d+(?:\.\d+)*)\b",
    "error":   r"\b(?:error|exception|traceback|errno|assert(?:ion)?|fail(?:ed|ure)?|exception|panic|fatal)\b",
    "hash":    r"\b(?:[0-9a-f]{7,40}|[A-Fa-f0-9]{32,64})\b",  # git, md5, sha hashes
    "ip":      r"\b(?:\d{1,3}\.){3}\d{1,3}\b(?::\d+)?",  # IP + optional port
    "port":    r":\d{4,5}\b",  # port numbers
    "path":    r"(?:/[\w\-._~:/?#\[\]@!$&'()*+,;=%]*)+",  # URL paths and file paths
    "uuid":    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",  # UUIDs
    "api":     r"/(?:api|v\d+|graphql|rest|rpc)/[\w\-._/]*",  # API endpoints
    "config":  r"(?:config|setting|param|flag|option|mode|state)\s*[:=]\s*[^\s\n]+",  # config=value
}

# ── Multilingual critical signals ────────────────────────────────────────────
CRITICAL = [
    # RU
    "решил", "выбрал", "запрет", "нельзя", "блокер", "итог", "финально", "критич",
    "отказались", "зафиксировали",
    # EN
    "decided", "chosen", "forbidden", "must not", "blocker", "final", "critical",
    "rejected", "locked in", "resolved",
]

IMPORTANT = [
    # RU
    "важно", "артефакт", "используем", "требование", "зависимость", "нужно",
    "необходимо", "обязательно", "ключевой", "главное",
    # EN
    "important", "artifact", "we use", "requirement", "dependency", "needed",
    "necessary", "mandatory", "key", "essential", "must",
]

CONFLICT = [
    # RU
    "но ", "однако", "противоречит", "изменили", "отменили", "вместо", "пересмотрели",
    "конфликт", "расходится",
    # EN
    "but ", "however", "contradicts", "changed", "cancelled", "instead", "revised",
    "conflict", "diverges", "overrides",
]

# ── Principle signals ─────────────────────────────────────────────────────────
PRINCIPLE_SIGNALS = [
    # RU
    "никогда", "всегда", "запомни это", "это принцип", "правило проекта",
    "архитектурное решение", "это правило", "архитектурный принцип",
    # EN
    "never", "always", "remember this", "non-negotiable", "project rule",
    "architectural principle", "this is a rule", "hard rule",
]

# ── Urgency signals ───────────────────────────────────────────────────────────
URGENCY_SIGNALS = {
    "deadline_h": [
        # RU
        "через час", "через два часа", "в течение часа", "срочно сейчас",
        # EN
        "in 1 hour", "in 2 hours", "within an hour", "asap", "right now",
    ],
    "deadline_d": [
        # RU
        "сегодня", "завтра", "до конца дня", "дедлайн сегодня",
        # EN
        "today", "tomorrow", "by eod", "deadline today", "by end of day",
    ],
    "deadline_w": [
        # RU
        "на этой неделе", "до конца недели", "до пятницы", "через неделю",
        # EN
        "this week", "by friday", "in a week", "end of week", "by eow",
    ],
}

# ── Deadline date pattern ─────────────────────────────────────────────────────
DEADLINE_PATTERN = re.compile(
    # 31.12, 31/12/2026: a month of two digits, so not 3.5 or 1/2; not a part of an IP address
    r'(?<![\w./-])(?P<day>\d{1,2})(?P<sep>[./])(?P<month>\d{2})(?:(?P=sep)(?P<year>\d{4}|\d{2}))?(?![./-]?\w)'
    r'|(?<![\w-])(?P<iso>\d{4}-\d{2}-\d{2})(?![\d-])'
    # whole names only: "decision 31" is not a day
    r'|\b(?P<name>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?'
    r'|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?) (?P<name_day>\d{1,2})\b'
    r'(?:,? (?P<name_year>\d{4})\b)?',
    re.IGNORECASE
)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
# A deadline keeps its record in RAM and in the list of urgent things until it passes, so
# only near days count. A day without a year is read as its next occurrence.
_DEADLINE_HORIZON_DAYS = 60

# ── Structural importance: text has code/technical content ────────────────────
_CODE_PATTERN = re.compile(
    r'(?:'
    r'def \w+\s*\('         # Python function
    r'|class \w+[\s(:]'     # class definition
    r'|import \w+'          # import statement
    r'|```'                 # code fence
    r'|`[^`]+`'             # inline code
    r'|\w+\.\w+\(\)'        # method call
    r')',
    re.MULTILINE
)


# ── NER gate ─────────────────────────────────────────────────────────────────
# Model NER is the most expensive step of the pipeline (gliner_small-v2.5: ~3.9 s
# on 512 tokens), and it was running on 100% of observations while the project
# targets `observer.ner_call_rate_target` = 0.3. These signals decide when the
# model is worth running; the regex half of HybridNER always runs, it is cheap.

# A capitalised word that does not open a sentence — the strongest cheap signal of
# a PER/ORG/LOC being present. Latin and Cyrillic, including ru/uk-specific letters.
_WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)
_UPPER_RE = re.compile(r"[A-ZА-ЯЁЄІЇҐ]", re.UNICODE)

# Dates the model can type as `date`; the regex half does not cover absolute ones.
_DATE_LIKE = re.compile(
    r"\d{1,2}[./-]\d{1,2}(?:[./-]\d{2,4})?"
    r"|\b\d{4}-\d{2}-\d{2}\b"
    r"|\b\d{1,2}\s+(?:янв|фев|мар|апр|мая|июн|июл|авг|сен|окт|ноя|дек"
    r"|січ|лют|бер|кві|трав|черв|лип|серп|вер|жовт|лист|груд"
    r"|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)",
    re.IGNORECASE,
)


def _has_mid_sentence_capital(text: str) -> bool:
    """True when a capitalised word appears somewhere other than a sentence start.

    Deliberately crude: it costs microseconds and only decides whether to spend
    seconds on the model. A missed proper noun degrades one session's tags; a
    false positive costs one model call.
    """
    sentence_start = True
    for match in _WORD_RE.finditer(text):
        word = match.group()
        if not sentence_start and _UPPER_RE.match(word):
            return True
        # The next word opens a sentence only if a terminator sits between them.
        tail = text[match.end() : match.end() + 3]
        sentence_start = any(ch in ".!?\n" for ch in tail)
    return False


def needs_model_ner(text: str, precision_items: list | None = None) -> tuple[bool, str]:
    """Decide whether this text is worth a model NER pass.

    Returns the decision and the reason, so `observer.filter` logs can explain the
    actual call rate rather than just report it.

    The decision is deterministic on purpose. Sampling down to hit the target rate
    would make the same text behave differently from run to run, and memory that
    is not reproducible cannot be debugged.
    """
    if _has_mid_sentence_capital(text):
        return True, "proper_noun"
    if _DATE_LIKE.search(text):
        return True, "date_like"
    if precision_items:
        return True, "precision_items"
    if len(text) > 300:
        return True, "long_text"
    return False, "none"


def _has_structural_importance(text: str, precision_items: list) -> bool:
    """True if text contains language-agnostic signals of importance."""
    if precision_items:
        return True
    if _CODE_PATTERN.search(text):
        return True
    # Long structured text (likely technical context, not idle chat)
    if len(text) > 300:
        return True
    return False


def parse_deadline(text: str, level: str) -> int | None:
    now = int(time.time())
    if level == "deadline_h":
        return now + 3600
    if level == "deadline_d":
        return now + 86400
    if level == "deadline_w":
        return now + 604800
    return None


def explicit_deadline(text: str) -> int | None:
    """End of the first coming day named in the text, or None.

    Today's date does not count: it is nearly always the date of the record itself or of a
    log line, and a deadline for today is said in words (URGENCY_SIGNALS).
    """
    today = datetime.now().date()
    for m in DEADLINE_PATTERN.finditer(text):
        try:
            if m["iso"]:
                end = datetime.strptime(m["iso"], "%Y-%m-%d")
            else:
                month = _MONTHS.index(m["name"][:3].lower()) + 1 if m["name"] else int(m["month"])
                year = int(m["year"] or m["name_year"] or today.year)
                end = datetime(year if year > 99 else 2000 + year, month, int(m["name_day"] or m["day"]))
                if end.date() < today and not (m["year"] or m["name_year"]):
                    end = end.replace(year=today.year + 1)
        except ValueError:  # 45.80 is not a day
            continue
        if today < end.date() <= today + timedelta(days=_DEADLINE_HORIZON_DAYS):
            return int(end.replace(hour=23, minute=59, second=59).timestamp())
    return None


def detect_urgency(text: str) -> tuple[str, int | None]:
    t = text.lower()
    for level in ("deadline_h", "deadline_d", "deadline_w"):
        if any(sig in t for sig in URGENCY_SIGNALS[level]):
            return level, parse_deadline(text, level)
    deadline = explicit_deadline(text)
    if deadline:
        return "deadline_d", deadline
    return "none", None


def detect_principle(text: str) -> bool:
    t = text.lower()
    return any(sig in t for sig in PRINCIPLE_SIGNALS)


def deterministic_filter(text: str) -> dict[str, Any]:
    """Classify text. Language-agnostic structural signals take priority.

    Returns:
        Dict with keys: importance, conflict, precision_items, needs_ner,
                        urgency, deadline_val.
    """
    t = text.lower()

    # 1. Collect structural precision items (language-agnostic)
    precision_items = []
    for ptype, pat in PRECISION_PATTERNS.items():
        for m in re.findall(pat, text, re.IGNORECASE):
            precision_items.append({"type": ptype, "value": m})

    # 2. Principle check (multilingual)
    if detect_principle(text):
        importance = "principle"
    # 3. Critical keywords (multilingual)
    elif any(w in t for w in CRITICAL):
        importance = "critical"
    # 4. Important keywords (multilingual)
    elif any(w in t for w in IMPORTANT) or _has_structural_importance(text, precision_items):
        importance = "important"
    else:
        importance = "background"

    conflict = any(w in t for w in CONFLICT)
    urgency, deadline_val = detect_urgency(text)

    # NER needed unless we already have strong structural signal
    needs_ner = importance not in ("critical", "principle") or not precision_items

    return {
        "importance": importance,
        "conflict": conflict,
        "precision_items": precision_items,
        "needs_ner": needs_ner,
        "urgency": urgency,
        "deadline_val": deadline_val,
    }
