"""Home Assistant's test helpers, from whichever test package is installed.

CI runs the suite twice (see .github/workflows/ci.yml): against the declared
minimum Home Assistant with ``pytest-homeassistant-custom-component``, which
was retired in November 2026 (its last release covers Home Assistant 2026.10),
and against the current release with Home Assistant's own
``pytest-homeassistant``, which starts at 2026.11. Both ship the same helpers
under different module names, so the test files import them from here.
"""

from __future__ import annotations

try:
    from pytest_homeassistant.common import (
        MockConfigEntry,
        async_fire_time_changed,
    )
except ImportError:
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        async_fire_time_changed,
    )

__all__ = ["MockConfigEntry", "async_fire_time_changed"]
