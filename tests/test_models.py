"""Tests for the option enums."""

from __future__ import annotations

from typing import get_args

import pytest

from aspy21 import IncludeFields, OutputFormat, ReaderType
from aspy21.arguments import IncludeName, OutputName, ReadTypeName


@pytest.mark.parametrize(
    "member", [*ReaderType, *IncludeFields, *OutputFormat], ids=lambda member: repr(member)
)
def test_enum_members_are_their_values_as_strings(member):
    """Options compare equal to, print as and format as their string value."""
    assert member == member.value
    assert str(member) == member.value
    assert f"{member}" == member.value


@pytest.mark.parametrize(
    ("names", "enum"),
    [(ReadTypeName, ReaderType), (IncludeName, IncludeFields), (OutputName, OutputFormat)],
)
def test_type_checkers_know_every_value(names, enum):
    assert set(get_args(names)) == set(enum)
