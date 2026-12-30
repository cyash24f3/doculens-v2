"""A shared, atomic request budget for the opt-in public sample provider.

One application process serves the free host. State survives process restarts on
the same filesystem; the provider's account quota still applies after disk resets.
"""

import math
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Wait:
    message: str
    seconds: int


class PublicAnswerQuota:
    def __init__(self, path: Path, interval: int, daily_limit: int):
        self.path, self.interval, self.daily_limit = path, interval, daily_limit

    def consume(self, now: float | None = None) -> Wait | None:
        now = time.time() if now is None else now
        day = int(now // 86400)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path, timeout=5) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS quota (id INTEGER PRIMARY KEY, day INTEGER, count INTEGER, last REAL)"
            )
            record = connection.execute("SELECT day, count, last FROM quota WHERE id=1").fetchone()
            count = record[1] if record and record[0] == day else 0
            if count >= self.daily_limit:
                return Wait(
                    "The daily AI budget renews at midnight UTC. You can still read the matching passages.",
                    max(1, math.ceil((day + 1) * 86400 - now)),
                )
            if self.interval and record and now - record[2] < self.interval:
                seconds = max(1, math.ceil(self.interval - (now - record[2])))
                return Wait(
                    f"AI is busy. Try again in {seconds} seconds or read the passages below.",
                    seconds,
                )
            connection.execute(
                "INSERT OR REPLACE INTO quota (id, day, count, last) VALUES (1, ?, ?, ?)",
                (day, count + 1, now),
            )
        return None
