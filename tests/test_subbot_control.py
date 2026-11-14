import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from requests import HTTPError

from src import subbot_control
from src.master import MasterBot


async def test_startup_report_and_retry_only_failed_subbots(monkeypatch):
    master = MasterBot.__new__(MasterBot)
    master.bots_work = []
    master.failed_subbot_starts = {}
    master.subbot_start_lock = asyncio.Lock()
    ready = ("ready-token", "ready_bot", -1001, 1)
    failed = ("private-token", "timeout_bot", -1002, 2)
    disabled = ("disabled-token", "disabled_bot", -1003, 3)
    monkeypatch.setattr("src.master.settings.enabled_subbot_usernames", ["ready_bot", "timeout_bot"])
    monkeypatch.setattr("src.master.settings.general_admin", 42)
    master.bots_database = SimpleNamespace(get_bots_info=AsyncMock(return_value=[ready, failed, disabled]))
    master._send_panel_text = AsyncMock()
    master._fetch_channel_username = AsyncMock(side_effect=[
        "channel", HTTPError({"error_code": 504, "description": "private-token"}), "channel",
    ])
    bots = {
        token: SimpleNamespace(bot_info=SimpleNamespace(username=name), channel_id=channel_id, run_bot=AsyncMock())
        for token, name, channel_id, _ in (ready, failed)
    }
    master._create_subbot = AsyncMock(side_effect=lambda token, _: bots[token])

    await master._start_saved_subbot(Mock(), ready)
    await master._start_saved_subbot(Mock(), failed)
    await master._report_subbot_startup(total=2)
    master._send_panel_text.assert_awaited_once_with(
        42, "Запуск сабботов завершён. Запущено 1 из 2.\n\nНе запустились:\n@timeout_bot: getChat, HTTP 504",
    )
    assert await master._handle_subbot_control(["status"]) == "@timeout_bot: getChat, HTTP 504"
    assert "активная привязка не найдена" in await master._handle_subbot_control(["retry", "disabled_bot"])
    results = await asyncio.gather(
        master._handle_subbot_control(["retry", "--all"]),
        master._handle_subbot_control(["retry", "@Timeout_Bot"]),
    )
    assert results.count("@timeout_bot: запущен") == 1
    assert results.count("@timeout_bot: уже запущен") == 1
    assert await master._handle_subbot_control(["retry", "@Timeout_Bot"]) == "@timeout_bot: уже запущен"
    assert await master._handle_subbot_control(["status"]) == "Нет сабботов с ошибкой запуска."
    assert master.bots_work == list(bots.values())
    for bot in bots.values():
        bot.run_bot.assert_awaited_once()


@pytest.mark.skipif(os.name != "posix", reason="The collector uses a Unix socket on Linux")
async def test_command_reaches_running_collector_over_socket(tmp_path, monkeypatch):
    directory = tmp_path / "control"
    monkeypatch.setattr(subbot_control, "SOCKET_DIR", directory)
    monkeypatch.setattr(subbot_control, "SOCKET_PATH", directory / "collector.sock")
    handler = AsyncMock(return_value="@timeout_bot: запущен")

    server = await subbot_control.start_control_server(handler)
    try:
        with pytest.raises(RuntimeError, match="already listening"):
            await subbot_control.start_control_server(handler)
        assert await subbot_control.send_command(["retry", "@timeout_bot"]) == "@timeout_bot: запущен"
        handler.assert_awaited_once_with(["retry", "@timeout_bot"])
    finally:
        server.close()
        await server.wait_closed()
