"""Check how a live IP.21 server matches search patterns.

search() treats only * and ? as wildcards, matches a pattern without wildcards as a
substring, and filters every result on the client. The server side is assumed, not known:
this script checks what Browse does with a pattern without wildcards, whether SQL LIKE on
descriptions ignores case, and whether SQLplus supports LIKE ... ESCAPE (search() does not
use ESCAPE today; a literal _ or % makes LIKE match more rows and the client drops them).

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
from pathlib import Path

from dotenv import load_dotenv

from aspy21 import AspenClient, IncludeFields, configure_logging, query_builder
from aspy21.retry import send

load_dotenv(Path(__file__).parent.parent / ".env")
configure_logging(os.getenv("ASPEN_LOG_LEVEL", "ERROR"))

failures: list[str] = []


def check(name: str, ok: bool, detail: object = "") -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f": {detail}" if detail else ""))
    if not ok:
        failures.append(name)


def info(text: str) -> None:
    print(f"  [INFO] {text}")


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


def sql_description(client: AspenClient, datasource: str, tag: str) -> str:
    """Return the tag's ip_description from a raw SQL query ("" if there is none)."""
    sql = (
        "Select name, name->ip_description d from all_records "
        f"where name = {query_builder.sql_literal(tag)}"
    )
    text = raw_sql(client, datasource, sql)
    records = json.loads(text) if text.startswith("[") else []
    for record in records:
        if isinstance(record, dict) and str(record.get("name", "")).upper() == tag.upper():
            return str(record.get("d") or "")
    return ""


def main() -> None:
    base_url = os.getenv("ASPEN_BASE_URL")
    datasource = os.getenv("ASPEN_DATASOURCE")
    tags = [t.strip() for t in os.getenv("ASPEN_TEST_TAGS", "").split(",") if t.strip()]
    if not base_url or not datasource or not tags:
        print("ERROR: set ASPEN_BASE_URL, ASPEN_DATASOURCE and ASPEN_TEST_TAGS in .env")
        sys.exit(1)

    tag = next((t for t in tags if "_" in t), tags[0])
    username, password = os.getenv("ASPEN_USERNAME"), os.getenv("ASPEN_PASSWORD")

    print(f"Server: {base_url} ({datasource})")
    print(f"Tag: {tag}")

    with AspenClient(
        base_url,
        datasource=datasource,
        auth=(username, password) if username and password else None,
        verify_ssl=os.getenv("ASPEN_VERIFY_SSL", "True").lower() == "true",
    ) as client:
        upper = tag.upper()

        print("\n=== 1a. Browse server behaviour (raw patterns, no client filter)")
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
            info(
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
            info(
                f"_ for one character ({pattern!r}): {len(found)} results, "
                f"tag {'found' if hit else 'NOT found'}" + (f", e.g. {found[:3]}" if found else "")
            )
        for label, pattern in (
            ("% at the end", f"{tag[:-2]}%"),
            ("% in the middle", f"{tag[:3]}%{tag[-2:]}"),
        ):
            found = raw_browse(client, datasource, pattern)
            info(
                f"{label} ({pattern!r}): {len(found)} results, "
                f"tag {'found' if upper in found else 'NOT found'}"
                + (f", e.g. {found[:3]}" if found else "")
            )
        if not underscore_hits:
            info("_ as a Browse wildcard: undetermined (the replaced characters are _)")
        elif all(underscore_hits):
            info("_ as a Browse wildcard: YES, _ matches one character")
        elif any(underscore_hits):
            info("_ as a Browse wildcard: MIXED, found by one probe only")
        else:
            info("_ as a Browse wildcard: NO, _ is not a one-character wildcard")

        entries = raw_browse_entries(client, datasource, tag)
        entry = next((e for e in entries if str(e.get("t", "")).upper() == upper), None)
        info(f"raw Browse entry for {tag}: {entry!r}")
        info(f"Browse 'n' field: {entry.get('n') if entry else None!r}")
        try:
            description = sql_description(client, datasource, tag)
        except Exception as e:
            description = ""
            info(f"ip_description request failed: {type(e).__name__}: {e}")
        else:
            info(f"ip_description via SQL: {description!r}")

        print("\n=== 1b. Browse through search() (tag name only)")
        found = names(client.search(tag))
        check("exact name finds the tag", upper in found, f"{len(found)} results")
        found = names(client.search(middle))
        check(
            f"pattern without wildcards matches as substring ({middle!r})",
            upper in found,
            f"{len(found)} results",
        )
        found = names(client.search(tag.lower()))
        check("lower-case pattern finds the tag (case_sensitive=False)", upper in found)
        found = names(client.search(tag.lower(), case_sensitive=True))
        info(f"lower-case pattern with case_sensitive=True: {len(found)} results")
        found = names(client.search(f"{tag[:2]}*"))
        check(f"wildcard pattern {tag[:2]!r}* finds the tag", upper in found)
        for pattern in (f"{tag[:-1]}?", f"{tag[0]}?{tag[2:]}"):
            found = names(client.search(pattern))
            check(f"? matches one character ({pattern!r})", upper in found, f"{len(found)} results")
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
        check(
            "search(include=DESCRIPTION) returns the ip_description from SQL",
            got == description,
            f"search {got!r}, SQL {description!r}",
        )

        print("\n=== 2. Description search (SQL LIKE)")
        # Browse returns no descriptions: the word to search for comes from ip_description
        words = [w for w in description.split() if len(w) >= 3 and "*" not in w and "?" not in w]
        if not words:
            info(f"{tag} has no usable description ({description!r}); section skipped")
        else:
            word = words[0]
            info(f"description {description!r}, searching for {word!r}")
            found = names(client.search(tag, description=word))
            check("tag pattern with _ and description word find the tag", upper in found)
            found = names(client.search(tag.lower(), description=word))
            info(
                f"lower-case tag pattern with description: "
                f"{'found' if upper in found else 'NOT found'} "
                "(found = the server's LIKE ignores case in tag names)"
            )
            found = names(client.search(tag, description=word.swapcase()))
            info(
                f"description in swapped case ({word.swapcase()!r}): "
                f"{'found' if upper in found else 'NOT found'} "
                "(found = the server's LIKE ignores case)"
            )

        print("\n=== 3. LIKE ... ESCAPE (not used by search() today)")
        if "_" not in tag:
            info("tag has no underscore; probe skipped")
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
                info(f"ESCAPE request failed: {type(e).__name__}: {e}")
            else:
                records = json.loads(text) if text.startswith("[") else []
                supported = any(str(r.get("name", "")).upper() == upper for r in records)
                info(
                    f"ESCAPE {'supported' if supported else 'NOT supported'}; "
                    f"raw response: {text[:200]}"
                )

    print(f"\n{'All checks passed' if not failures else f'{len(failures)} check(s) failed'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
