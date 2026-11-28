"""Plan and guard an operator-approved agy account transition."""

from dataclasses import dataclass, field, replace
from pathlib import Path
import time
from typing import NamedTuple
from uuid import NAMESPACE_OID, uuid4, uuid5

from ..daemon.orca import _identifier
from ..runner import CommandError
from ..timeutil import format_utc
from .agy_switch_watch import CredentialWatch


class SwitchError(ValueError):
    """A fixed, public diagnostic for a blocked transition."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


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
    dispatch: tuple[str, str, str] | None = None
    account: str | None = None
    agent_unprojected: bool = False

    @property
    def binding(self):
        return (self.handle, self.incarnation, self.shell, self.process, self.home,
                self.dispatched, self.argv, self.cwd, self.conversation, self.dispatch, self.account)

    @property
    def proxy_idle_candidate(self):
        return self.state == 'idle' or (self.state == 'observe' and self.agent_unprojected)


@dataclass(frozen=True)
class Census:
    runtime: str = field(repr=False)
    revision: str = field(repr=False)
    panes: tuple[Pane, ...] = field(repr=False)
    codes: tuple[str, ...] = ()
    unmanaged: int = 0


class ProxyCheck(NamedTuple):
    state: str
    reason: str


STEPS = ('status', 'check-idle', 'exit', 'check-exit',
         'prepare', 'import', 'switch', 'verify', 'verify-original', 'rollback',
         'restore', 'check-restore', 'continue', 'check-continue', 'exit-restored', 'routes',
         'observe', 'stop-observation', 'finish')
RESTORE_EVIDENCE = ('history-ready', 'history-unfinished', 'history-timer', 'draft-restored')
IDLE_TIMEOUT = 1800
RESTORE_IDLE_TIMEOUT = 30
PROXY_INPUT_BLOCKERS = ('menu_open', 'folded_paste', 'draft_unreadable', 'draft_input_unavailable')


def agyw_home(home: Path, profile: str) -> Path:
    return home / '.agyw' / 'homes' / profile


def conversation_arg(argv):
    values = []
    for i, arg in enumerate(argv[1:], 1):
        if arg == '--conversation':
            values.append(argv[i + 1] if i + 1 < len(argv) else '')
        elif arg.startswith('--conversation='):
            values.append(arg.partition('=')[2])
    return values[0] if len(values) == 1 and _identifier(values[0]) else None


def resumed_in(pane, conversation):
    """Resume the conversation agy reported at exit instead of the launch argument."""
    argv, value = [], False
    for arg in pane.argv:
        if not value and arg != '--conversation' and not arg.startswith('--conversation='):
            argv.append(arg)
        value = arg == '--conversation' and not value
    return replace(pane, argv=tuple(argv), conversation=conversation)


def restore_argv(pane):
    if not pane.argv or Path(pane.argv[0]).name != 'agy' or not Path(pane.cwd).is_absolute():
        raise SwitchError('restore_command_unverified')
    if any(value and not value.isprintable() for value in (pane.cwd, *pane.argv)):
        raise SwitchError('restore_command_unverified')
    if any(arg.startswith('-p') or arg.partition('=')[0] in ('--print', '--prompt', '--')
           for arg in pane.argv[1:]):
        raise SwitchError('restore_command_unverified')
    conversation = conversation_arg(pane.argv)
    if conversation is not None:
        return pane.argv
    if any(arg.startswith('--conversation') for arg in pane.argv[1:]) or not _identifier(pane.conversation):
        raise SwitchError('conversation_unknown')
    return (*pane.argv, '--conversation', pane.conversation)


class Plan:
    def __init__(self, host, target, scope, *, pause_until=None, event=None, pid=None, clock=time.monotonic,
                 operator_proxy=False):
        self.host = host
        self.id = uuid4().hex
        self.target = target
        self.scope = scope
        self.clock = clock
        self.deadline = clock() + IDLE_TIMEOUT
        self.operator_proxy = operator_proxy
        self.census = self._scan()
        self.unmanaged = self.census.unmanaged
        self.executor = host.terminal(pid, self.census.runtime) if pid is not None else None
        self.revision = self.census.revision
        self.pause_until = pause_until
        self.pauses = host.routing.preview(target, pause_until, self.revision) if scope == 'all-agy' else ()
        self.route_state = 'pending' if scope == 'all-agy' else None
        if self._scope_unknown(self.census):
            raise SwitchError('account_home_unknown')
        self.tabs = {f'tab-{i}': pane for i, pane in enumerate(self._selected(self.census), 1)}
        self.current = {pane.handle: pane for pane in self.tabs.values()}
        self.idle_checks = {}
        self.approval = None
        self.human_requester = None
        self.revocation = None
        self.exits = {}
        self.original = None
        self.needs_import = False
        self.account_steps = {}
        self.verified_account = None
        self.restores = {}
        self.restore_reasons = {}
        self.restored = {}
        self.history = {}
        self.reexits = {}
        self.continuations = {}
        self.progress_from = {}
        self.terminal_claim = None
        self.finished = False
        self.drafts = set()
        self.event = event
        self.watch = None
        self.watch_stage = None
        self.launches_held = False
        self.proxy_checks = {}
        self.menu_attempts = {}
        self.proxy_review = None
        self.recovery_only = False
        self.proxy_drafts = {}
        self.draft_attempts = set()
        self.draft_reviews = set()
        self.restore_idle_deadline = None
        if self.operator_proxy:
            self._check_proxy_batch(recheck=False)

    def _scan(self):
        if self.operator_proxy:
            return self.host.scan(scope=self.scope, target=self.target, operator_proxy=True)
        return self.host.scan(scope=self.scope, target=self.target)

    def _selected(self, census):
        return tuple(pane for pane in census.panes if pane.home == 'default'
                     or self.scope == 'all-agy' and pane.account != self.target)

    def _scope_unknown(self, census):
        return self.scope == 'all-agy' and any(pane.home == 'isolated' and pane.account is None
                                              for pane in census.panes)

    def _refresh(self):
        if self.census.unmanaged:
            raise SwitchError('sessions_unmanaged')
        if self.census.codes:
            raise SwitchError('inventory_blocked')
        observed = self._scan()
        if (observed.runtime, observed.revision) != (self.census.runtime, self.revision):
            raise SwitchError('inventory_changed')
        self.unmanaged = observed.unmanaged
        if self.unmanaged:
            raise SwitchError('sessions_unmanaged')
        if observed.codes or self._scope_unknown(observed):
            raise SwitchError('inventory_blocked')
        current = {pane.handle: pane for pane in self._selected(observed)}
        originals = {pane.handle: (tab, pane) for tab, pane in self.tabs.items()}
        if (current.keys() - originals.keys()
                or any(not self._current_matches(*originals[handle], pane) for handle, pane in current.items())
                or any(tab not in self.exits or tab in self.restored and tab not in self.reexits
                       for handle, (tab, _) in originals.items() if handle not in current)):
            raise SwitchError('inventory_changed')
        self.current = current

    def _current_matches(self, tab, original, current):
        if self.exits.get(tab) != 'exited':
            return original.binding == current.binding
        unrecorded = tab not in self.restores
        if (self.reexits.get(tab) == 'exited' or current.process == original.process
                or unrecorded and not (self.operator_proxy and self.confirmed and self.verified_account)):
            return False
        if tab in self.restored and (current.process, current.argv) != (
                self.restored[tab].process, self.restored[tab].argv):
            return False
        if ((current.incarnation, current.shell, current.home, current.cwd, current.account)
                != (original.incarnation, original.shell, original.home, original.cwd, original.account)):
            return False
        try:
            argv = restore_argv(original)
            if unrecorded:
                return current.argv == argv
            expected = conversation_arg(argv)
            return restore_argv(current) == current.argv and conversation_arg(current.argv) == expected
        except SwitchError:
            return False

    def _idle(self, tab, pane):
        return pane.state == 'idle' or (pane.state == 'observe'
                                       and self.idle_checks.get(tab) == pane.observation)

    @property
    def confirmed(self):
        return self.approval is not None

    @property
    def _proxy_active(self):
        return (self.operator_proxy and self.confirmed and self.approval['by'] == 'human'
                and self.revocation is None and not self.finished)

    @property
    def has_drafts(self):
        return bool(self.proxy_drafts)

    def _dismiss_menu(self, pane, dismiss):
        if (pane.home != 'default' or not self._proxy_active or self.recovery_only
                or self.clock() >= self.deadline or pane.handle in self.menu_attempts):
            return None
        # An uncertain send or changed draft blocks this pane for the plan.
        self.menu_attempts[pane.handle] = False
        probe = dismiss()
        self.menu_attempts[pane.handle] = probe.state == 'idle'
        return probe

    def _check_proxy_batch(self, *, recheck=True, allow_menu=False, close_menus=False):
        pending = tuple(self.current[pane.handle] for tab, pane in self.tabs.items()
                        if pane.home == 'default' and tab not in self.exits)
        attempts = set(self.menu_attempts)
        close_menus = close_menus and self._proxy_active and self.proxy_review is None
        self.proxy_checks = {}
        for pane in pending:
            if self.menu_attempts.get(pane.handle) is False:
                check = ProxyCheck('menu_open', 'menu_open')
            elif close_menus and False not in self.menu_attempts.values():
                check = self.host.proxy_idle(
                    pane, close_menu=lambda dismiss: self._dismiss_menu(pane, dismiss))
            else:
                check = self.host.proxy_idle(pane)
            self.proxy_checks[pane.handle] = check
        states = {check.state for check in self.proxy_checks.values()
                  if not (allow_menu and check.reason == 'menu_closable')}
        for blocker in PROXY_INPUT_BLOCKERS:
            if blocker in states:
                return blocker
        if states - {'idle'}:
            return 'waiting_idle'
        for pane in pending:
            try:
                restore_argv(pane)
            except SwitchError as error:
                self.proxy_checks[pane.handle] = ProxyCheck(str(error), str(error))
                return str(error)
        if recheck and pending:
            self._refresh()
            for pane in pending:
                latest = self.current[pane.handle]
                # A verified Esc redraw changes the pane's output timestamp.
                closed_menu = self.menu_attempts.get(pane.handle) is True and pane.handle not in attempts
                if not latest.proxy_idle_candidate or (not closed_menu and latest.observation != pane.observation):
                    reason = 'agent_state' if not latest.proxy_idle_candidate else 'observation_changed'
                    self.proxy_checks[pane.handle] = ProxyCheck('waiting_idle', reason)
                    return 'waiting_idle'
        return 'idle'

    def view(self, code='plan', *, preview=False):
        tabs = []
        closable_menus = set()
        for tab, original in self.tabs.items():
            pane = self.current.get(original.handle, original)
            state = self.reexits.get(tab) or self.restores.get(tab) or self.exits.get(tab)
            check = self.proxy_checks.get(pane.handle)
            row = {'tab': tab, 'home': pane.home, 'state': state or ('idle' if self._idle(tab, pane) else pane.state),
                   'operator_required': state == 'operator_restore' or pane.home == 'isolated' or (
                       not original.dispatched and (not self.operator_proxy or self.revocation is not None))}
            if self.operator_proxy and state is None:
                if check is not None:
                    row['state'] = check.state
                    if check.reason == 'menu_closable' and not self.confirmed:
                        closable_menus.add(pane.handle)
                    if preview or check.reason == 'menu_closable':
                        row['reason'] = check.reason
                elif preview and pane.home == 'isolated':
                    row['reason'] = 'operator_required'
            if pane.account is not None:
                row['account'] = pane.account
            if tab in self.restore_reasons:
                row['reason'] = self.restore_reasons[tab]
            tabs.append(row)
        blocking = list(self.census.codes)
        proxy = {}
        menus = [pane.handle for tab, pane in self.tabs.items()
                 if pane.handle not in closable_menus and (
                     'menu_open' in (self.reexits.get(tab), self.exits.get(tab))
                     or (pane.handle in self.proxy_checks and self.proxy_checks[pane.handle].state == 'menu_open'))]
        if menus:
            blocking.append('menu_open')
            proxy['menu_open_handles'] = menus
        if self.operator_proxy:
            if self.unmanaged:
                blocking.append('sessions_unmanaged')
            for blocker in PROXY_INPUT_BLOCKERS:
                if blocker == 'menu_open':
                    continue
                handles = [handle for handle, check in self.proxy_checks.items() if check.state == blocker]
                if handles:
                    blocking.append(blocker)
                    proxy[blocker + '_handles'] = handles
            if code == 'plan' and blocking:
                code = next((item for item in ('sessions_unmanaged', *PROXY_INPUT_BLOCKERS)
                             if item in blocking), code)
        if self.has_drafts:
            method = ('To refill an approved tab, use' if self._proxy_active and self.clock() < self.deadline
                      else 'After manual refill, verify with')
            proxy['draft_recovery'] = {
                'tabs': [{'tab': tab, 'handle': self.tabs[tab].handle} for tab in sorted(self.proxy_drafts)],
                'message': ('Drafts remain in executor memory. Keep the executor running. '
                            f'{method} --step check-restore --tab <ref> --evidence draft-restored.'),
            }
        if self.operator_proxy or self.has_drafts:
            reviews = set(self.draft_reviews)
            if self.revocation is not None or self.clock() >= self.deadline:
                reviews.update(self.proxy_drafts)
            if reviews:
                proxy['draft_restore_review_handles'] = [self.tabs[tab].handle for tab in sorted(reviews)]
        ready = not blocking and all(row['state'] == 'idle' or (
            not self.confirmed and row.get('reason') == 'menu_closable') for row in tabs)
        steps = [step for step in (*STEPS, 'release-hold')
                 if step != 'routes' or self.scope == 'all-agy']
        return {'code': code, 'plan_id': None if preview else self.id, 'target': self.target,
                'scope': self.scope, 'tabs': tabs, 'ready': ready,
                'blocking': blocking, 'confirmed': self.confirmed,
                'operator_proxy': self.operator_proxy,
                'operator_proxy_active': self._proxy_active and self.clock() < self.deadline,
                'operator_proxy_tabs': sum(pane.home == 'default' and not pane.dispatched
                                          for pane in self.tabs.values()) if self.operator_proxy else 0,
                'sessions_unmanaged_count': self.unmanaged, 'recovery_only': self.recovery_only,
                'proxy_review': self.proxy_review, **proxy,
                'approved_by': self.approval['by'] if self.confirmed else None,
                'revoked': self.revocation is not None, 'steps': steps,
                'operations': ['confirm', 'revoke'],
                'original': self.original, 'account_steps': dict(self.account_steps),
                'verified_account': self.verified_account,
                'continuations': dict(self.continuations), 'terminal_claim': self.terminal_claim,
                'finished': self.finished,
                'event_id': self.event['id'] if self.event else None,
                'observation': self.watch.view() if self.watch else {'state': 'not_started'},
                'launches_held': self.launches_held,
                'routing': self.route_state,
                'pause_until': self.pause_until.isoformat() if self.pause_until else None,
                'pauses': [{'account': account, 'from': before.isoformat() if before else None, 'until': until.isoformat()}
                           for account, before, until in self.pauses],
                'seconds_left': max(0, int(self.deadline - self.clock()))}

    def _operator(self, pid, *, approval=None):
        if approval == 'human' or approval is None and (self.executor or self.human_requester):
            terminal = self.host.terminal(pid, self.census.runtime)
            if terminal is not None and (approval == 'human' or terminal in (self.executor, self.human_requester)):
                return terminal
        if approval != 'human':
            registered = self.host.operator(pid, self.census.runtime)
            if registered is not None:
                return registered[1:]
        raise SwitchError('operator_required')

    def _confirm(self, pid, approved_by, asked_at, operator_proxy):
        source = 'human' if approved_by == 'human' else 'rootorc'
        if operator_proxy is not self.operator_proxy or operator_proxy and source != 'human':
            raise SwitchError('invalid_arguments')
        terminal = self._operator(pid, approval=source)
        if self.revocation is not None:
            raise SwitchError('approval_required')
        if self.confirmed:
            return 'already_confirmed'
        self._refresh()
        if self.operator_proxy:
            state = self._check_proxy_batch(allow_menu=True)
            if state not in ('idle', 'waiting_idle'):
                raise SwitchError(state)
        elif not all(self._idle(key, self.current[pane.handle]) for key, pane in self.tabs.items()):
            raise SwitchError('waiting_idle')
        now = format_utc()
        approval = {'by': source, 'terminal': terminal[0], 'approved_at': now}
        if source == 'human':
            if asked_at is not None:
                try:
                    if format_utc(asked_at) != asked_at or asked_at > now:
                        raise ValueError
                except (ValueError, OverflowError):
                    raise SwitchError('invalid_arguments') from None
            approval['asked_at'] = asked_at or now
        previous_deadline = self.deadline
        self.approval = approval
        self.deadline = self.clock() + IDLE_TIMEOUT
        try:
            self.host.record(self)
        except Exception:
            self.approval = None
            self.deadline = previous_deadline
            raise
        if source == 'human':
            self.human_requester = terminal
        if any(check.reason == 'menu_closable' for check in self.proxy_checks.values()):
            state = self._check_proxy_batch(close_menus=True)
            if state not in ('idle', 'waiting_idle'):
                return state
        return 'confirmed'

    def _require_approval(self, step):
        recovery_steps = ('verify-original', 'restore', 'check-restore', 'check-exit', 'finish')
        if self.proxy_review in ('exit_unknown', 'exit_review') and step == 'exit-restored':
            raise SwitchError(self.proxy_review)
        if self.recovery_only and step not in recovery_steps:
            raise SwitchError('recovery_only')
        if (self.proxy_review and step not in (*recovery_steps, 'exit-restored', 'rollback')
                and not (step == 'routes' and self.route_state in ('restored', 'rollback_verified'))):
            raise SwitchError(self.proxy_review)
        if self.confirmed and self.revocation is None:
            return
        if self.confirmed:
            # Revocation stops the forward path. The same approved plan can
            # still leave the target and verify or restore the original state.
            if step in ('rollback', 'verify-original', 'exit-restored', 'check-exit', 'check-continue'):
                return
            if step == 'check-restore' and self.has_drafts:
                return
            if step == 'routes' and self.route_state in ('restored', 'rollback_verified'):
                return
            if (step in ('restore', 'check-restore', 'finish')
                    and self.verified_account is not None and self.verified_account == self.original
                    and ('switch' not in self.account_steps or self.account_steps.get('rollback') == 'rolled_back')):
                return
        raise SwitchError('approval_required')

    def _require_live(self):
        if self.clock() >= self.deadline:
            raise SwitchError('plan_expired')

    def request(self, step, *, pid, tab=None, evidence=None, approved_by=None, asked_at=None,
                operator_proxy=False):
        try:
            if self.finished:
                if step not in ('status', 'observe', 'stop-observation', 'revoke'):
                    raise SwitchError('plan_finished')
            elif not (self.has_drafts and step in ('status', 'observe', 'revoke', 'check-exit', 'check-restore')):
                self._require_live()
            if step != 'confirm' and operator_proxy is not False:
                raise SwitchError('invalid_arguments')
            code = self._request(step, pid, tab, evidence, approved_by, asked_at, operator_proxy)
        except SwitchError as error:
            code = str(error)
        return self.view(code)

    def _request(self, step, pid, tab, evidence, approved_by, asked_at, operator_proxy):
        if step == 'status':
            if not self.finished:
                self._refresh()
                if self.operator_proxy and not self.recovery_only:
                    self._check_proxy_batch()
            return 'status'
        if step == 'confirm':
            return self._confirm(pid, approved_by, asked_at, operator_proxy)
        operator = self._operator(pid)
        if step == 'observe':
            return self.poll_observation(force=True)
        if step == 'stop-observation':
            self.interrupt_observation()
            return self.watch.state if self.watch else 'not_started'
        if step == 'revoke':
            if self.revocation is None:
                self.revocation = {'terminal': operator[0], 'revoked_at': format_utc()}
                self.host.record(self)
            return 'revoked'
        # The control socket runs each request to completion before accepting
        # the next one. Every forward step uses this gate before side effects.
        if step != 'check-idle':
            self._require_approval(step)
        self._refresh()
        if step == 'check-idle':
            original = self._tab(tab)
            pane = self.current.get(original.handle)
            if pane is None:
                raise SwitchError('tab_exited')
            if self.operator_proxy and original.home == 'default':
                result = self._check_proxy_batch(close_menus=True)
                if result == 'idle' and pane.handle not in self.proxy_checks:
                    return 'waiting_idle'
                return result
            if pane.state == 'observe' and evidence in ('idle', 'timer', 'stalled'):
                self.idle_checks[tab] = pane.observation
            return 'idle' if self._idle(tab, pane) else 'waiting_idle'
        if step == 'exit':
            return self._exit(tab)
        if step == 'check-exit':
            return self._check_exit(tab)
        if step in ('prepare', 'import', 'switch', 'verify', 'verify-original', 'rollback'):
            return self._account_step(step, evidence)
        if step in ('restore', 'check-restore'):
            return self._restore(step, tab, evidence)
        if step in ('continue', 'check-continue'):
            return self._continue(step, tab, operator[0], evidence)
        if step == 'exit-restored':
            return self._exit_restored(tab)
        if step == 'routes':
            return self._routes()
        if step == 'finish':
            return self._finish()
        raise SwitchError('step_unavailable')

    def _tab(self, tab):
        if tab not in self.tabs:
            raise SwitchError('tab_unknown')
        return self.tabs[tab]

    def _nonce(self, step, tab):
        return str(uuid5(NAMESPACE_OID, f'opena2a:agy-switch:{self.id}:{step}:{tab}'))

    def _record_exit(self, tab, code):
        self.exits[tab] = code
        if code in ('draft', 'folded_paste'):
            self.drafts.add(tab)
        self.host.record(self)

    def _check_exit(self, tab):
        original = self._tab(tab)
        pane = self.restored.get(tab, original) if tab in self.reexits else original
        receipt = self.reexits.get(tab, self.exits.get(tab))
        if receipt in ('exit_review', 'exit_unknown'):
            return receipt
        if (receipt not in ('exit_sent', 'operator_exit', 'notify_only', 'exited')
                or pane.handle in self.current or not self.host.exited(pane)):
            return 'exit_unverified'
        if tab in self.reexits:
            self.reexits[tab] = 'exited'
            self.host.record(self)
        else:
            self._record_exit(tab, 'exited')
        return 'exited'

    def _exit(self, tab):
        pane = self._tab(tab)
        if tab in self.exits:
            return self.exits[tab]
        if self._proxy_active:
            if pane.home == 'isolated':
                self._record_exit(tab, 'notify_only')
                return 'notify_only'
            if any(state == 'exit_sent' and self.tabs[key].home == 'default'
                   for key, state in self.exits.items()):
                return 'exit_unverified'
            state = self._check_proxy_batch(close_menus=True)
            if state != 'idle':
                return state
            if self.original is None:
                self._prepare()
                self._refresh()
                state = self._check_proxy_batch(close_menus=True)
                if state != 'idle':
                    return state
            self._require_live()
            return self._signal_exit(tab, self.current[pane.handle])
        current = self.current.get(pane.handle)
        if current is None or not self._idle(tab, current):
            raise SwitchError('waiting_idle')
        self._prepare()
        self._refresh()
        current = self.current.get(pane.handle)
        if current is None or not self._idle(tab, current):
            raise SwitchError('waiting_idle')
        if not current.dispatched or current.home == 'isolated':
            self._record_exit(tab, 'operator_exit')
            return 'operator_exit'
        return self._signal_exit(tab, current)

    def _signal_exit(self, tab, current, *, reexit=False):
        receipts = self.reexits if reexit else self.exits
        previous_review = self.proxy_review
        receipts[tab] = self.proxy_review = 'exit_unknown'
        self.host.record(self)

        def remember(draft):
            if tab in self.proxy_drafts and self.proxy_drafts[tab] != draft:
                raise SwitchError('draft_restore_review')
            self.proxy_drafts[tab] = draft
            self.drafts.add(tab)

        try:
            if self.menu_attempts.get(current.handle) is False:
                result = 'menu_open'
            else:
                close_menu = None
                if self._proxy_active and current.home == 'default':
                    close_menu = lambda dismiss: self._dismiss_menu(current, dismiss)
                result = self.host.exit(current, remember=remember, attested=self._idle(tab, current),
                                        close_menu=close_menu)
        except (CommandError, OSError):
            result = 'exit_unknown'
        except SwitchError as error:
            result = str(error) if str(error) in ('waiting_idle', 'draft_restore_review',
                                                 'restore_command_unverified', 'conversation_unknown') else 'exit_unknown'
        if result in ('waiting_idle', 'waiting_confirmation', 'exit_unverified', 'draft_restore_review',
                      *PROXY_INPUT_BLOCKERS):
            state = 'waiting_idle' if result == 'waiting_confirmation' else result
            self.proxy_checks[current.handle] = ProxyCheck(state, result)
            del receipts[tab]
            if result == 'draft_restore_review':
                self.draft_reviews.add(tab)
        else:
            receipts[tab] = result
            actual = self.host.exit_conversation(current) if result == 'exit_sent' and not reexit else None
            if actual is not None and actual != conversation_arg(restore_argv(self.tabs[tab])):
                self.tabs[tab] = resumed_in(self.tabs[tab], actual)
        self.proxy_review = result if result in ('exit_unknown', 'exit_review') else previous_review
        self.host.record(self)
        return 'waiting_idle' if result == 'waiting_confirmation' else result

    def _prepare(self):
        if self.original is None:
            original, needs_import = self.host.accounts.prepare_accounts(self.target, self._default_tabs())
            if self.event and self.event.get('account') not in (None, original):
                raise SwitchError('event_account_changed')
            if original == self.target and self.scope == 'default-home':
                raise SwitchError('already_active')
            self.original, self.needs_import = original, needs_import
            self._record_account('prepare', 'import_required' if needs_import else 'prepared')
        return self.account_steps['prepare']

    def _default_tabs(self):
        return tuple(pane for pane in self.tabs.values() if pane.home == 'default')

    def _record_account(self, step, state):
        self.account_steps[step] = state
        self.host.record(self)
        return state

    def _all_exited(self):
        if (self.current or any(self.exits.get(key) != 'exited' or not self.host.exited(pane)
                                for key, pane in self.tabs.items())
                or any(self.reexits.get(key) != 'exited' or not self.host.exited(pane)
                       for key, pane in self.restored.items())):
            raise SwitchError('sessions_remaining')

    def _verify_account(self, account, evidence, *, require_available):
        self.verified_account = None
        try:
            result = self.host.accounts.verify_account(account, self._default_tabs(),
                                                       evidence == 'quota-matches',
                                                       require_available=require_available)
        except SwitchError as error:
            result = str(error)
        except (CommandError, ValueError):
            result = 'verification_unavailable'
        if (result == 'verified' and self.watch and self.watch.expected == account
                and self.watch.state == 'writeback'):
            return 'writeback'
        return result

    def _account_step(self, step, evidence):
        if step == 'prepare':
            return self._prepare()
        if step == 'verify-original':
            if (self.original is None or 'switch' in self.account_steps
                    or self.route_state not in (None, 'pending')):
                raise SwitchError('step_unavailable')
            result = self._verify_account(self.original, evidence, require_available=False)
            if result == 'verified':
                self.verified_account = self.original
            return self._record_account(step, result)
        if step == 'switch' and 'rollback' in self.account_steps:
            raise SwitchError('new_plan_required')
        self._all_exited()
        if step in ('import', 'switch'):
            return self._write_account(step)
        if 'switch' not in self.account_steps and (step != 'rollback' or self.route_state not in ('applied', 'restored')):
            raise SwitchError('step_unavailable')
        if step == 'verify':
            if 'rollback' in self.account_steps:
                raise SwitchError('new_plan_required')
            result = self._verify_account(self.target, evidence, require_available=True)
            if result == 'verified':
                self._start_observation(self.target, 'switch')
                if self.watch.state == 'writeback':
                    result = 'writeback'
                else:
                    self.verified_account = self.target
            return self._record_account(step, result)
        restore_routes = self.scope == 'all-agy' and self.route_state not in ('pending', 'restored', 'rollback_verified')
        before, _ = self.host.accounts.active_credential()
        if before not in (self.target, self.original):
            raise SwitchError('identity_unverified')
        if 'rollback' not in self.account_steps:
            self.verified_account = None
            self.interrupt_observation()
            self.watch = None
            self.watch_stage = None
            self._record_account('rollback', 'rollback_unknown')
            if before == self.target and self.target != self.original:
                try:
                    self._refresh()
                    self._all_exited()
                    self.host.accounts.switch_account(self.original)
                except CommandError:
                    return 'rollback_unknown'
            active, expired = self.host.accounts.active_credential()
            if active == self.original and not expired:
                self._start_observation(self.original, 'rollback')
        result = self._verify_account(self.original, evidence, require_available=False)
        if result == 'verified':
            self._start_observation(self.original, 'rollback')
            if self.watch.state == 'writeback':
                return self._record_account('rollback', 'writeback')
            if restore_routes:
                self.revision = self.host.routing.apply(self.pauses, self.revision, rollback=True)
                self.route_state = 'restored'
            self.verified_account = self.original
            self.restores.clear()
            self.restore_reasons.clear()
            self.restored.clear()
            self.history.clear()
            self.reexits.clear()
            self.proxy_review = None
        return self._record_account('rollback', 'rolled_back' if result == 'verified' else result)

    def _write_account(self, step):
        if self.original is None:
            self._prepare()
        if step in self.account_steps:
            return self.account_steps[step]
        if step == 'import' and (not self.needs_import or 'switch' in self.account_steps):
            raise SwitchError('step_unavailable')
        if step == 'switch' and self.needs_import and self.account_steps.get('import') != 'imported':
            raise SwitchError('import_required')
        if step == 'switch' and self.scope == 'all-agy' and self.route_state != 'applied':
            raise SwitchError('routes_required')
        if self.host.accounts.active_account() != self.original:
            raise SwitchError('identity_unverified')
        if step == 'switch' and self.target == self.original:
            return self._record_account(step, 'switched')
        self.verified_account = None
        self._record_account(step, step + '_unknown')
        try:
            self._refresh()
            self._all_exited()
            if step == 'import':
                result = self.host.accounts.import_target(self.target, self.original, self._default_tabs())
            else:
                self.host.accounts.switch_account(self.target)
                active, expired = self.host.accounts.active_credential()
                if active != self.target:
                    result = 'switch_unknown'
                else:
                    result = 'switched_token_stale' if expired else 'switched'
        except CommandError:
            return step + '_unknown'
        if result == 'switched':
            self._start_observation(self.target, 'switch')
            if self.watch.state == 'writeback':
                result = 'writeback'
        return self._record_account(step, result)

    def _restore(self, step, tab, evidence):
        pane = self._tab(tab)
        if pane.home == 'isolated':
            return 'notify_only'
        current = self.current.get(pane.handle)
        if (step == 'check-restore' and tab in self.proxy_drafts and current is not None
                and current.process == pane.process and self.original is not None
                and self.host.accounts.active_account() == self.original):
            return self._check_draft(tab, current, send=self._proxy_active and self.clock() < self.deadline)
        if (self.verified_account is None or self.host.accounts.active_account() != self.verified_account
                or self.exits.get(tab) != 'exited' or self.reexits):
            return 'restore_unverified'
        if current is not None and tab not in self.restores:
            self.restores[tab] = 'operator_restore'
            self.host.record(self)
        proxy = self._proxy_active and not self.proxy_review
        dispatch_draft = (not self.operator_proxy and self.confirmed and self.revocation is None
                          and not self.proxy_review and pane.dispatched and (current is None or current.dispatched)
                          and self.restores.get(tab) == 'restore_sent' and tab in self.proxy_drafts)
        if step == 'check-restore':
            if self.operator_proxy and self.restores.get(tab) == 'restored':
                return 'restored'
            if (self._proxy_active or dispatch_draft) and tab in self.restores:
                check = self.host.proxy_idle(current) if current is not None else ProxyCheck(
                    'waiting_idle', 'process_pending')
                verifying_draft = (tab in self.proxy_drafts and current is not None
                                   and (tab, current.process) in self.draft_attempts)
                if check.state != 'idle' and not verifying_draft:
                    now = self.clock()
                    starting = self.restore_idle_deadline is not None and now < self.restore_idle_deadline
                    child_running = check.reason == 'child_process' and now < self.deadline
                    if check.state == 'waiting_idle' and (starting or child_running):
                        return 'restore_pending'
                    if tab in self.proxy_drafts:
                        return self._draft_review(tab)
                    self.proxy_review = self.proxy_review or 'restore_review'
                    self.host.record(self)
                    return 'restore_review'
            if tab in self.proxy_drafts and current is not None and tab in self.restores:
                result = self._check_draft(
                    tab, current, send=(self._proxy_active or dispatch_draft) and self.clock() < self.deadline)
                if result != 'draft_restored':
                    return result
                evidence = 'draft-restored'
            if (tab not in self.restores or current is None or current.state not in ('idle', 'observe')
                    or evidence not in RESTORE_EVIDENCE or tab in self.drafts and evidence != 'draft-restored'):
                return 'restore_review'
            if current.argv != restore_argv(pane):
                try:
                    if not self.host.accounts.models_available((current,)):
                        return 'models_unavailable'
                except CommandError:
                    return 'verification_unavailable'
                if self.host.accounts.active_account() != self.verified_account:
                    return 'restore_unverified'
            self.restores[tab] = 'restored'
            self.restored[tab] = current
            self.history[tab] = evidence
            if all(self.restores.get(key) == 'restored' for key, old in self.tabs.items()
                   if old.home == 'default' and self.exits.get(key) == 'exited'):
                if self.poll_observation(force=True) == 'writeback':
                    return 'writeback'
            self.host.record(self)
            return 'restored'
        if tab in self.restores:
            return self.restores[tab]
        if proxy and 'restore_sent' in self.restores.values():
            return 'restore_pending'
        if pane.handle in self.current or not self.host.exited(pane):
            return 'restore_unverified'
        argv = restore_argv(pane)
        result = 'operator_restore'
        if proxy or pane.dispatched and not self.proxy_review:
            self.restores[tab] = 'restore_unknown'
            if proxy:
                self.proxy_review = 'restore_unknown'
            self.host.record(self)
            try:
                result = self.host.restore(pane, argv, self._nonce('restore:' + self.verified_account, tab))
            except SwitchError as error:
                if str(error) == 'shell_input_leak':
                    self.restore_reasons[tab] = 'shell_input_leak'
                    result = 'restore_review'
                else:
                    result = 'restore_unknown'
            except (CommandError, OSError):
                result = 'restore_unknown'
            if proxy:
                self.proxy_review = None if result == 'restore_sent' else result
            if result == 'restore_sent':
                self.restore_idle_deadline = min(self.deadline, self.clock() + RESTORE_IDLE_TIMEOUT)
        self.restores[tab] = result
        self.host.record(self)
        return result

    def _draft_review(self, tab):
        self.draft_reviews.add(tab)
        self.proxy_review = self.proxy_review or 'draft_restore_review'
        self.host.record(self)
        return 'draft_restore_review'

    def _check_draft(self, tab, current, *, send):
        attempt = tab, current.process
        send = send and attempt not in self.draft_attempts
        if send:
            self.draft_attempts.add(attempt)
        if self.host.restore_draft(current, self.proxy_drafts[tab], send=send) != 'draft_restored':
            return self._draft_review(tab)
        del self.proxy_drafts[tab]
        self.draft_reviews.discard(tab)
        self.draft_attempts = {item for item in self.draft_attempts if item[0] != tab}
        if self.proxy_review == 'draft_restore_review' and not self.draft_reviews:
            self.proxy_review = None
        self.host.record(self)
        return 'draft_restored'

    def _routes(self):
        if self.route_state is None:
            return 'step_unavailable'
        self._prepare()
        if self.route_state == 'pending':
            self._all_exited()
            if self.host.routing.preview(self.target, self.pause_until, self.revision) != self.pauses:
                raise SwitchError('inventory_changed')
            self.revision = self.host.routing.apply(self.pauses, self.revision)
            self.route_state = 'applied'
            self.host.record(self)
            return 'routes_applied'
        if self.verified_account is None or self.host.accounts.active_account() != self.verified_account:
            return 'routes_unverified'
        target_only = self.route_state not in ('restored', 'rollback_verified')
        result = self.host.routing.verify_routes(self.verified_account, self.revision, target_only=target_only)
        if result == 'routes_verified':
            self.route_state = 'verified' if target_only else 'rollback_verified'
        self.host.record(self)
        return result

    def _exit_restored(self, tab):
        original = self._tab(tab)
        if tab in self.reexits:
            return self.reexits[tab]
        current = self.current.get(original.handle)
        if ('switch' not in self.account_steps or 'rollback' in self.account_steps
                or current is None or tab not in self.restores
                or not (self._proxy_active or self._idle(tab, current))):
            return 'exit_unverified'
        self.restored[tab] = current
        if self._proxy_active and original.home == 'default':
            if any(result in ('exit_sent', 'exit_unknown') for result in self.reexits.values()):
                return 'exit_unverified'
            return self._signal_exit(tab, current, reexit=True)
        dispatched = original.dispatched and current.dispatched
        if dispatched:
            return self._signal_exit(tab, current, reexit=True)
        self.reexits[tab] = 'operator_exit'
        self.host.record(self)
        return self.reexits[tab]

    def _continue(self, step, tab, sender, evidence):
        original = self._tab(tab)
        if self.operator_proxy and not original.dispatched:
            return 'notify_only'
        current = self.current.get(original.handle)
        if (self.verified_account != self.target or self.host.accounts.active_account() != self.target
                or current is None or tab not in self.restored or self.reexits):
            return 'continue_unverified'
        if (not original.dispatched or not current.dispatched
                or self.history.get(tab) not in ('history-unfinished', 'history-timer')):
            return 'notify_only'
        before = self.continuations.get(tab)
        if step == 'check-continue':
            if (before not in ('mail_accepted', 'mail_unknown', 'terminal_sent', 'terminal_unknown', 'terminal_operator')
                    or evidence != 'progress-observed' or self.progress_from.get(tab) == current.observation):
                return 'progress_unverified'
            return self._record_continue(tab, 'resumed')
        if before == 'mail_input_review' and evidence != 'composer-empty':
            return before
        if before not in (None, 'mail_failed', 'mail_input_review', 'mail_coordinator_required'):
            return before
        text = '请重新设定退出前的后台定时器，然后继续' if self.history[tab] == 'history-timer' else '继续'
        self.progress_from[tab] = current.observation
        if before != 'mail_failed':
            self._record_continue(tab, 'mail_unknown')
            return self._record_continue(tab, self.host.continue_mail(
                original, current, sender, text, self._nonce('mail', tab),
                attested=evidence == 'composer-empty'))
        if self.terminal_claim is not None:
            return 'terminal_claimed'
        state = self.host.continuation_input(original, current)
        if state != 'empty' and not (state == 'input_unknown' and evidence == 'composer-empty'):
            return 'terminal_review'
        if self.event and not self.host.claim_terminal_continuation(self.event['id']):
            return 'terminal_claimed'
        self.terminal_claim = tab
        result = 'terminal_unknown' if state == 'empty' else 'terminal_operator'
        self._record_continue(tab, result)
        if state == 'empty':
            result = self.host.continue_terminal(original, current, text, self._nonce('terminal', tab))
            self._record_continue(tab, result)
        return result

    def _record_continue(self, tab, result):
        self.continuations[tab] = result
        self.host.record(self)
        return result

    def _finish(self):
        routing_ready = (self.route_state in (None, 'verified', 'rollback_verified')
                         or self.route_state == 'pending' and 'switch' not in self.account_steps)
        if (self.verified_account is None or self.host.accounts.active_account() != self.verified_account
                or not routing_ready or self.reexits or self.has_drafts
                or any(self.restores.get(key) != 'restored'
                       and (self.exits[key] == 'exited' or self.tabs[key].handle not in self.current)
                       for key in self.exits if self.tabs[key].home == 'default')):
            return 'recovery_incomplete'
        if self.poll_observation(force=True) == 'writeback':
            return 'writeback'
        self.finished = True
        self.host.record(self)
        return 'finished'

    def poll_recovery(self):
        if not self._proxy_active:
            return
        exits = [key for key in self.exits if self.tabs[key].home == 'default']
        if not self.recovery_only:
            if (self.clock() < self.deadline or not exits or 'switch' in self.account_steps
                    or self.route_state not in (None, 'pending')):
                return
            self.recovery_only = True
            self.deadline = self.clock() + IDLE_TIMEOUT
            self.host.record(self)
        if self.proxy_review or self.clock() >= self.deadline:
            return
        try:
            self._refresh()
            for key in exits:
                if self.exits[key] != 'exited' and self._check_exit(key) != 'exited':
                    return
            if 'verify-original' not in self.account_steps:
                self._account_step('verify-original', None)
            if self.verified_account != self.original:
                return
            for key in exits:
                if key not in self.restores:
                    self._restore('restore', key, None)
                    return
                if self.restores[key] != 'restored':
                    if self.restores[key] == 'restore_sent':
                        self._restore('check-restore', key, 'history-ready')
                    return
            self._finish()
        except (CommandError, OSError, ValueError, KeyError, TypeError, AttributeError):
            self.proxy_review = 'recovery_incomplete'
            self.host.record(self)

    def _start_observation(self, account, stage):
        if self.watch_stage != stage:
            self.watch_stage = stage
            self.watch = CredentialWatch(account, clock=self.clock)
            self.poll_observation(force=True)

    def poll_observation(self, *, force=False):
        if self.watch is None:
            return 'not_started'
        if self.watch.state == 'observing' and (force or self.watch.due()):
            if self.watch.sample(self.host.accounts.credential_sample) == 'writeback':
                self.verified_account = None
            self.host.record(self)
        if self.watch.state == 'writeback' and not self.launches_held and self.confirmed:
            self.host.hold_launches(self)
            self.launches_held = True
            self.host.record(self)
        return self.watch.state

    def interrupt_observation(self):
        if self.watch and self.watch.state == 'observing':
            self.watch.interrupt()
            self.host.record(self)
