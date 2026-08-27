"""Pure normalization functions. No I/O, no AWS, no globals.

These are separate from the pipeline on purpose: every one of them is a place
where a plausible-looking shortcut silently corrupts data, so they need to be
readable and testable in isolation. See `tests/test_normalize.py`.
"""

import re

# ---------------------------------------------------------------------------
# Phone — remediation item 8 (F-10)
# ---------------------------------------------------------------------------

_NON_DIGIT = re.compile(r"[^0-9]")


def to_e164(raw: str | None) -> str | None:
    """Normalize a US phone string to E.164, or None if it cannot be trusted.

    Returning None rather than a best guess is the whole point. An inbound
    Connect ANI arrives as E.164 and is matched exactly, so a wrong
    normalization does not fail to find a caller — it finds the *wrong* caller,
    and every downstream disclosure follows from that. Only two digit lengths
    can be normalized without inventing information:

      10 digits           -> assume NANP, prefix +1
      11 digits, leading 1 -> already has the country code

    Anything else (extensions, short codes, international, truncated entry) is
    unresolvable here and must be left for a human. F-10 is S3 or S1 depending
    entirely on whether the read path normalizes; this function is that path.
    """
    if raw is None:
        return None
    digits = _NON_DIGIT.sub("", raw)
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    return None


def normalize_email(raw: str | None) -> str | None:
    """Lowercase and strip. Deliberately does NOT strip Gmail dots or +tags.

    Canonicalizing `a.b+x@gmail.com` to `ab@gmail.com` would merge addresses
    that the customer may be using to keep accounts apart, and email is an
    authentication factor here (F-15). Case and whitespace are safe; provider-
    specific canonicalization is not.
    """
    if raw is None:
        return None
    cleaned = raw.strip().lower()
    return cleaned or None


# ---------------------------------------------------------------------------
# Order status — remediation item 15 (F-04, F-05)
# ---------------------------------------------------------------------------

# The canonical enum. Six states, not the "roughly eight" the assessment
# estimated from the 24 raw spellings.
CANONICAL_STATUSES = (
    "PENDING",
    "PROCESSING",
    "SHIPPED",
    "DELIVERED",
    "CANCELLED",
    "RETURNED",
)

# Every raw value is mapped by an explicit entry. There is no fallback rule, no
# case-folding pass, no fuzzy match -- F-04's central warning is that
# `COMPLETE` and `RMA_COMPLETE` share a prefix and mean DELIVERED and RETURNED,
# which are opposite outcomes. Any similarity-based mapping gets that pair
# wrong, and gets it wrong on 165 orders.
#
# `provenance` records how the mapping was established, because that determines
# who has to re-approve it if the OMS changes:
#   self_describing -- the raw value names its own state; no interpretation
#   archaeology     -- the raw value is opaque and the meaning came from
#                      remediation item 14, the OMS investigation. These are the
#                      F-05 values, and they are the ones that are only as
#                      trustworthy as that investigation was.
STATUS_MAP: dict[str, tuple[str, str]] = {
    # self-describing, differing only in case or whitespace
    "PENDING": ("PENDING", "self_describing"),
    "Pending": ("PENDING", "self_describing"),
    "pending": ("PENDING", "self_describing"),
    "PROCESSING": ("PROCESSING", "self_describing"),
    "processing": ("PROCESSING", "self_describing"),
    "SHIPPED": ("SHIPPED", "self_describing"),
    "shipped": ("SHIPPED", "self_describing"),
    "Shipped ": ("SHIPPED", "self_describing"),  # trailing space is load-bearing
    "In Transit": ("SHIPPED", "self_describing"),
    "in_transit": ("SHIPPED", "self_describing"),
    "DELIVERED": ("DELIVERED", "self_describing"),
    "Delivered": ("DELIVERED", "self_describing"),
    "delivered": ("DELIVERED", "self_describing"),
    "CANCELLED": ("CANCELLED", "self_describing"),
    "cancelled": ("CANCELLED", "self_describing"),
    "CANCELED": ("CANCELLED", "self_describing"),  # one-l spelling, same state
    "RETURNED": ("RETURNED", "self_describing"),
    "returned": ("RETURNED", "self_describing"),
    # opaque -- meaning established by OMS archaeology, not by inspection
    "COMPLETE": ("DELIVERED", "archaeology"),
    "RMA_COMPLETE": ("RETURNED", "archaeology"),
    "Void": ("CANCELLED", "archaeology"),
    "In Progress": ("PROCESSING", "archaeology"),
    "PICKING": ("PROCESSING", "archaeology"),
    "AWAITING_PAYMENT": ("PENDING", "archaeology"),
}


def canonical_status(raw: str | None) -> tuple[str, str, str]:
    """Map a raw status to (canonical, confidence, provenance).

    An unmapped value returns ("UNKNOWN", "unknown", "unmapped") rather than
    guessing or passing the raw value through. The write-path validator
    (item 16) is what should prevent unmapped values from ever existing, but the
    read path still has to fail closed when one does, because a status the agent
    cannot interpret and a status the agent interprets wrongly look identical to
    the customer -- and only one of them is recoverable.
    """
    if raw is None:
        return ("UNKNOWN", "unknown", "unmapped")
    entry = STATUS_MAP.get(raw)
    if entry is None:
        return ("UNKNOWN", "unknown", "unmapped")
    canonical, provenance = entry
    return (canonical, "confirmed", provenance)


# ---------------------------------------------------------------------------
# PII in free text — remediation items 17, 18 (F-06)
# ---------------------------------------------------------------------------

# Typed placeholders, not deletion. A redacted note still has to be usable by a
# human reading the case history: "cx read card over phone [REDACTED:CARD]"
# tells the next agent what happened, while silently dropping the number leaves
# a sentence that reads as though nothing was said.
_PII_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # 13-16 digit card numbers, with or without separators. The separator class
    # is bounded to space and hyphen so this cannot swallow a date range.
    ("CARD", re.compile(r"\b(?:\d[ -]?){12,18}\d\b")),
    ("SSN", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    # Password disclosure is a phrase pattern, not a value pattern: there is no
    # shape that distinguishes a password from any other word, so the only
    # signal is the human saying they are about to give one.
    #
    # The lookbehind is not defensive tidiness. Without it the pattern matches
    # the word PASSWORD inside its own placeholder, so a second pass over an
    # already-redacted note rewrites "pw is [REDACTED:PASSWORD]" as
    # "[REDACTED:PASSWORD]" and each re-run consumes a little more of the
    # sentence. A remediation pipeline gets re-run; this failed the E3 check on
    # exactly the 3 notes it applies to, and it fails on the second run, not the
    # first, which is why the verify pass exists.
    (
        "PASSWORD",
        re.compile(
            r"(?<!REDACTED:)\b(?:pw|password|passcode|pin)\b\s*(?:is|=|:)?\s*\S+",
            re.IGNORECASE,
        ),
    ),
)


def redact_pii(text: str | None) -> tuple[str | None, list[str]]:
    """Replace sensitive substrings with typed placeholders.

    Returns the redacted text and the list of placeholder types applied, so the
    pipeline can count what it found without ever recording the matched value.
    That constraint is not cosmetic: a remediation report that quotes the card
    number it removed has moved the defect rather than fixed it, and the report
    is usually less well protected than the source system.
    """
    if text is None:
        return (None, [])
    found: list[str] = []
    out = text
    for label, pattern in _PII_PATTERNS:
        out, n = pattern.subn(f"[REDACTED:{label}]", out)
        found.extend([label] * n)
    return (out, found)
