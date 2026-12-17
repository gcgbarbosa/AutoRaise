"""The error the writer raises, shaped like the one the API returns.

A caller that moves between ``entity.write()`` and ``FastWbi.write`` keeps its
error handling: ``code``, ``info`` and ``messages`` carry the same names and the
same text the API uses for the same refusal.
"""


class FastWbiError(Exception):
    """A refused write, before any row of its transaction is kept."""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        info: str | None = None,
        messages: list[dict] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.info = info
        self.messages = messages or []

    @property
    def messages_names(self) -> list[str]:
        return [message["name"] for message in self.messages]
