"""Sensors: counters, costs, forecast, storage, history and diagnostics."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.util import dt as dt_util

from .const import NAME_PREFIX
from .coordinator import PradCoordinator
from .entity import PradEntity
from .logic import climate
from .logic.amounts import Totals, price_now_gross
from .logic.state import Counters
from .logic.tariff import next_change
from .logic.zones import TZ, day_key, days_in_month, month_key, month_start, zone_at

KWH = "kWh"
PLN = "PLN"
HISTORY_ROWS = 36
DAYS_SHOWN = 45


def _round(value: float | Decimal) -> float:
    return round(float(value), 3)


def _ref_time(coordinator: PradCoordinator) -> datetime | None:
    """Start of the last settled hour (last_tick - 1 h); None before the first settled reading."""
    last = coordinator.engine.state.last_tick
    return None if last is None else last - timedelta(hours=1)


def _empty(coordinator: PradCoordinator) -> Counters:
    """Fallback counters of a period without a bucket; without a PV meter PV-derived values stay unknown."""
    return Counters(pv_brak=not coordinator.has_pv())


def _month_view(coordinator: PradCoordinator, now: datetime) -> tuple[Counters, datetime]:
    """Counters and start of the month bucket of the last settled hour."""
    ref = _ref_time(coordinator)
    if ref is None:
        return _empty(coordinator), month_start(month_key(now))
    key = month_key(ref)
    state = coordinator.engine.state
    if key in state.months:
        counters = state.months[key]
    elif key in state.pending:
        counters = state.pending[key].counters
    elif state.last_closed is not None and key <= state.last_closed:
        # The bucket month is already closed (no new settled hour yet): follow the calendar
        # month so that value and last_reset change together.
        current = month_key(now)
        return state.months.get(current) or _empty(coordinator), month_start(current)
    else:
        counters = _empty(coordinator)
    return counters, month_start(key)


def _day_view(coordinator: PradCoordinator, now: datetime) -> tuple[Counters, datetime]:
    """Counters and midnight of the day bucket of the last settled hour."""
    ref = _ref_time(coordinator)
    if ref is None:
        return _empty(coordinator), _midnight(day_key(now))
    key = day_key(ref)
    return coordinator.engine.state.days.get(key, _empty(coordinator)), _midnight(key)


def _midnight(key: str) -> datetime:
    return datetime.fromisoformat(key).replace(tzinfo=TZ)


@dataclass(frozen=True)
class CounterSpec:
    key: str
    name: str
    value: Callable[[Counters], float | None]
    missing: str | None = None  # tracker key reported as `godziny_bez_danych`


def _house(c: Counters) -> float | None:
    return c.house()


def _self(c: Counters) -> float | None:
    return c.self_consumption()


def _rest(c: Counters) -> float | None:
    return c.rest()


def _zone_specs(prefix: str, period: str) -> list[CounterSpec]:
    return [
        CounterSpec(f"{prefix}_pobor_droga", f"pobór {period} (droga)", lambda c: c.import_peak),
        CounterSpec(f"{prefix}_pobor_tania", f"pobór {period} (tania)", lambda c: c.import_offpeak),
        CounterSpec(f"{prefix}_oddanie_droga", f"oddanie {period} (droga)", lambda c: c.export_peak),
        CounterSpec(f"{prefix}_oddanie_tania", f"oddanie {period} (tania)", lambda c: c.export_offpeak),
    ]


MONTH_SPECS: list[CounterSpec] = [
    *_zone_specs("mc", "w tym miesiącu"),
    CounterSpec("mc_produkcja_pv", "produkcja PV w tym miesiącu", lambda c: c.pv_value()),
    CounterSpec("mc_zuzycie_domu", "zużycie domu w tym miesiącu", _house),
    CounterSpec("mc_autokonsumpcja", "autokonsumpcja w tym miesiącu", _self),
    CounterSpec("mc_reszta", "reszta zużycia w tym miesiącu", _rest),
]

DAY_SPECS: list[CounterSpec] = [
    *_zone_specs("dzis", "dziś"),
    CounterSpec("dzis_produkcja_pv", "produkcja PV dziś", lambda c: c.pv_value()),
    CounterSpec("dzis_zuzycie_domu", "zużycie domu dziś", _house),
    CounterSpec("dzis_autokonsumpcja", "autokonsumpcja dziś", _self),
]


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    coordinator: PradCoordinator = entry.runtime_data
    entities: list[SensorEntity] = [PradPrice(coordinator), PradPriceList(coordinator)]
    entities += [PradCounterSensor(coordinator, spec, "month") for spec in MONTH_SPECS]
    entities += [PradCounterSensor(coordinator, spec, "day") for spec in DAY_SPECS]
    for slug, name in coordinator.consumers.items():
        spec = CounterSpec(
            f"mc_odb_{slug}",
            f"{name} w tym miesiącu",
            lambda c, slug=slug: c.consumers.get(slug, 0.0),
            slug,
        )
        entities.append(PradCounterSensor(coordinator, spec, "month"))
    entities += [
        PradCostSensor(coordinator, "mc_koszt", "koszt w tym miesiącu", lambda t: t.gross, True),
        PradCostSensor(coordinator, "mc_koszt_droga", "koszt w tym miesiącu (droga)", lambda t: t.peak_gross),
        PradCostSensor(coordinator, "mc_koszt_tania", "koszt w tym miesiącu (tania)", lambda t: t.offpeak_gross),
        PradCostSensor(
            coordinator, "mc_oplaty_stale", "opłaty stałe w tym miesiącu", lambda t: t.fixed_gross
        ),
        PradForecast(coordinator),
        PradStorage(coordinator),
        PradKwhPerDegreeDay(coordinator),
        PradHistory(coordinator),
        PradModelVsInvoice(coordinator),
        PradDays(coordinator),
        PradViewCost(coordinator, "widok_koszt", "widok – koszt", "koszt", with_details=True),
        PradViewCost(coordinator, "widok_koszt_droga", "widok – koszt (droga)", "koszt_droga"),
        PradViewCost(coordinator, "widok_koszt_tania", "widok – koszt (tania)", "koszt_tania"),
        PradViewCost(coordinator, "widok_oplaty_stale", "widok – opłaty stałe", "oplaty_stale"),
        PradViewDays(coordinator),
    ]
    async_add_entities(entities)


class PradPrice(PradEntity, SensorEntity):
    """Gross price of one kWh in the current zone."""

    _attr_name = f"{NAME_PREFIX}cena teraz"
    _attr_native_unit_of_measurement = "zł/kWh"
    _attr_suggested_display_precision = 4
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: PradCoordinator) -> None:
        super().__init__(coordinator, "sensor", "cena_teraz")

    @property
    def native_value(self) -> float:
        c = self.coordinator
        pricing = c.pricing()
        now = dt_util.now()
        zone = zone_at(now, pricing.schedule_at(now))
        return float(price_now_gross(zone, pricing.price_at(c.today())))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        now = dt_util.now()
        c = self.coordinator
        pricing = c.pricing()
        taryfa = pricing.price_at(c.today()).taryfa
        zone = "całodobowa" if taryfa == "G11" else zone_at(now, pricing.schedule_at(now)).value
        return {"strefa": zone, "taryfa": taryfa}


class PradPriceList(PradEntity, SensorEntity):
    """Name of the price list in force today; attributes describe versions and coming changes."""

    _unrecorded_attributes = frozenset({"wersje"})
    _attr_name = f"{NAME_PREFIX}cennik"

    def __init__(self, coordinator: PradCoordinator) -> None:
        super().__init__(coordinator, "sensor", "cennik")

    @property
    def native_value(self) -> str:
        c = self.coordinator
        return c.pricing().price_at(c.today()).nazwa

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        c = self.coordinator
        today = c.today()
        pricing = c.pricing()
        version = pricing.price_at(today)
        change = next_change(c.prices, today)
        opust_change = next_change(c.opust, today)
        return {
            "od": version.od.isoformat(),
            "taryfa": version.taryfa,
            "nastepna_zmiana_cen": None if change is None else change.isoformat(),
            "nastepna_zmiana_opustu": None if opust_change is None else opust_change.isoformat(),
            "wspolczynnik_opustu": float(pricing.ratio_at(today)),
            "wersje": [{"od": v.od.isoformat(), "nazwa": v.nazwa, "taryfa": v.taryfa} for v in c.prices],
        }


class PradCounterSensor(PradEntity, SensorEntity):
    """Energy counter of the month or day bucket of the last settled hour."""

    _attr_native_unit_of_measurement = KWH
    _attr_suggested_display_precision = 1
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator: PradCoordinator, spec: CounterSpec, period: str) -> None:
        super().__init__(coordinator, "sensor", spec.key)
        self._spec = spec
        self._period = period
        self._attr_name = f"{NAME_PREFIX}{spec.name}"

    def _view(self) -> tuple[Counters, datetime]:
        now = dt_util.now()
        if self._period == "month":
            return _month_view(self.coordinator, now)
        return _day_view(self.coordinator, now)

    @property
    def native_value(self) -> float | None:
        value = self._spec.value(self._view()[0])
        return None if value is None else _round(value)

    @property
    def last_reset(self) -> datetime:
        return self._view()[1]

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self._spec.missing is None:
            return None
        return {"godziny_bez_danych": self._view()[0].missing_hours.get(self._spec.missing, 0)}


class PradCostSensor(PradEntity, SensorEntity):
    """Amount (gross) for the current month from the engine snapshot."""

    _attr_native_unit_of_measurement = PLN
    _attr_suggested_display_precision = 2
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(
        self,
        coordinator: PradCoordinator,
        key: str,
        name: str,
        value: Callable[[Totals], Decimal],
        with_net_vat: bool = False,
    ) -> None:
        super().__init__(coordinator, "sensor", key)
        self._value = value
        self._with_net_vat = with_net_vat
        self._attr_name = f"{NAME_PREFIX}{name}"

    def _totals(self) -> Totals:
        # Follows the calendar month of now (current_snapshot), so in the first hour of a month
        # it differs from the energy bucket (last settled hour): intended.
        c = self.coordinator
        snap = c.engine.current_snapshot(dt_util.now(), c.pricing(), c.storage_before_cross())
        return snap.totals

    @property
    def native_value(self) -> float:
        return float(self._value(self._totals()))

    @property
    def last_reset(self) -> datetime:
        return month_start(month_key(dt_util.now()))

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if not self._with_net_vat:
            return None
        totals = self._totals()
        return {"netto": float(totals.net), "vat": float(totals.vat)}


class PradForecast(PradEntity, SensorEntity):
    """Gross cost of the whole month extrapolated from the last full days."""

    _attr_name = f"{NAME_PREFIX}prognoza kosztu miesiąca"
    _attr_native_unit_of_measurement = PLN
    _attr_suggested_display_precision = 2
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator: PradCoordinator) -> None:
        super().__init__(coordinator, "sensor", "mc_prognoza")

    def _snapshot(self):
        c = self.coordinator
        return c.engine.forecast_snapshot(dt_util.now(), c.pricing(), c.storage_before_cross())

    @property
    def native_value(self) -> float | None:
        snap = self._snapshot()
        return None if snap is None else float(snap.totals.gross)

    @property
    def last_reset(self) -> datetime:
        return month_start(month_key(dt_util.now()))

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        snap = self._snapshot()
        if snap is None:
            return None
        c = snap.counters
        return {
            "pobor_droga": _round(c.import_peak),
            "pobor_tania": _round(c.import_offpeak),
            "oddanie_droga": _round(c.export_peak),
            "oddanie_tania": _round(c.export_offpeak),
        }


class PradStorage(PradEntity, SensorEntity):
    """Energy kept in the net-metering storage."""

    _unrecorded_attributes = frozenset({"wplywy", "korekty"})
    _attr_name = f"{NAME_PREFIX}magazyn"
    _attr_native_unit_of_measurement = KWH
    _attr_suggested_display_precision = 1
    _attr_device_class = SensorDeviceClass.ENERGY_STORAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: PradCoordinator) -> None:
        super().__init__(coordinator, "sensor", "magazyn_kwh")

    @property
    def native_value(self) -> float:
        return _round(self.coordinator.engine.storage_kwh())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        c = self.coordinator
        state = c.engine.state
        inflow = c.engine.month_inflow(dt_util.now(), c.pricing(), c.storage_before_cross())
        return {
            "wplywy": [
                {
                    "miesiac": i.month,
                    "strefa": i.zone.value,
                    "pozostalo": float(i.amount),
                    "wazny_do": i.valid_until,
                }
                for i in state.inflows
            ],
            "korekty": [
                {"czas": k.get("time"), "miesiac": k.get("month"), "ilosc": k.get("amount")}
                for k in state.corrections
            ],
            "wplyw_mc": float(inflow),
        }


class PradKwhPerDegreeDay(PradEntity, SensorEntity):
    """House consumption per heating degree day in the last closed month."""

    _attr_name = f"{NAME_PREFIX}kWh na stopniodzień (ostatni miesiąc)"
    _attr_native_unit_of_measurement = "kWh/°C·d"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: PradCoordinator) -> None:
        super().__init__(coordinator, "sensor", "mc_kwh_na_stopniodzien")

    def _row(self):
        state = self.coordinator.engine.state
        if state.last_closed is None:
            return None
        for row in state.history:
            if row.month == state.last_closed:
                return row
        return None

    @property
    def native_value(self) -> float | None:
        row = self._row()
        if row is None or row.stopniodni is None or row.zuzycie_domu is None:
            return None
        ratio = climate.kwh_per_degree_day(row.zuzycie_domu, row.stopniodni)
        return None if ratio is None else round(ratio, 3)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        row = self._row()
        return {"stopniodni": None if row is None else row.stopniodni}


class PradHistory(PradEntity, SensorEntity):
    """Number of closed months; attributes carry the history for the dashboard."""

    _unrecorded_attributes = frozenset({"miesiace"})
    _attr_name = f"{NAME_PREFIX}historia miesięcy"

    def __init__(self, coordinator: PradCoordinator) -> None:
        super().__init__(coordinator, "sensor", "historia")

    @property
    def native_value(self) -> int:
        return len(self.coordinator.engine.state.history)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        state = self.coordinator.engine.state
        current = month_key(dt_util.now())
        return {
            "miesiace": [row.to_dict() for row in state.history[-HISTORY_ROWS:]],
            "ostatni_zamkniety_mc": state.last_closed,
            "oczekuje_na_dane": sorted(m for m in state.months if m < current),
        }


class PradModelVsInvoice(PradEntity, SensorEntity):
    """Difference between the model and the last invoice entered, in percent."""

    _attr_name = f"{NAME_PREFIX}model a faktura"
    _attr_native_unit_of_measurement = "%"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: PradCoordinator) -> None:
        super().__init__(coordinator, "sensor", "model_vs_faktura")

    def _row(self):
        for row in reversed(self.coordinator.engine.state.history):
            if row.invoice is not None:
                return row
        return None

    @property
    def native_value(self) -> float | None:
        row = self._row()
        if row is None or row.invoice == 0:
            return None
        return round(float((row.koszt_razem - row.invoice) / row.invoice * 100), 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        row = self._row()
        return {"miesiac": None if row is None else row.month}


def _day_entry(key: str, c: Counters, weather: dict[str, dict]) -> dict[str, Any]:
    self_consumption = c.self_consumption()
    return {
        "dzien": key,
        "pobor_droga": _round(c.import_peak),
        "pobor_tania": _round(c.import_offpeak),
        "oddanie_droga": _round(c.export_peak),
        "oddanie_tania": _round(c.export_offpeak),
        "pv": None if c.pv_brak else _round(c.pv),
        "autokonsumpcja": None if self_consumption is None else _round(self_consumption),
        "temp": weather.get(key, {}).get("temp"),
    }


def _selected_month_summary(coordinator: PradCoordinator, now: datetime) -> dict[str, Any]:
    month = coordinator.selected_view_month(now)
    current = month_key(now)
    is_current = month == current
    state = coordinator.engine.state
    row = next((r for r in state.history if r.month == month), None)
    if row is not None:
        seen: set[str] = set()
        odbiorniki: list[dict[str, Any]] = []
        for slug, name in coordinator.consumers.items():
            seen.add(slug)
            odbiorniki.append(
                {
                    "slug": slug,
                    "nazwa": name,
                    "kwh": _round(row.consumers.get(slug, 0.0)),
                    "godziny_bez_danych": row.consumers_missing.get(slug, 0),
                }
            )
        for slug, val in row.consumers.items():
            if slug in seen:
                continue
            odbiorniki.append(
                {
                    "slug": slug,
                    "nazwa": slug,
                    "kwh": _round(val),
                    "godziny_bez_danych": row.consumers_missing.get(slug, 0),
                }
            )
        return {
            "miesiac": month,
            "biezacy": is_current,
            "zamkniety": True,
            "koszt": float(row.koszt_razem),
            "koszt_droga": float(row.koszt_droga),
            "koszt_tania": float(row.koszt_tania),
            "oplaty_stale": float(row.oplaty_stale),
            "netto": float(row.koszt_netto),
            "vat": round(float(row.koszt_razem - row.koszt_netto), 2),
            "prognoza": None,
            "faktura": None if row.invoice is None else float(row.invoice),
            "roznica_faktura": None if row.invoice is None else round(float(row.koszt_razem - row.invoice), 2),
            "pobor_droga": float(row.pobor_droga),
            "pobor_tania": float(row.pobor_tania),
            "oddanie_droga": float(row.oddanie_droga),
            "oddanie_tania": float(row.oddanie_tania),
            "produkcja_pv": None if row.produkcja_pv is None else _round(row.produkcja_pv),
            "zuzycie_domu": None if row.zuzycie_domu is None else _round(row.zuzycie_domu),
            "autokonsumpcja": None if row.autokonsumpcja is None else _round(row.autokonsumpcja),
            "reszta": None if row.reszta is None else _round(row.reszta),
            "odbiorniki": odbiorniki,
        }

    pricing = coordinator.pricing()
    before_cross = coordinator.storage_before_cross()
    snap = coordinator.engine.month_snapshot(month, pricing, before_cross)
    totals = snap.totals
    if month in state.pending:
        counters = state.pending[month].counters
    else:
        counters = state.months.get(month) or _empty(coordinator)
    forecast_snap = (
        coordinator.engine.forecast_snapshot(now, pricing, before_cross) if is_current else None
    )
    pv = counters.pv_value()
    house = counters.house()
    self_c = counters.self_consumption()
    rest = counters.rest()
    odbiorniki = [
        {
            "slug": slug,
            "nazwa": name,
            "kwh": _round(counters.consumers.get(slug, 0.0)),
            "godziny_bez_danych": counters.missing_hours.get(slug, 0),
        }
        for slug, name in coordinator.consumers.items()
    ]
    return {
        "miesiac": month,
        "biezacy": is_current,
        "zamkniety": False,
        "koszt": float(totals.gross),
        "koszt_droga": float(totals.peak_gross),
        "koszt_tania": float(totals.offpeak_gross),
        "oplaty_stale": float(totals.fixed_gross),
        "netto": float(totals.net),
        "vat": float(totals.vat),
        "prognoza": None if forecast_snap is None else float(forecast_snap.totals.gross),
        "faktura": None,
        "roznica_faktura": None,
        "pobor_droga": _round(counters.import_peak),
        "pobor_tania": _round(counters.import_offpeak),
        "oddanie_droga": _round(counters.export_peak),
        "oddanie_tania": _round(counters.export_offpeak),
        "produkcja_pv": None if pv is None else _round(pv),
        "zuzycie_domu": None if house is None else _round(house),
        "autokonsumpcja": None if self_c is None else _round(self_c),
        "reszta": None if rest is None else _round(rest),
        "odbiorniki": odbiorniki,
    }


class PradDays(PradEntity, SensorEntity):
    """Number of days kept; the `dni` attribute feeds the daily chart."""

    _unrecorded_attributes = frozenset({"dni"})
    _attr_name = f"{NAME_PREFIX}dni (ostatnie 45)"

    def __init__(self, coordinator: PradCoordinator) -> None:
        super().__init__(coordinator, "sensor", "dni")

    @property
    def native_value(self) -> int:
        return len(self.coordinator.engine.state.days)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        state = self.coordinator.engine.state
        keys = sorted(state.days)[-DAYS_SHOWN:]
        return {"dni": [_day_entry(key, state.days[key], state.weather) for key in keys]}


class PradViewCost(PradEntity, SensorEntity):
    """Gross cost component of the month selected in `select.prad_miesiac` (dashboard view)."""

    _unrecorded_attributes = frozenset({"odbiorniki"})
    _attr_native_unit_of_measurement = PLN
    _attr_suggested_display_precision = 2
    _attr_device_class = SensorDeviceClass.MONETARY

    def __init__(
        self,
        coordinator: PradCoordinator,
        key: str,
        name: str,
        field: str,
        *,
        with_details: bool = False,
    ) -> None:
        super().__init__(coordinator, "sensor", key)
        self._field = field
        self._with_details = with_details
        self._attr_name = f"{NAME_PREFIX}{name}"

    @property
    def native_value(self) -> float:
        return _selected_month_summary(self.coordinator, dt_util.now())[self._field]

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if not self._with_details:
            return None
        summary = _selected_month_summary(self.coordinator, dt_util.now())
        return {
            k: v
            for k, v in summary.items()
            if k not in ("koszt", "koszt_droga", "koszt_tania", "oplaty_stale")
        }


class PradViewDays(PradEntity, SensorEntity):
    """Daily breakdown for the month selected in `select.prad_miesiac`."""

    _unrecorded_attributes = frozenset({"dni"})
    _attr_name = f"{NAME_PREFIX}widok – dni"

    def __init__(self, coordinator: PradCoordinator) -> None:
        super().__init__(coordinator, "sensor", "widok_dni")

    @property
    def native_value(self) -> str:
        return self.coordinator.selected_view_month()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        month = self.coordinator.selected_view_month()
        state = self.coordinator.engine.state
        prefix = f"{month}-"
        keys = sorted(k for k in state.days if k.startswith(prefix))
        days = [{**_day_entry(key, state.days[key], state.weather), "nr": int(key[8:10])} for key in keys]
        return {
            "miesiac": month,
            "dni_w_miesiacu": days_in_month(month),
            "liczba_dni": len(days),
            "dni": days,
        }
