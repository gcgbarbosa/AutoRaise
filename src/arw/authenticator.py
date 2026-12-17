"""The API login both write paths use.

The write needs the user account, whose rights include page edits. A development
wiki usually serves a self-signed certificate, and the login is the first request
that fails on it, so verification is off for every request of the process.
"""

import requests
import urllib3
from wikibaseintegrator import wbi_login
from wikibaseintegrator.wbi_config import config

from arw.settings import settings

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ``Clientlogin`` takes ``verify`` in this version but does not forward it to the
# request, so the certificate check is turned off for the session instead.
_orig_send = requests.Session.send


def _insecure_send(self, request, **kwargs):
    kwargs["verify"] = False
    return _orig_send(self, request, **kwargs)


requests.Session.send = _insecure_send

config["MEDIAWIKI_API_URL"] = settings.mediawiki_api_url
config["USER_AGENT"] = (
    "AutoRaiseWikibase/0.1 (https://github.com/GhentCDH/AutoRaiseWikibase) "
    "WikibaseIntegrator/0.12"
)


class WikibaseAuthenticator:
    """One login helper, so the suites and the capture scripts agree."""

    @staticmethod
    def login_as_user():
        """Log in as the wiki user account, whose rights include page edits.

        A failed login raises here, which is deliberate: with a wrong password
        there is no write to capture, and a ``None`` would fail later, further
        from the cause.
        """
        return wbi_login.Clientlogin(
            user=settings.wikibase_username,
            password=settings.wikibase_password,
            mediawiki_api_url=settings.mediawiki_api_url,
            verify=False,
        )
