"""Monotonic credential observation without retaining credential data."""

import time

from ..timeutil import format_utc

INTERVAL = 300
MAX_GAP = 420
DURATION = 3600


class CredentialWatch:
    def __init__(self, expected, *, clock=time.monotonic):
        self.expected = expected
        self.clock = clock
        self.started = clock()
        self.last = None
        self.last_at = None
        self.mtime = None
        self.mtime_changed = False
        self.state = 'observing'
        self.samples = 0

    def due(self):
        return self.state == 'observing' and (self.last is None or self.clock() - self.last >= INTERVAL)

    def sample(self, reader):
        if self.state != 'observing':
            return self.state
        mtime, match = reader(self.expected)
        now = self.clock()
        self.samples += 1
        self.last_at = format_utc()
        if match == 'mismatch':
            self.state = 'writeback'
        elif (match != 'match' or mtime is None or self.last is not None and now - self.last > MAX_GAP
              or self.last is None and now - self.started > MAX_GAP):
            self.state = 'observation_missing'
        else:
            if self.samples == 1:
                self.started = now
            self.mtime_changed |= self.mtime is not None and self.mtime != mtime
            self.mtime = mtime
            if now - self.started >= DURATION:
                self.state = 'observed'
        self.last = now
        return self.state

    def interrupt(self):
        if self.state == 'observing':
            self.state = 'observation_missing'

    def view(self):
        return {'state': self.state, 'sampled_at': self.last_at, 'sample_count': self.samples,
                'mtime_changed': self.mtime_changed,
                'seconds_observed': 0 if self.last is None else int(self.last - self.started)}
