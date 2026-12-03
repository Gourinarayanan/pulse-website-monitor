import asyncio
import json
import logging
import math
import os
import re
import ssl
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from urllib.parse import urlparse

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, HttpUrl
from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, create_engine, desc, func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

load_dotenv()
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper())
logger = logging.getLogger("pulse")

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./uptime.db")
engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {},
    pool_pre_ping=True,
)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def _float_setting(name: str, default: float, *, allow_zero: bool = False) -> float:
    raw_value = os.getenv(name, str(default))
    try:
        value = float(raw_value)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a number.") from exc
    if not math.isfinite(value) or (value < 0 if allow_zero else value <= 0):
        requirement = "zero or greater" if allow_zero else "greater than zero"
        raise RuntimeError(f"{name} must be {requirement}.")
    return value


try:
    INTERVAL = max(15, int(os.getenv("CHECK_INTERVAL_SECONDS", "60")))
except ValueError as exc:
    raise RuntimeError("CHECK_INTERVAL_SECONDS must be an integer.") from exc

SLOW_MS = _float_setting("SLOW_THRESHOLD_MS", 1000, allow_zero=True)
TIMEOUT = _float_setting("REQUEST_TIMEOUT_SECONDS", 10)
DOWN_ALERT_AFTER_SECONDS = _float_setting("DOWN_ALERT_AFTER_SECONDS", 300)
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.6-flash")
GEMINI_TIMEOUT_MS = 15_000
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
scheduler = AsyncIOScheduler()
active_checks: dict[int, asyncio.Task] = {}
deleting_websites: set[int] = set()


class Base(DeclarativeBase):
    pass


class Website(Base):
    __tablename__ = "websites"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    url: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    checks: Mapped[list["Check"]] = relationship(
        back_populates="website",
        cascade="all, delete-orphan",
    )


class Check(Base):
    __tablename__ = "checks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    website_id: Mapped[int] = mapped_column(ForeignKey("websites.id"), index=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    status: Mapped[str] = mapped_column(String)
    response_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    website: Mapped[Website] = relationship(back_populates="checks")


class Incident(Base):
    __tablename__ = "incidents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    website_id: Mapped[int | None] = mapped_column(
        ForeignKey("websites.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    website_name: Mapped[str] = mapped_column(String, nullable=False)
    website_url: Mapped[str] = mapped_column(String, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String, nullable=False, default="ACTIVE", index=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    reminder_sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    website_id: Mapped[int | None] = mapped_column(
        ForeignKey("websites.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    incident_id: Mapped[int | None] = mapped_column(
        ForeignKey("incidents.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    website_name: Mapped[str] = mapped_column(String, nullable=False)
    website_url: Mapped[str] = mapped_column(String, nullable=False)
    type: Mapped[str] = mapped_column(String, nullable=False, index=True)
    message: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)


Base.metadata.create_all(engine)


class AddWebsite(BaseModel):
    url: HttpUrl


def valid_http_url(raw: str) -> bool:
    parsed = urlparse(raw)
    return parsed.scheme in ("http", "https") and bool(parsed.hostname)


def classify_http_status(http_status: int, response_ms: float, slow_threshold_ms: float) -> str:
    if 200 <= http_status < 400:
        return "SLOW" if response_ms >= slow_threshold_ms else "UP"
    return "DOWN"


def website_display_name(url: str) -> str:
    hostname = (urlparse(url).hostname or url).removeprefix("www.")
    first_label = hostname.split(".", 1)[0]
    return first_label[:1].upper() + first_label[1:]


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _notification_message(
    kind: str,
    website_name: str,
    check: Check,
    duration_seconds: float | None = None,
) -> str:
    if kind == "DOWN":
        if check.http_status is not None:
            try:
                reason = HTTPStatus(check.http_status).phrase
            except ValueError:
                reason = check.error or "Request failed"
            return f"{website_name} is DOWN. HTTP {check.http_status} - {reason}."
        return f"{website_name} is DOWN. {check.error or 'No response was received.'}"
    if kind == "RECOVERED":
        return f"{website_name} has recovered and is responding successfully."
    if kind == "DOWN_REMINDER":
        duration_minutes = max(1, math.floor((duration_seconds or 0) / 60))
        return f"{website_name} is still DOWN after {duration_minutes} minute(s)."
    response_time = _format_response_time(check.response_ms)
    return f"{website_name} is SLOW. Response time: {response_time}."


def _add_notification(
    db,
    website: Website,
    incident: Incident | None,
    kind: str,
    check: Check,
    duration_seconds: float | None = None,
) -> None:
    website_name = website_display_name(website.url)
    db.add(Notification(
        website_id=website.id,
        incident_id=incident.id if incident else None,
        website_name=website_name,
        website_url=website.url,
        type=kind,
        message=_notification_message(kind, website_name, check, duration_seconds),
        created_at=check.checked_at,
    ))


def _update_incidents_for_check(db, website: Website, check: Check) -> None:
    active_incident = db.scalar(
        select(Incident)
        .where(Incident.website_id == website.id, Incident.status == "ACTIVE")
        .order_by(desc(Incident.started_at), desc(Incident.id))
    )

    if check.status == "DOWN":
        if active_incident is None:
            active_incident = Incident(
                website_id=website.id,
                website_name=website_display_name(website.url),
                website_url=website.url,
                started_at=check.checked_at,
                status="ACTIVE",
                http_status=check.http_status,
                error=check.error,
            )
            db.add(active_incident)
            db.flush()
            _add_notification(db, website, active_incident, "DOWN", check)
        else:
            active_incident.http_status = check.http_status
            active_incident.error = check.error
            elapsed = (
                _as_utc(check.checked_at) - _as_utc(active_incident.started_at)
            ).total_seconds()
            if active_incident.reminder_sent_at is None and elapsed >= DOWN_ALERT_AFTER_SECONDS:
                _add_notification(
                    db,
                    website,
                    active_incident,
                    "DOWN_REMINDER",
                    check,
                    elapsed,
                )
                active_incident.reminder_sent_at = check.checked_at
        return

    if check.status in {"UP", "SLOW"} and active_incident is not None:
        active_incident.status = "RESOLVED"
        active_incident.resolved_at = check.checked_at


def _connection_error_description(exc: BaseException) -> str:
    messages = []
    certificate_verification_failed = False
    current: BaseException | None = exc
    seen: set[int] = set()

    while current is not None and id(current) not in seen:
        seen.add(id(current))
        messages.append(str(current).lower())
        if isinstance(current, ssl.SSLCertVerificationError):
            certificate_verification_failed = True
            verify_message = getattr(current, "verify_message", "")
            if verify_message:
                messages.append(verify_message.lower())
        current = current.__cause__ or current.__context__

    details = " ".join(messages)
    if re.search(r"certificate(?:\s+has)?\s+expired", details):
        return "The website's SSL certificate has expired."
    if certificate_verification_failed or re.search(
        r"certificate[_ ]verify failed|certificate verification failed",
        details,
    ):
        return "The website's SSL certificate could not be verified. It may be expired or misconfigured."
    return "Connection failed. DNS, TLS, firewall, or host availability may be involved."


def utc_iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def check_to_dict(check: Check) -> dict:
    return {
        "id": check.id,
        "checked_at": utc_iso(check.checked_at),
        "status": check.status,
        "response_ms": check.response_ms,
        "http_status": check.http_status,
        "error": check.error,
    }


def notification_to_dict(notification: Notification) -> dict:
    return {
        "id": notification.id,
        "website_id": notification.website_id,
        "incident_id": notification.incident_id,
        "website_name": notification.website_name,
        "website_url": notification.website_url,
        "type": notification.type,
        "message": notification.message,
        "created_at": utc_iso(notification.created_at),
        "is_read": notification.is_read,
    }


def incident_to_dict(incident: Incident) -> dict:
    end = incident.resolved_at or datetime.now(timezone.utc)
    duration_seconds = max(0, int((_as_utc(end) - _as_utc(incident.started_at)).total_seconds()))
    return {
        "id": incident.id,
        "website_id": incident.website_id,
        "website_name": incident.website_name,
        "website_url": incident.website_url,
        "status": incident.status,
        "started_at": utc_iso(incident.started_at),
        "resolved_at": utc_iso(incident.resolved_at) if incident.resolved_at else None,
        "duration_seconds": duration_seconds,
        "http_status": incident.http_status,
        "error": incident.error,
    }


async def _perform_check(website_id: int, url: str) -> None:
    started = asyncio.get_running_loop().time()
    status = "DOWN"
    http_status = None
    error = None
    response_ms = None

    try:
        async with httpx.AsyncClient(
            timeout=TIMEOUT,
            follow_redirects=True,
            headers={"User-Agent": "UptimeMonitor/1.0"},
        ) as client:
            response = await client.get(url)
        response_ms = (asyncio.get_running_loop().time() - started) * 1000
        http_status = response.status_code
        status = classify_http_status(http_status, response_ms, SLOW_MS)
        if status == "DOWN":
            error = f"HTTP {http_status}"
    except httpx.TimeoutException:
        response_ms = (asyncio.get_running_loop().time() - started) * 1000
        error = f"Request timed out after {TIMEOUT:g} seconds."
    except httpx.ConnectError as exc:
        error = _connection_error_description(exc)
        logger.info("Monitor %s connection failed (%s).", website_id, type(exc).__name__)
    except httpx.RequestError as exc:
        error = "The monitoring request failed because of a network issue."
        logger.info("Monitor %s request failed (%s).", website_id, type(exc).__name__)

    try:
        with SessionLocal() as db:
            website = db.get(Website, website_id)
            check = Check(
                website_id=website_id,
                status=status,
                response_ms=response_ms,
                http_status=http_status,
                error=error,
            )
            db.add(check)
            db.flush()
            if website is not None:
                _update_incidents_for_check(db, website, check)
            db.commit()
    except SQLAlchemyError as exc:
        logger.error("Could not save check for monitor %s (%s).", website_id, type(exc).__name__)
        raise


async def check_website(website_id: int, url: str) -> None:
    if website_id in deleting_websites:
        return
    current_task = active_checks.get(website_id)
    if current_task is not None and not current_task.done():
        await asyncio.shield(current_task)
        return

    task = asyncio.create_task(_perform_check(website_id, url))
    active_checks[website_id] = task

    def clear_active_check(completed_task: asyncio.Task) -> None:
        if active_checks.get(website_id) is completed_task:
            active_checks.pop(website_id, None)

    task.add_done_callback(clear_active_check)
    await asyncio.shield(task)


async def check_all() -> None:
    try:
        with SessionLocal() as db:
            websites = db.scalars(select(Website)).all()
            targets = [(website.id, website.url) for website in websites]
    except SQLAlchemyError as exc:
        logger.error("Could not load monitors for scheduled checks (%s).", type(exc).__name__)
        return

    results = await asyncio.gather(
        *(check_website(website_id, url) for website_id, url in targets),
        return_exceptions=True,
    )
    for (website_id, _), result in zip(targets, results):
        if isinstance(result, BaseException):
            logger.error("Scheduled check failed for monitor %s (%s).", website_id, type(result).__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    scheduler.add_job(
        check_all,
        "interval",
        seconds=INTERVAL,
        id="website_checks",
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    await check_all()
    yield
    scheduler.shutdown(wait=False)


app = FastAPI(title="Website Uptime Monitor", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://pulse-website-monitor.vercel.app",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ],
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
    allow_credentials=False,
)


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/websites")
def list_websites():
    with SessionLocal() as db:
        websites = db.scalars(select(Website).order_by(Website.id.desc())).all()
        result = []
        for website in websites:
            checks = db.scalars(
                select(Check)
                .where(Check.website_id == website.id)
                .order_by(desc(Check.checked_at), desc(Check.id))
                .limit(500)
            ).all()
            latest = checks[0] if checks else None
            total = len(checks)
            up_count = sum(1 for check in checks if check.status in ("UP", "SLOW"))
            result.append({
                "id": website.id,
                "url": website.url,
                "status": latest.status if latest else "PENDING",
                "response_ms": latest.response_ms if latest else None,
                "uptime_percent": round(up_count / total * 100, 2) if total else 100.0,
                "checks": [check_to_dict(check) for check in reversed(checks)],
            })
        return result


@app.get("/api/websites/{website_id}/checks")
def list_website_checks(website_id: int, since: datetime):
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    earliest_allowed = datetime.now(timezone.utc) - timedelta(days=7)
    since = max(since.astimezone(timezone.utc), earliest_allowed).replace(tzinfo=None)

    with SessionLocal() as db:
        if not db.get(Website, website_id):
            raise HTTPException(404, "Website not found")
        checks = db.scalars(
            select(Check)
            .where(Check.website_id == website_id, Check.checked_at >= since)
            .order_by(Check.checked_at, Check.id)
        ).all()
        return [check_to_dict(check) for check in checks]


@app.get("/api/notifications")
def list_notifications(unread_only: bool = False, limit: int = 20):
    with SessionLocal() as db:
        notification_query = select(Notification)
        unread_query = select(func.count(Notification.id)).where(Notification.is_read.is_(False))
        if unread_only:
            notification_query = notification_query.where(Notification.is_read.is_(False))
        notifications = db.scalars(
            notification_query
            .order_by(desc(Notification.created_at), desc(Notification.id))
            .limit(max(1, min(limit, 100)))
        ).all()
        unread_count = db.scalar(unread_query) or 0
        active_incident_count = db.scalar(
            select(func.count(Incident.id)).where(Incident.status == "ACTIVE")
        ) or 0
        return {
            "notifications": [notification_to_dict(item) for item in notifications],
            "unread_count": unread_count,
            "active_incident_count": active_incident_count,
        }


@app.patch("/api/notifications/{notification_id}/read")
def mark_notification_read(notification_id: int):
    with SessionLocal() as db:
        notification = db.get(Notification, notification_id)
        if notification is None:
            raise HTTPException(404, "Notification not found")
        notification.is_read = True
        db.commit()
        return notification_to_dict(notification)


@app.delete("/api/notifications/{notification_id}", status_code=204)
def delete_notification(notification_id: int):
    with SessionLocal() as db:
        notification = db.get(Notification, notification_id)
        if notification is None:
            raise HTTPException(404, "Notification not found")
        db.delete(notification)
        db.commit()


@app.post("/api/notifications/read-all")
def mark_all_notifications_read():
    with SessionLocal() as db:
        result = db.execute(
            update(Notification)
            .where(Notification.is_read.is_(False))
            .values(is_read=True)
        )
        db.commit()
        return {"marked_read": result.rowcount or 0, "unread_count": 0}


@app.get("/api/incidents")
def list_incidents(status: str = "all"):
    if status not in {"all", "active", "resolved"}:
        raise HTTPException(400, "Status must be all, active, or resolved")
    query = select(Incident)
    if status != "all":
        query = query.where(Incident.status == status.upper())
    with SessionLocal() as db:
        incidents = db.scalars(
            query.order_by(desc(Incident.started_at), desc(Incident.id))
        ).all()
        return [incident_to_dict(incident) for incident in incidents]


@app.get("/api/incidents/active")
def list_active_incidents():
    return list_incidents("active")


@app.post("/api/websites", status_code=201)
async def add_website(payload: AddWebsite):
    url = str(payload.url)
    parsed_url = urlparse(url)
    if parsed_url.path == "/" and not parsed_url.query and not parsed_url.fragment:
        url = parsed_url._replace(path="").geturl()
    if not valid_http_url(url):
        raise HTTPException(400, "Only http:// and https:// websites are supported")

    with SessionLocal() as db:
        existing = db.scalar(select(Website).where(Website.url == url))
        if existing:
            raise HTTPException(409, "This website is already being monitored")
        website = Website(url=url)
        db.add(website)
        try:
            db.commit()
            db.refresh(website)
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(409, "This website is already being monitored") from exc
        website_id = website.id

    await check_website(website_id, url)
    return {"id": website_id, "url": url}


@app.delete("/api/websites/{website_id}", status_code=204)
async def delete_website(website_id: int):
    deleting_websites.add(website_id)
    try:
        current_task = active_checks.get(website_id)
        if current_task is not None and not current_task.done():
            await asyncio.shield(current_task)

        with SessionLocal() as db:
            website = db.get(Website, website_id)
            if not website:
                raise HTTPException(404, "Website not found")
            db.execute(
                update(Incident)
                .where(Incident.website_id == website_id)
                .values(website_id=None)
            )
            db.execute(
                update(Notification)
                .where(Notification.website_id == website_id)
                .values(website_id=None)
            )
            db.delete(website)
            db.commit()
    finally:
        deleting_websites.discard(website_id)


@app.post("/api/websites/{website_id}/check")
async def manual_check(website_id: int):
    with SessionLocal() as db:
        website = db.get(Website, website_id)
        if not website:
            raise HTTPException(404, "Website not found")
        url = website.url

    await check_website(website_id, url)
    return {"checked": True}


def _format_response_time(response_ms: float | None) -> str:
    if response_ms is None or not math.isfinite(response_ms) or response_ms < 0:
        return "not recorded"
    if response_ms > 1000:
        hundredths = math.floor(response_ms / 10 + 0.5)
        return f"{hundredths // 100}.{hundredths % 100:02d} s"
    return f"{math.floor(response_ms + 0.5):,} ms"


def _observed_summary(facts: dict) -> str:
    status = facts["status"]
    parts = [f"Latest check: {status}"]
    if facts["http_status"] is not None:
        parts.append(f"HTTP {facts['http_status']}")
    response_ms = facts["response_ms"]
    parts.append(f"response time {_format_response_time(response_ms)}")
    parts.append(f"checked at {facts['checked_at']}")
    return " · ".join(parts) + "."


def _rule_based_explanation(facts: dict) -> str:
    status = facts["status"]
    http_status = facts["http_status"]
    error = (facts.get("error") or "").lower()

    if status == "UP":
        return (
            "The monitored URL responded successfully. This confirms that this address is reachable, "
            "but it does not prove that every page or feature on the website is healthy. "
            "If another page is failing, monitor that exact URL too."
        )
    if status == "SLOW":
        return (
            "The monitored URL responded, but it took longer than the configured slow threshold. "
            "Temporary server load, a slow network route, or a page that needs more work to load can cause this. "
            "Compare another page and check again to see whether the delay continues."
        )
    if http_status is not None:
        if http_status == 401:
            reason = "The server requires authentication for this address."
        elif http_status == 403:
            reason = "The server understood the request but refused access."
        elif http_status == 404:
            reason = "The requested page was not found; the site's home page may still work."
        elif http_status == 429:
            reason = "The server is limiting requests, often temporarily."
        elif 500 <= http_status < 600:
            reason = "The website server reported an error while handling the request."
        else:
            reason = "The server rejected the request or could not serve this address."
        return (
            f"{reason} This result applies to the monitored URL and does not by itself prove the whole website is down. "
            "Check the address, try the home page and another page, then contact the site owner if the error continues."
        )
    if "ssl certificate has expired" in error:
        return (
            "The website's SSL certificate has expired, so the monitor cannot establish a trusted HTTPS connection. "
            "The site owner should renew the certificate and verify that the full certificate chain is installed. "
            "This result applies to the monitored address and does not prove unrelated pages or services are down."
        )
    if "ssl certificate could not be verified" in error:
        return (
            "The website's SSL certificate could not be verified. It may be expired or configured incorrectly. "
            "The site owner should check the certificate and full chain, then run the check again."
        )
    if "timed out" in error:
        return (
            "The monitor did not receive a response before the request timeout. The host may be busy, "
            "or a network route may be delayed. Try again and compare the home page with another monitored page."
        )
    return (
        "The monitor could not establish a connection. The host may be unavailable, or DNS, TLS, "
        "firewall, or network conditions may be preventing access. Retry and check another page; "
        "if all addresses fail, contact the site owner."
    )


def _remove_model_measurements(text: str) -> str:
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    disallowed = re.compile(
        r"\b(response time|latency|milliseconds?|seconds?|secs?)\b"
        r"|\b(?:HTTP\s*)?[1-5]\d{2}\b"
        r"|\b\d+(?:\.\d+)?\s*(?:ms|milliseconds?|seconds?|secs?)\b",
        re.IGNORECASE,
    )
    return " ".join(sentence for sentence in sentences if sentence and not disallowed.search(sentence))


def _log_ai_provider_failure(provider: str, exc: Exception) -> None:
    status_code = getattr(exc, "code", None)
    if not isinstance(status_code, int):
        status_code = getattr(exc, "status_code", None)
    if not isinstance(status_code, int):
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
    if not isinstance(status_code, int) or not 100 <= status_code <= 599:
        status_code = "unknown"
    logger.warning(
        "%s request failed (%s, HTTP %s); trying the next AI provider.",
        provider,
        type(exc).__name__,
        status_code,
    )


async def _generate_groq_explanation(api_key: str, prompt: str) -> str:
    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "model": GROQ_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "max_completion_tokens": 512,
                "reasoning_effort": "low",
            },
        )
        response.raise_for_status()

    choices = response.json().get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ""
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return content if isinstance(content, str) else ""


@app.post("/api/websites/{website_id}/explain")
async def explain(website_id: int, check_id: int | None = None):
    with SessionLocal() as db:
        website = db.get(Website, website_id)
        if not website:
            raise HTTPException(404, "Website not found")
        query = select(Check).where(Check.website_id == website_id)
        if check_id is not None:
            query = query.where(Check.id == check_id)
        check = db.scalar(query.order_by(desc(Check.checked_at), desc(Check.id)))
        if not check:
            detail = "Check not found for this website" if check_id is not None else "No check results yet"
            raise HTTPException(404, detail)
        facts = {
            "website": website.url,
            "status": check.status,
            "http_status": check.http_status,
            "response_ms": check.response_ms,
            "slow_threshold_ms": SLOW_MS,
            "checked_at": utc_iso(check.checked_at),
            "error": check.error,
        }
        check_summary = {
            "id": check.id,
            "checked_at": facts["checked_at"],
            "status": check.status,
            "response_ms": check.response_ms,
            "http_status": check.http_status,
        }

    summary = _observed_summary(facts)
    fallback = f"{summary}\n\n{_rule_based_explanation(facts)}"
    prompt = (
        "Explain this website-monitoring result to a beginner in 2 or 3 short sentences. "
        "Describe what the status and HTTP result mean, plausible causes, and one or two practical checks. "
        "A SLOW status means the recorded response reached or exceeded the configured slow threshold. "
        "The monitored URL may be one page, so do not claim the entire website is down based on one URL. "
        "Do not repeat or estimate response times, durations, or numeric HTTP codes; the application displays "
        "the exact captured values separately. Do not output JSON, dictionaries, or technical stack traces. "
        f"Observed facts: {json.dumps(facts, ensure_ascii=False)}"
    )

    gemini_key = os.getenv("GEMINI_API_KEY")
    if gemini_key:
        try:
            from google import genai
            from google.genai import types

            client = genai.Client(
                api_key=gemini_key,
                http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS),
            )
            response = await asyncio.to_thread(
                client.models.generate_content,
                model=GEMINI_MODEL,
                contents=prompt,
            )
            model_text = _remove_model_measurements(response.text or "")
            if model_text:
                return {"explanation": f"{summary}\n\n{model_text}", "source": "gemini", "check": check_summary}
            logger.warning("Gemini returned no usable explanation; trying the next AI provider.")
        except Exception as exc:
            _log_ai_provider_failure("Gemini", exc)

    groq_key = os.getenv("GROQ_API_KEY")
    if groq_key:
        try:
            response_text = await _generate_groq_explanation(groq_key, prompt)
            model_text = _remove_model_measurements(response_text)
            if model_text:
                return {"explanation": f"{summary}\n\n{model_text}", "source": "groq", "check": check_summary}
            logger.warning("Groq returned no usable explanation; using rule-based guidance.")
        except Exception as exc:
            _log_ai_provider_failure("Groq", exc)

    if not gemini_key and not groq_key:
        logger.warning("No AI provider keys are configured; using rule-based guidance.")

    return {"explanation": fallback, "source": "fallback", "check": check_summary}
