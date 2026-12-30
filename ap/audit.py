"""Tamper-evident audit log.

Every entry carries the SHA-256 hash of the entry before it. Editing, deleting or reordering any entry breaks
the chain, and verify() reports the first entry where the evidence stops matching. Nothing is ever deleted:
a reset archives the log rather than destroying it.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

GENESIS = "0" * 64


def _canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


class AuditLog:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _lines(self) -> list[str]:
        return self.path.read_text(encoding="utf-8").splitlines() if self.path.exists() else []

    def append(self, event: str, actor: str, item_id: str | None, payload: dict) -> dict:
        lines = self._lines()
        prev = json.loads(lines[-1])["hash"] if lines else GENESIS
        body = {
            "seq": len(lines) + 1,
            "ts": datetime.now().isoformat(timespec="seconds"),
            "event": event,
            "actor": actor,
            "item_id": item_id,
            "payload": json.loads(_canonical(payload)),
            "prev": prev,
        }
        body["hash"] = hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(_canonical(body) + "\n")
        return body

    def read(self) -> list[dict]:
        return [json.loads(line) for line in self._lines()]

    def verify(self) -> tuple[bool, int | None, str]:
        """Returns (intact, first_bad_seq, message). Recomputes every hash and checks every link."""
        prev = GENESIS
        count = 0
        for n, line in enumerate(self._lines(), 1):
            count = n
            entry = json.loads(line)
            claimed = entry.get("hash")
            body = {k: v for k, v in entry.items() if k != "hash"}
            if body.get("seq") != n:
                return False, n, "sequence number out of order"
            if body.get("prev") != prev:
                return False, n, "link to the previous entry is broken (an entry was removed or reordered)"
            if hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest() != claimed:
                return False, n, "entry content was altered after it was written"
            prev = claimed
        return True, None, f"{count} entries, chain intact"
