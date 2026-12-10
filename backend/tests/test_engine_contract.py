"""The C++ engine is the authority; these tests prove the Python bridge and the legal-transition table agree with it."""
import itertools
import subprocess

from app.constants import PaymentStatus
from app.engine import CoreEngine, InvalidTransition, get_engine
import pytest

EXPECTED = {
    ("CREATED", "VALIDATED"), ("CREATED", "FAILED"), ("VALIDATED", "PROCESSING"), ("VALIDATED", "FAILED"),
    ("PROCESSING", "SUCCEEDED"), ("PROCESSING", "FAILED"), ("PROCESSING", "PENDING"), ("PROCESSING", "REQUIRES_RECONCILIATION"),
    ("PENDING", "PROCESSING"), ("PENDING", "SUCCEEDED"), ("PENDING", "FAILED"), ("PENDING", "REQUIRES_RECONCILIATION"),
    ("FAILED", "PENDING"), ("FAILED", "PROCESSING"), ("REQUIRES_RECONCILIATION", "SUCCEEDED"),
    ("REQUIRES_RECONCILIATION", "FAILED"), ("REQUIRES_RECONCILIATION", "PENDING"), ("SUCCEEDED", "REFUND_PENDING"),
    ("REFUND_PENDING", "PARTIALLY_REFUNDED"), ("REFUND_PENDING", "REFUNDED"), ("REFUND_PENDING", "SUCCEEDED"),
    ("PARTIALLY_REFUNDED", "REFUND_PENDING"), ("PARTIALLY_REFUNDED", "REFUNDED"),
}


def test_transition_table_matches_specification():
    assert get_engine().transition_table() == EXPECTED


def test_every_pair_agrees_with_cli():
    e = get_engine()
    for a, b in itertools.product(PaymentStatus.ALL, repeat=2):
        assert e.transition_allowed(a, b) == ((a, b) in EXPECTED), (a, b)


def test_success_is_never_reachable_without_going_through_processing_or_reconciliation():
    e = get_engine()
    for src in ("CREATED", "VALIDATED", "FAILED", "REFUNDED", "PARTIALLY_REFUNDED"):
        assert not e.transition_allowed(src, "SUCCEEDED")


def test_assert_transition_raises():
    with pytest.raises(InvalidTransition):
        get_engine().assert_transition("REFUNDED", "SUCCEEDED")


def test_legacy_success_alias_and_validation():
    e = get_engine()
    assert e.transition_allowed("SUCCESS", "REFUND_PENDING")
    assert e.validate_payment(100, "INR", "UPI")[0]
    assert not e.validate_payment(0, "INR", "UPI")[0]
    assert not e.validate_payment(100, "XXX", "UPI")[0]


def test_refund_arithmetic_through_bridge():
    e = get_engine()
    assert e.refund_check(10000, 2500, 7500)["ok"]
    assert not e.refund_check(10000, 2500, 7501)["ok"]
    assert e.status_after_refund(10000, 10000) == "REFUNDED"
    assert e.status_after_refund(10000, 1) == "PARTIALLY_REFUNDED"


def test_binary_exit_code_on_usage_error():
    p = subprocess.run([get_engine().binary, "bogus"], capture_output=True, text=True)
    assert p.returncode == 2 and '"ok":false' in p.stdout
