from __future__ import annotations

import time
from collections import deque
from threading import Lock
from typing import Any


class RuntimeMetrics:
    """Zero-dependency in-memory telemetry for latency, throughput, and worker heartbeats."""

    def __init__(self, sample_size: int = 200) -> None:
        self._started_at = time.time()
        self._lock = Lock()
        self._match_ms: deque[float] = deque(maxlen=sample_size)
        self._affiliate_ms: deque[float] = deque(maxlen=sample_size)
        self._ingest_count = 0
        self._dedup_hits = 0
        self._heartbeats: dict[str, dict[str, Any]] = {}

    def record_match_ms(self, ms: float) -> None:
        with self._lock:
            self._match_ms.append(ms)

    def record_affiliate_ms(self, ms: float) -> None:
        with self._lock:
            self._affiliate_ms.append(ms)

    def record_ingest(self, *, is_duplicate: bool = False) -> None:
        with self._lock:
            self._ingest_count += 1
            if is_duplicate:
                self._dedup_hits += 1

    def record_heartbeat(self, worker_name: str, *, channels_monitored: int = 0, meta: dict[str, Any] | None = None) -> None:
        with self._lock:
            self._heartbeats[worker_name] = {
                "worker": worker_name,
                "last_seen_ts": time.time(),
                "channels_monitored": channels_monitored,
                "meta": meta or {},
            }

    def snapshot(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            avg_match = round(sum(self._match_ms) / len(self._match_ms), 2) if self._match_ms else 0.0
            avg_aff = round(sum(self._affiliate_ms) / len(self._affiliate_ms), 2) if self._affiliate_ms else 0.0
            workers = []
            for name, info in self._heartbeats.items():
                age = int(now - info["last_seen_ts"])
                workers.append(
                    {
                        "worker": name,
                        "online": age < 180,
                        "seconds_ago": age,
                        "channels_monitored": info["channels_monitored"],
                        "meta": info["meta"],
                    }
                )
            return {
                "uptime_seconds": int(now - self._started_at),
                "ingest_count_session": self._ingest_count,
                "dedup_hits_session": self._dedup_hits,
                "avg_match_ms": avg_match,
                "avg_affiliate_ms": avg_aff,
                "workers": workers,
            }


metrics = RuntimeMetrics()
