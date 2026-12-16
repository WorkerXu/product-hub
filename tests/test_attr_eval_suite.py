"""Pytest discovery bridge for the pure-stdlib attr-eval v3 test suite (`tools/attr_eval/tests/`)."""

from tools.attr_eval.tests.test_alignment import TestCheckAlignment  # noqa: F401
from tools.attr_eval.tests.test_score import (  # noqa: F401
    TestAttrEvalPropertyBased,
    TestAttrEvalUnitAndRegression,
    TestOfficialV3EndToEndSmoke,
)
