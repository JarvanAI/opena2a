"""Normalized quota facts and shared window validation."""

from dataclasses import dataclass, field

PERIODS = ('5h', 'weekly', 'monthly')
POOLS = ('default', 'gemini', 'claude-gpt', 'argon', 'cursor-models', 'other')
AGY_GROUP_POOLS = {
    'Gemini Models': 'gemini',
    'Claude and GPT models': 'claude-gpt',
    'Gemini 4 Argon': 'argon',
}
CURSOR_BUCKET_POOLS = {'Cursor Models': 'cursor-models', 'Other Models': 'other'}


def period_for_minutes(minutes: float) -> str | None:
    if minutes == 300:
        return '5h'
    if minutes == 10080:
        return 'weekly'
    if type(minutes) in (int, float) and 40320 <= minutes <= 44640:
        return 'monthly'
    return None


def valid_percent(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value <= 100


@dataclass(frozen=True)
class Observation:
    account: str
    agent: str
    pool: str
    period: str
    used_percent: float
    resets_at: str | None
    observed_at: str


@dataclass(frozen=True)
class ResetCredits:
    account: str
    observed_at: str
    available: int
    expiries: tuple[str, ...]


@dataclass(frozen=True)
class Balance:
    account: str
    currency: str
    total_balance: str
    is_available: bool
    observed_at: str


@dataclass
class ParseResult:
    observations: list[Observation] = field(default_factory=list)
    credits: list[ResetCredits] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    active: dict[str, str] = field(default_factory=dict)
    balances: list[Balance] = field(default_factory=list)


class QuotaSourceError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code
