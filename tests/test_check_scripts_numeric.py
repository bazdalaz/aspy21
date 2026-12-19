"""The live check scripts handle values the server returns as padded text."""

import importlib.util
import logging
import sys
from pathlib import Path

import pandas as pd
import pytest

SCRIPTS = Path(__file__).parent.parent / "scripts"


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    # Importing check_aggregates calls configure_logging(); keep that out of other tests
    logger = logging.getLogger("aspy21")
    saved = (logger.handlers[:], logger.level, logger.propagate)
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(name, None)
        logger.handlers, level, logger.propagate = saved
        logger.setLevel(level)
    return module


@pytest.fixture(scope="module", params=["check_aggregates", "check_release"])
def module(request):
    return load(request.param)


def test_numeric_values_strips_padded_text(module):
    values = pd.Series(["    52.8", "  53.2 ", None, "n/a", ""], dtype="string")
    result = module.numeric_values(values)
    assert result.tolist() == [52.8, 53.2]
    assert float(result.mean()) == pytest.approx(53.0)


def test_numeric_values_object_dtype(module):
    assert module.numeric_values(pd.Series(["  1.5", "2"], dtype=object)).tolist() == [1.5, 2.0]


def test_numeric_values_keeps_numbers(module):
    assert module.numeric_values(pd.Series([1, 2.5, None])).tolist() == [1.0, 2.5]


def test_numeric_values_nothing_numeric(module):
    assert module.numeric_values(pd.Series(["bad", " "], dtype="string")).empty
