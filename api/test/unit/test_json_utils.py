from datetime import date

import pytest

from howler.utils.json_utils import canonical_json, content_digest


def test_canonical_json_preserves_identity_encoding():
    assert canonical_json({"z": date(2025, 1, 2), "a": "café"}) == r'{"a":"caf\u00e9","z":"2025-01-02"}'
    assert content_digest({"z": 1, "a": "café"}) == "7498fad05d17e51961ab7834fe2286af2fe9984a7ab22a747321a68747fcb26c"


def test_howler_hash_rejects_non_json_values():
    with pytest.raises(TypeError):
        content_digest({"raw_data": date(2025, 1, 2)}, howler_hash=True)
