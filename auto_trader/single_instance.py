"""Single-owner enforcement per PostgreSQL database (FOLIO is a personal single-server app).

A session-level advisory lock is taken on a DEDICATED connection that stays open for the whole app lifetime, before any
mutating startup or background work. A second process on the same database (other port, other machine, uvicorn
workers) is refused. The lock is never re-acquired: if the connection is lost, the process is fenced for good (no
automatic orders, no start, no mutating requests) until it is restarted and wins the lock again.
"""
import asyncio
import logging
import threading

import psycopg

from .settings import settings

logger = logging.getLogger(__name__)

LOCK_CLASS = 0x464F4C49      # 'FOLI'
LOCK_OBJECT = 0x4F574E52     # 'OWNR'
CHECK_INTERVAL_SECONDS = 2.0
CHECK_TIMEOUT_SECONDS = 5.0

_mutex = threading.Lock()
_connection = None
_state = "unmanaged"         # unmanaged (unit tests only) | held | lost
_reason = ""
_watchdog: asyncio.Task | None = None


class SingleInstanceError(RuntimeError):
    """Another FOLIO instance owns this database, or ownership could not be established."""


def _open():
    return psycopg.connect(
        host=settings.postgres_host, port=settings.postgres_port, dbname=settings.postgres_db,
        user=settings.postgres_user, password=settings.postgres_password, connect_timeout=5, autocommit=True,
        keepalives=1, keepalives_idle=10, keepalives_interval=5, keepalives_count=3,
        application_name="folio-single-instance-lock",
    )


def acquire() -> None:
    """Take the lock or raise. Must run before initialize() and every worker. Writes nothing to business tables."""
    global _connection, _state, _reason
    with _mutex:
        if _state in ("held", "lost"):      # a fenced/released process is never re-armed in place: restart it
            raise SingleInstanceError(f"single-instance lock cannot be (re)acquired in state {_state}")
        try:
            conn = _open()
        except psycopg.Error as exc:
            raise SingleInstanceError(f"database unavailable; cannot establish single ownership: {type(exc).__name__}") from exc
        try:
            got = conn.execute("SELECT pg_try_advisory_lock(%s, %s) AS got", (LOCK_CLASS, LOCK_OBJECT)).fetchone()[0]
        except psycopg.Error as exc:
            conn.close()
            raise SingleInstanceError(f"cannot take single-instance lock: {type(exc).__name__}") from exc
        if not got:
            conn.close()
            raise SingleInstanceError("another FOLIO instance already owns this database; refusing to start")
        _connection, _state, _reason = conn, "held", ""


def assert_free() -> None:
    """Launcher pre-check, BEFORE any schema/account preparation: refuse when another instance already owns the database.
    Not a lock (the server's lifespan is the authority); an unreachable database is left for the server to refuse."""
    try:
        conn = _open()
    except psycopg.Error:
        return
    try:
        got = conn.execute("SELECT pg_try_advisory_lock(%s, %s)", (LOCK_CLASS, LOCK_OBJECT)).fetchone()[0]
        if not got:
            raise SingleInstanceError("another FOLIO instance already owns this database; refusing to start")
    finally:
        conn.close()


def _verify() -> None:
    """Raise unless this very session still holds the lock (blocking; call off the event loop)."""
    conn = _connection
    if conn is None:
        raise SingleInstanceError("no lock connection")
    row = conn.execute(
        "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND pid=pg_backend_pid() AND granted "
        "AND classid=%s AND objid=%s AND objsubid=2", (LOCK_CLASS, LOCK_OBJECT)).fetchone()
    if row[0] < 1:
        raise SingleInstanceError("lock no longer held by session")


def fence(reason: str) -> None:
    global _state, _reason
    with _mutex:
        if _state != "held":
            return
        _state, _reason = "lost", reason
    logger.critical("FOLIO single-instance ownership LOST (%s): automatic trading and mutating requests are fenced until restart", reason)


def ensure_owned() -> None:
    """Startup checkpoint: abort startup if ownership was lost meanwhile."""
    if not allowed():
        raise SingleInstanceError("ownership lost during startup: " + (_reason or "not held"))


def allowed() -> bool:
    """True only while this process owns the lock. 'unmanaged' (never set up by the app composition root) stays permissive for unit tests."""
    return _state in ("unmanaged", "held")


def lost_reason() -> str:
    return _reason


def release() -> None:
    global _connection, _state
    with _mutex:
        conn, _connection = _connection, None
        if _state == "held":
            _state = "unmanaged"          # clean shutdown: nothing of this app runs any more (in-process tests reuse the module)
        # a fenced ("lost") process stays fenced even after release
    if conn is not None:
        try:
            conn.close()          # closing the session releases the advisory lock
        except psycopg.Error:
            pass


async def _watch(on_lost) -> None:
    while True:
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)
        if _state != "held":
            return
        try:
            await asyncio.wait_for(asyncio.to_thread(_verify), CHECK_TIMEOUT_SECONDS)
        except (psycopg.Error, SingleInstanceError, asyncio.TimeoutError, OSError) as exc:
            fence(f"{type(exc).__name__}")
            try:
                await on_lost()
            except Exception:
                logger.exception("stopping engines after ownership loss failed")
            return


def start_watchdog(on_lost) -> None:
    global _watchdog
    _watchdog = asyncio.create_task(_watch(on_lost))


async def stop_watchdog() -> None:
    global _watchdog
    task, _watchdog = _watchdog, None
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
