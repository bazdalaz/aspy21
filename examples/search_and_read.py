"""Example script demonstrating how to search for tags and read their data."""

import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pandas as pd
from dotenv import load_dotenv

from aspy21 import AspenClient, IncludeFields, OutputFormat, ReaderType, configure_logging


def verify_ssl_setting() -> bool:
    """ASPEN_VERIFY_SSL: only false, 0, no and off turn the certificate check off."""
    value = os.getenv("ASPEN_VERIFY_SSL", "").strip().lower()
    if value not in ("", "true", "1", "yes", "on", "false", "0", "no", "off"):
        sys.exit("ERROR: ASPEN_VERIFY_SSL must be true or false")
    return value not in ("false", "0", "no", "off")


# Load .env from project root
env_path = Path(__file__).parent.parent / ".env"
load_dotenv(env_path)

# Configure logging from ASPEN_LOG_LEVEL environment variable
configure_logging()


print("\n" + "=" * 80)
print("Search and Read Example")
print("=" * 80 + "\n")

# Get configuration from environment
base_url = os.getenv("ASPEN_BASE_URL")
username = os.getenv("ASPEN_USERNAME")
password = os.getenv("ASPEN_PASSWORD")
datasource = os.getenv("ASPEN_DATASOURCE", "")
server_timezone = os.getenv("ASPEN_SERVER_TIMEZONE") or None
timeout = float(os.getenv("ASPEN_TIMEOUT", "60.0"))
verify_ssl = verify_ssl_setting()

# Validate required variables
if not all([base_url, username, password, datasource]):
    print("ERROR: Missing required environment variables!")
    print("Required: ASPEN_BASE_URL, ASPEN_USERNAME, ASPEN_PASSWORD, ASPEN_DATASOURCE")
    print("Please create .env file from .env.example")
    sys.exit(1)

# Type narrowing: assert non-None after validation
assert base_url is not None
assert username is not None
assert password is not None

# Create client using context manager
try:
    # The last hour. The offset in these strings lets read() convert them to server time;
    # without ASPEN_SERVER_TIMEZONE, this machine must be in the server's time zone
    zone = ZoneInfo(server_timezone) if server_timezone else None
    now = datetime.now(UTC)
    start = (now - timedelta(hours=1)).astimezone(zone).isoformat(timespec="seconds")
    end = now.astimezone(zone).isoformat(timespec="seconds")
    print(f"Time range: {start} to {end}\n")

    with AspenClient(
        base_url=base_url,
        auth=(username, password),
        datasource=datasource,
        server_timezone=server_timezone,
        timeout=timeout,
        verify_ssl=verify_ssl,
    ) as client:
        # Example 1: Search and read separately
        print("Example 1: Search for tags and read their data separately")
        print("-" * 80)
        print("Searching for TEMP tags...")

        # Get list of tag names matching pattern (default include=NONE returns list[str])
        tag_names_result = client.search("TEMP*", limit=5)
        # Type narrowing: include=NONE guarantees list[str]
        assert isinstance(tag_names_result, list) and (
            not tag_names_result or isinstance(tag_names_result[0], str)
        )
        tag_names: list[str] = tag_names_result  # type: ignore[assignment]
        print(f"Found {len(tag_names)} tags: {tag_names}")

        if tag_names:
            print("\nReading last hour of data...")
            result = client.read(
                tag_names,
                start=start,
                end=end,
                # read_type=ReaderType.RAW,
                output=OutputFormat.DATAFRAME,
            )
            # Type narrowing: output=DATAFRAME guarantees pd.DataFrame
            assert isinstance(result, pd.DataFrame)
            df: pd.DataFrame = result

            print(f"Data shape: {df.shape}")
            print(f"\nFirst few rows:\n{df.head()}")
        print()

        # Example 2: Hybrid mode - search and read in one call
        print("Example 2: Hybrid mode - search and read in one call")
        print("-" * 80)
        print("Searching for FIC tags and reading their data...")

        # Use hybrid mode: search + read in single call
        result = client.search(
            tag="FIC*",
            max_tags=5,  # tags to read; limit would be rows per tag
            start=start,
            end=end,
            read_type=ReaderType.INT,
            interval=600,  # 10 minute
            output=OutputFormat.DATAFRAME,
        )
        # Type narrowing: output=DATAFRAME guarantees pd.DataFrame
        assert isinstance(result, pd.DataFrame)
        df: pd.DataFrame = result

        if not df.empty:
            print(f"Data shape: {df.shape}")
            print(f"\nFirst few rows:\n{df.head()}")
        else:
            print("No data found")
        print()

        # Example 3: Hybrid mode with description search
        print("Example 3: Hybrid mode with description search")
        print("-" * 80)
        print("Searching for reactor tags and reading hourly values...")

        # Use hybrid mode with description search
        result = client.search(
            description="Reactor",
            max_tags=5,  # tags to read; limit would be rows per tag
            start=start,
            end=end,
            read_type=ReaderType.INT,
            interval=3600,  # 1 hour
            output=OutputFormat.DATAFRAME,
        )
        # Type narrowing: output=DATAFRAME guarantees pd.DataFrame
        assert isinstance(result, pd.DataFrame)
        df: pd.DataFrame = result

        if not df.empty:
            print(f"Data shape: {df.shape}")
            print(f"\nFirst few rows:\n{df.head()}")
        else:
            print("No data found")
        print()

        # Example 4: Search with descriptions, filter, then read
        print("Example 4: Search broadly, filter, then read")
        print("-" * 80)
        print("Searching for all ?I* tags with Reactor in description...")

        # Search broadly and get descriptions
        all_tags_result = client.search(
            "?I*", description="Reactor", limit=20, include=IncludeFields.DESCRIPTION
        )
        # Type narrowing: include=DESCRIPTION guarantees list[dict[str, str]]
        assert isinstance(all_tags_result, list) and (
            not all_tags_result or isinstance(all_tags_result[0], dict)
        )
        all_tags: list[dict[str, str]] = all_tags_result  # type: ignore[assignment]
        print(f"Found {len(all_tags)} tags total")

        # Filter to only ti and pi tags
        selected_tags = [
            tag["name"]
            for tag in all_tags
            if "TI" in tag["name"].upper() or "PI" in tag["name"].upper()
        ]

        print(f"Filtered to {len(selected_tags)} temperature/pressure tags:")
        for tag_name in selected_tags[:5]:
            print(f"  - {tag_name}")

        if selected_tags:
            print("\nReading raw data...")
            result = client.read(
                selected_tags[:3],  # Limit to first 3 for demo
                start=start,
                end=end,
                read_type=ReaderType.RAW,
                output=OutputFormat.DATAFRAME,
            )
            # Type narrowing: output=DATAFRAME guarantees pd.DataFrame
            assert isinstance(result, pd.DataFrame)
            df: pd.DataFrame = result

            print(f"Data shape: {df.shape}")
            print(f"\nFirst few rows:\n{df.head()}")
        print()

        print("=" * 80)
        print("Examples completed successfully!")
        print("=" * 80)

    # Connection automatically closed here

except Exception as e:
    print("\n" + "=" * 80)
    print("ERROR!")
    print("=" * 80)
    # The text of the error can hold the whole request URL
    status = f": HTTP {e.response.status_code}" if isinstance(e, httpx.HTTPStatusError) else ""
    print(f"\n{type(e).__name__}{status}\n")
    sys.exit(1)

print("Done.\n")
