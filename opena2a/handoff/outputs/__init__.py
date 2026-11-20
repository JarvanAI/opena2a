# Adapted from Agent Handoff (Apache-2.0) for OpenA2A.
"""Output generators for ADR Playbooks and A2A Handoff Envelopes."""

from opena2a.handoff.outputs.handoff_envelope import HandoffEnvelopeGenerator
from opena2a.handoff.outputs.playbook_generator import PlaybookGenerator

__all__ = [
    "HandoffEnvelopeGenerator",
    "PlaybookGenerator",
]
