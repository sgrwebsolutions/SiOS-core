"""Offline Everyday Math, Unit & Timezone Calculator (ADR 0118).

100%-offline, pure-Python helper with zero network calls and zero eval()/exec():
- Safe AST arithmetic (+, -, *, /, //, %, ** with clamped exponent <= 1000)
- Everyday percentages & bill-splitting ("15% of 240", "add 20% to 80", "split 185 by 4")
- Unit conversions (length, weight/mass, temperature, volume, data, speed, time)
- World clock & timezone conversions using stdlib zoneinfo.ZoneInfo
- Local 0o600 history (last 20 entries) under SIOS_HOME/calc_history.json
"""

from __future__ import annotations

import ast
import json
import math
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_QUERY_LEN = 200
MAX_AST_NODES = 80
MAX_EXPONENT = 1000
MAX_RESULT_ABS = 1e100
MAX_HISTORY_ENTRIES = 20

# Canonical unit definitions: category -> {unit_key: factor_to_base}
_LINEAR_UNITS: dict[str, dict[str, float]] = {
    "length": {
        "mm": 0.001,
        "cm": 0.01,
        "m": 1.0,
        "km": 1000.0,
        "in": 0.0254,
        "ft": 0.3048,
        "yd": 0.9144,
        "mi": 1609.344,
        "nm": 1852.0,
    },
    "mass": {
        "mg": 0.001,
        "g": 1.0,
        "kg": 1000.0,
        "t": 1_000_000.0,
        "oz": 28.349523125,
        "lb": 453.59237,
    },
    "volume": {
        "ml": 1.0,
        "l": 1000.0,
        "cup": 236.5882365,
        "pt": 473.176473,
        "qt": 946.352946,
        "gal": 3785.411784,
    },
    "data": {
        "b": 1.0,
        "kb": 1_000.0,
        "mb": 1_000_000.0,
        "gb": 1_000_000_000.0,
        "tb": 1_000_000_000_000.0,
        "kib": 1024.0,
        "mib": 1024.0**2,
        "gib": 1024.0**3,
        "tib": 1024.0**4,
    },
    "speed": {
        "m/s": 1.0,
        "km/h": 1000.0 / 3600.0,
        "mph": 1609.344 / 3600.0,
        "kn": 1852.0 / 3600.0,
    },
    "time": {
        "s": 1.0,
        "min": 60.0,
        "h": 3600.0,
        "d": 86400.0,
        "wk": 604800.0,
    },
}

_UNIT_ALIASES: dict[str, str] = {
    # length
    "millimeter": "mm", "millimeters": "mm", "millimetre": "mm", "millimetres": "mm",
    "centimeter": "cm", "centimeters": "cm", "centimetre": "cm", "centimetres": "cm",
    "meter": "m", "meters": "m", "metre": "m", "metres": "m",
    "kilometer": "km", "kilometers": "km", "kilometre": "km", "kilometres": "km", "kms": "km",
    "inch": "in", "inches": "in",
    "foot": "ft", "feet": "ft",
    "yard": "yd", "yards": "yd",
    "mile": "mi", "miles": "mi",
    "nmi": "nm",
    # mass
    "milligram": "mg", "milligrams": "mg",
    "gram": "g", "grams": "g",
    "kilogram": "kg", "kilograms": "kg", "kgs": "kg",
    "tonne": "t", "tonnes": "t", "metric ton": "t", "mt": "t",
    "ounce": "oz", "ounces": "oz",
    "pound": "lb", "pounds": "lb", "lbs": "lb",
    # temperature
    "c": "c", "°c": "c", "degc": "c", "celsius": "c", "centigrade": "c",
    "f": "f", "°f": "f", "degf": "f", "fahrenheit": "f",
    "k": "k", "kelvin": "k",
    # volume
    "milliliter": "ml", "milliliters": "ml", "millilitre": "ml", "millilitres": "ml",
    "liter": "l", "liters": "l", "litre": "l", "litres": "l",
    "cups": "cup",
    "pint": "pt", "pints": "pt",
    "quart": "qt", "quarts": "qt",
    "gallon": "gal", "gallons": "gal",
    # data
    "byte": "b", "bytes": "b",
    # speed
    "mps": "m/s", "kph": "km/h", "kmh": "km/h", "kmph": "km/h",
    "kt": "kn", "kts": "kn", "knot": "kn", "knots": "kn",
    # time
    "sec": "s", "secs": "s", "second": "s", "seconds": "s",
    "mins": "min", "minute": "min", "minutes": "min",
    "hr": "h", "hrs": "h", "hour": "h", "hours": "h",
    "day": "d", "days": "d",
    "week": "wk", "weeks": "wk", "wks": "wk",
}

_UNIT_CATEGORY: dict[str, str] = {}
for _cat, _table in _LINEAR_UNITS.items():
    for _u in _table:
        _UNIT_CATEGORY[_u] = _cat
for _tu in ("c", "f", "k"):
    _UNIT_CATEGORY[_tu] = "temperature"

CITY_TIMEZONES: dict[str, tuple[str, str]] = {
    "utc": ("UTC", "UTC"),
    "gmt": ("UTC", "GMT/UTC"),
    "tokyo": ("Asia/Tokyo", "Tokyo"),
    "london": ("Europe/London", "London"),
    "new york": ("America/New_York", "New York"),
    "nyc": ("America/New_York", "New York"),
    "los angeles": ("America/Los_Angeles", "Los Angeles"),
    "la": ("America/Los_Angeles", "Los Angeles"),
    "san francisco": ("America/Los_Angeles", "San Francisco"),
    "sf": ("America/Los_Angeles", "San Francisco"),
    "paris": ("Europe/Paris", "Paris"),
    "berlin": ("Europe/Berlin", "Berlin"),
    "stockholm": ("Europe/Stockholm", "Stockholm"),
    "sydney": ("Australia/Sydney", "Sydney"),
    "melbourne": ("Australia/Melbourne", "Melbourne"),
    "singapore": ("Asia/Singapore", "Singapore"),
    "dubai": ("Asia/Dubai", "Dubai"),
    "toronto": ("America/Toronto", "Toronto"),
    "vancouver": ("America/Vancouver", "Vancouver"),
    "chicago": ("America/Chicago", "Chicago"),
    "seattle": ("America/Los_Angeles", "Seattle"),
    "miami": ("America/New_York", "Miami"),
    "denver": ("America/Denver", "Denver"),
    "madrid": ("Europe/Madrid", "Madrid"),
    "rome": ("Europe/Rome", "Rome"),
    "amsterdam": ("Europe/Amsterdam", "Amsterdam"),
    "zurich": ("Europe/Zurich", "Zurich"),
    "lisbon": ("Europe/Lisbon", "Lisbon"),
    "dublin": ("Europe/Dublin", "Dublin"),
    "seoul": ("Asia/Seoul", "Seoul"),
    "hong kong": ("Asia/Hong_Kong", "Hong Kong"),
    "bangkok": ("Asia/Bangkok", "Bangkok"),
    "mumbai": ("Asia/Kolkata", "Mumbai"),
    "delhi": ("Asia/Kolkata", "Delhi"),
    "sao paulo": ("America/Sao_Paulo", "Sao Paulo"),
    "mexico city": ("America/Mexico_City", "Mexico City"),
    "cairo": ("Africa/Cairo", "Cairo"),
    "johannesburg": ("Africa/Johannesburg", "Johannesburg"),
    "auckland": ("Pacific/Auckland", "Auckland"),
    "honolulu": ("Pacific/Honolulu", "Honolulu"),
    "est": ("America/New_York", "Eastern Time"),
    "pst": ("America/Los_Angeles", "Pacific Time"),
    "cet": ("Europe/Paris", "Central European Time"),
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_sios_home(sios_home: Path | str | None = None) -> Path:
    if sios_home is not None:
        return Path(sios_home).expanduser().resolve()
    env = os.environ.get("SIOS_HOME")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".sios").resolve()


def _history_path(sios_home: Path) -> Path:
    return sios_home / "calc_history.json"


def _write_json_0600(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    raw = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
        os.chmod(str(tmp), 0o600)
        os.replace(str(tmp), str(path))
        os.chmod(str(path), 0o600)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_history(sios_home: Path) -> list[dict[str, Any]]:
    path = _history_path(sios_home)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        entries = data.get("entries") if isinstance(data, dict) else []
        return entries if isinstance(entries, list) else []
    except Exception:
        return []


def _record_history(sios_home: Path, query: str, kind: str, result_text: str) -> None:
    entries = _read_history(sios_home)
    entries.insert(
        0,
        {
            "query": query,
            "kind": kind,
            "result": result_text,
            "at": _utc_now(),
        },
    )
    entries = entries[:MAX_HISTORY_ENTRIES]
    _write_json_0600(_history_path(sios_home), {"entries": entries})


def _fmt_number(val: float) -> str:
    if abs(val) < 1e-12:
        val = 0.0
    if abs(val - round(val)) < 1e-9 and abs(val) < 1e15:
        return str(int(round(val)))
    return f"{val:.6f}".rstrip("0").rstrip(".")


def _normalize_unit(raw: str) -> str | None:
    key = raw.strip().lower()
    if key in _UNIT_CATEGORY:
        return key
    mapped = _UNIT_ALIASES.get(key)
    if mapped and mapped in _UNIT_CATEGORY:
        return mapped
    return None


def _convert_temperature(value: float, src: str, dst: str) -> float:
    if src == dst:
        return value
    if src == "c":
        c_val = value
    elif src == "f":
        c_val = (value - 32.0) * 5.0 / 9.0
    else:
        c_val = value - 273.15

    if dst == "c":
        return c_val
    if dst == "f":
        return c_val * 9.0 / 5.0 + 32.0
    return c_val + 273.15


def _try_unit_conversion(cleaned: str) -> dict[str, Any] | None:
    m = re.match(
        r"^(?:convert\s+)?([+-]?\d+(?:\.\d+)?)\s*([°A-Za-z/]+(?:\s+ton)?)\s+(?:to|in|into|as)\s+([°A-Za-z/]+(?:\s+ton)?)$",
        cleaned,
        re.I,
    )
    if not m:
        return None
    val = float(m.group(1))
    src_u = _normalize_unit(m.group(2))
    dst_u = _normalize_unit(m.group(3))
    if not src_u or not dst_u:
        return None
    src_cat = _UNIT_CATEGORY[src_u]
    dst_cat = _UNIT_CATEGORY[dst_u]
    if src_cat != dst_cat:
        return {
            "ok": False,
            "error": f"Cannot convert {src_u} ({src_cat}) to {dst_u} ({dst_cat}).",
        }
    if src_cat == "temperature":
        out = _convert_temperature(val, src_u, dst_u)
    else:
        base_val = val * _LINEAR_UNITS[src_cat][src_u]
        out = base_val / _LINEAR_UNITS[src_cat][dst_u]

    res_str = f"{_fmt_number(out)} {dst_u}"
    return {
        "ok": True,
        "kind": "unit",
        "category": src_cat,
        "value": round(out, 9),
        "unit": dst_u,
        "result": res_str,
        "summary": f"{_fmt_number(val)} {src_u} = {res_str}",
    }


def _resolve_timezone(raw: str) -> tuple[ZoneInfo, str] | None:
    token = raw.strip().strip("?!.,")
    if not token:
        return None
    low = re.sub(r"\s+", " ", token.lower())
    if low in CITY_TIMEZONES:
        iana, label = CITY_TIMEZONES[low]
        return ZoneInfo(iana), label
    try:
        return ZoneInfo(token), token
    except ZoneInfoNotFoundError:
        return None


def _try_timezone_query(cleaned: str) -> dict[str, Any] | None:
    # 1) Convert specific time: "14:00 UTC in New York" or "9:30 am London to Tokyo"
    m_conv = re.match(
        r"^(?:convert\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s+([A-Za-z/_\-\s]+?)\s+(?:in|to|at)\s+([A-Za-z/_\-\s]+)$",
        cleaned,
        re.I,
    )
    if m_conv:
        hour = int(m_conv.group(1))
        minute = int(m_conv.group(2) or "0")
        ampm = (m_conv.group(3) or "").lower()
        src_tz_info = _resolve_timezone(m_conv.group(4))
        dst_tz_info = _resolve_timezone(m_conv.group(5))
        if src_tz_info and dst_tz_info and 0 <= minute <= 59:
            if ampm == "pm" and 1 <= hour <= 11:
                hour += 12
            elif ampm == "am" and hour == 12:
                hour = 0
            if 0 <= hour <= 23:
                src_zi, src_label = src_tz_info
                dst_zi, dst_label = dst_tz_info
                now_src = datetime.now(src_zi)
                src_dt = now_src.replace(hour=hour, minute=minute, second=0, microsecond=0)
                dst_dt = src_dt.astimezone(dst_zi)
                res_text = dst_dt.strftime("%H:%M (%Z, %a)")
                return {
                    "ok": True,
                    "kind": "timezone",
                    "source_time": src_dt.strftime("%H:%M %Z"),
                    "target_time": dst_dt.strftime("%H:%M %Z"),
                    "timezone": str(dst_zi.key),
                    "result": res_text,
                    "summary": f"{src_dt.strftime('%H:%M')} in {src_label} is {res_text} in {dst_label}.",
                }

    # 1b) Local current time (EN/FR/RU, typo-tolerant & natural phrasing)
    from sios.core.text_norm import normalize_domain_typos

    norm_time = normalize_domain_typos(cleaned)
    if re.match(
        r"^(?:(?:(?:can\s+you\s+|please\s+)?tell\s+me\s+)?what(?:'?s|\s+is)?\s+(?:the\s+)?(?:current\s+)?time(?:\s+(?:is\s+it|it\s+is))?(?:\s+(?:now|right\s+now|rn))?"
        r"|current\s+time"
        r"|(?:tu\s+peux\s+me\s+dire\s+)?(?:l['’]heure|quelle\s+heure\s+(?:est[\s-]?il|il\s+est)(?:\s+(?:maintenant|la))?|il\s+est\s+quelle\s+heure(?:\s+(?:maintenant|la))?)"
        r"|(?:подскажи(?:\s+пожалуйста)?\s+)?(?:который\s+(?:сейчас\s+)?час|сколько\s+(?:сейчас\s+)?времени|какое\s+(?:сейчас\s+)?время))[?!.\s]*$",
        norm_time,
        re.I,
    ):
        now_local = datetime.now().astimezone()
        tz_label = now_local.tzname() or "local"
        res_text = now_local.strftime(f"%H:%M ({tz_label}, %Y-%m-%d)")
        return {
            "ok": True,
            "kind": "timezone",
            "timezone": tz_label,
            "city": "Local",
            "result": res_text,
            "summary": f"Current local time: {res_text}.",
        }

    # 2) Current world clock: "what time is it in Tokyo" / "time in London" / "clock Asia/Tokyo"
    m_now = re.match(
        r"^(?:what(?:'s|\s+is)?\s+(?:the\s+)?time\s+(?:is\s+it\s+)?in|time\s+in|clock\s+(?:in\s+)?)\s*(.+)$",
        cleaned,
        re.I,
    )
    if m_now:
        resolved = _resolve_timezone(m_now.group(1))
        if resolved:
            zi, label = resolved
            now_dt = datetime.now(zi)
            res_text = now_dt.strftime("%H:%M (%Z, %Y-%m-%d)")
            return {
                "ok": True,
                "kind": "timezone",
                "timezone": str(zi.key),
                "city": label,
                "result": res_text,
                "summary": f"Current time in {label} ({zi.key}): {res_text}.",
            }
        return {
            "ok": False,
            "error": f"Unknown city or IANA timezone: '{m_now.group(1).strip()}'. Try Tokyo, London, New York, Paris, UTC, or an IANA zone like Asia/Tokyo.",
        }

    return None


def _try_percentage_phrase(cleaned: str) -> dict[str, Any] | None:
    # "15% of 240"
    m_of = re.match(r"^([+-]?\d+(?:\.\d+)?)\s*%\s+of\s+([+-]?\d+(?:\.\d+)?)$", cleaned, re.I)
    if m_of:
        pct = float(m_of.group(1))
        base = float(m_of.group(2))
        val = base * (pct / 100.0)
        res = _fmt_number(val)
        return {
            "ok": True,
            "kind": "math",
            "value": val,
            "result": res,
            "summary": f"{_fmt_number(pct)}% of {_fmt_number(base)} = {res}",
        }

    # "add 20% to 80" or "80 + 20%"
    m_add = re.match(r"^add\s+([+-]?\d+(?:\.\d+)?)\s*%\s+to\s+([+-]?\d+(?:\.\d+)?)$", cleaned, re.I)
    m_add2 = re.match(r"^([+-]?\d+(?:\.\d+)?)\s*\+\s*([+-]?\d+(?:\.\d+)?)\s*%$", cleaned, re.I)
    if m_add or m_add2:
        if m_add:
            pct, base = float(m_add.group(1)), float(m_add.group(2))
        else:
            assert m_add2 is not None
            base, pct = float(m_add2.group(1)), float(m_add2.group(2))
        val = base * (1.0 + pct / 100.0)
        res = _fmt_number(val)
        return {
            "ok": True,
            "kind": "math",
            "value": val,
            "result": res,
            "summary": f"{_fmt_number(base)} + {_fmt_number(pct)}% = {res}",
        }

    # "subtract 15% from 200" or "take 15% off 200" or "200 - 15%"
    m_sub = re.match(
        r"^(?:subtract|take|remove)\s+([+-]?\d+(?:\.\d+)?)\s*%\s+(?:from|off)\s+([+-]?\d+(?:\.\d+)?)$",
        cleaned,
        re.I,
    )
    m_sub2 = re.match(r"^([+-]?\d+(?:\.\d+)?)\s*-\s*([+-]?\d+(?:\.\d+)?)\s*%$", cleaned, re.I)
    if m_sub or m_sub2:
        if m_sub:
            pct, base = float(m_sub.group(1)), float(m_sub.group(2))
        else:
            assert m_sub2 is not None
            base, pct = float(m_sub2.group(1)), float(m_sub2.group(2))
        val = base * (1.0 - pct / 100.0)
        res = _fmt_number(val)
        return {
            "ok": True,
            "kind": "math",
            "value": val,
            "result": res,
            "summary": f"{_fmt_number(base)} - {_fmt_number(pct)}% = {res}",
        }

    # "split 185 by 4" / "split 185 between 4"
    m_split = re.match(
        r"^split\s+([+-]?\d+(?:\.\d+)?)\s+(?:by|between|among|into)\s+([+-]?\d+(?:\.\d+)?)$",
        cleaned,
        re.I,
    )
    if m_split:
        total = float(m_split.group(1))
        parts = float(m_split.group(2))
        if parts == 0:
            return {"ok": False, "error": "Cannot divide by zero."}
        val = total / parts
        res = _fmt_number(val)
        return {
            "ok": True,
            "kind": "math",
            "value": val,
            "result": res,
            "summary": f"Split {_fmt_number(total)} by {_fmt_number(parts)} = {res} each",
        }

    return None


def _eval_ast_node(node: ast.AST) -> float:
    if isinstance(node, ast.Expression):
        return _eval_ast_node(node.body)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise ValueError("Only numeric constants are allowed.")
        return float(node.value)
    if isinstance(node, ast.UnaryOp):
        val = _eval_ast_node(node.operand)
        if isinstance(node.op, ast.UAdd):
            return +val
        if isinstance(node.op, ast.USub):
            return -val
        raise ValueError("Unsupported unary operator.")
    if isinstance(node, ast.BinOp):
        left = _eval_ast_node(node.left)
        right = _eval_ast_node(node.right)
        if isinstance(node.op, ast.Add):
            res = left + right
        elif isinstance(node.op, ast.Sub):
            res = left - right
        elif isinstance(node.op, ast.Mult):
            res = left * right
        elif isinstance(node.op, ast.Div):
            if right == 0:
                raise ValueError("Division by zero.")
            res = left / right
        elif isinstance(node.op, ast.FloorDiv):
            if right == 0:
                raise ValueError("Division by zero.")
            res = left // right
        elif isinstance(node.op, ast.Mod):
            if right == 0:
                raise ValueError("Modulo by zero.")
            res = left % right
        elif isinstance(node.op, ast.Pow):
            if abs(right) > MAX_EXPONENT:
                raise ValueError(f"Exponent too large (max {MAX_EXPONENT}).")
            if abs(left) > 1e6 and abs(right) > 10:
                raise ValueError("Power result would exceed safe numeric limits.")
            res = float(left**right)
        else:
            raise ValueError("Unsupported binary operator.")
        if math.isnan(res) or math.isinf(res) or abs(res) > MAX_RESULT_ABS:
            raise ValueError("Result exceeds safe numeric bounds.")
        return res
    raise ValueError("Only safe arithmetic expressions are allowed.")


def _eval_safe_arithmetic(expr: str) -> dict[str, Any]:
    expr_clean = expr.replace("^", "**").replace("×", "*").replace("÷", "/")
    try:
        tree = ast.parse(expr_clean, mode="eval")
    except SyntaxError:
        return {
            "ok": False,
            "error": "Could not understand that calculation. Try e.g. '15% of 240', '100 km to miles', 'what time is it in Tokyo', or '(12 + 8) * 3'.",
        }
    nodes = list(ast.walk(tree))
    if len(nodes) > MAX_AST_NODES:
        return {"ok": False, "error": "Expression is too complex."}
    try:
        val = _eval_ast_node(tree)
    except (ValueError, OverflowError) as exc:
        return {"ok": False, "error": f"Refused: {exc}"}

    res = _fmt_number(val)
    return {
        "ok": True,
        "kind": "math",
        "value": val,
        "result": res,
        "summary": f"{expr} = {res}",
    }


def evaluate_query(
    query: str,
    *,
    save_history: bool = True,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Evaluate a safe math, percentage, unit conversion, or timezone query offline."""
    raw = str(query or "").strip()
    if not raw:
        return {"ok": False, "error": "Please enter a calculation, unit conversion, or city timezone."}
    if len(raw) > MAX_QUERY_LEN:
        return {"ok": False, "error": f"Query is too long (max {MAX_QUERY_LEN} characters)."}

    cleaned = raw.strip().rstrip("?!").strip()
    cleaned = re.sub(r"^(?:calculate|compute|calc|what(?:'s|\s+is))\s+", "", cleaned, flags=re.I).strip()

    # 1) Timezone / world clock
    tz_res = _try_timezone_query(raw.strip().rstrip("?!").strip())
    if tz_res is not None:
        if tz_res.get("ok") and save_history:
            _record_history(_resolve_sios_home(sios_home), raw, "timezone", str(tz_res["result"]))
        return tz_res

    # 2) Percentage / split phrases
    pct_res = _try_percentage_phrase(cleaned)
    if pct_res is not None:
        if pct_res.get("ok") and save_history:
            _record_history(_resolve_sios_home(sios_home), raw, "math", str(pct_res["result"]))
        return pct_res

    # 3) Unit conversion
    unit_res = _try_unit_conversion(cleaned)
    if unit_res is not None:
        if unit_res.get("ok") and save_history:
            _record_history(_resolve_sios_home(sios_home), raw, "unit", str(unit_res["result"]))
        return unit_res

    # 4) Safe AST arithmetic
    math_res = _eval_safe_arithmetic(cleaned)
    if math_res.get("ok") and save_history:
        _record_history(_resolve_sios_home(sios_home), raw, "math", str(math_res["result"]))
    return math_res


def get_calc_history(
    *,
    sios_home: Path | str | None = None,
) -> dict[str, Any]:
    """Return the last 20 local calculator queries."""
    sios_real = _resolve_sios_home(sios_home)
    entries = _read_history(sios_real)
    return {
        "ok": True,
        "count": len(entries),
        "entries": entries,
        "summary": (
            f"{len(entries)} recent local calculation(s)."
            if entries
            else "No recent calculations yet. Try '100 km to miles', '15% of 240', or 'what time is it in Tokyo'."
        ),
    }
