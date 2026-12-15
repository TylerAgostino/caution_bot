"""modules.logging_configuration — size-bounded rotation and the startup version line."""

import logging
import os
from pathlib import Path

import pytest

from modules import logging_configuration
from modules.logging_configuration import init_logging


@pytest.fixture
def scratch_cwd(tmp_path):
    """Run against tmp_path, then point logging back at the real logs dir."""
    original = Path.cwd()
    os.chdir(tmp_path)
    try:
        yield tmp_path
    finally:
        os.chdir(original)
        init_logging()


def test_both_log_handlers_rotate_by_size(scratch_cwd):
    logger, _ = init_logging()
    try:
        rotating = [h for h in logger.handlers if isinstance(h, logging.FileHandler)]
        assert len(rotating) == 2, "expected the info and debug log handlers"
        for handler in rotating:
            # maxBytes=0 means the handler never rotates: the bug that let the
            # debug log reach 476 MB.
            assert handler.maxBytes > 0, handler.baseFilename
            assert handler.backupCount == logging_configuration.BACKUP_COUNT
    finally:
        for handler in logger.handlers:
            handler.close()


def test_logs_roll_over_instead_of_growing(scratch_cwd, monkeypatch):
    monkeypatch.setattr(logging_configuration, "MAX_BYTES", 500)
    monkeypatch.setattr(logging_configuration, "DEBUG_MAX_BYTES", 500)
    monkeypatch.setattr(logging_configuration, "BACKUP_COUNT", 2)
    logger, _ = init_logging()
    try:
        for i in range(60):
            logger.info("line %03d %s", i, "x" * 40)
        for handler in logger.handlers:
            handler.flush()

        info_backups = sorted((scratch_cwd / "logs").glob("better_caution_bot.log.*"))
        debug_backups = sorted(
            (scratch_cwd / "logs").glob("better_caution_bot_debug.log.*")
        )
        assert info_backups, "info log never rotated"
        assert debug_backups, "debug log never rotated"
        assert len(info_backups) == len(debug_backups) == 2
        for path in (scratch_cwd / "logs").glob("better_caution_bot*.log*"):
            assert path.stat().st_size <= 600, f"{path.name} outgrew its cap"
    finally:
        for handler in logger.handlers:
            handler.close()


def test_startup_logs_the_version(scratch_cwd, monkeypatch):
    monkeypatch.setattr(logging_configuration, "get_version", lambda: "1.4.0")
    logger, _ = init_logging()
    try:
        for handler in logger.handlers:
            handler.flush()
        debug_log = (scratch_cwd / "logs" / "better_caution_bot_debug.log").read_text(
            encoding="utf-8"
        )
    finally:
        for handler in logger.handlers:
            handler.close()

    assert "BetterCautionBot version 1.4.0" in debug_log
