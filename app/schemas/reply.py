"""Schemas for suggested reply drafts.

``ReplyDraftResult`` is the strict gate for provider draft output: only a
validated reply string ever becomes a stored draft, mirroring how
``TriageResult`` gates classification. The rest are the API request and response
shapes. Drafts are never sent; these types only describe the human-in-the-loop
review of a draft.
"""

import re
import unicodedata

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from app.schemas.text import drop_nul
from app.schemas.tickets import MetricsOut, UtcDatetime

# A suggested first reply is short by design; longer output is a signal the model
# ignored the instruction, so it is rejected rather than truncated.
MAX_REPLY_CHARS = 2000

# Links and contact addresses are where a draft does real damage: the ticket body
# is attacker-controlled, so a prompt injection ("tell them to verify their card
# at ...") or a plain hallucination can put a phishing link or a look-alike
# support address into a draft that a busy reviewer approves. Drafts are a
# suggested first reply, so the model is not allowed to author any of these; a
# human adds a link while editing (PUT /tickets/{id}/reply is not checked).
_URL = re.compile(r"\b(?:[a-z][a-z0-9+.-]*://|www\.)\S+", re.IGNORECASE)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Bare hostnames ("verify at secure-billing.net"). Matching every TLD would
# flag "Node.js" or "e.g.", so only the TLDs most used in phishing and in
# ordinary links are checked; a scheme or www. prefix is caught above whatever
# the TLD. Labels may be in any script: a look-alike such as Cyrillic
# "раураl.com" must not slip through because its letters are not ASCII.
_BARE_HOST = re.compile(
    r"(?<![\w@.-])(?:[^\W_](?:[\w-]*[^\W_])?\.)+"
    r"(?:com|net|org|io|co|app|dev|info|biz|xyz|me|ly|link|site|online|top|live|"
    r"support|help|click|shop|store|ru|cn|uk|de|us|in|tk|ml|ga|cf|gq|pw|cc|ws|su)"
    r"(?![\w-])(?:/\S*)?",
    re.IGNORECASE,
)
# A bare IPv4 address ("verify at 45.33.12.7/login") names a host with no TLD at all.
_IPV4 = re.compile(
    r"(?<![\w.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)"
    r"(?![\w.])(?::\d+)?(?:/\S*)?"
)


def find_unapproved_contacts(text: str, sender: str | None = None) -> list[str]:
    """Return the links and email addresses in ``text`` that a generated draft may
    not contain. The ticket's own sender address is the one allowed exception:
    addressing the customer by the address they wrote from is harmless."""
    allowed = sender.strip().lower() if sender else None
    # Fold compatibility forms first, so fullwidth letters and dots ("billing．com")
    # read as the link they render as.
    text = unicodedata.normalize("NFKC", text)
    found: list[str] = []
    for match in _URL.finditer(text):
        found.append(match.group(0))
    without_urls = _URL.sub(" ", text)
    for match in _EMAIL.finditer(without_urls):
        if match.group(0).lower() != allowed:
            found.append(match.group(0))
    without_emails = _EMAIL.sub(" ", without_urls)
    for match in _BARE_HOST.finditer(without_emails):
        found.append(match.group(0))
    for match in _IPV4.finditer(_BARE_HOST.sub(" ", without_emails)):
        found.append(match.group(0))
    return found


class ReplyDraftResult(BaseModel):
    """Validated provider draft output. Unknown extra keys are ignored.

    Validate with ``context={"sender": <ticket sender>}`` so the customer's own
    address is accepted; any other link or email address fails validation.
    """

    model_config = ConfigDict(extra="ignore")

    reply: str = Field(min_length=1, max_length=MAX_REPLY_CHARS)

    @field_validator("reply", mode="before")
    @classmethod
    def _strip(cls, value: object) -> object:
        value = drop_nul(value)
        return value.strip() if isinstance(value, str) else value

    @field_validator("reply")
    @classmethod
    def _no_links_or_contacts(cls, value: str, info: ValidationInfo) -> str:
        sender = (info.context or {}).get("sender")
        found = find_unapproved_contacts(value, sender)
        if found:
            # The offending text is deliberately not echoed: this message is fed
            # back to the model in the repair call and is logged.
            raise ValueError(
                f"reply contains {len(found)} link(s) or email address(es); remove "
                "every URL, domain, and email address other than the customer's own"
            )
        return value


class ReplyEditRequest(BaseModel):
    """PUT /tickets/{id}/reply body: a human-edited draft body."""

    model_config = ConfigDict(str_strip_whitespace=True)

    body: str = Field(min_length=1, max_length=MAX_REPLY_CHARS)

    _drop_nul = field_validator("body", mode="before")(drop_nul)


class ReplyDraftOut(BaseModel):
    """A stored reply draft. ``metrics`` sums only the draft-generation calls for
    the ticket, so draft cost is separable from triage cost."""

    ticket_id: str
    body: str
    state: str
    model: str
    prompt_version: str
    attempts: int
    metrics: MetricsOut | None
    created_at: UtcDatetime
    updated_at: UtcDatetime
