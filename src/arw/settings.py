"""Runtime settings, read from the environment and from ``.env``.

Every field defaults to the value of the development stack, so a checkout runs
against it without a ``.env`` file. A real deployment overrides the fields it
needs through the environment.
"""

import sys
from pathlib import Path
from typing import Literal

from loguru import logger
from pydantic_settings import BaseSettings, SettingsConfigDict

# The file a checkout keeps its local values in.
ENV_FILE = ".env"


class Settings(BaseSettings):
    """The Wikibase instance and the credentials of the clients that use it."""

    model_config = SettingsConfigDict(env_file=ENV_FILE, env_file_encoding="utf-8")

    # ``LOG_LEVEL=DEBUG`` in the environment or in ``.env`` shows every record of
    # the package, which is what a problem in a write needs.
    log_level: Literal[
        "TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"
    ] = "INFO"

    mediawiki_api_url: str = "https://wikibase.example/w/api.php"
    wikibase_username: str = "admin"
    wikibase_password: str = "r3JioMqZij1AidEUCHPY"

    db_host: str = "wikibase.example"
    db_port: int = 3306
    db_user: str = "root"
    db_password: str = "r3JioMqZij1AidEUCHPY"
    db_name: str = "my_wiki"


settings = Settings()

# One sink for the whole package: the level comes from the settings, so the
# environment decides how much detail is written. The default format names the
# record's module, function and line, which is what a traceback needs to line up
# with the log.
logger.remove()
logger.add(
    sys.stderr,
    level=settings.log_level,
    backtrace=True,
    # diagnose=False keeps the values of the frames out of a traceback: two of
    # the settings are passwords.
    diagnose=False,
)


def _presence(value: str) -> str:
    """Report a secret by its presence, never by its value."""
    return "set" if value else "empty"


logger.debug(
    "settings loaded from {}: api={} wikibase_user={} wikibase_password={} "
    "db={}:{}/{} db_user={} db_password={} log_level={}",
    f"{ENV_FILE} (found)"
    if Path(ENV_FILE).exists()
    else f"{ENV_FILE} (absent: environment and defaults only)",
    settings.mediawiki_api_url,
    settings.wikibase_username,
    _presence(settings.wikibase_password),
    settings.db_host,
    settings.db_port,
    settings.db_name,
    settings.db_user,
    _presence(settings.db_password),
    settings.log_level,
)
