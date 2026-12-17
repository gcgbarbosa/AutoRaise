"""The API login that the reference write and every read-back need.

The write path of the tests goes through a page-edit right, so it logs in as the
wiki user, not with a bot password. A development wiki usually serves a
self-signed certificate, and the login is the first request that fails on it, so
verification is off for every request of the process.

The values come from `arw.settings`, which reads `.env`: ``MEDIAWIKI_API_URL``,
``WIKIBASE_USERNAME``, and ``WIKIBASE_PASSWORD``.
"""

import urllib3
from requests import Session
from wikibaseintegrator import wbi_login
from wikibaseintegrator.wbi_config import config

from arw.settings import settings

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

_orig_send = Session.send


def _insecure_send(self, request, **kwargs):
    kwargs["verify"] = False
    return _orig_send(self, request, **kwargs)


Session.send = _insecure_send

config["MEDIAWIKI_API_URL"] = settings.mediawiki_api_url
config["USER_AGENT"] = (
    "AutoRaiseWikibase/0.1 (https://github.com/gcgbarbosa) WikibaseIntegrator/0.12"
)


class WikibaseAuthenticator:
    """The one login the suites and the capture scripts take."""

    @classmethod
    def login_as_user(cls):
        """Log in as the wiki user account, whose rights include page edits.

        A failed login raises here: with a wrong password there is no capture to
        take, and a ``None`` login fails later, further from the cause.
        """
        return wbi_login.Clientlogin(
            user=settings.wikibase_username,
            password=settings.wikibase_password,
            mediawiki_api_url=settings.mediawiki_api_url,
            verify=False,
        )

    @classmethod
    def rights(cls) -> frozenset[str]:
        """The rights the configured account holds, as `userinfo` serves them.

        The writer reads this for one bit: an account with `autopatrol` gets its
        recent change marked autopatrolled, as the API does, instead of carrying the
        `!` marker of an unpatrolled edit.
        """
        login = cls.login_as_user()
        response = login.session.get(
            settings.mediawiki_api_url,
            params={
                "action": "query",
                "meta": "userinfo",
                "uiprop": "rights",
                "format": "json",
            },
            timeout=30,
        )
        response.raise_for_status()
        data = response.json()
        if "error" in data:
            raise RuntimeError(
                f"userinfo refused the read: {data['error'].get('info', data['error'])}"
            )

        return frozenset(data["query"]["userinfo"]["rights"])
