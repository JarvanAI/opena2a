"""Expose only fixed, event-bound agy receipt states to the DSH harness."""

from datetime import timedelta
import json
import os
import stat

from ..daemon.events import valid_event_id
from ..timeutil import utc_now


def event_receipt(root, event):
    event_id = event.get('id')
    if event.get('playbook') != 'P-agy-global-switch' or not valid_event_id(event_id):
        return None
    missing = {'state': 'no_plan', 'observation': 'not_started'}
    path = root / 'agy-switch' / 'events' / (event_id + '.json')
    try:
        meta = path.lstat()
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077 or meta.st_size > 4096:
            return missing
        receipt = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(receipt, dict) or receipt.get('event_id') != event_id:
            return missing
        state, observation = receipt.get('state'), receipt.get('observation')
        if (state not in ('in_progress', 'restored', 'rolled_back', 'writeback')
                or observation not in ('not_started', 'observing', 'observed', 'observation_missing', 'writeback')):
            return missing
        updated = receipt['updated_at']
        if not isinstance(updated, str):
            return missing
        age = utc_now() - utc_now(updated)
        if observation == 'observing' and not timedelta(0) <= age <= timedelta(minutes=7):
            observation = 'observation_missing'
        return {'state': state, 'observation': observation}
    except (OSError, ValueError, KeyError, TypeError):
        return missing
