"""Mutation operations accepted at the Stripe SDK boundary."""
from enum import StrEnum


class StripeMutation(StrEnum):
    CREATE = "create"
    UPDATE = "update"
