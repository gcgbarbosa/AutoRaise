"""Authentication for the MetaBelgica Wikibase instance."""

import requests
import urllib3
from loguru import logger
from wikibaseintegrator import wbi_login
from wikibaseintegrator.wbi_config import config

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

_orig_send = requests.Session.send


def _insecure_send(self, request, **kwargs):
    kwargs["verify"] = False
    return _orig_send(self, request, **kwargs)


requests.Session.send = _insecure_send

from arw.settings import settings  # after the patch: the import reads the settings

logger.debug(
    "TLS verification is off for every request of this process (self-signed wiki)"
)

config["MEDIAWIKI_API_URL"] = settings.mediawiki_api_url
config["USER_AGENT"] = (
    "WikibaseIntegratorBot/1.0 (mailto:gcgbarbosa@gmail.com) WikibaseIntegrator/0.12"
)


class WikibaseAuthenticator:
    """Logins for the wiki: the bot password for reads, the user for writes."""

    @classmethod
    def login_as_user(cls):
        """Log in as the wiki user account, whose rights include page edits."""
        return cls._login(settings.wikibase_username, settings.wikibase_password)

    @classmethod
    def _login(cls, username: str | None, password: str | None):
        logger.debug(
            "login: api={} user={} password={}",
            settings.mediawiki_api_url,
            username,
            "set" if password else "empty",
        )
        logger.info(f"Attempting to log in to Wikibase as {username}...")
        try:
            login = wbi_login.Clientlogin(
                user=username,
                password=password,
                mediawiki_api_url=settings.mediawiki_api_url,
                verify=False,
            )
            logger.info("Logged in successfully.")
            logger.debug("login handle: {}", type(login).__name__)
        except Exception as e:  # noqa: BLE001 - login failure is non-fatal at the CLI boundary
            logger.error(f"Failed to log in: {e}")
            logger.opt(exception=True).debug("login traceback")
            logger.error(
                "Please ensure your Wikibase API URL, username, and bot password are correct."
            )
            login = None

        return login
