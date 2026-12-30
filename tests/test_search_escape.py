"""Description searches against a server that follows LIKE and ESCAPE."""

import random
import re
import xml.etree.ElementTree as ET

import httpx
import pytest

from aspy21 import AspenClient, IncludeFields

from .test_sql_injection import split_literals

BASE_URL = "https://aspen.local/ProcessData/AtProcessDataREST.dll"
ALPHABET = "aB1_%!' "


def like_regex(pattern: str, escape: str | None) -> re.Pattern[str]:
    """Translate a LIKE pattern; as in standard SQL, only %, _ and the escape can be escaped."""
    parts = []
    chars = iter(pattern)
    for char in chars:
        if char == escape:
            escaped = next(chars, "")
            assert escaped and escaped in f"%_{escape}", f"invalid escape in {pattern!r}"
            parts.append(re.escape(escaped))
        else:
            parts.append({"%": ".*", "_": "."}.get(char, re.escape(char)))
    return re.compile("".join(parts), re.DOTALL | re.IGNORECASE)


class Server:
    """Answers the search query from (name, description) rows."""

    def __init__(self, rows: list[tuple[str, str]]) -> None:
        self.rows = rows
        self.limit = 0  # of the last request
        self.sent = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        root = ET.fromstring(request.content.decode())
        skeleton, literals = split_literals(root.text or "")
        where = skeleton.split(" where ", 1)[1]
        values = iter(literals)
        filters = []  # each a list of alternatives
        for group in where.split(" and "):
            alternatives = []
            for condition in re.sub(r"^\((.* or .*)\)$", r"\1", group).split(" or "):
                match = re.fullmatch(r"(d|name) like \?( escape \?)?", condition)
                assert match, condition
                pattern = next(values)
                regex = like_regex(pattern, next(values) if match[2] else None)
                alternatives.append((0 if match[1] == "name" else 1, regex))
            filters.append(alternatives)
        assert next(values, None) is None

        found = [
            r
            for r in self.rows
            if all(any(regex.fullmatch(r[i]) for i, regex in group) for group in filters)
        ]
        self.limit = int(root.attrib["m"])
        found = found[: self.limit]
        self.sent = len(found)
        rows = [{"fld": [{"i": i, "v": v} for i, v in enumerate((*r, "1"))]} for r in found]
        return httpx.Response(200, json={"data": [{"rows": rows}]})


def client() -> AspenClient:
    return AspenClient(base_url=BASE_URL, datasource="IP21")


def pattern_regex(pattern: str) -> str:
    """The documented rule: * and ? are the only wildcards; without them, a substring."""
    if "*" not in pattern and "?" not in pattern:
        pattern = f"*{pattern}*"
    return "".join({"*": ".*", "?": "."}.get(char, re.escape(char)) for char in pattern)


def random_text(rng: random.Random, alphabet: str, longest: int) -> str:
    return "".join(rng.choices(alphabet, k=rng.randint(1, longest)))


def test_generated_patterns_find_what_the_pattern_rule_says(mock_api):
    rng = random.Random(21)
    names = sorted({random_text(rng, ALPHABET, 4) for _ in range(300)})
    rows = [(name, random_text(rng, ALPHABET, 5)) for name in names]
    server = Server(rows)
    mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=server)

    found = literal = 0
    with client() as c:
        for _ in range(1500):
            tag = rng.choice(["*", random_text(rng, ALPHABET + "**??", 4)])
            description = random_text(rng, ALPHABET + "**??", 4)
            limit = rng.choice([1, 3, 10_000])
            case_sensitive = rng.random() < 0.3

            result = c.search(
                tag,
                description=description,
                limit=limit,
                case_sensitive=case_sensitive,
                include=IncludeFields.DESCRIPTION,
            )

            search = (tag, description, limit, case_sensitive)
            name_rule = re.compile(pattern_regex(tag), re.IGNORECASE)
            text_rule = re.compile(pattern_regex(description), re.IGNORECASE)
            matches = [
                (name, text)
                for name, text in rows
                if name_rule.fullmatch(name)
                and (text_rule.fullmatch(text) or text_rule.fullmatch(text.lstrip(" ")))
            ]
            # The server ignores case, and sends no row that the pattern does not match, except
            # for a pattern that can also match after blanks
            if pattern_regex(description).startswith(".*"):
                assert server.sent == min(len(matches), server.limit), search
            else:
                assert server.limit == 10_000
            if case_sensitive:
                matches = [r for r in matches if re.fullmatch(pattern_regex(tag), r[0])]
                exact = [r for r in matches if r[0] == tag]
            else:
                exact = [r for r in matches if r[0].lower() == tag.lower()]
            expected = (exact + [r for r in matches if r not in exact])[:limit]
            assert result == [{"name": n, "description": d} for n, d in expected], search
            found += bool(expected)
            literal += bool(expected) and any(char in tag + description for char in "%_!")

    # The patterns are worth comparing: many find tags, also with characters special to LIKE
    assert found > 300
    assert literal > 100


UPPER_FIRST = [(f"FIC_{i}", "Flow") for i in range(5)] + [("Fic_8", "Flow"), ("Fic_9", "Flow")]


def browse_ignoring_case(request: httpx.Request) -> httpx.Response:
    """Browse as IP.21 answers it: * is the only wildcard, case is ignored, max cuts."""
    regex = like_regex(request.url.params["tag"].replace("*", "%"), None)
    names = [name for name, _ in UPPER_FIRST if regex.fullmatch(name)]
    tags = [{"t": name} for name in names[: int(request.url.params["max"])]]
    return httpx.Response(200, json={"data": {"tags": tags}})


@pytest.mark.parametrize("description", [None, "flow"])
@pytest.mark.parametrize("tag", ["Fic*", "Fic_*"])
def test_case_sensitive_search_reads_past_names_in_another_case(mock_api, tag, description):
    """The server ignores case: rows the client drops must not use up the limit."""
    if description:
        mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=Server(UPPER_FIRST))
    else:
        mock_api.get(f"{BASE_URL}/Browse").mock(side_effect=browse_ignoring_case)

    with client() as c:
        found = c.search(tag, description=description, case_sensitive=True, limit=1)
    assert found == ["Fic_8"]


@pytest.mark.parametrize("description", [None, "flow"])
def test_case_sensitive_hybrid_search_reads_past_names_in_another_case(mock_api, description):
    server = Server(UPPER_FIRST)

    def sql(request: httpx.Request) -> httpx.Response:
        if b"aspy21_search" in request.content:
            return server(request)
        if b"aspy21_history" not in request.content:
            return httpx.Response(200, json=[])
        assert b"'Fic_8'" in request.content and b"FIC_" not in request.content
        row = {"ts": "2025-01-01T00:00:00Z", "name": "Fic_8", "value": 1.5}
        return httpx.Response(200, json=[row])

    if not description:
        mock_api.get(f"{BASE_URL}/Browse").mock(side_effect=browse_ignoring_case)
    mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=sql)

    with client() as c:
        rows = c.search(
            "Fic*",
            description=description,
            case_sensitive=True,
            max_tags=1,
            start="2025-01-01 00:00:00",
            end="2025-01-01 01:00:00",
        )
    assert [row["tag"] for row in rows] == ["Fic_8"]


@pytest.mark.parametrize("tag", ["*", "*_*", "1*"])
def test_case_sensitive_pattern_without_letters_keeps_the_limit(mock_api, tag):
    """Names that differ only in case all match it, so the client drops none for their case."""
    browse = mock_api.get(f"{BASE_URL}/Browse").mock(side_effect=browse_ignoring_case)
    sql = mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=Server(UPPER_FIRST))

    with client() as c:
        c.search(tag, case_sensitive=True, limit=1)
        c.search(tag, description="50%", case_sensitive=True, limit=1)

    assert browse.calls.last.request.url.params["max"] == "1"
    assert b' m="1"' in sql.calls.last.request.content


def test_only_the_rows_wanted_are_sent(mock_api):
    """Names that only a wildcard _ matches neither use up the limit nor are sent."""
    server = Server([(f"FICX{i}", "Flow") for i in range(50)] + [("FIC_1", "Flow"), ("FIC_2", "")])
    mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=server)

    with client() as c:
        assert c.search("FIC_*", description="flow", limit=1) == ["FIC_1"]

    assert server.sent == 1


@pytest.mark.parametrize("pattern", ["100%!", "!_", "!!%", "a!%_!b", "_!"])
def test_escape_character_is_literal(mock_api, pattern):
    text = f"x{pattern}x"
    rows = [("T1", text), ("T2", text.replace("!", "")), ("T3", text.replace("_", "y"))]
    mock_api.post(f"{BASE_URL}/SQL").mock(side_effect=Server(rows))

    expected = [name for name, value in rows if pattern in value]
    with client() as c:
        assert c.search(description=pattern) == expected
