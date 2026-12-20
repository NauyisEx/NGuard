"""Create a disposable SQLite million-row data set and measure audit reads.

Run from the plugin checkout with py -3 tools/benchmark_admin_audit.py.
The database is temporary and is removed when the process exits.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
import time
from pathlib import Path
from types import ModuleType

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import astrbot.api  # noqa: F401
except ModuleNotFoundError as exc:
    if exc.name != "astrbot":
        raise
    astrbot_module = ModuleType("astrbot")
    astrbot_api = ModuleType("astrbot.api")
    astrbot_api.logger = logging.getLogger("benchmark.n_guard")
    astrbot_module.api = astrbot_api
    sys.modules["astrbot"] = astrbot_module
    sys.modules["astrbot.api"] = astrbot_api

from infra.sqlite_read import read_snapshot
from infra.storage import SqliteStore
from infra.storage_purge_stats import read_purge_snapshot


async def main() -> None:
    total = int(sys.argv[1]) if len(sys.argv) > 1 else 1_000_000
    group_count = int(sys.argv[2]) if len(sys.argv) > 2 else 1000
    actor_count = int(sys.argv[3]) if len(sys.argv) > 3 else 10000
    if total < 100_000:
        raise SystemExit("use at least 100000 rows for a meaningful benchmark")
    if group_count < 1 or actor_count < 1:
        raise SystemExit("group and actor cardinalities must be positive")

    with tempfile.TemporaryDirectory(prefix="nguard-admin-audit-") as directory:
        store = SqliteStore(Path(directory) / "audit.db")
        if not await store.initialize():
            raise SystemExit("failed to initialize temporary database")
        now = time.time()
        chunk_size = 25_000
        inserted = 0
        started = time.perf_counter()
        while inserted < total:
            stop = min(total, inserted + chunk_size)
            rows = []
            for index in range(inserted, stop):
                timestamp = now - ((index * 7919) % (365 * 86400))
                source = "group_command" if index % 2 else "console_operation"
                action = "群守卫启用大模型" if index % 5 == 0 else (
                    "send_message" if index % 2 == 0 else "群守卫停用大模型"
                )
                group = f"group-{index % group_count:06d}"
                actor = (
                    f"member-{index % actor_count:06d}"
                    if source == "group_command" else ""
                )
                rows.append((
                    timestamp, timestamp + 0.025, source, action, group,
                    actor, "", "admin" if actor else "", f"message-{index}",
                    "completed" if index % 17 else "failed",
                    "ok" if index % 17 else "platform_error", "ok", 25, "{}",
                ))
            with store._lock:
                assert store._conn is not None
                store._conn.executemany(
                    "INSERT INTO admin_audit"
                    " (ts,finished_at,source,action_key,group_ref,actor_ref,actor_name,"
                    "actor_role,message_id,status,result_code,reply_code,duration_ms,details)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    rows,
                )
                store._conn.commit()
            inserted = stop
            if inserted % 250_000 == 0 or inserted == total:
                print(f"inserted {inserted:,}/{total:,}", flush=True)
        insert_seconds = time.perf_counter() - started
        lower = now - 30 * 86400
        with read_snapshot(store) as conn:
            plan = conn.execute(
                "EXPLAIN QUERY PLAN SELECT id,ts,finished_at,source,action_key,group_ref,"
                "actor_ref,actor_name,actor_role,message_id,status,result_code,reply_code,"
                "duration_ms,details FROM admin_audit WHERE id<=? AND ts>=? AND ts<=? "
                "ORDER BY ts DESC,id DESC LIMIT ?",
                (total, lower, now, 51),
            ).fetchall()
            print("query plan:")
            for item in plan:
                print("  ", item[3])

        started = time.perf_counter()
        first = await store.read_admin_audit(
            since=lower, until=now, limit=50, include_summary=True,
        )
        first_seconds = time.perf_counter() - started
        if not first or not first["rows"]:
            raise SystemExit("benchmark page unexpectedly empty")
        last = first["rows"][-1]
        started = time.perf_counter()
        second = await store.read_admin_audit(
            since=lower, until=now, limit=50,
            snapshot_id=first["snapshot_id"],
            before_ts=last["ts"], before_id=last["id"],
            include_summary=False,
        )
        second_seconds = time.perf_counter() - started
        started = time.perf_counter()
        latest_groups = await store.list_admin_audit_groups(limit=100)
        all_groups_seconds = time.perf_counter() - started
        group_prefix = f"group-{max(0, group_count - 100):06d}"[:10]
        started = time.perf_counter()
        matching_groups = await store.list_admin_audit_groups(
            prefix=group_prefix, limit=100
        )
        prefix_groups_seconds = time.perf_counter() - started
        started = time.perf_counter()
        purge_snapshot = await read_purge_snapshot(
            store,
            lower,
            admin_audit_cutoff=lower,
            include_details=True,
        )
        purge_snapshot_seconds = time.perf_counter() - started
        started = time.perf_counter()
        full_range = await store.read_admin_audit(
            since=now - 366 * 86400, until=now, limit=50,
            include_summary=True,
        )
        full_range_seconds = time.perf_counter() - started
        print(f"rows: {total:,}")
        print(f"groups: {group_count:,}; distinct command actors: {actor_count:,}")
        print(f"insert: {insert_seconds:.2f}s")
        print(f"first page plus summaries: {first_seconds:.3f}s")
        print(f"keyset page without repeated summary: {second_seconds:.3f}s")
        print(
            f"latest group choices: {all_groups_seconds:.3f}s "
            f"({len(latest_groups or []):,} returned)"
        )
        print(
            f"group prefix {group_prefix!r}: {prefix_groups_seconds:.3f}s "
            f"({len(matching_groups or []):,} returned)"
        )
        print(
            f"cleanup page counts and details: {purge_snapshot_seconds:.3f}s "
            f"({purge_snapshot['counts']['admin_audit']['total']:,} audit rows)"
        )
        print(f"30-day matching rows: {first['summary']['total']:,}")
        print(f"366-day page plus summaries: {full_range_seconds:.3f}s")
        print(f"366-day matching rows: {full_range['summary']['total']:,}")
        await store.close()


if __name__ == "__main__":
    asyncio.run(main())
