"""Bind the verified rootorc to its current Orca Run in the private directory."""

from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import stat

from ..daemon.delivery import atomic_private_text
from ..daemon.service import private_lock
from ..directory import apply_bindings, filter_agents, read_directory
from ..platform_compat import is_posix, open_nofollow
from ..runner import CommandError
from .operation_plan import PlanError

_PROJECT_ID = re.compile(r'[a-z0-9][a-z0-9._-]{0,63}')
_RUN_TITLE_LIMIT = 160
_RUN_FIELDS = ('source', 'session_ref', 'run_id')


def _load_bindings(path):
    try:
        fd = open_nofollow(path, os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0))
    except FileNotFoundError:
        return dict(schema_version=1, projects=[], runs=[], tasks=[], assignments=[]), None
    except OSError:
        raise PlanError('bindings_invalid') from None
    try:
        with os.fdopen(fd, encoding='utf-8') as source:
            mode = os.fstat(source.fileno()).st_mode
            if not stat.S_ISREG(mode):
                raise ValueError
            data = json.load(source)
        apply_bindings(data, [])
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise PlanError('bindings_invalid') from None
    return data, stat.S_IMODE(mode)


def _merge(data, identity, worktree, project_id, project_name, run_key, run_title, objective):
    changed = False
    project = next((row for row in data['projects'] if row['project_id'] == project_id), None)
    if project is None:
        project = {'project_id': project_id, 'name': project_name or project_id}
        data['projects'].append(project)
        changed = True
    elif project_name is not None and project['name'] != project_name:
        raise PlanError('bindings_conflict')

    origin = f"orca:run:{run_key['run_id']}"
    existing_run = next((row for row in data['runs'] if all(row[key] == run_key[key] for key in _RUN_FIELDS)), None)
    if existing_run is None:
        lines = objective.strip().splitlines() if isinstance(objective, str) else []
        title = run_title or (lines[0][:_RUN_TITLE_LIMIT].rstrip() if lines else '') or project['name']
        data['runs'].append(dict(run_key, project_id=project_id, title=title, origin_ref=origin))
        changed = True
    elif existing_run['project_id'] != project_id:
        raise PlanError('bindings_conflict')

    agent = dict(zip(('authority_id', 'profile_id', 'agent_name'), identity))
    assignment = dict(agent=agent, project_id=project_id, run=run_key, task_id=None,
                      worktree_path=worktree, origin_ref=origin)
    if assignment not in data['assignments']:
        data['assignments'].append(assignment)
        changed = True
    return changed


def bind_membership(host, handle, *, project_id, project_name=None, run_title=None, dry_run=False):
    if not _PROJECT_ID.fullmatch(project_id) or any(
        value is not None and (not value.strip() or not value.isprintable())
        for value in (project_name, run_title)
    ):
        raise PlanError('invalid_arguments')
    config = host.config.directory
    if config is None:
        raise PlanError('registry_unverified', reason='directory_unconfigured')
    target = config.get('bindings_file')
    if target is None:
        raise PlanError('registry_unverified', reason='bindings_error')
    path = Path(target)
    if not path.is_absolute() or path.is_symlink():
        raise PlanError('bindings_invalid')

    lock = nullcontext() if dry_run else private_lock(path.with_name(f'.{path.name}.lock'))
    with lock:
        reader = host.reader()
        _, endpoint = host.endpoint(reader, handle)
        try:
            run = host.current_run(reader, handle)
        except CommandError:
            raise PlanError('run_unverified') from None
        run_id = run['id']
        run_key = dict(source='orca', session_ref=reader.runtime_id, run_id=run_id)
        data, mode = _load_bindings(path)
        directory = read_directory(config, runner=reader.run, private_binding=True)
        agent = host._registry_agent(reader, endpoint, directory, require_rootorc=True,
                                     require_bindings=mode is not None)
        if agent is None:
            raise PlanError('registry_unverified', reason='record_missing')
        identity = agent['key']
        changed = _merge(data, identity, endpoint.path, project_id, project_name,
                         run_key, run_title, run.get('objective'))
        view = dict(code='preview', project_id=project_id, run_id=run_id, agent=list(identity), changed=changed)
        if dry_run:
            return view
        if changed or (is_posix() and mode != 0o600):
            atomic_private_text(path, json.dumps(data, indent=2) + '\n')
        readback = read_directory(config, runner=reader.run, private_binding=True)
        verified = host._registry_agent(reader, endpoint, readback, require_rootorc=True)
        if verified is None or verified['key'] != identity:
            raise PlanError('registry_unverified', reason='record_missing')
        if not filter_agents([verified], run_key=tuple(run_key[key] for key in _RUN_FIELDS)):
            raise PlanError('registry_unverified', reason='run_membership_missing')
        return dict(view, code='bound', unresolved_assignments=readback['unresolved_assignments'])
