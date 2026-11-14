import argparse
import asyncio
import os
import stat
from pathlib import Path
from typing import Awaitable, Callable


SOCKET_DIR = Path("/tmp/ideaflow-subbot-control")
SOCKET_PATH = SOCKET_DIR / "collector.sock"


async def start_control_server(
    handle_command: Callable[[list[str]], Awaitable[str]],
) -> asyncio.Server:
    if os.name != "posix":
        raise RuntimeError("Subbot control requires a Unix socket")
    SOCKET_DIR.mkdir(mode=0o700, exist_ok=True)
    directory = SOCKET_DIR.lstat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.geteuid() or directory.st_mode & 0o077:
        raise PermissionError("Subbot control requires a directory private to the collector user")

    if SOCKET_PATH.exists():
        try:
            _, writer = await asyncio.open_unix_connection(SOCKET_PATH)
        except ConnectionRefusedError:
            SOCKET_PATH.unlink(missing_ok=True)
        else:
            writer.close()
            await writer.wait_closed()
            raise RuntimeError("Subbot control is already listening")

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = await asyncio.wait_for(reader.readline(), timeout=5)
            if request:
                try:
                    reply = await handle_command(request.decode("ascii").split())
                except Exception:
                    reply = "Ошибка команды управления сабботами. Проверьте логи collector-bot."
                writer.write((reply + "\n").encode("utf-8"))
                await writer.drain()
        except (ConnectionError, TimeoutError, ValueError):
            pass
        finally:
            writer.close()

    return await asyncio.start_unix_server(serve, path=SOCKET_PATH, limit=16_384)


async def send_command(command: list[str]) -> str:
    reader, writer = await asyncio.open_unix_connection(SOCKET_PATH)
    try:
        writer.write((" ".join(command) + "\n").encode("ascii"))
        await writer.drain()
        return (await reader.read()).decode("utf-8").strip()
    finally:
        writer.close()
        await writer.wait_closed()


def main() -> None:
    parser = argparse.ArgumentParser(description="Управление запуском сабботов collector-bot")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="показать сабботов, которых не удалось запустить")
    retry = commands.add_parser("retry", help="повторить запуск по username или для всех пропущенных")
    retry.add_argument("usernames", nargs="*")
    retry.add_argument("--all", action="store_true", help="повторить запуск всех пропущенных сабботов")
    args = parser.parse_args()
    command = [args.command]
    if args.command == "retry":
        if args.all == bool(args.usernames):
            retry.error("укажите username сабботов или --all")
        command.extend(["--all"] if args.all else args.usernames)
    try:
        print(asyncio.run(send_command(command)))
    except UnicodeEncodeError:
        parser.exit(2, "Укажите username латиницей.\n")
    except OSError:
        parser.exit(1, "collector-bot недоступен. Дождитесь завершения запуска и проверьте его логи.\n")


if __name__ == "__main__":
    main()
