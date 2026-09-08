from msgspec import Struct


class IntMessage(Struct):
    value: int
