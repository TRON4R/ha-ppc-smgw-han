"""Config-flow tests: meter selection, reauth, and the meter-swap guard.

The SMGW HTTP layer is patched at the ``async_validate_and_get_device_info``
boundary so no gateway is contacted; ``async_setup_entry`` is patched on the
create path so creating an entry does not kick off a real coordinator setup.
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest
from freezegun import freeze_time
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.smgw_han import async_migrate_entry
from custom_components.smgw_han.coordinator import meter_issue_id
from custom_components.smgw_han.config_flow import (
    SmgwOptionsFlow,
    ZoneDefinitionError,
    _parse_tariff_zones,
)
from custom_components.smgw_han.const import (
    CONF_DEVICE_NAME,
    CONF_HOLIDAYS,
    CONF_INSTANCE_ID,
    CONF_METER_ID,
    CONF_PASSWORD,
    CONF_SCHEDULE_DISCARD,
    CONF_SCHEDULE_VALID_FROM,
    CONF_TARIFF_SWITCH_HOUR,
    CONF_TARIFF_SWITCH_MINUTE,
    CONF_TARIFF_ZONES,
    CONF_TARIFF_ZONES_SATURDAY,
    CONF_TARIFF_ZONES_SUNDAY,
    CONF_UPDATE_TIME,
    CONF_URL,
    CONF_WEEKEND_OVERRIDE,
    CONF_USERNAME,
    CONF_VIEW_ID,
    CONF_ZONE_SCHEDULE,
    DOMAIN,
    TARIFF_TEMPLATE_HEAT,
    TARIFF_TEMPLATES,
    ZONE_NAME,
    ZONE_TIME,
)
from custom_components.smgw_han.smgw_client import SmgwAuthError, SmgwDeviceInfo

VALIDATE = (
    "custom_components.smgw_han.config_flow.SmgwClient"
    ".async_validate_and_get_device_info"
)
CLOSE = "custom_components.smgw_han.config_flow.SmgwClient.close"
SETUP_ENTRY = "custom_components.smgw_han.async_setup_entry"

URL = "https://192.168.100.100/cgi-bin/hanservice.cgi"
GO_ZONE_ENTRIES = ["00:00 Go", "05:00 Standard"]
GO_ZONES_STORED = [
    {ZONE_TIME: "00:00", ZONE_NAME: "Go"},
    {ZONE_TIME: "05:00", ZONE_NAME: "Standard"},
]
USER_INPUT = {
    CONF_URL: URL,
    CONF_USERNAME: "user",
    CONF_PASSWORD: "pw",
    CONF_TARIFF_ZONES: GO_ZONE_ENTRIES,
    CONF_UPDATE_TIME: "00:15:00",
}


@pytest.fixture(autouse=True)
def _enable(enable_custom_integrations):
    yield


def _info(meter_id: str, available: list[str]) -> SmgwDeviceInfo:
    return SmgwDeviceInfo(
        meter_id=meter_id,
        firmware_version="00861-34788",
        available_meter_ids=available,
    )


def _entry(
    meter_id: str,
    instance_id: int = 1,
    view_id: int | None = None,
    **extra,
) -> MockConfigEntry:
    """A configured entry. ``view_id`` makes it an additional evaluation."""
    data = {
        CONF_URL: URL,
        CONF_USERNAME: "user",
        CONF_PASSWORD: "pw",
        CONF_METER_ID: meter_id,
        CONF_INSTANCE_ID: instance_id,
        CONF_TARIFF_ZONES: [dict(z) for z in GO_ZONES_STORED],
        CONF_UPDATE_TIME: "00:15:00",
        **extra,
    }
    unique_id = f"{meter_id}:user"
    if view_id is not None:
        data[CONF_VIEW_ID] = view_id
        unique_id = f"{unique_id}:view{view_id}"
    return MockConfigEntry(
        domain=DOMAIN, unique_id=unique_id, data=data, version=2
    )


async def _start_user_flow(
    hass: HomeAssistant, template: str = "tariff_custom"
):
    """Start setup and pick a tariff template, returning the credentials form.

    Since v3.1.0 the flow opens with a template menu; the chosen template only
    prefills the (editable) zone field of the following form.
    """
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] == FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": template}
    )
    assert result["step_id"] == "credentials"
    return result


async def test_user_flow_single_meter_creates_entry(hass: HomeAssistant):
    with (
        patch(VALIDATE, return_value=_info("1lgz0072999211", ["1lgz0072999211"])),
        patch(CLOSE, return_value=None),
        patch(SETUP_ENTRY, return_value=True),
    ):
        result = await _start_user_flow(hass)
        assert result["type"] == FlowResultType.FORM
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], dict(USER_INPUT)
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_METER_ID] == "1lgz0072999211"
    assert result["data"][CONF_INSTANCE_ID] == 1
    # Chip entries are stored in their parsed JSON shape.
    assert result["data"][CONF_TARIFF_ZONES] == GO_ZONES_STORED


async def test_user_flow_multi_meter_goes_through_select_step(
    hass: HomeAssistant,
):
    with (
        patch(
            VALIDATE,
            return_value=_info(
                "1lgz0072999211", ["1lgz0072999211", "1lgz0088888888"]
            ),
        ),
        patch(CLOSE, return_value=None),
        patch(SETUP_ENTRY, return_value=True),
    ):
        result = await _start_user_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], dict(USER_INPUT)
        )
        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "select_meter"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_METER_ID: "1lgz0088888888"}
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_METER_ID] == "1lgz0088888888"


METER = "1lgz0072999211"


async def _add_second_view(
    hass: HomeAssistant, user_input: dict | None = None
):
    """Run the setup flow for an already configured meter up to the confirm."""
    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], dict(user_input or USER_INPUT)
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "confirm_additional_view"
    return result


async def test_second_view_asks_for_confirmation(hass: HomeAssistant):
    """An already configured meter + login is no longer a hard abort: it
    offers a second evaluation with different tariff zones (issue #52)."""
    _entry(METER).add_to_hass(hass)
    with (
        patch(VALIDATE, return_value=_info(METER, [METER])),
        patch(CLOSE, return_value=None),
    ):
        result = await _add_second_view(hass)

    # The existing entry is named in the prompt so the user sees what they
    # would be duplicating.
    assert result["description_placeholders"]["meter_id"] == METER


async def test_second_view_creates_entry_with_view_suffix(
    hass: HomeAssistant,
):
    """Confirming creates an independent entry: own view id, own instance id,
    own tariff zones — and the first entry is left completely alone."""
    first = _entry(METER)
    first.add_to_hass(hass)
    modul3 = {
        **USER_INPUT,
        CONF_TARIFF_ZONES: [
            "00:00 NT",
            "05:45 ST",
            "17:00 HT",
            "19:30 ST",
            "23:45 NT",
        ],
    }
    with (
        patch(VALIDATE, return_value=_info(METER, [METER])),
        patch(CLOSE, return_value=None),
        patch(SETUP_ENTRY, return_value=True),
    ):
        result = await _add_second_view(hass, modul3)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_DEVICE_NAME: "Modul 3"}
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_VIEW_ID] == 2
    assert result["data"][CONF_INSTANCE_ID] == 2
    assert result["data"][CONF_DEVICE_NAME] == "Modul 3"
    assert result["data"][CONF_METER_ID] == METER
    assert [z[ZONE_NAME] for z in result["data"][CONF_TARIFF_ZONES]] == [
        "NT",
        "ST",
        "HT",
        "ST",
        "NT",
    ]
    assert result["title"].endswith("#2")

    new_entry = hass.config_entries.async_entries(DOMAIN)[-1]
    assert new_entry.unique_id == f"{METER}:user:view2"
    # Entities and history ride on instance_id, so the untouched first entry
    # keeps its sensors.
    assert first.unique_id == f"{METER}:user"
    assert first.data[CONF_INSTANCE_ID] == 1
    assert CONF_VIEW_ID not in first.data
    assert first.data[CONF_TARIFF_ZONES] == GO_ZONES_STORED


async def test_view_id_reuses_lowest_free_slot(hass: HomeAssistant):
    """View 2 deleted, view 3 still there -> the next evaluation becomes 2."""
    _entry(METER, instance_id=1).add_to_hass(hass)
    _entry(METER, instance_id=3, view_id=3).add_to_hass(hass)
    with (
        patch(VALIDATE, return_value=_info(METER, [METER])),
        patch(CLOSE, return_value=None),
        patch(SETUP_ENTRY, return_value=True),
    ):
        result = await _add_second_view(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {}
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_VIEW_ID] == 2
    # instance_id is independent of the view id and fills its own gap.
    assert result["data"][CONF_INSTANCE_ID] == 2


async def test_unique_id_guard_still_aborts(hass: HomeAssistant):
    """The final duplicate guard is still wired up.

    Constructed case: an entry whose stored username drifted from its
    unique_id (an update interrupted between the two). It is therefore not
    recognised as an evaluation of this meter + login, so the flow takes the
    primary path — and lands on a unique_id that is already taken.
    """
    entry = _entry(METER)
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_USERNAME: "drifted"}
    )
    with (
        patch(VALIDATE, return_value=_info(METER, [METER])),
        patch(CLOSE, return_value=None),
    ):
        result = await _start_user_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], dict(USER_INPUT)
        )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth_keeps_view_suffix(hass: HomeAssistant):
    """A username change on an additional evaluation keeps its view id."""
    entry = _entry(METER, instance_id=2, view_id=2)
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_REAUTH,
            "entry_id": entry.entry_id,
        },
        data=entry.data,
    )
    with (
        patch(VALIDATE, return_value=_info(METER, [METER])),
        patch(CLOSE, return_value=None),
        patch.object(
            hass.config_entries, "async_reload", new_callable=AsyncMock
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "user2", CONF_PASSWORD: "newpw"},
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.unique_id == f"{METER}:user2:view2"
    assert entry.data[CONF_VIEW_ID] == 2


async def test_user_flow_invalid_auth(hass: HomeAssistant):
    with (
        patch(VALIDATE, side_effect=SmgwAuthError("bad creds")),
        patch(CLOSE, return_value=None),
    ):
        result = await _start_user_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], dict(USER_INPUT)
        )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"]["base"] == "invalid_auth"


async def _open_settings(hass: HomeAssistant, entry: MockConfigEntry):
    """Open the options flow and navigate to the 'settings' step."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    assert result["step_id"] == "settings"
    return result


async def test_meter_swap_keeps_identity(hass: HomeAssistant):
    """⭐ A single-meter hardware swap adopts the new meter id AND re-syncs the
    config-entry unique_id (since v2.3.0), while instance_id / entry_id stay
    put — history/entities ride on instance_id, not on the unique_id, so the
    unique_id can safely follow the new meter id."""
    entry = _entry("OLDMETER", instance_id=1)
    entry.add_to_hass(hass)
    original_entry_id = entry.entry_id
    # The nightly fetch had flagged the vanished meter (since v3.9.5).
    ir.async_create_issue(
        hass, DOMAIN, meter_issue_id(entry.entry_id),
        is_fixable=False, severity=ir.IssueSeverity.WARNING,
        translation_key="meter_missing",
        translation_placeholders={"configured": "OLDMETER", "available": "NEWMETER"},
    )

    result = await _open_settings(hass, entry)
    with (
        patch(VALIDATE, return_value=_info("NEWMETER", ["NEWMETER"])),
        patch(CLOSE, return_value=None),
        patch.object(
            hass.config_entries, "async_reload", new_callable=AsyncMock
        ),
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], dict(USER_INPUT)
        )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_METER_ID] == "NEWMETER"  # swap adopted
    assert entry.data[CONF_INSTANCE_ID] == 1  # unchanged -> history preserved
    assert entry.unique_id == "NEWMETER:user"  # now re-synced to the new meter
    assert entry.entry_id == original_entry_id  # same device/entities
    # Taking over the new meter settles the notice about the old one.
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, meter_issue_id(entry.entry_id))
        is None
    )


async def test_meter_swap_refused_on_multimeter_setup(hass: HomeAssistant):
    """With a sibling entry on the same SMGW, the 'only one meter left' case
    must NOT auto-repoint the entry — it surfaces an error instead."""
    entry = _entry("OLDMETER", instance_id=1)
    entry.add_to_hass(hass)
    _entry("SIBLING", instance_id=2).add_to_hass(hass)

    result = await _open_settings(hass, entry)
    with (
        patch(VALIDATE, return_value=_info("NEWMETER", ["NEWMETER"])),
        patch(CLOSE, return_value=None),
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], dict(USER_INPUT)
        )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"]["base"] == "configured_meter_missing"
    assert entry.data[CONF_METER_ID] == "OLDMETER"  # left untouched


@pytest.mark.parametrize("opened", ["primary", "view"])
async def test_meter_swap_moves_additional_evaluations(
    hass: HomeAssistant, opened: str
):
    """An additional evaluation of the swapped meter is no second meter: the
    swap goes through and moves both entries to the new meter id, whichever
    of the two the settings were opened from. Before 3.8.1 the evaluation
    counted as a sibling and both entries were refused."""
    primary = _entry("OLDMETER", instance_id=1)
    primary.add_to_hass(hass)
    view = _entry(
        "OLDMETER", instance_id=2, view_id=2, **{CONF_DEVICE_NAME: "Modul 3"}
    )
    view.add_to_hass(hass)

    result = await _open_settings(hass, primary if opened == "primary" else view)
    with (
        patch(VALIDATE, return_value=_info("NEWMETER", ["NEWMETER"])),
        patch(CLOSE, return_value=None),
        patch.object(
            hass.config_entries, "async_reload", new_callable=AsyncMock
        ) as reload,
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {**USER_INPUT, CONF_DEVICE_NAME: "Modul 3"}
            if opened == "view"
            else dict(USER_INPUT),
        )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert primary.data[CONF_METER_ID] == "NEWMETER"
    assert view.data[CONF_METER_ID] == "NEWMETER"
    assert primary.unique_id == "NEWMETER:user"
    assert view.unique_id == "NEWMETER:user:view2"
    # Identity and the evaluation's own settings stay as they were.
    assert primary.data[CONF_INSTANCE_ID] == 1
    assert view.data[CONF_INSTANCE_ID] == 2
    assert view.data[CONF_VIEW_ID] == 2
    assert view.data[CONF_DEVICE_NAME] == "Modul 3"
    reloaded = {call.args[0] for call in reload.await_args_list}
    assert reloaded == {primary.entry_id, view.entry_id}


async def test_meter_swap_with_evaluation_still_refused_on_multimeter(
    hass: HomeAssistant,
):
    """Taking the evaluation along must not weaken the multi-meter guard: an
    entry for a different meter on the same SMGW still blocks the swap, and
    neither the entry nor its evaluation is touched."""
    entry = _entry("OLDMETER", instance_id=1)
    entry.add_to_hass(hass)
    view = _entry("OLDMETER", instance_id=2, view_id=2)
    view.add_to_hass(hass)
    _entry("SIBLING", instance_id=3).add_to_hass(hass)

    result = await _open_settings(hass, entry)
    with (
        patch(VALIDATE, return_value=_info("NEWMETER", ["NEWMETER"])),
        patch(CLOSE, return_value=None),
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], dict(USER_INPUT)
        )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"]["base"] == "configured_meter_missing"
    assert entry.data[CONF_METER_ID] == "OLDMETER"
    assert view.data[CONF_METER_ID] == "OLDMETER"
    assert view.unique_id == "OLDMETER:user:view2"


async def test_settings_without_swap_leaves_evaluation_alone(
    hass: HomeAssistant,
):
    """Saving the settings of an unchanged meter neither rewrites nor reloads
    its additional evaluation."""
    primary = _entry("M", instance_id=1)
    primary.add_to_hass(hass)
    view = _entry("M", instance_id=2, view_id=2)
    view.add_to_hass(hass)

    result = await _open_settings(hass, primary)
    with (
        patch(VALIDATE, return_value=_info("M", ["M"])),
        patch(CLOSE, return_value=None),
        patch.object(
            hass.config_entries, "async_reload", new_callable=AsyncMock
        ) as reload,
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], dict(USER_INPUT)
        )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert view.unique_id == "M:user:view2"
    reloaded = {call.args[0] for call in reload.await_args_list}
    assert reloaded == {primary.entry_id}


def _other_entry(meter_id: str, username: str, instance_id: int) -> MockConfigEntry:
    """A second entry with an explicit username (so its unique_id can differ)."""
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"{meter_id}:{username}",
        data={
            CONF_URL: URL,
            CONF_USERNAME: username,
            CONF_PASSWORD: "pw",
            CONF_METER_ID: meter_id,
            CONF_INSTANCE_ID: instance_id,
        },
    )


async def test_settings_username_change_syncs_unique_id(hass: HomeAssistant):
    """Changing the username in settings re-syncs the unique_id (meter:user)
    while instance_id stays put."""
    entry = _entry("M", instance_id=1)  # unique_id "M:user"
    entry.add_to_hass(hass)

    result = await _open_settings(hass, entry)
    with (
        patch(VALIDATE, return_value=_info("M", ["M"])),  # meter unchanged
        patch(CLOSE, return_value=None),
        patch.object(
            hass.config_entries, "async_reload", new_callable=AsyncMock
        ),
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {**USER_INPUT, CONF_USERNAME: "user2"}
        )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_USERNAME] == "user2"
    assert entry.unique_id == "M:user2"  # re-synced
    assert entry.data[CONF_INSTANCE_ID] == 1  # unchanged


async def test_settings_unique_id_collision_refused(hass: HomeAssistant):
    """If the new (meter, username) identity already belongs to another entry,
    the settings step refuses with duplicate_login and changes nothing."""
    entry_a = _entry("M", instance_id=1)  # "M:user"
    entry_a.add_to_hass(hass)
    _other_entry("M", "user2", instance_id=2).add_to_hass(hass)  # owns "M:user2"

    result = await _open_settings(hass, entry_a)
    with (
        patch(VALIDATE, return_value=_info("M", ["M"])),
        patch(CLOSE, return_value=None),
        patch.object(
            hass.config_entries, "async_reload", new_callable=AsyncMock
        ),
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {**USER_INPUT, CONF_USERNAME: "user2"}
        )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"]["base"] == "duplicate_login"
    assert entry_a.unique_id == "M:user"  # unchanged
    assert entry_a.data[CONF_USERNAME] == "user"  # nothing saved


async def test_reauth_syncs_unique_id(hass: HomeAssistant):
    """Reauth with a new username re-syncs the unique_id."""
    entry = _entry("M", instance_id=1)  # "M:user"
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_REAUTH,
            "entry_id": entry.entry_id,
        },
        data=entry.data,
    )
    assert result["step_id"] == "reauth_confirm"
    with (
        patch(VALIDATE, return_value=_info("M", ["M"])),
        patch(CLOSE, return_value=None),
        patch.object(
            hass.config_entries, "async_reload", new_callable=AsyncMock
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "user2", CONF_PASSWORD: "newpw"},
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.unique_id == "M:user2"
    assert entry.data[CONF_USERNAME] == "user2"


async def test_reauth_collision_refused(hass: HomeAssistant):
    """Reauth that would collide with another entry's identity is refused."""
    entry_a = _entry("M", instance_id=1)  # "M:user"
    entry_a.add_to_hass(hass)
    _other_entry("M", "user2", instance_id=2).add_to_hass(hass)  # owns "M:user2"

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_REAUTH,
            "entry_id": entry_a.entry_id,
        },
        data=entry_a.data,
    )
    with (
        patch(VALIDATE, return_value=_info("M", ["M"])),
        patch(CLOSE, return_value=None),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "user2", CONF_PASSWORD: "newpw"},
        )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"]["base"] == "duplicate_login"
    assert entry_a.unique_id == "M:user"  # unchanged


async def _open_export_dates(hass: HomeAssistant, entry: MockConfigEntry):
    """Drive the options export flow to the date-range step."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "export"}
    )
    assert result["step_id"] == "export"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "period": "last_month",
            "download_cms": True,
            "write_csv": False,
            "write_xlsx": False,
        },
    )
    assert result["step_id"] == "export_dates"
    return result


async def test_options_export_rejects_future_day(hass: HomeAssistant):
    # The options flow now runs the same _validate_range as the service path.
    entry = _entry("M", instance_id=1)
    entry.add_to_hass(hass)
    result = await _open_export_dates(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "from_datetime": datetime(2026, 1, 1, 0, 0, 0),
            "to_datetime": datetime(2099, 1, 1, 0, 0, 0),
        },
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"]["base"] == "to_in_future"


async def test_options_export_rejects_too_old(hass: HomeAssistant):
    entry = _entry("M", instance_id=1)
    entry.add_to_hass(hass)
    result = await _open_export_dates(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "from_datetime": datetime(2000, 1, 1, 0, 0, 0),
            "to_datetime": datetime(2026, 5, 1, 0, 0, 0),
        },
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"]["base"] == "from_too_old"


async def test_options_export_shows_links_and_their_expiry(hass: HomeAssistant):
    """Popup and notification both say until when the download links work."""
    await hass.config.async_set_time_zone("Europe/Berlin")
    entry = _entry("M", instance_id=1)
    entry.add_to_hass(hass)
    entry.runtime_data = object()  # only handed through to run_export
    result = await _open_export_dates(hass, entry)
    run = AsyncMock(
        return_value={
            "files": {
                "cms": "http://ha.local/api/smgw_han/export/t/x.cms?authSig=s"
            },
            "files_valid_until": "2026-05-02T14:37:59+02:00",
            "reading_count": 5,
            "daily_summary": [],
        }
    )
    notify = "custom_components.smgw_han.config_flow.persistent_notification.async_create"
    with (
        patch("custom_components.smgw_han.config_flow.run_export", run),
        patch(notify) as mock_notify,
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "from_datetime": datetime(2026, 5, 1, 0, 0, 0),
                "to_datetime": datetime(2026, 5, 2, 0, 0, 0),
            },
        )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "export_done"
    assert result["description_placeholders"]["expires"] == "14:37"
    assert 'target="_blank">CMS</a>' in result["description_placeholders"]["links"]
    assert "Die Links sind bis 14:37 Uhr gültig." in mock_notify.call_args.args[1]


# ---------------------------------------------------------------------------
# Tariff-zone parsing / validation
# ---------------------------------------------------------------------------


def test_parse_tariff_zones_go():
    assert _parse_tariff_zones(["00:00 Go", "05:00 Standard"]) == [
        {ZONE_TIME: "00:00", ZONE_NAME: "Go"},
        {ZONE_TIME: "05:00", ZONE_NAME: "Standard"},
    ]


def test_parse_tariff_zones_heat_and_normalization():
    # Single-digit hours and surrounding whitespace are normalized; zone
    # names may contain blanks and may repeat (grouped zones).
    parsed = _parse_tariff_zones(
        [
            "0:00 Standard",
            "  02:00  Niedrig ",
            "6:00 Standard",
            "12:00 Niedrig",
            "16:00 Standard",
            "18:00 Hoch Tarif",
            "21:00 Standard",
        ]
    )
    assert parsed[0] == {ZONE_TIME: "00:00", ZONE_NAME: "Standard"}
    assert parsed[1] == {ZONE_TIME: "02:00", ZONE_NAME: "Niedrig"}
    assert parsed[5] == {ZONE_TIME: "18:00", ZONE_NAME: "Hoch Tarif"}


def test_parse_tariff_zones_accepts_a_single_zone():
    # One price around the clock: one zone for the whole day, no switch point.
    assert _parse_tariff_zones(["00:00 Standard"]) == [
        {ZONE_TIME: "00:00", ZONE_NAME: "Standard"}
    ]


@pytest.mark.parametrize(
    ("entries", "error_key"),
    [
        ([], "zone_too_few"),
        (["05:00 Nur eine Zone"], "zone_first_not_midnight"),
        (["00:00 A", "5 Uhr B"], "invalid_zone_entry"),
        (["00:00 A", "25:00 B"], "invalid_zone_entry"),
        (["00:00 A", "05:00"], "invalid_zone_entry"),
        (["01:00 A", "05:00 B"], "zone_first_not_midnight"),
        (["00:00 A", "06:00 B", "05:00 C"], "zone_times_not_ascending"),
        (["00:00 A", "05:00 B", "05:00 C"], "zone_times_not_ascending"),
        (["00:00 A", "05:10 B"], "zone_minute_grid"),
    ],
)
def test_parse_tariff_zones_rejects(entries, error_key):
    with pytest.raises(ZoneDefinitionError) as ei:
        _parse_tariff_zones(entries)
    assert ei.value.error_key == error_key


async def test_user_flow_invalid_zones_shows_field_error(hass: HomeAssistant):
    # A malformed zone list fails locally — the SMGW is never contacted.
    with patch(VALIDATE) as mock_validate:
        result = await _start_user_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {**USER_INPUT, CONF_TARIFF_ZONES: ["05:00 Standard"]},
        )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"][CONF_TARIFF_ZONES] == "zone_first_not_midnight"
    assert not mock_validate.called


async def test_settings_invalid_zones_shows_field_error(hass: HomeAssistant):
    entry = _entry("M", instance_id=1)
    entry.add_to_hass(hass)

    result = await _open_settings(hass, entry)
    with patch(VALIDATE) as mock_validate:
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {**USER_INPUT, CONF_TARIFF_ZONES: ["00:00 A", "05:10 B"]},
        )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"][CONF_TARIFF_ZONES] == "zone_minute_grid"
    assert not mock_validate.called
    assert entry.data[CONF_TARIFF_ZONES] == GO_ZONES_STORED  # nothing saved


async def test_settings_stores_parsed_zones(hass: HomeAssistant):
    entry = _entry("M", instance_id=1)
    entry.add_to_hass(hass)

    heat_entries = [
        "00:00 Standard",
        "02:00 Niedrig",
        "06:00 Standard",
        "12:00 Niedrig",
        "16:00 Standard",
        "18:00 Hoch",
        "21:00 Standard",
    ]
    result = await _open_settings(hass, entry)
    with (
        patch(VALIDATE, return_value=_info("M", ["M"])),
        patch(CLOSE, return_value=None),
        patch.object(
            hass.config_entries, "async_reload", new_callable=AsyncMock
        ),
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {**USER_INPUT, CONF_TARIFF_ZONES: heat_entries},
        )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_TARIFF_ZONES] == [
        {ZONE_TIME: "00:00", ZONE_NAME: "Standard"},
        {ZONE_TIME: "02:00", ZONE_NAME: "Niedrig"},
        {ZONE_TIME: "06:00", ZONE_NAME: "Standard"},
        {ZONE_TIME: "12:00", ZONE_NAME: "Niedrig"},
        {ZONE_TIME: "16:00", ZONE_NAME: "Standard"},
        {ZONE_TIME: "18:00", ZONE_NAME: "Hoch"},
        {ZONE_TIME: "21:00", ZONE_NAME: "Standard"},
    ]


async def test_settings_stores_a_single_zone(hass: HomeAssistant):
    # Deleting the other entries in the settings form is enough: the remaining
    # 00:00 entry is stored as it stands.
    entry = _entry("M", instance_id=1)
    entry.add_to_hass(hass)

    result = await _open_settings(hass, entry)
    with (
        patch(VALIDATE, return_value=_info("M", ["M"])),
        patch(CLOSE, return_value=None),
        patch.object(
            hass.config_entries, "async_reload", new_callable=AsyncMock
        ),
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {**USER_INPUT, CONF_TARIFF_ZONES: ["00:00 Standard"]},
        )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_TARIFF_ZONES] == [
        {ZONE_TIME: "00:00", ZONE_NAME: "Standard"},
    ]


# ---------------------------------------------------------------------------
# Config-entry migration v1 -> v2
# ---------------------------------------------------------------------------


async def test_migrate_entry_v1_builds_zones_from_switch_time(
    hass: HomeAssistant,
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="M:user",
        version=1,
        data={
            CONF_URL: URL,
            CONF_USERNAME: "user",
            CONF_PASSWORD: "pw",
            CONF_METER_ID: "M",
            CONF_INSTANCE_ID: 1,
            CONF_TARIFF_SWITCH_HOUR: 7,
            CONF_TARIFF_SWITCH_MINUTE: 30,
            CONF_UPDATE_TIME: "00:15:00",
        },
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True

    assert entry.version == 2
    # Fallback names reproduce the pre-3.0 entity display names.
    assert entry.data[CONF_TARIFF_ZONES] == [
        {ZONE_TIME: "00:00", ZONE_NAME: "Zeitfenster 1"},
        {ZONE_TIME: "07:30", ZONE_NAME: "Zeitfenster 2"},
    ]
    assert CONF_TARIFF_SWITCH_HOUR not in entry.data
    assert CONF_TARIFF_SWITCH_MINUTE not in entry.data
    # Everything else is untouched.
    assert entry.data[CONF_METER_ID] == "M"
    assert entry.data[CONF_INSTANCE_ID] == 1


async def test_migrate_entry_v1_without_switch_time_uses_default(
    hass: HomeAssistant,
):
    # Very old entries may lack the switch-time keys entirely -> default 05:00.
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="M:user",
        version=1,
        data={
            CONF_URL: URL,
            CONF_USERNAME: "user",
            CONF_PASSWORD: "pw",
            CONF_METER_ID: "M",
        },
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True
    assert entry.version == 2
    assert entry.data[CONF_TARIFF_ZONES] == [
        {ZONE_TIME: "00:00", ZONE_NAME: "Zeitfenster 1"},
        {ZONE_TIME: "05:00", ZONE_NAME: "Zeitfenster 2"},
    ]


async def test_migrate_entry_v1_midnight_switch_documented_degenerate(
    hass: HomeAssistant,
):
    # Legacy switch time 00:00 (always meant "slot 1 = 0") migrates to two
    # zones with the same 00:00 boundary. That is deliberately degenerate:
    # the calculation reproduces the v2 behaviour (covered by
    # test_degenerate_midnight_switch_computes_like_v2); only a later manual
    # edit in the settings form forces the user to enter a sane definition.
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="M:user",
        version=1,
        data={
            CONF_URL: URL,
            CONF_USERNAME: "user",
            CONF_PASSWORD: "pw",
            CONF_METER_ID: "M",
            CONF_TARIFF_SWITCH_HOUR: 0,
            CONF_TARIFF_SWITCH_MINUTE: 0,
        },
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is True
    assert entry.version == 2
    assert entry.data[CONF_TARIFF_ZONES] == [
        {ZONE_TIME: "00:00", ZONE_NAME: "Zeitfenster 1"},
        {ZONE_TIME: "00:00", ZONE_NAME: "Zeitfenster 2"},
    ]


async def test_migrate_entry_v2_is_noop(hass: HomeAssistant):
    entry = _entry("M", instance_id=1)
    entry.add_to_hass(hass)
    before = dict(entry.data)

    assert await async_migrate_entry(hass, entry) is True
    assert entry.version == 2
    assert dict(entry.data) == before


# --------------------------------------------------------------------------
# Tariff templates (v3.1.0)
#
# A template only PREFILLS the editable zone field — it is never stored
# without the user submitting the form. These tests pin both halves: the
# prefill reaches the form, and an edited value still wins.
# --------------------------------------------------------------------------

HEAT_ZONES_STORED = [
    {ZONE_TIME: "00:00", ZONE_NAME: "Standard"},
    {ZONE_TIME: "02:00", ZONE_NAME: "Niedrig"},
    {ZONE_TIME: "06:00", ZONE_NAME: "Standard"},
    {ZONE_TIME: "12:00", ZONE_NAME: "Niedrig"},
    {ZONE_TIME: "16:00", ZONE_NAME: "Standard"},
    {ZONE_TIME: "18:00", ZONE_NAME: "Hoch"},
    {ZONE_TIME: "21:00", ZONE_NAME: "Standard"},
]


def _zone_default(result) -> list[str]:
    """Read the tariff-zone default out of a shown form's schema."""
    for key in result["data_schema"].schema:
        if key == CONF_TARIFF_ZONES:
            return key.default()
    raise AssertionError("tariff zones not in schema")


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("tariff_go", ["00:00 Go", "05:00 Standard"]),
        (
            "tariff_heat",
            [
                "00:00 Standard",
                "02:00 Niedrig",
                "06:00 Standard",
                "12:00 Niedrig",
                "16:00 Standard",
                "18:00 Hoch",
                "21:00 Standard",
            ],
        ),
        ("tariff_flat", ["00:00 Standard"]),
        ("tariff_custom", ["00:00 Zeitfenster 1", "05:00 Zeitfenster 2"]),
    ],
    ids=["go", "heat", "flat", "custom"],
)
async def test_setup_template_prefills_zone_field(
    hass: HomeAssistant, template, expected
):
    result = await _start_user_flow(hass, template)
    assert _zone_default(result) == expected


async def test_setup_heat_template_creates_three_zone_entry(
    hass: HomeAssistant,
):
    """Submitting the Heat prefill unchanged stores all seven switch points."""
    with (
        patch(VALIDATE, return_value=_info("1lgz0072999211", ["1lgz0072999211"])),
        patch(CLOSE, return_value=None),
        patch(SETUP_ENTRY, return_value=True),
    ):
        result = await _start_user_flow(hass, "tariff_heat")
        submitted = {**USER_INPUT, CONF_TARIFF_ZONES: _zone_default(result)}
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], submitted
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_TARIFF_ZONES] == HEAT_ZONES_STORED
    # Seven windows collapse into three distinct zone names.
    names = [z[ZONE_NAME] for z in result["data"][CONF_TARIFF_ZONES]]
    assert dict.fromkeys(names) == dict.fromkeys(
        ["Standard", "Niedrig", "Hoch"]
    )


async def test_setup_flat_template_creates_single_zone_entry(
    hass: HomeAssistant,
):
    """Submitting the single-rate prefill unchanged stores exactly one zone."""
    with (
        patch(VALIDATE, return_value=_info("1lgz0072999211", ["1lgz0072999211"])),
        patch(CLOSE, return_value=None),
        patch(SETUP_ENTRY, return_value=True),
    ):
        result = await _start_user_flow(hass, "tariff_flat")
        submitted = {**USER_INPUT, CONF_TARIFF_ZONES: _zone_default(result)}
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], submitted
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_TARIFF_ZONES] == [
        {ZONE_TIME: "00:00", ZONE_NAME: "Standard"},
    ]


async def test_setup_template_is_only_a_suggestion(hass: HomeAssistant):
    """Picking Heat but submitting own zones stores the user's zones."""
    with (
        patch(VALIDATE, return_value=_info("1lgz0072999211", ["1lgz0072999211"])),
        patch(CLOSE, return_value=None),
        patch(SETUP_ENTRY, return_value=True),
    ):
        result = await _start_user_flow(hass, "tariff_heat")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], dict(USER_INPUT)  # carries the Go zones
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_TARIFF_ZONES] == GO_ZONES_STORED


async def test_options_template_prefills_but_does_not_save(
    hass: HomeAssistant,
):
    """The options template menu prefills the settings form only.

    Until the form is submitted the stored zones must stay untouched.
    """
    entry = _entry("1lgz0072999211")
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "tariff_template"}
    )
    assert result["type"] == FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "tariff_heat"}
    )

    assert result["step_id"] == "settings"
    assert _zone_default(result)[1] == "02:00 Niedrig"
    # Nothing saved yet — the entry still holds its original zones.
    assert entry.data[CONF_TARIFF_ZONES] == [dict(z) for z in GO_ZONES_STORED]


async def test_options_menu_offers_the_flat_template(hass: HomeAssistant):
    """The options template menu reaches the single-rate prefill too."""
    entry = _entry("1lgz0072999211")
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "tariff_template"}
    )
    assert "tariff_flat" in result["menu_options"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "tariff_flat"}
    )

    assert result["step_id"] == "settings"
    assert _zone_default(result) == ["00:00 Standard"]
    assert entry.data[CONF_TARIFF_ZONES] == [dict(z) for z in GO_ZONES_STORED]


async def test_returning_to_menu_drops_a_picked_template(hass: HomeAssistant):
    """Re-entering the top menu must clear a previously picked template.

    Asserted on the handler: the flow API cannot express "go back to the
    menu" (a shown form only accepts its own schema), so whether the frontend
    offers that navigation is version-dependent. The guard is defensive
    precisely for that reason — without it a leftover template would overlay
    the stored zones in the plain "settings" step.
    """
    entry = _entry("M", **{CONF_DEVICE_NAME: "Zweitgeraet"})
    entry.add_to_hass(hass)

    flow = SmgwOptionsFlow()
    # Wire the flow the way the flow manager does. The menu names the device
    # it acts on, and OptionsFlow.config_entry resolves that through
    # hass + handler — not through an attribute on the flow.
    flow.hass = hass
    flow.handler = entry.entry_id
    flow._template_zones = TARIFF_TEMPLATES[TARIFF_TEMPLATE_HEAT]

    result = await flow.async_step_init()

    assert flow._template_zones is None
    assert result["description_placeholders"]["device"] == "Zweitgeraet"


# ----------------------------------------------------------------------
# Scheduled tariff-zone change (options flow)
# ----------------------------------------------------------------------

M3_ENTRIES = ["00:00 NT", "05:45 ST", "17:00 HT", "19:30 ST", "23:45 NT"]
M3_2027_ENTRIES = ["00:00 NT", "06:00 ST", "16:30 HT", "20:00 ST", "23:30 NT"]


async def _open_schedule(hass: HomeAssistant, entry: MockConfigEntry):
    """Open the options flow and navigate to the 'schedule_zones' step."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "schedule_zones"}
    )
    assert result["step_id"] == "schedule_zones"
    return result


async def test_schedule_zones_stores_a_dated_change(hass: HomeAssistant):
    """The scheduled layout is recorded without touching the active one."""
    entry = _entry("M")
    entry.add_to_hass(hass)

    with (
        freeze_time("2026-09-15 12:00:00"),
        patch.object(
            hass.config_entries, "async_reload", new_callable=AsyncMock
        ),
    ):
        result = await _open_schedule(hass, entry)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_SCHEDULE_VALID_FROM: "2027-01-01",
                CONF_TARIFF_ZONES: M3_2027_ENTRIES,
            },
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    schedule = entry.data[CONF_ZONE_SCHEDULE]
    # The baseline preserves what was active, so old days keep their layout
    # after the change is promoted.
    assert [item["valid_from"] for item in schedule] == [None, "2027-01-01"]
    assert schedule[0]["zones"] == GO_ZONES_STORED
    assert [z[ZONE_NAME] for z in schedule[1]["zones"]] == [
        "NT", "ST", "HT", "ST", "NT",
    ]
    # Nothing switches before the date.
    assert entry.data[CONF_TARIFF_ZONES] == GO_ZONES_STORED


async def test_schedule_zones_carries_dated_weekend_rules(hass: HomeAssistant):
    """Saturday/Sunday/holiday rules are entered in the extra step, dated."""
    entry = _entry("M")
    entry.add_to_hass(hass)

    with (
        freeze_time("2026-09-15 12:00:00"),
        patch.object(
            hass.config_entries, "async_reload", new_callable=AsyncMock
        ),
    ):
        result = await _open_schedule(hass, entry)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_SCHEDULE_VALID_FROM: "2027-01-01",
                CONF_TARIFF_ZONES: M3_2027_ENTRIES,
                CONF_WEEKEND_OVERRIDE: True,
            },
        )
        assert result["step_id"] == "day_rules"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_TARIFF_ZONES_SATURDAY: [],
                CONF_TARIFF_ZONES_SUNDAY: ["00:00 NT"],
                CONF_HOLIDAYS: "by",
            },
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    schedule = entry.data[CONF_ZONE_SCHEDULE]
    assert schedule[1]["sunday"] == [{"time": "00:00", "name": "NT"}]
    assert schedule[1]["holidays"] == "by"
    # The active rules stay untouched until the date.
    assert entry.data.get(CONF_HOLIDAYS, "off") == "off"


async def test_schedule_zones_rejects_a_past_date(hass: HomeAssistant):
    """Backdating would silently re-split days that are already recorded."""
    entry = _entry("M")
    entry.add_to_hass(hass)

    with freeze_time("2026-09-15 12:00:00"):
        result = await _open_schedule(hass, entry)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_SCHEDULE_VALID_FROM: "2026-01-01",
                CONF_TARIFF_ZONES: M3_ENTRIES,
            },
        )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"][CONF_SCHEDULE_VALID_FROM] == (
        "schedule_date_not_future"
    )
    assert CONF_ZONE_SCHEDULE not in entry.data


async def test_schedule_zones_validates_the_zone_entries(hass: HomeAssistant):
    """The same field-level validation as every other zone input."""
    entry = _entry("M")
    entry.add_to_hass(hass)

    with freeze_time("2026-09-15 12:00:00"):
        result = await _open_schedule(hass, entry)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_SCHEDULE_VALID_FROM: "2027-01-01",
                # 05:50 is off the SMGW's 15-minute grid.
                CONF_TARIFF_ZONES: ["00:00 NT", "05:50 ST"],
            },
        )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"][CONF_TARIFF_ZONES] == "zone_minute_grid"
    assert CONF_ZONE_SCHEDULE not in entry.data


async def test_schedule_zones_discards_a_pending_change(hass: HomeAssistant):
    """Discarding restores exactly the state before anything was scheduled."""
    entry = _entry(
        "M",
        **{
            CONF_ZONE_SCHEDULE: [
                {"valid_from": None, "zones": GO_ZONES_STORED},
                {
                    "valid_from": "2027-01-01",
                    "zones": [
                        {ZONE_TIME: "00:00", ZONE_NAME: "NT"},
                        {ZONE_TIME: "06:00", ZONE_NAME: "ST"},
                    ],
                },
            ]
        },
    )
    entry.add_to_hass(hass)

    with (
        freeze_time("2026-09-15 12:00:00"),
        patch.object(
            hass.config_entries, "async_reload", new_callable=AsyncMock
        ),
    ):
        result = await _open_schedule(hass, entry)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_SCHEDULE_VALID_FROM: "2027-01-01",
                CONF_TARIFF_ZONES: M3_2027_ENTRIES,
                CONF_SCHEDULE_DISCARD: True,
            },
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert CONF_ZONE_SCHEDULE not in entry.data
    assert entry.data[CONF_TARIFF_ZONES] == GO_ZONES_STORED


async def test_options_menu_names_the_device_it_acts_on(hass: HomeAssistant):
    """The menu configures THIS entry, and nothing in the labels said so.

    The tariff-template submenu is reachable from here and from the setup
    flow and does opposite things in the two places (rewrite these zones vs.
    create a new entry), so the menu has to name its subject.
    """
    entry = _entry("M", **{CONF_DEVICE_NAME: "Octopus SMGW"})
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == FlowResultType.MENU
    assert result["description_placeholders"]["device"] == "Octopus SMGW"


async def test_options_menu_falls_back_to_the_entry_title(hass: HomeAssistant):
    """Without a device name the entry title still identifies the entry."""
    entry = _entry("M")
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["description_placeholders"]["device"] == entry.title


def _field_default(result, name):
    for key in result["data_schema"].schema:
        if key == name:
            if callable(key.default):
                return key.default()
            # Optional fields only *suggest* their stored value (an emptied
            # field must stay empty), so look there as well.
            return (key.description or {}).get("suggested_value")
    raise AssertionError(f"{name} not in schema")


async def test_setup_weekend_template_prefills_checkbox_not_fields(
    hass: HomeAssistant,
):
    result = await _start_user_flow(hass, "tariff_weekend")
    assert _zone_default(result) == ["00:00 NT", "06:00 HT", "22:00 NT"]
    # The weekend fields are NOT in the main form, only the checkbox is.
    names = {str(k) for k in result["data_schema"].schema}
    assert CONF_TARIFF_ZONES_SATURDAY not in names
    assert CONF_TARIFF_ZONES_SUNDAY not in names
    assert CONF_HOLIDAYS not in names
    assert _field_default(result, CONF_WEEKEND_OVERRIDE) is True


async def test_setup_weekend_opens_extra_step_and_stores_rules(
    hass: HomeAssistant,
):
    with (
        patch(VALIDATE, return_value=_info("1lgz0072999211", ["1lgz0072999211"])),
        patch(CLOSE, return_value=None),
        patch(SETUP_ENTRY, return_value=True),
    ):
        result = await _start_user_flow(hass, "tariff_weekend")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                **USER_INPUT,
                CONF_TARIFF_ZONES: _zone_default(result),
                CONF_WEEKEND_OVERRIDE: True,
            },
        )
        assert result["type"] == FlowResultType.FORM
        assert result["step_id"] == "day_rules"
        # Prefilled from the template's example times.
        assert _field_default(result, CONF_TARIFF_ZONES_SUNDAY) == ["00:00 NT"]
        assert _field_default(result, CONF_HOLIDAYS) == "off"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_TARIFF_ZONES_SATURDAY: _field_default(
                    result, CONF_TARIFF_ZONES_SATURDAY
                ),
                CONF_TARIFF_ZONES_SUNDAY: ["00:00 NT"],
                CONF_HOLIDAYS: "by",
            },
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert data[CONF_TARIFF_ZONES_SUNDAY] == [{"time": "00:00", "name": "NT"}]
    assert len(data[CONF_TARIFF_ZONES_SATURDAY]) == 3
    assert data[CONF_HOLIDAYS] == "by"
    assert CONF_WEEKEND_OVERRIDE not in data


async def test_setup_unticked_checkbox_stores_explicit_no_rules(
    hass: HomeAssistant,
):
    with (
        patch(VALIDATE, return_value=_info("1lgz0072999211", ["1lgz0072999211"])),
        patch(CLOSE, return_value=None),
        patch(SETUP_ENTRY, return_value=True),
    ):
        result = await _start_user_flow(hass, "tariff_weekend")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                **USER_INPUT,
                CONF_TARIFF_ZONES: _zone_default(result),
                CONF_WEEKEND_OVERRIDE: False,
            },
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_TARIFF_ZONES_SATURDAY] == []
    assert result["data"][CONF_TARIFF_ZONES_SUNDAY] == []
    assert result["data"][CONF_HOLIDAYS] == "off"


async def test_setup_without_overrides_accepts_empty_fields(
    hass: HomeAssistant,
):
    """Existing setups (Go etc.) keep working: overrides are optional."""
    with (
        patch(VALIDATE, return_value=_info("1lgz0072999211", ["1lgz0072999211"])),
        patch(CLOSE, return_value=None),
        patch(SETUP_ENTRY, return_value=True),
    ):
        result = await _start_user_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], dict(USER_INPUT)
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_TARIFF_ZONES_SATURDAY] == []
    assert result["data"][CONF_TARIFF_ZONES_SUNDAY] == []


async def test_setup_rejects_malformed_saturday_zones(hass: HomeAssistant):
    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**USER_INPUT, CONF_WEEKEND_OVERRIDE: True}
    )
    assert result["step_id"] == "day_rules"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_TARIFF_ZONES_SATURDAY: ["06:00 NT"],
            CONF_TARIFF_ZONES_SUNDAY: [],
            CONF_HOLIDAYS: "off",
        },
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "day_rules"
    assert CONF_TARIFF_ZONES_SATURDAY in result["errors"]


async def test_options_weekend_template_prefills_but_does_not_save(
    hass: HomeAssistant,
):
    entry = _entry("1lgz0072999211")
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "tariff_template"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "tariff_weekend"}
    )
    assert result["step_id"] == "settings"
    assert _field_default(result, CONF_WEEKEND_OVERRIDE) is True
    assert CONF_TARIFF_ZONES_SUNDAY not in entry.data


async def test_options_settings_weekend_rules_saved_through_extra_step(
    hass: HomeAssistant,
):
    entry = _entry("1lgz0072999211")
    entry.add_to_hass(hass)
    with (
        patch(VALIDATE, return_value=_info("1lgz0072999211", ["1lgz0072999211"])),
        patch(CLOSE, return_value=None),
        patch(SETUP_ENTRY, return_value=True),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "settings"}
        )
        assert _field_default(result, CONF_WEEKEND_OVERRIDE) is False
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_URL: entry.data[CONF_URL],
                CONF_USERNAME: entry.data[CONF_USERNAME],
                CONF_PASSWORD: entry.data[CONF_PASSWORD],
                CONF_TARIFF_ZONES: ["00:00 NT", "06:00 HT"],
                CONF_UPDATE_TIME: "00:15:00",
                CONF_WEEKEND_OVERRIDE: True,
            },
        )
        assert result["step_id"] == "day_rules"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_TARIFF_ZONES_SATURDAY: [],
                CONF_TARIFF_ZONES_SUNDAY: ["00:00 NT"],
                CONF_HOLIDAYS: "national",
            },
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_TARIFF_ZONES_SUNDAY] == [{"time": "00:00", "name": "NT"}]
    assert entry.data[CONF_HOLIDAYS] == "national"


async def test_options_emptied_saturday_list_is_really_cleared(
    hass: HomeAssistant,
):
    """The frontend OMITS an emptied field; the old zones must not return."""
    entry = _entry(
        "1lgz0072999211",
        **{
            CONF_TARIFF_ZONES_SATURDAY: [
                {"time": "00:00", "name": "NT"},
                {"time": "06:00", "name": "HT"},
                {"time": "13:00", "name": "NT"},
            ],
            CONF_TARIFF_ZONES_SUNDAY: [{"time": "00:00", "name": "NT"}],
            CONF_HOLIDAYS: "national",
        },
    )
    entry.add_to_hass(hass)
    with (
        patch(VALIDATE, return_value=_info("1lgz0072999211", ["1lgz0072999211"])),
        patch(CLOSE, return_value=None),
        patch(SETUP_ENTRY, return_value=True),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "settings"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_URL: entry.data[CONF_URL],
                CONF_USERNAME: entry.data[CONF_USERNAME],
                CONF_PASSWORD: entry.data[CONF_PASSWORD],
                CONF_TARIFF_ZONES: ["00:00 NT", "06:00 HT", "22:00 NT"],
                CONF_UPDATE_TIME: "00:15:00",
                CONF_WEEKEND_OVERRIDE: True,
            },
        )
        assert result["step_id"] == "day_rules"
        # The form suggests the stored values ...
        assert len(_field_default(result, CONF_TARIFF_ZONES_SATURDAY)) == 3
        # ... and the user deletes the Saturday zones and the holiday choice:
        # the frontend then sends neither key.
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {CONF_TARIFF_ZONES_SUNDAY: ["00:00 NT"]},
        )
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_TARIFF_ZONES_SATURDAY] == []
    assert entry.data[CONF_TARIFF_ZONES_SUNDAY] == [{"time": "00:00", "name": "NT"}]
    assert entry.data[CONF_HOLIDAYS] == "off"


async def test_setup_error_keeps_weekend_checkbox_ticked(hass: HomeAssistant):
    result = await _start_user_flow(hass, "tariff_weekend")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {**USER_INPUT, CONF_TARIFF_ZONES: ["00:00 NT", "05:10 HT"],
         CONF_WEEKEND_OVERRIDE: True},
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "credentials"
    assert CONF_TARIFF_ZONES in result["errors"]
    assert _field_default(result, CONF_WEEKEND_OVERRIDE) is True


async def test_old_style_pending_change_prefills_inherited_rules(
    hass: HomeAssistant,
):
    sat = [{"time": "00:00", "name": "NT"}, {"time": "06:00", "name": "HT"}]
    entry = _entry(
        "M",
        **{
            CONF_TARIFF_ZONES_SATURDAY: sat,
            CONF_HOLIDAYS: "national",
            CONF_ZONE_SCHEDULE: [
                {"valid_from": None, "zones": GO_ZONES_STORED},
                {"valid_from": "2027-01-01", "zones": GO_ZONES_STORED},
            ],
        },
    )
    entry.add_to_hass(hass)
    with freeze_time("2026-09-15 12:00:00"):
        result = await _open_schedule(hass, entry)
        assert _field_default(result, CONF_WEEKEND_OVERRIDE) is True
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_SCHEDULE_VALID_FROM: "2027-01-01",
                CONF_TARIFF_ZONES: M3_2027_ENTRIES,
                CONF_WEEKEND_OVERRIDE: True,
            },
        )
        assert _field_default(result, CONF_HOLIDAYS) == "national"
        assert _field_default(result, CONF_TARIFF_ZONES_SATURDAY) == [
            "00:00 NT", "06:00 HT",
        ]


async def test_settings_edit_with_schedule_is_recorded_in_schedule(
    hass: HomeAssistant,
):
    entry = _entry(
        "M",
        **{
            CONF_TARIFF_ZONES_SATURDAY: [],
            CONF_TARIFF_ZONES_SUNDAY: [],
            CONF_HOLIDAYS: "off",
            CONF_ZONE_SCHEDULE: [
                {"valid_from": None, "zones": GO_ZONES_STORED,
                 "saturday": [], "sunday": [], "holidays": "off"},
                {"valid_from": "2027-01-01", "zones": GO_ZONES_STORED,
                 "saturday": [], "sunday": [], "holidays": "off"},
            ],
        },
    )
    entry.add_to_hass(hass)
    with (
        freeze_time("2026-09-15 12:00:00"),
        patch(VALIDATE, return_value=_info("M", ["M"])),
        patch(CLOSE, return_value=None),
        patch(SETUP_ENTRY, return_value=True),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "settings"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_URL: URL, CONF_USERNAME: "user", CONF_PASSWORD: "pw",
                CONF_TARIFF_ZONES: ["00:00 NT", "06:00 HT"],
                CONF_UPDATE_TIME: "00:15:00",
                CONF_WEEKEND_OVERRIDE: True,
            },
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {CONF_TARIFF_ZONES_SATURDAY: [], CONF_TARIFF_ZONES_SUNDAY: ["00:00 NT"],
             CONF_HOLIDAYS: "by"},
        )
        await hass.async_block_till_done()
    schedule = entry.data[CONF_ZONE_SCHEDULE]
    assert [s["valid_from"] for s in schedule] == [None, "2026-09-15", "2027-01-01"]
    assert schedule[1]["holidays"] == "by"
    assert schedule[0]["holidays"] == "off"  # earlier days keep their rules


async def test_setup_holiday_selection_needs_sunday_zones(hass: HomeAssistant):
    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**USER_INPUT, CONF_WEEKEND_OVERRIDE: True}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_TARIFF_ZONES_SATURDAY: ["00:00 NT", "13:00 HT"],
            CONF_TARIFF_ZONES_SUNDAY: [],
            CONF_HOLIDAYS: "by",
        },
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "day_rules"
    assert result["errors"] == {CONF_HOLIDAYS: "holidays_need_sunday"}


async def test_options_holiday_selection_needs_sunday_zones(hass: HomeAssistant):
    entry = _entry("1lgz0072999211")
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_URL: entry.data[CONF_URL],
            CONF_USERNAME: entry.data[CONF_USERNAME],
            CONF_PASSWORD: entry.data[CONF_PASSWORD],
            CONF_TARIFF_ZONES: ["00:00 NT", "06:00 HT", "22:00 NT"],
            CONF_UPDATE_TIME: "00:15:00",
            CONF_WEEKEND_OVERRIDE: True,
        },
    )
    assert result["step_id"] == "day_rules"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_HOLIDAYS: "national"}
    )
    assert result["step_id"] == "day_rules"
    assert result["errors"] == {CONF_HOLIDAYS: "holidays_need_sunday"}


async def test_options_flat_template_removes_weekend_rules(hass: HomeAssistant):
    """The single-rate template means one zone on every day."""
    entry = _entry(
        "1lgz0072999211",
        **{
            CONF_TARIFF_ZONES_SUNDAY: [{"time": "00:00", "name": "NT"}],
            CONF_HOLIDAYS: "national",
        },
    )
    entry.add_to_hass(hass)
    with (
        patch(VALIDATE, return_value=_info("1lgz0072999211", ["1lgz0072999211"])),
        patch(CLOSE, return_value=None),
        patch(SETUP_ENTRY, return_value=True),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "tariff_template"}
        )
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "tariff_flat"}
        )
        assert _zone_default(result) == ["00:00 Standard"]
        assert _field_default(result, CONF_WEEKEND_OVERRIDE) is False
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_URL: entry.data[CONF_URL],
                CONF_USERNAME: entry.data[CONF_USERNAME],
                CONF_PASSWORD: entry.data[CONF_PASSWORD],
                CONF_TARIFF_ZONES: ["00:00 Standard"],
                CONF_UPDATE_TIME: "00:15:00",
                CONF_WEEKEND_OVERRIDE: False,
            },
        )
        await hass.async_block_till_done()
    assert entry.data[CONF_TARIFF_ZONES] == [{"time": "00:00", "name": "Standard"}]
    assert entry.data[CONF_TARIFF_ZONES_SUNDAY] == []
    assert entry.data[CONF_HOLIDAYS] == "off"
