"""Connection settings, read from the environment and ``./.env``.

The API write and the SQL write read the same file: ``.env.example`` lists every
value. ``mise`` exports the file into the shell, and this module reads it as a
fallback so a plain ``.venv/bin/python`` sees the same values.
"""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """The values both write paths need, with the defaults of a local install."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    log_level: str = "INFO"

    mediawiki_api_url: str = "https://wikibase.example/w/api.php"
    wikibase_username: str = "admin"
    wikibase_password: str = ""

    db_host: str = "127.0.0.1"
    db_port: int = 3306
    db_user: str = "root"
    db_password: str = ""
    db_name: str = "my_wiki"


settings = Settings()
