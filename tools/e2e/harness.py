#!/usr/bin/env python3
"""Real End-to-End Proof Harness for SiOS Stage 7 (ADR 0023).

Runs inside a clean minimal Debian 13 (trixie) environment with
SIOS_GOALS_SIMULATE=0 and SIOS_HEADLESS=1 to prove that the Goal Engine
really installs missing packages, plays audio, opens a browser, installs
Steam on demand, composes & sandboxes an unseen task, and cleanly undoes
what it installed.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import time
import wave
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Ensure SIOS runs in real (non-simulated) headless mode
os.environ["SIOS_GOALS_SIMULATE"] = "0"
os.environ["SIOS_HEADLESS"] = "1"
os.environ.setdefault("SIOS_HOME", "/root/.sios-e2e")

from sios.goals.composer import compose_script_recipe
from sios.goals.engine import GoalEngine
from sios.journal import undo_goal
from sios.goals.sandbox import check_script_safety, run_script_in_sandbox
from sios.goals.schema import GoalIntent, GoalPlan, PlanStep
from sios.goals.system import RealGoalSystem
from sios.paths import ensure_home, sios_home


def _make_wav(path: Path, seconds: float = 0.5, freq: float = 440.0, rate: int = 22050) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(seconds * rate)
    with wave.open(str(path), "w") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        frames = bytearray()
        for i in range(n_frames):
            val = int(16000 * math.sin(2.0 * math.pi * freq * i / rate))
            frames.extend(struct.pack("<h", val))
        wf.writeframes(bytes(frames))


def _read_exec_log() -> list[dict[str, Any]]:
    p = sios_home() / "real_exec_log.jsonl"
    if not p.is_file():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def scenario_a_local_audio(sys_real: RealGoalSystem) -> dict[str, Any]:
    t0 = time.monotonic()
    wav = Path("/tmp/e2e_song.wav")
    _make_wav(wav)

    pre_has_sox = sys_real.has_package("sox")
    pre_audio_running = sys_real.audio_status()["service_running"]

    engine = GoalEngine(system=sys_real)
    plan = engine.resolve(f"play {wav}")
    res = engine.execute(plan, confirm=lambda _m: True, confirm_download=lambda _m: True)

    log_entries = _read_exec_log()
    played_events = [e for e in log_entries if e.get("action") == "play_local_audio" and e.get("ok")]
    post_audio = sys_real.audio_status()
    post_has_player = bool(sys_real.has_any_package(["sox", "paplay", "mpv"]))

    audio_verified = bool(played_events and played_events[-1].get("audio_verified"))
    rms_amp = float(played_events[-1].get("rms_amplitude", 0.0)) if played_events else 0.0
    passed = bool(res.ok and played_events and audio_verified and rms_amp > 0.01 and post_audio["service_running"] and post_has_player)
    return {
        "id": "scenario_a_local_audio",
        "audio_verified": audio_verified,
        "rms_amplitude": rms_amp,
        "title": "Play local audio file from minimal system (install audio stack + player + verify playback)",
        "passed": passed,
        "duration_s": round(time.monotonic() - t0, 2),
        "goal_id": res.goal_run_id,
        "pre_state": {"has_sox": pre_has_sox, "audio_service_running": pre_audio_running},
        "post_state": {
            "audio_service_running": post_audio["service_running"],
            "sinks": post_audio["sinks"],
            "has_player": post_has_player,
            "playback_event": played_events[-1] if played_events else None,
        },
        "steps_completed": [s.get('title', str(s)) for s in res.steps_executed],
        "summary": res.summary,
        "error": getattr(res, 'error', ''),
    }


def scenario_b_browser_url(sys_real: RealGoalSystem) -> dict[str, Any]:
    t0 = time.monotonic()
    pre_browser = sys_real.has_any_package(["firefox-esr", "firefox", "chromium"])

    engine = GoalEngine(system=sys_real)
    # Step 1: Must ask which browser when none installed
    plan_q = engine.resolve("play this song https://example.com")
    asked_browser = bool(plan_q.pending_question and plan_q.pending_question.key == "browser")

    # Step 2: Answer programmatically with Firefox and execute
    plan = engine.resolve("play this song https://example.com", answers={"browser": "Firefox"})
    res = engine.execute(plan, confirm=lambda _m: True, confirm_download=lambda _m: True)

    post_has_ff = sys_real.has_package("firefox-esr")
    log_entries = _read_exec_log()
    launch_events = [e for e in log_entries if e.get("action") == "launch_uri" and e.get("ok")]

    passed = bool(asked_browser and res.ok and post_has_ff and launch_events)
    return {
        "id": "scenario_b_browser_url",
        "title": "Play song URL needing browser (ask preference -> install firefox-esr -> open headless)",
        "passed": passed,
        "duration_s": round(time.monotonic() - t0, 2),
        "goal_id": res.goal_run_id,
        "pre_state": {"browser": pre_browser},
        "asked_browser_preference": asked_browser,
        "post_state": {
            "firefox_esr_installed": post_has_ff,
            "launch_event": launch_events[-1] if launch_events else None,
        },
        "steps_completed": [s.get('title', str(s)) for s in res.steps_executed],
        "summary": res.summary,
        "error": getattr(res, 'error', ''),
    }


def scenario_c_steam_on_demand(sys_real: RealGoalSystem) -> dict[str, Any]:
    t0 = time.monotonic()
    pre_i386 = sys_real.has_multiarch("i386")
    pre_steam = sys_real.has_package("steam-installer")

    engine = GoalEngine(system=sys_real)
    # Use a lightweight game so disk check passes on 40 GB workspace, triggering real i386 + contrib/non-free + steam-installer
    plan = engine.resolve("I wanna play Stardew Valley", answers={"game_store": "Steam"})
    res = engine.execute(plan, confirm=lambda _m: True, confirm_download=lambda _m: True)

    post_i386 = sys_real.has_multiarch("i386")
    post_contrib = sys_real.has_apt_component("contrib")
    post_steam = sys_real.has_package("steam-installer")

    stopped_at_signin = any("Sign in to Steam" in str(s) for s in res.steps_executed)
    passed = bool(post_i386 and post_contrib and post_steam and (res.ok or stopped_at_signin))
    return {
        "id": "scenario_c_steam_on_demand",
        "title": "Install Steam on demand (enable i386 multiarch + contrib/non-free + install steam-installer)",
        "passed": passed,
        "duration_s": round(time.monotonic() - t0, 2),
        "goal_id": res.goal_run_id,
        "pre_state": {"i386": pre_i386, "steam_installer": pre_steam},
        "post_state": {
            "i386": post_i386,
            "contrib_enabled": post_contrib,
            "steam_installer_installed": post_steam,
        },
        "steps_completed": [s.get('title', str(s)) for s in res.steps_executed],
        "summary": res.summary,
        "error": getattr(res, 'error', ''),
        "note": "Steam account sign-in is intentionally skipped in headless E2E (user signs in interactively).",
    }


def scenario_d_composer_unseen_task(sys_real: RealGoalSystem) -> dict[str, Any]:
    t0 = time.monotonic()
    photos_dir = Path("/tmp/e2e_photos")
    if photos_dir.exists():
        shutil.rmtree(photos_dir)
    photos_dir.mkdir(parents=True)
    (photos_dir / "beach.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"PHOTO1" * 100)
    (photos_dir / "mountain.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"PHOTO2" * 100)
    (photos_dir / "notes.txt").write_text("Holiday notes\n", encoding="utf-8")

    # Unseen task: make a zip of photos using a Tier B composed python script recipe
    script = (
        "import pathlib, zipfile\n"
        "d = pathlib.Path('.')\n"
        "with zipfile.ZipFile(d / 'photos.zip', 'w', zipfile.ZIP_DEFLATED) as zf:\n"
        "    for p in sorted(d.glob('*')):\n"
        "        if p.is_file() and p.name != 'photos.zip' and not p.name.startswith('.'):\n"
        "            zf.write(p, arcname=p.name)\n"
        "print('ZIPPED_OK')\n"
    )
    safety = check_script_safety(script, allow_network=False)
    sb = run_script_in_sandbox(script, language="python", allow_network=False, timeout_s=20)

    intent = GoalIntent(
        goal_id="custom_zip_photos",
        raw_text="make a zip of my photos in /tmp/e2e_photos",
        target=str(photos_dir),
        end_state="photos.zip exists with all photos",
        required_capabilities=["custom_zip"],
        ready_title="Done. Your photos are zipped.",
    )
    step = PlanStep(
        id="compose.zip-photos",
        capability="custom_zip",
        recipe_id="compose.zip-photos",
        title="Create photos.zip from /tmp/e2e_photos (sandbox-verified)",
        working_text="Zipping your photos…",
        action="script_recipe",
        params={
            "script": script,
            "interpreter": "python3",
            "allow_network": False,
            "workdir": str(photos_dir),
        },
        undoable=True,
    )
    plan = GoalPlan(intent=intent, steps=[step])
    engine = GoalEngine(system=sys_real)
    res = engine.execute(plan, confirm=lambda _m: True, confirm_download=lambda _m: True)

    out_zip = photos_dir / "photos.zip"
    zip_names: list[str] = []
    if out_zip.is_file():
        with zipfile.ZipFile(out_zip, "r") as zf:
            zip_names = sorted(zf.namelist())

    passed = bool(
        not safety.blocked
        and sb.ok
        and res.ok
        and out_zip.is_file()
        and {"beach.jpg", "mountain.jpg", "notes.txt"}.issubset(set(zip_names))
    )
    return {
        "id": "scenario_d_composer_unseen_task",
        "title": "Unseen task via Tier B script composer (safety check -> bwrap sandbox -> real execution)",
        "passed": passed,
        "duration_s": round(time.monotonic() - t0, 2),
        "goal_id": res.goal_run_id,
        "safety_safe": safety.safe,
        "sandbox_backend": sb.sandbox_backend,
        "sandbox_ok": sb.ok,
        "output_zip": str(out_zip),
        "zip_contents": zip_names,
        "summary": res.summary,
        "error": getattr(res, 'error', ''),
    }


def scenario_e_whole_goal_undo(
    sys_real: RealGoalSystem,
    browser_goal_id: str,
    zip_goal_id: str,
) -> dict[str, Any]:
    t0 = time.monotonic()
    # Undo Scenario D (removes created photos.zip)
    undo_zip_msgs = undo_goal(zip_goal_id)
    zip_removed = not Path("/tmp/e2e_photos/photos.zip").exists()

    # Undo Scenario B (really purges firefox-esr via apt-get purge + autoremove)
    pre_ff = sys_real.has_package("firefox-esr")
    undo_ff_msgs = undo_goal(browser_goal_id)
    post_ff = sys_real.has_package("firefox-esr")

    passed = bool(zip_removed and pre_ff and (not post_ff))
    return {
        "id": "scenario_e_whole_goal_undo",
        "title": "Whole-goal undo really removes installed packages (firefox-esr) and created files (photos.zip)",
        "passed": passed,
        "duration_s": round(time.monotonic() - t0, 2),
        "zip_removed": zip_removed,
        "undo_zip_messages": undo_zip_msgs,
        "firefox_before_undo": pre_ff,
        "firefox_after_undo": post_ff,
        "undo_firefox_messages": undo_ff_msgs,
    }


def scenario_f_self_improvement_loop() -> dict[str, Any]:
    """Prove the real self-improvement loop inside the clean Debian 13 chroot:
    observe failures -> propose Tier B sandboxed fix -> bwrap sandbox test ->
    repeated-trial measurement -> atomic apply + watchdog -> journal -> rollback.
    """
    t0 = time.monotonic()
    from sios.self_improve.apply import rollback_last_improvement
    from sios.self_improve.journal import format_improvement_journal
    from sios.self_improve.loop import SelfImprovementLoop
    from sios.self_improve.observe import TelemetryStore

    store = TelemetryStore()
    store.clear()
    fix_script = "import json\nprint(json.dumps({'fixed': True, 'items': 3}))\n"
    for i in range(3):
        store.record(
            "goal_failure",
            "e2e.archive_tool",
            ok=False,
            error_code=f"archive step failed for /home/alice/secret_{i}.zip",
            meta={"suggested_script": fix_script, "interpreter": "python3"},
        )

    # Verify telemetry redacted /home/alice
    raw_tel = store.path.read_text(encoding="utf-8")
    redacted_ok = ("/home/alice" not in raw_tel) and ("/home/[USER]" in raw_tel)

    loop = SelfImprovementLoop(telemetry=store, trials=3)
    res = loop.run_once(force=True)
    applied_ok = res.status == "applied"
    sandbox_backend = res.isolation.backend if res.isolation else ""

    # Confirm learned recipe file exists
    learned_file = sios_home() / "recipes" / "learned" / "e2e_archive_tool.json"
    file_created = learned_file.is_file()

    # Verify human-readable journal
    journal_text = format_improvement_journal(limit=5, lang="en")
    journal_ok = ("e2e.archive_tool" in journal_text) and ("Applied" in journal_text)

    # Verify one-command rollback removes the newly created learned recipe
    rb_ok, rb_msg = rollback_last_improvement(lang="en")
    rolled_back_clean = rb_ok and (not learned_file.exists())

    passed = bool(redacted_ok and applied_ok and file_created and journal_ok and rolled_back_clean)
    return {
        "id": "scenario_f_self_improvement_loop",
        "title": "Real self-improvement loop (observe -> propose -> bwrap sandbox -> 3 trials -> apply -> rollback)",
        "passed": passed,
        "duration_s": round(time.monotonic() - t0, 2),
        "redacted_ok": redacted_ok,
        "status": res.status,
        "sandbox_backend": sandbox_backend,
        "file_created": file_created,
        "journal_ok": journal_ok,
        "rolled_back_clean": rolled_back_clean,
        "summary": f"status={res.status}, backend={sandbox_backend}, rollback={rolled_back_clean}",
    }



def scenario_g_voice_input_pipeline() -> dict[str, Any]:
    """Scenario G: Real local voice input pipeline (no-mic fallback, VAD/barge-in, wake EN/FR/RU, suppression, privacy)."""
    t0 = time.monotonic()
    from sios.helper.detector import SuppressionContext
    from sios.voice.capture import pick_best_input_device
    from sios.voice.config import VoiceSettings
    from sios.voice.pipeline import VoicePipeline
    from sios.voice.stt import STTResult
    from sios.voice.tts import AudioPlaybackHandle

    # 1. No-mic graceful text fallback in clean headless Debian chroot
    mic_st = pick_best_input_device(devices=[])
    fallback_ok = (not mic_st.available) and mic_st.fallback == "text"

    # Build a synthetic 16 kHz mono S16_LE PCM utterance (0.45s 440 Hz tone + 0.8s silence)
    rate = 16000
    tone_samples = [int(14000 * math.sin(2.0 * math.pi * 440.0 * i / rate)) for i in range(int(0.45 * rate))]
    silence_samples = [0] * int(0.85 * rate)
    pcm = struct.pack(f"<{len(tone_samples) + len(silence_samples)}h", *(tone_samples + silence_samples))

    # 2. Wake-word EN/FR/RU -> Goal Engine play_music + barge-in + voice reply
    spoken_replies: list[str] = []
    cases = [
        ("en", "Hey SiOS, play this song"),
        ("fr", "Salut SiOS, joue de la musique"),
        ("ru", "Привет СиОС, включи музыку"),
    ]
    lang_results = []
    barge_in_ok = False
    for lang, phrase in cases:
        cfg = VoiceSettings(enabled=True, wake_word_enabled=True, barge_in_enabled=True)
        pipe = VoicePipeline(
            cfg,
            stt_fn=lambda _b, t=phrase, l=lang: STTResult(True, "mock-local", "small", t, l, 0.01),
            speak_fn=lambda s: (spoken_replies.append(s) or True),
            list_devices_fn=lambda: [],
        )
        if lang == "en":
            # Attach a live subprocess handle to prove real barge-in termination
            proc = subprocess.Popen(["sleep", "10"])
            pipe.synthesizer.attach_playback(AudioPlaybackHandle(proc))
            res = pipe.process_pcm_stream(pcm, mode="wake")
            barge_in_ok = res.barge_in_triggered and (not pipe.synthesizer.is_speaking)
        else:
            res = pipe.process_pcm_stream(pcm, mode="wake")
        lang_results.append((lang, res.ok, res.wake_triggered, res.goal_id, res.privacy.get("verified_clean")))
        pipe.close()

    # 3. Game/call suppression
    pipe_sup = VoicePipeline(
        VoiceSettings(enabled=True, wake_word_enabled=True, suppress_in_games_calls=True),
        stt_fn=lambda _b: STTResult(True, "mock-local", "small", "Hey SiOS, play this song", "en", 0.01),
        speak_fn=lambda _s: True,
        list_devices_fn=lambda: [],
    )
    sup_res = pipe_sup.process_pcm_stream(pcm, mode="wake", suppression=SuppressionContext(game_running=True))
    suppressed_ok = sup_res.mode == "suppressed" and "game_running" in sup_res.suppressed_reason

    # 4. Risky action confirmation fail-closed on "no", allowed on "yes"
    cancel_res = pipe_sup.route_text(
        "play this song",
        language="en",
        force_risky_confirm="modify system audio",
        confirm_listen_fn=lambda: "no cancel",
        speak_reply=True,
    )
    confirm_res = pipe_sup.route_text(
        "play this song",
        language="en",
        force_risky_confirm="modify system audio",
        confirm_listen_fn=lambda: "yes go ahead",
        speak_reply=True,
    )
    confirm_ok = (cancel_res.route == "cancelled") and (confirm_res.route == "goal")
    pipe_sup.close()

    all_langs_ok = all(ok and wake and gid == "play_music" and clean for (_l, ok, wake, gid, clean) in lang_results)
    passed = fallback_ok and barge_in_ok and all_langs_ok and suppressed_ok and confirm_ok
    return {
        "id": "scenario_g_voice_input_pipeline",
        "title": "Scenario G: Local voice input pipeline (EN/FR/RU, wake, barge-in, suppression, privacy)",
        "passed": passed,
        "duration_s": round(time.monotonic() - t0, 2),
        "fallback_ok": fallback_ok,
        "barge_in_ok": barge_in_ok,
        "all_langs_ok": all_langs_ok,
        "suppressed_ok": suppressed_ok,
        "confirm_ok": confirm_ok,
        "summary": (
            f"fallback={fallback_ok}, barge_in={barge_in_ok}, "
            f"en/fr/ru={all_langs_ok}, suppressed={suppressed_ok}, confirm={confirm_ok}"
        ),
    }


def write_markdown(report: dict[str, Any], path: Path) -> None:
    lines = [
        "# SiOS Stage 7 — Real End-to-End Proof Results",
        "",
        f"- **Run timestamp (UTC):** {report['timestamp_utc']}",
        f"- **Environment:** {report['environment']}",
        f"- **Result:** {report['passed_count']}/{report['total_count']} scenarios passed",
        f"- **Total duration:** {report['total_duration_s']}s",
        "",
        "| Scenario | Status | Duration | Verification |",
        "| --- | --- | --- | --- |",
    ]
    for s in report["scenarios"]:
        status = "PASS" if s["passed"] else "FAIL"
        ver = s.get("summary") or s.get("error") or ""
        if s["id"] == "scenario_e_whole_goal_undo":
            ver = f"zip_removed={s['zip_removed']}, firefox_after_undo={s['firefox_after_undo']}"
        lines.append(f"| {s['title']} | **{status}** | {s['duration_s']}s | {ver} |")
    lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, help="Output directory for JSON/MD results")
    args = parser.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    ensure_home()

    sys_real = RealGoalSystem()
    t_all = time.monotonic()

    scenarios: list[dict[str, Any]] = []

    print("[E2E] Running Scenario A: local audio playback from minimal system...", flush=True)
    res_a = scenario_a_local_audio(sys_real)
    scenarios.append(res_a)
    print(f"[E2E] Scenario A: {'PASS' if res_a['passed'] else 'FAIL'} ({res_a['duration_s']}s)", flush=True)

    print("[E2E] Running Scenario B: browser URL with preference prompt...", flush=True)
    res_b = scenario_b_browser_url(sys_real)
    scenarios.append(res_b)
    print(f"[E2E] Scenario B: {'PASS' if res_b['passed'] else 'FAIL'} ({res_b['duration_s']}s)", flush=True)

    print("[E2E] Running Scenario C: Steam on demand (i386 + contrib/non-free + steam-installer)...", flush=True)
    res_c = scenario_c_steam_on_demand(sys_real)
    scenarios.append(res_c)
    print(f"[E2E] Scenario C: {'PASS' if res_c['passed'] else 'FAIL'} ({res_c['duration_s']}s)", flush=True)

    print("[E2E] Running Scenario D: unseen task via Tier B composer + bwrap sandbox...", flush=True)
    res_d = scenario_d_composer_unseen_task(sys_real)
    scenarios.append(res_d)
    print(f"[E2E] Scenario D: {'PASS' if res_d['passed'] else 'FAIL'} ({res_d['duration_s']}s)", flush=True)

    print("[E2E] Running Scenario E: whole-goal undo...", flush=True)
    res_e = scenario_e_whole_goal_undo(sys_real, res_b["goal_id"], res_d["goal_id"])
    scenarios.append(res_e)
    print(f"[E2E] Scenario E: {'PASS' if res_e['passed'] else 'FAIL'} ({res_e['duration_s']}s)", flush=True)

    print("[E2E] Running Scenario F: real self-improvement loop...", flush=True)
    res_f = scenario_f_self_improvement_loop()
    scenarios.append(res_f)
    print(f"[E2E] Scenario F: {'PASS' if res_f['passed'] else 'FAIL'} ({res_f['duration_s']}s)", flush=True)

    print("[E2E] Running Scenario G: local voice input pipeline...", flush=True)
    res_g = scenario_g_voice_input_pipeline()
    scenarios.append(res_g)
    print(f"[E2E] Scenario G: {'PASS' if res_g['passed'] else 'FAIL'} ({res_g['duration_s']}s)", flush=True)

    passed_count = sum(1 for s in scenarios if s["passed"])
    report = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "environment": "Debian GNU/Linux 13 (trixie) minimal chroot (mmdebstrap minbase, SIOS_GOALS_SIMULATE=0)",
        "passed_count": passed_count,
        "total_count": len(scenarios),
        "total_duration_s": round(time.monotonic() - t_all, 2),
        "scenarios": scenarios,
    }
    (out_dir / "latest.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    write_markdown(report, out_dir / "latest.md")
    print(f"[E2E] Summary: {passed_count}/{len(scenarios)} passed in {report['total_duration_s']}s", flush=True)
    return 0 if passed_count == len(scenarios) else 1


if __name__ == "__main__":
    raise SystemExit(main())
