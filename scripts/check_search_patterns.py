"""Check how a live IP.21 server matches search patterns.

search() treats only * and ? as wildcards, matches a pattern without wildcards as a
substring, and filters every result on the client. The server side is assumed, not known:
this script checks what Browse does with a pattern without wildcards, whether SQL LIKE on
descriptions ignores case, and whether SQLplus supports LIKE ... ESCAPE, which search()
sends for a description search with a literal _ or %.

Read-only. Reads connection settings from .env in the project root (see .env.example) and
uses the first tag in ASPEN_TEST_TAGS that contains an underscore (else the first tag).

Usage:
    python scripts/check_search_patterns.py
"""

from __future__ import annotations

import json
import os
import sys
import urllib.parse

from live_checks import Report, load_settings

from aspy21 import AspenClient, IncludeFields, configure_logging, query_builder
from aspy21.retry import send


def names(results: object) -> list[str]:
    """Tag names from search() results, upper case for comparison."""
    assert isinstance(results, list)
    return [(r["name"] if isinstance(r, dict) else r).upper() for r in results]


def raw_browse_entries(client: AspenClient, datasource: str, pattern: str) -> list[dict]:
    """Send a pattern to Browse exactly as given and return its tag entries unchanged."""
    params = {"dataSource": datasource, "tag": pattern, "max": 1000, "getTrendable": 0}
    query = urllib.parse.urlencode(params, safe="*", quote_via=urllib.parse.quote)
    response = send(
        client._client, "GET", f"{client.base_url}/Browse?{query}", retries=client.retries
    )
    data = response.json()
    tags = data.get("data", {}).get("tags", []) if isinstance(data, dict) else []
    return [t for t in tags if isinstance(t, dict)] if isinstance(tags, list) else []


def raw_browse(client: AspenClient, datasource: str, pattern: str) -> list[str]:
    """Send a pattern to Browse exactly as given and return the tag names, upper case."""
    return [str(t.get("t", "")).upper() for t in raw_browse_entries(client, datasource, pattern)]


def raw_sql(client: AspenClient, datasource: str, sql: str) -> str:
    """Send SQL directly to the SQL endpoint and return the raw response text."""
    xml = (
        f'<SQL g="aspy21_check" t="SQLplus" ds={query_builder.xml_attr(datasource)} '
        f'dso="CHARINT=N;CHARFLOAT=N;CHARTIME=N;CONVERTERRORS=N" '
        f'm="5" to="30" response="Record" s="1">'
        f"{query_builder.cdata(sql)}</SQL>"
    )
    response = send(
        client._client,
        "POST",
        f"{client.base_url}/SQL",
        retries=client.retries,
        content=xml,
        headers={"Content-Type": "text/xml"},
    )
    return response.text


def sql_description(client: AspenClient, datasource: str, tag: str) -> str | None:
    """Return the tag's ip_description from a raw SQL query, None if the tag is not found."""
    sql = (
        "Select name, name->ip_description d from all_records "
        f"where name = {query_builder.sql_literal(tag)}"
    )
    text = raw_sql(client, datasource, sql)
    records = json.loads(text) if text.startswith("[") else []
    for record in records:
        if isinstance(record, dict) and str(record.get("name", "")).upper() == tag.upper():
            return str(record.get("d") or "")
    return None


def main() -> int:
    settings = load_settings()
    if isinstance(settings, str):
        print(f"ERROR: {settings}")
        return 1
    configure_logging(os.getenv("ASPEN_LOG_LEVEL", "ERROR"))
    r, datasource = Report(), settings.datasource
    tag = next((t for t in settings.tags if "_" in t), settings.tags[0])

    r.emit(f"Server: {settings.base_url} ({datasource})")
    r.emit(f"Tag: {tag}")

    with settings.client() as client:
        upper = tag.upper()

        r.emit("\n=== 1a. Browse server behaviour (raw patterns, no client filter)")
        middle = tag[1:-1]
        for label, pattern in (
            ("exact name", tag),
            ("substring without wildcards", middle),
            ("lower case", tag.lower()),
            ("*-wrapped substring", f"*{middle}*"),
            ("? for the last character", f"{tag[:-1]}?"),
            ("? for the second character", f"{tag[0]}?{tag[2:]}"),
        ):
            found = raw_browse(client, datasource, pattern)
            r.info(
                f"{label} ({pattern!r}): {len(found)} results, "
                f"tag {'found' if upper in found else 'NOT found'}"
                + (f", e.g. {found[:3]}" if found else "")
            )

        # SQLplus wildcards are % (any run) and _ (one character): does Browse take them?
        one_char = [
            (f"{tag[:-1]}_", tag[-1]),
            (f"{tag[0]}_{tag[2:]}", tag[1]),
        ]
        underscore_hits = []
        for pattern, replaced in one_char:
            found = raw_browse(client, datasource, pattern)
            hit = upper in found
            if replaced != "_":
                underscore_hits.append(hit)
            r.info(
                f"_ for one character ({pattern!r}): {len(found)} results, "
                f"tag {'found' if hit else 'NOT found'}" + (f", e.g. {found[:3]}" if found else "")
            )
        for label, pattern in (
            ("% at the end", f"{tag[:-2]}%"),
            ("% in the middle", f"{tag[:3]}%{tag[-2:]}"),
        ):
            found = raw_browse(client, datasource, pattern)
            r.info(
                f"{label} ({pattern!r}): {len(found)} results, "
                f"tag {'found' if upper in found else 'NOT found'}"
                + (f", e.g. {found[:3]}" if found else "")
            )
        if not underscore_hits:
            r.info("_ as a Browse wildcard: undetermined (the replaced characters are _)")
        elif all(underscore_hits):
            r.info("_ as a Browse wildcard: YES, _ matches one character")
        elif any(underscore_hits):
            r.info("_ as a Browse wildcard: MIXED, found by one probe only")
        else:
            r.info("_ as a Browse wildcard: NO, _ is not a one-character wildcard")

        entries = raw_browse_entries(client, datasource, tag)
        entry = next((e for e in entries if str(e.get("t", "")).upper() == upper), None)
        r.info(f"raw Browse entry for {tag}: {entry!r}")
        r.info(f"Browse 'n' field: {entry.get('n') if entry else None!r}")
        try:
            description = sql_description(client, datasource, tag)
        except Exception as e:
            description = None
            r.check("SQL returns the tag", False, f"{type(e).__name__}: {e}")
        else:
            r.check("SQL returns the tag", description is not None)
            r.info(f"ip_description via SQL: {description!r}")

        r.emit("\n=== 1b. Browse through search() (tag name only)")
        found = names(client.search(tag))
        r.check("exact name finds the tag", upper in found, f"{len(found)} results")
        found = names(client.search(middle))
        r.check(
            f"pattern without wildcards matches as substring ({middle!r})",
            upper in found,
            f"{len(found)} results",
        )
        found = names(client.search(tag.lower()))
        r.check("lower-case pattern finds the tag (case_sensitive=False)", upper in found)
        found = names(client.search(tag.lower(), case_sensitive=True))
        r.info(f"lower-case pattern with case_sensitive=True: {len(found)} results")
        found = names(client.search(f"{tag[:2]}*"))
        r.check(f"wildcard pattern {tag[:2]!r}* finds the tag", upper in found)
        for pattern in (f"{tag[:-1]}?", f"{tag[0]}?{tag[2:]}"):
            found = names(client.search(pattern))
            r.check(
                f"? matches one character ({pattern!r})", upper in found, f"{len(found)} results"
            )
        # Browse sends no descriptions: search() fetches them through SQL
        results = client.search(tag, include=IncludeFields.DESCRIPTION)
        got = next(
            (
                r.get("description")
                for r in results
                if isinstance(r, dict) and str(r.get("name", "")).upper() == upper
            ),
            None,
        )
        name = "search(include=DESCRIPTION) returns the ip_description from SQL"
        if description or got:
            r.check(name, got == description, f"search {got!r}, SQL {description!r}")
        else:
            r.skip(name, "no description to compare")

        r.emit("\n=== 2. Description search (SQL LIKE)")
        # Browse returns no descriptions: the word to search for comes from ip_description
        text = description or ""
        words = [w for w in text.split() if len(w) >= 3 and "*" not in w and "?" not in w]
        if not words:
            r.skip("description search", f"{tag} has no usable description")
        else:
            word = words[0]
            r.info(f"description {description!r}, searching for {word!r}")
            found = names(client.search(tag, description=word))
            r.check("tag pattern with _ and description word find the tag", upper in found)
            found = names(client.search(tag.lower(), description=word))
            r.info(
                f"lower-case tag pattern with description: "
                f"{'found' if upper in found else 'NOT found'} "
                "(found = the server's LIKE ignores case in tag names)"
            )
            found = names(client.search(tag, description=word.swapcase()))
            r.info(
                f"description in swapped case ({word.swapcase()!r}): "
                f"{'found' if upper in found else 'NOT found'} "
                "(found = the server's LIKE ignores case)"
            )

        r.emit("\n=== 3. LIKE ... ESCAPE")
        if "_" not in tag:
            r.skip("LIKE ... ESCAPE", "no underscore in the tag")
        else:
            head = tag[: tag.index("_")]
            pattern = query_builder.sql_literal(f"{head}!_%")
            sql = (
                f"Select name from all_records where name like {pattern} escape '!' "
                f"and name = {query_builder.sql_literal(tag)}"
            )
            try:
                text = raw_sql(client, datasource, sql)
            except Exception as e:
                r.check("LIKE ... ESCAPE finds the tag", False, f"{type(e).__name__}: {e}")
            else:
                records = json.loads(text) if text.startswith("[") else []
                supported = any(str(r.get("name", "")).upper() == upper for r in records)
                r.check("LIKE ... ESCAPE finds the tag", supported, f"{len(records)} rows")

    return r.finish()


if __name__ == "__main__":
    sys.exit(main())
