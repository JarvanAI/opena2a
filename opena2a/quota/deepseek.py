"""Read DSH's local DeepSeek reference and collect its account balance."""

from decimal import Decimal, InvalidOperation
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import stat
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .model import Balance, QuotaSourceError

BALANCE_URL = 'https://api.deepseek.com/user/balance'
_MAX_BODY = 64 * 1024
_KEY_LINE = re.compile(r"""  DEEPSEEK_API_KEY:[ \t]*(['"]?)([A-Za-z0-9_-]+)\1[ \t]*(?:#.*)?""")


def read_dsh_key() -> str:
    if not hasattr(os, 'getuid'):
        raise QuotaSourceError('dsh_credential_unverified')
    path = Path.home() / '.dsh' / '.credentials.yaml'
    try:
        with path.open(encoding='utf-8') as source:
            metadata = os.fstat(source.fileno())
            if (metadata.st_uid != os.getuid() or not stat.S_ISREG(metadata.st_mode)
                    or stat.S_IMODE(metadata.st_mode) & ~0o600):
                raise QuotaSourceError('dsh_credential_unverified')
            text = source.read()
    except FileNotFoundError:
        raise QuotaSourceError('dsh_credential_missing') from None
    except (OSError, UnicodeError):
        raise QuotaSourceError('dsh_credential_unverified') from None

    # DSH writes version 1 refs as a two-space scalar mapping. Read only the
    # canonical key entry and leave all other credential records untouched.
    in_refs = False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        if not line.startswith(' '):
            in_refs = line.split('#', 1)[0].rstrip() == 'refs:'
        elif in_refs and (match := _KEY_LINE.fullmatch(line)):
            return match[2]
    raise QuotaSourceError('dsh_credential_missing')


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_balance(account: str, key: str, now: str) -> list[Balance]:
    request = Request(BALANCE_URL, headers={'Authorization': f'Bearer {key}', 'Accept': 'application/json'})
    try:
        with build_opener(_NoRedirect()).open(request, timeout=10) as response:
            body = response.read(_MAX_BODY + 1)
            if len(body) > _MAX_BODY:
                raise QuotaSourceError('dsh_invalid_response')
            # A bounded HTTPResponse.read can silently return less than Content-Length.
            if response.length:
                raise QuotaSourceError('dsh_network')
            payload = json.loads(body)
    except HTTPError as error:
        error.close()
        raise QuotaSourceError(f'dsh_http_{error.code}') from None
    except (HTTPException, URLError, OSError):
        raise QuotaSourceError('dsh_network') from None
    except ValueError:
        raise QuotaSourceError('dsh_invalid_response') from None

    available = payload.get('is_available') if isinstance(payload, dict) else None
    items = payload.get('balance_infos') if isinstance(payload, dict) else None
    if not isinstance(available, bool) or not isinstance(items, list):
        raise QuotaSourceError('dsh_invalid_response')

    balances = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        currency, amount = item.get('currency'), item.get('total_balance')
        if currency not in ('USD', 'CNY') or not isinstance(amount, str):
            continue
        try:
            if Decimal(amount).is_finite():
                balances[currency] = Balance(account, currency, amount, available, now)
        except InvalidOperation:
            continue
    if not balances:
        raise QuotaSourceError('dsh_invalid_response')
    return list(balances.values())
