"""CLI for SiOS Borrow Power: `sios power status|borrow|lend|limits`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from sios.power.config import CONSENT_COPY_EN, load_power_settings, read_power_privacy_log, save_power_settings
from sios.power.credits import FairShareLedger


def cmd_power(args: argparse.Namespace) -> int:
    base = Path(args.power_dir) if getattr(args, "power_dir", None) else None
    action = getattr(args, "power_action", "status") or "status"
    as_json = bool(getattr(args, "json", False))
    st = load_power_settings(base)
    led = FairShareLedger(base)

    if action == "status":
        from sios.power.network_exec import get_power_live_status

        net_live = get_power_live_status(base)
        data = {
            "settings": st.to_dict(),
            "credits": led.summary(),
            "network": net_live,
            "privacy_events": len(read_power_privacy_log(base)),
            "consent_copy": CONSENT_COPY_EN,
        }
        if as_json:
            print(json.dumps(data, indent=2))
        else:
            print(f"Borrow Power: {'ON' if st.borrow_enabled else 'OFF'}  |  Lend Power: {'ON' if st.lend_enabled else 'OFF'}")
            print(f"Fair-share credits: {led.balance:.1f} (free baseline: {led.summary()['free_baseline']:.0f}, earned: {led.summary()['earned_total']:.1f}, spent: {led.summary()['spent_total']:.1f})")
            lim = st.limits
            print(f"Lender limits: idle_only={lim.only_when_idle}, plugged_only={lim.only_when_plugged_in}, cpu<={lim.max_cpu_pct}%, gpu<={lim.max_gpu_pct}%, temp<={lim.max_temp_c}C, hours={lim.start_hour}:00-{lim.end_hour}:00")
        return 0

    if action == "borrow":
        val = (getattr(args, "toggle", None) or "on").lower()
        st.borrow_enabled = val in ("on", "true", "yes", "1")
        save_power_settings(st, base)
        msg = f"Borrow Power is now {'ON' if st.borrow_enabled else 'OFF'}. {CONSENT_COPY_EN if st.borrow_enabled else ''}".strip()
        print(json.dumps({"borrow_enabled": st.borrow_enabled, "message": msg}) if as_json else msg)
        return 0

    if action == "lend":
        val = (getattr(args, "toggle", None) or "on").lower()
        st.lend_enabled = val in ("on", "true", "yes", "1")
        if getattr(args, "night", False):
            st.limits.start_hour = 22
            st.limits.end_hour = 7
        if getattr(args, "max_cpu", None) is not None:
            st.limits.max_cpu_pct = int(args.max_cpu)
        if getattr(args, "max_gpu", None) is not None:
            st.limits.max_gpu_pct = int(args.max_gpu)
        if getattr(args, "max_temp", None) is not None:
            st.limits.max_temp_c = int(args.max_temp)
        save_power_settings(st, base)
        msg = f"Lend Power is now {'ON' if st.lend_enabled else 'OFF'} (pauses instantly when you use the PC; hours {st.limits.start_hour}:00-{st.limits.end_hour}:00)."
        print(json.dumps({"lend_enabled": st.lend_enabled, "limits": st.limits.to_dict(), "message": msg}) if as_json else msg)
        return 0

    if action == "limits":
        if getattr(args, "max_cpu", None) is not None: st.limits.max_cpu_pct = int(args.max_cpu)
        if getattr(args, "max_gpu", None) is not None: st.limits.max_gpu_pct = int(args.max_gpu)
        if getattr(args, "max_temp", None) is not None: st.limits.max_temp_c = int(args.max_temp)
        if getattr(args, "max_bw", None) is not None: st.limits.max_bandwidth_mbps = int(args.max_bw)
        if getattr(args, "night", False): st.limits.start_hour, st.limits.end_hour = 22, 7
        if getattr(args, "hours", None):
            parts = str(args.hours).split("-")
            if len(parts) == 2:
                st.limits.start_hour, st.limits.end_hour = int(parts[0]), int(parts[1])
        save_power_settings(st, base)
        print(json.dumps(st.limits.to_dict(), indent=2) if as_json else f"Updated lender limits: {st.limits.to_dict()}")
        return 0

    return 1


def register_power_cli(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("power", help="Borrow or lend spare compute power over Ants (encrypted, sandboxed)")
    p.add_argument("power_action", nargs="?", choices=["status", "borrow", "lend", "limits"], default="status")
    p.add_argument("toggle", nargs="?", choices=["on", "off"], help="Turn borrow or lend on/off")
    p.add_argument("--night", action="store_true", help="Restrict lending to night hours (22:00-07:00)")
    p.add_argument("--hours", help="Allowed lending hours as START-END (e.g. 22-7)")
    p.add_argument("--max-cpu", type=int)
    p.add_argument("--max-gpu", type=int)
    p.add_argument("--max-temp", type=int)
    p.add_argument("--max-bw", type=int)
    p.add_argument("--power-dir", help="Override power state directory")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_power)
