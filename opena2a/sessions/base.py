# Adapted from Agent Handoff (Apache-2.0) for OpenA2A.
"""Base abstract adapter definition for multi-agent session logs."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
from typing import Any, Dict, List, Optional, Union

from opena2a.sessions.models import UnifiedTurn

_MAX_SOURCE_BYTES = 128 * 1024 * 1024


class BaseSessionAdapter(ABC):
    """Abstract base class for all agent session adapters."""

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Normalized provider identifier, e.g. 'antigravity', 'claude-code', etc."""
        ...

    @abstractmethod
    def parse_trajectory(self, path_or_id: Union[str, Path]) -> List[UnifiedTurn]:
        """Parse raw session logs into a normalized, chronological list of UnifiedTurns.

        Args:
            path_or_id: File path, directory path, or session ID string.

        Returns:
            List[UnifiedTurn] sorted in deterministic chronological order.
        """
        ...

    def relocation(self, config, source, target, session_id, argv):
        """Return native relocation evidence, or None for a handoff-only provider."""
        return None

    @staticmethod
    def normalize_timestamp(raw_ts: Any) -> str:
        """Convert varying timestamp formats (epoch ms, epoch s, ISO string) to standard ISO 8601 UTC."""
        if raw_ts is None:
            return datetime.now(timezone.utc).isoformat()

        if isinstance(raw_ts, (int, float)):
            # Distinguish milliseconds vs seconds
            # 1e11 ms is ~1973, 1e11 s is far future
            val = float(raw_ts)
            if val > 1e11:  # epoch milliseconds
                dt = datetime.fromtimestamp(val / 1000.0, tz=timezone.utc)
            else:  # epoch seconds
                dt = datetime.fromtimestamp(val, tz=timezone.utc)
            return dt.isoformat()

        if isinstance(raw_ts, str):
            clean = raw_ts.strip()
            if not clean:
                return datetime.now(timezone.utc).isoformat()
            # If string is all digits
            if clean.isdigit():
                val = float(clean)
                if val > 1e11:
                    return datetime.fromtimestamp(val / 1000.0, tz=timezone.utc).isoformat()
                return datetime.fromtimestamp(val, tz=timezone.utc).isoformat()
            return clean

        return str(raw_ts)

    @staticmethod
    def open_regular_text(file_path: Union[str, Path], *, max_bytes: int = _MAX_SOURCE_BYTES) -> str:
        """Read a regular non-symlink UTF-8 text file up to max_bytes."""
        path = Path(file_path)
        try:
            if not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError("invalid_transcript")
            flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            with open(path, "rb", opener=lambda name, mode: os.open(name, mode | flags)) as source:
                meta = os.fstat(source.fileno())
                if not stat.S_ISREG(meta.st_mode):
                    raise ValueError("invalid_transcript")
                if meta.st_size > max_bytes:
                    raise ValueError("transcript_too_large")
                raw = source.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise ValueError("transcript_too_large")
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise ValueError("invalid_transcript") from exc
        return raw.decode("utf-8", errors="replace")

    @staticmethod
    def split_physical_lines(text: str) -> List[str]:
        """Split only on ASCII physical line endings, preserving U+0085/U+2028/U+2029 inside JSON strings."""
        return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    @staticmethod
    def load_jsonl(file_path: Union[str, Path], *, max_bytes: int = _MAX_SOURCE_BYTES) -> List[Dict[str, Any]]:
        """Safely load a regular non-symlink JSONL file, ignoring empty lines."""
        path = Path(file_path)
        if not path.exists() and not path.is_symlink():
            return []

        text = BaseSessionAdapter.open_regular_text(path, max_bytes=max_bytes)
        rows: List[Dict[str, Any]] = []
        has_input = False
        for line in BaseSessionAdapter.split_physical_lines(text):
            line = line.strip()
            if not line:
                continue
            has_input = True
            try:
                data = json.loads(line)
                if isinstance(data, dict):
                    rows.append(data)
            except (ValueError, RecursionError):
                continue
        if has_input and not rows:
            raise ValueError("corrupted_jsonl")
        return rows
