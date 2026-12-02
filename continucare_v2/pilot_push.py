"""Opt-in device reminders checked against the current follow-up and device authorization."""

import base64
import hashlib
import json
import re
import sqlite3
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from http.client import HTTPException
from pathlib import Path
from threading import Lock, local
from typing import TYPE_CHECKING, Protocol
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .pilot_cadence import stamp
from .store import WorkflowError, token_hash

if TYPE_CHECKING:
    from .pilot_store import PilotStore

_WINDOW_SECONDS = 300
_BATCH_SEND_LIMIT = 20
_SEND_WORKERS = 4
_HEALTH_TICK_SECONDS = 30
_HEALTH_STALL_SECONDS = 180
_HEALTH_OBSERVATION_MINUTES = 15
_CLAIM_GRACE_SECONDS = 30
_HOSTS = {"fcm.googleapis.com", "updates.push.services.mozilla.com"}
_TITLE = "ContinuCare"
_BODY = "您有一条提醒。打开应用查看。"


class PushTransport(Protocol):
    public_key: str

    def send(self, endpoint: str, p256dh: str, auth: str, payload: str, ttl: int, topic: str) -> int: ...


def provider_origin(endpoint: str) -> str:
    try:
        url = urlsplit(endpoint)
        host = url.hostname or ""
        allowed = host in _HOSTS or re.fullmatch(r"[a-z0-9-]+\.push\.apple\.com", host)
        if (not endpoint.isascii() or any(ord(char) <= 32 or ord(char) == 127 for char in endpoint)
                or "\\" in endpoint or "#" in endpoint or url.scheme != "https"
                or url.netloc not in {host, f"{host}:443"} or not allowed or url.path in {"", "/"}):
            raise ValueError
    except ValueError:
        raise WorkflowError(400, "此浏览器的设备提醒服务不受支持。") from None
    return f"https://{host}"


def _key(value: str, length: int) -> bytes:
    if re.fullmatch(r"[A-Za-z0-9_-]+", value):
        decoded = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        if len(decoded) == length:
            return decoded
    raise ValueError("invalid push key")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def web_push_transport(key_file: str, contact: str) -> PushTransport:
    try:
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        from py_vapid import Vapid, VapidException
        from pywebpush import WebPusher, WebPushException
    except ImportError:
        raise ValueError("请先安装 requirements-v2-push.txt。") from None
    if not contact.startswith(("mailto:", "https://")) or any(char.isspace() for char in contact):
        raise ValueError("请设置推送运营方的联系邮箱或 HTTPS 地址。")
    try:
        vapid = Vapid.from_pem(Path(key_file).read_bytes())
        public_key = vapid.public_key
        if public_key is None:
            raise ValueError
        public = public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
        if len(public) != 65:
            raise ValueError
    except (ValueError, OSError, TypeError, VapidException):
        raise ValueError("无法读取 Web Push 私钥文件。") from None
    try:
        vapid.sign({"aud": "https://fcm.googleapis.com", "sub": contact})
    except VapidException:
        raise ValueError("推送运营方的联系地址无效。") from None

    class Transport:
        concurrent_sends = True
        public_key = base64.urlsafe_b64encode(public).decode().rstrip("=")

        def __init__(self) -> None:
            self.sender = local()
            self.auth_lock = Lock()
            self.auth_headers: dict[str, tuple[datetime, dict[str, str]]] = {}

        def send(self, endpoint: str, p256dh: str, auth: str, payload: str, ttl: int, topic: str) -> int:
            origin = provider_origin(endpoint)
            now = datetime.now(UTC)
            with self.auth_lock:
                expires, headers = self.auth_headers.get(origin, (now, {}))
                if expires < now + timedelta(hours=1):
                    expires = now + timedelta(hours=12)
                    try:
                        headers = vapid.sign({"aud": origin, "sub": contact, "exp": int(expires.timestamp())})
                    except VapidException:
                        raise ValueError("invalid VAPID claims") from None
                    self.auth_headers[origin] = (expires, headers)
            try:
                message = WebPusher({"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}})
                body = message.encode(payload.encode())["body"]
            except WebPushException:
                raise ValueError("invalid push subscription") from None
            request = Request(endpoint, data=body, method="POST", headers={
                **headers, "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream",
                "TTL": str(ttl), "Topic": topic, "Urgency": "normal",
            })
            if not hasattr(self.sender, "opener"):
                self.sender.opener = build_opener(ProxyHandler({}), _NoRedirect())
            try:
                with self.sender.opener.open(request, timeout=3) as response:
                    return response.status
            except HTTPError as problem:
                problem.close()
                return problem.code

    return Transport()


class DeviceReminders:
    def __init__(self, store: "PilotStore", transport: PushTransport | None, origin: str):
        self.store = store
        self.transport = transport
        self._transport_hash = hashlib.sha256(transport.public_key.encode()).hexdigest() if transport else None
        self.payload = json.dumps({
            "web_push": 8030,
            "notification": {"title": _TITLE, "body": _BODY, "lang": "zh-CN",
                             "tag": "continucare-reminder", "navigate": origin + "/preparation?entry=check-in"},
        }, ensure_ascii=False)

    def settings(self, token: str, visit: str, device_id: str = "") -> dict:
        with self.store.tx() as db:
            actor = self.store._actor(db, token, "patient")
            self.store._visit(db, actor, visit)
            device = db.execute(
                "SELECT server_key,device_id,endpoint,p256dh,auth FROM followup_push_devices WHERE visit_id=?", (visit,),
            ).fetchone()
            public_key = self.transport.public_key if self.transport else None
            enabled = bool(device and device["server_key"] == public_key)
            this_device = bool(device and device["device_id"] == device_id)
            result = {"public_key": public_key, "enabled": enabled, "previous_device": bool(device), "this_device": this_device}
            if device and enabled and this_device:
                registration = json.dumps([device["endpoint"], device["p256dh"], device["auth"]],
                                          ensure_ascii=False, separators=(",", ":"))
                result["subscription_fingerprint"] = hashlib.sha256(registration.encode()).hexdigest()
            return result

    @staticmethod
    def _require_current_device_login(db: sqlite3.Connection, token: str, device: str) -> None:
        if not device:
            return
        latest = db.execute(
            "SELECT session_hash FROM followup_push_device_sessions WHERE device_hash=?",
            (token_hash(device),),
        ).fetchone()
        if latest and latest["session_hash"] != token_hash(token):
            raise WorkflowError(409, "此设备上的登录已变更。请在当前工作区重新设置提醒。")

    def enable(self, token: str, visit: str, fields: dict[str, str]) -> None:
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, "patient")
            if not self.transport:
                raise WorkflowError(409, "此工作区暂未开通设备提醒。")
            provider_origin(fields["endpoint"])
            try:
                if _key(fields["p256dh"], 65)[0] != 4:
                    raise ValueError
                _key(fields["auth"], 16)
                _key(fields["device"], 32)
            except ValueError:
                raise WorkflowError(400, "设备订阅无效。请关闭后重新开启提醒。") from None
            row = self.store._visit(db, actor, visit)
            self.store._plan_open(row, row["revision"])
            self._require_current_device_login(db, token, fields["device"])
            if not row["nurse_id"]:
                raise WorkflowError(404, "这份计划没有签到日程。")
            if db.execute(
                "SELECT 1 FROM followup_push_devices WHERE visit_id<>? AND (endpoint=? OR device_id=?)",
                (visit, fields["endpoint"], fields["device"]),
            ).fetchone():
                raise WorkflowError(409, "这台设备已有另一份计划的提醒。请关闭原提醒后再开启。")
            changed = db.execute(
                """INSERT INTO followup_push_devices VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(visit_id) DO UPDATE SET device_id=excluded.device_id,endpoint=excluded.endpoint,
                       p256dh=excluded.p256dh,auth=excluded.auth,server_key=excluded.server_key,
                       consented_at=excluded.consented_at
                   WHERE device_id<>excluded.device_id OR endpoint<>excluded.endpoint OR p256dh<>excluded.p256dh
                      OR auth<>excluded.auth OR server_key<>excluded.server_key""",
                (visit, fields["device"], fields["endpoint"], fields["p256dh"], fields["auth"],
                 self.transport.public_key, stamp(datetime.now(UTC))),
            ).rowcount
            if changed:
                self.store._audit(db, actor["id"], visit, "enabled_device_reminders")

    def disable(self, token: str, visit: str, device: str = "") -> None:
        with self.store.tx(write=True) as db:
            actor = self.store._actor(db, token, "patient")
            self.store._visit(db, actor, visit)
            self._require_current_device_login(db, token, device)
            if db.execute("DELETE FROM followup_push_devices WHERE visit_id=?", (visit,)).rowcount:
                self.store._audit(db, actor["id"], visit, "disabled_device_reminders")

    @staticmethod
    def _candidate(db: sqlite3.Connection, now: datetime, server_key: str, visit: str | None = None) -> sqlite3.Row | None:
        at = stamp(now)
        fresh = stamp(now - timedelta(seconds=_WINDOW_SECONDS - 1))
        return db.execute(
            """WITH current_slot AS (
                       SELECT d.*,s.day,c.id AS cadence_id,
                              CASE WHEN s.reminded_at IS NOT NULL OR s.reminder_at<=:at
                                   THEN 'reminder' ELSE 'prompt' END AS phase,
                              CASE WHEN s.reminded_at IS NOT NULL OR s.reminder_at<=:at
                                   THEN s.reminded_at ELSE s.prompted_at END AS offered_at,
                              CASE WHEN s.reminded_at IS NOT NULL OR s.reminder_at<=:at
                                   THEN s.cutoff_at ELSE s.reminder_at END AS valid_until
                       FROM followup_push_devices d JOIN visits v ON v.id=d.visit_id
                       JOIN accounts p ON p.id=v.patient_id
                       JOIN plans plan ON plan.visit_id=v.id AND plan.revision=v.revision
                       JOIN visit_staffing team ON team.visit_id=v.id
                       JOIN accounts nurse ON nurse.id=team.nurse_id AND nurse.revoked_at IS NULL
                       LEFT JOIN hospital_plan_sources binding ON binding.visit_id=v.id AND binding.revision=v.revision
                       LEFT JOIN hospital_followup_scope scope ON scope.account_id=nurse.id
                                 AND scope.namespace=binding.namespace AND scope.subject=binding.subject
                       JOIN followup_cadences c ON c.visit_id=v.id
                       JOIN followup_cadence_slots s ON s.cadence_id=c.id
                       WHERE d.server_key=:server_key AND NOT v.withdrawn AND p.revoked_at IS NULL
                         AND (:visit IS NULL OR d.visit_id=:visit)
                         AND (binding.visit_id IS NULL OR scope.account_id IS NOT NULL)
                         AND team.patient_opened_at IS NOT NULL AND c.enabled AND c.revision=v.revision
                         AND c.id=(SELECT max(id) FROM followup_cadences WHERE visit_id=v.id)
                         AND s.day<=plan.appointment AND s.due_at<=:at AND s.cutoff_at>:at
                         AND s.resolved_at IS NULL AND s.report_id IS NULL AND s.skipped_at IS NULL
                         AND s.contact_task IS NULL AND NOT EXISTS (
                             SELECT 1 FROM followup_cadence_quiet_slots q WHERE q.cadence_id=c.id AND q.day=s.day
                         )
                   )
                   SELECT * FROM current_slot c
                   WHERE c.offered_at>=:fresh AND c.offered_at<=:at AND c.offered_at>=c.consented_at
                     AND c.valid_until>=:next_second
                     AND NOT EXISTS (SELECT 1 FROM followup_push_attempts r
                                     WHERE r.visit_id=c.visit_id AND r.day=c.day
                                       AND (r.phase=c.phase OR r.phase='reminder'))
                   ORDER BY c.valid_until,c.offered_at,c.visit_id LIMIT 1""",
            {"at": at, "fresh": fresh, "next_second": stamp(now + timedelta(seconds=1)),
             "server_key": server_key, "visit": visit},
        ).fetchone()

    def _claim(self, job: sqlite3.Row, server_key: str, now: datetime | None) -> bool:
        # Selection is read-only. Only authorize an attempt once delivery is ready to start.
        with self.store.tx(write=True) as db:
            moment = now or datetime.now(UTC)
            current = self._candidate(db, moment, server_key, job["visit_id"])
            if not current or dict(current) != dict(job):
                return False
            db.execute("INSERT INTO followup_push_attempts VALUES (?,?,?,?,'claimed')",
                       (job["visit_id"], job["day"], job["phase"], stamp(moment)))
            return True

    def health(self) -> dict | None:
        if self._transport_hash is None:
            return None
        now = datetime.now(UTC)
        with self.store.tx() as db:
            row = db.execute("SELECT last_scan_at FROM followup_push_runtime WHERE transport_hash=?",
                             (self._transport_hash,)).fetchone()
            attempts = db.execute(
                """SELECT count(*) FILTER (WHERE outcome='unconfirmed' OR (outcome='claimed' AND claimed_at<=:grace)),
                          count(*) FILTER (WHERE outcome='gone')
                   FROM followup_push_attempts
                   WHERE outcome IN ('claimed','unconfirmed','gone') AND claimed_at>:first AND claimed_at<=:now""",
                {"first": stamp(now - timedelta(minutes=_HEALTH_OBSERVATION_MINUTES)), "now": stamp(now),
                 "grace": stamp(now - timedelta(seconds=_CLAIM_GRACE_SECONDS))},
            ).fetchone()
        last_scan = row["last_scan_at"] if row else None
        stalled = last_scan is None or now - datetime.fromisoformat(last_scan) > timedelta(seconds=_HEALTH_STALL_SECONDS)
        return {"last_scan": last_scan, "stalled": stalled, "unconfirmed_attempts": attempts[0], "gone_attempts": attempts[1],
                "observation_minutes": _HEALTH_OBSERVATION_MINUTES}

    def dispatch(self, now: datetime | None = None) -> None:
        transport = self.transport
        if not transport or self._transport_hash is None:
            return
        self._dispatch(transport, now)
        completed = now or datetime.now(UTC)
        with self.store.tx(write=True) as db:
            db.execute(
                """INSERT INTO followup_push_runtime VALUES (?,?)
                   ON CONFLICT(transport_hash) DO UPDATE SET last_scan_at=excluded.last_scan_at
                   WHERE last_scan_at<=?""",
                (self._transport_hash, stamp(completed), stamp(completed - timedelta(seconds=_HEALTH_TICK_SECONDS))),
            )

    def _dispatch(self, transport: PushTransport, now: datetime | None) -> None:
        # Local or injected transports can keep their serial send contract.
        context = ThreadPoolExecutor(max_workers=_SEND_WORKERS) if getattr(transport, "concurrent_sends", False) else nullcontext()
        with context as workers:
            pending = set()
            authorized = 0
            # A candidate lost to another worker must not exhaust the batch's delivery slots.
            for _ in range(2 * _BATCH_SEND_LIMIT):
                if len(pending) == _SEND_WORKERS:
                    completed, pending = wait(pending, return_when=FIRST_COMPLETED)
                    for future in completed:
                        future.result()
                with self.store.tx() as db:
                    job = self._candidate(db, now or datetime.now(UTC), transport.public_key)
                if not job:
                    break
                identity = (job["visit_id"], job["day"], job["phase"])
                topic = hashlib.sha256((job["device_id"] + "|" + "|".join(identity)).encode()).hexdigest()[:32]
                # Only claim when a sender has room. The claim rechecks consent and clinical state.
                if not self._claim(job, transport.public_key, now):
                    continue
                authorized += 1
                if workers is None:
                    self._send_claimed(job, identity, topic, transport, now)
                else:
                    pending.add(workers.submit(self._send_claimed, job, identity, topic, transport, now))
                if authorized == _BATCH_SEND_LIMIT:
                    break
            for future in pending:
                future.result()

    def _send_claimed(
        self, job: sqlite3.Row, identity: tuple[str, str, str], topic: str, transport: PushTransport, now: datetime | None,
    ) -> None:
        expires = min(datetime.fromisoformat(job["valid_until"]),
                      datetime.fromisoformat(job["offered_at"]) + timedelta(seconds=_WINDOW_SECONDS))
        remaining = (expires - (now or datetime.now(UTC))).total_seconds()
        outcome = "unconfirmed"
        if remaining >= 1:
            try:
                code = transport.send(job["endpoint"], job["p256dh"], job["auth"], self.payload,
                                      min(_WINDOW_SECONDS, int(remaining)), topic)
                outcome = "accepted" if 200 <= code < 300 else "gone" if code in {404, 410} else "unconfirmed"
            except (OSError, ValueError, WorkflowError, HTTPException):
                # A timeout or malformed response can leave acceptance unknown. Keep the claim.
                outcome = "unconfirmed"
        with self.store.tx(write=True) as db:
            db.execute("UPDATE followup_push_attempts SET outcome=? WHERE visit_id=? AND day=? AND phase=?",
                       (outcome, *identity))
            if outcome == "gone":
                db.execute("DELETE FROM followup_push_devices WHERE visit_id=? AND device_id=? AND endpoint=? AND consented_at=?",
                           (job["visit_id"], job["device_id"], job["endpoint"], job["consented_at"]))
