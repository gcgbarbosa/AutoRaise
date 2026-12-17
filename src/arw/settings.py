"""The values the writer and the tests read from the environment.

`.env` is the file these values come from: mise exports it into the shell, and the
settings class also reads it directly, so a plain `bash` next to the file works
too. The API values belong to the login, and the `DB_*` values belong to the
writer. ``WIKIBASE_USERNAME`` is both: the login name and the account whose row
the writer writes into `actor` and `watchlist`.

A password never appears in a log record; ``Settings.model_dump`` would print one,
so nothing dumps the whole settings object.
"""

import sys

from loguru import logger
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    mediawiki_api_url: str = "https://wikibase.example/w/api.php"
    wikibase_username: str = "admin"
    wikibase_password: str = ""

    db_host: str = ""
    db_port: int = 3306
    db_user: str = "root"
    db_password: str = ""
    db_name: str = "my_wiki"

    # Optional pins for the entity namespaces. The writer reads them from the wiki's
    # `siteinfo` (`arw.db.namespaces`) before the first write; these four are used
    # only when that read fails, and a value that disagrees with the wiki is logged
    # and ignored. Leave them unset unless the API is unreachable from the writer.
    item_namespace: int | None = None
    item_talk_namespace: int | None = None
    property_namespace: int | None = None
    property_talk_namespace: int | None = None

    log_level: str = "INFO"


settings = Settings()


def configure_logging() -> None:
    """Let `LOG_LEVEL` reach loguru, which otherwise keeps its own handler.

    One handler, once per process: a second call replaces it rather than adding
    another, so a suite that imports this module twice does not print a record twice.
    """
    logger.remove()
    logger.add(sys.stderr, level=settings.log_level.upper())


configure_logging()
