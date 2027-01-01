"""
Do one slice of the daily outreach work from the command line.

    python cron_drip.py

On a host with a scheduler, run this every 15 minutes. On a host without
one, have any external scheduler POST to
/api/lead-scanner/outreach/run-drip with the X-Cron-Key header instead; both
paths call the same function.
"""
import asyncio
import logging
import os
import sys

sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from app.database import close_database_connection, connect_to_database  # noqa: E402
from app.routers.lead_scanner import enrich_prospect  # noqa: E402
from app.services.outreach_automation import run_tick  # noqa: E402

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("cron_drip")


async def main() -> None:
    await connect_to_database()
    try:
        summary = await run_tick(enrich_prospect)
        logger.info("Outreach run: %s", summary)
    finally:
        await close_database_connection()


if __name__ == "__main__":
    asyncio.run(main())
