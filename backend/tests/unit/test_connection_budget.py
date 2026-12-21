"""Bound direct PostgreSQL sessions even when all jobs overlap a failover."""
import re
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
UNITS = BACKEND / "systemd"
SERVICES = ("api", "api-web", "dialer-worker", "voice-worker", "reminder-worker",
            "support-jobs", "cleanup")


def test_pair_connection_budget():
    patroni = (BACKEND.parent / "infra/ha/data/patroni/patroni.yml.tmpl").read_text()
    limit = int(re.search(r"(?m)^\s*max_connections:\s*(\d+)$", patroni)[1])
    adapter = (BACKEND / "app/core/postgres_adapter.py").read_text(encoding="utf-8")
    extra = int(re.search(r"ThreadPoolExecutor\(max_workers=(\d+)\)", adapter)[1])
    caps = (UNITS / "roles/timer-pool.env").read_text()
    assert "PG_POOL_MIN_SIZE=1\n" in caps and "PG_POOL_MAX_SIZE=4\n" in caps
    per_host = 0
    for name in SERVICES:
        unit = (UNITS / f"talky-{name}.service").read_text(encoding="utf-8")
        command = re.search(r"(?m)^ExecStart=(.*)$", unit)[1]
        workers = re.search(r"--workers[= ](\d+)", command)
        settings = caps if name in ("cleanup", "support-jobs") else unit
        size = int(re.search(r"(?m)^(?:Environment=)?PG_POOL_MAX_SIZE=(\d+)$", settings)[1])
        per_host += (size + extra) * (int(workers[1]) if workers else 1)
    # Allow 10 direct sessions per APP, 8 per SIP node and 40 for replication,
    # backups, Patroni, migrations, monitoring and emergency administration.
    assert 2 * (per_host + 10) + 2 * 8 + 40 <= limit
