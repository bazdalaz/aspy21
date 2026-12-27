"""Performance benchmarks for output formats and data transformations.

Benchmarks different output formats and data processing operations.

Run with: pytest tests/benchmark_formats.py --benchmark-only
"""

import random
from datetime import datetime, timedelta

import httpx
import pytest

from aspy21 import AspenClient, IncludeFields, OutputFormat, ReaderType

# The mocked replies are data only: without this, every read would ask for definitions as well
pytestmark = pytest.mark.usefixtures("definitions_known")


@pytest.fixture
def mock_api_large_dataset(respx_mock):
    """Mock API returning a larger dataset for format comparison."""
    # Generate 1000 data points
    data = []
    for i in range(1000):
        data.append(
            {
                "ts": f"2025-01-01T{i // 60:02d}:{i % 60:02d}:00.000Z",
                "name": "TAG1",
                "value": 25.0 + (i * 0.01),
            }
        )

    respx_mock.post("https://aspen.local/ProcessData/SQL").mock(
        return_value=httpx.Response(200, json=data)
    )
    return respx_mock


@pytest.fixture
def mock_api_multi_tag(respx_mock):
    """Mock API returning multiple tags."""
    data = []
    for tag_num in range(1, 11):  # 10 tags
        for i in range(100):  # 100 points each
            data.append(
                {
                    "ts": f"2025-01-01T08:{i % 60:02d}:00.000Z",
                    "name": f"TAG{tag_num}",
                    "value": 20.0 + tag_num + (i * 0.1),
                }
            )

    respx_mock.post("https://aspen.local/ProcessData/SQL").mock(
        return_value=httpx.Response(200, json=data)
    )
    return respx_mock


class TestOutputFormatPerformance:
    """Benchmark different output format performance."""

    def test_benchmark_json_output(self, benchmark, mock_api_large_dataset):
        """Benchmark: JSON output format (baseline)."""
        client = AspenClient(
            base_url="https://aspen.local/ProcessData",
            datasource="IP21",
            cache=False,
        )

        result = benchmark(
            client.read,
            tags=["TAG1"],
            start="2025-01-01 08:00:00",
            end="2025-01-01 09:00:00",
            read_type=ReaderType.RAW,
            output=OutputFormat.JSON,
        )

        assert isinstance(result, list)
        assert len(result) == 1000
        client.close()

    def test_benchmark_dataframe_output(self, benchmark, mock_api_large_dataset):
        """Benchmark: DataFrame output format (conversion overhead)."""
        client = AspenClient(
            base_url="https://aspen.local/ProcessData",
            datasource="IP21",
            cache=False,
        )

        result = benchmark(
            client.read,
            tags=["TAG1"],
            start="2025-01-01 08:00:00",
            end="2025-01-01 09:00:00",
            read_type=ReaderType.RAW,
            output=OutputFormat.DATAFRAME,
        )

        assert len(result) == 1000
        client.close()

    def test_benchmark_dataframe_with_status(self, benchmark, mock_api_large_dataset):
        """Benchmark: DataFrame with status column."""
        # Update mock to include status
        mock_api_large_dataset.post("https://aspen.local/ProcessData/SQL").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "ts": f"2025-01-01T08:{i % 60:02d}:00.000Z",
                        "name": "TAG1",
                        "value": 25.0 + (i * 0.01),
                        "status": 8,
                    }
                    for i in range(1000)
                ],
            )
        )

        client = AspenClient(
            base_url="https://aspen.local/ProcessData",
            datasource="IP21",
            cache=False,
        )

        result = benchmark(
            client.read,
            tags=["TAG1"],
            start="2025-01-01 08:00:00",
            end="2025-01-01 09:00:00",
            read_type=ReaderType.RAW,
            include=IncludeFields.STATUS,
            output=OutputFormat.DATAFRAME,
        )

        assert "TAG1_status" in result.columns
        client.close()

    def test_benchmark_multi_tag_dataframe(self, benchmark, mock_api_multi_tag):
        """Benchmark: Multiple tags with DataFrame output."""
        client = AspenClient(
            base_url="https://aspen.local/ProcessData",
            datasource="IP21",
            cache=False,
        )

        result = benchmark(
            client.read,
            tags=[f"TAG{i}" for i in range(1, 11)],
            start="2025-01-01 08:00:00",
            end="2025-01-01 09:00:00",
            read_type=ReaderType.RAW,
            output=OutputFormat.DATAFRAME,
        )

        assert len(result.columns) == 10
        client.close()


class TestReaderTypePerformance:
    """Benchmark different reader types."""

    def test_benchmark_raw_reader(self, benchmark, mock_api_large_dataset):
        """Benchmark: RAW reader type."""
        client = AspenClient(
            base_url="https://aspen.local/ProcessData",
            datasource="IP21",
            cache=False,
        )

        result = benchmark(
            client.read,
            tags=["TAG1"],
            start="2025-01-01 08:00:00",
            end="2025-01-01 09:00:00",
            read_type=ReaderType.RAW,
            output=OutputFormat.JSON,
        )

        assert len(result) > 0
        client.close()

    def test_benchmark_snapshot_reader(self, benchmark, respx_mock):
        """Benchmark: SNAPSHOT reader type."""
        respx_mock.post("https://aspen.local/ProcessData/SQL").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "name": "TAG1",
                        "name->ip_description": "Test Tag",
                        "name->ip_input_value": 25.5,
                    }
                ],
            )
        )

        client = AspenClient(
            base_url="https://aspen.local/ProcessData",
            datasource="IP21",
            cache=False,
        )

        result = benchmark(client.read, tags=["TAG1"], read_type=ReaderType.SNAPSHOT)

        assert len(result) > 0
        client.close()

    def test_benchmark_aggregates_reader(self, benchmark, respx_mock):
        """Benchmark: Aggregates (AVG) reader type."""
        # Mock aggregates response
        respx_mock.post("https://aspen.local/ProcessData/SQL").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {"ts": "2025-01-01T08:00:00Z", "name": "TAG1", "avg": 25.5},
                ],
            )
        )

        client = AspenClient(
            base_url="https://aspen.local/ProcessData",
            datasource="IP21",
            cache=False,
        )

        result = benchmark(
            client.read,
            tags=["TAG1"],
            start="2025-01-01 08:00:00",
            end="2025-01-01 09:00:00",
            interval=600,
            read_type=ReaderType.AVG,
        )

        assert len(result) > 0
        client.close()


class TestDataVolumeScaling:
    """Benchmark performance with varying data volumes."""

    @pytest.mark.parametrize("num_points", [100, 500, 1000, 5000])
    def test_benchmark_varying_data_sizes(self, benchmark, respx_mock, num_points):
        """Benchmark: Performance with different data volumes."""
        data = [
            {
                "ts": f"2025-01-01T{i // 3600:02d}:{(i % 3600) // 60:02d}:00.000Z",
                "name": "TAG1",
                "value": 25.0 + (i * 0.001),
            }
            for i in range(num_points)
        ]

        respx_mock.post("https://aspen.local/ProcessData/SQL").mock(
            return_value=httpx.Response(200, json=data)
        )

        client = AspenClient(
            base_url="https://aspen.local/ProcessData",
            datasource="IP21",
            cache=False,
        )

        result = benchmark(
            client.read,
            tags=["TAG1"],
            start="2025-01-01 00:00:00",
            end="2025-01-01 23:59:59",
            read_type=ReaderType.RAW,
            output=OutputFormat.DATAFRAME,
        )

        assert len(result) == num_points
        client.close()

    @pytest.mark.parametrize("num_tags", [1, 5, 10, 20])
    def test_benchmark_varying_tag_counts(self, benchmark, respx_mock, num_tags):
        """Benchmark: Performance with different numbers of tags."""
        data = []
        for tag_num in range(1, num_tags + 1):
            for i in range(100):
                data.append(
                    {
                        "ts": f"2025-01-01T08:{i % 60:02d}:00.000Z",
                        "name": f"TAG{tag_num}",
                        "value": 20.0 + tag_num + (i * 0.1),
                    }
                )

        respx_mock.post("https://aspen.local/ProcessData/SQL").mock(
            return_value=httpx.Response(200, json=data)
        )

        client = AspenClient(
            base_url="https://aspen.local/ProcessData",
            datasource="IP21",
            cache=False,
        )

        result = benchmark(
            client.read,
            tags=[f"TAG{i}" for i in range(1, num_tags + 1)],
            start="2025-01-01 08:00:00",
            end="2025-01-01 09:00:00",
            read_type=ReaderType.RAW,
            output=OutputFormat.DATAFRAME,
        )

        assert len(result.columns) == num_tags
        client.close()


if __name__ == "__main__":
    pytest.main([__file__, "--benchmark-only", "-v"])


class TestPaddedTextValues:
    """Benchmark reads whose values come back as padded text, as IP.21 sends them."""

    @pytest.mark.parametrize("output", [OutputFormat.DATAFRAME, OutputFormat.JSON])
    @pytest.mark.parametrize("num_points", [10_000, 100_000])
    def test_benchmark_padded_text_values(self, benchmark, respx_mock, num_points, output):
        """Benchmark: RAW read of padded text values (e.g. "    52.8"), 5 tags."""
        num_tags = 5
        per_tag = num_points // num_tags
        data = [
            {
                "ts": f"2025-01-01T{(i // 3600) % 24:02d}:{(i % 3600) // 60:02d}:{i % 60:02d}Z",
                "name": f"TAG{tag_num}",
                "value": f"{25.0 + i * 0.001:12.3f}",
            }
            for tag_num in range(1, num_tags + 1)
            for i in range(per_tag)
        ]

        respx_mock.post("https://aspen.local/ProcessData/SQL").mock(
            return_value=httpx.Response(200, json=data)
        )

        client = AspenClient(
            base_url="https://aspen.local/ProcessData",
            datasource="IP21",
            cache=False,
        )

        result = benchmark.pedantic(
            client.read,
            kwargs={
                "tags": [f"TAG{i}" for i in range(1, num_tags + 1)],
                "start": "2025-01-01 00:00:00",
                "end": "2025-01-01 23:59:59",
                "read_type": ReaderType.RAW,
                "output": output,
            },
            rounds=5,
        )

        assert len(result) > 0
        client.close()


def _read(benchmark, respx_mock, data, output, *, client_options=None, **read_options):
    """Benchmark client.read() of a mocked response in one output format."""
    respx_mock.post("https://aspen.local/ProcessData/SQL").mock(
        return_value=httpx.Response(200, json=data)
    )
    with AspenClient(
        base_url="https://aspen.local/ProcessData",
        datasource="IP21",
        cache=False,
        **(client_options or {}),
    ) as client:
        return benchmark.pedantic(
            client.read, kwargs={"output": output, **read_options}, rounds=5, warmup_rounds=1
        )


@pytest.fixture(scope="module")
def large_history():
    """RAW response: 6 tags, 116,400 rows at irregular times, some without a fraction."""
    rng = random.Random(0)
    start = datetime(2025, 10, 10)
    data = []
    for tag_num in range(6):
        tenths = sorted(rng.randrange(30 * 864_000) for _ in range(19_400))
        for i, tenth in enumerate(tenths):
            time = start + timedelta(seconds=tenth / 10)
            data.append(
                {
                    "ts": f"{time.isoformat()}Z",
                    "name": f"TAG{tag_num}",
                    "name->ip_description": f"Tag {tag_num}",
                    "value": f"{25.0 + i * 0.001:12.3f}",
                    "status": 0,
                }
            )
    return data


@pytest.mark.parametrize("output", [OutputFormat.DATAFRAME, OutputFormat.JSON])
class TestLargeReads:
    """Benchmark JSON against DataFrame output for each shape of reader frame."""

    @pytest.mark.parametrize(
        ("include", "timezone"),
        [
            (IncludeFields.NONE, None),
            (IncludeFields.ALL, None),
            (IncludeFields.NONE, "Europe/Berlin"),
        ],
        ids=["plain", "status_description", "timezone"],
    )
    def test_benchmark_large_history(
        self, benchmark, respx_mock, large_history, output, include, timezone
    ):
        """Benchmark: one long frame per tag."""
        result = _read(
            benchmark,
            respx_mock,
            large_history,
            output,
            client_options={"server_timezone": timezone},
            tags=[f"TAG{i}" for i in range(6)],
            start="2025-10-10 00:00:00",
            end="2025-11-09 00:00:00",
            read_type=ReaderType.RAW,
            include=include,
        )
        assert len(result) > 0

    @pytest.mark.parametrize(
        "include", [IncludeFields.NONE, IncludeFields.STATUS, IncludeFields.ALL]
    )
    def test_benchmark_wide_snapshot(self, benchmark, respx_mock, output, include):
        """Benchmark: one frame with 3000 one-row columns."""
        tags = [f"TAG{i}" for i in range(3000)]
        data = [
            {
                "name": tag,
                "name->ip_description": f"Description of {tag}",
                "name->ip_input_value": 25.5,
                "name->ip_input_quality": 0,
            }
            for tag in tags
        ]
        result = _read(
            benchmark,
            respx_mock,
            data,
            output,
            tags=tags,
            read_type=ReaderType.SNAPSHOT,
            include=include,
        )
        assert len(result) > 0

    def test_benchmark_many_tag_aggregates(self, benchmark, respx_mock, output):
        """Benchmark: 300 short frames."""
        tags = [f"TAG{i}" for i in range(300)]
        data = [
            {"ts": f"2025-01-01T{hour:02d}:00:00Z", "name": tag, "avg": 25.5 + hour}
            for tag in tags
            for hour in range(24)
        ]
        result = _read(
            benchmark,
            respx_mock,
            data,
            output,
            tags=tags,
            start="2025-01-01 00:00:00",
            end="2025-01-02 00:00:00",
            interval=3600,
            read_type=ReaderType.AVG,
        )
        assert len(result) > 0
