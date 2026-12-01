"""Independent Telegram Bot API monitor for Telclaw."""
from __future__ import annotations
import asyncio, html, json, logging, sqlite3, tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import aiohttp
import config
from storage import database
from services.stage_control import get_stage_control
from monitoring.error_alerts import ErrorAlertDispatcher
from monitoring.private_topics import PrivateTopics
from monitoring.source_formatter import format_source_messages
from monitoring.aboutus import build_aboutus_message, aboutus_keyboard
from monitoring.qa import build_qa_rich_message
from monitoring.admin_forward_ingest import ingest_admin_forward, is_forwarded
from services.telegram_message_links import build_telegram_message_link
logger=logging.getLogger(__name__)
TEHRAN_TZ=ZoneInfo("Asia/Tehran")
PROJECT_ROOT=Path(__file__).resolve().parent.parent
CRAWLER_ERRORS_LOG=PROJECT_ROOT / "crawler_errors.log"
TELEGRAM_MAX_DOCUMENT_BYTES=50*1024*1024
TELEGRAM_DATABASE_PART_BYTES=40*1024*1024
POLL_LONG_POLL_SECONDS = 20
POLL_RETRY_BASE_SECONDS = 5
POLL_RETRY_MAX_SECONDS = 60
POLL_RETRY_AFTER_MAX_SECONDS = 300
POLL_OUTAGE_ALERT_AFTER_SECONDS = 120
TELEGRAM_API_TIMEOUT = aiohttp.ClientTimeout(
    total=40, connect=10, sock_connect=10, sock_read=30
)
ADMIN_USER_IDS=frozenset({1485409432, 266809220, 7469291969, 106056586})

def _is_expected_aiohttp_client_noise(record):
    """Ignore malformed client protocol probes while keeping real server errors visible."""
    if record.name != "aiohttp.server" or not record.exc_info:
        return False
    exc_type, exc, _ = record.exc_info
    if exc_type is None or exc is None:
        return False
    module = getattr(exc_type, "__module__", "")
    name = getattr(exc_type, "__name__", "")
    if module != "aiohttp.http_exceptions" or name != "BadHttpMessage":
        return False
    detail = str(exc)
    return "Pause on PRI/Upgrade" in detail or "Invalid method encountered" in detail


class TelegramAPIError(RuntimeError):
    """Telegram Bot API rejection with structured retry information."""

    def __init__(self, method, status, data):
        self.method = method
        self.status = int(status)
        parameters = data.get("parameters") if isinstance(data, dict) else None
        retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
        self.retry_after = (
            float(retry_after)
            if isinstance(retry_after, (int, float)) and retry_after > 0
            else None
        )
        error_code = data.get("error_code") if isinstance(data, dict) else None
        description = data.get("description") if isinstance(data, dict) else None
        details = []
        if error_code is not None:
            details.append(f"error_code={error_code}")
        if description:
            details.append(f"description={str(description)[:500]}")
        elif data is not None and not isinstance(data, dict):
            details.append(f"response={str(data)[:500]}")
        suffix = f" ({'; '.join(details)})" if details else ""
        super().__init__(f"Telegram API {method} failed: HTTP {status}{suffix}")


def _telegram_api_failure(method, status, data):
    """Preserve Telegram's actionable error description in raised API failures."""
    return TelegramAPIError(method, status, data)


def _is_retryable_poll_error(exc):
    """Return whether a getUpdates failure is safe to retry automatically."""
    if isinstance(exc, TelegramAPIError):
        return exc.status in {408, 425, 429} or exc.status >= 500
    return isinstance(exc, (aiohttp.ClientError, asyncio.TimeoutError, OSError))


def _snapshot_sqlite_database(source_path, snapshot_path):
    """Snapshot committed SQLite data, including uncheckpointed WAL transactions."""
    with closing(sqlite3.connect(f"{source_path.as_uri()}?mode=ro", uri=True)) as source:
        with closing(sqlite3.connect(str(snapshot_path))) as target:
            source.backup(target)
            # The exported snapshot must be restorable as one standalone file,
            # including on runtimes where WAL is deliberately disabled.
            if target.execute("PRAGMA journal_mode=DELETE").fetchone()[0].lower() != "delete":
                raise RuntimeError("Could not finalize standalone SQLite snapshot")


def _write_database_part(snapshot_path, part_path, offset, size):
    """Copy a bounded slice with a small buffer instead of loading a part in RAM."""
    with snapshot_path.open("rb") as source, part_path.open("wb") as target:
        source.seek(offset)
        while size > 0:
            chunk = source.read(min(size, 1024 * 1024))
            if not chunk:
                break
            target.write(chunk)
            size -= len(chunk)


class _TelegramErrorHandler(logging.Handler):
    def __init__(self,monitor): super().__init__(level=logging.WARNING); self.monitor=monitor
    def emit(self,record):
        # Preserve ERROR/CRITICAL forwarding. Only explicitly opted-in WARNING
        # records (such as expected Advertio validation rejections) are alerted.
        if record.levelno < logging.ERROR and not (
            record.levelno == logging.WARNING and getattr(record, "notify_admin", False)
        ):
            return
        if getattr(record, "skip_telegram_alert", False): return
        if _is_expected_aiohttp_client_noise(record): return
        dispatcher = self.monitor._error_dispatcher
        if dispatcher is None:
            return
        message = self.format(record)
        if record.exc_info and record.exc_info[1] is not None:
            message += f" | {type(record.exc_info[1]).__name__}: {record.exc_info[1]}"
        context = {}
        original_text = getattr(record, "original_message_text", None)
        if isinstance(original_text, str) and original_text:
            context["original_message_text"] = original_text
            for key in (
                "original_message_link",
                "original_message_id",
                "original_channel_username",
                "original_channel_id",
            ):
                value = getattr(record, key, None)
                if value is not None:
                    context[key] = value
        dispatcher.submit(
            record.levelname, record.name, message, context=context or None
        )

class TelegramMonitor:
    def __init__(self):
        self.token=config.TELEGRAM_BOT_TOKEN; self.enabled=config.TELEGRAM_MONITOR_ENABLED and bool(self.token); self._task=None; self._offset=0; self._stopping=asyncio.Event(); self._error_handler=None; self._error_dispatcher=None; self._topics=PrivateTopics(self)
    async def start(self):
        if not self.enabled: logger.info("Telegram monitor disabled"); return
        database.initialize_db(); self._stopping.clear(); self._error_dispatcher=ErrorAlertDispatcher(self); self._error_dispatcher.start(); self._error_handler=_TelegramErrorHandler(self); self._error_handler.setFormatter(logging.Formatter("%(message)s")); logging.getLogger().addHandler(self._error_handler); await self._topics.configure(); await self._register_commands(); self._task=asyncio.create_task(self._poll_updates(),name="telegram-monitor-poll"); logger.info("Telegram monitoring bot started")
    def runtime_status(self):
        task=self._task
        return {"enabled":bool(self.enabled),"polling":bool(task and not task.done()),
                "offset":int(self._offset or 0)}
    async def _register_commands(self):
        # Register the COMPLETE command menu in every supported scope.
        # Previously transfer_live.py updated only the default scope, so
        # all_private_chats still showed a stale menu without /transferlive.
        commands=[
            {"command":"start","description":"فعال‌سازی دریافت گزارش‌ها"},
            {"command":"aboutus","description":"آشنایی با مجموعه ادورتیو و لینک‌ها"},
            {"command":"qa","description":"سؤالات متداول ارسال بار و مدارک"},
            {"command":"stop","description":"توقف دریافت گزارش‌ها"},
            {"command":"status","description":"نمایش وضعیت فعلی سیستم"},
            {"command":"health","description":"بررسی سلامت فعلی سیستم"},
            {"command":"today","description":"نمایش آمار امروز"},
            {"command":"source","description":"نمایش کانال‌ها و گروه‌های تحت کرال"},
            {"command":"transferlive","description":"نمایش آگهی‌های فعال حمل‌ونقل"},
            {"command":"cargoreport","description":"گزارش هفتگی مسیرهای کارگو"},
            {"command":"cargocountries","description":"نمودار آگهی‌ها بر اساس کشور مبدأ"},
            {"command":"cargoorigins","description":"۷ مبدأ پرتقاضای ارسال بار"},
            {"command":"transfercountry","description":"خلاصه مسیرها بر اساس کشور"},
            {"command":"down_errors","description":"Download crawler error log"},
            {"command":"database","description":"Download full SQLite database"},
            {"command":"backoffice","description":"Open private publishing back office"},
        ]
        for scope in ({"type":"default"},{"type":"all_private_chats"}):
            try:
                await self._api("setMyCommands",{"commands":commands,"scope":scope})
            except Exception:
                logger.exception("Failed to register Telegram commands for scope %s",scope)
        logger.info("Telegram monitor command registration attempted for default and private chats")
    async def stop(self):
        self._stopping.set()
        if self._error_handler: logging.getLogger().removeHandler(self._error_handler); self._error_handler=None
        if self._task:
            self._task.cancel()
            try: await self._task
            except asyncio.CancelledError: pass
            self._task=None
        if self._error_dispatcher:
            await self._error_dispatcher.stop()
            self._error_dispatcher=None
    async def _api(self,method,payload=None):
        if method.startswith("send") and isinstance(payload, dict) and "chat_id" in payload and "message_thread_id" not in payload:
            thread = self._topics.target_thread(payload["chat_id"])
            if thread is not None:
                try:
                    return await self._api_raw(method, {**payload, "message_thread_id": thread})
                except TelegramAPIError as exc:
                    if not self._topics.is_invalid_thread(exc):
                        raise
                    try:
                        self._topics.invalidate_thread(payload["chat_id"], thread)
                    except Exception as storage_exc:
                        logger.warning("Topic mapping invalidation failed: %s", storage_exc)
                    logger.warning("Telegram topic %s invalid in chat %s; falling back to main chat",
                                   thread, payload["chat_id"])
        return await self._api_raw(method, payload)

    async def _api_raw(self,method,payload=None):
        from delivery import bot_limits
        if method.startswith(('send', 'edit', 'copy')):
            await bot_limits.wait_turn(self.token, (payload or {}).get('chat_id'))
        async with aiohttp.ClientSession(timeout=TELEGRAM_API_TIMEOUT) as session:
            async with session.post(f"https://api.telegram.org/bot{self.token}/{method}",json=payload or {}) as response:
                data=await response.json(content_type=None)
                if isinstance(data, dict) and data.get('error_code') == 429:
                    bot_limits.note_429(self.token, (data.get('parameters') or {}).get('retry_after', 60))
                if not response.ok or not isinstance(data, dict) or not data.get("ok"):
                    raise _telegram_api_failure(method, response.status, data)
                return data
    async def _send_document(self,chat_id,file_path,caption):
        if not self._is_admin_chat(chat_id): return
        thread = self._topics.target_thread(chat_id)
        try:
            return await self._send_document_raw(chat_id,file_path,caption,thread)
        except TelegramAPIError as exc:
            if thread is None or not self._topics.is_invalid_thread(exc):
                raise
            try:
                self._topics.invalidate_thread(chat_id,thread)
            except Exception as storage_exc:
                logger.warning("Topic mapping invalidation failed: %s", storage_exc)
            logger.warning("Telegram document topic %s invalid for chat %s; using main chat",
                           thread, chat_id)
            return await self._send_document_raw(chat_id,file_path,caption,None)

    async def _send_document_raw(self,chat_id,file_path,caption,topic_id=None):
        if not self._is_admin_chat(chat_id): return
        from delivery import bot_limits
        await bot_limits.wait_turn(self.token, chat_id)
        form=aiohttp.FormData(); file_handle=file_path.open("rb"); form.add_field("chat_id",str(chat_id)); form.add_field("caption",caption); form.add_field("document",file_handle,filename=file_path.name)
        if topic_id is not None:
            form.add_field("message_thread_id",str(topic_id))
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as session:
                async with session.post(f"https://api.telegram.org/bot{self.token}/sendDocument",data=form) as response:
                    data=await response.json(content_type=None)
                    if isinstance(data, dict) and data.get('error_code') == 429:
                        bot_limits.note_429(self.token, (data.get('parameters') or {}).get('retry_after', 60))
                    if not response.ok or not isinstance(data, dict) or not data.get("ok"):
                        raise _telegram_api_failure("sendDocument", response.status, data)
                    return data
        finally: file_handle.close()
    async def _poll_updates(self):
        consecutive_failures = 0
        outage_started_at = None
        outage_alerted = False

        while not self._stopping.is_set():
            try:
                result = await self._api(
                    "getUpdates",
                    {
                        "offset": self._offset,
                        "timeout": POLL_LONG_POLL_SECONDS,
                        "allowed_updates": ["message", "callback_query"],
                    },
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                consecutive_failures += 1
                now = asyncio.get_running_loop().time()
                if outage_started_at is None:
                    outage_started_at = now
                outage_duration = max(0.0, now - outage_started_at)
                retry_delay = min(
                    POLL_RETRY_BASE_SECONDS
                    * (2 ** min(consecutive_failures - 1, 10)),
                    POLL_RETRY_MAX_SECONDS,
                )
                retry_after = getattr(exc, "retry_after", None)
                if isinstance(retry_after, (int, float)) and retry_after > 0:
                    retry_delay = max(
                        retry_delay,
                        min(float(retry_after), POLL_RETRY_AFTER_MAX_SECONDS),
                    )

                retryable = _is_retryable_poll_error(exc)
                should_alert = not retryable or (
                    outage_duration >= POLL_OUTAGE_ALERT_AFTER_SECONDS
                )
                if should_alert and not outage_alerted:
                    if retryable:
                        logger.error(
                            "Telegram monitor polling unavailable for %.1f seconds "
                            "after %d consecutive failures",
                            outage_duration,
                            consecutive_failures,
                            exc_info=(type(exc), exc, exc.__traceback__),
                        )
                    else:
                        logger.error(
                            "Telegram monitor polling failed with a non-retryable error",
                            exc_info=(type(exc), exc, exc.__traceback__),
                        )
                    outage_alerted = True
                else:
                    state = (
                        "temporarily unavailable"
                        if retryable
                        else "still failing"
                    )
                    logger.warning(
                        "Telegram monitor polling %s "
                        "(attempt=%d, outage=%.1fs, retry_in=%.1fs): %s",
                        state,
                        consecutive_failures,
                        outage_duration,
                        retry_delay,
                        exc,
                    )

                await asyncio.sleep(retry_delay)
                continue

            if outage_started_at is not None:
                outage_duration = max(
                    0.0, asyncio.get_running_loop().time() - outage_started_at
                )
                logger.info(
                    "Telegram monitor polling recovered after %.1f seconds "
                    "(%d consecutive failures)",
                    outage_duration,
                    consecutive_failures,
                )
            consecutive_failures = 0
            outage_started_at = None
            outage_alerted = False

            for update in result.get("result", []):
                update_id = (
                    update.get("update_id") if isinstance(update, dict) else None
                )
                if update_id is not None:
                    self._offset = max(self._offset, int(update_id) + 1)
                try:
                    await self._handle_update(update)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception(
                        "Telegram monitor update handling failed update_id=%s",
                        update_id,
                    )
    def _stage_keyboard(self):
        return {"inline_keyboard":[
            [{"text":"⏭️ Skip Crawl","callback_data":"skip:crawl"},{"text":"⏭️ Skip Processing","callback_data":"skip:processing"}],
            [{"text":"⏭️ Skip AI","callback_data":"skip:ai"},{"text":"⏭️ Skip Advertio","callback_data":"skip:advertio"}],
            [{"text":"🔄 Refresh Status","callback_data":"refresh:status"}],
        ]}
    async def _handle_callback(self,callback):
        message = callback.get("message") or {}
        with self._topics.reply_in_thread(message.get("message_thread_id")):
            await self._handle_callback_in_topic(callback)

    async def _handle_callback_in_topic(self,callback):
        callback_id=callback.get("id"); data=str(callback.get("data") or ""); message=callback.get("message") or {}; chat=(message.get("chat") or {}); chat_id=chat.get("id")
        if not self._is_admin_private_chat(chat,callback.get("from")): return
        if callback_id: await self._api("answerCallbackQuery",{"callback_query_id":callback_id})
        if not self._is_subscribed(chat_id):
            await self._send(chat_id,"⛔ You are not subscribed to Telclaw monitoring.\n\nUse /start first."); return
        if data == "refresh:status":
            await self._send(chat_id,await self._build_status_message(),reply_markup=self._stage_keyboard()); return
        if data.startswith("skip:"):
            stage=data.split(":",1)[1]
            if stage not in {"crawl","processing","ai","advertio"}: return
            get_stage_control().request_skip(stage)
            labels={"crawl":"کرال","processing":"پروسس","ai":"هوش مصنوعی","advertio":"Advertio"}
            await self._send(chat_id,f"⏭️ درخواست رد کردن مرحله <b>{labels[stage]}</b> ثبت شد.\n\nمرحله در اولین نقطه امن متوقف می‌شود و Pipeline به مرحله بعد می‌رود.")
    async def _handle_update(self,update):
        if update.get("callback_query"):
            await self._handle_callback(update["callback_query"]); return
        message = update.get("message") or {}
        with self._topics.reply_in_thread(message.get("message_thread_id")):
            await self._handle_message_in_topic(message)

    async def _handle_message_in_topic(self,message):
        chat=message.get("chat") or {}; chat_id=chat.get("id")
        text=(message.get("text") or "").strip().lower()
        command=text.split(maxsplit=1)[0].split("@",1)[0] if text else ""
        # The public directory is the only non-admin command; never expose status or controls.
        if command == "/aboutus" and not is_forwarded(message):
            user=message.get("from")
            if chat.get("type") == "private" and isinstance(chat_id,int) and isinstance(user,dict) and user.get("id") == chat_id:
                await self._send_aboutus(chat_id)
            return
        # Public cargo reports are available ONLY in the requester's own
        # private chat. Admin-only controls remain unchanged.
        user = message.get("from")
        public_private = (
            not is_forwarded(message) and chat.get("type") == "private"
            and isinstance(chat_id, int) and isinstance(user, dict)
            and user.get("id") == chat_id
        )
        if public_private and command == "/qa":
            # Public, read-only Rich Message. Native details expand inside the client;
            # no callbacks or monitoring subscription are needed.
            await self._api("sendRichMessage", {
                "chat_id": chat_id,
                "rich_message": build_qa_rich_message(),
            })
            return
        if public_private and (
            command == "/cargoreport"
            or (command == "/start" and text.split(maxsplit=1)[1:] == ["cargo_weekly"])
        ):
            try:
                from reports.cargo_weekly import send_private_report
                await send_private_report(self, chat_id)
            except Exception:
                logger.exception("[CARGO WEEKLY] private report failed chat=%s", chat_id)
                await self._api("sendMessage", {
                    "chat_id": chat_id,
                    "text": "در حال حاضر نمایش گزارش کارگو امکان‌پذیر نیست. بعداً دوباره امتحان کنید.",
                })
            return
        if public_private and command == "/cargocountries":
            try:
                from reports.cargo_countries import send_country_report
                await send_country_report(self, chat_id)
            except Exception:
                logger.exception("[CARGO COUNTRIES] private widget failed chat=%s", chat_id)
                await self._api("sendMessage", {
                    "chat_id": chat_id,
                    "text": "در حال حاضر نمایش نمودار کشورهای مبدأ امکان‌پذیر نیست. بعداً دوباره امتحان کنید.",
                })
            return
        if public_private and command == "/cargoorigins":
            args = text.split()[1:]
            arg = args[0].translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")) if len(args) == 1 else ""
            if args and arg not in {"7", "15", "30"}:
                await self._api("sendMessage", {
                    "chat_id": chat_id,
                    "text": "بازه معتبر نیست. از /cargoorigins 7، /cargoorigins 15 یا /cargoorigins 30 استفاده کنید.",
                })
                return
            try:
                from reports.cargo_demand_origins import send_demand_report
                await send_demand_report(self, chat_id, days=int(arg) if args else 30)
            except Exception:
                logger.exception("[CARGO ORIGINS] private demand report failed chat=%s", chat_id)
                await self._api("sendMessage", {
                    "chat_id": chat_id,
                    "text": "در حال حاضر گزارش مبدأهای پرتقاضا در دسترس نیست. بعداً دوباره امتحان کنید.",
                })
            return
        if not self._is_admin_private_chat(chat,message.get("from")): return
        if is_forwarded(message):
            # Only authenticated administrators in their private chat can import.
            # Import the ORIGINAL forwarded text, not the admin's identity.
            try:
                result, detail = await asyncio.to_thread(ingest_admin_forward, message)
            except Exception:
                logger.exception("[ADMIN FORWARD IMPORT ERROR] chat_id=%s", chat_id)
                await self._send(chat_id,"❌ Failed to save the forwarded message. Check system logs.")
                return
            if result == "saved":
                await self._send(chat_id,
                    f"✅ Forwarded message saved. Extracted username: <code>{html.escape(detail)}</code>.\n"
                    "Queued for normal processing, classification and AI extraction. "
                    "The username was read from the text, not verified as the Telegram author.")
            elif result == "duplicate":
                await self._send(chat_id,"ℹ️ Forwarded message already imported.")
            else:
                await self._send(chat_id,f"⚠️ Forward not imported: {html.escape(detail)}")
            return
        if command == "/start":
            database.subscribe_monitor_chat(int(chat_id),chat.get("username"),chat.get("first_name"))
            try:
                await self._topics.ensure_for_admin(chat_id)
            except Exception as exc:
                logger.warning("Private topic provisioning failed for admin %s: %s", chat_id, exc)
            await self._send(chat_id,"✅ Telclaw monitoring فعال شد.\nاز این پس خطاها و گزارش‌های سیستم برای شما ارسال می‌شود.\n\nبرای ثبت آگهی، پیام فورواردشدهٔ بیش از ۱۰ کلمه همراه با یوزرنیم صاحب آگهی در متن را به همین ربات ارسال کنید.")
        elif command == "/stop":
            database.unsubscribe_monitor_chat(int(chat_id)); await self._send(chat_id,"⛔ دریافت اعلان خطاها و گزارش‌های Telclaw متوقف شد. برای فعال‌سازی دوباره /start را ارسال کنید.")
        elif command == "/status": await self._send(chat_id,await self._build_status_message(),reply_markup=self._stage_keyboard())
        elif command == "/health": await self._send(chat_id,await self._build_health_message())
        elif command == "/today": await self._send(chat_id,await self._build_today_message())
        elif command == "/source": await self._send_source_chunks(chat_id)
        elif command == "/down_errors": await self._download_errors(chat_id)
        elif command == "/database": await self._download_database(chat_id)
        elif command == "/backoffice":
            if not config.BACKOFFICE_ENABLED:
                await self._send(chat_id,"Back office is not enabled on this server."); return
            try:
                from backoffice_web import issue_link
                url = issue_link(message["from"]["id"])
            except (RuntimeError, PermissionError) as exc:
                logger.error("Back office link unavailable: %s", exc)
                await self._send(chat_id,"Back office link is unavailable; check server configuration."); return
            await self._send(chat_id,f'<a href="{html.escape(url, quote=True)}">Open private back office</a>\\nThis link expires in 1 hour and works once.')
    def _tehran_timestamp(self,value):
        if not value:return "هنوز ثبت نشده"
        try:
            dt=datetime.fromisoformat(str(value).replace("Z","+00:00"))
            if dt.tzinfo is None: dt=dt.replace(tzinfo=ZoneInfo("UTC"))
            return dt.astimezone(TEHRAN_TZ).strftime("%Y-%m-%d %H:%M:%S")
        except (TypeError,ValueError): return str(value)
    @staticmethod
    def _is_admin_chat(chat_id):
        try: return int(chat_id) in ADMIN_USER_IDS
        except (TypeError, ValueError): return False
    @classmethod
    def _is_admin_private_chat(cls,chat,user):
        if not isinstance(chat,dict) or not isinstance(user,dict): return False
        return chat.get("type") == "private" and cls._is_admin_chat(user.get("id")) and chat.get("id") == user.get("id")
    def _is_subscribed(self,chat_id):
        return self._is_admin_chat(chat_id) and any(int(s["chat_id"])==int(chat_id) for s in database.get_monitor_subscribers())
    async def _send_aboutus(self,chat_id):
        # Intentionally public, unlike _send() which must remain admin-only.
        await self._api("sendMessage",{
            "chat_id":chat_id,
            "text":build_aboutus_message(),
            "parse_mode":"HTML",
            "disable_web_page_preview":True,
            "reply_markup":aboutus_keyboard(),
        })

    async def _download_errors(self,chat_id):
        if not self._is_subscribed(chat_id): await self._send(chat_id,"⛔ You are not subscribed to Telclaw monitoring.\n\nUse /start first."); return
        log_path=CRAWLER_ERRORS_LOG
        try:
            if not log_path.exists() or not log_path.is_file(): await self._send(chat_id,"❌ crawler_errors.log not found."); return
            size=log_path.stat().st_size
            if size==0: await self._send(chat_id,"⚠️ crawler_errors.log is empty."); return
            if size>TELEGRAM_MAX_DOCUMENT_BYTES:
                await self._send(chat_id,"❌ <b>crawler_errors.log is too large to send via Telegram.</b>\n\n" f"File size: {size/(1024*1024):.2f} MB"); return
            timestamp=self._tehran_timestamp(datetime.now(ZoneInfo("UTC")).isoformat())
            await self._send_document(chat_id,log_path,"📝 Telclaw crawler error log\n" f"🕐 Generated: {timestamp} Tehran")
        except Exception:
            logger.exception("Failed to send crawler_errors.log to chat %s",chat_id); await self._send(chat_id,"❌ Failed to send crawler_errors.log.")

    async def _download_database(self,chat_id):
        if not self._is_subscribed(chat_id): await self._send(chat_id,"⛔ You are not subscribed to Telclaw monitoring.\n\nUse /start first."); return
        db_path=Path(config.DB_NAME)
        try:
            if not db_path.is_absolute(): db_path=PROJECT_ROOT / db_path
            db_path=db_path.resolve()
            if not db_path.exists() or not db_path.is_file(): await self._send(chat_id,"❌ Database file not found."); return
            if db_path.stat().st_size==0: await self._send(chat_id,"⚠️ Database file is empty."); return
            timestamp=self._tehran_timestamp(datetime.now(ZoneInfo("UTC")).isoformat())
            # A live SQLite file may not contain committed WAL data. Back up first.
            with tempfile.TemporaryDirectory(prefix="telclaw-db-",dir=db_path.parent) as temp_dir:
                snapshot_path=Path(temp_dir) / db_path.name
                await asyncio.to_thread(_snapshot_sqlite_database,db_path,snapshot_path)
                snapshot_size=snapshot_path.stat().st_size
                if snapshot_size<=TELEGRAM_DATABASE_PART_BYTES:
                    await self._send_document(chat_id,snapshot_path,"🗄 Telclaw SQLite database\n" f"🕐 Generated: {timestamp} Tehran")
                    return
                part_count=(snapshot_size+TELEGRAM_DATABASE_PART_BYTES-1)//TELEGRAM_DATABASE_PART_BYTES
                digits=max(3,len(str(part_count)))
                for part_number in range(1,part_count+1):
                    part_path=Path(temp_dir) / f"{db_path.name}.part{part_number:0{digits}d}"
                    await asyncio.to_thread(
                        _write_database_part,snapshot_path,part_path,
                        (part_number-1)*TELEGRAM_DATABASE_PART_BYTES,TELEGRAM_DATABASE_PART_BYTES,
                    )
                    try:
                        await self._send_document(
                            chat_id,part_path,
                            f"🗄 Telclaw database — part {part_number}/{part_count}\n"
                            f"🕐 Generated: {timestamp} Tehran",
                        )
                    finally:
                        part_path.unlink(missing_ok=True)
                await self._send(
                    chat_id,
                    f"✅ All {part_count} database parts sent. Join the .part files in numeric order "
                    f"to restore <code>{html.escape(db_path.name)}</code> (no decompression needed).",
                )
        except Exception:
            logger.exception("Failed to send database to chat %s",chat_id); await self._send(chat_id,"❌ Failed to send database file.")

    async def _build_status_message(self):
        status=database.get_pipeline_status(); last=status.get("last_crawl")
        return ("📊 <b>Telclaw Current Status</b>\n\n" f"🟢 <b>System:</b> {html.escape(str(status['system']))}\n" f"📥 <b>Collected:</b> {status['collected']}\n" f"⚙️ <b>Processing pending:</b> {status['processing_pending']}\n" f"⚙️ <b>Processing failed:</b> {status['processing_failed']}\n" f"🏷️ <b>Classification pending:</b> {status['classification_pending']}\n" f"🏷️ <b>Classification failed:</b> {status['classification_failed']}\n" f"🤖 <b>AI pending:</b> {status['ai_pending']}\n" f"🤖 <b>AI failed:</b> {status['ai_failed']}\n" f"📤 <b>Advertio pending:</b> {status['advertio_pending']}\n" f"📤 <b>Advertio failed:</b> {status['advertio_failed']}\n" f"📦 <b>Total messages:</b> {status['total_messages']}\n" f"📡 <b>Channels:</b> {status['channels']}\n" f"👥 <b>Active subscribers:</b> {status['subscribers']}\n" f"📥 <b>Last crawl:</b> {html.escape(self._tehran_timestamp(last)) + ' Tehran' if last else 'Not recorded'}")
    async def _build_health_message(self):
        health=database.get_pipeline_health(); icon=lambda state:{"HEALTHY":"🟢","WARNING":"🟡","CRITICAL":"🔴","DISABLED":"⚪"}.get(state,"⚪")
        lines=["🏥 <b>TELCLAW SYSTEM HEALTH</b>","",f"📥 <b>Crawler activity:</b> {icon(health['crawler'])} {health['crawler']}",f"⚙️ <b>Processing:</b> {icon(health['processing'])} {health['processing']}",f"🏷️ <b>Classification:</b> {icon(health['classification'])} {health['classification']}",f"🤖 <b>AI:</b> {icon(health['ai'])} {health['ai']}",f"📤 <b>Advertio:</b> {icon(health['advertio'])} {health['advertio']}",f"🗄 <b>Database:</b> {icon(health['database'])} {health['database']}","",f"📥 <b>Last crawl:</b> {html.escape(self._tehran_timestamp(health['last_crawl'])) + ' Tehran' if health['last_crawl'] else 'Not recorded'}",f"⚙️ <b>Last processing:</b> {html.escape(self._tehran_timestamp(health['last_processing'])) + ' Tehran' if health['last_processing'] else 'Not recorded'}",f"🤖 <b>Last AI:</b> {html.escape(self._tehran_timestamp(health['last_ai'])) + ' Tehran' if health['last_ai'] else 'Not recorded'}",f"📤 <b>Last Advertio:</b> {html.escape(self._tehran_timestamp(health['last_advertio'])) + ' Tehran' if health['last_advertio'] else 'Not recorded'}","",f"📦 <b>Pipeline backlog (unique messages):</b> {health['backlog']}",f"🚨 <b>Failed items (unique messages):</b> {health['failed']}"]
        lines.extend(["",f"🏷️ <b>Last classification:</b> {html.escape(self._tehran_timestamp(health['last_classification']))} Tehran" if health['last_classification'] else "🏷️ <b>Last classification:</b> Not recorded",f"⚙️ <b>Processing pending / failed:</b> {health['processing_pending']} / {health['processing_failed']}",f"🏷️ <b>Classification eligible / failed:</b> {health['classification_pending']} / {health['classification_failed']}",f"🤖 <b>AI pending / failed:</b> {health['ai_pending']} / {health['ai_failed']}",f"📤 <b>Advertio eligible / failed:</b> {health['advertio_pending']} / {health['advertio_failed']}"]) 
        lines.extend(["", "ℹ️ <b>Counts:</b> Pending/eligible = current queue; failed = stored failure states (including historical records)."])
        if health['warning']: lines.extend(["",f"⚠️ <b>Warning:</b> {html.escape(health['warning'])}"])
        return "\n".join(lines)
    async def _build_today_message(self):
        today=datetime.now(TEHRAN_TZ).date().isoformat(); conn=database.get_connection()
        try:
            row=conn.execute("""SELECT COUNT(*) crawled,SUM(CASE WHEN collection_status='collected' THEN 1 ELSE 0 END) new_messages,SUM(CASE WHEN processing_status='processed' THEN 1 ELSE 0 END) processed,SUM(CASE WHEN ai_status='processed' THEN 1 ELSE 0 END) ai_processed,SUM(CASE WHEN ai_status='failed' THEN 1 ELSE 0 END) ai_failed,SUM(CASE WHEN advertio_status='sent' THEN 1 ELSE 0 END) advertio_sent,SUM(CASE WHEN advertio_status='failed' THEN 1 ELSE 0 END) advertio_failed FROM messages WHERE date LIKE ?""",(today+"%",)).fetchone()
            def n(key): return int(row[key] or 0)
            return ("📊 <b>TODAY</b>\n\n" f"📥 <b>Crawled:</b> {n('crawled'):,}\n" f"🆕 <b>New messages:</b> {n('new_messages'):,}\n" f"⚙️ <b>Processed:</b> {n('processed'):,}\n" f"🤖 <b>AI processed:</b> {n('ai_processed'):,}\n" f"❌ <b>AI failed:</b> {n('ai_failed'):,}\n" f"📤 <b>Advertio sent:</b> {n('advertio_sent'):,}\n" f"🚨 <b>Advertio failed:</b> {n('advertio_failed'):,}\n\n" f"🕐 <b>Tehran date:</b> {today}")
        finally: conn.close()
    async def _send_source_chunks(self, chat_id):
        """Send an attractive, safe HTML source directory in complete pages."""
        try:
            with open(config.CHANNELS_JSON, "r", encoding="utf-8") as handle:
                source_data = json.load(handle)
            pages = format_source_messages(source_data)
        except (OSError, ValueError, TypeError) as exc:
            logger.error("Unable to render configured Telegram sources: %s", exc)
            await self._send(
                chat_id,
                "❌ <b>Source file error</b>\n"
                f"<pre>{html.escape(str(exc))}</pre>",
            )
            return

        for page in pages:
            await self._send(chat_id, page)

    async def _send(self,chat_id,text,reply_markup=None):
        if not self._is_admin_chat(chat_id): return
        payload={"chat_id":chat_id,"text":text,"parse_mode":"HTML","disable_web_page_preview":True}
        if reply_markup is not None: payload["reply_markup"]=reply_markup
        await self._api("sendMessage",payload)
    async def broadcast_transfer_live(self):
        """Send the existing /transferlive report once to every active subscriber."""
        if not self.enabled:
            return

        from monitoring.transfer_live import _send_transfer_live

        for subscriber in database.get_monitor_subscribers():
            chat_id = subscriber.get("chat_id")
            if not self._is_admin_chat(chat_id):
                continue
            try:
                await _send_transfer_live(self, int(chat_id))
            except Exception:
                logger.exception(
                    "Automatic transfer-live delivery failed for subscriber %s",
                    chat_id,
                )

    async def broadcast(self,text):
        if not self.enabled:return
        for subscriber in database.get_monitor_subscribers():
            if not self._is_admin_chat(subscriber.get("chat_id")): continue
            try: await self._send(int(subscriber["chat_id"]),text)
            except Exception: logger.warning("Telegram monitor delivery failed for subscriber %s",subscriber["chat_id"])
    async def broadcast_admin_errors(self, text):
        """Send errors to every allowlisted admin unless they explicitly /stop.

        General pipeline reports keep their existing /start subscription behavior.
        Telegram may reject delivery if an admin has never opened the bot.
        """
        if not self.enabled:
            return
        disabled = database.get_monitor_alert_opt_outs()
        for admin_id in sorted(ADMIN_USER_IDS - disabled):
            try:
                await self._send(admin_id, text)
            except Exception:
                # Do not recursively report failures inside the notifier.
                logger.warning("Telegram admin error alert failed for admin %s", admin_id)

    @staticmethod
    def _split_original_message(text, max_utf16_units=3500):
        """Split source text safely below Telegram's UTF-16 message limit."""
        chunks = []
        current = []
        current_units = 0
        for character in text:
            units = 2 if ord(character) > 0xFFFF else 1
            if current and current_units + units > max_utf16_units:
                chunks.append("".join(current))
                current = []
                current_units = 0
            current.append(character)
            current_units += units
        if current:
            chunks.append("".join(current))
        return chunks

    async def _broadcast_original_message(self, context):
        original_text = context.get("original_message_text")
        if not isinstance(original_text, str) or not original_text:
            return

        chunks = self._split_original_message(original_text)
        channel = str(context.get("original_channel_username") or "").strip()
        message_id = str(context.get("original_message_id") or "").strip()
        message_link = build_telegram_message_link(
            channel, message_id,
            channel_id=context.get("original_channel_id"),
            stored_link=context.get("original_message_link"),
        )
        metadata = []
        if channel:
            metadata.append(
                f"📡 <b>Channel:</b> @{html.escape(channel.lstrip('@'))}"
            )
        if message_id:
            metadata.append(f"🆔 <b>Message ID:</b> {html.escape(message_id)}")
        if message_link:
            metadata.append(
                f'🔗 <b>Message Link:</b> <a href="{html.escape(message_link, quote=True)}">'
                "View Original Message</a>"
            )

        for index, chunk in enumerate(chunks, start=1):
            title = "📝 <b>Original Telegram Message</b>"
            if len(chunks) > 1:
                title += f" ({index}/{len(chunks)})"
            lines = [title, *metadata, "", f"<pre>{html.escape(chunk)}</pre>"]
            await self.broadcast_admin_errors("\n".join(lines))

    async def error(self,level,source,message,context=None):
        is_warning = str(level).upper() == "WARNING"
        kind = "warning" if is_warning else "error"
        heading = "⚠️ Telclaw System Warning" if is_warning else "🚨 Telclaw System Error"
        try:
            database.record_system_activity(kind,level,source,str(message)[:4000])
        except Exception:
            logger.exception(
                "Failed to persist system alert activity",
                extra={"skip_telegram_alert": True},
            )
        alert = (
            f"<b>{heading}</b>\n\n"
            f"<b>Level:</b> {html.escape(level)}\n"
            f"<b>Source:</b> {html.escape(source)}\n"
            f"<b>Time:</b> {self._tehran_timestamp(datetime.utcnow().isoformat())} Tehran\n\n"
            f"<pre>{html.escape(message[:3500])}</pre>"
        )
        with self._topics.route("warning" if is_warning else "error"):
            await self.broadcast_admin_errors(alert)
            if context:
                await self._broadcast_original_message(context)
    async def report(self, kind, stats):
        """Persist and broadcast an operational report as a native Telegram Rich Message."""
        try:
            database.record_system_activity(
                kind, "INFO", "telegram_monitor", f"{kind} report", stats
            )
        except Exception:
            logger.exception("Failed to persist %s report activity", kind)

        titles = {
            "crawl": "📥 گزارش کرال کانال",
            "processing": "⚙️ گزارش پردازش پیام‌ها",
            "classification": "🏷️ گزارش دسته‌بندی هوش مصنوعی",
            "ai": "🤖 گزارش استخراج اطلاعات با هوش مصنوعی",
            "advertio": "📤 گزارش ارسال به Advertio",
            "advertio_cargo": "📦 گزارش ارسال کارگو به Advertio",
            "advertio_jobs": "💼 گزارش ارسال فرصت‌های شغلی به Advertio",
            "advertio_deletions": "🗑️ گزارش حذف آگهی‌های Advertio",
        }
        title = titles.get(kind, f"📊 گزارش {str(kind).replace('_', ' ')}")
        generated_at = self._tehran_timestamp(datetime.utcnow().isoformat())

        field_labels = {
            "channel": "کانال",
            "saved": "پیام‌های ذخیره‌شده",
            "media_saved": "رسانه‌های ذخیره‌شده",
            "media_failed": "خطاهای دریافت رسانه",
            "filtered": "پیام‌های فیلترشده",
            "bot_skipped": "پیام‌های ربات",
            "no_username": "بدون نام کاربری",
            "weak_text": "متن ناکافی",
            "from_date": "از تاریخ",
            "to_date": "تا تاریخ",
            "found": "یافت‌شده",
            "processed": "پردازش‌شده",
            "failed": "ناموفق",
            "skipped": "ردشده",
            "stopped": "متوقف‌شده",
            "status": "وضعیت",
            "remaining": "باقی‌مانده",
            "disabled": "غیرفعال",
            "sent": "ارسال‌شده",
            "already_existed": "از قبل موجود",
            "rejected": "ردشده",
        }
        value_labels = {
            "completed": "تکمیل شد",
            "failed": "ناموفق",
            "stopped": "متوقف شد",
            "disabled": "غیرفعال",
            "enabled": "فعال",
            "pending": "در انتظار",
            "waiting": "در صف انتظار",
            "processing": "در حال پردازش",
            "retry": "نیازمند تلاش مجدد",
            "partial": "ناقص",
        }

        rows = []
        for key, value in (stats or {}).items():
            key_text = str(key)
            label = field_labels.get(
                key_text,
                key_text.replace("_", " ").strip().capitalize(),
            )
            if isinstance(value, (dict, list, tuple)):
                value = json.dumps(value, ensure_ascii=False, default=str)
            if value is None:
                value = "—"
            elif isinstance(value, bool):
                value = "بله" if value else "خیر"
            elif isinstance(value, str):
                value = value_labels.get(value.casefold(), value)
            value_text = str(value)
            if len(value_text) > 1500:
                value_text = value_text[:1497] + "..."
            rows.append(
                "<tr>"
                f"<td>{html.escape(label)}</td>"
                f"<td><b>{html.escape(value_text)}</b></td>"
                "</tr>"
            )

        if rows:
            details = (
                "<table bordered striped compact>"
                "<tr><th>شاخص</th><th>مقدار</th></tr>"
                + "".join(rows)
                + "</table>"
            )
        else:
            details = "<p>برای این مرحله جزئیاتی ثبت نشده است.</p>"

        rich_message = {
            "html": (
                f"<h1>{html.escape(title)}</h1>"
                f"<p>🕐 <b>زمان گزارش:</b> {html.escape(generated_at)} تهران</p>"
                "<hr/>"
                + details
            ),
            "is_rtl": True,
            "skip_entity_detection": False,
        }

        if not self.enabled:
            return

        for subscriber in database.get_monitor_subscribers():
            chat_id = subscriber.get("chat_id")
            if not self._is_admin_chat(chat_id):
                continue
            try:
                await self._api(
                    "sendRichMessage",
                    {
                        "chat_id": int(chat_id),
                        "rich_message": rich_message,
                    },
                )
            except Exception:
                logger.warning(
                    "Telegram rich report delivery failed for subscriber %s",
                    chat_id,
                    exc_info=True,
                )
_monitor=None
def get_telegram_monitor():
    global _monitor
    if _monitor is None:_monitor=TelegramMonitor()
    return _monitor
