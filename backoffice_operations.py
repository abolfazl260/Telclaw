"""Back Office operational controller mirroring the terminal/TUI commands.

The web layer stays thin: this controller calls the same application services used
by SystemConsoleUI and runs long queue operations as background asyncio tasks.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from datetime import date, datetime, timezone

import config
from ai.ai_service import AIProcessingService
from ai.classification_service import CategoryClassificationService
from ai.groq_connection_test import test_groq_connection
from collection.crawler import CRAWL_MODE_ALL, CRAWL_MODE_PHOTOS_ONLY
from collection.media_downloader import download_photos_for_record
from delivery.advertio_service import AdvertioDeliveryService, AdvertioMappingError
from delivery.telegram_transfer import (
    get_transfer_queue_status,
    get_unsent_transfer_ads,
    get_unsent_transfer_ads_count,
)
from services.account_service import AccountService
from services.channel_service import ChannelService
from services.crawler_service import CrawlerService
from services.processing_service import ProcessingService
from storage import database


logger = logging.getLogger('telclaw.backoffice.operations')

RUNNABLE_PIPELINE_JOBS = ("processing", "classification", "ai", "advertio", "advertio_cargo", "advertio_jobs", "advertio_probe", "groq")
SERIAL_PIPELINE_JOBS = {"processing", "classification", "ai", "advertio", "advertio_cargo", "advertio_jobs"}


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


class BackofficeOperations:
    """Coordinate manual operations without duplicating queue business logic."""

    def __init__(self, console_ui=None):
        self.console_ui = console_ui
        self._processing = getattr(console_ui, "processing_service", None)
        self._classification = getattr(console_ui, "classification_service", None)
        self._ai = getattr(console_ui, "ai_service", None)
        self._advertio = getattr(console_ui, "advertio_service", None)
        self._advertio_cargo = None
        self._advertio_jobs = None
        self._crawler = getattr(console_ui, "crawler", None)
        self._accounts = getattr(console_ui, "accounts", None)
        self._channels = getattr(console_ui, "channels", None)
        self._client = None
        self._account_name = getattr(console_ui, "client_account", None)
        self._tasks = {}
        self._states = {}
        self._stop_events = {}
        self._fallback_pipeline_lock = asyncio.Lock()
        self._accounts_cache = []
        self._accounts_cache_at = 0.0

    @property
    def processing(self):
        if self._processing is None:
            self._processing = ProcessingService()
        return self._processing

    @property
    def classification(self):
        if self._classification is None:
            self._classification = CategoryClassificationService()
        return self._classification

    @property
    def ai(self):
        if self._ai is None:
            self._ai = AIProcessingService()
        return self._ai

    @property
    def accounts(self):
        if self._accounts is None:
            self._accounts = AccountService()
        return self._accounts

    @property
    def channels(self):
        if self._channels is None:
            self._channels = ChannelService(config.CHANNELS_JSON)
        return self._channels

    @property
    def crawler(self):
        if self._crawler is None:
            self._crawler = CrawlerService(self.channels)
        return self._crawler

    @property
    def advertio(self):
        if self._advertio is None and config.ADVERTIO_INGEST_ENABLED:
            try:
                self._advertio = AdvertioDeliveryService()
            except AdvertioMappingError:
                return None
        return self._advertio

    @property
    def pipeline_lock(self):
        # Reuse the live SchedulerService lock when the shared application
        # service graph exists. A standalone BackofficeOperations instance
        # must not lazily construct a crawler (and its unrelated AI services)
        # merely to obtain a lock.
        crawler = self._crawler
        if crawler is None and self.console_ui is not None:
            crawler = getattr(self.console_ui, "crawler", None)
        scheduler = getattr(crawler, "scheduler", None)
        lock = getattr(scheduler, "_pipeline_lock", None)
        return lock or self._fallback_pipeline_lock

    def _activity(self, kind, level, message, details=None):
        try:
            database.record_system_activity(
                kind,
                level=level,
                source="backoffice.operations",
                message=message,
                details=details,
            )
        except Exception:
            # Operational controls must not fail merely because reporting failed.
            pass

    def state(self, name):
        state = self._states.get(name)
        if state is None:
            return {
                "name": name,
                "status": "idle",
                "started_at": None,
                "finished_at": None,
                "result": None,
                "error": None,
                "requested_by": None,
                "params": {},
            }
        return dict(state)

    def states(self):
        return {name: self.state(name) for name in RUNNABLE_PIPELINE_JOBS}

    def any_running(self):
        return any(self.state(name)["status"] in {"queued", "running", "stopping"}
                   for name in RUNNABLE_PIPELINE_JOBS)

    def _start_background(self, name, requested_by, params, operation):
        existing = self._tasks.get(name)
        if existing is not None and not existing.done():
            raise RuntimeError(f"{name} is already running")
        if name in SERIAL_PIPELINE_JOBS:
            busy = [
                other for other in SERIAL_PIPELINE_JOBS
                if other != name and self.state(other)["status"] in {"queued", "running", "stopping"}
            ]
            if busy:
                raise RuntimeError(
                    f"Another manual pipeline operation is already active: {', '.join(sorted(busy))}"
                )

        stop_event = threading.Event()
        self._stop_events[name] = stop_event
        self._states[name] = {
            "name": name,
            "status": "queued",
            "started_at": _now_iso(),
            "finished_at": None,
            "result": None,
            "error": None,
            "requested_by": int(requested_by) if requested_by is not None else None,
            "params": dict(params or {}),
        }

        async def runner():
            state = self._states[name]
            state["status"] = "running"
            self._activity(
                f"manual_{name}",
                "INFO",
                f"Manual {name} started from Back Office",
                {"requested_by": state["requested_by"], **state["params"]},
            )
            try:
                result = await operation(stop_event)
                state["result"] = result
                stopped = bool(
                    stop_event.is_set()
                    or (isinstance(result, dict) and result.get("stopped"))
                )
                state["status"] = "stopped" if stopped else "completed"
                self._activity(
                    f"manual_{name}",
                    "INFO" if not stopped else "WARNING",
                    f"Manual {name} {state['status']}",
                    result,
                )
            except asyncio.CancelledError:
                state["status"] = "stopped"
                state["error"] = "cancelled"
                self._activity(
                    f"manual_{name}",
                    "WARNING",
                    f"Manual {name} cancelled",
                )
                raise
            except Exception as exc:
                state["status"] = "failed"
                state["error"] = f"{exc.__class__.__name__}: {exc}"[:4000]
                logger.exception("[BACKOFFICE OPERATION FAILED] operation=%s reason=%s", name, exc)
                self._activity(
                    f"manual_{name}",
                    "ERROR",
                    f"Manual {name} failed: {exc}",
                )
            finally:
                state["finished_at"] = _now_iso()
                self._stop_events.pop(name, None)

        task = asyncio.create_task(runner(), name=f"backoffice-{name}")
        self._tasks[name] = task
        return self.state(name)

    def request_stop(self, name):
        task = self._tasks.get(name)
        event = self._stop_events.get(name)
        if task is None or task.done() or event is None:
            return False
        event.set()
        if name in self._states:
            self._states[name]["status"] = "stopping"
        return True

    def start_processing(self, requested_by=None):
        async def operation(stop_event):
            async with self.pipeline_lock:
                return await asyncio.to_thread(
                    self.processing.process_pending_with_stats,
                    should_stop=stop_event.is_set,
                )

        return self._start_background(
            "processing", requested_by, {}, operation
        )

    def start_classification(self, batch_size=None, requested_by=None):
        batch_size = int(batch_size or config.AI_CLASSIFICATION_BATCH_SIZE)
        if batch_size <= 0:
            raise ValueError("Batch size must be a positive integer")

        async def operation(stop_event):
            async with self.pipeline_lock:
                return await asyncio.to_thread(
                    self.classification.process_pending_with_stats,
                    batch_size,
                    should_stop=stop_event.is_set,
                )

        return self._start_background(
            "classification",
            requested_by,
            {"batch_size": batch_size},
            operation,
        )

    async def retry_failed_classifications(self, requested_by=None, *, invalid_output_only=False):
        busy = [
            name for name in SERIAL_PIPELINE_JOBS
            if self.state(name)["status"] in {"queued", "running", "stopping"}
        ]
        if busy:
            raise RuntimeError(
                f"Cannot retry classifications while manual pipeline work is active: {', '.join(sorted(busy))}"
            )
        retry_method = (
            self.classification.repository.retry_invalid_provider_output_classifications
            if invalid_output_only
            else self.classification.repository.retry_failed_classifications
        )
        retried = await asyncio.to_thread(retry_method)
        self._activity(
            "classification_invalid_output_retry" if invalid_output_only else "classification_retry",
            "INFO",
            f"Requeued {retried} {'invalid-provider-output' if invalid_output_only else 'failed'} classification(s) from Back Office",
            {"requested_by": requested_by, "retried": retried, "invalid_output_only": invalid_output_only},
        )
        return retried

    async def retry_failed_extractions(self, requested_by=None, *, invalid_output_only=False):
        busy = [
            name for name in SERIAL_PIPELINE_JOBS
            if self.state(name)["status"] in {"queued", "running", "stopping"}
        ]
        if busy:
            raise RuntimeError(
                f"Cannot retry AI extraction while manual pipeline work is active: {', '.join(sorted(busy))}"
            )
        retried = await asyncio.to_thread(
            self.ai.repository.retry_failed_extractions,
            invalid_output_only=invalid_output_only,
        )
        self._activity(
            "extraction_invalid_output_retry" if invalid_output_only else "extraction_retry",
            "INFO",
            f"Requeued {retried} failed AI extraction(s) from Back Office",
            {"requested_by": requested_by, "retried": retried, "invalid_output_only": invalid_output_only},
        )
        return retried

    async def requeue_disabled_jobs_extractions(self, limit=100, requested_by=None):
        if not config.is_ai_extraction_enabled("joblist"):
            raise ValueError("Enable Jobs AI extraction before requeueing")
        busy = [name for name in SERIAL_PIPELINE_JOBS
                if self.state(name)["status"] in {"queued", "running", "stopping"}]
        if busy:
            raise RuntimeError("Stop manual pipeline work before requeueing Jobs")
        async with self.pipeline_lock:
            count = await asyncio.to_thread(
                self.ai.repository.requeue_disabled_jobs_extractions, limit=limit,
            )
        self._activity("jobs_disabled_extraction_requeue", "INFO",
                       f"Requeued {count} Jobs skipped while extraction was disabled",
                       {"requested_by": requested_by, "count": count})
        return count

    async def requeue_missing_jobs_extractions(self, limit=100, requested_by=None):
        if not config.is_ai_extraction_enabled("joblist"):
            raise ValueError("Enable Jobs AI extraction before recovering missing data")
        busy = [name for name in SERIAL_PIPELINE_JOBS
                if self.state(name)["status"] in {"queued", "running", "stopping"}]
        if busy:
            raise RuntimeError("Stop manual pipeline work before recovering Jobs")
        async with self.pipeline_lock:
            count = await asyncio.to_thread(
                self.ai.repository.requeue_missing_jobs_extractions, limit=limit,
            )
        self._activity("jobs_missing_extraction_requeue", "WARNING",
                       f"Requeued {count} Jobs marked successful without stored extraction data",
                       {"requested_by": requested_by, "count": count})
        return count

    async def _connect_account(self, account_name):
        account_name = str(account_name or "").strip()
        if not account_name:
            raise ValueError("Select a Telegram account")

        current = self.connected_account()
        if current and current != account_name and self.crawler.active_jobs():
            raise RuntimeError("Stop active crawler jobs before switching Telegram accounts")

        if self.console_ui is not None:
            client = await self.console_ui.connect_client(account_name)
            if client is None:
                raise RuntimeError(f"Unable to connect Telegram account '{account_name}'")
            self._account_name = getattr(self.console_ui, "client_account", None) or account_name
            return client

        if self._client is not None and self._account_name == account_name:
            return self._client
        if self._client is not None:
            await self.accounts.disconnect(self._client)
            self._client = None
            self._account_name = None
        self._client = await self.accounts.connect(account_name)
        self._account_name = account_name
        return self._client

    async def connect_account(self, account_name, requested_by=None):
        client = await self._connect_account(account_name)
        self._activity(
            "account_selected",
            "INFO",
            f"Telegram account '{self._account_name}' selected in Back Office",
            {"requested_by": requested_by},
        )
        return bool(client)

    async def disconnect_account(self, requested_by=None):
        if self.crawler.active_jobs():
            raise RuntimeError("Stop active crawler jobs before disconnecting the Telegram account")
        if self.console_ui is not None:
            client = getattr(self.console_ui, "client", None)
            if client is not None:
                await self.accounts.disconnect(client)
                self.console_ui.client = None
                if hasattr(self.console_ui, "client_account"):
                    self.console_ui.client_account = None
        elif self._client is not None:
            await self.accounts.disconnect(self._client)
            self._client = None
        old = self._account_name
        self._account_name = None
        if old:
            self._activity(
                "account_disconnected",
                "INFO",
                f"Telegram account '{old}' disconnected from Back Office",
                {"requested_by": requested_by},
            )

    def connected_account(self):
        if self.console_ui is not None:
            return getattr(self.console_ui, "client_account", None) or self._account_name
        return self._account_name

    async def list_accounts(self, force=False):
        now = time.monotonic()
        if not force and self._accounts_cache_at and now - self._accounts_cache_at < 30:
            return [dict(item) for item in self._accounts_cache]
        accounts = await self.accounts.list_accounts()
        self._accounts_cache = [dict(item) for item in accounts]
        self._accounts_cache_at = now
        return [dict(item) for item in self._accounts_cache]

    def _invalidate_accounts_cache(self):
        self._accounts_cache = []
        self._accounts_cache_at = 0.0

    def _make_sync_media_downloader(self, client):
        loop = asyncio.get_running_loop()

        def download(record):
            future = asyncio.run_coroutine_threadsafe(
                download_photos_for_record(client, record),
                loop,
            )
            return future.result()

        return download

    def start_ai(self, account_name, requested_by=None, max_messages=100):
        account_name = str(account_name or "").strip()
        if not account_name:
            raise ValueError("Select a Telegram account for AI extraction")
        try:
            max_messages = int(max_messages)
        except (TypeError, ValueError) as exc:
            raise ValueError("AI extraction message limit must be an integer") from exc
        if not 1 <= max_messages <= 1000:
            raise ValueError("AI extraction message limit must be between 1 and 1000")

        async def operation(stop_event):
            client = await self._connect_account(account_name)
            self.ai.set_media_downloader(self._make_sync_media_downloader(client))
            async with self.pipeline_lock:
                return await asyncio.to_thread(
                    self.ai.process_pending_with_stats,
                    should_stop=stop_event.is_set,
                    max_messages=max_messages,
                )

        return self._start_background(
            "ai",
            requested_by,
            {"account": str(account_name or ""), "max_messages": max_messages},
            operation,
        )

    def start_advertio(self, limit=100, account_name=None, requested_by=None):
        if not config.ADVERTIO_INGEST_ENABLED:
            raise RuntimeError("Advertio ingestion is disabled")
        service = self.advertio
        if service is None:
            raise RuntimeError("Advertio is enabled but its configuration is incomplete")
        limit = int(limit)
        if limit <= 0:
            raise ValueError("Advertio limit must be a positive integer")

        async def operation(_stop_event):
            preview = await asyncio.to_thread(
                service.repository.get_advertio_pending,
                limit=limit,
                channel_username=None,
            )
            media_downloader = None
            if any(record.get("media_type") == "photo" for record in preview):
                client = await self._connect_account(account_name)
                media_downloader = self._make_sync_media_downloader(client)
            async with self.pipeline_lock:
                housing = await asyncio.to_thread(
                    service.deliver_pending,
                    limit=limit,
                    progress=True,
                    media_downloader=media_downloader,
                )
                return housing

        return self._start_background(
            "advertio",
            requested_by,
            {"limit": limit, "account": str(account_name or "")},
            operation,
        )

    def start_advertio_probe(self, requested_by=None):
        """Check HTTPS health without publishing a lead or sending ingest credentials."""
        def probe():
            import requests
            from urllib.parse import urlparse
            from delivery.advertio_client import AdvertioError
            from delivery.advertio_transport import request_slot
            base_url = str(config.ADVERTIO_BASE_URL).rstrip("/")
            endpoint = base_url + "/health"
            if urlparse(base_url).scheme != "https":
                raise ValueError("Advertio API health requires an HTTPS base URL")
            try:
                timeout = min(10, config.ADVERTIO_TIMEOUT_SECONDS)
                with request_slot("probe", timeout):
                    response = requests.get(endpoint, timeout=timeout, allow_redirects=False)
            except AdvertioError as exc:
                return {"reachable": False, "status": exc.status, "error": str(exc)}
            except requests.RequestException as exc:
                return {"reachable": False, "status": None,
                        "error": f"{type(exc).__name__}: {exc}"[:500]}
            return {"reachable": 200 <= response.status_code < 300, "status": response.status_code,
                    "endpoint": endpoint}

        async def operation(_stop_event):
            return await asyncio.to_thread(probe)

        return self._start_background("advertio_probe", requested_by, {}, operation)

    def start_advertio_jobs(self, limit=5, requested_by=None, backfill=False):
        if not config.ADVERTIO_INGEST_ENABLED or not config.ADVERTIO_JOBS_ENABLED:
            raise RuntimeError("Advertio Jobs ingestion is disabled")
        if not config.ADVERTIO_INGEST_KEY:
            raise RuntimeError("Advertio ingest key is not configured")
        limit = int(limit)
        if not 1 <= limit <= config.ADVERTIO_JOBS_BATCH_SIZE:
            raise ValueError("Jobs batch exceeds configured limit")
        async def operation(stop_event):
            from delivery.advertio_jobs import AdvertioJobsService
            async with self.pipeline_lock:
                if self._advertio_jobs is None:
                    self._advertio_jobs = AdvertioJobsService()
                admission = None
                if backfill:
                    admission = await asyncio.to_thread(self._advertio_jobs.enqueue, limit, backfill=True)
                result = await asyncio.to_thread(self._advertio_jobs.deliver_pending,
                    limit=limit, before_datetime=_now_iso(), should_stop=stop_event.is_set)
                if admission is not None:
                    result["backfill_discovery"] = admission
                return result
        return self._start_background("advertio_jobs", requested_by,
            {"limit":limit,"backfill":backfill}, operation)

    def stop_advertio_jobs(self):
        from delivery.advertio_jobs import AdvertioJobsService
        AdvertioJobsService.stop()
        self.request_stop("advertio_jobs")

    def requeue_advertio_jobs(self, message_row_id, requested_by=None):
        from delivery.advertio_jobs import AdvertioJobsService
        AdvertioJobsService.requeue(int(message_row_id))
        self._activity("advertio_jobs_requeue", "WARNING", "Requeued corrected Jobs record",
                       {"message_row_id":int(message_row_id),"requested_by":requested_by})

    def start_advertio_cargo(self, limit=10, requested_by=None):
        """Manually deliver cargo only; never depend on Housing or Telegram."""
        if not config.ADVERTIO_INGEST_ENABLED or not config.ADVERTIO_CARGO_ENABLED:
            raise RuntimeError("Advertio cargo ingest is disabled in the server configuration")
        if not config.ADVERTIO_INGEST_KEY:
            raise RuntimeError("TELCLAW_ADVERTIO_INGEST_KEY is missing")
        limit = int(limit)
        if not 1 <= limit <= 100:
            raise ValueError("Cargo delivery limit must be between 1 and 100")
        limit = min(limit, config.ADVERTIO_CARGO_BATCH_SIZE)

        async def operation(stop_event):
            from delivery.advertio_cargo import AdvertioCargoService
            async with self.pipeline_lock:
                if self._advertio_cargo is None:
                    self._advertio_cargo = await asyncio.to_thread(AdvertioCargoService)
                return await asyncio.to_thread(
                    self._advertio_cargo.deliver_pending,
                    limit=limit,
                    progress=True,
                    should_stop=stop_event.is_set,
                )
        return self._start_background(
            "advertio_cargo", requested_by, {"limit": limit}, operation,
        )

    def start_selected_advertio_cargo(self, row_ids, requested_by=None):
        """Send only explicitly selected active cargo rows through the normal queue.

        Never requeue a sent/rejected record, bypass the supported-country
        rules or modify Telegram/Housing delivery state.
        """
        if not config.ADVERTIO_INGEST_ENABLED or not config.ADVERTIO_CARGO_ENABLED:
            raise RuntimeError("Advertio cargo ingest is disabled in the server configuration")
        if not config.ADVERTIO_INGEST_KEY:
            raise RuntimeError("TELCLAW_ADVERTIO_INGEST_KEY is missing")
        try:
            ids = tuple(dict.fromkeys(int(value) for value in row_ids))
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid selected cargo record") from exc
        if not ids or len(ids) > 25 or any(value < 1 for value in ids):
            raise ValueError("Select between 1 and 25 active cargo ads")
        if len(ids) > config.ADVERTIO_CARGO_BATCH_SIZE:
            raise ValueError("Selection exceeds the configured cargo batch size")

        async def operation(stop_event):
            from delivery.advertio_cargo import AdvertioCargoService
            async with self.pipeline_lock:
                if self._advertio_cargo is None:
                    self._advertio_cargo = await asyncio.to_thread(AdvertioCargoService)
                return await asyncio.to_thread(
                    self._advertio_cargo.deliver_pending,
                    limit=len(ids),
                    row_ids=ids,
                    should_stop=stop_event.is_set,
                    progress=True,
                )

        return self._start_background(
            "advertio_cargo", requested_by,
            {"selected_count": len(ids)}, operation,
        )

    def requeue_rejected_cargo(self, message_row_id, requested_by=None):
        """Explicit per-row retry after correcting a rejected source mapping."""
        message_row_id = int(message_row_id)
        if message_row_id < 1:
            raise ValueError("Invalid cargo message ID")
        conn = database.get_connection()
        try:
            cursor = conn.execute("""
                UPDATE advertio_cargo_deliveries
                   SET status='waiting', error=NULL, next_attempt_at=NULL,
                       updated_at=?
                 WHERE processed_message_id=? AND status='rejected'
                   AND EXISTS (
                       SELECT 1 FROM messages m JOIN transferlist t
                         ON t.processed_message_id=m.id
                       WHERE m.id=advertio_cargo_deliveries.processed_message_id
                         AND m.ai_status='processed' AND m.ai_category='transferlist'
                   )
            """, (_now_iso(), message_row_id))
            conn.commit()
        finally:
            conn.close()
        if cursor.rowcount != 1:
            raise ValueError("This cargo record is not a rejected, processed transfer ad")
        self._activity("advertio_cargo_requeue", "WARNING",
            f"Requeued rejected cargo record {message_row_id} for mapping review",
            {"message_row_id": message_row_id, "requested_by": requested_by})
        return message_row_id

    def start_groq_test(self, requested_by=None):
        async def operation(_stop_event):
            success = await asyncio.to_thread(test_groq_connection)
            return {"success": bool(success)}

        return self._start_background("groq", requested_by, {}, operation)

    async def start_crawler(
        self,
        *,
        account_name,
        categories,
        from_date,
        to_date,
        interval_minutes,
        crawl_mode=CRAWL_MODE_ALL,
        requested_by=None,
    ):
        categories = [str(value) for value in (categories or []) if str(value).strip()]
        if not categories:
            raise ValueError("Select at least one crawler category")
        if crawl_mode not in {CRAWL_MODE_ALL, CRAWL_MODE_PHOTOS_ONLY}:
            raise ValueError("Invalid crawl mode")
        if not isinstance(from_date, date) or not isinstance(to_date, date):
            raise ValueError("Crawler dates are invalid")
        if from_date > to_date:
            raise ValueError("From date cannot be after To date")
        interval_minutes = float(interval_minutes)
        if interval_minutes <= 0:
            raise ValueError("Crawler interval must be greater than zero")

        client = await self._connect_account(account_name)
        jobs = self.crawler.schedule_categories(
            client,
            categories,
            from_date,
            to_date,
            interval_minutes=interval_minutes,
            crawl_mode=crawl_mode,
        )
        details = {
            "requested_by": requested_by,
            "account": account_name,
            "categories": categories,
            "from_date": from_date.isoformat(),
            "to_date": to_date.isoformat(),
            "interval_minutes": interval_minutes,
            "crawl_mode": crawl_mode,
            "jobs": len(jobs),
        }
        self._activity(
            "crawler_schedule",
            "INFO",
            f"Scheduled crawler for {len(categories)} category group(s)",
            details,
        )
        return details

    def stop_crawler(self, requested_by=None):
        active = len(self.crawler.active_jobs())
        self.crawler.stop_all()
        self._activity(
            "crawler_stop",
            "WARNING",
            f"Stopped {active} active crawler job(s) from Back Office",
            {"requested_by": requested_by, "stopped_jobs": active},
        )
        return active

    def crawler_status(self):
        return {
            "active_jobs": len(self.crawler.active_jobs()),
            "job_keys": list(self.crawler.active_jobs().keys()),
        }

    def channel_data(self):
        return self.channels.load()

    def classification_status(self):
        status = self.classification.repository.get_classification_queue_status()
        status["eligible_pending"] = len(
            self.classification.repository.get_classification_pending(limit=100000)
        )
        return status

    def transfer_status(self):
        return get_transfer_queue_status()

    def transfer_ads(self, limit=20, offset=0):
        limit = min(max(int(limit), 1), 100)
        offset = max(int(offset), 0)
        return {
            "total": get_unsent_transfer_ads_count(),
            "records": get_unsent_transfer_ads(limit=limit, offset=offset),
            "limit": limit,
            "offset": offset,
        }

    async def begin_account_registration(self, session_name, phone):
        return await self.accounts.begin_registration(session_name, phone)

    async def submit_account_code(self, session_name, code):
        result = await self.accounts.submit_registration_code(session_name, code)
        if result.get("stage") == "complete":
            self._invalidate_accounts_cache()
        return result

    async def submit_account_password(self, session_name, password):
        result = await self.accounts.submit_registration_password(session_name, password)
        if result.get("stage") == "complete":
            self._invalidate_accounts_cache()
        return result

    async def cancel_account_registration(self, session_name):
        return await self.accounts.cancel_registration(session_name)

    def account_registration_state(self, session_name=None):
        return self.accounts.registration_state(session_name)

    def start_active_flight_report_publish(self, destination=None, requested_by=None):
        """Start a manual report publication serialized with the crawl pipeline."""
        from reports.active_flights_settings import DEFAULT_DESTINATION_CHANNELS

        country = str(destination or "").strip().upper() or None
        if (
            country is not None
            and country != "ALL"
            and country not in DEFAULT_DESTINATION_CHANNELS
        ):
            raise ValueError("Unknown active flight report destination")

        async def operation(_stop_event):
            from monitoring.telegram_monitor import get_telegram_monitor
            from reports.active_flights import build_active_flight_reports
            from reports.active_flights_publisher import publish_active_flight_reports
            from reports.active_flights_settings import (
                get_settings,
                record_publish_failure,
                record_publish_results,
            )

            channels = {}
            async with self.pipeline_lock:
                try:
                    settings = get_settings()
                    if country is None:
                        channels = {
                            code: item["channel"]
                            for code, item in settings["destinations"].items()
                            if code in DEFAULT_DESTINATION_CHANNELS
                            and item.get("enabled")
                            and item.get("channel")
                        }
                        all_countries = settings.get("all_countries") or {}
                        if (
                            all_countries.get("enabled")
                            and all_countries.get("channel")
                        ):
                            channels["ALL"] = all_countries["channel"]
                    elif country == "ALL":
                        # An explicit all-countries manual action remains
                        # available even when automatic publishing is disabled.
                        channels = {
                            "ALL": (settings.get("all_countries") or {}).get(
                                "channel", ""
                            )
                        }
                    else:
                        # An explicit one-destination manual action is an
                        # administrator override even when auto delivery is off.
                        channels = {
                            country: settings["destinations"][country]["channel"]
                        }

                    channels = {
                        code: channel
                        for code, channel in channels.items()
                        if channel
                    }
                    if not channels:
                        return {
                            "sent": 0,
                            "failed": 0,
                            "destinations": {},
                            "reason": "no_enabled_destinations",
                            "manual": True,
                        }

                    monitor = get_telegram_monitor()
                    if not str(getattr(monitor, "token", "") or "").strip():
                        raise RuntimeError("Telegram Bot token is not configured")

                    report = await asyncio.to_thread(
                        build_active_flight_reports, tuple(channels)
                    )
                    result = await publish_active_flight_reports(
                        monitor, channels, report=report
                    )
                    result["generated_at"] = report.get("generated_at")
                    result["manual"] = True
                    record_publish_results(
                        report, result, admin_id=requested_by
                    )
                    return result
                except Exception as exc:
                    if channels:
                        record_publish_failure(
                            channels,
                            f"{exc.__class__.__name__}: {exc}",
                            admin_id=requested_by,
                        )
                    raise

        params = {"destination": country or "all_enabled"}
        return self._start_background(
            "active_flight_reports", requested_by, params, operation
        )

    async def close(self):
        for name in list(self._stop_events):
            self.request_stop(name)
        tasks = [task for task in self._tasks.values() if not task.done()]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.console_ui is None and self._client is not None:
            await self.accounts.disconnect(self._client)
            self._client = None
            self._account_name = None


__all__ = ["BackofficeOperations", "RUNNABLE_PIPELINE_JOBS", "SERIAL_PIPELINE_JOBS"]
