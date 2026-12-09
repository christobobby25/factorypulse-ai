import uuid

import pytest

from factorypulse.core.errors import ValidationProblem
from factorypulse.core.ids import uuid7
from factorypulse.domain.common import decode_cursor, encode_cursor, like_pattern


def test_uuid7_version_variant_and_monotonic() -> None:
    ids = [uuid7() for _ in range(5000)]
    assert all(u.version == 7 and u.variant == uuid.RFC_4122 for u in ids)
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)


def test_cursor_roundtrip_and_rejects_garbage() -> None:
    u = uuid7()
    assert decode_cursor(encode_cursor(u)) == u
    with pytest.raises(ValidationProblem):
        decode_cursor("!!not-a-cursor!!")


def test_like_pattern_escapes_wildcards() -> None:
    assert like_pattern("50%_off\\") == r"%50\%\_off\\%"
