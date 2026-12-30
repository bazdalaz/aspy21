"""Example script testing Basic Auth (works on Linux/Mac/Windows)."""

import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from dotenv import dotenv_values, load_dotenv

from aspy21 import AspenClient, OutputFormat, configure_logging


def verify_ssl_setting() -> bool:
    """ASPEN_VERIFY_SSL: only false, 0, no and off turn the certificate check off."""
    value = os.getenv("ASPEN_VERIFY_SSL", "").strip().lower()
    if value not in ("", "true", "1", "yes", "on", "false", "0", "no", "off"):
        sys.exit("ERROR: ASPEN_VERIFY_SSL must be true or false")
    return value not in ("false", "0", "no", "off")


# Load .env from project root
env_path = Path(__file__).parent.parent / ".env"
# Variables already set in the environment take precedence over .env, so say which differ
for name, value in dotenv_values(env_path).items():
    if name.startswith("ASPEN_") and value is not None and os.environ.get(name, value) != value:
        print(f"WARNING: {name} is set in the environment and differs from .env; using it")
load_dotenv(env_path)

# Log level from the ASPEN_LOG_LEVEL environment variable, WARNING if it is not set.
# INFO messages show the address of the server
configure_logging()


print("\n" + "=" * 80)
print("Testing Basic Authentication (Linux/Mac/Windows Compatible)")
print("=" * 80 + "\n")

# Get configuration from environment
base_url = os.getenv("ASPEN_BASE_URL")
username = os.getenv("ASPEN_USERNAME")
password = os.getenv("ASPEN_PASSWORD")
datasource = os.getenv("ASPEN_DATASOURCE", "")
timeout = float(os.getenv("ASPEN_TIMEOUT", "60.0"))
test_tags = [t.strip() for t in os.getenv("ASPEN_TEST_TAGS", "").split(",") if t.strip()]
verify_ssl = verify_ssl_setting()
server_timezone = os.getenv("ASPEN_SERVER_TIMEZONE") or None

# Validate required variables
if not all([base_url, username, password, datasource]):
    print("ERROR: Missing required environment variables!")
    print("Required: ASPEN_BASE_URL, ASPEN_USERNAME, ASPEN_PASSWORD, ASPEN_DATASOURCE")
    print("Please create .env file from .env.example")
    sys.exit(1)

if not test_tags:
    print("ERROR: No tags to read. Set ASPEN_TEST_TAGS, e.g. ASPEN_TEST_TAGS=tag1,tag2")
    sys.exit(1)

# Type narrowing: assert non-None after validation
assert base_url is not None
assert username is not None
assert password is not None

print(f"Server: {urlsplit(base_url).hostname}\n")

# Basic Auth - works on all platforms
# Using context manager (recommended) - automatically closes connection
print("Client initialized with Basic Auth\n")

try:
    # Replace with your actual tag names (here we're reading from .env)
    # test_tags = ["YOUR_TAG_NAME_1", "YOUR_TAG_NAME_2"]
    print(f"Reading tags: {test_tags}")

    # The last hour. The offset in these strings lets read() convert them to server time;
    # without ASPEN_SERVER_TIMEZONE, this machine must be in the server's time zone
    zone = ZoneInfo(server_timezone) if server_timezone else None
    now = datetime.now(UTC)
    start = (now - timedelta(hours=1)).astimezone(zone).isoformat(timespec="seconds")
    end = now.astimezone(zone).isoformat(timespec="seconds")
    print(f"Time range: {start} to {end}\n")

    # Using 'with' statement ensures connection is properly closed
    with AspenClient(
        base_url=base_url,
        auth=(username, password),
        datasource=datasource,
        timeout=timeout,
        verify_ssl=verify_ssl,
        server_timezone=server_timezone,
    ) as client:
        df = client.read(
            test_tags,
            start=start,
            end=end,
            # read_type=ReaderType.RAW,
            output=OutputFormat.DATAFRAME,
        )

        if df.empty:
            print("The server returned no values for these tags in this time range\n")
        else:
            print("\n" + "=" * 80)
            print("SUCCESS - Data retrieved!")
            print("=" * 80)
            print(f"\nRetrieved {len(df)} rows:\n")
            print(df)
            print()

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
