#!/usr/bin/env python

import asyncio
import os
import signal
import sys
from pathlib import Path

import django
from asgiref.sync import sync_to_async
from django.core.management import call_command
from django.core.management.base import CommandError

BASE_DIR = Path(__file__).resolve().parent
sys.path.append(str(BASE_DIR))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

import logging  # noqa

from apps.bot.dispatcher import start_bots  # noqa

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler(os.environ.get("BOT_LOG_FILE", "bot.log"), encoding="utf-8"),
        logging.StreamHandler(),
    ],
)

logger = logging.getLogger(__name__)


async def main():
    """Main function to start all brand bots"""
    try:
        logger.info("Starting Multi-Tenant VPN Bot Platform...")

        try:
            await sync_to_async(call_command)("setup_bot", sync_plans=True)
        except CommandError as exc:
            logger.warning("Bot setup incomplete: %s; starting existing brands", exc)

        await start_bots()

    except KeyboardInterrupt:
        logger.info("Bot stopped by user before starting.")
    except Exception as e:
        logger.error(f"Bot error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        command = sys.argv[1]
        if command == "init":
            from django.core.management import execute_from_command_line

            execute_from_command_line(["manage.py", "migrate"])
            execute_from_command_line(["manage.py", "collectstatic", "--noinput"])
            print("Database initialized. Create a superuser:")
            execute_from_command_line(["manage.py", "createsuperuser"])
        elif command == "webhook":
            # from aiohttp import web

            # from apps.bot.dispatcher import create_webhook_app

            async def start_webhook():
                shutdown_event = asyncio.Event()

                def signal_handler(sig, frame):
                    logger.info("Shutting down webhook server...")
                    shutdown_event.set()

                loop = asyncio.get_running_loop()
                for sig in (signal.SIGINT, signal.SIGTERM):
                    try:
                        loop.add_signal_handler(sig, signal_handler, sig, None)
                    except NotImplementedError:
                        signal.signal(sig, signal_handler)

                await start_bots()
                # app = create_webhook_app()
                # runner = web.AppRunner(app)
                # await runner.setup()
                # site = web.TCPSite(runner, "localhost", 8080)
                # await site.start()
                # logger.info("Webhook server started on http://localhost:8080")

                await shutdown_event.wait()
                # await runner.cleanup()

            asyncio.run(start_webhook())
        else:
            print("Usage:")
            print("  python manage_bot.py        - Start bots in polling mode")
            print("  python manage_bot.py init   - Initialize database")
            print("  python manage_bot.py webhook - Start webhook server")
    else:
        asyncio.run(main())
