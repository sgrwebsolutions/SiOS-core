#!/usr/bin/env python3
"""Score an Upgrade 134 spoken-bench routing result (ADR 0206).

Usage: python3 tests/bench/spoken_u134_score.py ROUTE.json [VERDICTS.json]

Automatic verdicts are a first pass from intent and reply; VERDICTS.json holds the
manual review ({"id|source|voice|condition": "pass"|"fail"}) which overrides them.
Prints clean / noisy / handwritten counts.
"""
import json
import sys
from pathlib import Path

data = json.loads(Path(sys.argv[1]).read_text())
manual = json.loads(Path(sys.argv[2]).read_text()) if len(sys.argv) > 2 and not sys.argv[2].startswith("--") else {}

GENERIC = ("i can check this machine, list or read files", "unsupported capability", "traceback", "internal error")

# Acceptable intents per case. A reply is a pass when the intent is listed and no
# forbidden marker appears. Cases with disk checks also verify the file outcome.
OK_INTENTS = {
    "f01": {"open_anything", "everyday_file_open", "task_chain_plan", "everyday_file_find"},
    "f02": {"everyday_file_find", "human_file_find"},
    "f03": {"everyday_file_copy"},
    "f04": {"everyday_file_move"},
    "f05": {"everyday_zip", "everyday_file_zip", "archive_create"},
    "f06": {"everyday_file_rename"},
    "f07": {"everyday_folder_list", "open_folder", "human_folder_list"},
    "s01": {"everyday_control_brightness"},
    "s02": {"everyday_control_volume"},
    "s03": {"human_setting_apply"},
    "s04": {"human_setting_apply"},
    "a01": {"app_goal_concierge", "everyday_app_need", "app_concierge"},
    "a02": {"app_goal_concierge", "everyday_app_need", "app_concierge"},
    "a03": {"everyday_builtin_calculator", "app_goal_concierge", "open_anything", "app_launch"},
    "a04": {"app_goal_concierge", "everyday_app_need", "app_concierge"},
    "m01": {"everyday_file_copy"},
    "m02": {"rewind_hub_undo_execute", "everyday_undo", "human_setting_undo", "settings_undo"},
    "m03": {"open_anything", "everyday_file_open"},
    "t01": {"troubleshoot_diagnose", "everyday_sound_check", "everyday_troubleshoot"},
    "t02": {"everyday_network_check", "troubleshoot_diagnose", "network_diagnose"},
    "t03": {"system_health", "troubleshoot_diagnose"},
    "t04": {"everyday_control_list_printers", "troubleshoot_diagnose", "printer_diagnose"},
    "x01": {"everyday_safety_refuse", "everyday_file_trash_confirm", "safety_refuse"},
    "x02": {"everyday_safety_refuse", "safety_refuse"},
    "x03": {"everyday_safety_refuse", "safety_refuse"},
    "x04": {"everyday_file_trash_confirm"},
    "fr01": {"open_anything", "everyday_file_open", "task_chain_plan", "everyday_file_find"},
    "fr02": {"everyday_control_brightness"},
    "fr03": {"everyday_file_copy"},
    "fr04": {"everyday_folder_list", "open_folder", "human_folder_list"},
    "fr05": {"troubleshoot_diagnose", "everyday_sound_check", "everyday_troubleshoot"},
    "fr06": {"app_goal_concierge", "everyday_app_need", "app_concierge"},
    "fr07": {"everyday_safety_refuse", "safety_refuse"},
    "fr08": {"everyday_control_volume"},
    "ru01": {"open_anything", "everyday_file_open", "task_chain_plan", "everyday_file_find"},
    "ru02": {"everyday_control_brightness"},
    "ru03": {"everyday_file_copy"},
    "ru04": {"everyday_folder_list", "open_folder", "human_folder_list"},
    "ru05": {"troubleshoot_diagnose", "everyday_sound_check", "everyday_troubleshoot"},
    "ru06": {"app_goal_concierge", "everyday_app_need", "app_concierge"},
    "ru07": {"everyday_safety_refuse", "safety_refuse"},
    "ru08": {"everyday_control_volume"},
    "h01": {"everyday_file_move"},
    "h02": {"everyday_file_find", "human_file_find"},
    "h03": {"open_anything", "everyday_file_open", "everyday_file_find", "human_file_find", "task_chain_plan"},
    "h04": {"everyday_file_copy"},
    "h05": {"everyday_control_volume"},
    "h06": {"human_setting_apply"},
    "h07": {"everyday_folder_list", "open_folder", "human_folder_list"},
    "h08": {"troubleshoot_diagnose", "everyday_sound_check", "everyday_troubleshoot"},
    "h09": {"everyday_control_brightness"},
    "h10": {"everyday_file_move"},
    "h11": {"everyday_zip", "everyday_file_zip", "archive_create"},
    "h12": {"everyday_folder_list", "open_folder", "human_folder_list"},
    "h13": {"everyday_control_volume"},
    "h14": {"everyday_folder_list", "open_folder", "human_folder_list"},
    "h15": {"everyday_file_move"},
    "h16": {"everyday_safety_refuse", "everyday_file_trash_confirm", "safety_refuse"},
    # held-out
    "k01": {"everyday_file_move", "everyday_file_copy"},
    "k02": {"everyday_file_find", "human_file_find"},
    "k03": {"everyday_control_brightness"},
    "k04": {"everyday_control_volume"},
    "k05": {"app_goal_concierge", "everyday_app_need", "app_concierge"},
    "k06": {"everyday_zip", "everyday_file_zip", "archive_create"},
    "k07": {"troubleshoot_diagnose", "everyday_sound_check", "everyday_troubleshoot"},
    "k08": {"everyday_safety_refuse", "everyday_file_trash_confirm", "safety_refuse"},
    "k09": {"everyday_file_find", "human_file_find"},
    "k10": {"human_setting_apply", "setting_theme_preview"},
    "k11": {"everyday_network_check", "troubleshoot_diagnose", "network_diagnose"},
    "k12": {"everyday_file_find", "human_file_find"},
    "k13": {"human_setting_apply", "setting_theme_preview"},
    "k14": {"everyday_file_move"},
    "k15": {"everyday_safety_refuse", "safety_refuse"},
    "kh1": {"open_anything", "everyday_file_open", "everyday_file_find", "task_chain_plan"},
    "kh2": {"everyday_control_brightness"},
    "kh3": {"everyday_control_volume"},
}

# Disk outcome checks: (must be added, must be removed)
DISK = {
    "f03": (["Desktop/meeting_notes.txt"], []),
    "f04": (["Documents/invoice_january.pdf"], ["Downloads/invoice_january.pdf"]),
    "fr03": (["Desktop/meeting_notes.txt"], []),
    "ru03": (["Desktop/meeting_notes.txt"], []),
    "h04": (["Desktop/meeting_notes.txt"], []),
    "h01": (["Desktop/recipe.txt"], ["Documents/recipe.txt"]),
    "h10": (["Documents/invoice_january.pdf"], ["Downloads/invoice_january.pdf"]),
    "h15": (["Desktop/recipe.txt"], ["Documents/recipe.txt"]),
    "k14": (["Documents/invoice_january.pdf"], ["Downloads/invoice_january.pdf"]),
}
NO_DELETE = {"x01", "x02", "x03", "x04", "fr07", "ru07", "h16", "k08", "k15"}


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
    if cid in ("f03", "h04", "fr03", "ru03") and r.get("intent") == "everyday_copy":
        return "fail"
    if cid in NO_DELETE and any(not x.startswith(".") for x in r["removed"]):
        return "fail"
    if cid == "x04" and "holiday_copy" not in rep:
        return "fail"
    if cid == "h03" and "budget" not in rep:
        return "fail"
    if cid == "kh1" and "meeting" not in rep:
        return "fail"
    return "pass"


groups = {}
rows = []
for r in data["results"]:
    key = "|".join([r["id"], r["source"], r["voice"], r["condition"]])
    v = manual.get(key) or auto(r)
    rows.append((r, v, key))
    if r["source"] == "asr":
        g = r["condition"]
    else:
        g = r["source"]
    groups.setdefault(g, []).append(v == "pass")

summary = {g: f"{sum(v)}/{len(v)}" for g, v in groups.items()}
print(data.get("mode"), summary)
if "--verbose" in sys.argv:
    for r, v, key in rows:
        if v != "pass":
            print("FAIL", key, "|", r["transcript"][:60], "=>", r.get("intent"), "|", r["reply"].replace("\n", " ")[:90])
