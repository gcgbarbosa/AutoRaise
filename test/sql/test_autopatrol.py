"""`rc_patrolled` follows the account's `autopatrol` right, as the API's does.

An account without the right produces an unpatrolled recent change, which
`Special:RecentChanges` marks `!`; an account with it produces the autopatrolled
value, which carries no marker. The writer mirrors that instead of always writing
the unpatrolled value.
"""

import pytest

from arw import authenticator
from arw.db import fast_wbi


@pytest.fixture(autouse=True)
def _cold_cache():
    """`_autopatrol` is cached per process; each test starts from a cold cache."""
    fast_wbi._autopatrol.cache_clear()
    yield
    fast_wbi._autopatrol.cache_clear()


class Account:
    """The one method `_autopatrol` calls on the authenticator."""

    def __init__(self, rights: set[str]):
        self._rights = rights

    def rights(self) -> frozenset[str]:
        return frozenset(self._rights)


def test_an_account_with_autopatrol_marks_its_saves_autopatrolled(monkeypatch):
    monkeypatch.setattr(
        authenticator, "WikibaseAuthenticator", Account({"read", "edit", "autopatrol"})
    )

    assert fast_wbi._autopatrol() is True


def test_an_account_without_it_leaves_the_save_unpatrolled(monkeypatch):
    monkeypatch.setattr(
        authenticator, "WikibaseAuthenticator", Account({"read", "edit"})
    )

    assert fast_wbi._autopatrol() is False


def test_a_failed_rights_read_falls_back_to_unpatrolled(monkeypatch):
    class Down:
        @staticmethod
        def rights():
            raise OSError("no route to the wiki")

    monkeypatch.setattr(authenticator, "WikibaseAuthenticator", Down)

    assert fast_wbi._autopatrol() is False
