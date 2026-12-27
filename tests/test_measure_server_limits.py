"""Planning, caps, stop rules and name masking of scripts/measure_server_limits.py."""

import importlib.util
import io
import itertools
import json
import re
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

from aspy21 import AspenError

SCRIPT = Path(__file__).parent.parent / "scripts" / "measure_server_limits.py"
NOW = datetime(2026, 1, 31, 12)


def load():
    spec = importlib.util.spec_from_file_location("measure_server_limits", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    return module


m = load()


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    monkeypatch.setattr(m, "PAUSE", 0)


def context(handler, tags=("a.pv", "b.pv", "c.pv", "d.pv"), **options):
    """Return a Context whose requests are answered by handler(sql)."""

    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            found = [{"t": f"TAG{i:04d}.PV", "m": "IP_TEXTMAP"} for i in range(5000)]
            limit = int(request.url.params["max"])
            return httpx.Response(200, json={"data": {"tags": found[:limit]}})
        reply = handler(request.content.decode())
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)

    settings = m.Options(**options)
    masker = m.Masker(["fakeds"])
    masker.add(tags)
    http = httpx.Client(transport=httpx.MockTransport(answer))
    return m.Context(
        options=settings,
        runner=m.Runner(http, "http://test/api", masker, settings),
        requests=m.Requests("fakeds", settings.max_rows),
        masker=masker,
        test_tags=list(tags),
        now=NOW,
    )


def one_row(sql: str):
    return [{"name": "A.PV", "ts": "2026-01-30T01:00:00.000000Z", "value": "1", "avg": 1}]


SQL_ERROR = [{"AtPD_ErrorCode": 3, "AtPD_ErrorString": "Query too long"}]


# --- Planning and caps


@pytest.mark.parametrize(
    ("cap", "steps"),
    [
        (5000, [10, 100, 500, 1000, 2000, 5000]),
        (99_999, [10, 100, 500, 1000, 2000, 5000]),
        (300, [10, 100, 300]),
        (100, [10, 100]),
        (4, [4]),
        (0, []),
    ],
)
def test_steps_up_to(cap, steps):
    assert m.steps_up_to(m.TAG_STEPS, cap) == steps


def test_options_cannot_raise_the_caps():
    limits = {"tags": 99_999, "days": 999, "parallel": 64, "rows": 9_999_999}
    args = [f"--max-{name}={value}" for name, value in limits.items()]
    options, dry_run = m.parse_args(["--dry-run", "--stop-after=9999", *args])
    assert dry_run
    assert (options.max_tags, options.max_days) == (5000, 90)
    assert (options.max_parallel, options.max_rows) == (4, 500_000)
    assert options.stop_after == m.HTTP_TIMEOUT


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "x"])
def test_budget_must_be_positive(value):
    with pytest.raises(SystemExit):
        m.parse_args(["--budget", value])


@pytest.mark.parametrize("over", [{"tags": 5001}, {"days": 91}, {"rows": 500_001}])
def test_request_over_a_cap_cannot_be_made(over):
    with pytest.raises(ValueError, match="cap"):
        m.Request(**over)


def test_only_select_is_sent():
    requests = m.Requests("ds", 10)
    with pytest.raises(ValueError, match="SELECT"):
        requests.select("DELETE FROM history", 1)
    assert requests.select("SELECT name FROM IP_TEXTDEF", 1).rows == 1


def test_batch_refuses_too_many_parallel_requests():
    ctx = context(one_row, max_parallel=2)
    request = ctx.requests.read("SNAPSHOT", ["a.pv"], NOW, NOW)
    with pytest.raises(ValueError, match="parallel"):
        ctx.runner.batch([request] * 3)
    assert ctx.runner.sent == 0


def test_plans():
    options = m.Options(max_tags=100)
    assert [step for step in m.plan_tags(5000, options) if step[1] == "RAW"] == [
        (10, "RAW"),
        (100, "RAW"),
    ]
    assert m.plan_parallel(4, options) == [(1, 1), (1, 2), (1, 4), (2, 1), (2, 2), (2, 4)]
    assert m.plan_parallel(1, options) == [(1, 1), (2, 1)]


def test_sample_holds_every_map_type():
    entries = [(f"A{i}", "analog") for i in range(4000)] + [("T1", "text"), ("D1", "discrete")]
    names = m.sample_names(entries, 200)
    assert len(names) == len(set(names)) == 200
    assert {"T1", "D1"} <= set(names)
    assert m.sample_names(entries[:3], 200) == ["A0", "A1", "A2"]
    assert m.sample_names([], 200) == []


# --- Boundary rows


def test_split_range_shares_boundaries():
    pieces = m.split_range(NOW - timedelta(days=30), NOW, 7)
    assert len(pieces) == 5
    assert pieces[0][0] == NOW - timedelta(days=30)
    assert pieces[-1][1] == NOW
    assert all(a[1] == b[0] for a, b in itertools.pairwise(pieces))


def test_drop_boundary_rows():
    rows = [
        {"name": "A", "ts": ts, "value": 1}
        for ts in (
            "2026-01-31T11:59:59.000000Z",
            "2026-01-31T12:00:00.000000Z",
            "2026-01-31T12:00:00.100000Z",
            None,
        )
    ]
    assert m.drop_boundary_rows(rows, [NOW]) == [rows[0], rows[2], rows[3]]
    assert m.drop_boundary_rows(rows, []) == rows
    assert m.drop_boundary_rows([], [NOW]) == []


def test_same_rows_reports_differences():
    one = m.row_counts([{"name": "a", "ts": 1, "value": 1}, {"name": "b", "ts": 1, "value": 2}])
    assert m.same_rows(one, m.row_counts([{"name": "B", "ts": 1, "value": 2}])) == (
        "NO: 1 only in one, 0 only in pieces"
    )
    assert m.same_rows(one, Counter(one)) == "yes"


# --- Masking


def test_masker_replaces_names_and_secrets():
    masker = m.Masker(["fakeds", "srv.example.com"])
    masker.add(["foo.pv", "FOO.PV1", "O'NEIL.PV", "A"])
    text = masker.text("no Foo.PV1 or FOO.PV, 'O''NEIL.PV' on FAKEDS (srv.example.com) A")
    assert text == "no T2 or T1, 'T3' on *** (***) T4"


def test_masker_hides_quoted_text_it_does_not_know():
    masker = m.Masker()
    masker.add(["SECRET1.PV"])
    assert masker.text("near 'SECR' and 'SECRET1.PV', can't go on at 'SECRET") == (
        "near '...' and 'T1', can't go on at '...'"
    )


def test_masker_keeps_numbers_when_names_are_added():
    masker = m.Masker()
    assert masker.tag("x.pv") == "T1"
    masker.add(["y.pv", "X.PV"])
    assert (masker.tag("X.pv"), masker.tag("y.pv")) == ("T1", "T2")


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("Failed to connect to server ( PLANTHOST01 )", "Failed to connect to server (...)"),
        ("Invalid name FIC101.P in query", "Invalid name ... in query"),
        ("Unknown host PLANTHOST", "Unknown host ..."),
        ("SQL API error: Column k of IP_TEXTDEF, line 12.", None),
        ("Too many SELECT statements at T3.", "Too many SELECT statements at ..."),
        ("Unknown host Planthost, port 4711", "Unknown host ..., port ..."),
        (r"near 'O\'NEIL level' and 'O''NEIL level'", "near '...' and '...'"),
    ],
)
def test_error_hides_unknown_names(text, shown):
    assert m.Masker().error(text) == (shown or text)


def test_masker_tells_its_labels_from_a_tag_with_such_a_name():
    masker = m.Masker()
    masker.add(["foo.pv"])
    assert masker.error("no foo.pv, no T2") == "no T1, no ..."


def test_failures_print_no_server_text():
    ctx = context(lambda sql: httpx.Response(200, text="<html>login to srv</html>"))
    result = ctx.runner.one(ctx.requests.read("RAW", ["a.pv"], NOW, NOW))
    assert result.error == "unexpected response"


# --- Reading results


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        (1.5, "number"),
        (0, "number"),
        ("   52.8 ", "numeric text"),
        ("7", "digits"),
        ("OPEN", "text"),
        ("NAN", "text"),
        ("????????", None),
        ("", None),
        (None, None),
        (float("nan"), None),
    ],
)
def test_value_kind(value, kind):
    assert m.value_kind(value) == kind


def test_looks_like():
    assert m.looks_like(None) == "not read"
    assert m.looks_like(Counter()) == "none"
    assert m.looks_like(Counter({"digits": 1, "number": 2})) == "numeric"
    assert m.looks_like(Counter({"text": 2})) == "text"
    assert m.looks_like(Counter({"text": 2, "digits": 1})) == "mixed"


def test_records_of_both_formats():
    original = {
        "data": [
            {
                "cols": [{"i": 0, "n": "name"}, {"i": 1, "n": "d"}],
                "rows": [{"fld": [{"i": 0, "v": "A"}, {"i": 1, "v": "x"}]}],
            }
        ]
    }
    assert m.records_of(original) == [{"name": "A", "d": "x"}]
    assert m.records_of([{"name": "A"}]) == [{"name": "A"}]
    assert m.records_of(None) == m.records_of({"data": []}) == []
    with pytest.raises(AspenError):
        m.records_of({"unexpected": 1})


# --- Stop rules


def run(ctx, capsys) -> tuple[int, str]:
    return m.run_sections(ctx), capsys.readouterr().out


def test_sql_error_stops_only_that_read_type(capsys):
    sent = Counter()

    def handler(sql):
        read = "AVG" if "aggregates" in sql else "RAW" if "history" in sql else "other"
        sent[read] += 1
        return SQL_ERROR if read == "AVG" else one_row(sql)

    ctx = context(handler, sections=("tags",), max_tags=500)
    _, out = run(ctx, capsys)
    assert sent["AVG"] == 1
    assert sent["other"] == 6  # SNAPSHOT and descriptions at 3 sizes
    assert "stopped growing: AVG at 10 tags: SQL API error: Query too long" in out
    assert "skipped: AVG 100, AVG 500 (not measured)" in out
    assert not ctx.runner.had_error


def test_http_error_stops_the_section_and_parallel(capsys):
    def handler(sql):
        return httpx.Response(500) if "aggregates" in sql else one_row(sql)

    ctx = context(handler, sections=("tags", "parallel"), max_tags=500)
    _, out = run(ctx, capsys)
    assert ctx.runner.sent == 5  # Browse and the four reads of 10 tags
    assert "parallel: skipped (an earlier section stopped on an error)" in out


@pytest.mark.parametrize("failure", [httpx.ReadTimeout, httpx.ConnectError, 401, 504])
def test_connection_failure_stops_the_run(failure, capsys):
    def handler(sql):
        if isinstance(failure, int):
            return httpx.Response(failure)
        raise failure("http://secret-host failed")

    ctx = context(handler, sections=("ranges", "types", "parallel"))
    _, out = run(ctx, capsys)
    assert ctx.runner.sent == 1
    assert out.count("skipped: the run stopped") == 2
    assert "secret-host" not in out


def slow_history(sql):
    time.sleep(0.03)
    return one_row(sql)


def test_slow_range_stops_growing_and_skips_parallel(capsys):
    ctx = context(slow_history, sections=("ranges", "parallel"), stop_after=0.01)
    _, out = run(ctx, capsys)
    assert ctx.runner.sent == 1
    assert "skipped: 7 days, 30 days, 90 days (not measured)" in out
    assert "parallel: stopped (1 day of RAW is slow already alone" in out


def test_parallel_alone_checks_one_read_first(capsys):
    ctx = context(slow_history, sections=("parallel",), stop_after=0.01)
    _, out = run(ctx, capsys)
    assert ctx.runner.sent == 1
    assert "slow already alone" in out


def test_parallel_never_more_than_four_at_once(capsys):
    lock, active, peak = threading.Lock(), 0, 0

    def handler(sql):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.02)
        with lock:
            active -= 1
        return one_row(sql)

    ctx = context(handler, tags=[f"t{i}" for i in range(9)], sections=("parallel",))
    _, out = run(ctx, capsys)
    assert peak == 4
    assert ctx.runner.sent == 1 + 2 * 3 * 4  # the check, then 4 tags at every level
    assert "parallel: done" in out


def test_budget_is_checked_before_every_request(capsys):
    ctx = context(slow_history, sections=("tags", "ranges"), budget=0.1)
    _, out = run(ctx, capsys)
    assert ctx.runner.sent < 12
    assert "time budget used up" in out
    assert "--section tags" in out


def test_suggested_command_keeps_the_limits(capsys):
    ctx = context(slow_history, sections=("tags", "ranges"), budget=0.1, stop_after=5, max_tags=500)
    _, out = run(ctx, capsys)
    assert "--section tags --budget 0.1 --stop-after 5 --max-tags 500\n" in out
    assert m.rerun_arguments("tags", m.Options(max_rows=250_000, pattern="FIC*")) == (
        "--section tags --pattern (as before) --max-rows 250000"
    )


def test_browse_error_does_not_skip_parallel(capsys):
    ctx = context(one_row, sections=("tags", "parallel"))
    error = {"data": {"result": {"er": 5, "es": "No rights"}}}
    sql = ctx.runner.http._transport.handler
    ctx.runner.http = httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json=error) if r.method == "GET" else sql(r)
        ),
        event_hooks=ctx.runner.http.event_hooks,
    )
    _, out = run(ctx, capsys)
    assert "tags: stopped (Browse error: No rights)" in out
    assert "parallel: done" in out


def test_types_respect_lowered_caps(capsys):
    row_limits, names = [], []

    def handler(sql):
        row_limits.append(int(sql.split(' m="')[1].split('"')[0]))
        names.append(sql.count(".pv'") + sql.count(".PV'"))
        return SQL_ERROR if "CAST" in sql else []

    ctx = context(handler, sections=("types",), max_tags=10, max_rows=12)
    run(ctx, capsys)
    assert max(names) == 10
    assert max(row_limits) <= 12
    assert m.Options(max_rows=10).max_tags == 10


def test_row_cap_stops_growing(capsys):
    ctx = context(lambda sql: one_row(sql) * 5, sections=("ranges",), max_rows=5)
    _, out = run(ctx, capsys)
    assert ctx.runner.sent == 1
    assert "row cap reached" in out


def test_no_request_is_repeated(capsys):
    ctx = context(lambda sql: httpx.Response(503), sections=("ranges",))
    run(ctx, capsys)
    assert ctx.runner.sent == 1


def test_interrupt_keeps_the_results(capsys, monkeypatch):
    ctx = context(one_row, sections=("ranges", "types"))
    batch = ctx.runner.batch

    def interrupted(*args, **kwargs):
        if ctx.runner.sent == 2:
            raise KeyboardInterrupt
        return batch(*args, **kwargs)

    monkeypatch.setattr(ctx.runner, "batch", interrupted)
    code, out = run(ctx, capsys)
    assert code == 130
    assert "skipped: 30 days, 90 days, 7-day pieces (interrupted)" in out
    assert "ranges: interrupted" in out
    assert "types: not started" in out


def test_dry_run_sends_nothing(capsys, monkeypatch):
    monkeypatch.setattr(sys, "argv", [SCRIPT.name, "--dry-run", "--pattern", "PUMP_12*"])
    monkeypatch.setattr(m, "load_env", lambda: None)
    monkeypatch.setattr(httpx, "Client", None)
    monkeypatch.setenv("ASPEN_TEST_TAGS", "a.pv, b.pv")
    assert m.main() == 0
    out = capsys.readouterr().out
    assert "nothing is sent" in out
    assert "Test tags (ASPEN_TEST_TAGS): 2" in out
    assert "a.pv" not in out
    assert "PUMP" not in out


# --- Types


def test_describe_keys():
    rows = [{"v": "7", "k": 7}, {"v": " 3", "k": 1}, {"v": "OPEN", "k": 1}, {"v": None, "k": 2}]
    assert m.describe_keys(rows) == (
        "v: 2 digits, 1 text, 1 none; k: 4 number; numbers in v equal to k: 1, different: 1"
    )


def test_values_after_a_row_cap_are_read_again():
    """Tags come one after another, so a cut result leaves out the last tags."""
    reads = []

    def handler(sql):
        names = [name for name in ("A.PV", "B.PV", "C.PV") if name in sql]
        reads.append(names)
        rows = [{"name": name, "ts": "x", "value": "1"} for name in names for _ in range(2)]
        return json.loads(json.dumps(rows[:3]))

    ctx = context(handler, tags=("A.PV", "B.PV", "C.PV"), max_rows=3)
    found = m.TypeFindings(names=["A.PV", "B.PV", "C.PV"])
    m.find_values(ctx, found)
    assert reads[:2] == [["A.PV", "B.PV", "C.PV"], ["C.PV"]]
    assert set(found.values["RAW"]) == {"A.PV", "B.PV", "C.PV"}


@pytest.mark.parametrize(
    ("value", "filled"),
    [(0, True), (0.0, True), ("0", True), (False, True), (None, False), ("", False), ("  ", False)],
)
def test_only_none_and_blank_text_are_empty(value, filled):
    assert m.has_value(value) is filled


def test_probe_counts_zero_as_filled(capsys):
    rows = [{"name": "A.PV", "K": key} for key in (0, 1, None, " ")]
    ctx = context(lambda sql: rows)
    m.probe(ctx, "keys", ctx.requests.select("SELECT name, k FROM t", 9), "k")
    assert capsys.readouterr().out.split()[-3:] == ["4", "2", "ok"]


@pytest.mark.parametrize(
    ("value", "shape"),
    [
        ("Bad 12", "aaa 99"),
        ("  No  Data\n", "aa aaaa"),
        ("12.5 \u00b0C", "99.9 \u00b0a"),
        ("\u00c4\u05d0-\u0663", "aa-9"),
        ("x" * 50, "a" * 20),
    ],
)
def test_value_shape(value, shape):
    assert m.value_shape(value) == shape


def test_shapes_of_analog_tags_with_text(capsys):
    """Text of analog tags is shown as shapes; other tags and the values are not."""
    values = {
        "A.PV": ["Fault 7", "Fault 8", "Off", "B-1", "secret!", "1.5"],
        "B.PV": ["1.5", "2"],
        "C.PV": ["Hidden"],
    }

    def handler(sql):
        if "CAST" in sql or "definition" in sql:
            return SQL_ERROR
        if "FROM IP_" in sql:
            names = {"IP_ANALOGDEF": ["A.PV", "B.PV"], "IP_TEXTDEF": ["C.PV"]}
            return [{"name": n} for table, found in names.items() if table in sql for n in found]
        return [{"name": n, "ts": "x", "value": v} for n, found in values.items() for v in found]

    ctx = context(handler, tags=tuple(values), sections=("types",), max_tags=3)
    _, out = run(ctx, capsys)
    line = next(line for line in out.splitlines() if "values are text" in line)
    assert line.startswith("    T1: 5 of 6 values are text: 2 x 'aaaaa 9', 1 x ")
    assert line.endswith("and 1 more shapes")
    assert out.count("values are text") == 1
    assert not any(word in out for word in ("Fault", "secret", "Hidden"))


def test_at_most_ten_tags_with_shapes(capsys):
    names = [f"X{i}.PV" for i in range(12)]
    ctx = context(one_row, tags=names)
    found = m.TypeFindings(
        names=names,
        sources={"definition table": dict.fromkeys(names, "IP_ANALOGDEF")},
        values={"RAW": {name: Counter(text=1) for name in names}},
        shapes={name: Counter(aaa=1) for name in names},
    )
    m.print_agreement(ctx, found)
    out = capsys.readouterr().out
    assert out.count("values are text") == 10
    assert "... and 2 more tags" in out


@pytest.mark.parametrize("section", ["tags", "types"])
def test_slow_browse_does_not_end_the_section(section, capsys):
    ctx = context(one_row, sections=(section,), max_tags=10, stop_after=0.25)
    send = ctx.runner.http._transport.handler

    def slow_browse(request):
        if request.method == "GET":
            time.sleep(0.3)
        return send(request)

    ctx.runner.http = httpx.Client(
        transport=httpx.MockTransport(slow_browse), event_hooks=ctx.runner.http.event_hooks
    )
    _, out = run(ctx, capsys)
    assert "Browse: 10 tags, 0.3" in out
    assert f"{section}: done" in out
    assert ctx.runner.sent > 4


@pytest.mark.parametrize("section", ["tags", "types"])
def test_failed_browse_still_ends_the_section(section, capsys):
    ctx = context(one_row, sections=(section,))
    ctx.runner.http = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(500)),
        event_hooks=ctx.runner.http.event_hooks,
    )
    _, out = run(ctx, capsys)
    assert ctx.runner.sent == 1
    assert f"{section}: stopped (HTTP 500)" in out


# --- Search for failing tags


def failing_reads(failing=(), max_size=10_000, avg_max=10_000):
    """Answer reads as a server that fails for some tags, or above a number of tags."""
    sent = []

    def handler(sql):
        names = [n.strip("'") for n in re.findall(r"'TAG\d+\.PV'", sql)]
        is_raw, is_avg = "history" in sql, "aggregates" in sql
        sent.append(("RAW" if is_raw else "AVG" if is_avg else "", names))
        limit = max_size if is_raw else avg_max if is_avg else 10_000
        if (is_raw or is_avg) and (len(names) > limit or set(names) & set(failing)):
            return SQL_ERROR
        return one_row(sql)

    return handler, sent


def tag(number):
    return f"TAG{number:04d}.PV"


def searched(sent, size):
    """Return the names of the reads after RAW and AVG failed at size."""
    first = next(i for i, (read, names) in enumerate(sent) if read == "RAW" and len(names) == size)
    return [(read, names) for read, names in sent[first + 1 :] if read]


@pytest.mark.parametrize("bad", [[500], [999], [731], [510, 999], [500, 501], [998, 999]])
def test_failing_tags_are_found(bad, capsys):
    failing = [tag(number) for number in bad]
    handler, _ = failing_reads(failing)
    ctx = context(handler, sections=("tags",), max_tags=1000)
    _, out = run(ctx, capsys)
    for name in failing:
        assert f"fails alone: {ctx.masker.tag(name)}: SQL API error: Query too long" in out
    assert out.count("fails alone") == len(bad)
    assert "single tags are the cause, not the number of tags" in out
    assert f"RAW, {1000 - len(bad)} tags without the {len(bad)} failing" in out
    assert f"AVG, the same {1000 - len(bad)} tags" in out
    assert not any(name in out for name in failing)


def test_two_failing_tags_always_fit_in_the_requests():
    """Every pair is found with the requests of a search, wherever the two tags are."""
    names = [tag(number) for number in range(500)]
    for first, second in itertools.combinations([*range(0, 500, 23), 249, 250, 499], 2):
        failing = {names[first], names[second]}

        def read(group, failing=failing):
            return m.Result(m.Request(), failure="server" if failing & set(group) else "")

        finder = m.FailingTags(context(one_row), read)
        finder.search(names)
        assert set(finder.failing) == failing
        assert finder.requests <= m.SEARCH_REQUESTS - m.SEARCH_CHECKS


def test_search_requests_stay_small_and_few(capsys):
    handler, sent = failing_reads([tag(731)])
    ctx = context(handler, sections=("tags",), max_tags=1000)
    run(ctx, capsys)
    # AVG at 1000 follows RAW at 1000; the comparison after the search starts with 500 tags
    # from the first one on
    reads = searched(sent, 1000)[1:]
    end = next(i for i, (_, names) in enumerate(reads) if len(names) == 999)
    assert end <= m.SEARCH_REQUESTS - m.SEARCH_CHECKS
    assert all(read == "RAW" and len(names) <= 500 for read, names in reads[:end])
    assert [read for read, names in reads if len(names) == 999] == ["RAW", "AVG"]


def test_number_of_tags_is_the_cause(capsys):
    handler, _ = failing_reads(max_size=500, avg_max=500)
    _, out = run(context(handler, sections=("tags",), max_tags=1000), capsys)
    assert "RAW, 1000 tags again, none failed alone" in out
    assert "result: the number of tags or their combination is a cause" in out
    assert "fails alone" not in out


def test_group_fails_without_a_failing_tag(capsys):
    """Tags that only fail together are reported as such."""

    def handler(sql):
        together = tag(600) in sql and tag(601) in sql
        return SQL_ERROR if "history" in sql and together else one_row(sql)

    _, out = run(context(handler, sections=("tags",), max_tags=1000), capsys)
    assert "tags fails, but no single tag found in it does" in out
    assert "result: the number of tags or their combination is a cause" in out


def test_too_many_failing_tags(capsys):
    handler, _ = failing_reads([tag(number) for number in range(10, 40)])
    _, out = run(context(handler, sections=("tags",), max_tags=40), capsys)
    assert "search incomplete: more than 3 tags fail alone" in out
    assert "result:" not in out


def test_spread_failing_tags_can_need_too_many_requests(capsys):
    handler, _ = failing_reads([tag(510), tag(777), tag(999)])
    ctx = context(handler, sections=("tags",), max_tags=1000)
    _, out = run(ctx, capsys)
    assert f"fails alone: {ctx.masker.tag(tag(510))}:" in out
    assert "search incomplete: 23 requests were not enough" in out


def test_search_runs_out_of_requests(capsys, monkeypatch):
    monkeypatch.setattr(m, "SEARCH_REQUESTS", 6)
    handler, _ = failing_reads([tag(999)])
    _, out = run(context(handler, sections=("tags",), max_tags=1000), capsys)
    assert "4 requests, " in out
    assert "search incomplete: 4 requests were not enough" in out


def test_no_search_after_a_slow_request(capsys):
    def handler(sql):
        time.sleep(0.3 if "history" in sql else 0)
        return one_row(sql)

    ctx = context(handler, sections=("tags",), max_tags=100, stop_after=0.2)
    _, out = run(ctx, capsys)
    assert "stopped growing: RAW at 10 tags" in out
    assert "is it the number of tags" not in out


def test_avg_is_not_read_beyond_its_own_failing_size(capsys):
    handler, sent = failing_reads([tag(731)], avg_max=50)
    _, out = run(context(handler, sections=("tags",), max_tags=1000), capsys)
    assert "single tags are the cause" in out
    assert max(len(names) for read, names in sent if read == "AVG") == 100


def test_http_error_ends_the_search_and_the_section(capsys):
    calls = 0

    def handler(sql):
        nonlocal calls
        if "history" not in sql:
            return one_row(sql)
        calls += 1
        return one_row(sql) if calls < 3 else SQL_ERROR if calls == 3 else httpx.Response(500)

    ctx = context(handler, sections=("tags",), max_tags=500)
    _, out = run(ctx, capsys)
    assert calls == 4
    assert "search incomplete: HTTP 500" in out
    assert "tags: stopped (HTTP 500)" in out


# --- Runs of > and <


@pytest.mark.parametrize(
    ("value", "mark"),
    [(" >>>> ", ">"), ("<<", "<"), (">", ">"), ("><", ""), (">5", ""), ("", ""), (None, "")],
)
def test_overflow_mark(value, mark):
    assert m.overflow_mark(value) == mark


@pytest.mark.parametrize(
    ("number", "place"), [(11, 0), (-1, 1), (0, 2), (5, 2), (10, 2), (None, 3)]
)
def test_limit_place(number, place):
    assert m.limit_place(number, 0, 10) == m.PLACES[place]
    assert m.limit_place(number, None, 10) == m.PLACES[3]


def wide_handler(reply):
    """Answer the types section for two analog tags with runs and one normal tag."""
    values = {"A.PV": [">>>>"] * 3, "B.PV": ["<<<<", ">>>>"], "C.PV": ["1.5", ">>>>"]}

    def handler(sql):
        if " hi, " in sql or " n FROM" in sql:
            return reply(sql)
        if "CAST" in sql or "definition" in sql:
            return SQL_ERROR
        if "FROM IP_" in sql:
            return [{"name": name} for name in values] if "ANALOG" in sql else []
        return [{"name": n, "ts": "x", "value": v} for n, found in values.items() for v in found]

    return handler


def test_wide_numbers_are_placed_by_the_graph_limits(capsys):
    queries = []

    def reply(sql):
        queries.append(sql)
        if " hi, " in sql:
            if "all_records" in sql:
                return SQL_ERROR
            return [{"name": "A.PV", "hi": 100, "lo": 0}, {"name": "B.PV", "hi": "100", "lo": " 0"}]
        if "AS REAL" in sql:
            return SQL_ERROR
        return [
            {"name": "A.PV", "v": ">>>>", "n": 98765.25},
            {"name": "A.PV", "v": ">>>>", "n": 42.75},
            {"name": "B.PV", "v": "<<<<", "n": -98765.25},
            {"name": "B.PV", "v": ">>>>", "n": ">>>>"},
        ]

    ctx = context(wide_handler(reply), tags=("A.PV", "B.PV", "C.PV"), sections=("types",))
    ctx.entries = []
    _, out = run(ctx, capsys)
    assert "the value (v) of 2 analog tags" in out
    assert "v: 3 runs of >, 1 runs of <; n: 3 number, 1 runs of >" in out
    places = "0 above the high limit, 1 below the low limit, 0 within the limits"
    assert f"history, runs of <: {places}, 0 limits not known" in out
    places = "1 above the high limit, 0 below the low limit, 1 within the limits"
    assert f"history, runs of >: {places}, 0 limits not known" in out
    assert "current, runs of >" in out
    assert not any(number in out for number in ("98765", "42.75", "100,"))
    assert all("C.PV" not in sql for sql in queries)
    assert any("ip_graph_maximum + 0 hi" in sql for sql in queries)


def test_wide_numbers_that_cannot_be_read(capsys):
    ctx = context(
        wide_handler(lambda sql: SQL_ERROR), tags=("A.PV", "B.PV", "C.PV"), sections=("types",)
    )
    ctx.entries = []
    _, out = run(ctx, capsys)
    assert "no number could be read" in out
    assert "graph limits," not in out
    assert "types: done" in out


# --- Responses that are not from IP.21


BODIES = ["<html>login</html>", '{"message": "maintenance"}', '["maintenance"]', "3"]


@pytest.mark.parametrize("body", BODIES)
def test_foreign_response_ends_the_section(body, capsys):
    ctx = context(
        lambda sql: httpx.Response(200, text=body),
        sections=("tags", "types", "parallel"),
        max_tags=500,
    )
    _, out = run(ctx, capsys)
    # Browse and one read in tags; Browse for the 4 test tags and one look-up in types
    assert ctx.runner.sent == 2 + 5
    assert "fails alone" not in out
    assert "tags: stopped" in out
    assert "types: stopped (unexpected response)" in out
    assert "parallel: skipped (an earlier section stopped on an error)" in out


@pytest.mark.parametrize("body", BODIES)
def test_foreign_browse_response_ends_the_section(body, capsys):
    ctx = context(one_row, sections=("types",))
    ctx.runner.http = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text=body)),
        event_hooks=ctx.runner.http.event_hooks,
    )
    _, out = run(ctx, capsys)
    assert ctx.runner.sent == 1
    assert "types: stopped (unexpected response)" in out


def test_foreign_response_ends_the_search(capsys):
    calls = 0

    def handler(sql):
        nonlocal calls
        if "history" not in sql:
            return one_row(sql)
        calls += 1
        answers = {3: SQL_ERROR, 4: httpx.Response(200, text="<html>login</html>")}
        return answers.get(calls, one_row(sql))

    _, out = run(context(handler, sections=("tags",), max_tags=500), capsys)
    assert calls == 4
    assert "search incomplete: unexpected response" in out
    assert "fails alone" not in out


# --- Definition tables


def definitions(tables, fails):
    """Answer look-ups from tables; fails(table, sql) tells which ones report an error."""

    def handler(sql):
        table = next((name for name in m.DEFINITIONS if f"FROM {name}" in sql), "")
        if not table or fails(table, sql):
            return SQL_ERROR
        names = tables[table]
        return [{"name": n} for n in names if "WHERE" not in sql or f"'{n}'" in sql]

    return handler


def find_sources(handler, names):
    ctx = context(handler, tags=names)
    found = m.TypeFindings(names=list(names))
    m.find_sources(ctx, found, [(name, "map") for name in names])
    return found.sources.get("definition table")


TABLES = {"IP_ANALOGDEF": ["A"], "IP_DISCRETEDEF": ["D"], "IP_TEXTDEF": ["X1", "X2"]}


def test_added_tags_keep_their_table_when_the_second_look_up_fails(capsys):
    labels = find_sources(
        definitions(TABLES, lambda table, sql: table == "IP_TEXTDEF" and "'X1'" in sql),
        ["A", "D"],
    )
    assert labels == {
        "A": "IP_ANALOGDEF",
        "D": "IP_DISCRETEDEF",
        "X1": "IP_TEXTDEF",
        "X2": "IP_TEXTDEF",
    }
    assert "in no definition table: 0 tags, in several: 0\n" in capsys.readouterr().out


def test_tags_are_unknown_where_a_look_up_failed(capsys):
    labels = find_sources(
        definitions(TABLES, lambda table, sql: table == "IP_TEXTDEF"), ["A", "D", "OTHER"]
    )
    assert labels == {"A": "IP_ANALOGDEF", "D": "IP_DISCRETEDEF", "OTHER": "(unknown)"}
    out = capsys.readouterr().out
    assert "in no definition table: 0 tags, in several: 0, unknown: 1 (a look-up failed)" in out


def test_tags_in_no_table_and_in_several(capsys):
    tables = {**TABLES, "IP_TEXTDEF": ["A", "X1"]}
    labels = find_sources(definitions(tables, lambda table, sql: False), ["A", "D", "OTHER"])
    assert labels == {"A": "IP_ANALOGDEF+IP_TEXTDEF", "D": "IP_DISCRETEDEF", "OTHER": "(none)"}
    assert "in no definition table: 1 tags, in several: 1\n" in capsys.readouterr().out


# --- Characters outside ASCII


@pytest.mark.parametrize("text", ["Ma\u00dfe", "MA\u00dfE", "ma\u00dfe", "MASSE", "masse"])
def test_masker_matches_names_that_grow_in_uppercase(text):
    masker = m.Masker()
    masker.add(["Ma\u00dfe"])
    assert masker.text(f"bad {text} here") == "bad T1 here"
    assert masker.error(f"bad {text} here") == "bad T1 here"
    assert m.Masker(["Ma\u00dfe"]).error(f"no {text} here") == "no *** here"


def test_masker_matches_a_second_spelling_and_quotes():
    masker = m.Masker()
    masker.add(["MASSE", "Ma\u00dfe", "O'Ma\u00df"])
    assert masker.text("Ma\u00dfe and 'O''Ma\u00df'") == "T1 and 'T2'"


def test_output_replaces_characters_it_cannot_encode(monkeypatch):
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    monkeypatch.setattr(sys, "argv", [SCRIPT.name, "--dry-run"])
    monkeypatch.setattr(m, "load_env", lambda: None)
    assert m.main() == 0
    m.say("a \u2265 b")
    assert raw.getvalue().rstrip().endswith(b"a ? b")
