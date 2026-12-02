"""VT hours: exact hourly prices, confirmed by the register readings (#54)."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.recorder.statistics import (
    StatisticMeanType,
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.ssd_ims import async_setup_entry
from custom_components.ssd_ims.const import (
    CONF_POD_NAME_MAPPING,
    CONF_POINT_OF_DELIVERY,
    CONF_PRICE_NT,
    CONF_PRICE_NT_ENTITY,
    CONF_PRICE_VT,
    CONF_PRICE_VT_ENTITY,
    CONF_VT_HOURS,
    DOMAIN,
    SSD_D5_VT_HOURS,
)
from custom_components.ssd_ims.coordinator import RegisterPeriod, SsdImsDataCoordinator
from custom_components.ssd_ims.diagnostics import async_get_config_entry_diagnostics
from custom_components.ssd_ims.helpers import parse_vt_hours
from custom_components.ssd_ims.models import RegistryReading

# recorder_mock must come before enable_custom_integrations (see
# test_config_flow.py).
pytestmark = pytest.mark.usefixtures("recorder_mock", "enable_custom_integrations")

POD_ID = "99XXX1234560000G"
D5 = parse_vt_hours(SSD_D5_VT_HOURS)
verdicts = SsdImsDataCoordinator._vt_hours_verdicts
uses_vt_hours = SsdImsDataCoordinator._uses_vt_hours


@pytest.mark.parametrize(
    ("text", "hours"),
    [
        ("", set()),
        (SSD_D5_VT_HOURS, {0, 1, 10, 15}),
        ("22:00-06:00", {22, 23, 0, 1, 2, 3, 4, 5}),
        ("20:00-24:00; 06:00-07:00", {20, 21, 22, 23, 6}),
    ],
)
def test_parse_vt_hours(text, hours):
    assert parse_vt_hours(text) == hours


@pytest.mark.parametrize(
    "text", ["10:30-11:00", "10:00", "10:00-10:00", "24:00-02:00", "a-b", "1-2-3"]
)
def test_parse_vt_hours_rejects(text):
    with pytest.raises(ValueError):
        parse_vt_hours(text)


def _day_hours(day_start_utc, kwh_by_local_hour, hours=24):
    """Hourly (UTC start, kWh) rows of a day, kWh chosen by the hour index."""
    return [
        (day_start_utc + timedelta(hours=i), kwh_by_local_hour(i)) for i in range(hours)
    ]


# 1 Nov 2026 00:00 CET is 31 Oct 23:00 UTC; a day of 1 kWh per hour, with 4
# of its 24 hours in the D5 VT hours.
NOV1 = datetime(2026, 10, 31, 23, tzinfo=UTC)
DAY = RegisterPeriod(NOV1, NOV1 + timedelta(days=1), 4 / 24, 4.0, 24.0)
FLAT = _day_hours(NOV1, lambda _: 1.0)


class TestVerdicts:
    def test_matching_hours_are_confirmed(self):
        assert verdicts([DAY], FLAT, D5) == [True]

    def test_wrong_hours_are_contradicted(self):
        assert verdicts([DAY], FLAT, parse_vt_hours("06:00-08:00")) == [False]

    def test_missing_hours_cant_be_checked(self):
        assert verdicts([DAY], FLAT[:20], D5) == [None]

    def test_no_hours_checks_nothing(self):
        assert verdicts([DAY], FLAT, frozenset()) == [None]

    def test_nothing_consumed_cant_be_checked(self):
        empty = DAY._replace(vt=0.0, total=0.0, vt_share=None)
        assert verdicts([empty], [(s, 0.0) for s, _ in FLAT], D5) == [None]

    def test_hours_are_slovak_time_in_summer(self):
        """In summer (CEST) VT 10:00 local is 08:00 UTC, not 09:00."""
        start = datetime(2026, 6, 30, 22, tzinfo=UTC)  # 1 Jul 00:00 CEST
        hours = _day_hours(start, lambda i: 1.0 if i in (0, 1, 10, 15) else 0.5)
        period = RegisterPeriod(start, start + timedelta(days=1), None, 4.0, 14.0)
        assert verdicts([period], hours, D5) == [True]

    def test_dst_day_with_23_hours(self):
        start = datetime(2027, 3, 27, 23, tzinfo=UTC)  # 28 Mar 2027 00:00 CET
        hours = _day_hours(start, lambda _: 1.0, hours=23)
        period = RegisterPeriod(start, start + timedelta(hours=23), None, 4.0, 23.0)
        assert verdicts([period], hours, D5) == [True]

    def test_ad_hoc_reading_off_the_hour_widens_the_tolerance(self):
        """A reading at 12:30 splits that hour's energy between two periods."""
        cut = NOV1 + timedelta(hours=12, minutes=30)  # 13:30 local
        first = RegisterPeriod(NOV1, cut, None, 3.0, 12.5)
        second = RegisterPeriod(cut, NOV1 + timedelta(days=1), None, 1.0, 11.5)
        # The 12:00 UTC hour ends after the cut, so all of it counts for the
        # second period, half a kWh off from its register delta.
        assert verdicts([first, second], FLAT, D5) == [True, True]

    def test_split_nt_hour_doesnt_loosen_the_vt_check(self):
        """A split 12:00 hour (NT) mustn't excuse a VT part that is 1 kWh off."""
        cut = NOV1 + timedelta(hours=12, minutes=30)
        first = RegisterPeriod(NOV1, cut, None, 2.0, 12.5)
        second = RegisterPeriod(cut, NOV1 + timedelta(days=1), None, 2.0, 11.5)
        assert verdicts([first, second], FLAT, D5) == [False, False]

    def test_open_period_follows_the_latest_checked_period(self):
        later = NOV1 + timedelta(days=3)
        assert uses_vt_hours([DAY], [True], later)
        assert not uses_vt_hours([DAY], [False], later)
        periods = [DAY, DAY._replace(start=DAY.end, end=DAY.end + timedelta(days=1))]
        assert uses_vt_hours(periods, [True, None], later)

    def test_hours_inside_a_period_follow_its_verdict(self):
        assert uses_vt_hours([DAY], [True], NOV1)
        assert not uses_vt_hours([DAY], [None], NOV1)
        assert not uses_vt_hours([], [], NOV1)


def _reading(when, vt, nt):
    return RegistryReading(
        serial_number="M1",
        reading_time=when,
        consumption_tariff1=vt,
        consumption_tariff2=nt,
    )


async def _cost_rows(hass, coordinator):
    await coordinator._update_hourly_costs([POD_ID])
    await async_wait_recording_done(hass)
    rows = await hass.async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2026, 1, 1, tzinfo=UTC),
        None,
        {"ssd_ims:home_actual_consumption_cost"},
        "hour",
        None,
        {"sum"},
    )
    sums = [r["sum"] for r in rows["ssd_ims:home_actual_consumption_cost"]]
    return [round(b - a, 6) for a, b in zip([0.0, *sums], sums, strict=False)]


async def test_confirmed_hours_price_each_hour_exactly(hass: HomeAssistant):
    """Against the real recorder: a day whose register split matches the D5
    hours is priced hour by hour; with wrong hours the mix is used, with a
    warning."""
    total = 0.0
    rows = []
    for start, kwh in FLAT:
        total += kwh
        rows.append({"start": start, "sum": total})
    async_add_external_statistics(
        hass,
        {
            "has_sum": True,
            "mean_type": StatisticMeanType.NONE,
            "name": "Home Actual Consumption",
            "source": DOMAIN,
            "statistic_id": "ssd_ims:home_actual_consumption",
            "unit_of_measurement": "kWh",
            "unit_class": "energy",
        },
        rows,
    )
    await async_wait_recording_done(hass)

    coordinator = SsdImsDataCoordinator.__new__(SsdImsDataCoordinator)
    coordinator.hass = hass
    coordinator.config = {
        CONF_POD_NAME_MAPPING: {POD_ID: "Home"},
        CONF_PRICE_VT: 0.3,
        CONF_PRICE_NT: 0.1,
        CONF_VT_HOURS: {POD_ID: SSD_D5_VT_HOURS},
    }
    coordinator._stats_lock = asyncio.Lock()
    coordinator._vt_hours_warned = set()
    coordinator.vt_hours_check = {}
    coordinator.data = {}
    coordinator._registry_readings = {
        POD_ID: [
            _reading(NOV1, 100, 1000),
            _reading(NOV1 + timedelta(days=1), 104, 1020),
        ]
    }

    costs = await _cost_rows(hass, coordinator)
    expected = [0.3 if i in (0, 1, 10, 15) else 0.1 for i in range(24)]
    assert costs == pytest.approx(expected, abs=1e-5)
    assert coordinator.vt_hours_check[POD_ID] == {
        "confirmed": 1,
        "contradicted": 0,
        "unchecked": 0,
    }

    coordinator.config[CONF_VT_HOURS] = {POD_ID: "06:00-08:00"}
    with patch("custom_components.ssd_ims.coordinator._LOGGER") as logger:
        costs = await _cost_rows(hass, coordinator)
    # Blended: 4/24 VT -> 0.3 * 4/24 + 0.1 * 20/24
    assert costs == pytest.approx([0.3 * 4 / 24 + 0.1 * 20 / 24] * 24, abs=1e-5)
    logger.warning.assert_called_once()
    assert POD_ID not in str(logger.warning.call_args)


def _options_entry(hass, options=None):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="test_user",
        data={
            "username": "test_user",
            "password": "test_pass",
            CONF_POINT_OF_DELIVERY: [POD_ID, "99XXX6543210000H"],
            CONF_POD_NAME_MAPPING: {POD_ID: "Home", "99XXX6543210000H": "Home"},
        },
        options=options or {},
    )
    entry.add_to_hass(hass)
    coordinator = MagicMock()
    coordinator.update_config = AsyncMock()
    coordinator.async_request_refresh = AsyncMock()
    entry.runtime_data = coordinator
    return entry, coordinator


async def test_options_store_vt_hours_per_pod(hass: HomeAssistant):
    entry, coordinator = _options_entry(
        hass, {CONF_VT_HOURS: {"99XXX6543210000H": "06:00-08:00"}}
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"scan_interval": "360"}
    )
    assert result["step_id"] == "vt_hours"
    # Two PODs share a friendly name, so each label carries the POD ID.
    first, second = f"Home ({POD_ID})", "Home (99XXX6543210000H)"
    assert set(result["data_schema"].schema) == {first, second}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {first: "10:30-11:00"}
    )
    assert result["errors"] == {first: "invalid_vt_hours"}

    # A cleared field drops the POD's hours.
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {first: SSD_D5_VT_HOURS}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_VT_HOURS] == {POD_ID: SSD_D5_VT_HOURS}
    pushed = coordinator.update_config.call_args.args[0]
    assert pushed[CONF_VT_HOURS] == {POD_ID: SSD_D5_VT_HOURS}
    coordinator.async_request_refresh.assert_awaited_once()


async def test_setup_passes_all_options_to_the_coordinator():
    """Price entities and VT hours survive a restart (price entities were
    lost on setup before)."""
    options = {
        CONF_PRICE_VT_ENTITY: "sensor.vt",
        CONF_PRICE_NT_ENTITY: "sensor.nt",
        CONF_VT_HOURS: {POD_ID: SSD_D5_VT_HOURS},
    }
    entry = MagicMock()
    entry.data = {CONF_USERNAME: "user", CONF_PASSWORD: "pass"}
    entry.options = options
    with (
        patch("custom_components.ssd_ims.async_get_clientsession"),
        patch("custom_components.ssd_ims.SsdImsApiClient") as client_cls,
        patch("custom_components.ssd_ims.SsdImsDataCoordinator") as coordinator_cls,
        patch("custom_components.ssd_ims._async_clear_reauth_issue"),
    ):
        client_cls.return_value.authenticate = AsyncMock(return_value=True)
        coordinator_cls.return_value.async_config_entry_first_refresh = AsyncMock()
        hass = MagicMock()
        hass.config_entries.async_forward_entry_setups = AsyncMock()
        await async_setup_entry(hass, entry)
    config = coordinator_cls.call_args.args[2]
    assert {key: config[key] for key in options} == options


async def test_diagnostics_label_vt_hours_by_pod():
    entry = MagicMock()
    entry.data = {CONF_POINT_OF_DELIVERY: [POD_ID], CONF_POD_NAME_MAPPING: {}}
    entry.options = {CONF_VT_HOURS: {POD_ID: SSD_D5_VT_HOURS}}
    coordinator = MagicMock()
    coordinator.pods = {POD_ID: MagicMock()}
    coordinator.data = {}
    coordinator.vt_hours_check = {
        POD_ID: {"confirmed": 11, "contradicted": 0, "unchecked": 2}
    }
    entry.runtime_data = coordinator

    diagnostics = await async_get_config_entry_diagnostics(MagicMock(), entry)

    assert POD_ID not in str(diagnostics)
    assert diagnostics["options"][CONF_VT_HOURS] == {"pod_1": SSD_D5_VT_HOURS}
    assert diagnostics["vt_hours_check"]["pod_1"]["confirmed"] == 11
