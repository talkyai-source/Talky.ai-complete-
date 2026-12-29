"""Find one license from the exact key or code a buyer gave support.

There is no partial search and no list, so nobody can browse licenses with it.
"""
from __future__ import annotations

import re

from . import codes
from .licenses import DealError
from .webhook import key_digest

_CODE = re.compile(r"TL[A-Z2-7]{32}")


def reference_digest(value: str, product_id: int | None) -> bytes:
    text = value.strip()
    if _CODE.fullmatch(text.upper()):
        if not product_id:
            raise DealError("invalid_reference")
        return codes.reference(product_id, text.upper())
    return key_digest(text)


async def find_license(conn, digest: bytes) -> dict | None:
    row = await conn.fetchrow("SELECT * FROM public.appsumo_find_license($1)", digest)
    return dict(row) if row else None
