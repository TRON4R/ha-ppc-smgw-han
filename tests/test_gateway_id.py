"""Tests for gateway_id: the SMGW's id from the signature of an export."""

from __future__ import annotations

from pathlib import Path

import pytest

from custom_components.smgw_han.gateway_id import (
    gateway_id_from_cms,
    normalize_gateway_id,
)

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize(
    "fixture",
    ["cms_dst_spring_2026-03-29.xml.cms", "cms_dst_autumn_2025-10-26.xml.cms"],
)
def test_gateway_id_comes_from_the_signing_certificate(fixture):
    # Real exports of the owner's old gateway: the signature names it as
    # "EPPC0215990320.SMGW".
    raw = (FIXTURES / fixture).read_bytes()
    assert gateway_id_from_cms(raw) == "EPPC0215990320"


def test_gateway_id_is_none_without_a_signature():
    # The synthetic sample has no certificate, and plain text has none either.
    assert gateway_id_from_cms((FIXTURES / "cms_sample.xml.cms").read_bytes()) is None
    assert gateway_id_from_cms(b"no signature in here") is None


def test_gateway_id_stops_at_the_der_length_byte():
    # In the certificate the name follows its length byte (0x13 = 19 chars).
    raw = b"<?xml ...>\x06\x03U\x04\x03\x13\x13EPPC0206811718.SMGW1\x120"
    assert gateway_id_from_cms(raw) == "EPPC0206811718"


def test_a_name_without_the_id_format_is_not_taken():
    assert gateway_id_from_cms(b"\x13\x0bSOMEHOST.SMGW") is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("EPPC0206811718", "EPPC0206811718"),
        ("eppc0206811718", "EPPC0206811718"),  # the log writes it in lower case
        (" EPPC0206811718 ", "EPPC0206811718"),
        ("1lgz0066813671", None),  # a meter number, as 3.9.2 showed it
        ("ECPR0000192562X", None),  # too long
        ("EPPC020681171", None),  # too short
        ("", None),
        (None, None),
    ],
)
def test_normalize_gateway_id(value, expected):
    assert normalize_gateway_id(value) == expected
