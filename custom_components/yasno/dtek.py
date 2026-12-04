"""DTEK schedules (Kyiv region, DTEK KREM) from public GitHub mirrors of the DTEK site.

The DTEK sites (dtek-krem.com.ua, …) sit behind bot protection, so the schedule is read
from mirrors that load the site with a headless browser, tried in order:

- github.com/mrkaktuz/outages-data – the site's own data under "raw" (below);
- github.com/termit-uanic/wattlo-data – 48 half-hour flags per group and day
  ("0" power, "1" off, "2" maybe), no weekly preset.

(github.com/Baskerville42/outage-data-ua, used up to 0.3.0, is gone.) The site's data:

    fact.data   {"<unix midnight>": {"GPV1.1": {"1": "yes", ..., "24": "no"}}}  today, tomorrow
    fact.update "29.10.2026 20:25"
    preset.data {"GPV1.1": {"1": {"1": "maybe", ...}, ..., "7": {...}}}         weekday 1 = Monday

Hour "1" is 00:00-01:00. "no" = no power, "first" / "second" = no power the first / second
half hour; the weekly preset has "maybe", "mfirst", "msecond". Both are turned into the
Yasno shapes (slots in minutes from midnight) so the rest of the integration is shared.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import aiohttp

from .api import HEADERS, KYIV, SLOT_OUTAGE, STATUS_NO_OUTAGES, STATUS_SCHEDULE, STATUS_WAITING, TIMEOUT, YasnoError

# Kyiv and Dnipro come from Yasno itself.
REGIONS = {"kyiv-region": "Київська область"}

# region -> mirrors in order: (url, kind)
MIRRORS = {
    "kyiv-region": (
        ("https://raw.githubusercontent.com/mrkaktuz/outages-data/data/dtek-krem.json", "dtek"),
        ("https://raw.githubusercontent.com/termit-uanic/wattlo-data/main/data/v1/regions/kyivska-oblast.json", "wattlo"),
    ),
}

FACT_OFF = {"no": (0, 60), "first": (0, 30), "second": (30, 60)}
PRESET_OFF = {"maybe": (0, 60), "mfirst": (0, 30), "msecond": (30, 60), **FACT_OFF}


async def fetch(session: aiohttp.ClientSession, region: str) -> dict[str, Any]:
    """The first mirror that answers, as {"fact": …, "preset": …, "mirror": url}."""
    errors = []
    for url, kind in MIRRORS[region]:
        try:
            async with session.get(url, headers=HEADERS, timeout=TIMEOUT) as resp:
                resp.raise_for_status()
                data = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            errors.append(f"{url}: {err}")
            continue
        parsed = _from_dtek(data) if kind == "dtek" else _from_wattlo(data)
        if parsed is None:
            errors.append(f"{url}: unexpected response")
            continue
        return {**parsed, "mirror": url}
    raise YasnoError("; ".join(errors))


def _from_dtek(data: Any) -> dict[str, Any] | None:
    """The DTEK site's own data, at the top level or under "raw"."""
    if isinstance(data, dict) and isinstance(data.get("raw"), dict):
        data = data["raw"]
    if not isinstance(data, dict) or not isinstance(data.get("fact"), dict):
        return None
    return {"fact": data["fact"], "preset": data.get("preset") or {}}


WATTLO_HOUR = {("1", "1"): "no", ("1", "0"): "first", ("0", "1"): "second"}


def _from_wattlo(data: Any) -> dict[str, Any] | None:
    """{"days": {"2026-12-04": {"2.2": "1100…"}}} (48 half hours) -> the DTEK fact shape.
    "2" (maybe) counts as power: there is no weekly preset to put it in."""
    if not isinstance(data, dict) or not isinstance(data.get("days"), dict):
        return None
    fact: dict[str, Any] = {}
    for day, queues in data["days"].items():
        try:
            midnight = datetime.combine(datetime.strptime(day, "%Y-%m-%d").date(), datetime.min.time(), KYIV)
        except ValueError:
            continue
        hours_by_group = {}
        for group, flags in (queues or {}).items():
            if not isinstance(flags, str) or len(flags) != 48:
                continue
            hours_by_group[f"GPV{group}"] = {
                str(h + 1): WATTLO_HOUR.get((flags[2 * h], flags[2 * h + 1]), "yes") for h in range(24)
            }
        fact[str(int(midnight.timestamp()))] = hours_by_group
    updated = data.get("updatedAt")
    try:
        update = datetime.fromisoformat(str(updated).replace("Z", "+00:00")).astimezone(KYIV).strftime("%d.%m.%Y %H:%M")
    except ValueError:
        update = None
    return {"fact": {"data": fact, "update": update}, "preset": {}}


def groups(data: dict[str, Any]) -> list[str]:
    """Groups ("1.1", "2.2", …) the region has a schedule for."""
    found: set[str] = set()
    for day in _fact_days(data).values():
        found.update(day)
    found.update((data.get("preset") or {}).get("data") or {})
    return [g.removeprefix("GPV") for g in found if g.startswith("GPV")]


def group_data(data: dict[str, Any], group: str, now: datetime) -> dict[str, Any]:
    """Today / tomorrow of one group in the Yasno planned-outages shape."""
    today = now.astimezone(KYIV).date()
    days = {
        datetime.fromtimestamp(int(ts), KYIV).date(): hours
        for ts, hours in _fact_days(data).items()
        if str(ts).isdigit()
    }
    result: dict[str, Any] = {"updatedOn": _updated((data.get("fact") or {}).get("update"))}
    for key, day in (("today", today), ("tomorrow", today + timedelta(days=1))):
        hours = (days.get(day) or {}).get(f"GPV{group}")
        if not isinstance(hours, dict):
            result[key] = {"date": day.isoformat(), "status": STATUS_WAITING, "slots": []}
            continue
        slots = _slots(hours, FACT_OFF)
        status = STATUS_SCHEDULE if slots else STATUS_NO_OUTAGES
        result[key] = {"date": day.isoformat(), "status": status, "slots": slots}
    return result


def probable_data(data: dict[str, Any], group: str) -> dict[str, Any]:
    """The weekly preset of one group in the Yasno probable shape ({"slots": {"0": …}})."""
    week = (((data.get("preset") or {}).get("data")) or {}).get(f"GPV{group}") or {}
    return {"slots": {str(int(d) - 1): _slots(h, PRESET_OFF) for d, h in week.items() if str(d).isdigit() and isinstance(h, dict)}}


def _fact_days(data: dict[str, Any]) -> dict[str, Any]:
    days = (data.get("fact") or {}).get("data")
    return days if isinstance(days, dict) else {}


def _slots(hours: dict[str, Any], off: dict[str, tuple[int, int]]) -> list[dict[str, Any]]:
    slots = []
    for hour, value in hours.items():
        if not str(hour).isdigit() or value not in off:
            continue
        begin = (int(hour) - 1) * 60
        start, end = off[value]
        slots.append({"start": begin + start, "end": begin + end, "type": SLOT_OUTAGE})
    return sorted(slots, key=lambda s: s["start"])


def _updated(text: Any) -> str | None:
    try:
        return datetime.strptime(str(text), "%d.%m.%Y %H:%M").replace(tzinfo=KYIV).isoformat()
    except ValueError:
        return None
