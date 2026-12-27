"""Remember the last Red startup following an extended outage across suite reloads."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

log = logging.getLogger("red.NHCogs")
DOWNTIME_THRESHOLD = timedelta(hours=12)


async def last_recovery(bot, config) -> datetime | None:
    # Red keeps the first ready time in UTC across extension reloads
    started = bot.uptime.replace(tzinfo=timezone.utc)
    activity = await config.get_raw("bot_activity", default={})
    last_online = activity.get("last_online")
    if last_online and started - datetime.fromisoformat(last_online) > DOWNTIME_THRESHOLD:
        return started
    recovered = activity.get("recovered")
    return datetime.fromisoformat(recovered) if recovered else None


async def record(bot, config) -> None:
    try:
        recovered = await last_recovery(bot, config)
        await config.set_raw("bot_activity", value={
            "last_online": datetime.now(timezone.utc).isoformat(),
            "recovered": recovered.isoformat() if recovered else None,
        })
    except Exception:
        log.exception("Could not save bot activity")


async def track(bot, config) -> None:
    await bot.wait_until_red_ready()
    while True:
        await record(bot, config)
        await asyncio.sleep(60)
