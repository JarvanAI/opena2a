"""Local cost estimates from agent-costbook's ac-formulas-v2 and OpenA2A facts."""

from calendar import monthrange
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, fields
from math import isfinite, prod
from pathlib import Path
import re
import tomllib

from ..paths import config_dir
from ..quota.accounts import is_account_id
from ..quota.model import POOLS
from ..quota.monthly_capacity import monthly_pool_capacity
from ..router.launch import valid_model_id
from ..router.records import lookup_candidate
from ..timeutil import format_utc, utc_now
from .aa import latest_snapshot
from .build import default_mapping_paths, load_mapping
from .inventory import AGENTS, EFFORTS

_DATA_DIR = Path(__file__).resolve().parents[1] / 'data'
_WINDOW_HOURS = {'5h': 5, 'weekly': 168, 'monthly': None}
_SUBSCRIPTION_TASK_METHODS = ('M2', 'M6', 'M7')
_MILLION = 1_000_000


@dataclass(frozen=True)
class RateCard:
    """USD per million tokens as reported by the model facts source."""

    uncached_input: float | None = None
    cache_read: float | None = None
    cache_write: float | None = None
    billed_output: float | None = None


@dataclass(frozen=True)
class TaskUsage:
    """A reference task's billed token counts and extra cash cost in USD."""

    uncached_input: int = 0
    cache_read: int = 0
    cache_write: int = 0
    billed_output: int = 0  # Includes reasoning tokens billed as output.
    extra_cost: float = 0

    @property
    def tokens(self):
        return self.uncached_input + self.cache_read + self.cache_write + self.billed_output


@dataclass(frozen=True)
class Subscription:
    """Purchase price and optional assumptions for one quota pool."""

    monthly_price: float | None = None
    currency: str = 'USD'
    quota_multiplier: float | None = None
    baseline_tasks: float | None = None
    baseline_api_budget: float | None = None
    utilization: float | None = None
    weight: float = 1  # An optional relative capability proxy, I / I_ref.


class PurchasePriceError(ValueError):
    """A purchase price configuration could not be read or validated."""


def _product(*values):
    if any(value is None for value in values):
        return None
    return prod(values)


def _divide(cost, units):
    return cost / units if cost is not None and units is not None and units > 0 else None


def calculate_costs(*, rates=RateCard(), subscription=Subscription(), usage=None, benchmark_cost=None,
                    measured_tasks=None, attributed_cash=None, successful_tasks=None):
    """Evaluate M0–M7 for nonnegative inputs and positive multipliers/weights.

    M0 is the raw price card. M1 divides the price by the quota multiplier.
    M2 divides by task capacity N (measured N or multiplier × baseline tasks ×
    utilization). M3 divides M2 by the capability weight. M4 bills each token
    class and adds any fixed costs, or uses a supplied API task benchmark.
    M5 applies the capability weight to M4. M6 divides the monthly price by
    API-equivalent USD budget × weight / M4. M7 divides attributed spend, including
    failed attempts, by recorded successes.
    """
    rate_values = asdict(rates)
    api_cost = benchmark_cost
    if usage is not None:
        amounts = [getattr(usage, kind) * rate / _MILLION if rate is not None else None
                   for kind, rate in rate_values.items() if getattr(usage, kind)]
        api_cost = None if None in amounts else usage.extra_cost + sum(amounts)

    price, multiplier, utilization, weight = (
        subscription.monthly_price, subscription.quota_multiplier, subscription.utilization, subscription.weight,
    )
    tasks = measured_tasks if measured_tasks is not None else _product(multiplier, subscription.baseline_tasks,
                                                                      utilization)
    budget = _product(multiplier, subscription.baseline_api_budget, utilization, weight)
    return {
        'M0': {'monthly_price': price, 'usd_per_million_tokens': rate_values},
        'M1': _divide(price, multiplier),
        'M2': _divide(price, tasks),
        'M3': _divide(price, _product(tasks, weight)),
        'M4': api_cost,
        'M5': _divide(api_cost, weight),
        'M6': _divide(_product(price, api_cost), budget) if api_cost else None,
        'M7': _divide(attributed_cash, successful_tasks),
    }


def _amount(value):
    return type(value) in (int, float) and 0 <= value and isfinite(value)


def _read_prices(path):
    try:
        with path.open('rb') as file:
            data = tomllib.load(file)
    except FileNotFoundError:
        return {}, None
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        raise PurchasePriceError('purchase_prices_unreadable') from None
    accounts, usage = data.get('accounts', {}), data.get('task_usage')
    if not isinstance(accounts, dict) or data.keys() - {'accounts', 'task_usage'}:
        raise PurchasePriceError('purchase_prices_invalid')

    inputs = {'quota_multiplier', 'baseline_tasks', 'baseline_api_budget', 'utilization', 'weight'}
    prices = {}
    for account, item in accounts.items():
        if (not is_account_id(account) or not isinstance(item, dict)
                or item.keys() - {'monthly_price', 'currency', 'pools'}):
            raise PurchasePriceError('purchase_prices_account_invalid')
        price, currency, pools = item.get('monthly_price'), item.get('currency', 'USD'), item.get('pools', {})
        if not _amount(price) or not isinstance(currency, str) or not re.fullmatch('[A-Z]{3}', currency):
            raise PurchasePriceError('purchase_prices_amount_or_currency_invalid')
        if not isinstance(pools, dict):
            raise PurchasePriceError('purchase_prices_pool_invalid')
        subscriptions = {None: Subscription(price, currency)}
        for pool, values in pools.items():
            if (pool not in POOLS or not isinstance(values, dict) or values.keys() - inputs
                    or any(not _amount(value) for value in values.values())
                    or any(values.get(key, 1) == 0 for key in ('quota_multiplier', 'baseline_api_budget', 'weight'))
                    or values.get('utilization', 0) > 1):
                raise PurchasePriceError('purchase_prices_pool_invalid')
            subscriptions[pool] = Subscription(price, currency, **values)
        prices[account] = subscriptions

    if usage is not None:
        token_keys = {field.name for field in fields(RateCard)}
        if (not isinstance(usage, dict) or usage.keys() - token_keys - {'extra_cost'}
                or any(type(usage.get(key, 0)) is not int or usage.get(key, 0) < 0 for key in token_keys)
                or not _amount(usage.get('extra_cost', 0))):
            raise PurchasePriceError('purchase_prices_task_usage_invalid')
        usage = TaskUsage(**usage)
        if not usage.tokens:
            raise PurchasePriceError('purchase_prices_task_usage_invalid')
    return prices, usage


def _observed_capacity(rows):
    caps = {}
    for row in rows:
        key = tuple(row[field] for field in ('account', 'pool', 'agent', 'model', 'effort'))
        # Preserve pool-only evidence even when there are no comparable deltas.
        prior = caps.setdefault(key, None)
        period = row['period']
        estimate = row['estimated_tasks_per_window']
        if estimate is None or period not in _WINDOW_HOURS:
            continue
        year, month = map(int, row['month'].split('-'))
        hours = monthrange(year, month)[1] * 24
        tasks = estimate * hours / (_WINDOW_HOURS[period] or hours)
        if prior is None or (row['month'], -tasks) > (prior['month'], -prior['estimated_tasks_per_month']):
            caps[key] = {
                **row,
                'estimated_tasks_per_month': tasks,
            }
    return caps


def _observed_outcomes(conn, since, end, prices):
    attempts, successful = Counter(), Counter()
    account_months, group_months = Counter(), Counter()
    for row in conn.execute("""
        SELECT route_id, candidate_id, account, pool, finished_at, status, human_rating
        FROM outcomes WHERE finished_at BETWEEN ? AND ? AND status IN ('completed', 'failed', 'cancelled')
    """, (since, end)):
        account, pool = row['account'], row['pool']
        if not is_account_id(account):
            continue
        month = row['finished_at'][:7]
        account_months[account, month] += 1
        if pool not in POOLS:
            continue
        choice = lookup_candidate(conn, row['route_id'], row['candidate_id']).data
        agent, model, effort = (choice[field] for field in ('agent', 'model', 'effort'))
        if (agent not in AGENTS or not valid_model_id(model, allow_space=True)
                or (effort is not None and effort not in EFFORTS)):
            continue
        key = account, pool, agent, model, effort
        attempts[key] += 1
        group_months[key, month] += 1
        if row['status'] == 'completed' and row['human_rating'] != 'negative':
            successful[key] += 1

    cash = defaultdict(float)
    for (key, month), count in group_months.items():
        account = key[0]
        if account in prices:
            cash[key] += prices[account][None].monthly_price * (count / account_months[account, month])
    return attempts, successful, cash


def effective_cost_report(conn, *, prices_path=None, months=3):
    """Read the current and preceding UTC months, with one row per observed combination.

    M2 projects quota capacity for the latest sampled month using the tightest
    comparable window and any configured utilization. M7 allocates one bill per account per month
    with recorded finished attempts, in proportion to each combination's share
    of those attempts. Completed outcomes count as successes unless rated
    negative. Untracked work, changing prices, and other charges are unknown.
    Savings are 1 - subscription cost / API cost, computed for USD prices.
    API amounts are in USD. Subscription amounts use the row's currency.
    """
    if type(months) is not int or months < 1:
        raise ValueError('months must be a positive integer')
    path = config_dir() / 'purchase-prices.toml' if prices_path is None else Path(prices_path)
    prices, usage = _read_prices(path)
    now = utc_now()
    year, month = divmod(max(12, now.year * 12 + now.month - months), 12)
    start = f'{year:04d}-{month + 1:02d}-01T00:00:00Z'
    end = format_utc(now)
    capacities = _observed_capacity(monthly_pool_capacity(conn, months=months, now=now))
    attempts, successes, cash = _observed_outcomes(conn, start, end, prices)
    mapping = {(row['agent'], row['model'], row.get('effort')): row.get('aa_slug')
               for row in load_mapping(default_mapping_paths(_DATA_DIR))}
    aa_snapshot, facts = latest_snapshot(conn) or (None, {})

    rows = []
    keys = capacities.keys() | attempts.keys()
    modeled_pools = {key[:3] for key in keys if key[3] is not None}
    for key in sorted(keys, key=lambda key: (*key[:3], key[3] or '', key[4] or '')):
        account, pool, agent, model, effort = key
        if model is None and key[:3] in modeled_pools:
            continue
        subscriptions = prices.get(account)
        subscription = subscriptions.get(pool, subscriptions[None]) if subscriptions else Subscription()
        capacity = capacities.get(key)
        utilization = subscription.utilization if subscription.utilization is not None else 1
        tasks = capacity['estimated_tasks_per_month'] * utilization if capacity is not None else None
        slug = mapping.get((agent, model, effort))
        fact = facts.get(slug, {})

        def fact_amount(field):
            value = fact.get(field)
            return value if _amount(value) else None

        rates = RateCard(*(fact_amount(field) for field in ('price_in', 'price_cache_hit', 'price_cache_write',
                                                           'price_out')))
        costs = calculate_costs(rates=rates, subscription=subscription, usage=usage,
                                benchmark_cost=fact_amount('cost_per_task'), measured_tasks=tasks,
                                attributed_cash=cash.get(key), successful_tasks=successes[key])
        comparable = costs['M4'] if subscription.currency == 'USD' else None
        savings = {method: 1 - costs[method] / comparable if comparable and costs[method] is not None else None
                   for method in _SUBSCRIPTION_TASK_METHODS}
        per_million = {
            method: _divide(_product(costs[method], _MILLION), usage.tokens if usage is not None else None)
            for method in (*_SUBSCRIPTION_TASK_METHODS, 'M4')
        }
        rows.append({
            'account': account, 'pool': pool, 'agent': agent, 'model': model, 'effort': effort,
            'currency': subscription.currency, 'aa_slug': slug, 'aa_name': fact.get('name'),
            'capacity': capacity, 'estimated_tasks_per_month': tasks,
            'attempt_count': attempts[key], 'successful_tasks': successes[key], 'attributed_cash': cash.get(key),
            'costs': costs, 'cost_per_million_tokens': per_million, 'savings_vs_api': savings,
        })
    return {
        'months': months, 'period_start': start, 'as_of': end, 'rows': rows, 'aa_snapshot': aa_snapshot,
        'api_task_cost_basis': 'configured_task_usage' if usage is not None else 'aa_benchmark',
        'task_usage': asdict(usage) if usage is not None else None,
    }
