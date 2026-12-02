# Development

Developer documentation for the SSD IMS Home Assistant integration. User documentation is in Slovak in [README.md](README.md).

## Prerequisites

- Python 3.14+
- Docker and Docker Compose
- Home Assistant itself isn't needed: `make install` puts the version pinned in `requirements.txt` into `.venv`

## Setup

```bash
# Clone the repository
git clone https://github.com/baracudaz/ssd-ims.git
cd ssd-ims

# Create a .venv and install dependencies (needed for make test/lint/format below)
make install

# Start a Home Assistant container with this integration mounted, for manual/UI testing
make docker-up

# View logs
make docker-logs
```

The container uses the `stable` Home Assistant image. `make docker-restart` keeps the image that is already downloaded; to move to a new Home Assistant release, run `docker compose pull homeassistant && docker compose up -d homeassistant`.

## Tests and linting

```bash
make test           # run all tests
make test-coverage  # with coverage report
make check          # ruff format --check + ruff check (what CI runs)
make dev            # format, lint and test
```

The test harness is `pytest-homeassistant`, which Home Assistant core publishes with the same version as `homeassistant`; bump both together in `requirements.txt`.

## Portal API

The integration uses the SSD IMS portal API:

| Endpoint | Purpose |
|----------|---------|
| `/api/account/login` | Authentication |
| `/api/consumption-production/profile-data/get-points-of-delivery` | POD discovery |
| `/api/consumption-production/profile-data/chart-data` | Energy data retrieval |
| `/api/consumption-production/registry-data` | Tariff register readings (VT/NT, peak demand) |

## Costs and tariff hours

- The meter splits consumption into VT (1.8.1) and NT (1.8.2) only in the register readings, usually at 00:00 on the 1st of each month. The hourly profile data has no tariff, and the portal doesn't say when VT applies.
- Without VT hours, `actual_consumption_cost` prices each hour with the VT/NT mix of its register period (`_blended_price`): monthly totals are exact, single hours and days aren't.
- With VT hours set for a POD (`CONF_VT_HOURS`, options step `vt_hours`), each register period is checked first (`_vt_hours_verdicts`): the hourly sums must match the register total and the VT delta within `VT_HOURS_TOLERANCE_KWH`. Confirmed periods are priced hour by hour; contradicted ones fall back to the mix with a warning once per period; periods without complete hourly data (before the history import, or a gap) fall back silently. Hours after the last reading follow the latest checked period (`_uses_vt_hours`). A reading off the hour widens the tolerance by the energy of the hour it splits.
- VT hours are Slovak wall-clock time (`TARIFF_TZ`), in summer too.
- SSD doesn't publish VT hours for IMS meters. Its e-mail of 2026-12-02 gave the standard D5 hours for IMS meters not switched by HDO: 00:00–02:00, 10:00–11:00, 15:00–16:00, every day (`SSD_D5_VT_HOURS`, shown as an example only; the portal doesn't tell the tariff, so nothing is applied by default).
- Checked on a real D5 IMS meter: the hourly data split by those hours reproduces the register VT delta to the Wh for November 2026 (11.003 of 361.965 kWh) and July 2026 (15.234 of 117.936 kWh). For July, fixed CET (UTC+1) would give 16.372 kWh, so the meter follows summer time.
- Only the last `COST_RECOMPUTE_PERIODS` register periods are recomputed on each run, so older hours keep the prices (and the pricing method) they were imported with; the README promises this for fixed prices.
- Single-rate tariffs (no NT price) ignore VT hours.

## Related integration: sse_ezona

[baracudaz/sse-ezona](https://github.com/baracudaz/sse-ezona) reads the SSE supplier portal eZóna. Supplier and distributor are independent in Slovakia, so neither integration depends on the other. Its price sensors (EUR/kWh incl. VAT, after the energy aid, `state_class: measurement`) can be chosen as the price entities here; ssd-ims prices each hour with their hourly mean from long-term statistics. Since 0.5.0 it also imports eZóna's 15-minute profile data with its own cost statistic; on the meter checked above, its hourly values equal SSD IMS's.

## Contributing

1. Fork the repository
2. Create a feature branch
3. Make your changes with tests
4. Submit a pull request

Release notes go into `CHANGELOG.md` (in English) under `## Version X.Y.Z`, together with the `version` bump in `custom_components/ssd_ims/manifest.json`.
