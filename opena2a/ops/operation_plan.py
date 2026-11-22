"""Persist scoped D36 approvals and operation receipts on the local host."""

from contextlib import contextmanager
from datetime import timedelta
import json
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

from ..daemon.delivery import atomic_private_text
from ..daemon.service import private_lock
from ..timeutil import format_utc, utc_now


class PlanError(ValueError):
    def __init__(self, code: str, *, reason: str | None = None):
        super().__init__(code)
        self.code = code
        self.reason = reason


_PLAN_ID = re.compile(r'[0-9a-f]{32}')


def route_selector(route):
    return {key: route[key] for key in ('agent', 'model', 'effort')}


class OperationPlans:
    def __init__(self, root, *, clock=format_utc):
        self.root = Path(root)
        self.clock = clock

    def _path(self, plan_id, extension='.json'):
        if not isinstance(plan_id, str) or not _PLAN_ID.fullmatch(plan_id):
            raise PlanError('invalid_plan')
        return self.root / (plan_id + extension)

    def _private_root(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        meta = self.root.lstat()
        if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
            raise PlanError('plan_permissions')

    def create(self, spec, *, ttl=timedelta(minutes=30), initial=None):
        self._private_root()
        now = utc_now(self.clock())
        plan_id = uuid4().hex
        record = dict(approval=None, phase='planned')
        record.update(initial or {})
        record.update(id=plan_id, spec=spec, created_at=format_utc(now),
                      expires_at=format_utc(now + ttl), revoked=False)
        self.save(record)
        return plan_id

    def read(self, plan_id):
        path = self._path(plan_id)
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), encoding='utf-8') as handle:
            meta = os.fstat(handle.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
                raise PlanError('plan_permissions')
            record = json.loads(handle.read(1024 * 1024))
        if record.get('id') != plan_id:
            raise PlanError('invalid_plan')
        return record

    def records(self):
        for file in sorted(self.root.glob('*.json')):
            try:
                yield self.read(file.stem)
            except (OSError, ValueError):
                continue

    def save(self, record):
        atomic_private_text(self._path(record['id']), json.dumps(record, ensure_ascii=True))

    @contextmanager
    def locked(self, plan_id):
        self._private_root()
        with private_lock(self._path(plan_id, '.lock'), blocking=False):
            yield self.read(plan_id)

    def require(self, record, *, recovery=False):
        if record['approval'] is None:
            raise PlanError('approval_required')
        if recovery:
            return
        if record['revoked']:
            raise PlanError('approval_revoked')
        if utc_now(self.clock()) >= utc_now(record['expires_at']):
            raise PlanError('plan_expired')

    def authorize(self, plan_id, host, *, pid, human=False, asked_at=None, revoke=False, routes=None):
        with self.locked(plan_id) as record:
            runtime = record['spec']['runtime']
            if revoke:
                operator = host.operator(pid, runtime)
                if not operator:
                    terminal = host.terminal(pid, runtime)
                    if (record['approval'] is None or not terminal
                            or list(terminal[:2]) != record['approval']['endpoint']):
                        raise PlanError('approval_required')
                record['revoked'] = True
            else:
                now = utc_now(self.clock())
                if record['revoked']:
                    raise PlanError('approval_revoked')
                if now >= utc_now(record['expires_at']):
                    raise PlanError('plan_expired')
                if record['approval'] is not None:
                    raise PlanError('already_confirmed')
                if human:
                    if not asked_at or not utc_now(record['created_at']) <= utc_now(asked_at) <= now:
                        raise PlanError('human_confirmation_required')
                    terminal = host.terminal(pid, runtime)
                    endpoint = terminal[:2] if terminal else ()
                else:
                    operator = host.operator(pid, runtime)
                    endpoint = operator[1:3] if operator else ()
                if not endpoint:
                    raise PlanError('approval_required')
                approval = {'by': 'human' if human else 'rootorc',
                            'endpoint': list(endpoint), 'at': format_utc(now),
                            'asked_at': asked_at if human else None}
                if routes:
                    requested = {tuple(route.split('/')) for route in routes}
                    available = {tuple(selector.values()): selector
                                 for selector in map(route_selector, record['spec'].get('routes', ()))}
                    if not requested <= available.keys():
                        raise PlanError('route_not_in_plan')
                    approval['routes'] = [selector for key, selector in available.items() if key in requested]
                record['approval'] = approval
            self.save(record)
            return record
