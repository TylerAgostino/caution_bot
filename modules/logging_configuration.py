import logging
from logging.config import dictConfig
import os
import re

from modules.version import get_version

# RotatingFileHandler only rotates when maxBytes is set: without it the debug
# log grew to 476 MB with seven useless 1 KB backups sitting next to it.
BACKUP_COUNT = 7
MAX_BYTES = 10 * 1024 * 1024
DEBUG_MAX_BYTES = 50 * 1024 * 1024


class CustomFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        arg_pattern = re.compile(r"%\((\w+)\)")
        arg_names = [x.group(1) for x in arg_pattern.finditer(self._fmt)]
        for field in arg_names:
            if field not in record.__dict__:
                record.__dict__[field] = None

        return super().format(record)


def init_logging(level="INFO"):
    """
    Initializes the logging configuration for the Streamlit application.
    """
    os.makedirs("logs", exist_ok=True)
    LOGFILE = f"logs/better_caution_bot.log"
    DEBUG_LOGFILE = f"logs/better_caution_bot_debug.log"
    dictConfig(
        {
            "version": 1,
            # discord.py is imported before this runs; without this the default
            # True disables every existing discord.* logger and voice failures
            # (DAVE handshake, player thread) leave no trace in these files.
            "disable_existing_loggers": False,
            "formatters": {
                "default": {
                    "format": "%(asctime)s - %(event)s - %(levelname)s - %(message)s",
                    "class": "modules.logging_configuration.CustomFormatter",
                },
                "minimal": {
                    "format": "%(message)s\f",
                    "class": "modules.logging_configuration.CustomFormatter",
                },
            },
            "handlers": {
                "file": {
                    "class": "logging.handlers.RotatingFileHandler",
                    "filename": LOGFILE,
                    "formatter": "minimal",
                    "level": level,
                    "maxBytes": MAX_BYTES,
                    "backupCount": BACKUP_COUNT,
                    "encoding": "utf-8",
                },
                "debug": {
                    "class": "logging.handlers.RotatingFileHandler",
                    "filename": DEBUG_LOGFILE,
                    "formatter": "default",
                    "level": "DEBUG",
                    "maxBytes": DEBUG_MAX_BYTES,
                    "backupCount": BACKUP_COUNT,
                    "encoding": "utf-8",
                },
            },
            "loggers": {"": {"handlers": ["file", "debug"], "level": "DEBUG"}},
        }
    )
    logger = logging.getLogger()
    init = logging.LoggerAdapter(logger, {"event": "init"})
    init.info(f"BetterCautionBot version {get_version()}")
    init.debug(f"Logging to {LOGFILE} and {DEBUG_LOGFILE}")
    return logger, LOGFILE
