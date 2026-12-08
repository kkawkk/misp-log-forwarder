"""The job's position in one table, and the id gaps it is still waiting for."""

from __future__ import annotations

from dataclasses import dataclass, field

# Ids are allocated when a row is inserted but only become visible when its transaction commits, and MISP
# writes some log rows inside long transactions (galaxy and warninglist updates). A missing id below the
# position may therefore still appear. The job remembers such gaps (id -> first seen, epoch seconds) and
# picks the rows up when they appear, until GAP_TIMEOUT_MINUTES. Ids lost to rollbacks never appear.
MAX_GAPS = 10000


@dataclass
class State:
    last_id: int = 0
    gaps: dict[int, float] = field(default_factory=dict)
