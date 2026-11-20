"""Plan and guard an operator-approved agy account transition."""

from dataclasses import dataclass, field
import time
from uuid import NAMESPACE_OID, uuid4, uuid5


class SwitchError(ValueError):
    """A fixed, public diagnostic for a blocked transition."""


@dataclass(frozen=True, repr=False)
class Pane:
    handle: str
    incarnation: str
    shell: tuple[int, int]
    process: tuple[int, int]
    home: str
    state: str
    observation: str
    dispatched: bool
    argv: tuple[str, ...]
    cwd: str
    conversation: str | None = None

    @property
    def binding(self):
        return (self.handle, self.incarnation, self.shell, self.process, self.home,
                self.dispatched, self.argv, self.cwd, self.conversation)


@dataclass(frozen=True)
class Census:
    runtime: str = field(repr=False)
    revision: str = field(repr=False)
    panes: tuple[Pane, ...] = field(repr=False)
    codes: tuple[str, ...] = ()


ACCOUNT_ACTIONS = ('import', 'switch', 'refresh', 'routes', 'rollback')
STEPS = ('status', 'check-idle', 'approve', 'revoke', 'exit', 'check-exit')
IDLE_TIMEOUT = 1800


class Plan:
    def __init__(self, host, target, scope, *, clock=time.monotonic):
        self.host = host
        self.id = uuid4().hex
        self.target = target
        self.scope = scope
        self.clock = clock
        self.deadline = clock() + IDLE_TIMEOUT
        self.census = host.scan()
        self.tabs = {f'tab-{i}': pane for i, pane in enumerate(self._selected(self.census), 1)}
        self.current = {pane.handle: pane for pane in self.tabs.values()}
        self.idle_checks = {}
        self.approver = None
        self.confirmed = False
        self.approved = set()
        self.exits = {}

    def _selected(self, census):
        return tuple(pane for pane in census.panes if self.scope == 'all-agy' or pane.home == 'default')

    def _refresh(self):
        observed = self.host.scan()
        if (observed.runtime, observed.revision) != (self.census.runtime, self.census.revision):
            raise SwitchError('inventory_changed')
        if observed.codes:
            raise SwitchError('inventory_blocked')
        current = {pane.handle: pane for pane in self._selected(observed)}
        originals = {pane.handle: (tab, pane) for tab, pane in self.tabs.items()}
        if (current.keys() - originals.keys()
                or any(current[handle].binding != originals[handle][1].binding
                       or self.exits.get(originals[handle][0]) == 'exited' for handle in current)
                or any(originals[handle][0] not in self.exits for handle in originals.keys() - current.keys())):
            raise SwitchError('inventory_changed')
        self.current = current

    def _idle(self, tab, pane):
        return pane.state == 'idle' or (pane.state == 'observe'
                                       and self.idle_checks.get(tab) == pane.observation)

    def view(self, code='plan', *, preview=False):
        tabs = []
        for tab, original in self.tabs.items():
            pane = self.current.get(original.handle, original)
            tabs.append({'tab': tab, 'home': pane.home,
                         'state': self.exits.get(tab, 'idle' if self._idle(tab, pane) else pane.state),
                         'operator_required': not pane.dispatched})
        ready = not self.census.codes and all(row['state'] == 'idle' for row in tabs)
        return {'code': code, 'plan_id': None if preview else self.id, 'target': self.target,
                'scope': self.scope, 'tabs': tabs, 'ready': ready,
                'blocking': list(self.census.codes), 'confirmed': self.confirmed,
                'approved': sorted(self.approved), 'steps': list(STEPS),
                'seconds_left': max(0, int(self.deadline - self.clock()))}

    def _operator(self, pid):
        current = self.host.operator(pid, self.census.runtime)
        if current is None or self.approver is not None and current != self.approver:
            raise SwitchError('operator_required')
        return current

    def _require_live(self):
        if self.clock() >= self.deadline:
            raise SwitchError('plan_expired')

    def request(self, step, *, pid, tab=None, evidence=None, action=None):
        try:
            self._require_live()
            code = self._request(step, pid, tab, evidence, action)
        except SwitchError as error:
            code = str(error)
        return self.view(code)

    def _request(self, step, pid, tab, evidence, action):
        if step == 'status':
            self._refresh()
            return 'status'
        if step == 'confirm' and self.confirmed:
            self._operator(pid)
            return 'already_confirmed'
        operator = self._operator(pid)
        if step != 'revoke':
            self._refresh()
        if step == 'check-idle':
            original = self._tab(tab)
            pane = self.current.get(original.handle)
            if pane is None:
                raise SwitchError('tab_exited')
            if pane.state == 'observe' and evidence in ('idle', 'timer', 'stalled'):
                self.idle_checks[tab] = pane.observation
            return 'idle' if self._idle(tab, pane) else 'waiting_idle'
        if step == 'confirm':
            if not all(self._idle(key, self.current[pane.handle]) for key, pane in self.tabs.items()):
                raise SwitchError('waiting_idle')
            self.approver = operator
            self.confirmed = True
            self.approved.add('exit')
            self.deadline = self.clock() + IDLE_TIMEOUT
            self.host.record(self)
            return 'confirmed'
        if step in ('approve', 'revoke') and self.confirmed:
            if action not in (*ACCOUNT_ACTIONS, 'exit') or step == 'approve' and action == 'exit':
                raise SwitchError('action_unknown')
            if step == 'approve':
                if self.exits:
                    raise SwitchError('approval_window_closed')
                self.approved.add(action)
                code = 'approved'
            else:
                self.approved.discard(action)
                code = 'revoked'
            self.host.record(self)
            return code
        if step == 'exit':
            return self._exit(tab)
        if step == 'check-exit':
            pane = self._tab(tab)
            if tab not in self.exits or pane.handle in self.current or not self.host.exited(pane):
                return 'exit_unverified'
            self._record_exit(tab, 'exited')
            return 'exited'
        raise SwitchError('step_unavailable')

    def _tab(self, tab):
        if tab not in self.tabs:
            raise SwitchError('tab_unknown')
        return self.tabs[tab]

    def _nonce(self, step, tab):
        return str(uuid5(NAMESPACE_OID, f'opena2a:agy-switch:{self.id}:{step}:{tab}'))

    def _record_exit(self, tab, code):
        self.exits[tab] = code
        self.host.record(self)

    def _exit(self, tab):
        pane = self._tab(tab)
        if not self.approved >= {'exit', 'switch', 'rollback'}:
            raise SwitchError('approval_required')
        if tab in self.exits:
            return self.exits[tab]
        current = self.current.get(pane.handle)
        if current is None or not self._idle(tab, current):
            raise SwitchError('waiting_idle')
        if not current.dispatched:
            self._record_exit(tab, 'operator_exit')
            return 'operator_exit'
        self._record_exit(tab, 'exit_unknown')
        result = self.host.exit(current, self._nonce('exit', tab))
        self._record_exit(tab, result)
        return result
