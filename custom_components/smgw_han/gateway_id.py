"""The gateway's id ("EPPC" + 10 digits), the SMGW's serial number.

No page of the HAN interface shows it (all menu pages checked 2026-11-28).
The gateway names itself in two places only: the certificate it signs every
export with, whose common name is "<gateway id>.SMGW", and the logical name of
its log. The id follows the same scheme as the meter number (DIN 43863-5):
"E" for a gateway, the manufacturer code ("PPC"), a 2-digit production block
and an 8-digit serial number.

Pure module (no Home Assistant imports), so the client and the parsers can
both use it.
"""

from __future__ import annotations

import re

_FORMAT = re.compile(r"E[A-Z]{3}\d{10}")

# Measured on all exports of two gateways, meter values and logs alike: the
# name occurs exactly once, in the signature behind the XML.
_SIGNER_SUFFIX = b".SMGW"
_SIGNER_RE = re.compile(rb"([A-Za-z0-9]{4,40})\.SMGW")


def normalize_gateway_id(value: str | None) -> str | None:
    """``value`` in upper case if it has the form of a gateway id, else None.

    Upper case as in the certificate and as people write it; the log and the
    log export's filename use lower case.
    """
    if not value:
        return None
    candidate = value.strip().upper()
    return candidate if _FORMAT.fullmatch(candidate) else None


def gateway_id_from_cms(raw: bytes) -> str | None:
    """Id of the gateway that signed ``raw``, or None.

    Searched from the end, where the signature is, so a large file is not
    scanned through.
    """
    end = raw.rfind(_SIGNER_SUFFIX)
    if end < 0:
        return None
    match = _SIGNER_RE.search(raw, max(0, end - 40), end + len(_SIGNER_SUFFIX))
    return normalize_gateway_id(match.group(1).decode("ascii")) if match else None
