"""When the automatic nightly backup runs.

The server makes one backup a night by itself (``backup:`` in the config: ``enabled``,
``at``, ``keep``), so it works the same under Docker, systemd and on a desktop, with
nothing to add to cron. The time is in the calling-hours time zone (UK by default): the
quiet hours of the people being called, whatever zone the server's own clock is in.

A night the server was off, or that failed, is caught up: the backup is due from its
time until it has succeeded. That also means the first one arrives a minute after the
first start with this feature, so it can be checked straight away. A catch-up waits while
calls are in progress (up to six hours); a failed one is tried again after an hour.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

from xplogent.core import backup
from xplogent.core.config import load_config
from xplogent.core.logging import get_logger

_log = get_logger("nightly")

CHECK_EVERY_S = 300
START_DELAY_S = 60
RETRY_S = 3600
WAIT_FOR_CALLS_S = 6 * 3600


def last_slot(at: str, now: datetime) -> datetime:
    """The most recent moment the backup was planned for (``now`` is in the backup's zone)."""
    hour, minute = (int(x) for x in at.split(":"))
    slot = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return slot if slot <= now else slot - timedelta(days=1)


def due(settings: dict[str, Any], status: dict[str, Any], now: datetime, busy: bool = False) -> bool:
    """Whether to make the nightly backup now."""
    if not settings["enabled"]:
        return False
    slot = last_slot(settings["at"], now)
    if float(status["last_ok_at"] or 0) >= slot.timestamp():
        return False
    ts = now.timestamp()
    if status["last_error"] and 0 <= ts - float(status["last_try_at"] or 0) < RETRY_S:
        return False
    return not (busy and ts - slot.timestamp() < WAIT_FOR_CALLS_S)


def _now() -> datetime:
    from xplogent.voip.hours import _zone

    return datetime.now(_zone(load_config().voip or {}, None)[0])


def info() -> dict[str, Any]:
    """What Settings → Backups shows."""
    s = backup.nightly_settings(load_config().raw)
    now = _now()
    return {**s, "timezone": str(now.tzinfo), **backup.nightly_status(),
            "next_at": (last_slot(s["at"], now) + timedelta(days=1)).timestamp() if s["enabled"] else 0.0}


def run_now() -> dict[str, Any]:
    """Make one now (the schedule, and "Back up now"); a failure also raises an alert."""
    res = backup.run_nightly(backup.nightly_settings(load_config().raw)["keep"])
    if not res["ok"]:
        from xplogent.voip.alerts import alert

        alert("backup_failed", f"the automatic backup failed: {res['error']}", res["error"])
    return res


async def tick() -> bool:
    """One look at the clock; True when a backup was made (or tried)."""
    from xplogent.voip.service import get_service

    settings = backup.nightly_settings(load_config().raw)
    if not due(settings, backup.nightly_status(), _now(), busy=bool(get_service().active)):
        return False
    res = await asyncio.to_thread(run_now)       # off the event loop: calls share it
    if res["ok"]:
        _log.info("nightly backup made: %s (%d bytes)", res["path"], res["size"])
    return True


async def loop() -> None:
    await asyncio.sleep(START_DELAY_S)
    while True:
        try:
            await tick()
        except Exception:  # noqa: BLE001 - tomorrow's backup must not depend on today's error
            _log.exception("nightly backup check failed")
        await asyncio.sleep(CHECK_EVERY_S)
