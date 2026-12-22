"""A deterministic, entirely synthetic microservice world used by the demo.

Every service, person, host, ID and credential in this module is fictional.
The data is generated at runtime so the repository contains no real records.
"""

from __future__ import annotations

import random
import shutil
import sqlite3
import tempfile
import uuid
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .models import to_iso, utc_now


@dataclass(slots=True)
class LogRecord:
    timestamp: datetime
    service: str
    level: str
    message: str
    trace_id: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "timestamp": to_iso(self.timestamp),
            "service": self.service,
            "level": self.level,
            "message": self.message,
            "trace_id": self.trace_id,
        }


@dataclass(slots=True)
class ReleaseRecord:
    service: str
    version: str
    deployed_at: datetime
    title: str
    changes: list[str]
    owner: str = "release-bot"

    def to_dict(self) -> dict[str, Any]:
        return {
            "service": self.service,
            "version": self.version,
            "deployed_at": to_iso(self.deployed_at),
            "title": self.title,
            "changes": list(self.changes),
            "owner": self.owner,
        }


@dataclass(slots=True)
class Metric:
    key: str
    label: str
    value: float
    baseline: float
    unit: str
    higher_is_better: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "value": self.value,
            "baseline": self.baseline,
            "unit": self.unit,
            "higher_is_better": self.higher_is_better,
        }


@dataclass(slots=True)
class ServiceHealth:
    service: str
    status: str
    summary: str
    metrics: list[Metric] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "service": self.service,
            "status": self.status,
            "summary": self.summary,
            "metrics": [item.to_dict() for item in self.metrics],
            "observed_at": "",
        }


class SyntheticWorld:
    """Owns synthetic logs, releases, health snapshots and a read-only SQLite DB."""

    SERVICES = ("checkout-api", "notification-worker", "order-api", "payment-worker")

    def __init__(self, now: datetime | None = None, *, db_dir: str | Path | None = None) -> None:
        base = now or utc_now()
        if base.tzinfo is None:
            base = base.replace(tzinfo=timezone.utc)
        self.now = base.astimezone(timezone.utc).replace(microsecond=0)
        self.logs: list[LogRecord] = []
        self.releases: list[ReleaseRecord] = []
        self.health: dict[str, ServiceHealth] = {}
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self._owned_dir: Path | None = None
        self.db_path: Path | None = None
        self._build_logs()
        self._build_releases()
        self._build_health()
        self._build_database(db_dir)

    # ------------------------------------------------------------------ time
    def at(self, minutes_ago: float) -> datetime:
        return self.now - timedelta(minutes=minutes_ago)

    def add_log(self, minutes_ago: float, service: str, level: str, message: str, ref: str = "") -> None:
        digest = zlib.crc32(f"{service}|{message}|{minutes_ago}".encode("utf-8"))
        trace = f"tr-{service[:3]}-{digest % 10_000_000:07d}" if not ref else ref
        self.logs.append(LogRecord(self.at(minutes_ago), service, level.upper(), message, trace))

    # ------------------------------------------------------------------ logs
    def _build_logs(self) -> None:
        rng = random.Random(20261222)
        # Healthy baseline for payment-worker.
        for i in range(12):
            self.add_log(
                29.5 - i * 0.45,
                "payment-worker",
                "INFO",
                f"Payment callback acknowledged order_id=ORD-{10001 + i} latency_ms={rng.randint(180, 360)}",
            )
        # Incident: callback gateway latency rises after v2.8.1.
        for i in range(31):
            self.add_log(
                23.5 - i * 0.73,
                "payment-worker",
                "ERROR",
                f"Payment callback timed out error_code=GATEWAY_TIMEOUT order_id=ORD-{20001 + i} "
                f"attempt=1 timeout_ms=900 latency_ms={rng.randint(898, 940)}",
            )
        for i in range(14):
            self.add_log(
                22.8 - i * 1.55,
                "payment-worker",
                "WARN",
                f"Callback retry exhausted error_code=GATEWAY_TIMEOUT order_id=ORD-{20101 + i} attempts=1",
            )
        for i in range(8):
            self.add_log(
                21.0 - i * 2.6,
                "payment-worker",
                "WARN",
                f"Gateway latency elevated gateway=partner-pay p95_ms={rng.randint(1250, 1600)} "
                "upstream_region=demo-west",
            )
        for i in range(10):
            self.add_log(
                20.5 - i * 2.0,
                "payment-worker",
                "INFO",
                f"Payment callback acknowledged order_id=ORD-{20201 + i} latency_ms={rng.randint(210, 410)}",
            )
        # A deliberately fake, non-working secret-like line to exercise redaction.
        # The host uses the reserved .demo name and the values are obviously synthetic.
        self.add_log(
            1.2,
            "payment-worker",
            "DEBUG",
            "Upstream debug dump endpoint=https://svc-demo:demo-pass-9f3k@gateway.demo.invalid/v1 "
            "password=DemoOnly!2026 Authorization: Bearer "
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJkZW1vIn0.abcdef123456",
        )

        # Incident B: duplicate push notifications after notification-worker v1.9.2.
        for i in range(24):
            self.add_log(
                29.6 - i * 0.36,
                "notification-worker",
                "INFO",
                f"Push delivered channel=push event_id=EVT-{10001 + i} provider=DemoPush latency_ms={rng.randint(120, 260)}",
            )
        for i in range(44):
            self.add_log(
                20.2 - i * 0.43,
                "notification-worker",
                "INFO",
                f"Push delivered channel=push event_id=EVT-{20001 + i} provider=DemoPush latency_ms={rng.randint(140, 300)}",
            )
        for i in range(14):
            self.add_log(
                19.4 - i * 1.25,
                "notification-worker",
                "WARN",
                f"Duplicate notification emitted event_id=EVT-{20001 + i} channel=push idempotency_ttl_ms=5000",
            )
        for i in range(6):
            self.add_log(
                18.8 - i * 2.1,
                "notification-worker",
                "ERROR",
                f"Provider rate limited error_code=RATE_LIMITED event_id=EVT-{20031 + i} "
                f"retry_after_ms={rng.randint(900, 1500)}",
            )
        for i in range(8):
            self.add_log(
                17.0 - i * 1.8,
                "notification-worker",
                "WARN",
                f"Retry queue depth high concurrency=6 queue_depth={rng.randint(24, 52)}",
            )

        # Healthy and downstream services: sparse, useful signal only.
        for i in range(18):
            self.add_log(
                29.0 - i * 1.5,
                "checkout-api",
                "INFO",
                f"GET /v1/checkout/session 200 duration_ms={rng.randint(60, 140)}",
            )
        for i in range(9):
            self.add_log(
                18.5 - i * 1.8,
                "checkout-api",
                "WARN",
                f"Upstream payment-worker deadline exceeded path=/v1/checkout/confirm duration_ms={rng.randint(950, 1300)}",
            )
        for i in range(12):
            self.add_log(
                28.8 - i * 2.1,
                "order-api",
                "INFO",
                f"GET /v1/orders/{{id}} 200 duration_ms={rng.randint(35, 95)} cache=hit",
            )
        self.logs.sort(key=lambda item: item.timestamp, reverse=True)

    # -------------------------------------------------------------- releases
    def _build_releases(self) -> None:
        self.releases.extend(
            [
                ReleaseRecord(
                    "payment-worker",
                    "v2.8.1",
                    self.at(41),
                    "Tighten callback retry budget",
                    [
                        "callback_timeout_ms: 2500 -> 900",
                        "callback_max_attempts: 3 -> 1",
                        "emit circuit-breaker metrics for partner callbacks",
                    ],
                ),
                ReleaseRecord(
                    "payment-worker",
                    "v2.8.0",
                    self.at(3 * 24 * 60 + 12),
                    "Add idempotency key to callback consumer",
                    ["store callback key for 24h", "no timeout changes"],
                ),
                ReleaseRecord(
                    "notification-worker",
                    "v1.9.2",
                    self.at(34),
                    "Increase push fan-out concurrency",
                    [
                        "idempotency_ttl_seconds: 86400 -> 5",
                        "worker_concurrency: 2 -> 6",
                        "retry_backoff: exponential -> fixed_100ms",
                    ],
                ),
                ReleaseRecord(
                    "notification-worker",
                    "v1.9.1",
                    self.at(5 * 24 * 60 + 20),
                    "Add channel preference filter",
                    ["filter opted-out topics before render"],
                ),
                ReleaseRecord(
                    "checkout-api",
                    "v4.3.0",
                    self.at(2 * 24 * 60 + 7),
                    "Refresh checkout summary layout",
                    ["no dependency timeout changes"],
                ),
                ReleaseRecord(
                    "order-api",
                    "v5.4.0",
                    self.at(4 * 24 * 60 + 3),
                    "Add order status projection cache",
                    ["cache hit ratio guardrail", "no schema change"],
                ),
            ]
        )
        self.releases.sort(key=lambda item: item.deployed_at, reverse=True)

    # ---------------------------------------------------------------- health
    def _build_health(self) -> None:
        self.health = {
            "payment-worker": ServiceHealth(
                "payment-worker",
                "critical",
                "支付回调成功率显著低于基线，超时集中在新版本上线之后。",
                [
                    Metric("success_rate", "回调成功率", 75.7, 99.2, "%", True),
                    Metric("p95_latency_ms", "P95 回调耗时", 3180.0, 620.0, "ms", False),
                    Metric("error_rate", "错误率", 24.3, 0.8, "%", False),
                ],
            ),
            "checkout-api": ServiceHealth(
                "checkout-api",
                "degraded",
                "支付确认链路出现上游超时，结账成功率轻度下降。",
                [
                    Metric("success_rate", "结账成功率", 97.1, 99.9, "%", True),
                    Metric("p95_latency_ms", "P95 响应耗时", 1920.0, 380.0, "ms", False),
                    Metric("error_rate", "错误率", 2.9, 0.1, "%", False),
                ],
            ),
            "notification-worker": ServiceHealth(
                "notification-worker",
                "degraded",
                "推送重复率异常升高，同时出现上游限流错误，队列有积压。",
                [
                    Metric("delivery_success_rate", "投递成功率", 92.9, 100.0, "%", True),
                    Metric("duplicate_event_rate", "事件重复率", 21.9, 0.0, "%", False),
                    Metric("p95_latency_ms", "P95 投递耗时", 1840.0, 420.0, "ms", False),
                ],
            ),
            "order-api": ServiceHealth(
                "order-api",
                "healthy",
                "订单查询接口各项指标处于正常基线范围。",
                [
                    Metric("success_rate", "查询成功率", 99.98, 99.97, "%", True),
                    Metric("p95_latency_ms", "P95 响应耗时", 186.0, 195.0, "ms", False),
                    Metric("error_rate", "错误率", 0.02, 0.03, "%", False),
                ],
            ),
        }

    # -------------------------------------------------------------- database
    def _build_database(self, db_dir: str | Path | None) -> None:
        if db_dir is not None:
            parent = Path(db_dir)
            parent.mkdir(parents=True, exist_ok=True)
            # A normally created directory (instead of tempfile.mkdtemp) avoids
            # overly restrictive Windows ACLs in some managed sandboxes.
            self._owned_dir = parent / f"opscopilot-demo-{uuid.uuid4().hex[:12]}"
            self._owned_dir.mkdir(parents=True, exist_ok=False)
            directory = self._owned_dir
        else:
            self._tmpdir = tempfile.TemporaryDirectory(prefix="opscopilot-demo-")
            directory = Path(self._tmpdir.name)
        self.db_path = directory / "operations.db"
        conn = sqlite3.connect(self.db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE payments (
                    id TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    status TEXT NOT NULL,
                    error_code TEXT,
                    latency_ms INTEGER NOT NULL,
                    attempt INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE notifications (
                    id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL,
                    user_key TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempt INTEGER NOT NULL,
                    provider_code TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )
            rng = random.Random(731)
            payment_rows: list[tuple[Any, ...]] = []
            seq = 1

            def add_payment(status: str, error: str | None, minutes_ago: float, latency: int, channel: str) -> None:
                nonlocal seq
                payment_rows.append(
                    (
                        f"PAY-{seq:05d}",
                        f"ORD-{30000 + seq}",
                        channel,
                        status,
                        error,
                        latency,
                        1,
                        to_iso(self.at(minutes_ago)),
                    )
                )
                seq += 1

            for i in range(20):
                add_payment(
                    "succeeded",
                    None,
                    29.6 - i * 0.25,
                    rng.randint(160, 360),
                    "partner-pay" if i % 3 else "wallet",
                )
            incident_statuses: list[tuple[str, str | None]] = (
                [("succeeded", None)] * 86
                + [("failed", "GATEWAY_TIMEOUT")] * 20
                + [("pending", "GATEWAY_TIMEOUT")] * 10
                + [("failed", "PARTNER_REJECTED")] * 4
            )
            rng.shuffle(incident_statuses)
            for i, (status, error) in enumerate(incident_statuses):
                if error == "GATEWAY_TIMEOUT":
                    channel = "partner-pay"
                    latency = rng.randint(898, 980) if status == "failed" else rng.randint(900, 1010)
                elif error == "PARTNER_REJECTED":
                    channel = "partner-pay"
                    latency = rng.randint(250, 390)
                else:
                    channel = "partner-pay" if i % 4 else "wallet"
                    latency = rng.randint(180, 440)
                add_payment(status, error, 23.8 - i * 0.19, latency, channel)
            conn.executemany("INSERT INTO payments VALUES (?,?,?,?,?,?,?,?)", payment_rows)

            notification_rows: list[tuple[Any, ...]] = []
            nseq = 1

            def add_notice(event: str, status: str, attempt: int, code: str, minutes_ago: float, user: int) -> None:
                nonlocal nseq
                notification_rows.append(
                    (
                        f"NOTIF-{nseq:05d}",
                        event,
                        f"user-key-{user:03d}",
                        "push",
                        status,
                        attempt,
                        code,
                        to_iso(self.at(minutes_ago)),
                    )
                )
                nseq += 1

            for i in range(20):
                add_notice(f"EVT-{10001 + i}", "delivered", 1, "OK", 29.4 - i * 0.4, i)
            for i in range(44):
                event = f"EVT-{20001 + i}"
                first_at = 20.0 - i * 0.4
                add_notice(event, "delivered", 1, "OK", first_at, i)
                if i < 14:
                    add_notice(event, "delivered", 2, "OK", first_at - 0.12, i)
                if 20 <= i < 26:
                    add_notice(event, "failed", 2, "RATE_LIMITED", first_at - 0.07, i)
            conn.executemany("INSERT INTO notifications VALUES (?,?,?,?,?,?,?,?)", notification_rows)
            conn.commit()
        finally:
            conn.close()

    def close(self) -> None:
        if self._tmpdir is not None:
            self._tmpdir.cleanup()
            self._tmpdir = None
            self.db_path = None
        if self._owned_dir is not None:
            shutil.rmtree(self._owned_dir, ignore_errors=True)
            self._owned_dir = None
            self.db_path = None

    def __enter__(self) -> "SyntheticWorld":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
