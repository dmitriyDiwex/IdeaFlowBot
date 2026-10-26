"""Run one explicitly selected test SubBot, without importing the master process.

Credentials/state live under ignored .venv/. The production .env is never loaded.
Start the isolated compose database first; see docs/TEACHER_REVIEWS_LOCAL_TEST.md.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import site
import sys
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = ROOT / ".venv/teacher-reviews-test.env"
STATE = ROOT / ".venv/teacher-reviews-local"
# Deliberate allowlist: even a copied production env cannot start a live bot here.
BOT_ID = 8639522600
BOT_USERNAME = "podslushke_test_sub_bot"
CHANNEL_ID = -1003606836022
CHANNEL_USERNAME = "@podslushke_test"
GROUP_TITLE = "test_chat"


def configure():
    config = dict(
        line.split("=", 1)
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#") and "=" in line
    )
    token = config.get("TEST_TELEGRAM_BOT_TOKEN", "")
    if token.partition(":")[0] != str(BOT_ID):
        raise RuntimeError("The dedicated test bot token is required")
    password = config.get("TEST_POSTGRES_PASSWORD", "")
    if not password:
        raise RuntimeError("TEST_POSTGRES_PASSWORD is missing from the test env file")
    STATE.mkdir(parents=True, exist_ok=True)
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    # Optional local dependency caches; a normal installed venv also works.
    dependency_dirs = (
        ()
        if sys.prefix != sys.base_prefix
        else (
            ROOT / ".venv/teacher-review-testdeps",
            Path.home() / "AppData/Local/Temp/codex_ideaflow_testdeps",
        )
    )
    for directory in dependency_dirs:
        if directory.is_dir():
            site.addsitedir(str(directory))
    # Prefer complete project caches over partially installed system packages.
    for directory in reversed(dependency_dirs):
        if directory.is_dir():
            sys.path.remove(str(directory))
            sys.path.insert(0, str(directory))
    # Strip inherited application settings before any application imports.
    system_keys = {
        "SYSTEMROOT",
        "WINDIR",
        "PATH",
        "PATHEXT",
        "TEMP",
        "TMP",
        "COMSPEC",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "ALLUSERSPROFILE",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "OS",
    }
    clean = {
        key: value for key, value in os.environ.items() if key.upper() in system_keys
    }
    os.environ.clear()
    os.environ.update(clean)
    dsn = (
        "postgresql+asyncpg://teacher_reviews_test:"
        + urllib.parse.quote(password, safe="")
        + "@127.0.0.1:55439/teacher_reviews_local"
    )
    os.environ.update(
        EDITORIAL_POSTGRES_DSN=dsn,
        LEGACY_DATABASE_URL="sqlite+aiosqlite:///" + (STATE / "legacy.db").as_posix(),
        LEGACY_SQLITE_SOURCE_PATH=str(STATE / "legacy.db"),
        BOT_API_TOKEN="",
        GENERAL_ADMIN="0",
        MODERATORS="",
        ADVERTISING_BOT_TOKEN="",
        ADVERTISING_MANAGER_CHAT_ID="",
        ENABLED_SUBBOT_USERNAMES=BOT_USERNAME,
        EDITORIAL_GENERATION_ENABLED="false",
        EDITORIAL_SCHEDULER_ENABLED="false",
        EDITORIAL_PUBLISHER_ENABLED="false",
        EDITORIAL_MCP_WRITE_ENABLED="false",
        LOGGING_PATH=str(STATE / "bot.log"),
        PYTHONIOENCODING="utf-8",
    )
    # config.py also scans cwd/.env for repeated subbot names. Import it from
    # the empty state directory so even that fallback cannot read production.
    os.chdir(STATE)
    try:
        import config as application_config

        application_config.settings.enabled_subbot_usernames = [BOT_USERNAME]
    finally:
        os.chdir(ROOT)
    return token


def telegram(token, method, **params):
    request = urllib.request.Request(
        "https://api.telegram.org/bot" + token + "/" + method,
        data=urllib.parse.urlencode(params).encode(),
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.load(response)["result"]
    except Exception as exc:
        # urllib's exception text can include the secret request URL.
        raise RuntimeError(f"Telegram {method} failed ({type(exc).__name__})") from None


def discover(token):
    me = telegram(token, "getMe")
    if me["id"] != BOT_ID or me.get("username") != BOT_USERNAME:
        raise RuntimeError("Bot identity does not match the test allowlist")
    if telegram(token, "getWebhookInfo").get("url"):
        raise RuntimeError("Test bot has a webhook; it was left unchanged")
    channel = telegram(token, "getChat", chat_id=CHANNEL_USERNAME)
    if channel["id"] != CHANNEL_ID:
        raise RuntimeError("Channel identity does not match the test allowlist")
    role = telegram(token, "getChatMember", chat_id=CHANNEL_ID, user_id=BOT_ID)
    if role["status"] != "administrator" or not role.get("can_post_messages"):
        raise RuntimeError("Test bot needs posting rights in the test channel")
    saved_path = STATE / "binding.json"
    saved = json.loads(saved_path.read_text()) if saved_path.exists() else {}
    candidates = {saved["chat_id"]} if saved.get("chat_id") else set()
    # No offset: discovery does not acknowledge or discard pending updates.
    for update in telegram(token, "getUpdates", timeout=0, limit=100):
        event = update.get("message") or update.get("my_chat_member") or {}
        chat = event.get("chat", {})
        if (
            chat.get("type") in {"group", "supergroup"}
            and chat.get("title") == GROUP_TITLE
        ):
            candidates.add(chat["id"])
    if len(candidates) != 1:
        print(
            "WAITING: Add the test bot as admin to test_chat and send "
            f"/teacher_reviews@{BOT_USERNAME} there.",
            flush=True,
        )
        return None
    chat_id = candidates.pop()
    group = telegram(token, "getChat", chat_id=chat_id)
    if group.get("title") != GROUP_TITLE:
        raise RuntimeError("Saved moderation group title changed; verify binding.json")
    role = telegram(token, "getChatMember", chat_id=chat_id, user_id=BOT_ID)
    if role["status"] != "administrator":
        raise RuntimeError("Test bot must be an administrator of test_chat")
    admins = telegram(token, "getChatAdministrators", chat_id=chat_id)
    owner = next(
        member["user"]["id"] for member in admins if member["status"] == "creator"
    )
    binding = {
        "chat_id": chat_id,
        "admin_id": owner,
        "bot_id": BOT_ID,
        "channel_id": CHANNEL_ID,
    }
    saved_path.write_text(json.dumps(binding), encoding="utf-8")
    print(
        f"Verified test bot @{BOT_USERNAME}, channel {CHANNEL_ID}, group {chat_id}.",
        flush=True,
    )
    return binding


def migrate():
    from alembic import command
    from alembic.config import Config

    # All application imports see only the hardcoded loopback DSN from configure().
    command.upgrade(Config(str(ROOT / "alembic.ini")), "head")


async def prepare(token, binding):
    from sqlalchemy import insert, select
    from config import settings
    from src.core_database.database import create_table
    from src.core_database.models.bots_data import BotsData
    from src.core_database.models.chat_admins import ChatAdmins
    from src.core_database.models.db_helper import db_helper
    from src.editorial.db.session import session_factory
    from src.editorial.models.channel import Channel

    settings.general_admin = binding["admin_id"]
    settings.enabled_subbot_usernames = [BOT_USERNAME]
    await create_table()
    async with db_helper.engine.begin() as connection:
        if (
            await connection.scalar(
                select(BotsData.id).where(BotsData.channel_id == CHANNEL_ID)
            )
            is None
        ):
            await connection.execute(
                insert(BotsData).values(
                    bot_api_token=token,
                    bot_username=BOT_USERNAME,
                    channel_id=CHANNEL_ID,
                )
            )
        if (
            await connection.scalar(
                select(ChatAdmins.id).where(
                    ChatAdmins.bot_id == BOT_ID,
                    ChatAdmins.chat_id == binding["chat_id"],
                )
            )
            is None
        ):
            await connection.execute(
                insert(ChatAdmins).values(bot_id=BOT_ID, chat_id=binding["chat_id"])
            )
    async with session_factory() as session, session.begin():
        channel = await session.scalar(
            select(Channel).where(Channel.tg_channel_id == CHANNEL_ID)
        )
        if channel is None:
            session.add(
                Channel(
                    tg_channel_id=CHANNEL_ID,
                    short_code="teacher-reviews-local-test",
                    title="Teacher reviews local test",
                    allow_generated=False,
                    allow_pastes=False,
                    auto_slots_enabled=False,
                )
            )


def allowed_update(update, group_id):
    message = update.message or (
        update.callback_query.message if update.callback_query else None
    )
    event = message or update.my_chat_member
    if event is None:
        return False
    return event.chat.type == "private" or event.chat.id == group_id


async def run(token, binding):
    from loguru import logger
    from config import settings
    from src.worker import SubBot
    from src.core_database.models.db_helper import db_helper
    from src.editorial.db.session import engine

    logger.remove()
    logger.add(
        str(STATE / "bot.log"),
        level="INFO",
        rotation="5 MB",
        retention=2,
        backtrace=False,
        diagnose=False,
    )
    await prepare(token, binding)

    async def no_advertising(**kwargs):
        return None

    # Use the real SubBot and real handler registration, never MasterBot.
    bot = SubBot(
        BOT_USERNAME,
        token,
        CHANNEL_USERNAME,
        "Локальная тестовая предложка. Выберите действие.",
        settings.ban_msg,
        settings.send_post_msg,
        no_advertising,
    )
    tick_task = None
    stop_file = STATE / "STOP"
    stop_file.unlink(missing_ok=True)
    (STATE / "pid").write_text(str(os.getpid()))
    try:
        # Call setup directly so startup failures are not swallowed by create().
        await bot._SubBot__setup_bot_info()
        await bot._SubBot__setup_service_msg()
        await bot._SubBot__setup_handlers()
        if not bot.teacher_review_ui or not bot.teacher_review_moderator_ui:
            raise RuntimeError("Teacher review handlers did not initialize")

        async def ticks():
            while not stop_file.exists():
                try:
                    await asyncio.wait_for(bot.teacher_reviews_tick(), timeout=60)
                except Exception as exc:
                    logger.warning(
                        "Local reminder tick failed ({})", type(exc).__name__
                    )
                await asyncio.sleep(30)

        tick_task = asyncio.create_task(ticks())
        status = {
            **binding,
            "pid": os.getpid(),
            "state": "running",
            "postgres": "127.0.0.1:55439",
        }
        (STATE / "status.json").write_text(json.dumps(status))
        print(
            f"READY: @{BOT_USERNAME}. PostgreSQL 17 on 127.0.0.1:55439. Master bot is not running here.",
            flush=True,
        )
        offset = None
        while not stop_file.exists():
            try:
                updates = await bot.sup_bot.get_updates(
                    offset=offset,
                    timeout=10,
                    request_timeout=15,
                    allowed_updates=["message", "callback_query", "my_chat_member"],
                )
                accepted = [u for u in updates if allowed_update(u, binding["chat_id"])]
                if accepted:
                    await bot.sup_bot.process_new_updates(accepted)
                if updates:
                    offset = updates[-1].update_id + 1
            except Exception as exc:
                # A second poller must fail visibly instead of fighting another process.
                if getattr(exc, "error_code", None) == 409:
                    raise RuntimeError(
                        "Another process is polling the test bot; local polling stopped"
                    ) from None
                logger.warning("Local test polling failed ({})", type(exc).__name__)
                await asyncio.sleep(3)
    finally:
        if tick_task:
            tick_task.cancel()
            await asyncio.gather(tick_task, return_exceptions=True)
        await bot.stop_bot()
        await bot.sup_bot.close_session()
        await db_helper.engine.dispose()
        await engine.dispose()
        (STATE / "status.json").write_text(json.dumps({"state": "stopped"}))
        (STATE / "pid").unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--discover",
        action="store_true",
        help="Verify Telegram resources without starting polling",
    )
    parser.add_argument(
        "--migrate-only",
        action="store_true",
        help="Apply migrations only to the fixed local database",
    )
    args = parser.parse_args()
    token = configure()
    if args.migrate_only:
        migrate()
        return
    binding = discover(token)
    if args.discover:
        return
    if binding is None:
        raise RuntimeError("Test moderation group not found yet")
    migrate()
    asyncio.run(run(token, binding))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        # Never print tracebacks with local token/password variables.
        detail = (
            str(exc)
            if isinstance(exc, RuntimeError)
            else "Check local configuration and dependencies"
        )
        print(f"Local test stopped: {type(exc).__name__}: {detail}", file=sys.stderr)
        sys.exit(1)
