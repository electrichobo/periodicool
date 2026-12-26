"""Notifications: Sonarr's Webhook and Custom Script connections. Events are posted
as JSON to the addresses the user entered under Settings, Connect, and nowhere else,
or handed to the user's own scripts (see scripts.py).

Events are queued on the database session where they happen and handed to the
sender only once that session commits, so nothing is sent for work that did not
land. Webhooks and scripts each have a thread; one that fails or hangs never holds
up a grab, an import or a page. Payloads never carry keys, passwords, download links
or absolute paths (a script gets its file's full path separately).
"""

from __future__ import annotations

import base64
import json
import logging
import queue
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy import event, select
from sqlalchemy.orm import Session

from periodicool import USER_AGENT, scripts

log = logging.getLogger(__name__)

INSTANCE_NAME = "PeriodiCool"
APPLICATION_URL_KEY = "general.application_url"
TIMEOUT_S = 10.0
SCRIPT = "script"  # Notification.kind; anything else is a webhook
SCRIPT_TEST_LIMIT_S = 30.0
MAX_HEADERS = 10
# Headers the request itself sets; a webhook entry may not replace them.
RESERVED_HEADERS = {"host", "content-length", "content-type", "transfer-encoding", "connection"}
HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")

# Sonarr's event names, with magazines in place of series. Order is the form's order.
EVENTS = {
    "Grab": "On grab",
    "Download": "On import",
    "DownloadFailure": "On download failure",
    "ImportFailure": "On import failure",
    "ManualInteractionRequired": "On manual interaction required",
    "MagazineAdd": "On magazine add",
    "MagazineDelete": "On magazine delete",
    "Health": "On health issue",
    "HealthRestored": "On health restored",
}
EVENT_HELP = {
    "Grab": "A release was sent to a download client.",
    "Download": "An issue was imported into the library.",
    "DownloadFailure": "A download failed; PeriodiCool blocklists it and tries the next release.",
    "ImportFailure": "A finished download could not be imported.",
    "ManualInteractionRequired": "A download is waiting in the review queue.",
    "Health": "A health check reports a problem (and warnings, when included below).",
    "HealthRestored": "A health check that reported something is fine again.",
}


# Queueing on the session


def queue_event(session: Session, event_type: str, payload: dict) -> None:
    """Send `event_type` once this session commits. Nothing is sent on rollback."""
    session.info.setdefault("notify", []).append((event_type, payload))


@event.listens_for(Session, "after_commit")
def _after_commit(session: Session) -> None:
    events = session.info.pop("notify", None)
    if events and _sender is not None:
        for event_type, payload in events:
            _sender.submit(event_type, payload)


@event.listens_for(Session, "after_rollback")
def _after_rollback(session: Session) -> None:
    session.info.pop("notify", None)


# Payloads


def base(session: Session, event_type: str) -> dict:
    from periodicool.library import get_setting

    return {
        "eventType": event_type,
        "instanceName": INSTANCE_NAME,
        "applicationUrl": str(get_setting(session, APPLICATION_URL_KEY, "") or ""),
        "date": datetime.now(UTC).isoformat(timespec="seconds"),
    }


def magazine_info(mag) -> dict | None:
    if mag is None:
        return None
    frequency = getattr(mag.frequency, "value", mag.frequency)
    return {"id": mag.id, "title": mag.title, "issn": mag.issn, "frequency": frequency}


def issue_info(issue, key: str | None = None) -> dict | None:
    if issue is None:
        return {"key": key} if key else None
    return {
        "key": issue.key,
        "coverDate": issue.cover_date.isoformat() if issue.cover_date else None,
        "issueNumber": issue.issue_number,
        "volumeNumber": issue.volume_number,
        "special": bool(issue.special),
    }


def release_info(session: Session, g) -> dict:
    from periodicool.models import Indexer, Release

    release = session.get(Release, g.release_id) if g.release_id else None
    entry = session.get(Indexer, release.source_id) if release and release.source_id else None
    return {
        "title": g.title,
        "indexer": (release.indexer if release else None) or (entry.name if entry else None),
        "size": release.size if release else g.size_bytes,
        "protocol": g.protocol,
        "downloadClient": g.client_label,
        "downloadId": g.job_id,
    }


def for_history(session: Session, history_event, magazine_id, issue_key, grab=None, data=None):
    """The webhook event for a history row, or None when it has none."""
    from periodicool.models import HistoryEvent, Issue, Magazine

    event_type = {
        HistoryEvent.GRABBED: "Grab",
        HistoryEvent.IMPORTED: "Download",
        HistoryEvent.DOWNLOAD_FAILED: "DownloadFailure",
        HistoryEvent.IMPORT_FAILED: "ImportFailure",
        HistoryEvent.IMPORT_REVIEW: "ManualInteractionRequired",
    }.get(history_event)
    if event_type is None or not _anyone_listening(session, event_type):
        return
    mag = session.get(Magazine, magazine_id) if magazine_id else None
    issue = None
    if mag is not None and issue_key:
        issue = session.scalars(
            select(Issue).where(Issue.magazine_id == mag.id, Issue.key == issue_key)
        ).first()
    payload = base(session, event_type) | {
        "magazine": magazine_info(mag),
        "issue": issue_info(issue, issue_key),
    }
    if grab is not None:
        payload["release"] = release_info(session, grab)
    data = data or {}
    if data.get("reason"):
        payload["reason"] = str(data["reason"])[:1000]
    if event_type == "Download" and issue is not None and issue.file_path:
        payload["file"] = {
            "path": issue.file_path,  # relative to the library
            "format": issue.file_format,
            "size": issue.file_size,
        }
    queue_event(session, event_type, payload)


def magazine_event(session: Session, event_type: str, mag) -> None:
    if _anyone_listening(session, event_type):
        queue_event(
            session, event_type, base(session, event_type) | {"magazine": magazine_info(mag)}
        )


def health_event(session: Session, restored: bool, check) -> None:
    event_type = "HealthRestored" if restored else "Health"
    if _anyone_listening(session, event_type):
        queue_event(
            session,
            event_type,
            base(session, event_type)
            | {
                "health": {
                    "name": check["name"],
                    "level": check["kind"],
                    "message": check["message"],
                    "fix": check.get("fix", ""),
                }
            },
        )


def _anyone_listening(session: Session, event_type: str) -> bool:
    """Skip building a payload when no enabled connection wants the event."""
    from periodicool.models import Notification

    return any(
        event_type in (events or [])
        for events in session.scalars(
            select(Notification.events).where(Notification.enabled.is_(True))
        )
    )


# Sending


def _no_redirects():
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None  # never follow: auth and headers must not reach another host

    return urllib.request.build_opener(NoRedirect)


def _urllib_transport(method: str, url: str, headers: dict, body: bytes, timeout: float) -> int:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with _no_redirects().open(req, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


def test(row, payload: dict, transport=None, settings=None) -> tuple[bool, str]:
    """Send one Test event to a webhook, or run a script with it (30 seconds at most)."""
    if row.kind != SCRIPT:
        return deliver(row, "Test", payload, transport)
    result = _run_script(row.settings or {}, payload, settings, SCRIPT_TEST_LIMIT_S)
    _log_script(row.name, "Test", result)
    return result.ok, result.what


def deliver(row, event_type: str, payload: dict, transport=None) -> tuple[bool, str]:
    """Send one event to one webhook entry. Returns (sent, what happened)."""
    settings = row.settings or {}
    method = "PUT" if settings.get("method") == "PUT" else "POST"
    headers = {"User-Agent": USER_AGENT, "Content-Type": "application/json"}
    for name, value in settings.get("headers") or []:
        if name and name.lower() not in RESERVED_HEADERS:
            headers[name] = value
    if row.username or row.password:
        token = base64.b64encode(f"{row.username or ''}:{row.password or ''}".encode()).decode()
        headers["Authorization"] = f"Basic {token}"
    body = json.dumps(payload).encode()
    try:
        status = (transport or _urllib_transport)(method, row.url, headers, body, TIMEOUT_S)
    except (OSError, ValueError) as exc:
        return False, f"cannot reach the webhook: {_redact(row, exc)}"
    if 200 <= status < 300:
        return True, f"answered {status}"
    if 300 <= status < 400:
        return False, f"answered {status} (a redirect; PeriodiCool does not follow them)"
    return False, f"answered {status}"


def _redact(row, text) -> str:
    text = str(text)
    secrets = [row.password] + [v for _, v in (row.settings or {}).get("headers") or []]
    for secret in secrets:
        if secret:
            text = text.replace(secret, "REDACTED")
    return text


def _wanting(session: Session, event_type: str, payload: dict, scripts: bool) -> list:
    """The enabled webhooks, or scripts, that want this event."""
    from periodicool.models import Notification

    level = (payload.get("health") or {}).get("level")
    return [
        row
        for row in session.scalars(
            select(Notification).where(Notification.enabled.is_(True)).order_by(Notification.id)
        )
        if (row.kind == SCRIPT) is scripts
        and event_type in (row.events or [])
        and not (
            event_type == "Health"
            and level == "warn"
            and not (row.settings or {}).get("include_health_warnings")
        )
    ]


def send_to_all(sessions: Callable[[], Session], event_type: str, payload: dict, transport=None):
    """Send to every enabled webhook that wants the event, and note each result."""
    with sessions() as session:
        for row in _wanting(session, event_type, payload, scripts=False):
            sent, what = deliver(row, event_type, payload, transport)
            record_result(row, sent, what)
            if sent:
                log.info("Webhook %s: %s %s", row.name, event_type, what)
            else:
                log.warning("Webhook %s: %s not sent, %s", row.name, event_type, what)
        session.commit()


def run_scripts(sessions, event_type: str, payload: dict, settings, stopping=None) -> None:
    """Run every enabled script that wants the event, one after the other. No database
    session is open while a script runs, since it can take minutes."""
    from periodicool.models import Notification

    with sessions() as session:
        rows = [
            (row.id, row.name, dict(row.settings or {}))
            for row in _wanting(session, event_type, payload, scripts=True)
        ]
    for row_id, name, options in rows:
        if stopping is not None and stopping.is_set():
            log.warning("Script %s: %s skipped, PeriodiCool is stopping", name, event_type)
            continue
        result = _run_script(options, payload, settings)
        _log_script(name, event_type, result)
        with sessions() as session:
            if (row := session.get(Notification, row_id)) is not None:
                record_result(row, result.ok, result.what)
            if event_type == "Download":
                _recheck_size(session, payload, settings.library_dir)
            session.commit()


def _run_script(options: dict, payload: dict, settings, limit: float | None = None):
    timeout = float(options.get("timeout_s") or scripts.DEFAULT_TIMEOUT_S)
    if limit is not None:
        timeout = min(timeout, limit)
    own = scripts.variables(payload, settings.library_dir)
    return scripts.run(options.get("path") or "", own, settings, timeout)


def _log_script(name: str, event_type: str, result) -> None:
    level = logging.INFO if result.ok else logging.WARNING
    log.log(level, "Script %s: %s %s", name, event_type, result.what)
    if result.output:
        log.log(level, "Script %s printed: %s", name, result.output)


def _recheck_size(session: Session, payload: dict, library_dir) -> None:
    """A script may have rewritten the imported file: keep its stored size right."""
    from periodicool.models import Issue

    path = (payload.get("file") or {}).get("path")
    magazine_id = (payload.get("magazine") or {}).get("id")
    if not path or not magazine_id:
        return
    issue = session.scalars(
        select(Issue).where(Issue.magazine_id == magazine_id, Issue.file_path == path)
    ).first()
    if issue is None:
        return
    try:
        size = (library_dir / path).stat().st_size
    except OSError:
        log.warning("%s is gone after a custom script ran", path)
        return
    if size != issue.file_size:
        issue.file_size = size


def record_result(row, sent: bool, what: str) -> None:
    row.last_sent_at = datetime.now(UTC)
    row.last_status = "sent" if sent else "failed"
    row.last_error = None if sent else what[:500]


class _Worker:
    """One thread that handles queued events in order."""

    def __init__(self, name: str, handle: Callable[[str, dict], None]) -> None:
        self._handle = handle
        self._queue: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()

    def submit(self, event_type: str, payload: dict) -> None:
        self._queue.put((event_type, payload))

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            if item[0] == DRAIN:
                item[1].set()
                continue
            self._handle(*item)

    def stop(self, timeout: float) -> None:
        self._queue.put(None)
        self.join(timeout)

    def join(self, timeout: float) -> bool:
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def drain(self, timeout: float) -> None:
        done = threading.Event()
        self._queue.put((DRAIN, done))
        done.wait(timeout)


class Sender:
    """Hands events to the webhooks and to the custom scripts, each on a thread of its
    own so a slow script never holds up a webhook. `inline` does both at once (tests).
    Scripts run only when `settings` is given: they need the library folder."""

    def __init__(self, sessions, transport=None, inline: bool = False, settings=None) -> None:
        self.sessions, self.transport, self.inline = sessions, transport, inline
        self.settings = settings
        self._stopping = threading.Event()
        self._webhooks = self._scripts = None
        if not inline:
            self._webhooks = _Worker("periodicool-notify", self._send)
            if settings is not None:
                self._scripts = _Worker("periodicool-scripts", self._script)

    def submit(self, event_type: str, payload: dict) -> None:
        if self.inline:
            self._send(event_type, payload)
            if self.settings is not None:
                self._script(event_type, payload)
            return
        self._webhooks.submit(event_type, payload)
        if self._scripts is not None:
            self._scripts.submit(event_type, payload)

    def _send(self, event_type: str, payload: dict) -> None:
        try:
            send_to_all(self.sessions, event_type, payload, self.transport)
        except Exception:  # noqa: BLE001  a webhook must never take anything down
            log.exception("Webhook sending failed for %s", event_type)

    def _script(self, event_type: str, payload: dict) -> None:
        try:
            run_scripts(self.sessions, event_type, payload, self.settings, self._stopping)
        except Exception:  # noqa: BLE001  nor may a script
            log.exception("Custom scripts failed for %s", event_type)

    def stop(self, timeout: float = 5.0) -> None:
        self._stopping.set()
        if self._webhooks is not None:
            self._webhooks.stop(timeout)
        if self._scripts is not None:
            self._scripts.stop(0)
            until = time.monotonic() + timeout
            while not self._scripts.join(0.1) and time.monotonic() < until:
                scripts.stop_running()

    def drain(self, timeout: float = 5.0) -> None:
        """Wait until everything queued so far is handled (tests)."""
        for worker in (self._webhooks, self._scripts):
            if worker is not None:
                worker.drain(timeout)


DRAIN = object()  # a queue marker: everything before it has been handled
_sender: Sender | None = None


def start(sessions, transport=None, inline: bool = False, settings=None) -> Sender:
    global _sender
    stop()
    _sender = Sender(sessions, transport, inline, settings)
    return _sender


def stop() -> None:
    global _sender
    if _sender is not None:
        _sender.stop()
    _sender = None
