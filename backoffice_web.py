"""Private rule back office, served directly or behind a proxy."""
from backoffice_operations_ui import OPERATIONS_CSS, OPERATIONS_JS
import hashlib
import csv
import io
import re
import html
import ipaddress
import json
import secrets
import sqlite3
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode, urlparse

from aiohttp import web
import aiohttp

import config
import backoffice_data
from backoffice_layout import SHARED_STYLE, page_header
from backoffice_import import import_page, import_template, import_upload
import backoffice_settings
from reports import active_flights_settings
import backoffice_ai_providers
from backoffice_ai_providers_ui import render as render_ai_provider_status
from storage import data_normalizer
import backoffice_health
from backoffice_assistant import ANALYST_KEY, assistant_page, assistant_ask
from ai.database_analyst import DatabaseAnalyst
from backoffice_operations import BackofficeOperations
from backoffice_cargo_page import cargo_page, cargo_send
import routing_rules
from delivery.telegram_transfer_publisher import TelegramTransferPublisher, TransferTelegramPublishError
from routed_publisher import RoutedPublisher
from monitoring.telegram_monitor import ADMIN_USER_IDS, get_telegram_monitor
from storage.database import get_connection


def _now():
    return datetime.now(timezone.utc)


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def initialize_auth():
    conn = get_connection()
    try:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS backoffice_links (
            token_hash TEXT PRIMARY KEY, admin_id INTEGER NOT NULL,
            expires_at TEXT NOT NULL, used_at TEXT
        );
        CREATE TABLE IF NOT EXISTS backoffice_sessions (
            token_hash TEXT PRIMARY KEY, admin_id INTEGER NOT NULL,
            csrf TEXT NOT NULL, expires_at TEXT NOT NULL
        );
        """)
        conn.commit()
    finally:
        conn.close()


def public_origin():
    """Return the external origin, optionally adding its public proxy port."""
    base = config.BACKOFFICE_PUBLIC_URL.rstrip("/")
    parsed = urlparse(base)
    try:
        port = parsed.port
    except ValueError as exc:
        raise RuntimeError("Invalid back office public URL port") from exc
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password
            or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
        raise RuntimeError("TELCLAW_BACKOFFICE_PUBLIC_URL must be an HTTP IP or HTTPS origin")
    public_port = config.BACKOFFICE_PUBLIC_PORT
    if parsed.scheme == "http":
        try:
            ipaddress.ip_address(parsed.hostname)
        except ValueError as exc:
            raise RuntimeError("Direct HTTP back office requires an IP address") from exc
        if (public_port or port != config.BACKOFFICE_PORT
                or config.BACKOFFICE_HOST not in {"0.0.0.0", "::", parsed.hostname}
                or config.BACKOFFICE_TLS_CERT or config.BACKOFFICE_TLS_KEY):
            raise RuntimeError("Direct HTTP requires the same public and local port, a public bind address, and no TLS certificate")
    if public_port:
        if port and port != public_port:
            raise RuntimeError("Public URL port conflicts with TELCLAW_BACKOFFICE_PUBLIC_PORT")
        hostname = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        base = f"{parsed.scheme}://{hostname}:{public_port}"
    return base


def issue_link(admin_id):
    """Issue a one-hour, single-use link only to approved Telegram admins."""
    if int(admin_id) not in ADMIN_USER_IDS:
        raise PermissionError("Not an admin")
    base = public_origin()
    initialize_auth()
    token = secrets.token_urlsafe(32)
    conn = get_connection()
    try:
        conn.execute("DELETE FROM backoffice_links WHERE expires_at < ? OR used_at IS NOT NULL",
                     (_now().isoformat(),))
        conn.execute("INSERT INTO backoffice_links VALUES(?,?,?,NULL)",
                     (_digest(token), int(admin_id), (_now() + timedelta(hours=1)).isoformat()))
        conn.commit()
    finally:
        conn.close()
    return f"{base}/login?token={token}"


def _session(request):
    token = request.cookies.get("telclaw_admin", "")
    if not token:
        return None
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM backoffice_sessions WHERE token_hash=? AND expires_at>?",
                           (_digest(token), _now().isoformat())).fetchone()
        return dict(row) if row and row["admin_id"] in ADMIN_USER_IDS else None
    finally:
        conn.close()


@web.middleware
async def _security(request, handler):
    request["csp_nonce"] = secrets.token_urlsafe(16)
    try:
        if request.path not in {"/login", "/api/v1/messages"}:
            session = _session(request)
            if not session:
                raise web.HTTPUnauthorized(text="Open a new back-office link from the Telegram bot")
            request["session"] = session
            if request.method == "POST":
                if config.MESSAGE_MANAGER_ENABLED and request.path == "/message-manager/media":
                    # Only this authenticated upload endpoint consumes a bounded stream.
                    # Do not let request.post() spool an enlarged multipart body first.
                    supplied_csrf = request.headers.get("X-CSRF-Token", "")
                else:
                    form = await request.post()
                    supplied_csrf = str(form.get("csrf", ""))
                if not secrets.compare_digest(supplied_csrf, session["csrf"]):
                    raise web.HTTPForbidden(text="Invalid form token")
        response = await handler(request)
    except web.HTTPException as exc:
        response = exc
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = ("default-src 'none'; connect-src 'self'; style-src 'unsafe-inline'; "
        f"img-src 'self'; media-src 'self'; script-src 'nonce-{request['csp_nonce']}'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
    return response


async def login(request):
    token = request.query.get("token", "")
    if len(token) < 32:
        raise web.HTTPForbidden(text="Invalid or expired link")
    initialize_auth()
    conn = get_connection()
    try:
        # Atomic consumption prevents a link from being redeemed twice.
        cursor = conn.execute("""UPDATE backoffice_links SET used_at=? WHERE token_hash=?
            AND used_at IS NULL AND expires_at>?""",
            (_now().isoformat(), _digest(token), _now().isoformat()))
        if cursor.rowcount != 1:
            conn.rollback()
            raise web.HTTPForbidden(text="Invalid or expired link")
        row = conn.execute("SELECT admin_id FROM backoffice_links WHERE token_hash=?",
                           (_digest(token),)).fetchone()
        if row["admin_id"] not in ADMIN_USER_IDS:
            conn.rollback()
            raise web.HTTPForbidden(text="Admin access revoked")
        session_token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        conn.execute("INSERT INTO backoffice_sessions VALUES(?,?,?,?)",
                     (_digest(session_token), row["admin_id"], csrf,
                      (_now() + timedelta(hours=12)).isoformat()))
        conn.commit()
    finally:
        conn.close()
    response = web.HTTPSeeOther("/")
    response.set_cookie("telclaw_admin", session_token, httponly=True,
                        secure=urlparse(public_origin()).scheme == "https",
                        samesite="Strict", max_age=43200, path="/")
    raise response


def _format_bytes(value):
    if value is None:
        return "—"
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return "—"


def _format_duration(seconds):
    total = max(0, int(seconds or 0))
    days, total = divmod(total, 86400)
    hours, total = divmod(total, 3600)
    minutes, seconds = divmod(total, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m {seconds}s"


def _escape(value):
    return html.escape(str(value or ""), quote=True)


def _select(name, values, selected):
    return f'<select name="{name}">' + "".join(
        f'<option value="{_escape(v)}" {"selected" if str(v)==str(selected) else ""}>{_escape(v)}</option>'
        for v in values) + "</select>"


def _publishing_diagnostics_html(target, assigned_rules):
    """Render on-demand publishing diagnostics without requiring shell/SQL access."""
    cycle_limit = 50
    queue_error = None
    try:
        rule_queue = routing_rules.pending(cycle_limit)
    except Exception as exc:
        rule_queue = []
        queue_error = f"{exc.__class__.__name__}: {exc}"

    rule_queue_used = len(rule_queue)
    target_rule_queue = sum(
        1 for _, rule in rule_queue if int(rule["target_id"]) == int(target["id"])
    )
    automatic_rules = sum(
        1 for rule in assigned_rules
        if rule.get("enabled") and rule.get("delivery_mode") == "auto"
    )

    conn = get_connection()
    try:
        delivery_counts = {
            row["status"]: int(row["count"])
            for row in conn.execute(
                """SELECT status, COUNT(*) AS count
                     FROM publishing_deliveries
                    WHERE target_id=?
                    GROUP BY status
                    ORDER BY status""",
                (int(target["id"]),),
            ).fetchall()
        }
        last_delivery = conn.execute(
            "SELECT MAX(updated_at) AS updated_at FROM publishing_deliveries WHERE target_id=?",
            (int(target["id"]),),
        ).fetchone()["updated_at"]
    finally:
        conn.close()

    try:
        rate_limited = routing_rules.is_rate_limited()
    except Exception:
        rate_limited = False

    cards = [
        ("Target", "enabled" if target.get("enabled") else "disabled"),
        ("Connection", target.get("connection_status") or "unknown"),
        ("Automatic rules", automatic_rules),
        ("Rule queue for target", target_rule_queue),
        ("Rule queue slots used", f"{rule_queue_used}/{cycle_limit}" if not queue_error else "unavailable"),
        ("Bot rate limit", "active" if rate_limited else "clear"),
    ]
    card_html = "".join(
        f'<div class="diag-card"><span>{_escape(label)}</span><strong>{_escape(value)}</strong></div>'
        for label, value in cards
    )

    status_rows = "".join(
        f"<tr><td>{_escape(status)}</td><td>{count:,}</td></tr>"
        for status, count in delivery_counts.items()
    ) or '<tr><td colspan="2">No delivery records.</td></tr>'

    notes = []
    if queue_error:
        notes.append(
            f'<p class="diag-warning"><strong>Rule queue check failed:</strong> {_escape(queue_error)}</p>'
        )
    if not target.get("enabled"):
        notes.append('<p class="diag-warning">This destination is disabled.</p>')
    if target.get("connection_status") == "disconnected":
        notes.append('<p class="diag-warning">Telegram connection is marked disconnected.</p>')
    if rate_limited:
        notes.append('<p class="diag-warning">Telegram bot rate limiting is currently active.</p>')
    if automatic_rules == 0 and target.get("chat_id") != RoutedPublisher.ADVERTIO_CARGO_CHAT_ID:
        notes.append('<p class="diag-warning">No enabled automatic rule currently feeds this destination.</p>')

    legacy_html = ""
    if target.get("chat_id") == RoutedPublisher.ADVERTIO_CARGO_CHAT_ID:
        try:
            legacy = RoutedPublisher.koolbar_diagnostics(limit=50)
            eligible_count = int(legacy["eligible_count"])
            legacy_slots = None
            if not queue_error:
                # Publisher scheduling alternates managed rules and legacy
                # Koolbar while both have work. With a full normal queue this
                # guarantees half of an even-sized cycle to Advertio Cargo.
                normal_share = min(rule_queue_used, (cycle_limit + 1) // 2)
                legacy_slots = cycle_limit - normal_share
                if eligible_count > legacy_slots:
                    notes.append(
                        f'<p class="diag-warning"><strong>Advertio Cargo backlog exceeds one cycle:</strong> '
                        f'{eligible_count:,} legacy candidate(s) are eligible and the current fair-share '
                        f'capacity is {legacy_slots:,} slot(s). Remaining candidates continue next cycle.</p>'
                    )
            notes.append(
                '<p class="diag-info">Advertio Cargo uses the hard-coded transfer path and does not require '
                'a Back Office publishing rule. Fair queue scheduling prevents managed rules from consuming '
                'all publisher slots before Advertio Cargo is considered.</p>'
            )

            legacy_cards = [
                ("Legacy eligible now", eligible_count),
                ("Legacy fair-share capacity", legacy_slots if legacy_slots is not None else "unavailable"),
                ("Eligibility date", legacy.get("today") or "—"),
                ("Recent transfer rows inspected", len(legacy.get("rows") or [])),
            ]
            legacy_card_html = "".join(
                f'<div class="diag-card"><span>{_escape(label)}</span><strong>{_escape(value)}</strong></div>'
                for label, value in legacy_cards
            )
            legacy_rows = []
            for item in legacy.get("rows") or []:
                route = f"{item.get('origin_city') or '—'} → {item.get('destination_city') or '—'}"
                stage = (
                    f"processing={_escape(item.get('processing_status') or '—')}<br>"
                    f"ai={_escape(item.get('ai_status') or '—')}<br>"
                    f"category={_escape(item.get('ai_category') or '—')}"
                )
                delivery = _escape(item.get("delivery_status") or "none")
                if item.get("delivery_error"):
                    delivery += f"<br><span class=\"hint\">{_escape(item.get('delivery_error'))}</span>"
                blockers = "; ".join(item.get("blockers") or []) or "—"
                eligibility = (
                    '<span class="badge connected">eligible</span>'
                    if item.get("eligible")
                    else '<span class="badge disconnected">blocked</span>'
                )
                legacy_rows.append(
                    f"""<tr><td>#{int(item['message_row_id'])}<br><span class="hint">Telegram source:
                    {_escape(item.get('telegram_source_id') or '—')}</span></td>
                    <td>{_escape(item.get('channel_username') or '—')}</td>
                    <td>{_escape(route)}</td><td>{_escape(item.get('departure_date') or '—')}</td>
                    <td>{stage}</td><td>{delivery}</td><td>{eligibility}</td><td>{_escape(blockers)}</td></tr>"""
                )
            legacy_html = f"""
            <h4>Advertio Cargo eligibility</h4>
            <div class="diag-grid">{legacy_card_html}</div>
            <p class="hint">The table below applies the same gates used by the Advertio Cargo publisher to the
            50 most recent transfer rows. “Legacy eligible now” is counted across the full database.</p>
            <div class="scroll"><table><thead><tr><th>Message</th><th>Source</th><th>Route</th>
            <th>Departure</th><th>Pipeline</th><th>Delivery state</th><th>Result</th><th>Blocking reason</th>
            </tr></thead><tbody>{''.join(legacy_rows) or '<tr><td colspan="8">No transfer rows found.</td></tr>'}
            </tbody></table></div>"""
        except Exception as exc:
            legacy_html = (
                '<p class="diag-danger"><strong>Advertio Cargo diagnostics failed:</strong> '
                f'{_escape(f"{exc.__class__.__name__}: {exc}")}</p>'
            )

    return f"""<details class="subsection diagnostics" open><summary>Publishing diagnostics</summary>
        <p class="hint">Read-only operational checks generated from the live SQLite publishing state.
        Refresh this section after new messages or delivery attempts.</p>
        <div class="diag-grid">{card_html}</div>
        {''.join(notes)}
        <p class="hint">Last delivery state update: {_escape(last_delivery or 'never')}</p>
        <div class="diag-status"><h4>Delivery states</h4><table><thead><tr><th>Status</th><th>Count</th></tr></thead>
        <tbody>{status_rows}</tbody></table></div>
        {legacy_html}
        </details>"""


async def index(request):
    csrf = _escape(request["session"]["csrf"])
    overview = backoffice_health.snapshot()["overview"]
    provider_rows = "".join(
        f'<span class="provider-status"><strong>{_escape(item["name"].title())}</strong> '
        f'<span class="badge {"connected" if item["status"] == "READY" else "disconnected"}">'
        f'{_escape(item["status"])}</span> '
        f'<span class="hint">priority #{int(item["priority"])} · {int(item["credential_count"])} credential(s)</span></span>'
        for item in overview["providers"]
    ) or '<span class="hint">No AI providers configured.</span>'
    system = backoffice_health.snapshot()["system"]
    targets, rules = routing_rules.list_targets(), routing_rules.list_rules()
    # These are whole-database counts, independent of the latest-30 history.
    delivery_counts_by_target = routing_rules.delivery_status_counts()
    diagnostics_target = str(getattr(request, 'query', {}).get('diagnostics', ''))
    rows = []
    for target in targets:
        assigned = [rule for rule in rules if rule["target_id"] == target["id"]]
        rule_rows = "".join(_rule_panel(rule, target, csrf, request) for rule in assigned)
        history = routing_rules.recent_deliveries(30, target['id'])
        totals = delivery_counts_by_target.get(int(target["id"]), {})
        statuses = totals.get("combined", {})
        status_summary = "".join(
            f'<span class="delivery-stat delivery-stat-{status}">'
            f'<span>{label}</span> <strong>{statuses.get(status, 0):,}</strong></span>'
            for status, label in (
                ("sent", "Sent"), ("failed", "Failed"), ("retry", "Retry"),
                ("uncertain", "Uncertain"), ("rejected", "Rejected"),
            )
        )
        if statuses.get("sending", 0):
            status_summary += (
                '<span class="delivery-stat"><span>Sending</span> '
                f'<strong>{statuses["sending"]:,}</strong></span>'
            )
        history_rows = ''.join(f'''<tr><td>#{item['message_id']}</td>
            <td>{_escape(item.get('delivery_kind') or 'original')}</td><td>{_escape(item['status'])}</td>
            <td>{_escape(item['telegram_message_id'] or '—')}</td><td>{_escape(item['updated_at'])}</td>
            <td>{_escape(item['error'])}</td><td>'''
            + (f'''<form method="post" action="/retry"><input type="hidden" name="csrf" value="{csrf}">
            <input type="hidden" name="message_id" value="{item['message_id']}">
            <input type="hidden" name="target_id" value="{target['id']}"><button
            {'data-confirm="Telegram may already have posted this ad. Check the channel before retrying."' if item['status']=='uncertain' else ''}
            >{'Review and retry' if item['status']=='uncertain' else 'Retry'}</button></form>'''
            if item.get('delivery_kind') == 'original' and item['status'] in {'retry', 'rejected', 'uncertain'} else '')
            + '</td></tr>' for item in history)
        state = target.get('connection_status') or 'unknown'
        opened = str(getattr(request, 'query', {}).get('channel', '')) == str(target['id'])
        diagnostics_html = (_publishing_diagnostics_html(target, assigned)
                            if diagnostics_target == str(target['id']) else '')
        rows.append(f'''<details class="channel" id="channel-{target['id']}" {'open' if opened else ''}><summary>
            <span class="channel-name">{_escape(target['label'])}</span>
            <code>{_escape(target['chat_id'])}</code>
            <span class="badge {state}">{_escape(state)}</span>
            <span class="hint">{len(assigned)} rules</span>
            <span class="delivery-stats" aria-label="All recorded delivery states, including resends">{status_summary}</span></summary>
            <div class="channel-body">
            <p class="hint">All-time recorded delivery states: {totals.get('original_count', 0):,} original
            · {totals.get('resend_count', 0):,} manual resends. These are current record statuses,
            not the total number of retries ever attempted.</p>
            <p class="hint">{_escape(target.get('description'))}</p>
            <p class="hint">{_escape(target.get('connection_detail') or 'Connection not checked')}
            · checked: {_escape(target.get('checked_at') or 'never')}</p>
            <form method="post" action="/target/check" class="inline"><input type="hidden" name="csrf" value="{csrf}">
            <input type="hidden" name="target_id" value="{target['id']}"><button>Check connection</button></form>
            <a class="button-link" href="/?channel={target['id']}&diagnostics={target['id']}#channel-{target['id']}">
            {'Refresh diagnostics' if diagnostics_target == str(target['id']) else 'Run publishing diagnostics'}</a>
            {diagnostics_html}
            <details class="subsection"><summary>Edit channel details</summary>
            <form method="post" action="/target"><input type="hidden" name="csrf" value="{csrf}">
            <input type="hidden" name="id" value="{target['id']}">
            <label>Name<input name="label" value="{_escape(target['label'])}" required></label>
            <label>Telegram ID or username<input name="chat_id" value="{_escape(target['chat_id'])}" required></label>
            <label>Purpose / notes<textarea name="description" maxlength="500" rows="3">{_escape(target.get('description'))}</textarea></label>
            <label><input type="checkbox" name="enabled" {"checked" if target['enabled'] else ""}> Enabled</label>
            <button>Save channel / group</button></form></details>
            <div class="subsection"><h3>Publishing rules</h3>{rule_rows or '<p>No rules for this channel yet.</p>'}
            <details><summary>Add a rule for this channel</summary>{_rule_form(None, target, csrf)}</details></div>
            <details class="subsection"><summary>Delivery history · last 30 records (showing {len(history)} of {totals.get('total_records', 0):,})</summary><div class="scroll"><table>
            <thead><tr><th>Message</th><th>Attempt</th><th>Status</th><th>Telegram ID</th><th>Updated (UTC)</th><th>Error</th><th></th></tr></thead>
            <tbody>{history_rows or '<tr><td colspan="7">No deliveries yet.</td></tr>'}</tbody></table></div></details>
            </div></details>''')
    body = f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1"><title>Telclaw back office</title>
    <style>*{{box-sizing:border-box}}body{{font:15px/1.55 system-ui;max-width:1150px;margin:0 auto;padding:2rem 1rem;background:#f3f6fb;color:#192333}}
    section{{background:white;padding:1.5rem;margin:1.3rem 0;border:1px solid #e1e7ef;border-radius:16px;box-shadow:0 5px 22px #182b4510}}
    .grid{{display:block;margin:1rem 0}}
    .channel{{border:1px solid #dce4ef;border-radius:12px;background:#fbfcff;margin:.7rem 0;overflow:hidden}}
    .channel>summary{{display:flex;gap:1rem;align-items:center;flex-wrap:wrap;padding:1rem;cursor:pointer;list-style:none}}
    .channel>summary::-webkit-details-marker{{display:none}}.channel>summary:before{{content:'▸';color:#1957b8}}
    .channel[open]>summary:before{{content:'▾'}}.channel-name{{font-weight:700;min-width:140px}}
    .delivery-stats{{display:inline-flex;gap:.4rem;flex-wrap:wrap;align-items:center}}
    .delivery-stat{{display:inline-flex;align-items:center;gap:.28rem;border:1px solid #dce4ef;
      padding:.16rem .45rem;border-radius:7px;background:white;white-space:nowrap;font-size:.85rem}}
    .delivery-stat-sent{{border-color:#b5e3ca;color:#16653e}}
    .delivery-stat-failed,.delivery-stat-rejected{{border-color:#f2c4bc;color:#a32e1a}}
    .delivery-stat-retry,.delivery-stat-uncertain{{border-color:#f5ddb0;color:#835400}}
    .channel-body{{padding:0 1rem 1rem;border-top:1px solid #e3e8ef}}.subsection{{border-top:1px solid #e3e8ef;padding:.8rem 0}}
    .subsection>summary{{cursor:pointer;color:#1957b8;font-weight:600}}.subsection h3{{margin:.4rem 0}}
    form{{display:flex;flex-wrap:wrap;gap:.6rem;align-items:center;border-bottom:1px solid #ddd;padding:.8rem 0}}
    dialog form{{display:grid}}.inline{{display:inline-flex;border:0;padding:0}}form input,form select,form textarea{{min-width:120px}}
    input,select,textarea,button{{font:inherit;padding:.55rem;max-width:100%;border-radius:7px}}
    input,select,textarea{{border:1px solid #c8d3e2}}button{{cursor:pointer;background:#1957b8;color:white;border:0;margin:.2rem}}
    dialog{{border:0;border-radius:16px;max-height:85vh;width:min(520px,calc(100vw - 2rem));max-width:calc(100vw - 2rem);box-shadow:0 20px 70px #182b4560}}
    dialog.wide{{width:900px}}dialog::backdrop{{background:#182b4590}}.scroll{{overflow:auto}}table{{border-collapse:collapse;min-width:650px;width:100%}}
    th,td{{padding:.6rem;text-align:left;border-bottom:1px solid #e3e8ef;overflow-wrap:anywhere}}code{{overflow-wrap:anywhere}}
    .badge{{font-size:.8rem;border-radius:30px;padding:.2rem .55rem;background:#e9eef5}}.badge.connected{{background:#d8f4e6;color:#16653e}}
    .badge.disconnected{{background:#ffe1db;color:#a32e1a}}.hint{{color:#526174}}
    .rule-panel{{padding:1rem;margin:.8rem 0;border:1px solid #dce4ef;border-radius:10px;background:white}}
    .rule-panel form{{border:0}}.rule-title{{display:flex;flex-wrap:wrap;align-items:center;gap:.65rem}}
    .rule-title h4{{margin:.2rem 0}}.rule-edit{{margin:.65rem 0}}.rule-edit>summary{{cursor:pointer;color:#1957b8;font-weight:600}}
    .rule-editor{{display:block;padding:.7rem 0}}.rule-form-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:.7rem}}
    .rule-editor label{{display:grid;gap:.25rem}}.delivery-settings{{display:flex;gap:1rem;align-items:end;flex-wrap:wrap;margin:.8rem 0}}
    .delivery-settings .checkbox-line,.rule-advanced-fields .checkbox-line{{display:flex;align-items:center;gap:.4rem}}
    .rule-advanced{{margin:.8rem 0;border:1px solid #e1e7ef;border-radius:9px;padding:.6rem .75rem;background:#fbfcff}}
    .rule-advanced>summary{{cursor:pointer;color:#526174;font-weight:600}}.rule-advanced-fields{{display:flex;gap:1rem;align-items:end;flex-wrap:wrap;padding-top:.7rem}}
    .conditions-editor{{margin-top:.8rem;border:1px solid #dce4ef;border-radius:9px;padding:.7rem;background:#f8faff}}
    .condition-row{{display:grid;grid-template-columns:90px minmax(140px,1fr) 140px minmax(150px,1fr) auto;gap:.45rem;align-items:center;margin:.45rem 0}}
    .condition-row:first-child .condition-join{{visibility:hidden}}@media(max-width:760px){{.condition-row{{grid-template-columns:1fr}}.condition-row:first-child .condition-join{{display:none}}}}
    .matching-messages{{margin-top:.8rem;border-top:1px solid #e3e8ef;padding-top:.8rem}}.matching-header{{display:flex;align-items:baseline;gap:.8rem;flex-wrap:wrap}}
    .matching-header h5{{font-size:1rem;margin:.2rem 0}}.message-row-meta{{display:flex;gap:.55rem;align-items:center;flex-wrap:wrap}}
    .message-actions{{display:flex;gap:.35rem;flex-wrap:wrap;margin-top:.4rem}}.matching-nav{{margin-bottom:0}}
    .match-filters{{display:flex;gap:.4rem;flex-wrap:wrap;margin-top:.65rem}}
    .match-filters a{{padding:.35rem .6rem;text-decoration:none;color:#1957b8;background:#eff4ff;border-radius:7px;font-size:.85rem}}
    .match-filters a.active{{background:#1957b8;color:#fff}}
    .danger{{background:#a53732}}.delete-rule{{padding:.4rem 0 0}}.ad-row{{border-top:1px solid #e4e9ef;padding:.75rem 0}}
    .overview-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:.8rem;margin:1rem 0}}
    .overview-card{{padding:1rem;border:1px solid #dce4ef;border-radius:12px;background:#f8faff}}
    .overview-card span{{display:block;color:#526174;font-size:.84rem}}
    .overview-card strong{{display:block;font-size:1.55rem;margin-top:.2rem}}
    .provider-status{{display:inline-flex;align-items:center;gap:.45rem;flex-wrap:wrap;margin:.2rem .8rem .2rem 0}}
    .ad-row p{{margin:.3rem 0}}.ad-row form{{display:inline-flex;padding:0}}
    .ad-row pre{{white-space:pre-wrap;overflow-wrap:anywhere;max-height:350px;overflow:auto;background:#f5f7fb;padding:.7rem}}
    .tabs{{display:flex;gap:.6rem;margin:1rem 0}}.tabs a{{padding:.5rem .9rem;border-radius:8px;background:white;color:#1957b8;text-decoration:none}}
    .tabs a.active{{background:#1957b8;color:white}}
    .button-link{{display:inline-block;padding:.48rem .7rem;border-radius:7px;background:#eef4ff;color:#1957b8;
      text-decoration:none;font-weight:600;margin:.35rem .2rem}}
    .diagnostics{{margin-top:.8rem}}.diag-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:.65rem;margin:.8rem 0}}
    .diag-card{{padding:.75rem;border:1px solid #dce4ef;border-radius:10px;background:#f8faff}}
    .diag-card span{{display:block;color:#526174;font-size:.8rem}}.diag-card strong{{display:block;font-size:1.1rem;margin-top:.15rem}}
    .diag-warning,.diag-danger,.diag-info{{padding:.65rem .75rem;border-radius:9px}}
    .diag-warning{{background:#fff3cd;color:#6d5200}}.diag-danger{{background:#ffe1db;color:#8e291a}}
    .diag-info{{background:#e8f2ff;color:#244e7a}}.diag-status{{max-width:420px;margin:.8rem 0}}
    </style>{SHARED_STYLE}</head><body>{page_header('publishing', 'Telclaw · Publishing rules')}
    {('<p class="badge">Telegram paused this send; please retry after its rate limit clears.</p>'
      if getattr(request, 'query', {}).get('notice') == 'rate_limited' else '')}
    <p class="hint">Rules run by priority. Unmatched ads are not published. Each rule can use any stored field from its topic table.</p>
    <section><h2>Overview · {_escape(overview["date"])}</h2>
    <div class="overview-grid">
      <div class="overview-card"><span>New messages today</span><strong>{int(overview["new_messages"]):,}</strong></div>
      <div class="overview-card"><span>Duplicates removed today</span><strong>{int(overview["duplicates"]):,}</strong></div>
      <div class="overview-card"><span>Ads ready to publish</span><strong>{int(overview["ready_ads"]):,}</strong></div>
      <div class="overview-card"><span>AI extraction</span><strong>{'Enabled' if overview["provider_enabled"] else 'Disabled'}</strong></div>
    </div>
    <div><strong>AI Providers:</strong> {provider_rows}</div></section>
    <section><h2>System Health</h2>
    <div class="overview-grid">
      <div class="overview-card"><span>Daily ads</span><strong>{int(system["daily_ads"]):,}</strong></div>
      <div class="overview-card"><span>CPU</span><strong>{system["cpu_percent"]:.1f}%</strong></div>
      <div class="overview-card"><span>RAM</span><strong>{_format_bytes(system["ram_bytes"])}</strong></div>
      <div class="overview-card"><span>DB size</span><strong>{_format_bytes(system["db_size_bytes"])}</strong></div>
      <div class="overview-card"><span>Queue size</span><strong>{int(system["queue_size"]):,}</strong></div>
      <div class="overview-card"><span>Error rate</span><strong>{system["error_rate"]:.1f}%</strong></div>
      <div class="overview-card"><span>Uptime</span><strong>{_format_duration(system["uptime_seconds"])}</strong></div>
    </div></section>
    <section><h2>Channels & groups</h2><button type="button" data-open="target-new">+ Add channel / group</button>
    <div class="grid">{''.join(rows) or '<p>No publishing channels or groups yet.</p>'}</div>
    <dialog id="target-new"><button type="button" data-close>Close</button><h2>New channel or group</h2>
    <form method="post" action="/target"><input type="hidden" name="csrf" value="{csrf}">
    <label>Name<input name="label" placeholder="Name" required></label>
    <label>Telegram ID or username<input name="chat_id" placeholder="@channel or -100..." required></label>
    <label>Purpose / notes<textarea name="description" maxlength="500" rows="3"></textarea></label>
    <label><input type="checkbox" name="enabled" checked> Enabled</label><button>Save</button></form></dialog></section>
    <form method="post" action="/logout"><input type="hidden" name="csrf" value="{csrf}"><button>Log out</button></form>
    <script nonce="{request['csp_nonce']}">
    const fields={json.dumps({key: list(value) for key,value in routing_rules.filter_fields().items()})};
    document.querySelectorAll('[data-open]').forEach(b=>b.addEventListener('click',()=>document.getElementById(b.dataset.open).showModal()));
    document.querySelectorAll('[data-close]').forEach(b=>b.addEventListener('click',()=>b.closest('dialog').close()));
    document.querySelectorAll('[data-confirm]').forEach(b=>b.closest('form').addEventListener('submit',e=>{{
      if(!confirm(b.dataset.confirm)) e.preventDefault();
    }}));
    const operators=[
      ['eq','='],['ne','≠'],['contains','contains'],['not_contains','does not contain'],
      ['gt','>'],['gte','≥'],['lt','<'],['lte','≤'],['empty','is empty'],['not_empty','is not empty']
    ];
    document.querySelectorAll('.conditions-editor').forEach(editor=>{{
      const form=editor.closest('form');const category=form.querySelector('select[name="category"]');
      const rows=editor.querySelector('.condition-rows');const hidden=editor.querySelector('input[name="conditions_json"]');
      const addButton=editor.querySelector('.add-condition');
      let conditions=[];try{{conditions=JSON.parse(editor.dataset.conditions||'[]')}}catch(error){{conditions=[]}}
      const option=(select,value,label)=>{{const item=document.createElement('option');item.value=value;item.textContent=label;select.append(item);}};
      async function suggestions(field,input,list){{
        list.replaceChildren();if(!field.value)return;
        try{{const url='/filter-values?category='+encodeURIComponent(category.value)+'&field='+encodeURIComponent(field.value);
          const response=await fetch(url,{{credentials:'same-origin'}});if(!response.ok)return;
          for(const value of await response.json()){{const item=document.createElement('option');item.value=value;list.append(item);}}
        }}catch(error){{}}
      }}
      function render(){{
        rows.replaceChildren();
        conditions.forEach((condition,index)=>{{
          const row=document.createElement('div');row.className='condition-row';
          const join=document.createElement('select');join.className='condition-join';option(join,'and','AND');option(join,'or','OR');join.value=condition.join||'and';
          const field=document.createElement('select');field.className='condition-field';
          for(const name of (fields[category.value]||[]))option(field,name,name.replaceAll('_',' '));
          field.value=condition.field||field.value;
          const operator=document.createElement('select');operator.className='condition-operator';
          for(const [value,label] of operators)option(operator,value,label);operator.value=condition.operator||'eq';
          const value=document.createElement('input');value.className='condition-value';value.value=condition.value||'';value.placeholder='Value';
          const list=document.createElement('datalist');list.id='condition-values-'+form.elements.target_id.value+'-'+(form.elements.id.value||'new')+'-'+index;
          value.setAttribute('list',list.id);
          const remove=document.createElement('button');remove.type='button';remove.className='danger';remove.textContent='Remove';
          const syncValue=()=>{{const noValue=new Set(['empty','not_empty']);value.disabled=noValue.has(operator.value);if(value.disabled)value.value='';}};
          field.addEventListener('change',()=>suggestions(field,value,list));operator.addEventListener('change',syncValue);
          remove.addEventListener('click',()=>{{conditions.splice(index,1);render();}});
          row.append(join,field,operator,value,list,remove);rows.append(row);syncValue();suggestions(field,value,list);
        }});
        sync();
      }}
      function sync(){{
        const next=[];rows.querySelectorAll('.condition-row').forEach((row,index)=>{{
          next.push({{join:index===0?'and':row.querySelector('.condition-join').value,
            field:row.querySelector('.condition-field').value,
            operator:row.querySelector('.condition-operator').value,
            value:row.querySelector('.condition-value').disabled?'':row.querySelector('.condition-value').value}});
        }});conditions=next;hidden.value=JSON.stringify(next);
      }}
      rows.addEventListener('change',sync);rows.addEventListener('input',sync);
      addButton.addEventListener('click',()=>{{const available=fields[category.value]||[];if(!available.length)return;
        conditions.push({{join:'and',field:available[0],operator:'eq',value:''}});render();}});
      category.addEventListener('change',()=>{{conditions=[];render();}});
      form.addEventListener('submit',sync);render();
    }});
    </script>
    </body></html>'''
    return web.Response(text=body, content_type="text/html")


def _rule_form(rule, target, csrf):
    rule = rule or {}
    conditions = routing_rules.effective_conditions(rule) if rule.get("id") else []
    encoded_conditions = _escape(json.dumps(conditions, ensure_ascii=False, separators=(",", ":")))
    default_category = routing_rules.categories()[0] if routing_rules.categories() else ""
    return f'''<form class="rule-editor" method="post" action="/rule"><input type="hidden" name="csrf" value="{csrf}">
        <input type="hidden" name="id" value="{rule.get('id','')}">
        <input type="hidden" name="target_id" value="{target['id']}">
        <div class="rule-form-grid">
        <label>Rule name<input name="name" placeholder="Rule name" value="{_escape(rule.get('name'))}" required></label>
        <label>Topic / category {_select('category', routing_rules.categories(), rule.get('category', default_category))}</label>
        <label>Source channel (optional)<input name="source_channel" placeholder="@source_channel" value="{_escape(rule.get('source_channel'))}"></label>
        </div>
        <div class="conditions-editor" data-conditions="{encoded_conditions}">
        <p class="hint">Only messages that match these conditions appear below.</p>
        <div class="condition-rows"></div>
        <button type="button" class="add-condition">+ Add condition</button>
        <input type="hidden" name="conditions_json" value="[]"></div>
        <div class="delivery-settings">
        <label>Send mode <select name="delivery_mode">
            <option value="auto" {"selected" if rule.get('delivery_mode','auto')=='auto' else ''}>Automatic</option>
            <option value="manual" {"selected" if rule.get('delivery_mode','auto')=='manual' else ''}>Manual review</option>
        </select></label>
        <label class="checkbox-line"><input type="checkbox" name="enabled" {"checked" if rule.get('enabled',1) else ""}> Rule enabled</label>
        </div>
        <details class="rule-advanced"><summary>Advanced settings</summary>
        <div class="rule-advanced-fields">
        <label>Priority<input name="priority" type="number" value="{rule.get('priority',100)}" required></label>
        <label class="checkbox-line"><input type="checkbox" name="continue" {"checked" if not rule.get('stop_on_match',1) else ""}> Continue after match</label>
        </div></details>
        <button>Save rule</button></form>'''


def _rule_panel(rule, target, csrf, request):
    query = getattr(request, "query", {})
    selected = str(query.get("rule", "")) == str(rule["id"])
    view = str(query.get("match_view", "all")) if selected else "all"
    if view not in {"all", "unsent", "delivered", "review"}:
        view = "all"
    page = 0
    if selected:
        try:
            page = min(max(int(query.get("page", "0")), 0), 1000)
        except ValueError:
            pass
    _, counts, records = routing_rules.rule_matches(
        rule["id"], limit=20, offset=page * 20, delivery_filter=view, active_only=True)
    mode = rule.get("delivery_mode") or "auto"
    mode_label = "Manual review" if mode == "manual" else "Automatic"
    paused = routing_rules.is_rate_limited()
    entries = []
    for record in records:
        snippet = str(next((record.get(key) for key in ("title", "job_title", "cleaned_text", "raw_text", "description")
                            if record.get(key)), "Message details unavailable"))[:220]
        try:
            if record["ai_category"] == "transferlist":
                preview = TelegramTransferPublisher.format_ad(record, record)
            else:
                from routed_publisher import _plain_ad
                preview = _plain_ad(record)
        except (ValueError, KeyError, TypeError, TransferTelegramPublishError):
            preview = ""
        preview = preview or str(record.get("cleaned_text") or record.get("raw_text") or snippet)
        status = record.get("delivery_status") or "not sent"
        can_send = (mode == "manual" and rule["enabled"] and target["enabled"]
                    and target["connection_status"] != "disconnected" and
                    status not in {"sent", "sending", "uncertain"} and not paused)
        if status == "sent":
            status_label = "Delivered"
        elif status == "not sent" and can_send:
            status_label = "Ready to send"
        else:
            status_label = status.replace("_", " ").title()
        send = (f'''<form method="post" action="/rule/send"><input type="hidden" name="csrf" value="{csrf}">
            <input type="hidden" name="rule_id" value="{rule['id']}">
            <input type="hidden" name="message_id" value="{record['message_row_id']}">
            <button>Send now</button></form>''' if can_send else "")
        can_resend = (status == "sent" and rule["enabled"] and target["enabled"]
                      and target["connection_status"] != "disconnected" and not paused)
        resend = (f'''<form method="post" action="/rule/resend"><input type="hidden" name="csrf" value="{csrf}">
            <input type="hidden" name="rule_id" value="{rule['id']}">
            <input type="hidden" name="message_id" value="{record['message_row_id']}">
            <button data-confirm="This ad was already delivered to this channel. Send another copy?">Send again</button>
            </form>''' if can_resend else "")
        uncertain = (f'''<form method="post" action="/retry"><input type="hidden" name="csrf" value="{csrf}">
            <input type="hidden" name="message_id" value="{record['message_row_id']}">
            <input type="hidden" name="target_id" value="{target['id']}">
            <button data-confirm="Telegram may already have posted this ad. Check the channel before retrying.">Review and retry</button>
            </form>''' if status == "uncertain" else "")
        entries.append(f'''<div class="ad-row">
            <div class="message-row-meta"><strong>Message #{record['message_row_id']}</strong>
            <span class="badge">{_escape(status_label)}</span>
            <span class="hint">{_escape(record.get('channel_username') or '')}</span></div>
            <p>{_escape(snippet)}</p>
            <details><summary>Full ad preview</summary><pre>{_escape(preview[:4000])}</pre></details>
            <div class="message-actions">{send}{resend}{uncertain}</div></div>''')
    nav = ""
    for label, p in (("Previous", page - 1), ("Next", page + 1)):
        if p >= 0 and p * 20 < counts["filtered"] and (p != page):
            nav += (f'<a href="/?channel={target["id"]}&rule={rule["id"]}&match_view={view}&page={p}'
                    f'#rule-{rule["id"]}">{label}</a> ')
    view_links = "".join(
        f'<a class="{"active" if view == key else ""}" '
        f'href="/?channel={target["id"]}&rule={rule["id"]}&match_view={key}#rule-{rule["id"]}">'
        f'{label} ({counts[count_key]})</a>'
        for key, label, count_key in (
            ("all", "All", "total"),
            ("unsent", "Unsent", "unsent"),
            ("delivered", "Delivered", "sent"),
            ("review", "Needs review", "review"),
        )
    )
    mode_help = ("Manual review is enabled. Matching messages stay here until you choose Send now."
                 if mode == "manual" else
                 "Automatic delivery is enabled. Matching messages are shown here for visibility.")
    return f'''<div class="rule-panel" id="rule-{rule['id']}">
        <div class="rule-title"><h4>{_escape(rule['name'])}</h4>
        <span class="badge">{_escape(mode_label)}</span>
        <span class="hint">{counts['total']} active matches · {counts['unsent']} unsent · {counts['sent']} delivered</span></div>
        <details class="rule-edit"><summary>Edit rule</summary>
        {_rule_form(rule, target, csrf)}
        <form method="post" action="/rule/delete" class="delete-rule"><input type="hidden" name="csrf" value="{csrf}">
        <input type="hidden" name="rule_id" value="{rule['id']}">
        <input type="hidden" name="target_id" value="{target['id']}">
        <button class="danger" data-confirm="Delete this rule? Existing delivery history will remain.">Delete rule</button>
        </form></details>
        <div class="matching-messages">
        <div class="matching-header"><h5>Matching active ads ({counts['filtered']} of {counts['total']})</h5>
        <span class="hint">{_escape(mode_help)}</span></div>
        <nav class="match-filters" aria-label="Filter matching ads">{view_links}</nav>
        <p class="hint">Only successfully AI-processed ads are included. External listing expiry is not verified.</p>
        {''.join(entries) or '<p class="hint">No active ads match this view.</p>'}
        <p class="matching-nav">{nav}</p></div></div>'''


async def save_target(request):
    data = await request.post()
    try:
        routing_rules.save_target(data.get("label", ""), data.get("chat_id", ""),
                                  "enabled" in data, data.get("id") or None,
                                  data.get("description", ""))
    except (ValueError, TypeError, sqlite3.IntegrityError) as exc:
        raise web.HTTPBadRequest(text=str(exc))
    saved = next((target for target in routing_rules.list_targets()
                  if target["chat_id"] == data.get("chat_id", "").strip()), None)
    if saved:
        await _check_target_connection(saved)
        raise web.HTTPSeeOther(f"/?channel={saved['id']}#channel-{saved['id']}")
    raise web.HTTPSeeOther("/")


async def save_rule(request):
    data = await request.post()
    try:
        routing_rules.save_rule(
            data.get("name", ""), data.get("category", ""), "", "either", data.get("target_id"),
            priority=data.get("priority", 100), enabled="enabled" in data,
            stop_on_match="continue" not in data, rule_id=data.get("id") or None,
            source_channel=data.get("source_channel", ""),
            delivery_mode=data.get("delivery_mode", "auto"),
            conditions=data.get("conditions_json", "[]"))
    except (ValueError, TypeError) as exc:
        raise web.HTTPBadRequest(text=str(exc))
    target_id = int(data.get("target_id"))
    raise web.HTTPSeeOther(f"/?channel={target_id}#channel-{target_id}")


async def delete_rule(request):
    data = await request.post()
    try:
        target_id = int(data.get("target_id", ""))
        routing_rules.delete_rule(data.get("rule_id"), target_id)
    except (TypeError, ValueError) as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc
    raise web.HTTPSeeOther(f"/?channel={target_id}#channel-{target_id}")


async def send_selected(request):
    data = await request.post()
    try:
        record, rule = routing_rules.selected_pair(data.get("rule_id"), data.get("message_id"))
    except (ValueError, TypeError) as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc
    from routed_publisher import RoutedPublisher
    result = await RoutedPublisher().publish_pending(pairs=[(record, rule)])
    notice = "&notice=rate_limited" if result.get("rate_limited") else ""
    raise web.HTTPSeeOther(f"/?channel={rule['target_id']}&rule={rule['id']}{notice}#rule-{rule['id']}")


async def resend_selected(request):
    data = await request.post()
    try:
        record, rule = routing_rules.selected_resend_pair(data.get("rule_id"), data.get("message_id"))
    except (ValueError, TypeError) as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc
    from routed_publisher import RoutedPublisher
    result = await RoutedPublisher().publish_pending(
        pairs=[(record, rule)], resend=True, requested_by=request["session"]["admin_id"])
    notice = "&notice=rate_limited" if result.get("rate_limited") else ""
    raise web.HTTPSeeOther(
        f"/?channel={rule['target_id']}&rule={rule['id']}{notice}#rule-{rule['id']}")


async def filter_values(request):
    try:
        values = routing_rules.distinct_filter_values(
            request.query.get("category", ""), request.query.get("field", ""))
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc
    return web.json_response(values)


_DATA_CSS = """
* {box-sizing:border-box}
body {font:15px/1.5 system-ui,sans-serif;background:#f3f6fb;color:#192333;
      max-width:1500px;margin:0 auto;padding:1.5rem}
h1 {margin:.2rem 0}.muted {color:#536479}
.tabs,.table-tabs,.pagination {display:flex;gap:.6rem;flex-wrap:wrap;align-items:center;margin:1rem 0}
.tabs a,.table-tabs a,.pagination a {padding:.5rem .8rem;background:white;color:#1957b8;
      text-decoration:none;border-radius:8px;border:1px solid #d9e2ee}
.tabs .active,.table-tabs .active {background:#1957b8;color:white}
section {padding:1rem;background:white;border:1px solid #dce4ef;border-radius:14px}
.scroll {overflow:auto;max-height:75vh}
table {border-collapse:separate;border-spacing:0;width:max-content;min-width:100%}
th,td {padding:.55rem .7rem;border-bottom:1px solid #e7edf4;border-right:1px solid #edf1f6;
       vertical-align:top;min-width:120px;max-width:340px;overflow-wrap:anywhere}
th {position:sticky;top:0;background:#eaf0f9;text-align:left;z-index:2}
td:first-child,th:first-child {position:sticky;left:0;z-index:1;background:#f7f9fd;min-width:64px}
th:first-child {z-index:3;background:#eaf0f9}
.edit-cell {display:block;border:0;background:transparent;color:#164e91;text-align:left;
            cursor:pointer;font:inherit;width:100%;padding:0;overflow-wrap:anywhere}
.edit-cell:hover {text-decoration:underline}
.readonly {color:#4e5e70}.null {color:#79869a;font-style:italic}
.cell-editor {display:grid;gap:.45rem;min-width:230px}
.cell-editor textarea {font:inherit;min-height:80px;width:100%;resize:vertical}
.cell-editor button {border:0;border-radius:6px;padding:.35rem .6rem;background:#1957b8;color:white;cursor:pointer}
.cell-editor .cancel {background:#e8eef7;color:#254360}
.cell-editor label {font-size:.9rem}.error {color:#ad302b}
.filter-form {margin:0}.filter-actions {display:flex;gap:.55rem;align-items:center;flex-wrap:wrap;
              margin:.35rem 0 .8rem}
.filter-actions button,.filter-actions a {font:inherit;padding:.45rem .75rem;border-radius:7px;
              text-decoration:none;cursor:pointer}
.filter-actions button {border:0;background:#1957b8;color:white}
.filter-actions a {border:1px solid #c8d3e2;background:white;color:#1957b8}
.column-name {display:block;font-weight:700;margin-bottom:.4rem}
.column-help {display:block;font-size:11px;font-weight:400;color:#4b6079;max-width:250px}
.text-mismatch {display:block;font-size:11px;color:#91421e;font-weight:650;margin-top:.25rem}
.cell-edit-warning {margin:.15rem 0;color:#78512d;font-size:12px;max-width:380px}
.cell-guard {display:flex;align-items:flex-start;gap:.4rem;font-size:12px}
.cell-guard input {margin-top:.2rem}
.filter-control {display:grid;grid-template-columns:minmax(92px,auto) minmax(95px,1fr);gap:.35rem}
.filter-control select,.filter-control input {font:12px/1.25 system-ui;padding:.35rem;border:1px solid #bcc9d9;
              border-radius:6px;min-width:0;width:100%;background:white}
th.filtered {background:#dce9fb}
.filter-summary {font-size:.9rem;color:#31597f}
"""


_DATA_SCRIPT = r"""
const csrf = document.querySelector('meta[name="csrf-token"]').content;
const table = document.querySelector('[data-table]').dataset.table;
function preview(value) {
  if (value === null) return 'NULL';
  const text = String(value);
  if (!text) return '(empty)';
  return text.replace(/\s+/g, ' ').slice(0, 110) + (text.length > 110 ? '…' : '');
}
document.querySelectorAll('button.edit-cell').forEach(button => button.addEventListener('click', async () => {
  const td = button.closest('td');
  if (td.querySelector('.cell-editor')) return;
  button.disabled = true;
  const url = '/data/cell?table=' + encodeURIComponent(table) + '&id=' + encodeURIComponent(td.dataset.id)
              + '&column=' + encodeURIComponent(td.dataset.column);
  try {
    const response = await fetch(url, {credentials:'same-origin'});
    if (!response.ok) throw Error(await response.text());
    const cellData = await response.json();
    const original = cellData.value;
    const form = document.createElement('form'); form.className = 'cell-editor';
    const input = document.createElement('textarea'); input.value = original === null ? '' : String(original);
    input.setAttribute('aria-label', 'Edit ' + td.dataset.column + ' for row ' + td.dataset.id);
    const nullLabel = document.createElement('label');
    const clear = document.createElement('input'); clear.type = 'checkbox';
    nullLabel.append(clear, document.createTextNode(' Save as NULL'));
    const warning = document.createElement('p'); warning.className='cell-edit-warning';
    const column = td.dataset.column;
    const isMessage = table === 'messages';
    let rawConfirmation = null;
    let syncMirror = null;
    if (isMessage && column === 'raw_text') {
      warning.textContent = 'Original Telegram source: changing it can affect reprocessing and duplicate checks.';
      rawConfirmation = document.createElement('input'); rawConfirmation.type='checkbox';
      const guard = document.createElement('label'); guard.className='cell-guard';
      guard.append(rawConfirmation, document.createTextNode(
        'I understand that I am changing the preserved original Telegram source.'));
      form.append(warning, guard);
    } else if (isMessage && column === 'text') {
      warning.textContent = 'Legacy compatibility copy: changing only text may not affect AI, which prefers cleaned_text.';
      form.append(warning);
    } else if (isMessage && column === 'cleaned_text') {
      warning.textContent = 'AI prefers cleaned_text. Saving this field alone leaves legacy text unchanged.';
      form.append(warning);
      if (cellData.divergent) {
        const mismatch = document.createElement('p'); mismatch.className='text-mismatch';
        mismatch.textContent = 'This row has different text and cleaned_text values.';
        form.append(mismatch);
      }
      syncMirror = document.createElement('input'); syncMirror.type='checkbox';
      const mirrorLabel = document.createElement('label'); mirrorLabel.className='cell-guard';
      mirrorLabel.append(syncMirror, document.createTextNode(
        'Also update legacy text (opt-in, both values checked and audited together).'));
      form.append(mirrorLabel);
    }
    const controls = document.createElement('div');
    const save = document.createElement('button'); save.type='submit';save.textContent='Save';
    const cancel = document.createElement('button');cancel.type='button';cancel.className='cancel';cancel.textContent='Cancel';
    controls.append(save,cancel);
    const error = document.createElement('span');error.className='error';error.setAttribute('role','alert');
    form.prepend(input,nullLabel);form.append(controls,error);td.append(form);
    cancel.addEventListener('click', () => {form.remove();button.disabled=false;});
    clear.addEventListener('change', () => {input.disabled=clear.checked;});
    form.addEventListener('submit', async event => {
      event.preventDefault();error.textContent='';
      if (rawConfirmation && !rawConfirmation.checked) {
        error.textContent='Confirm editing the original raw_text source before saving';
        return;
      }
      save.disabled=true;
      const payload = new URLSearchParams({csrf, table, id:td.dataset.id, column:td.dataset.column,
        expected:JSON.stringify(original), value:input.value, make_null:clear.checked?'1':'0',
        confirm_raw_text:rawConfirmation && rawConfirmation.checked?'1':'0',
        sync_text:syncMirror && syncMirror.checked?'1':'0'});
      if (syncMirror && syncMirror.checked) {
        payload.set('mirror_expected', JSON.stringify(cellData.mirror_value));
      }
      try {
        const result = await fetch('/data/cell',{method:'POST',body:payload,credentials:'same-origin'});
        if (!result.ok) throw Error(await result.text());
        const updated = (await result.json()).value;
        button.textContent=preview(updated);button.classList.toggle('null',updated===null);
        form.remove();button.disabled=false;
      } catch (exc) {error.textContent=exc.message;save.disabled=false;}
    });
    input.focus();
  } catch (exc) {button.disabled=false;window.alert('Unable to open cell: '+exc.message);}
}));
document.querySelectorAll('.filter-op').forEach(select => {
  const input = select.closest('.filter-control').querySelector('.filter-value');
  const noValue = new Set(['null','not_null','empty','not_empty']);
  const sync = () => {
    input.disabled = noValue.has(select.value);
    input.placeholder = input.disabled ? 'No value needed' : 'Value…';
  };
  select.addEventListener('change', sync);
  sync();
});
"""


def _requested_data_filters(query):
    filters = {}
    for key, value in query.items():
        if key.startswith("op_"):
            filters.setdefault(key[3:], {})["op"] = value
        elif key.startswith("f_"):
            filters.setdefault(key[2:], {})["value"] = value
    return filters


def _data_url(table, page_number=None, filters=None):
    params = [("table", table)]
    if page_number is not None:
        params.append(("page", str(page_number)))
    for column, spec in (filters or {}).items():
        params.append((f"op_{column}", spec["op"]))
        if spec.get("value", "") != "":
            params.append((f"f_{column}", spec["value"]))
    return "/data?" + urlencode(params)


def _filter_header(name, data_type, active, table=None):
    numeric = backoffice_data.numeric_filter_type(data_type)
    choices = ([("eq", "="), ("ne", "≠"), ("gt", ">"), ("gte", "≥"), ("lt", "<"), ("lte", "≤"),
                ("null", "NULL"), ("not_null", "Not NULL")]
               if numeric else
               [("contains", "Contains"), ("not_contains", "Not contains"), ("eq", "Exact"),
                ("ne", "Not equal"), ("starts", "Starts with"), ("empty", "Empty"),
                ("not_empty", "Not empty"), ("null", "NULL"), ("not_null", "Not NULL")])
    current_op = active.get("op") if active else ("eq" if numeric else "contains")
    current_value = active.get("value", "") if active else ""
    options = "".join(f'<option value="{value}" {"selected" if value == current_op else ""}>{label}</option>'
                      for value, label in choices)
    filtered = "filtered" if active else ""
    escaped_name = _escape(name)
    hint = backoffice_data.TEXT_COLUMN_HELP.get(name) if table == "messages" else None
    help_label = (f'<small class="column-help" title="{_escape(hint)}">{_escape(hint)}</small>'
                  if hint else "")
    return f'''<th class="{filtered}"><span class="column-name">{escaped_name}</span>{help_label}
        <div class="filter-control">
        <select class="filter-op" name="op_{escaped_name}" aria-label="Filter operator for {escaped_name}">{options}</select>
        <input class="filter-value" name="f_{escaped_name}" value="{_escape(current_value)}"
        placeholder="Value…" aria-label="Filter value for {escaped_name}"></div></th>'''


def _safe_csv_cell(value):
    """Keep Unicode and original newlines; prevent spreadsheet formulas."""
    if value is None:
        return ""
    if not isinstance(value, str):
        return value
    if re.match(r"^[\s\x00-\x1f]*[=+@-]", value):
        return "'" + value
    return value


async def data_export(request):
    """Download all and only the currently filtered table rows as UTF-8 CSV."""
    table = request.query.get("table", "messages")
    requested_filters = _requested_data_filters(request.query)
    try:
        with backoffice_data.filtered_export_rows(table, requested_filters) as (names, cursor):
            now = _now().strftime("%Y%m%d")
            response = web.StreamResponse(
                status=200,
                headers={
                    "Content-Type": "text/csv; charset=utf-8",
                    "Content-Disposition": f'attachment; filename="telclaw-{table}-filtered-{now}.csv"',
                },
            )
            await response.prepare(request)
            buffer = io.StringIO(newline="")
            writer = csv.writer(buffer)
            # Excel recognises BOM and preserves Persian/Russian text.
            buffer.write("\ufeff")
            writer.writerow(names)
            await response.write(buffer.getvalue().encode("utf-8"))
            buffer.seek(0)
            buffer.truncate(0)
            while batch := cursor.fetchmany(200):
                for row in batch:
                    writer.writerow([_safe_csv_cell(row[name]) for name in names])
                await response.write(buffer.getvalue().encode("utf-8"))
                buffer.seek(0)
                buffer.truncate(0)
            await response.write_eof()
            return response
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc


async def data_page(request):
    table = request.query.get("table", "messages")
    requested_filters = _requested_data_filters(request.query)
    try:
        result = backoffice_data.page(table, request.query.get("page", "1"), requested_filters)
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc
    names = list(result["columns"])
    editable = set(result["editable"])
    cells = []
    for row in result["rows"]:
        columns = []
        for name in names:
            value = row[name]
            label = "NULL" if value is None else str(value).replace("\n", " ")[:110]
            if value is not None and len(str(value)) > 110:
                label += "…"
            if value == "":
                label = "(empty)"
            label = _escape(label)
            if name in editable:
                mismatch = (table == "messages" and name == "text"
                            and row.get("processing_status") == "processed"
                            and row.get("text") != row.get("cleaned_text"))
                mismatch_label = ('<small class="text-mismatch">Differs from cleaned_text</small>'
                                  if mismatch else '')
                columns.append(f'''<td data-id="{row['id']}" data-column="{_escape(name)}">
                    <button type="button" class="edit-cell {'null' if value is None else ''}"
                    title="Edit this cell">{label}</button>{mismatch_label}</td>''')
            else:
                columns.append(f'<td class="readonly">{label}</td>')
        cells.append('<tr>' + ''.join(columns) + '</tr>')
    nav = []
    for name in backoffice_data.TABLES:
        nav.append(f'''<a href="/data?table={name}" {'class="active"' if name == table else ''}>
            {name}</a>''')
    pagination = []
    for title, number in (("First", 1), ("Previous", result["page"]-1),
                          ("Next", result["page"]+1), ("Last", result["pages"])):
        if 1 <= number <= result["pages"] and number != result["page"]:
            pagination.append(f'<a href="{_escape(_data_url(table, number, result["filters"]))}">{title}</a>')
    headers = "".join(_filter_header(name, result["columns"][name], result["filters"].get(name), table)
                      for name in names)
    filter_count = len(result["filters"])
    # Reuse only the active filter specs returned by the exact data query.
    # Page number is intentionally absent: export includes every matched row.
    export_link = (
        '<a class="export-filtered" href="' +
        _escape(_data_url(table, filters=result["filters"]).replace("/data?", "/data/export?", 1)) +
        '">Download filtered CSV (' + str(result["total"]) + ' rows)</a>'
        if filter_count else
        '<span class="muted">Apply a filter to enable CSV download</span>'
    )
    filter_summary = (f'<span class="filter-summary">{filter_count} active filter'
                      f'{"s" if filter_count != 1 else ""}</span>' if filter_count else "")
    csrf = _escape(request["session"]["csrf"])
    text_help = ('''<p class="muted">Message text fields: raw_text is the original Telegram
    payload; cleaned_text is the processed AI input; text is a legacy compatibility copy.
    Edits are independent unless you explicitly opt into synchronizing cleaned_text to text.</p>'''
                 if table == "messages" else "")
    content = f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <meta name="csrf-token" content="{csrf}"><title>Telclaw · Database</title>
    <style>{_DATA_CSS}</style>{SHARED_STYLE}</head><body>{page_header('data', 'Telclaw Back Office')}
    <p class="muted">Browse and edit ad data. IDs, links between tables and pipeline controls are read only.</p>
    <nav class="table-tabs" aria-label="Data tables">{''.join(nav)}</nav>
    <section data-table="{table}">{text_help}<p>{result['total']} rows · Page {result['page']} of {result['pages']}
    · {backoffice_data.PAGE_SIZE} per page. Click a blue cell to edit it.</p>
    <p class="muted">CSV download includes all rows matching the applied filters across every page,
    not the entire database. It is unavailable without an active filter.</p>
    <form method="get" action="/data" class="filter-form"><input type="hidden" name="table" value="{_escape(table)}">
    <div class="filter-actions"><button type="submit">Apply filters</button>
    <a href="/data?table={_escape(table)}">Clear filters</a>{filter_summary}{export_link}</div>
    <div class="scroll"><table><thead><tr>{headers}</tr></thead>
    <tbody>{''.join(cells) or f'<tr><td colspan="{len(names)}">No rows match these filters.</td></tr>'}</tbody>
    </table></div></form><nav class="pagination">{''.join(pagination)}</nav></section>
    <script nonce="{request['csp_nonce']}">{_DATA_SCRIPT}</script></body></html>'''
    return web.Response(text=content, content_type="text/html")


def _fmt_bytes(value):
    if value is None:
        return "Unavailable"
    size = float(value)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} GB"


def _health_badge(state):
    value = str(state or "unknown").lower()
    css = "ok" if value in {"healthy", "running", "connected", "ok", "enabled", "polling"} else (
        "bad" if value in {"failed", "error", "disconnected", "corrupt", "stopped", "critical"} else "warn")
    return f'<span class="health-badge {css}">{_escape(state)}</span>'


def _activity_details(value):
    if value in (None, "", {}):
        return "—"
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, default=str, indent=2)
    return _escape(str(value)[:5000])


async def health_page(request):
    report = backoffice_health.snapshot()
    monitor = get_telegram_monitor().runtime_status()
    db = report["database"]
    pipeline = report["pipeline"]
    bot = report["bot"]
    publishing = report["publishing"]

    # Both totals use the exact same unique-message queries as Telegram /health.
    failures = pipeline["failed"]
    backlog = pipeline["backlog"]
    active_states = [value for value in pipeline["states"].values() if value != "DISABLED"]
    overall = ("CRITICAL" if "CRITICAL" in active_states else
               "WARNING" if "WARNING" in active_states else "HEALTHY")

    pipeline_cards = "".join(
        f'''<div class="metric"><span>{_escape(label)}</span><strong>{int(value):,}</strong></div>'''
        for label, value in (
            ("Total messages", pipeline["total"]),
            ("Crawled channels", pipeline["channels"]),
            ("Pipeline backlog", backlog),
            ("Failed items", failures),
            ("Processing pending", pipeline["processing_pending"]),
            ("Classification pending", pipeline["classification_pending"]),
            ("AI pending", pipeline["ai_pending"]),
            ("Advertio pending", pipeline["advertio_pending"]),
        )
    )
    stage_rows = "".join(
        f"<tr><th>{_escape(label)}</th><td>{_health_badge(pipeline['states'][key])}</td><td>{int(pending):,}</td><td>{int(failed):,}</td><td>{_escape(last or '—')}</td></tr>"
        for label, key, pending, failed, last in (
            ("Processing", "processing", pipeline["processing_pending"], pipeline["processing_failed"], pipeline["last_processing"]),
            ("Classification", "classification", pipeline["classification_pending"], pipeline["classification_failed"], pipeline["last_classification"]),
            ("AI extraction", "ai", pipeline["ai_pending"], pipeline["ai_failed"], pipeline["last_ai"]),
            ("Advertio", "advertio", pipeline["advertio_pending"], pipeline["advertio_failed"], pipeline["last_advertio"]),
        )
    )
    database_rows = "".join(
        f"<tr><td>{_escape(name)}</td><td>{int(count):,}</td></tr>"
        for name, count in db["row_counts"].items()
    )
    daily_rows = "".join(
        f"""<tr><td>{_escape(row.get('day') or '—')}</td><td>{int(row.get('crawled') or 0):,}</td>
        <td>{int(row.get('processed') or 0):,}</td><td>{int(row.get('classified') or 0):,}</td>
        <td>{int(row.get('ai_processed') or 0):,}</td><td>{int(row.get('advertio_sent') or 0):,}</td>
        <td>{int(row.get('failed') or 0):,}</td></tr>"""
        for row in report["daily"]
    )
    stage_daily_rows = "".join(
        f"""<tr><td>{_escape(row.get('day') or '—')}</td>
        <td>{int(row.get('processed') or 0):,}</td>
        <td>{int(row.get('classified') or 0):,}</td>
        <td>{int(row.get('ai_processed') or 0):,}</td>
        <td>{int(row.get('advertio_sent') or 0):,}</td></tr>"""
        for row in report.get("stage_daily", [])
    )
    channel_rows = "".join(
        f"""<tr><td>@{_escape(row.get('channel_username') or '')}</td>
        <td>{_escape(row.get('configured_name') or row.get('channel_name') or '—')}</td>
        <td>{_escape(row.get('configured_category') or '—')}</td>
        <td>{'yes' if row.get('configured') else 'no'}</td>
        <td>{int(row.get('messages') or 0):,}</td>
        <td>{_escape(row.get('first_message') or '—')}</td>
        <td>{_escape(row.get('last_message') or '—')}</td>
        <td>{int(row.get('failed') or 0):,}</td>
        <td>{_health_badge(row.get('crawl_state') or 'unknown')}</td>
        <td>{_escape(str((row.get('checkpoint') or {}).get('last_message_id', '—')))}</td>
        <td>{_escape(str((row.get('checkpoint') or {}).get('last_new_count', '—')))}</td>
        <td>{_escape((row.get('checkpoint') or {}).get('last_scan_mode', '—'))}</td></tr>"""
        for row in report["channels"]
    )
    activity_rows = "".join(
        f"""<tr><td>{_escape(row.get('created_at') or '—')}</td><td>{_escape(row.get('kind') or '—')}</td>
        <td>{_health_badge(row.get('level') or 'INFO')}</td><td>{_escape(row.get('source') or '—')}</td>
        <td>{_escape(row.get('message') or '—')}</td><td><details><summary>View details</summary><pre>{_activity_details(row.get('details_data'))}</pre></details></td></tr>"""
        for row in report["activity"]
    )
    edit_rows = "".join(
        f"""<tr><td>{_escape(row.get('edited_at') or '—')}</td><td>{_escape(row.get('admin_id'))}</td>
        <td>{_escape(row.get('table_name'))} #{_escape(row.get('row_id'))}</td><td>{_escape(row.get('column_name'))}</td>
        <td>{_escape(str(row.get('old_value'))[:180] if row.get('old_value') is not None else 'NULL')}</td>
        <td>{_escape(str(row.get('new_value'))[:180] if row.get('new_value') is not None else 'NULL')}</td></tr>"""
        for row in report["edits"]
    )
    publish_rows = "".join(
        f"<tr><td>{_escape(kind)}</td><td>{_escape(status)}</td><td>{int(count):,}</td></tr>"
        for kind, statuses in (("delivery", publishing["deliveries"]), ("resend", publishing["resends"]))
        for status, count in statuses.items()
    )
    runtime_rows = "".join(
        f"<tr><th>{_escape(label)}</th><td>{_health_badge(value)}</td></tr>"
        for label, value in (
            ("Overall", overall),
            ("Crawler", pipeline["states"]["crawler"]),
            ("Processing health", pipeline["states"]["processing"]),
            ("Classification health", pipeline["states"]["classification"]),
            ("AI health", pipeline["states"]["ai"]),
            ("Advertio health", pipeline["states"]["advertio"]),
            ("Database integrity", "OK" if db["healthy"] else db["quick_check"]),
            ("Telegram monitor", "POLLING" if monitor["polling"] else ("ENABLED" if monitor["enabled"] else "STOPPED")),
            ("Telegram token", "configured" if bot["token_configured"] else "missing"),
            ("Back office", "enabled" if bot["backoffice_enabled"] else "disabled"),
            ("Classification", "enabled" if bot["classification_enabled"] else "disabled"),
            ("AI extraction", "enabled" if bot["extraction_enabled"] else "disabled"),
            ("Advertio", "enabled" if bot["advertio_enabled"] else "disabled"),
        )
    )

    content = f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1"><title>Telclaw · System Health</title>
    <style>{_DATA_CSS}
    body{{max-width:1500px}}.health-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:.8rem}}
    .metric{{padding:1rem;border:1px solid #dde5ef;border-radius:12px;background:#f8faff}}
    .metric span{{display:block;color:#536479;font-size:.85rem}}.metric strong{{display:block;font-size:1.5rem;margin-top:.25rem}}
    .health-badge{{display:inline-block;padding:.2rem .55rem;border-radius:999px;background:#e8edf4;font-size:.82rem}}
    .health-badge.ok{{background:#d9f4e5;color:#17633e}}.health-badge.warn{{background:#fff1c8;color:#755300}}
    .health-badge.bad{{background:#ffe0da;color:#9b2c1f}}.health-sections{{display:grid;grid-template-columns:repeat(auto-fit,minmax(360px,1fr));gap:1rem}}
    .health-sections section{{margin:0}}section{{margin:1rem 0}}pre{{white-space:pre-wrap;max-width:560px;margin:0;font:12px/1.45 ui-monospace,monospace}}
    .refresh{{float:right}}@media(max-width:700px){{.health-sections{{grid-template-columns:1fr}}}}
    </style>{SHARED_STYLE}</head><body>{page_header('health', 'Telclaw · System Health')}
    <p class="muted"><a class="refresh" href="/health">Refresh</a>Operational metrics shared with Telegram /health; last activity is an actual stage timestamp (UTC), never the source message date.</p>
    <div class="health-grid">{pipeline_cards}</div>

    <div class="health-sections">
    <section><h2>Runtime & bot</h2><table><tbody>{runtime_rows}
    <tr><th>Monitor subscribers</th><td>{int(bot['active_subscribers']):,}</td></tr>
    <tr><th>Monitor update offset</th><td>{int(monitor['offset']):,}</td></tr></tbody></table></section>
    <section><h2>Database</h2><p>SQLite quick check: {_health_badge(db['quick_check'])}</p>
    <p>Database file: <strong>{_fmt_bytes(db['file_size'])}</strong> · allocated: <strong>{_fmt_bytes(db['allocated_bytes'])}</strong></p>
    <p>SQLite version: <strong>{_escape(db.get('sqlite_version') or '—')}</strong> · Journal mode: <strong>{_escape(str(db.get('journal_mode') or '—').upper())}</strong></p>
    <p>Filesystem: {_escape(db.get('filesystem') or 'unknown')} · WAL status: {_escape(db.get('wal_status') or 'unknown')} · Version eligible: {'yes' if db.get('wal_version_supported') else 'no'} · WAL: {_fmt_bytes(db.get('wal_bytes'))} · SHM: {_fmt_bytes(db.get('shm_bytes'))}</p>
    <div class="scroll"><table><thead><tr><th>Table</th><th>Rows</th></tr></thead><tbody>
    {database_rows or '<tr><td colspan="2">No tracked tables.</td></tr>'}</tbody></table></div></section>
    </div>

    <section><h2>Pipeline queues & failures</h2><p>Last crawl: <strong>{_escape(pipeline['last_crawl'] or '—')}</strong></p>
    <div class="scroll"><table><thead><tr><th>Stage</th><th>Health</th><th>Pending</th><th>Failed</th><th>Last activity (UTC)</th></tr></thead>
    <tbody>{stage_rows}</tbody></table></div></section>

    <section><h2>Pipeline activity · by stage time</h2>
    <p class="muted">Counts are grouped by the timestamp when each stage actually completed, not by the Telegram message date.</p>
    <div class="scroll"><table><thead><tr><th>Date (UTC)</th><th>Processed</th><th>Classified</th>
    <th>AI processed</th><th>Advertio sent</th></tr></thead>
    <tbody>{stage_daily_rows or '<tr><td colspan="5">No stage activity timestamps yet.</td></tr>'}</tbody></table></div></section>

    <section><h2>Message cohort status · by message date</h2>
    <p class="muted">This cohort view groups messages by their original Telegram date. It is not a record of when classification or AI ran.</p>
    <div class="scroll"><table><thead><tr><th>Message date</th><th>Crawled</th><th>Processed</th><th>Classified</th>
    <th>AI processed</th><th>Advertio sent</th><th>Failed</th></tr></thead>
    <tbody>{daily_rows or '<tr><td colspan="7">No crawl data yet.</td></tr>'}</tbody></table></div></section>

    <section><h2>Crawled channels</h2><p class="muted">Configured sources are included even when no message has been stored yet.</p>
    <div class="scroll"><table><thead><tr><th>Channel</th><th>Name</th><th>Source group</th><th>Configured</th>
    <th>Messages</th><th>First</th><th>Last</th><th>Failed</th><th>State</th><th>Checkpoint ID</th><th>New IDs</th><th>Scan mode</th></tr></thead>
    <tbody>{channel_rows or '<tr><td colspan="12">No configured or crawled channels.</td></tr>'}</tbody></table></div></section>

    <section><h2>Robot &amp; system activity</h2><p class="muted">Crawler, processing, AI and error reports are persisted here from now on.</p>
    <div class="scroll"><table><thead><tr><th>Time (UTC)</th><th>Kind</th><th>Level</th><th>Source</th><th>Message</th><th>Details</th></tr></thead>
    <tbody>{activity_rows or '<tr><td colspan="6">No persisted activity yet.</td></tr>'}</tbody></table></div></section>

    <div class="health-sections">
    <section><h2>Publishing activity</h2><p>{publishing['targets']} channels / groups · {publishing['rules']} rules</p>
    <table><thead><tr><th>Type</th><th>Status</th><th>Count</th></tr></thead>
    <tbody>{publish_rows or '<tr><td colspan="3">No publishing attempts.</td></tr>'}</tbody></table></section>
    <section><h2>Recent database edits</h2><div class="scroll"><table><thead><tr><th>Time</th><th>Admin</th><th>Row</th><th>Column</th><th>Before</th><th>After</th></tr></thead>
    <tbody>{edit_rows or '<tr><td colspan="6">No back-office edits yet.</td></tr>'}</tbody></table></div></section>
    </div>
    </body></html>'''
    return web.Response(text=content, content_type="text/html")




def _operations_redirect(*, notice=None, error=None):
    query = {}
    if notice:
        query["notice"] = str(notice)[:500]
    if error:
        query["error"] = str(error)[:1000]
    suffix = "?" + urlencode(query) if query else ""
    raise web.HTTPSeeOther("/operations" + suffix)


def _operation_state_box(label, state, result_label="Result"):
    status = state.get("status") or "idle"
    result = state.get("result")
    error = state.get("error")
    details = ""
    if result is not None:
        if isinstance(result, dict):
            counters = "".join(
                f'<span>{_escape(key.replace("_", " ").title())}: <strong>{_escape(result[key])}</strong></span>'
                for key in ("found", "processed", "sent", "active", "pending_review", "publication_unknown", "publication_other", "already_existed", "failed", "blocked", "rejected", "retry", "remaining")
                if key in result
            )
            details += f'<div class="ops-result-metrics">{counters}</div>'
        details += f'<details class="op-result"><summary>{_escape(result_label)} · technical details</summary><pre>{_activity_details(result)}</pre></details>'
    if error:
        details += f'<div class="op-error"><strong>Error:</strong> {_escape(error)}</div>'
    return f"""<div class="op-state">
        <div><strong>{_escape(label)}</strong> {_health_badge(status)}</div>
        <div class="muted">Started: {_escape(state.get('started_at') or '—')} · Finished: {_escape(state.get('finished_at') or '—')}</div>
        {details}</div>"""


async def operations_page(request):
    operations = request.app["operations"]
    csrf = _escape(request["session"]["csrf"])
    report = backoffice_health.snapshot()
    pipeline = report["pipeline"]
    states = operations.states()
    cargo_report = report.get("advertio_cargo") or {}
    cargo_state = states.get("advertio_cargo", {"status": "idle", "result": None, "error": None})
    probe_state = states.get("advertio_probe", {"status": "idle", "result": None, "error": None})

    try:
        accounts = await operations.list_accounts()
        account_error = None
    except Exception as exc:
        accounts = []
        account_error = f"{exc.__class__.__name__}: {exc}"

    connected_account = operations.connected_account()
    account_names = [str(item.get("session") or "") for item in accounts if item.get("session")]
    account_options = "".join(
        f'<option value="{_escape(name)}" {"selected" if name == connected_account else ""}>{_escape(name)}</option>'
        for name in account_names
    )
    account_select = (
        f'<select name="account" required><option value="">Select account</option>{account_options}</select>'
        if account_names else '<select name="account" disabled><option>No authorized accounts</option></select>'
    )

    try:
        classification = operations.classification_status()
    except Exception:
        classification = {
            "pending": pipeline["classification_pending"],
            "processing": 0,
            "classified": 0,
            "failed": pipeline["classification_failed"],
            "eligible_pending": pipeline["classification_pending"],
        }

    try:
        crawler_status = operations.crawler_status()
    except Exception as exc:
        crawler_status = {"active_jobs": 0, "job_keys": [], "error": str(exc)}

    try:
        channel_data = operations.channel_data()
        channel_error = None
    except Exception as exc:
        channel_data = {}
        channel_error = f"{exc.__class__.__name__}: {exc}"

    try:
        transfer_status = operations.transfer_status()
        transfer_error = None
    except Exception as exc:
        transfer_status = {"total": 0, "sent": 0, "waiting": 0, "failed": 0}
        transfer_error = f"{exc.__class__.__name__}: {exc}"

    try:
        transfer_page = max(1, int(request.query.get("transfer_page", "1")))
    except (TypeError, ValueError):
        transfer_page = 1
    transfer_page_size = 20
    try:
        transfer_browser = operations.transfer_ads(
            limit=transfer_page_size,
            offset=(transfer_page - 1) * transfer_page_size,
        )
        transfer_records = transfer_browser["records"]
        transfer_total = int(transfer_browser["total"])
        transfer_browser_error = None
    except Exception as exc:
        transfer_records = []
        transfer_total = 0
        transfer_browser_error = f"{exc.__class__.__name__}: {exc}"
    transfer_pages = max(1, (transfer_total + transfer_page_size - 1) // transfer_page_size)
    if transfer_page > transfer_pages:
        transfer_page = transfer_pages

    notice = request.query.get("notice", "")
    error = request.query.get("error", "")
    banner = ""
    if notice:
        banner += f'<p class="ops-notice">{_escape(notice)}</p>'
    if error:
        banner += f'<p class="ops-error">{_escape(error)}</p>'

    def action_form(action, button, *, extra="", disabled=False, danger=False, confirm=None):
        disabled_attr = " disabled" if disabled else ""
        cls = ' class="danger"' if danger else ""
        confirm_attr = f' data-confirm="{_escape(confirm)}"' if confirm else ""
        return f"""<form method="post" action="/operations/action" class="inline op-action">
            <input type="hidden" name="csrf" value="{csrf}">
            <input type="hidden" name="action" value="{_escape(action)}">{extra}
            <button{cls}{confirm_attr}{disabled_attr}>{_escape(button)}</button></form>"""

    processing_running = states["processing"]["status"] in {"queued", "running", "stopping"}
    classification_running = states["classification"]["status"] in {"queued", "running", "stopping"}
    ai_running = states["ai"]["status"] in {"queued", "running", "stopping"}
    advertio_running = states["advertio"]["status"] in {"queued", "running", "stopping"}
    cargo_running = cargo_state["status"] in {"queued", "running", "stopping"}
    groq_running = states["groq"]["status"] in {"queued", "running", "stopping"}
    pipeline_busy = processing_running or classification_running or ai_running or advertio_running or cargo_running or states.get("advertio_jobs", {}).get("status") in {"queued", "running", "stopping"}

    processing_controls = action_form(
        "run_processing", "Run Processing", disabled=pipeline_busy
    )
    if processing_running:
        processing_controls += action_form("stop_processing", "Stop Processing", danger=True)

    batch_input = (
        f'<label>Batch size<input type="number" name="batch_size" min="1" '
        f'value="{int(config.AI_CLASSIFICATION_BATCH_SIZE)}"></label>'
    )
    classification_controls = action_form(
        "run_classification",
        "Run Classification",
        extra=batch_input,
        disabled=pipeline_busy,
    )
    classification_controls += action_form(
        "retry_classification",
        "Retry Failed",
        disabled=pipeline_busy or int(classification.get("failed") or 0) == 0,
    )
    classification_controls += action_form(
        "retry_invalid_classification",
        "Retry Invalid AI Output",
        disabled=pipeline_busy or int(classification.get("failed") or 0) == 0,
    )
    if classification_running:
        classification_controls += action_form(
            "stop_classification", "Stop Classification", danger=True
        )

    ai_account_select = account_select.replace('name="account"', 'name="account"')
    ai_controls = action_form(
        "run_ai",
        "Run AI Extraction",
        extra=(
            f'<label>Telegram account{ai_account_select}</label>'
            '<label>Messages to extract this run'
            '<input type="number" name="max_messages" min="1" max="1000" '
            'value="100" required></label>'
            '<span class="muted">Total messages for this manual run (1–1000). '
            'The automatic extraction schedule is unchanged.</span>'
        ),
        disabled=pipeline_busy or not account_names or not config.AI_EXTRACTION_ENABLED,
    )
    ai_controls += '<details class="ops-recovery"><summary>Retry &amp; recover skipped Jobs</summary><p class="muted">Requeue first, then run AI Extraction. Historical delivery uses Jobs backfill separately.</p>'
    ai_controls += action_form(
        "retry_invalid_extraction",
        "Retry Invalid AI Extraction",
        disabled=pipeline_busy or int(pipeline.get("ai_failed") or 0) == 0,
    )
    ai_controls += action_form(
        "retry_failed_extraction",
        "Retry Failed Extraction (includes legacy errors)",
        disabled=pipeline_busy or int(pipeline.get("ai_failed") or 0) == 0,
        confirm="Requeue all failed AI extraction rows, including legacy failures with unknown causes?",
    )
    ai_controls += action_form(
        "requeue_disabled_jobs_extractions",
        "Requeue Jobs skipped while AI was disabled",
        extra='<label>Batch size<input type="number" name="limit" min="1" max="1000" value="100"></label>',
        disabled=pipeline_busy or not config.is_ai_extraction_enabled("joblist"),
        confirm="Return only unextracted Jobs skipped because Jobs AI was disabled to the AI queue? This does not send them to Advertio.",
    )
    ai_controls += "</details>"
    if ai_running:
        ai_controls += action_form("stop_ai", "Stop AI Extraction", danger=True)

    advertio_controls = action_form(
        "run_advertio",
        "Send eligible ads to Advertio",
        extra=(
            '<label>Limit<input type="number" name="limit" min="1" value="100"></label>'
            f'<label>Telegram account for missing photos{account_select}</label>'
        ),
        disabled=pipeline_busy or not config.ADVERTIO_INGEST_ENABLED,
        confirm="Send eligible existing housing listings to Advertio now?",
    )

    # Advertio website cargo is independent of the Telegram @advertio_cargo
    # channel and of the Housing ingest worker. No API calls on page load.
    cargo_enabled = bool(cargo_report.get("enabled"))
    cargo_key_ready = bool(cargo_report.get("key_configured"))
    cargo_controls = action_form(
        "run_advertio_cargo",
        "Send Cargo to Advertio website",
        extra='<label>Max cargo ads<input type="number" name="limit" min="1" max="100" value="10"></label>',
        disabled=pipeline_busy or not cargo_enabled or not cargo_key_ready,
        confirm="Send up to this many eligible cargo listings to the Advertio API? Only new validated unique listings can auto-publish; this does not activate existing PendingReview ads.",
    )
    if cargo_running:
        cargo_controls += action_form("stop_advertio_cargo", "Stop Cargo Delivery", danger=True)
    cargo_controls += action_form(
        "probe_advertio_api", "Test Advertio API /health",
        disabled=probe_state.get("status") in {"queued", "running", "stopping"},
    )

    from backoffice_jobs import jobs_section
    jobs_html = jobs_section(report.get("advertio_jobs") or {}, action_form,
        _operation_state_box("Jobs delivery", states.get("advertio_jobs") or {}))

    cargo_alerts = []
    if not config.ADVERTIO_INGEST_ENABLED:
        cargo_alerts.append("TELCLAW_ADVERTIO_INGEST_ENABLED=false: the parent ingest pipeline is disabled.")
    elif not config.ADVERTIO_CARGO_ENABLED:
        cargo_alerts.append("TELCLAW_ADVERTIO_CARGO_ENABLED=false: cargo website ingestion is disabled.")
    if not cargo_key_ready:
        cargo_alerts.append("TELCLAW_ADVERTIO_INGEST_KEY is missing. Set it on the server; do not paste it into Back Office.")
    if cargo_report.get("paused_until"):
        cargo_alerts.append("API cooldown active until " + str(cargo_report["paused_until"]) + " (UTC).")
    if cargo_report.get("processed", 0) == 0:
        cargo_alerts.append("No AI-processed transferlist records found. Check the AI Extraction Queue first.")
    if cargo_report.get("ai_failed", 0):
        cargo_alerts.append(str(cargo_report["ai_failed"]) + " cargo extraction(s) failed; use Retry Invalid AI Extraction where applicable.")
    if cargo_report.get("sent", 0) and not cargo_report.get("auto_publish"):
        cargo_alerts.append("Successful API submission is not public publication: cargo autoPublish=false; approve PendingReview leads in Advertio.")
    cargo_alert_html = "".join('<p class="ops-error">' + _escape(item) + '</p>' for item in cargo_alerts)
    cargo_error_html = ('<p class="ops-error">Last recorded cargo rejection (may be historical): ' + _escape(cargo_report["last_error"]) + '</p>'
        if cargo_report.get("last_error") else "")
    cargo_rows = []
    for item in cargo_report.get("recent", []):
        status = str(item.get("status") or "waiting")
        row_id = int(item.get("row_id") or 0)
        retry_button = (
            action_form("requeue_advertio_cargo", "Requeue",
                extra='<input type="hidden" name="row_id" value="' + str(row_id) + '">',
                disabled=pipeline_busy,
                confirm="Only retry after correcting the rejected cargo data. Requeue this record?")
            if status == "rejected" and row_id > 0 else ""
        )
        route = (
            (item.get("origin_city") or item.get("origin_country") or "?")
            + " → " + (item.get("destination_city") or item.get("destination_country") or "?")
        )
        cargo_rows.append(
            "<tr><td>" + _escape(str(item.get("message_id") or "")) + "</td>"
            "<td>@" + _escape(item.get("channel_username") or "") + "</td>"
            "<td>" + _escape(route) + "</td>"
            "<td>" + _escape(item.get("departure_date") or "Undated") + "</td>"
            "<td>" + _escape(str(item.get("display_status") or status).replace("_", " ")) + "</td>"
            "<td>" + _escape((item.get("remote_status") or "Unknown") if status in ("sent", "already_existed") else "—") + "</td>"
            "<td>" + _escape(item.get("lead_id") or "—") + "</td>"
            "<td>" + _escape(item.get("blocked_reason") or item.get("error") or item.get("next_attempt_at") or "") + "</td>"
            "<td>" + retry_button + "</td></tr>"
        )
    cargo_table = (
        '<div style="overflow-x:auto"><table><thead><tr><th>Telegram ID</th><th>Source</th>'
        '<th>Route</th><th>Trip date</th><th>API status</th><th>Publication at ingest</th><th>Lead ID</th><th>Error / retry</th><th>Action</th>'
        '</tr></thead><tbody>' + "".join(cargo_rows) + '</tbody></table></div>'
        if cargo_rows else '<p class="muted">No processed cargo records found in SQLite.</p>'
    )

    cargo_ai_failures = "".join(
        "<tr><td>" + _escape(str(item.get("message_id") or "")) + "</td>"
        "<td>@" + _escape(item.get("channel_username") or "") + "</td>"
        "<td>" + _escape(item.get("ai_error") or "unknown") + "</td></tr>"
        for item in cargo_report.get("recent_ai_failed", [])
    )
    cargo_ai_table = (
        '<h3>Recent Cargo AI Extraction Failures</h3>'
        '<p class="muted">These messages never reached the Advertio API. Use the AI retry controls above.</p>'
        '<div style="overflow-x:auto"><table><thead><tr><th>Telegram ID</th>'
        '<th>Source</th><th>AI error</th></tr></thead><tbody>'
        + cargo_ai_failures + '</tbody></table></div>'
        if cargo_ai_failures else ""
    )

    groq_controls = action_form(
        "run_groq", "Test Groq connection", disabled=groq_running
    )

    categories = []
    channel_groups = []

    def channel_source_cell(item):
        username = str(item.get("username") or "").strip().lstrip("@")
        if username:
            return "@" + _escape(username)
        invite = str(item.get("invite_link") or "").strip()
        if re.fullmatch(r"https://t\.me/\+[A-Za-z0-9_-]+", invite):
            return (f'<a href="{_escape(invite)}" target="_blank" '
                    'rel="noopener noreferrer">Private invite (not scheduled)</a>')
        return "Not scheduled (missing username)"

    for category, items in channel_data.items():
        categories.append(
            f'<label class="check"><input type="checkbox" name="category" value="{_escape(category)}"> {_escape(category)}</label>'
        )
        rows = "".join(
            f"<tr><td>{channel_source_cell(item)}</td><td>{_escape(item.get('name') or '—')}</td>"
            f"<td>{_escape(item.get('description') or '—')}</td></tr>"
            for item in (items or []) if isinstance(item, dict)
        )
        empty_rows = '<tr><td colspan="3">No channels.</td></tr>'
        channel_groups.append(
            f"<details><summary>{_escape(category)} · {len(items or [])} channel(s)</summary>"
            f'<div class="scroll"><table><thead><tr><th>Channel</th><th>Name</th><th>Description</th></tr></thead>'
            f"<tbody>{rows or empty_rows}</tbody></table></div></details>"
        )

    today = date.today().isoformat()
    crawl_disabled = not account_names or not categories
    crawl_form = f"""<form method="post" action="/operations/action" class="ops-form">
        <input type="hidden" name="csrf" value="{csrf}">
        <input type="hidden" name="action" value="start_crawler">
        <label>Telegram account{account_select}</label>
        <fieldset><legend>Categories</legend><div class="checks">{''.join(categories) or 'No categories configured.'}</div></fieldset>
        <label>Crawl mode<select name="crawl_mode"><option value="all">All messages</option>
        <option value="photos_only">Only messages containing photos</option></select></label>
        <label>From date<input type="date" name="from_date" value="{today}" required></label>
        <label>To date<input type="date" name="to_date" value="{today}" required></label>
        <label>Crawl interval (minutes)<input type="number" name="interval_minutes" min="0.1" step="0.1"
        value="{_escape(getattr(config, 'CRAWL_INTERVAL_MINUTES', 5))}" required></label>
        <button {"disabled" if crawl_disabled else ""}>Start scheduled crawler</button>
    </form>"""
    stop_crawler = action_form(
        "stop_crawler",
        f"Stop all crawler jobs ({int(crawler_status.get('active_jobs') or 0)})",
        disabled=int(crawler_status.get("active_jobs") or 0) == 0,
        danger=True,
    )

    registration = operations.account_registration_state()
    if registration is None:
        registration_html = f"""<form method="post" action="/operations/action" class="ops-form compact">
            <input type="hidden" name="csrf" value="{csrf}">
            <input type="hidden" name="action" value="account_begin">
            <label>New session name<input name="session_name" required autocomplete="off"></label>
            <label>Phone number<input name="phone" required autocomplete="tel" placeholder="+1..."></label>
            <button>Add new account</button></form>"""
    elif registration.get("stage") == "code":
        session_name = _escape(registration.get("session"))
        registration_html = f"""<p class="muted">Telegram sent a verification code for session <strong>{session_name}</strong>.</p>
            <form method="post" action="/operations/action" class="ops-form compact">
            <input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="action" value="account_code">
            <input type="hidden" name="session_name" value="{session_name}">
            <label>Verification code<input name="code" required autocomplete="one-time-code"></label><button>Verify code</button></form>
            {action_form("account_cancel", "Cancel account setup", extra=f'<input type="hidden" name="session_name" value="{session_name}">', danger=True)}"""
    else:
        session_name = _escape(registration.get("session"))
        registration_html = f"""<p class="muted">Two-step verification is required for session <strong>{session_name}</strong>.</p>
            <form method="post" action="/operations/action" class="ops-form compact">
            <input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="action" value="account_password">
            <input type="hidden" name="session_name" value="{session_name}">
            <label>2FA password<input type="password" name="password" required autocomplete="current-password"></label>
            <button>Complete account login</button></form>
            {action_form("account_cancel", "Cancel account setup", extra=f'<input type="hidden" name="session_name" value="{session_name}">', danger=True)}"""

    account_rows = "".join(
        f"<tr><td>{_escape(item.get('session'))}</td><td>{_escape((item.get('meta') or {}).get('username') or '—')}</td>"
        f"<td>{'connected' if item.get('session') == connected_account else 'available'}</td></tr>"
        for item in accounts
    )
    connect_controls = (
        action_form(
            "connect_account",
            "Select / switch account",
            extra=f'<label>Account{account_select}</label>',
            disabled=not account_names,
        )
        + action_form(
            "disconnect_account",
            "Disconnect active account",
            disabled=not connected_account,
            danger=True,
        )
    )

    operational_activity = [
        row for row in report.get("activity", [])
        if str(row.get("source") or "") == "backoffice.operations"
    ][:30]
    activity_rows = "".join(
        f"""<tr><td>{_escape(row.get('created_at') or '—')}</td><td>{_escape(row.get('kind') or '—')}</td>
        <td>{_health_badge(row.get('level') or 'INFO')}</td><td>{_escape(row.get('message') or '—')}</td>
        <td><details><summary>View details</summary><pre>{_activity_details(row.get('details_data'))}</pre></details></td></tr>"""
        for row in operational_activity
    )

    transfer_summary = (
        f"Total: {int(transfer_status.get('total') or 0):,} · Sent: {int(transfer_status.get('sent') or 0):,} · "
        f"Waiting: {int(transfer_status.get('waiting') or 0):,} · Failed: {int(transfer_status.get('failed') or 0):,}"
    )
    transfer_rows = "".join(
        f"""<tr><td>{int(record.get('processed_message_id') or 0)}</td>
        <td>@{_escape(record.get('channel_username') or 'unknown')}</td>
        <td>{_escape(record.get('origin_city') or record.get('origin_country') or '—')} → {_escape(record.get('destination_city') or record.get('destination_country') or '—')}</td>
        <td>{_escape(record.get('departure_date') or '—')}</td>
        <td>{_escape(record.get('price') if record.get('price') is not None else '—')} {_escape(record.get('currency') or '')}</td>
        <td>{_escape(record.get('contact') or '—')}</td>
        <td>{_health_badge(record.get('delivery_status') or 'waiting')}</td></tr>"""
        for record in transfer_records
    )
    transfer_nav = []
    if transfer_page > 1:
        transfer_nav.append(f'<a href="/operations?transfer_page={transfer_page - 1}">Previous 20</a>')
    if transfer_page < transfer_pages:
        transfer_nav.append(f'<a href="/operations?transfer_page={transfer_page + 1}">Next 20</a>')
    transfer_nav_html = " · ".join(transfer_nav) or "—"

    running_names = [name.replace("_", " ").title() for name, state in states.items()
                     if state.get("status") in {"queued", "running", "stopping"}]
    running_html = ('<div class="ops-running" role="status">Running: ' +
                    _escape(", ".join(running_names)) +
                    ' · Status refreshes every 10 seconds while forms are untouched.</div>') if running_names else ""

    content = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1"><title>Telclaw · Operations</title>
    <style>{_DATA_CSS}
    body{{max-width:1500px}}.ops-intro{{margin:1rem 0;padding:1rem 1.1rem;border:1px solid #cdddf3;border-radius:12px;background:#f5f8ff}}
    .ops-intro h2{{margin:.1rem 0 .45rem}}.ops-jump-nav{{display:flex;gap:.45rem;flex-wrap:wrap;margin-top:.8rem}}
    .ops-jump-nav a{{display:inline-block;padding:.45rem .65rem;border-radius:7px;background:#e5edfb;color:#174f9c;text-decoration:none;font-weight:600;font-size:.9rem}}
    .ops-section{{margin:1.1rem 0;padding:1rem;border:1px solid #dce4ef;border-radius:14px;background:#f8fafc;scroll-margin-top:1rem}}
    .ops-section>h2{{margin:.1rem 0 .35rem}}.ops-section>.muted{{margin:.35rem 0 .9rem}}
    .ops-help{{margin:.8rem 0;padding:.7rem .85rem;border:1px solid #dce4ef;border-radius:9px;background:#f8faff}}
    .ops-help summary{{cursor:pointer;font-weight:600}}.ops-help li{{margin:.3rem 0}}
    .ops-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(330px,1fr));gap:1rem}}
    .op-card{{border:1px solid #dce4ef;border-radius:12px;background:#fff;padding:1rem}}
    .op-card h2{{margin-top:0}}.op-actions{{display:flex;gap:.5rem;align-items:end;flex-wrap:wrap}}
    .op-action{{display:flex;gap:.45rem;align-items:end;flex-wrap:wrap;border:0;padding:0;margin:.45rem 0}}
    .op-action label,.ops-form label{{display:grid;gap:.25rem;font-size:.86rem;color:#536479}}
    .op-action input,.op-action select,.ops-form input,.ops-form select{{padding:.45rem;border:1px solid #c8d3e2;border-radius:7px}}
    .op-state{{background:#f8faff;border-radius:9px;padding:.7rem;margin:.6rem 0}}.op-state pre{{margin:.4rem 0 0;max-height:220px;overflow:auto}}
    .op-error,.ops-error{{background:#ffe0da;color:#8d281b;padding:.65rem;border-radius:8px;margin:.5rem 0}}
    .ops-notice{{background:#d9f4e5;color:#17633e;padding:.65rem;border-radius:8px}}.ops-form{{display:grid;grid-template-columns:repeat(2,minmax(180px,1fr));gap:.7rem}}
    .ops-form fieldset{{grid-column:1/-1;border:1px solid #dce4ef;border-radius:8px}}.ops-form button{{align-self:end}}
    .ops-form.compact{{grid-template-columns:repeat(auto-fit,minmax(220px,1fr));align-items:end}}.checks{{display:flex;gap:.7rem;flex-wrap:wrap}}
    .checks .check{{display:flex;align-items:center;gap:.3rem}}.ops-links{{display:flex;gap:.6rem;flex-wrap:wrap}}
    .ops-links a{{display:inline-block;padding:.5rem .7rem;border-radius:7px;background:#eef4ff;color:#1957b8;text-decoration:none;font-weight:600}}
    @media(max-width:760px){{.ops-form{{grid-template-columns:1fr}}}}
    {OPERATIONS_CSS}
    </style>{SHARED_STYLE}</head><body data-ops-running="{str(operations.any_running()).lower()}">{page_header('operations', 'Telclaw · Operations')}
    {banner}
    <section class="ops-intro" aria-labelledby="ops-guide-title">
      <div><h2 id="ops-guide-title">How to use Operations</h2>
      <p>Prepare ads → extract with AI → deliver to the matching Advertio queue.</p>
      <p class="muted">AI success and public publication are separate outcomes.</p></div>
      <a href="/settings">Configuration →</a>
    </section>
    {running_html}
    <div class="ops-overview" aria-label="Queue overview">
      <div class="ops-metric"><strong>{int(pipeline['processing_pending']):,}</strong><span>Awaiting processing</span></div>
      <div class="ops-metric"><strong>{int(pipeline['classification_pending']):,}</strong><span>Awaiting classification</span></div>
      <div class="ops-metric"><strong>{int(pipeline['ai_pending']):,}</strong><span>Awaiting AI extraction</span></div>
      <div class="ops-metric"><strong>{int(pipeline['ai_failed']):,}</strong><span>AI failures to review</span></div>
    </div>
    <div class="ops-workspace">
    <nav class="ops-sidebar" aria-label="Operations sections">
      <h2>Prepare</h2><a href="#pipeline">Processing &amp; AI</a>
      <h2>Deliver</h2><a href="#advertio-jobs">Jobs</a><a href="#advertio-delivery">Housing</a><a href="#advertio-cargo">Cargo</a>
      <h2>Manage</h2><a href="#crawler">Scheduled crawler</a><a href="#accounts">Telegram accounts</a>
      <a href="#channels">Source channels</a><a href="#unsent-transfer-ads">Transfer queue</a>
      <a href="#diagnostics">Diagnostics</a><a href="#settings">Settings &amp; health</a><a href="#activity">Operation history</a>
    </nav>

    <section class="ops-section" id="pipeline">
      <h2>1. Process incoming ads</h2>
      <p class="muted">These queues prepare records before delivery. Use Processing first, then Classification, then AI Extraction. Review failed counts before retrying.</p>
      <div class="ops-grid">
      <section class="op-card"><h2>Information Processing Queue</h2>
        <p>Pending: <strong>{int(pipeline['processing_pending']):,}</strong> · Failed: <strong>{int(pipeline['processing_failed']):,}</strong></p>
        {_operation_state_box("Processing", states["processing"])}
        <div class="op-actions">{processing_controls}</div></section>

      <section class="op-card"><h2>AI Category Classification</h2>
        <p>Eligible pending: <strong>{int(classification.get('eligible_pending') or 0):,}</strong> ·
        Processing: <strong>{int(classification.get('processing') or 0):,}</strong> · Failed: <strong>{int(classification.get('failed') or 0):,}</strong></p>
        {_operation_state_box("Classification", states["classification"])}
        <div class="op-actions">{classification_controls}</div></section>

      <section class="op-card"><h2>AI Extraction Queue</h2>
        <p>Pending: <strong>{int(pipeline['ai_pending']):,}</strong> · Failed: <strong>{int(pipeline['ai_failed']):,}</strong> ·
        Enabled: <strong>{'yes' if config.AI_EXTRACTION_ENABLED else 'no'}</strong></p>
        {_operation_state_box("AI extraction", states["ai"])}
        <p class="ops-disabled-help">Controls are unavailable while a pipeline operation is active. Jobs recovery also requires both AI extraction and Jobs extraction enabled in <a href="/settings">Settings</a>.</p><div class="op-actions">{ai_controls}</div></section>

      </div>
    </section>

    {jobs_html}
    <section class="ops-section" id="advertio-delivery">
      <h2>Housing · Advertio delivery</h2>
      <p class="muted">Send eligible existing housing listings to Advertio. Jobs and Cargo have their own sections.</p>
      <div class="ops-grid">
      <section class="op-card"><h2>Housing delivery queue</h2>
        <p>Housing pending: <strong>{int(pipeline['advertio_pending']):,}</strong> · Failed: <strong>{int(pipeline['advertio_failed']):,}</strong> ·
        Enabled: <strong>{'yes' if config.ADVERTIO_INGEST_ENABLED else 'no'}</strong></p>
        {_operation_state_box("Advertio", states["advertio"])}
        <p class="muted">Housing API delivery only. Cargo website API delivery has its own controls below.</p>
        <div class="op-actions">{advertio_controls}</div></section>

      </div></section>
    <section class="ops-section" id="advertio-cargo"><h2>Advertio Cargo — Website API</h2><div class="ops-grid"><section class="op-card">
        <p><a href="/cargo"><strong>View active cargo ads, filter records and send selected listings →</strong></a></p>
        <p class="muted">Separate from Telegram @advertio_cargo. Category: passenger-cargo. The last 30 processed cargo records are listed below.</p>
        <p>Website API: <strong>{'enabled' if cargo_enabled else 'disabled'}</strong> · API key: <strong>{'configured' if cargo_key_ready else 'missing'}</strong> ·
        Auto-publish for new ads: <strong>{'enabled' if cargo_report.get('auto_publish') else 'disabled'}</strong></p>
        <p class="muted">When enabled, every valid cargo submission requests auto-publish, including historical backfill. Advertio may still require moderation (e.g. possible duplicates). Auto-publish does not activate existing PendingReview listings, even if they are resubmitted.</p>
        <p>AI processed: <strong>{int(cargo_report.get('processed') or 0):,}</strong> ·
        AI failed: <strong>{int(cargo_report.get('ai_failed') or 0):,}</strong> ·
        Pending AI: <strong>{int(cargo_report.get('ai_pending') or 0):,}</strong></p>
        <p><strong>Ready to send now: {int(cargo_report.get('ready_to_send') or 0):,}</strong> ·
        Waiting (locally eligible): <strong>{int(cargo_report.get('waiting') or 0):,}</strong> ·
        Retry: <strong>{int(cargo_report.get('retry') or 0):,}</strong> ·
        Sent to API: <strong>{int(cargo_report.get('sent') or 0):,}</strong> ·
        Already existed: <strong>{int(cargo_report.get('already_existed') or 0):,}</strong> ·
        Rejected: <strong>{int(cargo_report.get('rejected') or 0):,}</strong> ·
        In-flight: <strong>{int(cargo_report.get('sending') or 0):,}</strong></p>
        <p>Publication at ingest (all locally sent records, not live status):
        { " · ".join(_escape(label) + ": <strong>" + str(int((cargo_report.get("publication_totals") or {}).get(key, 0))) + "</strong>" for key, label in (("active","Active"),("pending_review","PendingReview"),("publication_unknown","Unknown"),("publication_other","Other")) ) }</p>
        <p>Expired trips: <strong>{int(cargo_report.get('expired') or 0):,}</strong> ·
        Old undated posts: <strong>{int(cargo_report.get('stale') or 0):,}</strong> ·
        API requests today: <strong>{int(cargo_report.get('attempts_today') or 0):,}/{int(cargo_report.get('daily_limit') or config.ADVERTIO_CARGO_DAILY_LIMIT):,}</strong></p>
        <p class="muted">Destination: {_escape(cargo_report.get('base_url') or config.ADVERTIO_BASE_URL)} · Historical undated backfill: last {int(cargo_report.get('backfill_days') or 30)} days. “Sent to API” means accepted by the API, not necessarily visible publicly.</p>
        <details class="ops-help"><summary>What do these cargo statuses mean?</summary>
          <ul><li><strong>AI processed / pending / failed:</strong> extraction status before delivery.</li>
          <li><strong>Ready to send now:</strong> passes local date, route, supported-country and retry-window filters. The API still validates city names, content and duplicates.</li>
          <li><strong>Waiting:</strong> locally eligible unsent records; blocked records are counted separately. Global cooldown and budgets may still defer sends. <strong>Retry:</strong> a temporary failure will be retried.</li>
          <li><strong>Sent to API:</strong> the API accepted the listing. This is not proof that it is publicly visible.</li>
          <li><strong>Already existed:</strong> Advertio reported the same listing already exists; Telclaw will not create it again.</li>
          <li><strong>Rejected:</strong> fix the source data before using Requeue.</li>
          <li><strong>PendingReview:</strong> an existing listing awaiting moderation is not activated by turning auto-publish on.</li></ul>
          <p><a href="/settings">Open settings to review cargo auto-publish</a>.</p>
        </details>
        <p>Blocked unsent records:
        { " · ".join(_escape(key.replace("_", " ").title()) + ": <strong>" + str(int(value)) + "</strong>" for key, value in (cargo_report.get("blocked_counts") or {}).items()) or "—" }</p>
        <p class="muted">Catalog: {_escape((cargo_report.get("catalog") or {}).get("status", "missing"))} ·
        Last catalog error: {_escape((cargo_report.get("catalog") or {}).get("last_error") or "—")} ·
        Shared requests remaining: {_escape((cargo_report.get("request_budget") or {}).get("remaining", "—"))} ·
        Shared cooldown: {_escape((cargo_report.get("request_budget") or {}).get("cooldown") or "—")}</p>
        {cargo_alert_html}
        {cargo_error_html}
        {_operation_state_box("Advertio website cargo", cargo_state)}
        {_operation_state_box("Advertio API health", probe_state)}
        <div class="op-actions">{cargo_controls}</div>
        <details class="ops-recovery"><summary>Recent Cargo API records &amp; extraction failures</summary>{cargo_table}{cargo_ai_table}</details>
      </section>

      </div>
    </section>

    <section class="ops-section" id="diagnostics">
      <h2>3. Diagnostics and queue status</h2>
      <p class="muted">Use diagnostics to test connectivity. The legacy Transfer Ads queue is separate from the Advertio website cargo API.</p>
      <div class="ops-grid">
      <section class="op-card"><h2>Groq Connection Test</h2>
        {_operation_state_box("Groq diagnostic", states["groq"])}
        <div class="op-actions">{groq_controls}</div></section>

      <section class="op-card"><h2>Transfer Ads</h2>
        <p>{_escape(transfer_summary)}</p>
        {f'<p class="ops-error">{_escape(transfer_error)}</p>' if transfer_error else ''}
        <p class="muted">With Back Office enabled, terminal direct-send is intentionally replaced by rule-based publishing.</p>
        <div class="ops-links"><a href="/">Open Publishing</a></div></section>
      </div>
    </section>

    <section class="ops-section" id="unsent-transfer-ads"><h2>4. Unsent Transfer Ads</h2>
      <p class="muted">Same 20-at-a-time unsent queue browser as the terminal Transfer Ads menu.
      Page {transfer_page}/{transfer_pages} · {transfer_total:,} unsent record(s).</p>
      {f'<p class="ops-error">{_escape(transfer_browser_error)}</p>' if transfer_browser_error else ''}
      <div class="scroll"><table><thead><tr><th>Record</th><th>Source</th><th>Route</th><th>Departure</th>
      <th>Price</th><th>Contact</th><th>Legacy delivery state</th></tr></thead>
      <tbody>{transfer_rows or '<tr><td colspan="7">No unsent transfer ads.</td></tr>'}</tbody></table></div>
      <p>{transfer_nav_html}</p></section>

    <section class="ops-section" id="crawler"><h2>5. Scheduled Crawler</h2>
      <p>Active jobs: <strong>{int(crawler_status.get('active_jobs') or 0):,}</strong> · Connected account:
      <strong>{_escape(connected_account or 'none')}</strong></p>
      {crawl_form}<div class="op-actions">{stop_crawler}</div></section>

    <section class="ops-section" id="accounts"><h2>6. Telegram Accounts</h2>
      {f'<p class="ops-error">{_escape(account_error)}</p>' if account_error else ''}
      <p>Connected account: <strong>{_escape(connected_account or 'none')}</strong></p>
      <div class="op-actions">{connect_controls}</div>
      <div class="scroll"><table><thead><tr><th>Session</th><th>Telegram username</th><th>State</th></tr></thead>
      <tbody>{account_rows or '<tr><td colspan="3">No authorized Telegram sessions.</td></tr>'}</tbody></table></div>
      <h3>Add a new Telegram account</h3>{registration_html}</section>

    <section class="ops-section" id="channels"><h2>7. Crawler Channels</h2>
      {f'<p class="ops-error">{_escape(channel_error)}</p>' if channel_error else ''}
      <p class="muted">This is the same read-only channel inventory shown by the terminal Channel Management screen.</p>
      {''.join(channel_groups) or '<p>No channel groups configured.</p>'}</section>

    <section class="ops-section" id="settings"><h2>8. Settings &amp; System Health</h2>
      <p class="muted">Terminal settings are represented by the full Back Office settings editor.</p>
      <div class="ops-links"><a href="/settings">Open Settings</a><a href="/health">Open System Health</a></div></section>

    <section class="ops-section" id="activity"><h2>9. Operation history</h2>
      <div class="scroll"><table><thead><tr><th>Time (UTC)</th><th>Operation</th><th>Level</th><th>Message</th><th>Details</th></tr></thead>
      <tbody>{activity_rows or '<tr><td colspan="5">No Back Office operations have run yet.</td></tr>'}</tbody></table></div></section>
    </div>
    <form method="post" action="/logout"><input type="hidden" name="csrf" value="{csrf}">
      <button class="secondary">Log out of Back Office</button></form>
    <script nonce="{request['csp_nonce']}">
    document.querySelectorAll('[data-confirm]').forEach(button=>button.closest('form').addEventListener('submit',event=>{{
      if(!confirm(button.dataset.confirm)) event.preventDefault();
    }}));
    </script>
    <script nonce="{request['csp_nonce']}">{OPERATIONS_JS}</script>
    </body></html>"""
    return web.Response(text=content, content_type="text/html")


async def operations_action(request):
    operations = request.app["operations"]
    data = await request.post()
    action = str(data.get("action") or "").strip()
    admin_id = request["session"]["admin_id"]
    try:
        if action == "run_processing":
            operations.start_processing(admin_id)
            _operations_redirect(notice="Processing queue started.")
        if action == "stop_processing":
            if not operations.request_stop("processing"):
                raise ValueError("Processing is not running")
            _operations_redirect(notice="Processing stop requested.")

        if action == "run_classification":
            batch_size = int(data.get("batch_size") or config.AI_CLASSIFICATION_BATCH_SIZE)
            operations.start_classification(batch_size, admin_id)
            _operations_redirect(notice=f"Classification started with batch size {batch_size}.")
        if action == "stop_classification":
            if not operations.request_stop("classification"):
                raise ValueError("Classification is not running")
            _operations_redirect(notice="Classification stop requested.")
        if action == "retry_classification":
            retried = await operations.retry_failed_classifications(admin_id)
            _operations_redirect(notice=f"Requeued {retried} failed classification(s).")
        if action == "retry_invalid_classification":
            retried = await operations.retry_failed_classifications(admin_id, invalid_output_only=True)
            _operations_redirect(notice=f"Requeued {retried} invalid AI output classification(s).")

        if action == "retry_invalid_extraction":
            retried = await operations.retry_failed_extractions(admin_id, invalid_output_only=True)
            _operations_redirect(notice=f"Requeued {retried} invalid-output AI extraction(s).")
        if action == "retry_failed_extraction":
            retried = await operations.retry_failed_extractions(admin_id)
            _operations_redirect(notice=f"Requeued {retried} failed AI extraction(s).")
        if action == "requeue_disabled_jobs_extractions":
            count = await operations.requeue_disabled_jobs_extractions(
                limit=int(data.get("limit") or 100), requested_by=admin_id,
            )
            _operations_redirect(notice=f"Requeued {count} skipped Jobs. Run AI Extraction to process them; Advertio backfill is separate.")
        if action == "requeue_missing_jobs_extractions":
            count = await operations.requeue_missing_jobs_extractions(
                limit=int(data.get("limit") or 100), requested_by=admin_id,
            )
            _operations_redirect(notice=f"Requeued {count} Jobs with missing extraction data. Run AI Extraction, then inspect Jobs admission again.")
        if action == "run_ai":
            max_messages = int(data.get("max_messages") or 100)
            operations.start_ai(data.get("account"), admin_id, max_messages=max_messages)
            _operations_redirect(notice=f"AI extraction started (up to {max_messages} messages).")
        if action == "stop_ai":
            if not operations.request_stop("ai"):
                raise ValueError("AI extraction is not running")
            _operations_redirect(notice="AI extraction stop requested.")

        if action == "run_advertio":
            operations.start_advertio(
                limit=int(data.get("limit") or 100),
                account_name=data.get("account"),
                requested_by=admin_id,
            )
            _operations_redirect(notice="Advertio delivery started.")

        if action == "probe_advertio_api":
            operations.start_advertio_probe(requested_by=admin_id)
            _operations_redirect(notice="Advertio API health check started. No listing is sent.")
        if action in {"run_advertio_jobs", "backfill_advertio_jobs"}:
            operations.start_advertio_jobs(limit=int(data.get("limit") or 5), requested_by=admin_id,
                backfill=action == "backfill_advertio_jobs")
            _operations_redirect(notice="Jobs delivery started using normal validation and queue rules.")
        if action == "stop_advertio_jobs":
            operations.stop_advertio_jobs()
            _operations_redirect(notice="Jobs stop requested; in-flight HTTP calls finish safely.")
        if action == "requeue_advertio_jobs":
            operations.requeue_advertio_jobs(int(data.get("message_row_id") or 0), requested_by=admin_id)
            _operations_redirect(notice="Corrected Jobs record requeued for full validation.")
        if action == "resume_advertio_jobs":
            from delivery.advertio_jobs import AdvertioJobsService
            AdvertioJobsService.resume()
            _operations_redirect(notice="Jobs API fault acknowledged; validation still applies.")
        if action == "run_advertio_cargo":
            operations.start_advertio_cargo(
                limit=int(data.get("limit") or 10),
                requested_by=admin_id,
            )
            _operations_redirect(notice="Cargo-only website API delivery started. Check the result below.")
        if action == "stop_advertio_cargo":
            if not operations.request_stop("advertio_cargo"):
                raise ValueError("Cargo delivery is not running")
            _operations_redirect(notice="Cargo delivery stop requested.")
        if action == "requeue_advertio_cargo":
            operations.requeue_rejected_cargo(
                int(data.get("row_id") or 0), requested_by=admin_id,
            )
            _operations_redirect(notice="Rejected cargo requeued. Correct its source fields before sending.")

        if action == "run_groq":
            operations.start_groq_test(admin_id)
            _operations_redirect(notice="Groq connection test started.")

        if action == "start_crawler":
            from_date = date.fromisoformat(str(data.get("from_date") or ""))
            to_date = date.fromisoformat(str(data.get("to_date") or ""))
            await operations.start_crawler(
                account_name=data.get("account"),
                categories=data.getall("category", []),
                from_date=from_date,
                to_date=to_date,
                interval_minutes=float(data.get("interval_minutes") or config.CRAWL_INTERVAL_MINUTES),
                crawl_mode=str(data.get("crawl_mode") or "all"),
                requested_by=admin_id,
            )
            _operations_redirect(notice="Scheduled crawler started.")
        if action == "stop_crawler":
            stopped = operations.stop_crawler(admin_id)
            _operations_redirect(notice=f"Stopped {stopped} crawler job(s).")

        if action == "connect_account":
            await operations.connect_account(data.get("account"), admin_id)
            _operations_redirect(notice=f"Telegram account '{data.get('account')}' selected.")
        if action == "disconnect_account":
            await operations.disconnect_account(admin_id)
            _operations_redirect(notice="Active Telegram account disconnected.")

        if action == "account_begin":
            result = await operations.begin_account_registration(
                data.get("session_name"),
                data.get("phone"),
            )
            _operations_redirect(notice=f"Verification code requested for session '{result['session']}'.")
        if action == "account_code":
            result = await operations.submit_account_code(
                data.get("session_name"),
                data.get("code"),
            )
            if result.get("stage") == "password":
                _operations_redirect(notice="Telegram requires the account's 2FA password.")
            _operations_redirect(notice=f"Telegram account '{result['session']}' added.")
        if action == "account_password":
            result = await operations.submit_account_password(
                data.get("session_name"),
                data.get("password"),
            )
            _operations_redirect(notice=f"Telegram account '{result['session']}' added.")
        if action == "account_cancel":
            await operations.cancel_account_registration(data.get("session_name"))
            _operations_redirect(notice="Telegram account setup cancelled.")

        raise ValueError("Unknown operation")
    except web.HTTPException:
        raise
    except (ValueError, RuntimeError, PermissionError) as exc:
        _operations_redirect(error=str(exc))
    except Exception as exc:
        _operations_redirect(error=f"{exc.__class__.__name__}: {exc}")


def _normalization_target_options(selected=""):
    options = []
    for category, fields in data_normalizer.aliasable_fields().items():
        for field in fields:
            target = f"{category}.{field}"
            label = f"{category} · {field}"
            options.append(
                f'<option value="{_escape(target)}" {"selected" if target == selected else ""}>{_escape(label)}</option>'
            )
    return "".join(options)


def _normalization_rule_card(rule, csrf, *, show_matches=False, count_link=""):
    target = f"{rule['category']}.{rule['field_name']}"
    if show_matches:
        try:
            matches = data_normalizer.count_current_matches(rule["id"])
        except (ValueError, TypeError):
            matches = 0
        matches_html = f'<span class="match-count">{matches} existing value(s) would change</span>'
    else:
        matches_html = f'<a href="{_escape(count_link)}">Check affected rows</a>'
    null_checked = rule.get("canonical_value") is None
    source = "Built-in seed" if rule.get("created_by") is None else f"Admin {rule.get('created_by')}"
    return f'''<article class="alias-card" id="alias-{int(rule['id'])}"><form method="post" action="/normalization/save">
        <input type="hidden" name="csrf" value="{csrf}">
        <input type="hidden" name="id" value="{int(rule['id'])}">
        <label>Field<select name="target" required>{_normalization_target_options(target)}</select></label>
        <label>Alias<input name="alias" value="{_escape(rule.get('alias'))}" required></label>
        <label>Canonical<input name="canonical" value="{_escape(rule.get('canonical_value') or '')}"
            {"disabled" if null_checked else ""}></label>
        <label class="check"><input type="checkbox" name="map_to_null" value="1"
            {"checked" if null_checked else ""}> Map to NULL / ambiguous</label>
        <label>Country scope (optional ISO2)<input name="country_iso2"
            value="{_escape(rule.get('country_iso2') or '')}" maxlength="2" placeholder="DE"></label>
        <label>Notes<input name="notes" value="{_escape(rule.get('notes') or '')}" maxlength="1000"></label>
        <label class="check"><input type="checkbox" name="enabled" value="1"
            {"checked" if rule.get('enabled') else ""}> Enabled</label>
        <div class="alias-actions"><button>Save</button>
        {matches_html}
        <span class="muted">{_escape(source)}</span></div></form>
        <form method="post" action="/normalization/delete" class="inline delete-alias">
        <input type="hidden" name="csrf" value="{csrf}">
        <input type="hidden" name="id" value="{int(rule['id'])}">
        <button class="danger" data-confirm="Delete this normalization rule? Existing canonicalized rows are not automatically reverted.">Delete</button>
        </form></article>'''


async def normalization_page(request):
    csrf = _escape(request["session"]["csrf"])
    # Listing every alias previously scanned the whole category table for
    # each rule and rendered hundreds of forms, even when never viewed.
    # Only count aliases on initial load; fetch 20 editable rules on demand.
    show_cargo = request.query.get("view") == "cargo"
    load_rules = request.query.get("rules") == "1"
    page_size = 20
    try:
        page_number = int(request.query.get("page", "1"))
        selected_count = int(request.query.get("count", "0"))
    except ValueError as exc:
        raise web.HTTPBadRequest(text="Invalid normalization rule page") from exc
    if page_number < 1 or page_number > 100000 or selected_count < 0:
        raise web.HTTPBadRequest(text="Invalid normalization rule page")
    total, rules = data_normalizer.paged_aliases(
        cargo_only=show_cargo, limit=page_size if load_rules else 0,
        offset=(page_number - 1) * page_size if load_rules else 0,
    )
    pages = max(1, (total + page_size - 1) // page_size)
    if load_rules and page_number > pages:
        raise web.HTTPBadRequest(text="Normalization rule page out of range")

    view_params = {"view": "cargo"} if show_cargo else {}
    def rule_url(*, next_page=1, count_id=0):
        params = {**view_params, "rules": "1", "page": next_page}
        if count_id:
            params["count"] = count_id
        return "/normalization?" + urlencode(params)

    cards = "".join(
        _normalization_rule_card(
            rule, csrf, show_matches=(selected_count == int(rule["id"])),
            count_link=rule_url(next_page=page_number, count_id=int(rule["id"])) +
                       "#alias-" + str(int(rule["id"])),
        ) for rule in rules
    )
    if not load_rules:
        paging_html = ('<p class="muted">Alias details stay unloaded until requested. '
                       'This avoids scanning existing records for every rule.</p>'
                       '<a class="button" href="' + _escape(rule_url()) +
                       '#existing-aliases">Load first 20 rules</a>')
    else:
        links = []
        if page_number > 1:
            links.append('<a href="' + _escape(rule_url(next_page=page_number - 1)) +
                         '#existing-aliases">Previous 20</a>')
        if page_number < pages:
            links.append('<a href="' + _escape(rule_url(next_page=page_number + 1)) +
                         '#existing-aliases">Load next 20</a>')
        paging_html = (
            f'<p class="muted">Showing page {page_number:,} of {pages:,}; '
            f'{len(rules):,} rule(s) loaded on this page.</p>' +
            ' · '.join(links) +
            (' <a href="/normalization' +
             ('?view=cargo' if show_cargo else '') +
             '#existing-aliases">Hide rules</a>')
        )
    # An explicit preview click only; the initial page remains cheap.
    cargo_preview = (
        data_normalizer.preview_cargo_location_normalization()
        if request.query.get("cargo_preview") == "1" else None
    )
    if cargo_preview is None:
        cargo_preview_html = ""
    else:
        cargo_preview_html = (
            '<p class="normalization-notice">Read-only preview: '
            + str(cargo_preview["rows_to_change"]) + ' record(s), '
            + str(cargo_preview["fields_to_change"]) + ' field(s) would change. '
            + 'Countries: ' + str(cargo_preview["country_changes"])
            + '; cities: ' + str(cargo_preview["city_changes"])
            + '; missing provinces: ' + str(cargo_preview["provinces_to_fill"])
            + '. Existing province mismatches left untouched: '
            + str(cargo_preview["existing_province_mismatches"]) + '.</p>'
        )
    notice = request.query.get("notice", "")
    if notice == "cargo_applied":
        notice_html = (
            '<p class="normalization-notice">Cargo locations normalized: '
            + _escape(request.query.get("rows", "0")) + ' record(s), '
            + _escape(request.query.get("fields", "0")) + ' location field(s). '
            + 'Countries: ' + _escape(request.query.get("countries", "0"))
            + '; cities: ' + _escape(request.query.get("cities", "0"))
            + '; missing provinces: ' + _escape(request.query.get("provinces", "0"))
            + '. Other structured fields and published ads were not changed.</p>'
        )
    elif notice == "provinces_filled":
        notice_html = (
            '<p class="normalization-notice">Province fill completed: '
            + _escape(request.query.get("rows", "0")) + ' record(s), '
            + _escape(request.query.get("fields", "0")) + ' empty province field(s) filled. '
            + 'Existing provinces and all other columns were unchanged.</p>'
        )
    elif notice == "applied":
        notice_html = (f'<p class="normalization-notice">Re-normalization complete: '
                       f'{_escape(request.query.get("rows", "0"))} row(s), '
                       f'{_escape(request.query.get("cells", "0"))} cell(s) changed. '
                       'Already-published Telegram messages were not edited.</p>')
    elif notice == "saved":
        notice_html = ('<p class="normalization-notice">Rule saved. New structured records use it immediately. '
                       'Review the affected count, then use Re-normalize existing data for old rows.</p>')
    elif notice == "deleted":
        notice_html = '<p class="normalization-notice">Rule deleted. Previously canonicalized values were not reverted.</p>'
    else:
        notice_html = ""

    content = f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1"><title>Telclaw · Data Normalization</title>
    <style>{_DATA_CSS}
    body{{max-width:1450px}}.alias-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(420px,1fr));gap:.9rem}}
    .alias-card{{background:white;border:1px solid #dce4ef;border-radius:12px;padding:1rem}}
    .alias-card form:not(.inline),.new-alias{{display:grid;grid-template-columns:repeat(2,minmax(160px,1fr));gap:.65rem}}
    .alias-card label,.new-alias label{{display:grid;gap:.25rem;font-size:.88rem;color:#46576b}}
    .alias-card input,.alias-card select,.new-alias input,.new-alias select{{font:inherit;padding:.5rem;border:1px solid #c8d3e2;border-radius:7px;width:100%}}
    .check{{display:flex!important;grid-template-columns:auto 1fr!important;align-items:center;gap:.4rem!important}}
    .check input{{width:auto!important}}.alias-actions{{grid-column:1/-1;display:flex;align-items:center;gap:.7rem;flex-wrap:wrap}}
    .delete-alias{{margin-top:.55rem}}.match-count{{font-weight:650;color:#31597f}}
    .normalization-notice{{background:#e3f3ff;border:1px solid #b8d9f2;padding:.8rem;border-radius:10px}}
    .normalization-warning{{background:#fff1c8;padding:.8rem;border-radius:10px;color:#6f5200}}
    @media(max-width:700px){{.alias-card form:not(.inline),.new-alias{{grid-template-columns:1fr}}}}
    </style>{SHARED_STYLE}</head><body>{page_header('normalization', 'Telclaw · Data Normalization')}
    <p class="muted">Aliases are exact field-specific mappings for structured category data. Raw Telegram text in
    <code>messages.raw_text</code> is never modified. Matching ignores case and accents, so one Dusseldorf rule also
    catches Düsseldorf. Optional country scope limits a rule when the related country field contains that ISO2 code.</p>
    {notice_html}
    <section id="cargo-location-normalization"><h2>Cargo Location Normalization</h2>
      <p class="muted">One operation to standardize transfer cargo locations. Changes are applied
      in order: country → city → missing province/state, for both origin and destination.</p>
      <ul>
        <li>Normalize country names to ISO2 codes.</li>
        <li>Normalize origin and destination city names using existing aliases.</li>
        <li>Fill missing province/state names from confirmed city + country mappings.</li>
        <li>Preserve existing province values, unresolved multi-city locations and original messages.</li>
      </ul>
      <p class="normalization-warning">Back up the SQLite database before applying.
      Preview is read-only. Applying changes updates only the six cargo location fields
      in one database transaction. Dates, descriptions, prices, other categories,
      Telegram posts and Advertio delivery states are not modified.</p>
      {cargo_preview_html}
      <div class="alias-actions">
        <form method="get" action="/normalization#cargo-location-normalization">
          <input type="hidden" name="cargo_preview" value="1">
          <button type="submit">Preview Changes</button>
        </form>
        <form method="post" action="/normalization/apply-cargo-locations">
          <input type="hidden" name="csrf" value="{csrf}">
          <button data-confirm="Apply all cargo country, city and missing province changes in ONE transaction? Back up SQLite before proceeding.">Apply Normalization</button>
        </form>
      </div>
    </section>
    <details id="advanced-normalization"><summary><strong>Advanced Normalization</strong> (all categories and fields)</summary>
      <section><h2>Re-normalize existing data</h2>
        <p class="muted">Advanced operation: apply all enabled normalization aliases and built-in
        rules for the selected category or the entire database. Use only when needed.</p>
        <form method="post" action="/normalization/apply">
          <input type="hidden" name="csrf" value="{csrf}">
          <label>Scope <select name="category"><option value="">All categories</option>
          {''.join(f'<option value="{_escape(c)}">{_escape(c)}</option>' for c in data_normalizer.aliasable_fields())}
          </select></label>
          <button data-confirm="Apply all normalization rules to existing structured data for the selected category?">Re-normalize existing data</button>
        </form>
      </section>
    </details>
    <section><h2>Add normalization alias</h2><form method="post" action="/normalization/save" class="new-alias">
      <input type="hidden" name="csrf" value="{csrf}">
      <label>Field<select name="target" required>{_normalization_target_options()}</select></label>
      <label>Alias<input name="alias" required placeholder="Frankfurt (Main)"></label>
      <label>Canonical<input name="canonical" placeholder="Frankfurt"></label>
      <label class="check"><input type="checkbox" name="map_to_null" value="1"> Map to NULL / ambiguous</label>
      <label>Country scope (optional ISO2)<input name="country_iso2" maxlength="2" placeholder="DE"></label>
      <label>Notes<input name="notes" maxlength="1000" placeholder="Why this alias exists"></label>
      <label class="check"><input type="checkbox" name="enabled" value="1" checked> Enabled</label>
      <div class="alias-actions"><button>Add alias</button></div>
    </form></section>
    <section id="existing-aliases"><h2>Existing aliases ({total:,})</h2>
      <p><a href="/normalization?view=cargo">Cargo city/country rules</a> ·
      <a href="/normalization">Show all normalization rules</a></p>
      <p class="muted">Country-scoped city aliases cover both route directions. Country names
      recorded in city fields and multiple-city strings are intentionally left for manual review.</p>
      {paging_html}
      <div class="alias-grid">{cards}</div></section>
    <script nonce="{request['csp_nonce']}">
    document.querySelectorAll('[name="map_to_null"]').forEach(box=>{{
      const form=box.closest('form'); const canonical=form.querySelector('[name="canonical"]');
      if(!canonical) return;
      const sync=()=>{{canonical.disabled=box.checked;if(box.checked) canonical.value='';}};
      box.addEventListener('change',sync);sync();
    }});
    document.querySelectorAll('[data-confirm]').forEach(b=>b.closest('form').addEventListener('submit',e=>{{
      if(!confirm(b.dataset.confirm)) e.preventDefault();
    }}));
    </script></body></html>'''
    return web.Response(text=content, content_type="text/html")


def _normalization_target(value):
    text = str(value or "")
    if "." not in text:
        raise ValueError("Invalid normalization field")
    category, field_name = text.split(".", 1)
    return category, field_name


async def save_normalization_alias(request):
    data = await request.post()
    try:
        category, field_name = _normalization_target(data.get("target"))
        data_normalizer.save_alias(
            category, field_name, data.get("alias"), data.get("canonical"),
            country_iso2=data.get("country_iso2", ""),
            enabled=data.get("enabled") == "1",
            notes=data.get("notes", ""),
            admin_id=request["session"]["admin_id"],
            alias_id=data.get("id") or None,
            map_to_null=data.get("map_to_null") == "1",
        )
    except (ValueError, TypeError, sqlite3.IntegrityError) as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc
    raise web.HTTPSeeOther("/normalization?notice=saved")


async def delete_normalization_alias(request):
    data = await request.post()
    try:
        data_normalizer.delete_alias(data.get("id"))
    except (ValueError, TypeError) as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc
    raise web.HTTPSeeOther("/normalization?notice=deleted")


async def apply_unified_cargo_location_normalization(request):
    result = data_normalizer.apply_cargo_location_normalization()
    raise web.HTTPSeeOther(
        "/normalization?notice=cargo_applied"
        f"&rows={int(result['rows_to_change'])}"
        f"&fields={int(result['fields_to_change'])}"
        f"&countries={int(result['country_changes'])}"
        f"&cities={int(result['city_changes'])}"
        f"&provinces={int(result['provinces_to_fill'])}"
        "#cargo-location-normalization"
    )


async def apply_transfer_city_normalization(request):
    result = data_normalizer.renormalize_transfer_cities_only()
    raise web.HTTPSeeOther(
        f"/normalization?view=cargo&notice=applied&rows={int(result['rows_changed'])}&cells={int(result['cells_changed'])}"
    )


async def fill_transfer_provinces(request):
    result = data_normalizer.fill_transfer_missing_provinces()
    raise web.HTTPSeeOther(
        "/normalization?notice=provinces_filled"
        f"&rows={int(result['rows_to_fill'])}"
        f"&fields={int(result['fields_to_fill'])}"
        "#province-fill"
    )


async def apply_normalization(request):
    data = await request.post()
    category = str(data.get("category") or "").strip() or None
    try:
        result = data_normalizer.renormalize_existing(category)
    except (ValueError, TypeError) as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc
    raise web.HTTPSeeOther(
        f"/normalization?notice=applied&rows={int(result['rows_changed'])}&cells={int(result['cells_changed'])}"
    )


def _setting_display(value, secret=False):
    if not secret:
        return _escape(value if value not in (None, "") else "—")
    return "•••••••• (configured)" if str(value or "").strip() else "—"


def _setting_input(row, csrf):
    spec = row["spec"]
    if spec.readonly:
        return f'''<div class="setting-control"><input value="{_escape(row["effective"])}" disabled>
        <span class="muted">Bootstrap setting · edit in .env</span></div>'''

    value = row["override"] if row["override"] is not None else row["effective"]
    if spec.kind == "bool":
        selected = str(value).strip().lower() in {"1", "true", "yes", "on"}
        control = f'''<select name="value">
            <option value="true" {"selected" if selected else ""}>true</option>
            <option value="false" {"selected" if not selected else ""}>false</option>
        </select>'''
    elif spec.choices:
        control = '<select name="value">' + ''.join(
            f'<option value="{_escape(choice)}" {"selected" if str(value)==choice else ""}>{_escape(choice or "(disabled)")}</option>'
            for choice in spec.choices
        ) + '</select>'
    else:
        input_type = "password" if spec.secret else ("number" if spec.kind in {"int", "float"} else "text")
        step = ' step="any"' if spec.kind == "float" else ""
        minimum = f' min="{spec.minimum}"' if spec.minimum is not None else ""
        maximum = f' max="{spec.maximum}"' if spec.maximum is not None else ""
        shown = "" if spec.secret else str(value or "")
        placeholder = "Enter new secret; blank keeps current" if spec.secret else ""
        control = (f'<input type="{input_type}" name="value" value="{_escape(shown)}"'
                   f'{step}{minimum}{maximum} placeholder="{_escape(placeholder)}">')
        if spec.secret:
            control += '<label class="empty-secret"><input type="checkbox" name="set_empty" value="1"> override with empty value</label>'

    restart = '<span class="restart">restart required</span>' if spec.restart else '<span class="live">runtime setting</span>'
    return f'''<div class="setting-control"><form method="post" action="/settings/save" class="setting-form">
        <input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="key" value="{_escape(spec.key)}">
        {control}<button>Save override</button>{restart}</form>
        <form method="post" action="/settings/reset" class="setting-reset">
        <input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="key" value="{_escape(spec.key)}">
        <button class="secondary" {"disabled" if row["override"] is None else ""}>Use .env default</button></form></div>'''


async def ai_provider_status(request):
    """Authenticated, passive local AI provider status refresh."""
    return web.json_response(backoffice_ai_providers.snapshot(request.app["operations"]))


def _active_flight_reports_settings_html(settings, operation_state, csrf):
    destinations = settings["destinations"]
    all_item = settings.get("all_countries") or {}
    all_enabled = "checked" if all_item.get("enabled") else ""
    all_channel = _escape(all_item.get("channel") or "")
    all_status = _escape(all_item.get("latest_status") or "never")
    all_success_at = _escape(all_item.get("latest_success_at") or "—")
    all_attempt_at = _escape(all_item.get("latest_attempt_at") or "—")
    all_active_count = _escape(
        all_item.get("latest_active_count")
        if all_item.get("latest_active_count") is not None else "—"
    )
    all_advertio_count = _escape(
        all_item.get("latest_advertio_count")
        if all_item.get("latest_advertio_count") is not None else "—"
    )
    all_messages_sent = _escape(
        all_item.get("latest_messages_sent")
        if all_item.get("latest_messages_sent") is not None else "—"
    )
    all_error_html = (
        f'<p class="flight-error"><strong>Latest error:</strong> {_escape(all_item["latest_error"])}</p>'
        if all_item.get("latest_error") else ""
    )
    all_countries_html = f"""
        <article class="flight-destination">
          <div class="flight-heading">
            <h3>All countries (ALL)</h3>
            <label><input type="checkbox" name="ALL_enabled" value="1" {all_enabled}> Destination enabled</label>
          </div>
          <label class="flight-channel">Telegram destination
            <input type="text" name="ALL_channel" value="{all_channel}" required maxlength="40"
                   autocomplete="off" spellcheck="false">
          </label>
          <div class="flight-status">
            <span>Latest status: <strong>{all_status}</strong></span>
            <span>Last attempt: <strong>{all_attempt_at}</strong></span>
            <span>Last successful publish: <strong>{all_success_at}</strong></span>
            <span>Active ads in latest report: <strong>{all_active_count}</strong></span>
            <span>Advertio published count: <strong>{all_advertio_count}</strong></span>
            <span>Telegram messages sent: <strong>{all_messages_sent}</strong></span>
          </div>
          {all_error_html}
        </article>"""
    all_countries_action = f"""
        <form method="post" action="/settings/active-flight-reports/publish">
          <input type="hidden" name="csrf" value="{csrf}">
          <input type="hidden" name="destination" value="ALL">
          <button type="submit" class="secondary">Publish all countries to Advertio_cargo now</button>
        </form>"""
    rows = []
    actions = []
    for country, item in destinations.items():
        enabled = "checked" if item["enabled"] else ""
        channel = _escape(item["channel"])
        latest_status = _escape(item["latest_status"] or "never")
        success_at = _escape(item["latest_success_at"] or "—")
        attempted_at = _escape(item["latest_attempt_at"] or "—")
        active_count = _escape(item["latest_active_count"] if item["latest_active_count"] is not None else "—")
        advertio_count = _escape(item["latest_advertio_count"] if item["latest_advertio_count"] is not None else "—")
        messages_sent = _escape(item["latest_messages_sent"] if item["latest_messages_sent"] is not None else "—")
        error_html = (
            f'<p class="flight-error"><strong>Latest error:</strong> {_escape(item["latest_error"])}</p>'
            if item["latest_error"] else ""
        )
        rows.append(f"""
        <article class="flight-destination">
          <div class="flight-heading">
            <h3>{_escape(item["name"])} ({country})</h3>
            <label><input type="checkbox" name="{country}_enabled" value="1" {enabled}> Destination enabled</label>
          </div>
          <label class="flight-channel">Telegram destination
            <input type="text" name="{country}_channel" value="{channel}" required maxlength="40"
                   autocomplete="off" spellcheck="false">
          </label>
          <div class="flight-status">
            <span>Latest status: <strong>{latest_status}</strong></span>
            <span>Last attempt: <strong>{attempted_at}</strong></span>
            <span>Last successful publish: <strong>{success_at}</strong></span>
            <span>Active ads in latest report: <strong>{active_count}</strong></span>
            <span>Advertio published count: <strong>{advertio_count}</strong></span>
            <span>Telegram messages sent: <strong>{messages_sent}</strong></span>
          </div>
          {error_html}
        </article>""")
        actions.append(f"""
        <form method="post" action="/settings/active-flight-reports/publish">
          <input type="hidden" name="csrf" value="{csrf}">
          <input type="hidden" name="destination" value="{country}">
          <button type="submit" class="secondary">Publish {_escape(item["name"])} report now</button>
        </form>""")

    auto_checked = "checked" if settings["auto_enabled"] else ""
    state_status = _escape(operation_state.get("status", "idle"))
    state_started = _escape(operation_state.get("started_at") or "—")
    state_finished = _escape(operation_state.get("finished_at") or "—")
    state_error = (
        f'<p class="flight-error">{_escape(operation_state["error"])}</p>'
        if operation_state.get("error") else ""
    )
    state_result = operation_state.get("result")
    result_html = (
        f'<details class="flight-operation-result"><summary>Latest operation result</summary>'
        f'<pre>{_escape(json.dumps(state_result, ensure_ascii=False, indent=2, default=str))}</pre></details>'
        if state_result is not None else ""
    )
    return f"""
    <section class="backoffice-panel active-flight-reports">
      <h2>Active Flight Reports</h2>
      <p class="backoffice-muted">Manage the country-specific report destinations and the all-countries report sent to Advertio_cargo. Settings are persisted in SQLite.
      Manual publishing remains available when automatic publishing is disabled.</p>
      <form method="post" action="/settings/active-flight-reports/save">
        <input type="hidden" name="csrf" value="{csrf}">
        <label class="flight-auto"><input type="checkbox" name="auto_enabled" value="1" {auto_checked}>
          Enable automatic publishing after a successful processing cycle</label>
        <div class="flight-destinations">{all_countries_html}{''.join(rows)}</div>
        <button type="submit">Save report settings</button>
      </form>
      <div class="flight-manual-actions">
        <form method="post" action="/settings/active-flight-reports/publish">
          <input type="hidden" name="csrf" value="{csrf}">
          <input type="hidden" name="destination" value="all">
          <button type="submit">Publish all enabled destinations now</button>
        </form>
        {all_countries_action}
        {''.join(actions)}
      </div>
      <div class="flight-operation-state">
        <strong>Manual operation:</strong> {state_status}
        <span>Started: {state_started}</span>
        <span>Finished: {state_finished}</span>
        {state_error}{result_html}
      </div>
    </section>
    """

async def settings_page(request):
    csrf = _escape(request["session"]["csrf"])
    report_settings = active_flights_settings.get_settings()
    operations = request.app["operations"]
    state_reader = getattr(operations, "state", None)
    report_operation = (
        state_reader("active_flight_reports")
        if callable(state_reader)
        else {"status": "idle", "started_at": None, "finished_at": None,
              "result": None, "error": None}
    )
    report_settings_html = _active_flight_reports_settings_html(
        report_settings, report_operation, csrf
    )
    grouped = {}
    for row in backoffice_settings.rows():
        grouped.setdefault(row["spec"].group, []).append(row)

    sections = []
    for group, rows in grouped.items():
        items = []
        for row in rows:
            spec = row["spec"]
            source_class = "override" if row["source"] == "Back Office" else "default"
            items.append(f'''<div class="setting-row">
                <div class="setting-meta"><code>{_escape(spec.key)}</code>
                <button type="button" class="setting-help"
                    aria-label="{_escape('راهنمای ' + spec.key + ': ' + backoffice_settings.setting_help_fa(spec.key))}"
                    data-tooltip="{_escape(backoffice_settings.setting_help_fa(spec.key))}">؟</button>
                <span class="source {source_class}">{_escape(row["source"])}</span>
                <div class="setting-values"><span>Effective: <strong>{_setting_display(row["effective"], spec.secret)}</strong></span>
                <span>.env default: {_setting_display(row["default"], spec.secret)}</span></div></div>
                {_setting_input(row, csrf)}
            </div>''')
        sections.append(f'<section><h2>{_escape(group)}</h2>{"".join(items)}</section>')

    monitor_html = render_ai_provider_status(
        backoffice_ai_providers.snapshot(
            request.app["operations"] if hasattr(request, "app") else None
        ),
        request["csp_nonce"],
    )

    notice = request.query.get("notice", "")
    notice_html = {
        "saved": '<p class="notice ok">Setting override saved. Restart Telclaw for restart-required services to rebuild.</p>',
        "reset": '<p class="notice ok">Override removed; the .env value is now the default again.</p>',
        "flight_reports_saved": '<p class="notice ok">Active flight report settings saved.</p>',
        "flight_report_started": '<p class="notice ok">Manual active flight report publication started.</p>',
    }.get(notice, "")

    content = f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1"><title>Telclaw · Settings</title>
    <style>{_DATA_CSS}
    body{{max-width:1350px}}.setting-row{{display:grid;grid-template-columns:minmax(300px,.9fr) minmax(420px,1.5fr);
    gap:1rem;padding:1rem 0;border-bottom:1px solid #e3e8ef;align-items:center}}
    .setting-row:last-child{{border-bottom:0}}.setting-meta{{position:relative}}.setting-meta code{{font-weight:700}}
    .setting-help{{display:inline-flex;align-items:center;justify-content:center;vertical-align:middle;
      width:19px;height:19px;margin-inline-start:.35rem;padding:0;border:1px solid #91a1b5;border-radius:50%;
      background:#f8fafc;color:#334155;font:600 .78rem/1 sans-serif;cursor:help}}
    .setting-help::after{{content:attr(data-tooltip);position:absolute;left:0;top:calc(100% + .55rem);
      z-index:1000;width:min(330px,calc(100vw - 3rem));box-sizing:border-box;padding:.7rem .8rem;
      border-radius:9px;background:#172033;color:#fff;box-shadow:0 8px 24px rgba(0,0,0,.22);
      direction:rtl;text-align:right;white-space:normal;font:400 .88rem/1.75 sans-serif;
      opacity:0;visibility:hidden;pointer-events:none;transition:opacity .12s ease}}
    .setting-help:hover::after,.setting-help:focus::after{{opacity:1;visibility:visible}}
    .setting-help:focus-visible{{outline:2px solid #2563eb;outline-offset:3px}}
    .setting-values{{display:flex;gap:1rem;flex-wrap:wrap;margin-top:.35rem;color:#536479;font-size:.86rem}}
    .source{{display:inline-block;margin-left:.5rem;padding:.12rem .45rem;border-radius:999px;font-size:.75rem}}
    .source.override{{background:#d9f4e5;color:#17633e}}.source.default{{background:#e8edf4;color:#46576b}}
    .setting-control{{display:flex;gap:.5rem;align-items:center;flex-wrap:wrap}}.setting-form,.setting-reset{{display:flex;gap:.45rem;
    align-items:center;border:0;padding:0;margin:0}}.setting-form input[type=text],.setting-form input[type=password],
    .setting-form input[type=number],.setting-form select{{min-width:250px}}
    .secondary{{background:#66758a}}.restart{{color:#8a5700;font-size:.8rem}}.live{{color:#17633e;font-size:.8rem}}
    .empty-secret{{font-size:.8rem;color:#536479;display:flex;align-items:center;gap:.2rem}}
     .active-flight-reports{{margin-bottom:1.2rem}}.flight-auto{{display:flex;gap:.55rem;align-items:center;font-weight:650;margin:.6rem 0 1rem}}
     .flight-destinations{{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:.8rem;margin:1rem 0}}
     .flight-destination{{min-width:0;border:1px solid #dce4ef;border-radius:10px;padding:.85rem;background:#fbfcfe}}
     .flight-heading{{display:flex;justify-content:space-between;align-items:center;gap:.6rem;flex-wrap:wrap}}
     .flight-heading h3{{margin:.1rem 0;font-size:1.05rem}}.flight-heading label{{font-size:.85rem}}
     .flight-channel{{display:grid;gap:.35rem;margin:.75rem 0}}.flight-channel input{{width:100%;min-width:0}}
     .flight-status{{display:grid;gap:.3rem;color:#536479;font-size:.82rem;overflow-wrap:anywhere}}
     .flight-status strong{{color:#192333}}.flight-error{{font-size:.82rem;color:#8d281b;overflow-wrap:anywhere}}
     .flight-manual-actions{{display:flex;gap:.55rem;flex-wrap:wrap;margin:.8rem 0}}
     .flight-manual-actions form{{margin:0}}.flight-manual-actions .secondary{{background:#66758a}}
     .flight-operation-state{{display:flex;gap:.7rem;align-items:center;flex-wrap:wrap;border-top:1px solid #e3e8ef;padding-top:.8rem;font-size:.85rem}}
     .flight-operation-result{{flex-basis:100%}}.flight-operation-result pre{{white-space:pre-wrap;overflow-wrap:anywhere;max-height:300px;overflow:auto}}
     @media(max-width:1000px){{.flight-destinations{{grid-template-columns:1fr}}}}

    .notice{{padding:.8rem 1rem;border-radius:10px}}.notice.ok{{background:#d9f4e5;color:#17633e}}
    @media(max-width:850px){{.setting-row{{grid-template-columns:1fr}}.setting-form input[type=text],
    .setting-form input[type=password],.setting-form input[type=number],.setting-form select{{min-width:180px;flex:1}}}}
    </style>{SHARED_STYLE}</head><body>{page_header('settings', 'Telclaw · Settings')}
    <p class="muted">Values from <code>.env</code> are defaults. A saved Back Office value overrides that default and is
    persisted in SQLite. Secret values are never rendered in the page. Settings marked restart required are saved immediately
    but need a Telclaw restart for already-created clients, listeners or workers to rebuild safely.</p>
    {notice_html}
    {report_settings_html}
    {monitor_html}
    {"".join(sections)}
    </body></html>'''
    return web.Response(text=content, content_type="text/html")


async def save_setting(request):
    data = await request.post()
    key = str(data.get("key") or "")
    value = data.get("value", "")
    spec = next((item for item in backoffice_settings.SPECS if item.key == key), None)
    if spec is None:
        raise web.HTTPBadRequest(text="Unknown setting")
    if spec.secret and value == "" and data.get("set_empty") != "1":
        raise web.HTTPSeeOther("/settings")
    if spec.secret and data.get("set_empty") == "1":
        value = ""
    try:
        backoffice_settings.save_override(key, value, request["session"]["admin_id"])
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc
    raise web.HTTPSeeOther("/settings?notice=saved")


async def reset_setting(request):
    data = await request.post()
    try:
        backoffice_settings.reset_override(data.get("key", ""))
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc
    raise web.HTTPSeeOther("/settings?notice=reset")


async def save_active_flight_report_settings(request):
    data = await request.post()
    destinations = {}
    for country in active_flights_settings.DEFAULT_DESTINATION_CHANNELS:
        destinations[country] = {
            "enabled": data.get(f"{country}_enabled") == "1",
            "channel": data.get(f"{country}_channel", ""),
        }
    all_countries = {
        "enabled": data.get("ALL_enabled") == "1",
        "channel": data.get("ALL_channel", ""),
    }
    try:
        active_flights_settings.save_settings(
            auto_enabled=data.get("auto_enabled") == "1",
            destinations=destinations,
            all_countries=all_countries,
            admin_id=request["session"]["admin_id"],
        )
    except (TypeError, ValueError) as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc
    raise web.HTTPSeeOther("/settings?notice=flight_reports_saved")


async def publish_active_flight_report_action(request):
    data = await request.post()
    requested_destination = str(data.get("destination") or "all").strip()
    if requested_destination == "all":
        destination = None
    else:
        destination = requested_destination.upper()
        if (
            destination != "ALL"
            and destination not in active_flights_settings.DEFAULT_DESTINATION_CHANNELS
        ):
            raise web.HTTPBadRequest(text="Unknown active flight report destination")
    try:
        request.app["operations"].start_active_flight_report_publish(
            destination=destination,
            requested_by=request["session"]["admin_id"],
        )
    except RuntimeError as exc:
        raise web.HTTPConflict(text=str(exc)) from exc
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc
    raise web.HTTPSeeOther("/settings?notice=flight_report_started")


async def data_cell(request):
    try:
        result = backoffice_data.cell(request.query.get("table", ""), request.query.get("id", ""),
                                      request.query.get("column", ""))
    except backoffice_data.ConflictError as exc:
        raise web.HTTPNotFound(text=str(exc)) from exc
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc
    return web.json_response(result)


async def save_data_cell(request):
    data = await request.post()
    try:
        expected = json.loads(data.get("expected", ""))
        if expected is not None and not isinstance(expected, (str, int, float)):
            raise ValueError("Invalid previous cell value")
        sync_text = data.get("sync_text") == "1"
        mirror_expected = json.loads(data.get("mirror_expected", "")) if sync_text else None
        if sync_text and mirror_expected is not None and not isinstance(mirror_expected, str):
            raise ValueError("Invalid legacy text expected value")
        value = backoffice_data.update_cell(
            data.get("table", ""), data.get("id", ""), data.get("column", ""),
            data.get("value", ""), expected, request["session"]["admin_id"],
            make_null=data.get("make_null") == "1",
            confirm_raw_text=data.get("confirm_raw_text") == "1",
            sync_text=sync_text, mirror_expected=mirror_expected)
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        if isinstance(exc, backoffice_data.ConflictError):
            raise web.HTTPConflict(text=str(exc)) from exc
        raise web.HTTPBadRequest(text=str(exc)) from exc
    return web.json_response({"value": value})


async def logout(request):
    conn = get_connection()
    try:
        conn.execute("DELETE FROM backoffice_sessions WHERE token_hash=?",
                     (_digest(request.cookies.get("telclaw_admin", "")),))
        conn.commit()
    finally:
        conn.close()
    response = web.HTTPSeeOther("/")
    response.del_cookie("telclaw_admin")
    raise response


async def retry_delivery(request):
    data = await request.post()
    try:
        routing_rules.retry_delivery(data.get("message_id"), data.get("target_id"))
    except (TypeError, ValueError) as exc:
        raise web.HTTPBadRequest(text=str(exc))
    target_id = int(data.get("target_id"))
    raise web.HTTPSeeOther(f"/?channel={target_id}#channel-{target_id}")


async def check_target(request):
    data = await request.post()
    try:
        target_id = int(data.get("target_id", ""))
    except ValueError as exc:
        raise web.HTTPBadRequest(text="Invalid destination") from exc
    target = next((t for t in routing_rules.list_targets() if t["id"] == target_id), None)
    if target is None:
        raise web.HTTPNotFound(text="Destination not found")
    await _check_target_connection(target)
    raise web.HTTPSeeOther(f"/?channel={target_id}#channel-{target_id}")


async def _check_target_connection(target):
    target_id = target["id"]
    async def telegram(method, payload=None):
        async with session.post(f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/{method}",
                                json=payload or {}) as response:
            body = await response.json(content_type=None)
            if not response.ok or not body.get("ok"):
                raise RuntimeError(str(body.get("description") or f"Telegram HTTP {response.status}"))
            return body["result"]

    status, detail = "unknown", "Unable to check Telegram"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
            bot = await telegram("getMe")
            chat = await telegram("getChat", {"chat_id": target["chat_id"]})
            membership = await telegram("getChatMember", {"chat_id": target["chat_id"], "user_id": bot["id"]})
            role = membership.get("status")
            can_send = (role in {"creator", "administrator", "member"} and
                        (chat.get("type") != "channel" or role in {"creator", "administrator"}) and
                        membership.get("can_post_messages", True) is not False and
                        membership.get("can_send_messages", True) is not False and
                        membership.get("is_member", True) is not False)
            status = "connected" if can_send else "disconnected"
            detail = (f"{chat.get('title') or target['chat_id']} · {role or 'unknown role'}"
                      if can_send else "Bot is not a member or lacks permission to post")
    except (aiohttp.ClientError, TimeoutError) as exc:
        detail = f"Telegram connection failed: {exc.__class__.__name__}"
    except (RuntimeError, ValueError) as exc:
        status, detail = "disconnected", str(exc)
    routing_rules.update_target_connection(target_id, status, detail)


def create_app(console_ui=None, message_manager=None):
    routing_rules.initialize()
    initialize_auth()
    backoffice_data.initialize()
    backoffice_settings.initialize()
    active_flights_settings.initialize()
    data_normalizer.initialize()
    app = web.Application(middlewares=[_security], client_max_size=2 * 1024 * 1024)
    app["operations"] = BackofficeOperations(console_ui=console_ui)
    app[ANALYST_KEY] = DatabaseAnalyst()

    async def cleanup_operations(application):
        await application["operations"].close()

    app.on_cleanup.append(cleanup_operations)
    app.add_routes([web.get("/login", login), web.get("/", index),
                    web.get("/operations", operations_page),
                    web.get("/assistant", assistant_page), web.post("/assistant/ask", assistant_ask),
                    web.get("/cargo", cargo_page), web.post("/cargo/send", cargo_send),
                    web.post("/operations/action", operations_action),
                    web.get("/data/import", import_page), web.get("/data/import/template", import_template),
                    web.post("/data/import", import_upload), web.post("/data/import/{category}", import_upload), web.get("/data", data_page), web.get("/data/export", data_export), web.get("/normalization", normalization_page),
                    web.get("/health", health_page), web.get("/settings", settings_page),
                    web.get("/settings/ai-providers/status", ai_provider_status),
                    web.post("/normalization/save", save_normalization_alias),
                    web.post("/normalization/delete", delete_normalization_alias),
                    web.post("/normalization/apply", apply_normalization),
                    web.post("/normalization/apply-cargo-locations", apply_unified_cargo_location_normalization),
                    web.post("/normalization/apply-transfer-cities", apply_transfer_city_normalization),
                    web.post("/normalization/fill-transfer-provinces", fill_transfer_provinces),
                    web.post("/settings/save", save_setting),
                    web.post("/settings/active-flight-reports/save", save_active_flight_report_settings),
                    web.post("/settings/active-flight-reports/publish", publish_active_flight_report_action),
                    web.post("/settings/reset", reset_setting),
                    web.get("/data/cell", data_cell),
                    web.post("/data/cell", save_data_cell),
                    web.get("/filter-values", filter_values),
                    web.post("/target", save_target), web.post("/rule", save_rule),
                    web.post("/rule/delete", delete_rule), web.post("/rule/send", send_selected),
                    web.post("/rule/resend", resend_selected),
                    web.post("/retry", retry_delivery), web.post("/target/check", check_target),
                    web.post("/logout", logout)])
    from public_api import install as install_public_api
    install_public_api(app)
    from backoffice_message_manager import install as install_message_manager
    install_message_manager(app, message_manager)
    from backoffice_channel_mirror import install as install_channel_mirror
    install_channel_mirror(app)
    return app
