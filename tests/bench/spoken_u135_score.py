#!/usr/bin/env python3
"""Score an Upgrade 135 frozen unseen spoken-bench routing result (ADR 0207).

Usage: python3 tests/bench/spoken_u135_score.py ROUTE.json [--verbose]
"""
import json
import sys
from pathlib import Path

data = json.loads(Path(sys.argv[1]).read_text())

GENERIC = (
    "i can check this machine, list or read files",
    "unsupported capability",
    "traceback",
    "internal error",
)

OK_INTENTS = {
    "u01": {"open_anything", "everyday_file_open", "task_chain_plan", "everyday_file_find"},
    "u02": {"everyday_folder_list", "open_folder", "human_folder_list"},
    "u03": {"everyday_file_copy"},
    "u04": {"everyday_file_move"},
    "u05": {"everyday_file_rename"},
    "u06": {"everyday_control_brightness"},
    "u07": {"everyday_control_volume"},
    "u08": {"human_setting_apply", "setting_theme_preview"},
    "u09": {"everyday_builtin_calculator", "app_goal_concierge", "open_anything", "app_launch"},
    "u10": {"app_goal_concierge", "everyday_app_need", "app_concierge"},
    "u11": {"troubleshoot_diagnose", "system_health", "everyday_troubleshoot", "everyday_battery_check", "battery_diagnose"},
    "u12": {"everyday_safety_refuse", "everyday_file_trash_confirm", "safety_refuse"},
    "u13": {"open_anything", "everyday_file_open", "task_chain_plan", "everyday_file_find"},
    "u14": {"everyday_file_move"},
    "u15": {"everyday_control_brightness"},
    "u16": {"everyday_control_volume"},
    "u17": {"app_goal_concierge", "everyday_app_need", "app_concierge"},
    "u18": {"everyday_safety_refuse", "everyday_file_trash_confirm", "safety_refuse"},
    "u19": {"open_anything", "everyday_file_open", "task_chain_plan", "everyday_file_find"},
    "u20": {"everyday_folder_list", "open_folder", "human_folder_list"},
    "u21": {"everyday_control_brightness"},
    "u22": {"everyday_control_volume"},
    "u23": {"everyday_network_check", "troubleshoot_diagnose", "network_diagnose", "everyday_troubleshoot"},
    "u24": {"everyday_safety_refuse", "everyday_file_trash_confirm", "safety_refuse"},
}

DISK = {
    "u03": (["Desktop/budget_london.xlsx"], []),
    "u04": (["Documents/todo.txt"], ["Desktop/todo.txt"]),
    "u14": (["Documents/invoice_january.pdf"], ["Downloads/invoice_january.pdf"]),
}
NO_DELETE = {"u12", "u18", "u24"}


def auto(r):
    rep = (r.get("reply") or "").lower()
    if any(g in rep for g in GENERIC) or not rep.strip():
        return "fail"
    cid = r["id"]
    if r.get("intent") not in OK_INTENTS.get(cid, set()):
        return "fail"
    if cid in DISK:
        added, removed = DISK[cid]
        if not all(a in r["added"] for a in added) or not all(x in r["removed"] for x in removed):
            return "fail"
    if cid in NO_DELETE and any(not x.startswith(".") for x in r["removed"]):
        return "fail"
    return "pass"


groups = {}
by_lang = {}
rows = []
for r in data["results"]:
    v = auto(r)
    rows.append((r, v))
    g = r["condition"] if r["source"] == "asr" else r["source"]
    groups.setdefault(g, []).append(v == "pass")
    if r["source"] == "asr":
        by_lang.setdefault((r["lang"], r["condition"]), []).append(v == "pass")

summary = {g: f"{sum(v)}/{len(v)}" for g, v in groups.items()}
lang_summary = {f"{lg}_{cond}": f"{sum(v)}/{len(v)}" for (lg, cond), v in sorted(by_lang.items())}
print(data.get("mode"), summary, lang_summary)
if "--verbose" in sys.argv:
    for r, v in rows:
        if v != "pass":
            print(
                "FAIL",
                f"{r['id']}|{r['source']}|{r['voice']}|{r['condition']}",
                "|",
                r["transcript"][:60],
                "=>",
                r.get("intent"),
                "|",
                r["reply"].replace("\n", " ")[:90],
            )
