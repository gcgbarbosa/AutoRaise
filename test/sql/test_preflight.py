"""The account the writer names is resolved when it is constructed.

A wrong login used to surface inside the first write, after the caller had built a
batch. The constructor reads the actor row instead, so the failure names the account
before any row is written.
"""

import pytest

from arw.db.fast_wbi import FastWbi
from arw.settings import settings

pytestmark = pytest.mark.integration


def test_an_account_without_an_actor_row_is_refused_at_construction():
    database = settings.model_copy(update={"wikibase_username": "no-such-account"})

    with pytest.raises(ValueError, match="no actor row with a user"):
        FastWbi(database=database)


def test_the_configured_account_is_resolved_at_construction():
    writer = FastWbi()

    assert writer._actor_id > 0
    assert writer._user_id > 0
