"""The SQL write path for new Wikibase entities."""

from arw.db.errors import FastWbiError
from arw.db.fast_wbi import FastWbi

__all__ = ["FastWbi", "FastWbiError"]
