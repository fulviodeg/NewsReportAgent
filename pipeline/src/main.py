"""Scheduler entrypoint: two clocks (collection, processing) plus on-demand trigger.

The runtime is a fixed workflow, not an agent: at runtime no LLM decides which step
runs next. This module reads both cadences from config and drives the fixed sequence
collect -> parse -> dedup/cluster -> classify -> synthesize -> export -> persist.
See docs/v1-architecture.md (Sections 3-5).
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from .classify import classify_cluster
from .cluster import cluster_items
from .config import AppConfig, Source, load_config, load_secrets
from .embeddings import EmbeddingsProvider, OpenAICompatibleEmbeddings
from .export import export_dashboard
from .ingest.base import IngestSource
from .ingest.eml_source import EmlFolderSource
from .ingest.imap_source import ImapSource
from .llm import (
    CostCapExceeded,
    CostTracker,
    ItemProcessingError,
    LLMClient,
    LLMError,
)
from .logging import setup_logging
from .parse import parse_email
from .store import db
from .synthesize import synthesize_cluster

log = logging.getLogger("news_report_agent")


class _RunAborted(Exception):
    """Circuit breaker tripped: too many consecutive failures."""


def run_collection(
    conn: sqlite3.Connection, source: IngestSource, sources_cfg: list[Source]
) -> dict:
    """Collection clock: poll the source, parse messages, store items. No LLM.

    Idempotent: content-hash uniqueness means re-running over the same messages adds
    nothing. Only messages from configured senders are accepted.
    """
    run_id = db.start_run(conn, "collection")
    addr_map = {s.from_address.lower(): s for s in sources_cfg}
    since = db.last_run_started_at(conn, "collection")

    messages = items_inserted = unknown = 0
    try:
        for raw in source.fetch_new(since):
            cfg = addr_map.get((raw.from_address or "").lower())
            if not cfg:
                unknown += 1
                continue
            messages += 1
            source_id = db.upsert_source(conn, cfg.name, cfg.from_address)
            for item in parse_email(raw, cfg.parse_hint):
                if db.insert_item(
                    conn,
                    source_id,
                    item.title,
                    item.text,
                    item.link,
                    item.content_hash,
                ):
                    items_inserted += 1
    except Exception:
        counts = {"messages": messages, "items_inserted": items_inserted, "unknown_senders": unknown}
        db.finish_run(conn, run_id, counts, 0.0, "error")
        raise

    counts = {"messages": messages, "items_inserted": items_inserted, "unknown_senders": unknown}
    db.finish_run(conn, run_id, counts, 0.0, "ok")
    log.info("collection: %s", counts)
    return counts


def run_processing(
    conn: sqlite3.Connection,
    config: AppConfig,
    provider: EmbeddingsProvider,
    llm: LLMClient,
    out_path: str,
) -> dict:
    """Processing clock (also the on-demand trigger): cluster, classify, synthesize, export.

    Per-item isolation: one cluster's failure is logged and skipped; the run continues.
    A run-level circuit breaker aborts after too many consecutive failures. The cost cap
    stops the run and records an alert. Export always runs so the dashboard reflects
    whatever was completed. Idempotent: only unclassified/unsynthesized clusters are touched.
    """
    run_id = db.start_run(conn, "processing")
    tracker = CostTracker(db.todays_cost(conn), config.cost.daily_usd_cap)
    counts = {
        "new_clusters": 0,
        "joined": 0,
        "embedded": 0,
        "classified": 0,
        "classify_skipped": 0,
        "synthesized": 0,
        "synthesize_skipped": 0,
        "exported": 0,
    }
    outcome = "ok"
    consecutive = 0
    max_consecutive = config.llm.max_consecutive_failures

    try:
        stats = cluster_items(
            conn,
            provider,
            config.clustering.similarity_threshold,
            config.clustering.window_hours,
            config.embeddings.model,
        )
        for key in ("new_clusters", "joined", "embedded"):
            counts[key] = stats[key]

        for cluster in db.clusters_needing_classification(conn):
            members = db.get_items_by_ids(conn, json.loads(cluster["member_ids"]))
            try:
                result = classify_cluster(
                    llm, tracker, config.llm.model_classify, members, config.classify.themes
                )
            except (ItemProcessingError, LLMError) as exc:
                log.warning("classify skipped cluster %s: %s", cluster["id"], exc)
                counts["classify_skipped"] += 1
                consecutive += 1
                if consecutive >= max_consecutive:
                    raise _RunAborted("too many consecutive classify failures")
                continue
            db.set_classification(
                conn, cluster["id"], result.theme, result.companies, result.relevance
            )
            counts["classified"] += 1
            consecutive = 0

        for cluster in db.clusters_needing_synthesis(conn):
            members = db.get_items_by_ids(conn, json.loads(cluster["member_ids"]))
            try:
                result = synthesize_cluster(
                    llm, tracker, config.llm.model_synthesize, members
                )
            except (ItemProcessingError, LLMError) as exc:
                log.warning("synthesize skipped cluster %s: %s", cluster["id"], exc)
                counts["synthesize_skipped"] += 1
                consecutive += 1
                if consecutive >= max_consecutive:
                    raise _RunAborted("too many consecutive synthesize failures")
                continue
            db.set_synthesis(
                conn,
                cluster["id"],
                result.title,
                result.subtitle,
                result.summary_it,
                result.summary_long,
                result.entities,
            )
            counts["synthesized"] += 1
            consecutive = 0

    except CostCapExceeded as exc:
        outcome = "cost_cap_hit"
        log.error("COST CAP ALERT: %s", exc)
    except _RunAborted as exc:
        outcome = "error"
        log.error("run aborted: %s", exc)

    try:
        exported = export_dashboard(
            conn, config.filters.min_relevance, config.filters.recent_days, out_path
        )
        counts["exported"] = exported["recent"]
        counts["archived"] = exported["archive"]
    except Exception as exc:  # export must never crash the run record
        log.error("export failed: %s", exc)

    db.finish_run(conn, run_id, counts, tracker.run_cost, outcome)
    log.info("processing: %s", counts)
    return counts


def run_scheduler(
    collection_task: Callable[[], None],
    processing_task: Callable[[], None],
    coll_interval_s: float,
    proc_interval_s: float,
    monotonic: Callable[[], float] = time.monotonic,
    wait: Optional[Callable[[float], object]] = None,
    should_continue: Optional[Callable[[], bool]] = None,
    tick: float = 5.0,
) -> None:
    """Two-clock scheduler: a single-thread tick loop, no external dependency.

    Both clocks run in one thread so SQLite writes stay serialized. Injectable
    monotonic/wait/should_continue make it testable without real sleeping.
    """
    if wait is None:
        wait = time.sleep
    if should_continue is None:
        should_continue = lambda: True  # noqa: E731

    next_coll = monotonic()
    next_proc = monotonic()
    while should_continue():
        now = monotonic()
        if now >= next_coll:
            collection_task()
            next_coll = now + coll_interval_s
        if now >= next_proc:
            processing_task()
            next_proc = now + proc_interval_s
        wait(tick)


def _build_context(config: AppConfig, secrets, data_dir: str):
    conn = db.connect(os.path.join(data_dir, "news.db"))
    db.init_schema(conn)
    provider = OpenAICompatibleEmbeddings(
        config.embeddings.endpoint,
        config.embeddings.model,
        secrets.embeddings_api_key or "",
        batch_size=config.embeddings.batch_size,
    )
    llm = LLMClient(
        config.llm.endpoint,
        secrets.openrouter_api_key,
        max_retries=config.llm.max_retries,
        backoff_base=config.llm.backoff_base_seconds,
    )
    source = ImapSource(
        secrets.imap_host, secrets.imap_port, secrets.imap_username, secrets.imap_password
    )
    out_path = os.path.join(data_dir, "export.json")
    return conn, source, provider, llm, out_path


def dry_run_collection(
    from_eml: Optional[str] = None,
    max_messages: int = 50,
    days: int = 7,
    check_db: Optional[str] = None,
    sources_cfg: Optional[list[Source]] = None,
    source: Optional[IngestSource] = None,
) -> None:
    """Simulate a collection run, printing results without modifying the real database.

    Uses an in-memory SQLite DB. If `check_db` is provided, it reads existing content
    hashes for duplicate detection. `source` and `sources_cfg` params allow injection
    for testing.
    """
    from datetime import datetime, timedelta, timezone

    config = load_config(os.environ.get("CONFIG_PATH", "config.toml"))
    if sources_cfg is None:
        sources_cfg = config.sources
    addr_map = {s.from_address.lower(): s for s in sources_cfg}

    # Determine the source
    use_eml = False
    if source is not None:
        pass  # injected for testing
    elif from_eml:
        source = EmlFolderSource(Path(from_eml).resolve())
        use_eml = True
    else:
        secrets = load_secrets()
        source = ImapSource(
            secrets.imap_host, secrets.imap_port, secrets.imap_username, secrets.imap_password
        )

    # Build since timestamp
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Load existing hashes for duplicate detection
    known_hashes: set[str] = set()
    if check_db and os.path.exists(check_db):
        rconn = sqlite3.connect(f"file:{check_db}?mode=ro", uri=True)
        for row in rconn.execute("SELECT content_hash FROM items"):
            known_hashes.add(row[0])
        rconn.close()

    # In-memory DB for simulation
    mem = db.connect(":memory:")
    db.init_schema(mem)

    print(f"\n{'='*60}")
    print(f"DRY-RUN COLLECTION")
    print(f"{'='*60}")
    if from_eml:
        print(f"Source: EML files from {from_eml}")
    else:
        print(f"Source: IMAP {getattr(source, 'host', 'injected')}")
    print(f"Since:   {since}")
    print(f"Known hashes in DB: {len(known_hashes)}")
    print()

    messages_total = 0
    known_total = 0
    unknown_total = 0
    items_total = 0
    inserts_total = 0
    duplicates_total = 0
    source_counts: dict[str, dict] = {}

    try:
        for raw in source.fetch_new(since):
            messages_total += 1
            if messages_total > max_messages:
                print(f"  ... (capped at {max_messages} messages)")
                break

            cfg = addr_map.get((raw.from_address or "").lower())
            source_name = cfg.name if cfg else raw.from_address
            if not cfg and not use_eml:
                unknown_total += 1
                print(f"  [{messages_total}] SKIP: {raw.from_address} — {raw.subject}")
                continue

            known_total += 1
            source_counts.setdefault(source_name, {"emails": 0, "items": 0, "new": 0, "dup": 0})
            source_counts[source_name]["emails"] += 1

            print(f"  [{messages_total}] {raw.from_address} ({source_name}) — {raw.subject}")
            parse_hint = cfg.parse_hint if cfg else None
            items = parse_email(raw, parse_hint)
            if not items:
                print(f"         → 0 items parsed")
                continue

            source_id = db.upsert_source(mem, source_name, raw.from_address)
            new_in_email = 0
            dup_in_email = 0
            for item in items:
                items_total += 1
                if check_db and item.content_hash in known_hashes:
                    duplicates_total += 1
                    dup_in_email += 1
                    print(f"         ○ DUPLICATE: {item.title[:70]}")
                elif db.insert_item(mem, source_id, item.title, item.text, item.link, item.content_hash):
                    inserts_total += 1
                    new_in_email += 1
                    print(f"         ✓ NEW: {item.title[:70]}")
                else:
                    duplicates_total += 1
                    dup_in_email += 1
                    print(f"         ○ DUPLICATE: {item.title[:70]}")

            source_counts[source_name]["items"] += new_in_email + dup_in_email
            source_counts[source_name]["new"] += new_in_email
            source_counts[source_name]["dup"] += dup_in_email
            print(f"         → {new_in_email + dup_in_email} items: {new_in_email} new, {dup_in_email} dup")

    except Exception as exc:
        print(f"\n  ERROR: {exc}")
        return

    print(f"\n{'─'*60}")
    print(f"SUMMARY")
    print(f"{'─'*60}")
    print(f"  Total emails: {messages_total}  |  Accepted: {known_total}  |  Skipped: {unknown_total}")
    print(f"  Total items:  {items_total}  |  New: {inserts_total}  |  Duplicate: {duplicates_total}")
    print()
    if source_counts:
        print("  By source:")
        for name, c in sorted(source_counts.items()):
            print(f"    {name}: {c['emails']} emails, {c['items']} items ({c['new']} new, {c['dup']} dup)")
    print()


def main(argv: Optional[list] = None) -> None:
    setup_logging()
    argv = sys.argv[1:] if argv is None else argv
    command = argv[0] if argv else "schedule"

    # dry-run-collection is standalone — no real DB, no real IMAP (unless configured)
    if command == "dry-run-collection":
        extra = argv[1:] if len(argv) > 1 else []
        from_eml = None
        max_msgs = 50
        days = 7
        check_db = None
        i = 0
        while i < len(extra):
            if extra[i] == "--from-eml" and i + 1 < len(extra):
                from_eml = extra[i + 1]
                i += 2
            elif extra[i] == "--max" and i + 1 < len(extra):
                max_msgs = int(extra[i + 1])
                i += 2
            elif extra[i] == "--days" and i + 1 < len(extra):
                days = int(extra[i + 1])
                i += 2
            elif extra[i] == "--check-db" and i + 1 < len(extra):
                check_db = extra[i + 1]
                i += 2
            else:
                print(f"Unknown flag: {extra[i]}", file=sys.stderr)
                sys.exit(2)
        dry_run_collection(from_eml=from_eml, max_messages=max_msgs, days=days, check_db=check_db)
        return

    config = load_config(os.environ.get("CONFIG_PATH", "config.toml"))
    secrets = load_secrets()
    data_dir = os.environ.get("DATA_DIR", "/data")
    conn, source, provider, llm, out_path = _build_context(config, secrets, data_dir)

    if command == "run-collection":
        run_collection(conn, source, config.sources)
    elif command == "run-processing":
        run_processing(conn, config, provider, llm, out_path)
    elif command == "schedule":
        stop = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_a: stop.set())

        def collection_task() -> None:
            try:
                run_collection(conn, source, config.sources)
            except Exception:
                log.exception("collection run failed")

        def processing_task() -> None:
            try:
                run_processing(conn, config, provider, llm, out_path)
            except Exception:
                log.exception("processing run failed")

        log.info("scheduler starting (collection %sm, processing %sm)",
                 config.cadence.collection_interval_minutes,
                 config.cadence.processing_interval_minutes)
        run_scheduler(
            collection_task,
            processing_task,
            config.cadence.collection_interval_minutes * 60,
            config.cadence.processing_interval_minutes * 60,
            wait=stop.wait,
            should_continue=lambda: not stop.is_set(),
        )
        log.info("scheduler stopped")
    else:
        print("usage: python -m src.main [schedule|run-collection|run-processing|dry-run-collection]")
        print("  dry-run-collection [--from-eml PATH] [--max N] [--days N] [--check-db PATH]")
        sys.exit(2)


if __name__ == "__main__":
    main()
