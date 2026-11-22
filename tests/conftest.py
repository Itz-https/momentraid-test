"""Isolate the application before importing test modules."""
from tempfile import TemporaryDirectory

import pytest


def pytest_configure(config):
    data = TemporaryDirectory(prefix="momentraid-tests-")
    environment = pytest.MonkeyPatch()
    environment.setenv("MOMENTRAID_DATA_DIR", data.name)
    environment.setenv("PYTHON_DOTENV_DISABLED", "1")
    for name in ("YOUTUBE_API_KEY", "TWITCH_CLIENT_ID", "TWITCH_CLIENT_SECRET", "GEMINI_API_KEY",
                 "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        environment.setenv(name, "")
    config.add_cleanup(data.cleanup)
    config.add_cleanup(environment.undo)
