import pytest
import respx

from aspy21.tag_types import TAG_TYPES, TagType, TagTypeStore


@pytest.fixture
def mock_api():
    with respx.mock(base_url="https://aspen.local/ProcessData") as respx_mock:
        yield respx_mock


@pytest.fixture(autouse=True)
def retry_sleeps(monkeypatch):
    """Skip waits between request retries; yields the waits that would have happened."""
    sleeps: list[float] = []
    monkeypatch.setattr("aspy21.retry._sleep", sleeps.append)
    yield sleeps


@pytest.fixture(autouse=True)
def forget_tag_types():
    """Tag types are remembered for the whole process: start every test without any."""
    TAG_TYPES.clear()


@pytest.fixture
def definitions_known(monkeypatch):
    """Every tag is known, with a definition that leaves its type to the values.

    For tests that count requests or give an exact sequence of replies: a read then sends
    its data requests only.
    """

    def get(self, identity, keys):
        return dict.fromkeys(keys, TagType.OTHER)

    monkeypatch.setattr(TagTypeStore, "get", get)
