from __future__ import annotations

import pytest

from growth_engine.adapters.inbound.workers.content_jobs import _qc_subject
from growth_engine.adapters.outbound.legacy.qc_adapter import (
    UnsupportedQcConfigurationError,
    compile_effective_qc_policy,
)


@pytest.mark.parametrize(
    ("provenance", "expected"),
    [
        (None, "outside"),
        ({}, "outside"),
        ({"dna_subject": "lobby", "relative_path": "room/ViewHo-room-1/a.jpeg"}, "lobby"),
        ({"dna_subject": "lake_view_room", "reference_local_library_path": "room/ViewHo-room-1/a.jpeg"}, "lake_view_room_1"),
        ({"dna_subject": "lake_view_room", "relative_path": "room/ViewHo-room-2/a.jpeg"}, "lake_view_room_2"),
        ({"dna_subject": "lake_view_room", "relative_path": "room/other/a.jpeg"}, "lake_view_room"),
        ({"dna_subject": "lake_view_room"}, "lake_view_room"),
    ],
)
def test_lake_view_room_is_checked_against_the_photographed_room(provenance, expected) -> None:
    assert _qc_subject(provenance) == expected


@pytest.mark.parametrize("subject", ["lake_view_room_1", "lake_view_room_2"])
def test_both_rooms_compile_with_the_repository_dna(subject: str) -> None:
    assert compile_effective_qc_policy("venho_hotel", subject, None).subject == subject


def test_unknown_room_still_fails_closed() -> None:
    with pytest.raises(UnsupportedQcConfigurationError):
        compile_effective_qc_policy("venho_hotel", "lake_view_room", None)
