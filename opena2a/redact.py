"""Remove private addresses from text used in public diagnostics."""

from collections.abc import Iterable
import re

# Keep the public address exceptions aligned with scripts/privacy_scan.py.
_EMAIL_RE = re.compile(
    r'(?<![A-Za-z0-9.%+-])[A-Za-z0-9][A-Za-z0-9._%+-]*@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}(?![A-Za-z0-9-])'
)
_ALLOWED_EMAIL = 'noreply@anthropic.com'
_ALLOWED_DOMAINS = ('@users.noreply.github.com', '@example.com')


def redact_emails(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        address = match[0]
        lower = address.lower()
        return address if lower == _ALLOWED_EMAIL or lower.endswith(_ALLOWED_DOMAINS) else '<email>'

    return _EMAIL_RE.sub(replace, text)


def redact_lines(lines: Iterable[str]) -> tuple[str, ...]:
    return tuple(redact_emails(line) for line in lines)
