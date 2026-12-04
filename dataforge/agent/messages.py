"""Chat messages shared by all agent backends."""

from typing import Literal, TypedDict


class Message(TypedDict):
    """One turn of an agent conversation."""

    role: Literal["system", "user", "assistant"]
    content: str
