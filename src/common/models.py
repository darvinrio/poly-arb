"""Simple Models for testing."""

from msgspec import Struct


class IntMessage(Struct):
    """Int Message."""

    value: int


class StringMessage(Struct):
    """String Message."""

    value: str
