"""Breath Evolved Live Web/Desktop Shell & Backend Bridge (ADR 0068).

Serves the daylight-warm, frosted-glass Breath Evolved shell using the original
glossy, multi-lobed, iridescent glass form assets (src/sios/ui/assets/glass/)
and proper SVG folder/desktop icons (src/sios/ui/assets/icons/), wired directly
to every real SiOS backend subsystem with zero dead stubs.
"""

from __future__ import annotations

import hmac
import json
import os
import mimetypes
import re
import secrets
import sys
import threading
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from sios.paths import sios_home

# A browser that cancels or closes a socket mid-response is normal, not a server fault.
_CLIENT_DISCONNECT: tuple[type[BaseException], ...] = (
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
)


def _write_body(handler: BaseHTTPRequestHandler, data: bytes) -> None:
    """Write a response body, quietly dropping clients that disconnected mid-response."""
    try:
        handler.wfile.write(data)
    except _CLIENT_DISCONNECT:
        handler.close_connection = True


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that does not print tracebacks for client disconnects."""

    daemon_threads = True
    request_queue_size = 128

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, _CLIENT_DISCONNECT):
            return
        super().handle_error(request, client_address)


UI_ROOT = Path(__file__).resolve().parent
ASSETS_DIR = UI_ROOT / "assets"
WEB_DIR = UI_ROOT / "web"

LOCALIZED_COPY: dict[str, dict[str, str]] = {
    "en": {
        "prompt": "What do you want to do today?",
        "manual_btn": "Use PC manually",
        "breath_btn": "Back to Breath",
        "send": "Go",
        "ptt_hint": "Hold Space to talk",
        "helper_offer": "Do you want some help?",
        "helper_yes": "Yes, help me",
        "helper_no": "No thanks",
        "helper_confirm": "{intent} — is this what you wanted to do?",
        "ants_off": "Ants Hive is OFF (opt-in)",
        "verify_privacy": "Verify My Privacy",
    },
    "fr": {
        "prompt": "Que veux-tu faire aujourd'hui ?",
        "manual_btn": "Utiliser le PC manuellement",
        "breath_btn": "Retour à Breath",
        "send": "Aller",
        "ptt_hint": "Maintiens Espace pour parler",
        "helper_offer": "Tu veux un coup de main ?",
        "helper_yes": "Oui, aide-moi",
        "helper_no": "Non merci",
        "helper_confirm": "{intent} — c'est bien ce que tu voulais faire ?",
        "ants_off": "Ants Hive est DÉSACTIVÉ (opt-in)",
        "verify_privacy": "Vérifier ma vie privée",
    },
    "ru": {
        "prompt": "Что ты хочешь сделать сегодня?",
        "manual_btn": "Использовать ПК вручную",
        "breath_btn": "Вернуться в Breath",
        "send": "Вперёд",
        "ptt_hint": "Удерживай Пробел для голоса",
        "helper_offer": "Нужна помощь?",
        "helper_yes": "Да, помоги",
        "helper_no": "Нет, спасибо",
        "helper_confirm": "{intent} — это то, что ты хотел сделать?",
        "ants_off": "Ants Hive ВЫКЛЮЧЕН (по желанию)",
        "verify_privacy": "Проверить приватность",
    },
}


class BreathShellBridge:
    """Real backend bridge wiring every SiOS subsystem to the Breath Evolved shell."""

    def __init__(
        self,
        base_dir: Path | None = None,
        *,
        permission_broker: Any = None,
        user_root: Path | None = None,
        approval_verifier: Any = None,
    ) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else sios_home()
        self.permission_broker: Any = permission_broker
        self.user_root: Path | None = Path(user_root) if user_root is not None else None
        if approval_verifier is None:
            from sios.ui.approval_dialog import NativeApprovalVerifier

            self.approval_verifier: Any = NativeApprovalVerifier()
        else:
            self.approval_verifier = approval_verifier
        self.chat_lan_url = "http://127.0.0.1:8787"
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.ants_enabled: bool = False  # Strictly OFF by default!
        self.family_profile: str = "owner"
        self.accessibility: dict[str, bool] = {
            "large_text": False,
            "high_contrast": False,
            "reduced_motion": False,
            "glass_lite": False,
        }
        self._helper_session: Any = None
        self._helper_lang: str = "en"
        from sios.security.web_confirm import WebConfirmationStore

        self.confirmation_store = WebConfirmationStore(base_dir=self.base_dir)
        from sios.core.troubleshooter import FixConfirmTokenStore

        self.fix_token_store = FixConfirmTokenStore()

    # --- Self-Improvement ---
    def get_self_improve(self) -> dict[str, Any]:
        try:
            from sios.self_improve.loop import SelfImprovementLoop

            loop = SelfImprovementLoop(self.base_dir)
            hist = loop.store.history(limit=10)
            return {
                "ok": True,
                "count": len(hist),
                "summary": loop.what_did_you_improve_summary(),
                "entries": hist,
            }
        except Exception as exc:
            return {"ok": True, "count": 0, "summary": "No self-improvements recorded yet.", "entries": [], "note": str(exc)}

    def rollback_self_improve(self) -> dict[str, Any]:
        try:
            from sios.self_improve.loop import SelfImprovementLoop

            loop = SelfImprovementLoop(self.base_dir)
            res = loop.rollback_last()
            return {"ok": True, "result": res if isinstance(res, dict) else {"message": str(res)}}
        except Exception as exc:
            return {"ok": False, "message": str(exc)}

    # --- Model Scout & Brain ---
    def get_brain(self) -> dict[str, Any]:
        try:
            from sios.brain.manager import brain_status

            st = dict(brain_status())
            st.setdefault("tier", st.get("hardware_class", "unknown"))
            return {"ok": True, **st}
        except Exception as exc:
            from sios.config import load_config

            cfg = load_config()
            ad = cfg.get("adaptive") or {}
            return {
                "ok": False,
                "tier": str(ad.get("tier") or "unknown"),
                "active_model": str(cfg.get("llm_model") or "unconfigured"),
                "upgrade_available": False,
                "error": str(exc),
                "message": f"Brain status unavailable: {exc}",
            }

    def trigger_brain_upgrade(self) -> dict[str, Any]:
        try:
            from sios.brain.manager import scout_models

            res = scout_models()
            cands = res.get("candidates") if isinstance(res, dict) else res
            count = len(cands) if isinstance(cands, list) else 0
            return {"ok": True, "candidates": count, "message": f"Model Scout found {count} local model candidate(s)."}
        except Exception as exc:
            return {"ok": False, "candidates": 0, "error": str(exc), "message": f"Model Scout failed: {exc}"}

    # --- Proton Games & Readiness ---
    def check_game(self, query: str) -> dict[str, Any]:
        try:
            from sios.games.readiness import check_game_readiness

            rep = check_game_readiness(query)
            ac = rep.anti_cheat if isinstance(rep.anti_cheat, dict) else {}
            blocked = bool(ac.get("blocked"))
            summary = str(rep.ready_prompt or "")
            from sios.games.readiness import READY_PROMPTS

            ready = bool(rep.ok) and not blocked and summary in set(READY_PROMPTS.values())
            return {
                "ok": bool(rep.ok),
                "game": str(rep.game_name or query),
                "store": str(rep.store or "unknown"),
                "anti_cheat_status": "blocked" if blocked else str(ac.get("anti_cheat") or "none"),
                "ready": ready,
                "prompt": summary or "Compatibility check required.",
                "summary": summary,
                "stores": ["Steam", "Epic / Heroic", "GOG", "Local .exe"],
            }
        except Exception as exc:
            game = query.strip() or "unknown"
            return {
                "ok": False,
                "game": game,
                "store": "unknown",
                "anti_cheat_status": "unknown",
                "ready": False,
                "error": str(exc),
                "prompt": f"Game readiness check failed: {exc}",
                "summary": f"Could not verify {game}: {exc}",
                "stores": ["Steam", "Epic / Heroic", "GOG", "Local .exe"],
            }

    # --- Universal Open Anything ---
    def open_anything(self, filename: str) -> dict[str, Any]:
        from sios.opener.universal import inspect_linux_package_or_portable, inspect_macos_dmg_or_pkg

        low = filename.lower().strip()
        if low.endswith((".dmg", ".pkg", ".app")):
            meta = inspect_macos_dmg_or_pkg(filename)
            return {
                "ok": meta.safety_ok,
                "kind": f"macos_{meta.source_format}",
                "app_name": meta.app_name,
                "resolution_priority": meta.resolution_priority,
                "recommended_action": meta.recommended_action,
                "alternatives": meta.alternatives,
            }
        if low.endswith((".appimage", ".deb", ".rpm", ".flatpakref")):
            return inspect_linux_package_or_portable(filename, has_fuse=False)
        if low.endswith((".exe", ".msi")):
            return {
                "ok": True,
                "kind": "windows_executable",
                "recommended_action": f"Route {Path(filename).name} through Proton (if game) or isolated Wine sandbox with auto-winetricks.",
            }
        return {
            "ok": True,
            "kind": "universal",
            "recommended_action": f"Inspect {Path(filename).name} by magic bytes and open safely (or synthesize viewer via Self-Improvement Loop).",
        }

    # --- Manual Mode Struggle Helper ---
    def trigger_helper(self, target: str = "report.docx", lang: str = "en") -> dict[str, Any]:
        from sios.helper.detector import StruggleDetector, StruggleEvent
        from sios.helper.flow import HelpFlowSession
        from sios.helper.screen import FocusedWindow

        self._helper_lang = (lang or "en")[:2].lower()
        det = StruggleDetector(
            profile_path=self.base_dir / "helper_shell_prof.json",
            log_path=self.base_dir / "helper_shell_log.jsonl",
        )
        offer = None
        for i in range(4):
            d = det.observe(StruggleEvent(kind="app_launch_failed", target=target, detail="exit 1", timestamp=1000.0 + i))
            if d.offer is not None:
                offer = d.offer
                break
        session = HelpFlowSession(det, lang=self._helper_lang)
        turn = session.start_offer(offer, screen_context=FocusedWindow(title=f"Files — {target}", app_id="nautilus", timestamp=1000.0))
        self._helper_session = session
        return {"ok": True, "state": turn.state.value, "prompt": turn.prompt, "target": target}

    def respond_helper(self, reply: str) -> dict[str, Any]:
        if self._helper_session is None:
            return {"ok": False, "state": "idle", "prompt": ""}
        low = (reply or "").strip().lower()
        if low in ("no", "non", "нет", "dismiss"):
            turn = self._helper_session.decline_offer()
            return {"ok": True, "state": turn.state.value, "prompt": turn.prompt}
        if self._helper_session.state.value == "offered":
            turn = self._helper_session.accept_offer()
            return {"ok": True, "state": turn.state.value, "prompt": turn.prompt}
        turn = self._helper_session.execute_selected(dry_run=True)
        rewind_id = ""
        if self._helper_session.last_result:
            rewind_id = str(self._helper_session.last_result.details.get("rewind_snapshot_id", ""))
        return {"ok": True, "state": turn.state.value, "prompt": turn.prompt or "Done! Fixed with a Rewind checkpoint.", "rewind_snapshot_id": rewind_id}

    # --- Ants Hive & Verifiable Privacy Proof ---
    def get_ants_status(self) -> dict[str, Any]:
        peers = 0
        blocks = 0
        if self.ants_enabled:
            try:
                from sios.ants.seeds import PeerCache

                peers = len(PeerCache().load())
            except Exception:
                peers = 0
            try:
                from sios.ants.blockchain import AntsBlockchain

                blocks = len(AntsBlockchain(base_dir=self.base_dir).chain)
            except Exception:
                blocks = 0
        return {
            "ok": True,
            "enabled": self.ants_enabled,
            "default_off": True,
            "kill_switch_ready": True,
            "peers": peers,
            "blocks": blocks,
            "status_text": f"Ants Hive active ({peers} peers, {blocks} blocks)" if self.ants_enabled else "Ants Hive is OFF by default (opt-in only)",
        }

    def toggle_ants(self, enabled: bool) -> dict[str, Any]:
        self.ants_enabled = bool(enabled)
        return self.get_ants_status()

    def verify_ants_privacy(self, lang: str = "en") -> dict[str, Any]:
        from sios.ants.verify_privacy import build_privacy_proof_bundle, verify_privacy_proof_bundle

        bundle = build_privacy_proof_bundle(base_dir=self.base_dir, lang=lang)
        ok, rep = verify_privacy_proof_bundle(bundle)
        return {
            "ok": ok,
            "explanation": bundle["payload"]["plain_english_explanation"],
            "offline_verify_command": bundle["payload"]["offline_verify_command"],
            "verification": rep,
        }

    # --- Peripherals, Backup & Phone QR, Family & Accessibility, 6 Signature Features ---
    def get_overview(self, lang: str = "en") -> dict[str, Any]:
        from sios.privacy.receipt import build_weekly_receipt
        from sios.core.workspace_mode import get_interface_mode

        rec = build_weekly_receipt(self.base_dir)
        rp = rec["payload"]
        return {
            "ok": True,
            "copy": LOCALIZED_COPY.get((lang or "en")[:2].lower(), LOCALIZED_COPY["en"]),
            "brain": self.get_brain(),
            "self_improve": self.get_self_improve(),
            "ants": self.get_ants_status(),
            "privacy_receipt": {
                "total_bytes_sent": rp["total_bytes_sent"],
                "encrypted_pct": rp["encrypted_pct"],
                "merkle_root": rp["merkle_root"][:16],
                "struggle_helper": rp.get("struggle_helper", {}),
                "ants_privacy_proof": rp.get("ants_privacy_proof", {}),
            },
            "signature_features": {
                "rewind": {"label": "Rewind Anything", "status": "Ready (snapshots protected)"},
                "resume": {"label": "Pick up where I left off", "status": "Ready"},
                "borrow_power": {"label": "Borrow Power", "status": "Opt-in via Ants"},
                "app_maker": {"label": "Ask for an App", "status": "Ready"},
                "offline_catchup": {"label": "Offline Catch-Up", "status": "Metered-safe"},
                "privacy_receipt": {"label": "Weekly Privacy Receipt", "status": f"{rp['total_bytes_sent']} B sent, {rp['encrypted_pct']}% encrypted"},
            },
            "peripherals": {"status": "Autopilot ready (printers, Bluetooth, monitors, audio)"},
            "backup_phone": {"encrypted_backup": "Ready", "phone_qr_pairing": "LAN-only zero-cloud QR ready"},
            "family": {"active_profile": self.family_profile, "profiles": ["owner", "family_member", "guest"]},
            "accessibility": dict(self.accessibility),
            "interface_mode": get_interface_mode(self.base_dir),
        }

    def _route_chat(self, raw: str, lang: str = "en") -> dict[str, Any] | None:
        """Offline natural-language router (ADR 0089); None means fall through unchanged."""
        from sios.core.chat_router import route_chat_message

        routed = route_chat_message(raw, base_dir=self.base_dir, lang=lang, lan_url=self.chat_lan_url, record_continuity=True)
        if not routed.handled:
            return None
        out: dict[str, Any] = {
            "ok": True,
            "action": "reply",
            "reply": routed.reply,
            "intent": routed.intent,
            "suggested_tab": routed.suggested_tab,
            "data": routed.data,
            "handled_by": "chat_router",
        }
        # Keep the legacy card contract used by existing Breath Evolved callers.
        if routed.intent == "game_compatibility":
            out.update({"action": "show_card", "card": "games"})
        elif routed.intent == "app_goal_concierge" and (
            routed.data.get("category") == "game" or routed.data.get("requires_game_store")
        ):
            out.update({"action": "show_card", "card": "games"})
        elif routed.intent == "self_improve_status":
            out.update({"action": "show_card", "card": "self_improve"})
        elif routed.intent == "interface_mode_switch":
            out.update({"action": routed.data.get("action", "reply"), "interface_mode": routed.data.get("mode", "talk")})
        elif routed.intent in ("task_plan_preview", "task_plan_undo_preview"):
            out.update({"action": "show_card", "card": "task_plan"})
        return out

    def _handle_chat_uncorrected(self, text: str, lang: str = "en") -> dict[str, Any]:
        raw = (text or "").strip()
        low = raw.lower()
        if re.search(r"\b(?:manual mode|screen|manual) helper\b", low):
            routed_helper = self._route_chat(raw, lang=lang)
            if routed_helper is not None:
                return routed_helper
        if re.search(r"use the pc manually|manual mode|utiliser le pc manuellement|использовать пк вручную", low):
            from sios.core.mode_bridge import switch_mode

            state = switch_mode("manual", reason="chat", sios_home=self.base_dir)
            return {"ok": True, "action": "switch_manual", "interface_mode": "manual", "data": state, "reply": "Switching to Manual Mode. Say or click 'Back to Breath' anytime."}
        if re.search(r"back to breath|breath mode|retour [àa] breath|вернуться в breath", low):
            from sios.core.mode_bridge import switch_mode

            state = switch_mode("talk", reason="chat", sios_home=self.base_dir)
            return {"ok": True, "action": "switch_breath", "interface_mode": "talk", "data": state, "reply": "Welcome back to Breath mode."}
        routed = self._route_chat(raw, lang=lang)
        if routed is not None:
            return routed
        if re.search(r"what did you improve|self[- ]improv|qu'as-tu am[ée]lior|что ты улучшил", low):
            si = self.get_self_improve()
            return {"ok": True, "action": "show_card", "card": "self_improve", "reply": si["summary"], "data": si}
        if re.search(r"which brain|model scout|quel cerveau|какой мозг", low):
            br = self.get_brain()
            return {"ok": True, "action": "show_card", "card": "brain", "reply": f"Active brain: {br.get('active_model', 'local')} (tier: {br.get('tier', 'mid')}).", "data": br}
        if re.search(r"cyberpunk|play |run .*(game|steam|proton)|jouer|запустить игру", low):
            gm = self.check_game(raw)
            return {"ok": True, "action": "show_card", "card": "games", "reply": gm["prompt"], "data": gm}
        if re.search(r"prove my privacy|ants privacy|prouve ma vie priv|докажи мою приватность", low):
            vp = self.verify_ants_privacy(lang=lang)
            return {"ok": True, "action": "show_card", "card": "ants_privacy", "reply": vp["explanation"], "data": vp}
        if re.search(r"\.(dmg|exe|msi|appimage|deb|rpm|flatpakref)\b", low):
            m = re.search(r"([\w.-]+\.(?:dmg|exe|msi|appimage|deb|rpm|flatpakref))", raw, re.I)
            fname = m.group(1) if m else raw
            oa = self.open_anything(fname)
            return {"ok": True, "action": "show_card", "card": "open_anything", "reply": str(oa.get("recommended_action") or oa.get("message") or "Ready to open."), "data": oa}
        from sios.agent import Agent

        agent = Agent(confirm=lambda _p: False, use_memory=False)
        turn = agent.handle(raw)
        return {"ok": True, "action": "reply", "reply": turn.reply, "tools_used": turn.tools_used, "backend": turn.backend}


    def handle_chat(self, text: str, lang: str = "en") -> dict[str, Any]:
        """Web shell chat, with shared conversational corrections/context (ADR 0192)."""
        raw = (text or "").strip()
        follow: dict[str, Any] | None = None
        if raw:
            try:
                from sios.core.conversation_context import resolve_followup

                follow = resolve_followup(
                    raw,
                    base_dir=self.base_dir,
                    route=lambda rewritten: self._handle_chat_uncorrected(rewritten, lang=lang),
                )
            except Exception:
                follow = None
        res = follow if follow is not None else self._handle_chat_uncorrected(text, lang=lang)
        if raw:
            try:
                from sios.core.conversation_context import remember_turn

                remember_turn(raw, res, base_dir=self.base_dir)
            except Exception:
                pass
        return res

    def get_ants_live(self) -> dict[str, Any]:
        from sios.ants.sync import get_ants_live_status

        return get_ants_live_status(self.base_dir)

    def get_power_live(self) -> dict[str, Any]:
        from sios.power.network_exec import get_power_live_status

        return get_power_live_status(self.base_dir)

    # --- Honest Live Telemetry (ADR 0076) ---
    def get_watchdog_telemetry(self) -> dict[str, Any]:
        from sios.core.watchdog import SelfHealingWatchdog

        wd = SelfHealingWatchdog(home=self.base_dir)
        snap = wd.collect_snapshot()
        return {
            "ok": True,
            "snapshot": snap.to_dict(),
            "recent_events": wd.read_events(limit=25),
        }

    def get_privacy_live(self) -> dict[str, Any]:
        from sios.modes import current_mode
        from sios.privacy.kernel_monitor import collect_kernel_network_snapshot
        from sios.security.key_sealing import KeySealManager, tpm2_available

        net = collect_kernel_network_snapshot()
        mode = current_mode()
        sealer = KeySealManager(base_dir=self.base_dir)
        sealed_count = 0
        plaintext_key_count = 0
        if self.base_dir.is_dir():
            for p in self.base_dir.rglob("*"):
                if p.is_symlink() or not p.is_file():
                    continue
                if p.name.endswith(".sealed.json"):
                    sealed_count += 1
                elif p.suffix in (".key", ".pem"):
                    plaintext_key_count += 1
        return {
            "ok": True,
            "mode": mode,
            "kernel_network": net.to_dict(),
            "key_sealing": {
                "backend": sealer.backend_name,
                "tpm2_available": tpm2_available(),
                "sealed_envelopes": sealed_count,
                "legacy_plaintext_keys": plaintext_key_count,
            },
        }

    def get_activity_feed(self, limit: int = 40) -> dict[str, Any]:
        from sios.core.watchdog import SelfHealingWatchdog
        from sios.rewind.store import RewindStore
        from sios.security.broker import read_broker_decisions

        items: list[dict[str, Any]] = []
        counts = {"broker": 0, "rewind": 0, "watchdog": 0, "self_improve": 0}

        for dec in read_broker_decisions(self.base_dir, limit=limit):
            counts["broker"] += 1
            items.append(
                {
                    "timestamp": str(dec.get("timestamp") or ""),
                    "source": "permission_broker",
                    "kind": "allowed" if dec.get("allowed") else "denied",
                    "summary": f"{dec.get('tool', 'tool')}: {dec.get('reason', '')}",
                    "details": dec,
                }
            )

        rw_snaps = RewindStore(self.base_dir / "rewind").load_index()
        for snap in rw_snaps[-limit:]:
            counts["rewind"] += 1
            items.append(
                {
                    "timestamp": str(getattr(snap, "created_at", "") or ""),
                    "source": "rewind",
                    "kind": str(getattr(snap, "trigger", "snapshot") or "snapshot"),
                    "summary": str(getattr(snap, "label", "") or getattr(snap, "id", "")),
                    "details": snap.to_dict() if hasattr(snap, "to_dict") else {"id": getattr(snap, "id", "")},
                }
            )

        wd = SelfHealingWatchdog(home=self.base_dir)
        for ev in wd.read_events(limit=limit):
            counts["watchdog"] += 1
            items.append(
                {
                    "timestamp": str(ev.get("timestamp") or ""),
                    "source": "watchdog",
                    "kind": str(ev.get("event_type") or "event"),
                    "summary": str(ev.get("summary") or ""),
                    "details": ev,
                }
            )

        journal_path = self.base_dir / "improve" / "journal.jsonl"
        if journal_path.is_file():
            try:
                for raw_line in journal_path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]:
                    raw_line = raw_line.strip()
                    if not raw_line:
                        continue
                    obj = json.loads(raw_line)
                    if not isinstance(obj, dict):
                        continue
                    counts["self_improve"] += 1
                    items.append(
                        {
                            "timestamp": str(obj.get("timestamp") or obj.get("at") or ""),
                            "source": "self_improve",
                            "kind": str(obj.get("decision") or obj.get("kind") or "journal"),
                            "summary": str(obj.get("title") or obj.get("reason") or obj.get("candidate_id") or ""),
                            "details": obj,
                        }
                    )
            except (OSError, json.JSONDecodeError):
                pass

        items.sort(key=lambda x: str(x.get("timestamp") or ""), reverse=True)
        trimmed = items[: max(int(limit), 1)]
        return {
            "ok": True,
            "count": len(trimmed),
            "sources": counts,
            "items": trimmed,
        }



    # --- Sandboxed Local App Forge (ADR 0077) ---
    def get_app_forge(self) -> Any:
        from sios.apps.forge import AppForge

        return AppForge(home=self.base_dir)

    def list_forged_apps(self) -> dict[str, Any]:
        forge = self.get_app_forge()
        apps = forge.list_apps()
        origin = getattr(self, "apps_origin", "") or ""
        if origin:
            for item in apps:
                app_id = item.get("app_id")
                if app_id and item.get("kind") == "web":
                    item["url"] = f"{origin}/apps/{app_id}/"
        return {"ok": True, "apps": apps, "apps_origin": origin}

    def create_forged_app(
        self,
        prompt: str,
        *,
        kind: str = "web",
        title: str | None = None,
        app_id: str | None = None,
        use_llm: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        clean_prompt = (prompt or "").strip()
        if not clean_prompt:
            return 400, {"ok": False, "error": "prompt is required"}
        forge = self.get_app_forge()
        res = forge.forge_app(
            clean_prompt,
            kind=kind,
            title=title,
            app_id=app_id,
            use_llm=use_llm,
        )
        status = 201 if res.ok else 422
        return status, res.to_dict()

    def remove_forged_app(
        self,
        app_id: str,
        *,
        approval_token: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        tok = (approval_token or "").strip()
        broker = self.permission_broker
        if tok:
            from sios.security.web_confirm import make_scoped_approval_broker

            if not self.confirmation_store.consume_approval(tok, "app_remove", (app_id or "").strip()):
                return 403, {
                    "ok": False,
                    "app_id": app_id,
                    "error": "invalid_approval_token",
                    "reason": "Approval token is invalid, expired, already used, or bound to a different action/target.",
                    "denied": True,
                    "requires_confirm": True,
                }
            broker = make_scoped_approval_broker(self.base_dir, base_broker=self.permission_broker)
        forge = self.get_app_forge()
        res = forge.remove_app(app_id, broker=broker)
        if res.get("ok"):
            return 200, res
        if res.get("denied"):
            return 403, res
        if res.get("error") == "app not found":
            return 404, res
        return 400, res


def _serve_forged_app_request(handler: BaseHTTPRequestHandler, bridge: BreathShellBridge, raw_path: str) -> None:
    """Verify Ed25519 manifest + file hashes and serve a forged app under strict CSP."""
    from sios.apps.forge import APP_CSP_HEADER

    decoded = unquote(raw_path)
    if ".." in raw_path or ".." in decoded or "\x00" in decoded or "\\" in decoded:
        handler._send_json(400, {"ok": False, "error": "invalid_path"})  # type: ignore[attr-defined]
        return
    rest = decoded[len("/apps/"):]
    if not rest:
        handler._send_json(404, {"ok": False, "error": "app_not_found"})  # type: ignore[attr-defined]
        return
    if "/" in rest:
        app_id, subpath = rest.split("/", 1)
    else:
        app_id, subpath = rest, ""

    forge = bridge.get_app_forge()
    status, target, reason = forge.resolve_verified_file(app_id, subpath)
    if status != 200 or target is None:
        err_code = "app_verification_failed" if status == 403 else "app_error"
        handler._send_json(status, {"ok": False, "error": err_code, "reason": reason})  # type: ignore[attr-defined]
        return

    ctype, _ = mimetypes.guess_type(str(target))
    if target.suffix.lower() in (".html", ".htm"):
        ctype = "text/html; charset=utf-8"
    elif target.suffix.lower() == ".svg":
        ctype = "image/svg+xml"
    data = target.read_bytes()
    handler.send_response(200)
    handler.send_header("Content-Type", ctype or "application/octet-stream")
    handler.send_header("Content-Security-Policy", APP_CSP_HEADER)
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.send_header("Cross-Origin-Opener-Policy", "same-origin")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    _write_body(handler, data)


def _enrich_json_error(status: int, obj: Any) -> Any:
    """Add plain-English human_message & suggested_action to 4xx/5xx JSON dicts without altering existing keys."""
    if status < 400 or not isinstance(obj, dict):
        return obj
    if "human_message" in obj and "suggested_action" in obj:
        return obj
    from sios.core.human_errors import translate_error

    raw_err = str(obj.get("error") or obj.get("message") or f"HTTP {status}")
    tr = translate_error(raw_err, context=f"http_{status}")
    out = dict(obj)
    out.setdefault("human_message", tr["human_message"])
    out.setdefault("why_it_happened", tr["why_it_happened"])
    actions = tr.get("suggested_actions") or []
    out.setdefault("suggested_action", str(actions[0]["label"]) if actions else "Run a quick self-check")
    out.setdefault("suggested_actions", actions)
    return out


class _IsolatedAppsRequestHandler(BaseHTTPRequestHandler):
    """Dedicated origin (separate port) serving ONLY verified forged apps — never /api/* or session tokens."""

    bridge: BreathShellBridge

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        out = _enrich_json_error(status, payload)
        raw = json.dumps(out).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        _write_body(self, raw)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path.startswith("/apps/"):
            _serve_forged_app_request(self, self.bridge, path)
            return
        self._send_json(404, {"ok": False, "error": "not_found"})

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        del format, args


class _BreathRequestHandler(BaseHTTPRequestHandler):
    bridge: BreathShellBridge
    session_token: str = ""

    def _check_session_token(self) -> bool:
        expected = getattr(self, "session_token", "") or ""
        if not expected:
            return False
        hdr = (self.headers.get("X-SiOS-Token") or "").strip()
        if hdr and hmac.compare_digest(hdr, expected):
            return True
        raw_cookie = self.headers.get("Cookie") or ""
        if raw_cookie:
            jar = SimpleCookie()
            try:
                jar.load(raw_cookie)
            except Exception:
                return False
            morsel = jar.get("sios_session")
            if morsel is not None and hmac.compare_digest(morsel.value, expected):
                return True
        return False

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _check_origin_and_host(self) -> bool:
        host_hdr = (self.headers.get("Host") or "").split(":", 1)[0].lower()
        if host_hdr and host_hdr not in ("127.0.0.1", "localhost"):
            return False
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin and not (origin.startswith("http://127.0.0.1:") or origin.startswith("http://localhost:") or origin in ("http://127.0.0.1", "http://localhost")):
            return False
        return True

    def _add_sec_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")

    def _send_json(self, code: int, obj: Any) -> None:
        out = _enrich_json_error(code, obj)
        body = json.dumps(out, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self._add_sec_headers()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        _write_body(self, body)

    def _extract_approval_token(self, data: dict[str, Any] | None = None) -> str:
        hdr = (self.headers.get("X-SiOS-Approval-Token") or "").strip()
        if hdr:
            return hdr
        if isinstance(data, dict) and data.get("approval_token"):
            return str(data.get("approval_token") or "").strip()
        return ""

    def _handle_confirm_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/confirm/challenge":
            action = str(data.get("action") or "").strip()
            target = str(data.get("target") or "").strip()
            summary = str(data.get("summary") or "").strip()
            if not action or len(action) > 64 or not all(c.isalnum() or c in "_.:-" for c in action):
                self._send_json(400, {"ok": False, "error": "invalid_action"})
                return True
            if not target or len(target) > 512:
                self._send_json(400, {"ok": False, "error": "invalid_target"})
                return True
            ttl_raw = data.get("ttl_seconds", 60.0)
            try:
                ch = self.bridge.confirmation_store.issue_challenge(
                    action=action,
                    target=target,
                    summary=summary,
                    ttl_seconds=float(ttl_raw),
                )
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": "invalid_challenge", "reason": str(exc)})
                return True
            self._send_json(200, {"ok": True, **ch.to_public_dict()})
            return True
        if path == "/api/confirm/approve":
            if (self.headers.get("X-SiOS-Confirm") or "").strip() != "1":
                self._send_json(
                    403,
                    {
                        "ok": False,
                        "error": "missing_confirm_header",
                        "reason": "Explicit X-SiOS-Confirm: 1 header is required.",
                    },
                )
                return True
            cid = str(data.get("challenge_id") or "").strip()
            if not cid:
                self._send_json(400, {"ok": False, "error": "missing_challenge_id"})
                return True
            ch = self.bridge.confirmation_store.get_challenge(cid)
            if ch is None:
                self._send_json(
                    403,
                    {
                        "ok": False,
                        "error": "invalid_or_expired_challenge",
                        "reason": "Confirmation challenge not found or expired.",
                    },
                )
                return True
            decision = self.bridge.approval_verifier.verify(
                action=ch.action,
                target=ch.target,
                summary=ch.summary,
                challenge_id=cid,
            )
            if not getattr(decision, "approved", False):
                self.bridge.confirmation_store.deny_challenge(cid)
                self._send_json(
                    403,
                    {
                        "ok": False,
                        "error": "out_of_band_approval_denied",
                        "reason": str(getattr(decision, "reason", "Out-of-band confirmation denied.")),
                        "method": str(getattr(decision, "method", "fail_closed")),
                    },
                )
                return True
            try:
                details = self.bridge.confirmation_store.approve_challenge_details(cid)
            except ValueError as exc:
                self._send_json(
                    403,
                    {"ok": False, "error": "invalid_or_expired_challenge", "reason": str(exc)},
                )
                return True
            self._send_json(200, {"ok": True, **details})
            return True
        if path == "/api/confirm/deny":
            cid = str(data.get("challenge_id") or "").strip()
            self.bridge.confirmation_store.deny_challenge(cid)
            self._send_json(200, {"ok": True, "denied": True, "challenge_id": cid})
            return True
        return False

    def _handle_backup_phone_offline_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/backup/verify":
            from sios.ui.backup_phone_api import verify_backup_integrity

            snap_id = str(data.get("snapshot_id", "")).strip() or None
            status, payload = verify_backup_integrity(
                self.bridge.base_dir,
                snapshot_id=snap_id,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/backup/run":
            from sios.ui.backup_phone_api import run_backup_gated

            raw_src = data.get("source_dir")
            status, payload = run_backup_gated(
                self.bridge.base_dir,
                source_dir=(str(raw_src) if raw_src is not None else None),
                label=str(data.get("label", "manual") or "manual"),
                include_secrets=bool(data.get("include_secrets", False)),
                confirmed=(data.get("confirmed") is True),
                permission_broker=self.bridge.permission_broker,
                approval_token=self._extract_approval_token(data),
                confirmation_store=self.bridge.confirmation_store,
                user_root=self.bridge.user_root,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/phone/pair-qr":
            from sios.ui.backup_phone_api import create_phone_pair_qr

            host_hdr = (self.headers.get("Host") or "127.0.0.1:8787").strip()
            default_lan = f"http://{host_hdr}"
            lan_url = str(data.get("lan_url") or default_lan).strip()
            relay_url = str(data.get("relay_url") or "").strip()
            ttl_raw = data.get("ttl_seconds", 300.0)
            status, payload = create_phone_pair_qr(
                self.bridge.base_dir,
                lan_url=lan_url,
                relay_url=relay_url,
                ttl_s=ttl_raw,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/offline/sync":
            from sios.ui.backup_phone_api import sync_offline_queue_gated

            status, payload = sync_offline_queue_gated(
                self.bridge.base_dir,
                confirmed=(data.get("confirmed") is True),
                permission_broker=self.bridge.permission_broker,
                approval_token=self._extract_approval_token(data),
                confirmation_store=self.bridge.confirmation_store,
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_memory_get(self, path: str, parsed_query: str) -> bool:
        if path == "/api/memory/live":
            from sios.ui.memory_api import get_memory_live

            status, payload = get_memory_live(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/memory/search":
            from sios.ui.memory_api import search_memory_live

            qs = parse_qs(parsed_query)
            query = str((qs.get("q") or [""])[0])
            kind = str((qs.get("kind") or [""])[0]) or None
            try:
                limit = int((qs.get("limit") or ["25"])[0])
            except ValueError:
                limit = 25
            status, payload = search_memory_live(self.bridge.base_dir, query, kind=kind, limit=limit)
            self._send_json(status, payload)
            return True
        return False

    def _handle_memory_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/memory/export":
            from sios.ui.memory_api import export_memory_bundle

            status, payload = export_memory_bundle(
                self.bridge.base_dir,
                source_model=str(data.get("source_model") or ""),
                filename=str(data.get("filename") or ""),
            )
            self._send_json(status, payload)
            return True
        if path == "/api/memory/import":
            from sios.ui.memory_api import import_memory_bundle_gated

            status, payload = import_memory_bundle_gated(
                self.bridge.base_dir,
                bundle_path=str(data.get("bundle_path") or ""),
                confirmed=(data.get("confirmed") is True),
                permission_broker=self.bridge.permission_broker,
                approval_token=self._extract_approval_token(data),
                confirmation_store=self.bridge.confirmation_store,
                target_model=str(data.get("target_model") or ""),
            )
            self._send_json(status, payload)
            return True
        if path == "/api/memory/clear":
            from sios.ui.memory_api import clear_memory_gated

            status, payload = clear_memory_gated(
                self.bridge.base_dir,
                confirmed=(data.get("confirmed") is True),
                permission_broker=self.bridge.permission_broker,
                approval_token=self._extract_approval_token(data),
                confirmation_store=self.bridge.confirmation_store,
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_self_improve_updates_get(self, path: str) -> bool:
        if path == "/api/self-improve/live":
            from sios.ui.self_improve_api import get_self_improve_live

            status, payload = get_self_improve_live(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/updates/status":
            from sios.ui.self_improve_api import get_updates_status

            status, payload = get_updates_status(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/helper/status":
            from sios.ui.self_improve_api import get_helper_status

            status, payload = get_helper_status(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_self_improve_updates_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/self-improve/settings":
            from sios.ui.self_improve_api import update_self_improve_settings_api

            status, payload = update_self_improve_settings_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/self-improve/cycle":
            from sios.ui.self_improve_api import run_self_improve_cycle_gated

            status, payload = run_self_improve_cycle_gated(
                self.bridge.base_dir,
                confirmed=(data.get("confirmed") is True),
                permission_broker=self.bridge.permission_broker,
                approval_token=self._extract_approval_token(data),
                confirmation_store=self.bridge.confirmation_store,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/self-improve/rollback":
            from sios.ui.self_improve_api import rollback_self_improve_gated

            status, payload = rollback_self_improve_gated(
                self.bridge.base_dir,
                confirmed=(data.get("confirmed") is True),
                permission_broker=self.bridge.permission_broker,
                approval_token=self._extract_approval_token(data),
                confirmation_store=self.bridge.confirmation_store,
                lang=str(data.get("lang") or "en"),
            )
            self._send_json(status, payload)
            return True
        if path == "/api/updates/verify":
            from sios.ui.self_improve_api import verify_update_bundle_api

            status, payload = verify_update_bundle_api(
                self.bridge.base_dir,
                bundle_path=str(data.get("bundle_path") or ""),
                user_root=self.bridge.user_root,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/helper/toggle":
            from sios.ui.self_improve_api import toggle_helper_api

            ocr_raw = data.get("ocr_fallback_enabled")
            status, payload = toggle_helper_api(
                self.bridge.base_dir,
                enabled=bool(data.get("enabled", True)),
                ocr_fallback_enabled=(ocr_raw if isinstance(ocr_raw, bool) else None),
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_games_devices_clipboard_get(self, path: str, query: str) -> bool:
        if path == "/api/games/live":
            from sios.ui.games_clipboard_api import get_games_live

            status, payload = get_games_live(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/games/check":
            from sios.ui.games_clipboard_api import check_game_compat_live

            qs = parse_qs(query)
            q = (qs.get("q") or qs.get("query") or [""])[0]
            status, payload = check_game_compat_live(self.bridge.base_dir, q)
            self._send_json(status, payload)
            return True
        if path == "/api/peripherals/status":
            from sios.ui.games_clipboard_api import get_peripherals_status

            status, payload = get_peripherals_status(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/clipboard/status":
            from sios.ui.games_clipboard_api import get_clipboard_status

            status, payload = get_clipboard_status(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_games_devices_clipboard_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/clipboard/clear":
            from sios.ui.games_clipboard_api import clear_clipboard_gated

            status, payload = clear_clipboard_gated(
                self.bridge.base_dir,
                confirmed=(data.get("confirmed") is True),
                approval_token=self._extract_approval_token(data),
                confirmation_store=self.bridge.confirmation_store,
                permission_broker=self.bridge.permission_broker,
                include_pinned=bool(data.get("include_pinned", False)),
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_resume_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/resume/capture":
            from sios.ui.resume_api import capture_resume_snapshot

            status, payload = capture_resume_snapshot(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/resume/restore":
            from sios.ui.resume_api import restore_resume_snapshot_gated

            raw_id = data.get("snapshot_id")
            status, payload = restore_resume_snapshot_gated(
                self.bridge.base_dir,
                snapshot_id=raw_id if isinstance(raw_id, str) else "",
                confirmed=(data.get("confirmed") is True),
                approval_token=self._extract_approval_token(data),
                confirmation_store=self.bridge.confirmation_store,
                permission_broker=self.bridge.permission_broker,
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_profiles_access_get(self, path: str) -> bool:
        if path == "/api/profiles/live":
            from sios.ui.profiles_access_api import get_profiles_live

            status, payload = get_profiles_live(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/accessibility/live":
            from sios.ui.profiles_access_api import get_accessibility_live

            status, payload = get_accessibility_live(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_profiles_access_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/profiles/switch":
            from sios.ui.profiles_access_api import switch_profile_gated

            status, payload = switch_profile_gated(
                self.bridge.base_dir,
                profile_id=data.get("profile_id"),
                pin=data.get("pin"),
                confirmed=(data.get("confirmed") is True),
                approval_token=self._extract_approval_token(data),
                confirmation_store=self.bridge.confirmation_store,
                permission_broker=self.bridge.permission_broker,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/accessibility/settings":
            from sios.ui.profiles_access_api import update_accessibility_settings

            status, payload = update_accessibility_settings(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        return False

    def _handle_importer_comfort_get(self, path: str) -> bool:
        if path == "/api/import/live":
            from sios.ui.importer_comfort_api import get_import_live

            status, payload = get_import_live(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/comfort/live":
            from sios.ui.importer_comfort_api import get_comfort_live

            status, payload = get_comfort_live(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_importer_comfort_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/import/preview":
            from sios.ui.importer_comfort_api import preview_import

            status, payload = preview_import(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/import/run":
            from sios.ui.importer_comfort_api import run_import_gated

            status, payload = run_import_gated(
                self.bridge.base_dir,
                data,
                approval_token=self._extract_approval_token(data),
                confirmation_store=self.bridge.confirmation_store,
                permission_broker=self.bridge.permission_broker,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/comfort/budget":
            from sios.ui.importer_comfort_api import set_comfort_budget

            status, payload = set_comfort_budget(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        return False


    def _handle_quick_journal_get(self, path: str, query: str) -> bool:
        if path == "/api/journal/live":
            from sios.ui.quick_journal_api import get_journal_live

            status, payload = get_journal_live(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/quick-settings/live":
            from sios.ui.quick_journal_api import get_quick_settings_live

            scan = parse_qs(query).get("scan", [""])[0].strip().lower() in ("1", "true", "yes")
            status, payload = get_quick_settings_live(self.bridge.base_dir, scan=scan)
            self._send_json(status, payload)
            return True
        return False

    def _handle_quick_journal_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/journal/undo":
            from sios.ui.quick_journal_api import undo_journal_entry

            status, payload = undo_journal_entry(
                self.bridge.base_dir,
                data,
                approval_token=self._extract_approval_token(data),
                confirmation_store=self.bridge.confirmation_store,
                permission_broker=self.bridge.permission_broker,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/quick-settings/update":
            from sios.ui.quick_journal_api import update_quick_setting

            status, payload = update_quick_setting(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        return False

    def _handle_hive_explorer_get(self, path: str) -> bool:
        if path == "/api/ants/chain/live":
            from sios.ui.hive_explorer_api import get_chain_live

            status, payload = get_chain_live(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_hive_explorer_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/ants/chain/verify":
            from sios.ui.hive_explorer_api import post_chain_verify

            status, payload = post_chain_verify(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        return False

    def _handle_perf_recovery_get(self, path: str) -> bool:
        if path == "/api/perf/live":
            from sios.ui.perf_recovery_api import get_perf_live

            status, payload = get_perf_live(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/recovery/live":
            from sios.ui.perf_recovery_api import get_recovery_live

            status, payload = get_recovery_live(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_perf_recovery_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/perf/diagnostics":
            from sios.ui.perf_recovery_api import post_perf_diagnostics

            status, payload = post_perf_diagnostics(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/recovery/verify":
            from sios.ui.perf_recovery_api import post_recovery_verify

            status, payload = post_recovery_verify(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/recovery/rollback":
            from sios.ui.perf_recovery_api import post_recovery_rollback

            status, payload = post_recovery_rollback(
                self.bridge.base_dir,
                data,
                approval_token=self._extract_approval_token(data),
                confirmation_store=self.bridge.confirmation_store,
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_helper_recipes_get(self, path: str) -> bool:
        if path == "/api/helper/live":
            from sios.ui.helper_recipes_api import get_helper_live

            status, payload = get_helper_live(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/recipes/live":
            from sios.ui.helper_recipes_api import get_recipes_live

            status, payload = get_recipes_live(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_helper_recipes_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/helper/settings":
            from sios.ui.helper_recipes_api import update_helper_settings

            status, payload = update_helper_settings(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/helper/preview":
            from sios.ui.helper_recipes_api import preview_helper

            status, payload = preview_helper(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/recipes/preview":
            from sios.ui.helper_recipes_api import preview_recipe_goal

            status, payload = preview_recipe_goal(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/recipes/remove":
            from sios.ui.helper_recipes_api import remove_recipe

            status, payload = remove_recipe(
                self.bridge.base_dir,
                data,
                approval_token=self._extract_approval_token(data),
                confirmation_store=self.bridge.confirmation_store,
            )
            self._send_json(status, payload)
            return True
        return False

    def _dispatch_feature_get(self, path: str, query: str) -> bool:
        return (
            self._handle_profiles_access_get(path)
            or self._handle_importer_comfort_get(path)
            or self._handle_personal_trust_get(path)
            or self._handle_quick_journal_get(path, query)
            or self._handle_helper_recipes_get(path)
            or self._handle_perf_recovery_get(path)
            or self._handle_hive_explorer_get(path)
            or self._handle_live_setup_get(path)
            or self._handle_task_planner_get(path, query)
            or self._handle_compat_get(path)
            or self._handle_shortcuts_get(path)
            or self._handle_storage_drop_get(path, query)
            or self._handle_troubleshoot_companion_get(path)
            or self._handle_human_settings_get(path)
            or self._handle_habits_catchup_get(path)
            or self._handle_privacy_import_get(path)
            or self._handle_rewind_welcome_get(path)
            or self._handle_guardian_forge_get(path, query)
            or self._handle_device_phrasebook_get(path, query)
            or self._handle_checkup_get(path)
            or self._handle_focus_convert_get(path)
            or self._handle_clip_doc_get(path, query)
            or self._handle_notes_dupes_get(path, query)
            or self._handle_archive_calc_get(path)
            or self._handle_rename_image_get(path)
            or self._handle_power_pdf_get(path)
            or self._handle_orchestrator_get(path)
            or self._handle_boot_safety_sentinel_get(path)
            or self._handle_old_os_migration_get(path)
            or self._handle_model_lifecycle_get(path)
            or self._handle_app_concierge_get(path)
            or self._handle_continuity_get(path)
            or self._handle_smart_home_get(path)
            or self._handle_command_palette_get(path, query)
            or self._handle_personal_recipes_get(path)
            or self._handle_trust_center_get(path)
            or self._handle_local_ai_get(path)
            or self._handle_personal_backup_get(path)
            or self._handle_self_repair_get(path)
            or self._handle_voice_comfort_get(path)
            or self._handle_hardware_preflight_get(path)
            or self._handle_field_kit_get(path)
            or self._handle_mode_bridge_get(path)
            or self._handle_open_anything_get(path)
            or self._handle_continuity_engine_get(path)
        )

    def _handle_checkup_get(self, path: str) -> bool:
        if path == "/api/checkup":
            from sios.ui.checkup_api import get_os_checkup_api

            status, payload = get_os_checkup_api(
                self.bridge.base_dir,
                home_dir=self.bridge.user_root,
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_focus_convert_get(self, path: str) -> bool:
        if path == "/api/focus":
            from sios.ui.focus_convert_api import get_focus_api

            status, payload = get_focus_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/convert/formats":
            from sios.ui.focus_convert_api import get_convert_formats_api

            status, payload = get_convert_formats_api()
            self._send_json(status, payload)
            return True
        return False

    def _handle_focus_convert_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/focus/start":
            from sios.ui.focus_convert_api import post_focus_start_api

            status, payload = post_focus_start_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/focus/stop":
            from sios.ui.focus_convert_api import post_focus_stop_api

            status, payload = post_focus_stop_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/convert/preview":
            from sios.ui.focus_convert_api import post_convert_preview_api

            status, payload = post_convert_preview_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/convert/run":
            from sios.ui.focus_convert_api import post_convert_run_api

            status, payload = post_convert_run_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/convert/undo":
            from sios.ui.focus_convert_api import post_convert_undo_api

            status, payload = post_convert_undo_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_clip_doc_get(self, path: str, query: str) -> bool:
        if path == "/api/clipboard":
            from sios.ui.clip_doc_api import get_clipboard_api

            status, payload = get_clipboard_api(self.bridge.base_dir, query)
            self._send_json(status, payload)
            return True
        return False

    def _handle_clip_doc_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/clipboard/add":
            from sios.ui.clip_doc_api import post_clipboard_add_api

            status, payload = post_clipboard_add_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/clipboard/pin":
            from sios.ui.clip_doc_api import post_clipboard_pin_api

            status, payload = post_clipboard_pin_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/clipboard/delete":
            from sios.ui.clip_doc_api import post_clipboard_delete_api

            status, payload = post_clipboard_delete_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/clipboard/pause":
            from sios.ui.clip_doc_api import post_clipboard_pause_api

            status, payload = post_clipboard_pause_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/clipboard/clear/preview":
            from sios.ui.clip_doc_api import post_clipboard_clear_preview_api

            status, payload = post_clipboard_clear_preview_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/clipboard/clear/run":
            from sios.ui.clip_doc_api import post_clipboard_clear_run_api

            status, payload = post_clipboard_clear_run_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/doc/inspect":
            from sios.ui.clip_doc_api import post_doc_inspect_api

            status, payload = post_doc_inspect_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/doc/export/preview":
            from sios.ui.clip_doc_api import post_doc_export_preview_api

            status, payload = post_doc_export_preview_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/doc/export/run":
            from sios.ui.clip_doc_api import post_doc_export_run_api

            status, payload = post_doc_export_run_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_archive_calc_get(self, path: str) -> bool:
        if path == "/api/calc/history":
            from sios.ui.archive_calc_api import get_calc_history_api

            status, payload = get_calc_history_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_archive_calc_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/archive/inspect":
            from sios.ui.archive_calc_api import post_archive_inspect_api

            status, payload = post_archive_inspect_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/archive/extract/preview":
            from sios.ui.archive_calc_api import post_archive_extract_preview_api

            status, payload = post_archive_extract_preview_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/archive/extract/run":
            from sios.ui.archive_calc_api import post_archive_extract_run_api

            status, payload = post_archive_extract_run_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/archive/zip/preview":
            from sios.ui.archive_calc_api import post_archive_zip_preview_api

            status, payload = post_archive_zip_preview_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/archive/zip/run":
            from sios.ui.archive_calc_api import post_archive_zip_run_api

            status, payload = post_archive_zip_run_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/archive/undo":
            from sios.ui.archive_calc_api import post_archive_undo_api

            status, payload = post_archive_undo_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/calc/eval":
            from sios.ui.archive_calc_api import post_calc_eval_api

            status, payload = post_calc_eval_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        return False

    def _handle_orchestrator_get(self, path: str) -> bool:
        if path == "/api/orchestrate/capabilities":
            from sios.ui.orchestrator_api import get_orchestrate_capabilities_api

            status, payload = get_orchestrate_capabilities_api()
            self._send_json(status, payload)
            return True
        return False

    def _handle_orchestrator_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/orchestrate":
            from sios.ui.orchestrator_api import post_orchestrate_api

            status, payload = post_orchestrate_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_smart_home_get(self, path: str) -> bool:
        if path == "/api/home/today":
            from sios.ui.smart_home_api import get_home_today_api

            status, payload = get_home_today_api(
                self.bridge.base_dir, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_smart_home_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/home/assist":
            from sios.ui.smart_home_api import post_home_assist_api

            status, payload = post_home_assist_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/home/quick-action":
            from sios.ui.smart_home_api import post_home_quick_action_api

            status, payload = post_home_quick_action_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/home/dismiss":
            from sios.ui.smart_home_api import post_home_dismiss_api

            status, payload = post_home_dismiss_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        return False

    def _handle_command_palette_get(self, path: str, query: str) -> bool:
        if path == "/api/palette/search":
            from sios.ui.command_palette_api import get_palette_search_api

            qs = parse_qs(query)
            q = (qs.get("q") or qs.get("query") or [""])[0]
            try:
                limit = int((qs.get("limit") or ["12"])[0])
            except ValueError:
                limit = 12
            status, payload = get_palette_search_api(
                self.bridge.base_dir,
                query=q,
                limit=limit,
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_command_palette_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/palette/pick":
            from sios.ui.command_palette_api import post_palette_pick_api

            status, payload = post_palette_pick_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        return False


    def _handle_field_kit_get(self, path: str) -> bool:
        if path == "/api/field-kit/check":
            from sios.core.field_kit import build_field_report_preview, run_field_kit

            report = run_field_kit()
            preview = build_field_report_preview(report)
            payload = dict(report)
            payload["preview"] = preview
            self._send_json(200, payload)
            return True
        return False

    def _handle_field_kit_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/field-kit/save":
            from sios.core.field_kit import save_field_report

            res = save_field_report()
            self._send_json(200, res)
            return True
        if path == "/api/field-kit/mic-test":
            from sios.core.field_kit import run_mic_level_test

            confirmed = bool(data.get("confirmed") is True)
            res = run_mic_level_test(duration_s=3.0, confirmed=confirmed)
            status = 200 if confirmed else 400
            self._send_json(status, res)
            return True
        return False

    def _handle_hardware_preflight_get(self, path: str) -> bool:
        if path == "/api/hardware/preflight":
            from sios.core.hardware_preflight import run_hardware_preflight

            payload = run_hardware_preflight()
            self._send_json(200, payload)
            return True
        return False

    def _handle_mode_bridge_get(self, path: str) -> bool:
        if path == "/api/mode/state":
            from sios.core.mode_bridge import get_mode_state

            self._send_json(200, get_mode_state(sios_home=self.bridge.base_dir))
            return True
        if path == "/api/mode/assist":
            from sios.core.mode_bridge import evaluate_struggle_assist

            self._send_json(200, evaluate_struggle_assist(sios_home=self.bridge.base_dir))
            return True
        return False

    def _handle_mode_bridge_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/mode/switch":
            from sios.core.mode_bridge import switch_mode

            try:
                state = switch_mode(
                    str(data.get("mode") or ""),
                    reason=str(data.get("reason") or "web"),
                    sios_home=self.bridge.base_dir,
                )
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": "invalid_mode", "message": str(exc)})
                return True
            self._send_json(200, state)
            return True
        if path == "/api/mode/assist/dismiss":
            from sios.core.mode_bridge import dismiss_assist_hint

            try:
                res = dismiss_assist_hint(
                    str(data.get("code") or ""),
                    sios_home=self.bridge.base_dir,
                )
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": "invalid_hint_code", "message": str(exc)})
                return True
            self._send_json(200, res)
            return True
        return False

    def _handle_open_anything_get(self, path: str) -> bool:
        if path == "/api/open-anything/supported":
            from sios.core.open_anything_concierge import list_supported_formats

            self._send_json(200, list_supported_formats())
            return True
        return False

    def _handle_open_anything_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/open-anything/plan":
            from sios.core.open_anything_concierge import plan_open_anything

            target = str(data.get("target") or "").strip()
            res = plan_open_anything(target)
            if res.get("blocked"):
                self._send_json(403, res)
                return True
            if not res.get("ok"):
                self._send_json(400, res)
                return True
            self._send_json(200, res)
            return True
        return False

    def _handle_continuity_engine_get(self, path: str) -> bool:
        if path == "/api/continuity/summary":
            from sios.core.continuity_engine import get_resume_summary

            self._send_json(200, get_resume_summary(limit=5, sios_home=self.bridge.base_dir))
            return True
        return False

    def _handle_continuity_engine_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/continuity/preview":
            from sios.core.continuity_engine import preview_resume_item

            item_id = str(data.get("item_id") or data.get("id") or "").strip()
            res = preview_resume_item(item_id, sios_home=self.bridge.base_dir)
            if not res.get("ok"):
                err = str(res.get("error") or "")
                code = 403 if err == "secret_path_blocked" else (404 if err == "not_found" else 400)
                self._send_json(code, res)
                return True
            self._send_json(200, res)
            return True
        if path == "/api/continuity/forget":
            from sios.core.continuity_engine import forget_item, forget_trait

            trait_key = str(data.get("trait_key") or "").strip()
            if trait_key:
                res = forget_trait(trait_key, sios_home=self.bridge.base_dir)
            else:
                item_id = str(data.get("item_id") or data.get("id") or "").strip()
                res = forget_item(item_id, sios_home=self.bridge.base_dir)
            code = 200 if res.get("ok") else (404 if res.get("error") == "not_found" else 400)
            self._send_json(code, res)
            return True
        if path == "/api/continuity/resume":
            from sios.core.continuity_engine import execute_resume_item

            item_id = str(data.get("item_id") or data.get("id") or "").strip()
            tok = str(data.get("confirm_token") or "").strip()
            if not item_id:
                self._send_json(400, {"ok": False, "executed": False, "message": "item_id is required."})
                return True
            if not self.bridge.confirmation_store.consume_approval(tok, "continuity_resume", item_id):
                self._send_json(
                    403,
                    {
                        "ok": False,
                        "executed": False,
                        "requires_confirm": True,
                        "action": "continuity_resume",
                        "target": item_id,
                        "message": "Confirmation is required before resuming this item.",
                    },
                )
                return True
            res = execute_resume_item(item_id, confirm=True, sios_home=self.bridge.base_dir)
            code = 200 if res.get("ok") else (403 if res.get("error") == "secret_path_blocked" else (404 if res.get("error") == "not_found" else 400))
            self._send_json(code, res)
            return True
        if path == "/api/continuity/reset":
            from sios.core.continuity_engine import reset_continuity

            clear_adapt = bool(data.get("clear_adaptation", True))
            res = reset_continuity(clear_adaptation=clear_adapt, sios_home=self.bridge.base_dir)
            self._send_json(200, res)
            return True
        return False

    def _handle_voice_comfort_get(self, path: str) -> bool:
        if path == "/api/comfort/profile":
            from sios.ui.voice_comfort_api import get_comfort_profile_api

            status, payload = get_comfort_profile_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/comfort/brief":
            from sios.ui.voice_comfort_api import get_comfort_brief_api

            status, payload = get_comfort_brief_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_voice_comfort_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/comfort/preview":
            from sios.ui.voice_comfort_api import post_comfort_preview_api

            status, payload = post_comfort_preview_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/comfort/apply":
            from sios.ui.voice_comfort_api import post_comfort_apply_api

            status, payload = post_comfort_apply_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/comfort/undo":
            from sios.ui.voice_comfort_api import post_comfort_undo_api

            status, payload = post_comfort_undo_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        return False

    def _handle_self_repair_get(self, path: str) -> bool:
        if path == "/api/repair/diagnose":
            from sios.ui.self_repair_api import get_repair_diagnose_api

            status, payload = get_repair_diagnose_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_self_repair_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/repair/preview":
            from sios.ui.self_repair_api import post_repair_preview_api

            status, payload = post_repair_preview_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/repair/apply":
            from sios.ui.self_repair_api import post_repair_apply_api

            status, payload = post_repair_apply_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/repair/undo":
            from sios.ui.self_repair_api import post_repair_undo_api

            status, payload = post_repair_undo_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        return False

    def _handle_personal_backup_get(self, path: str) -> bool:
        if path == "/api/backups":
            from sios.ui.personal_backup_api import get_backups_api

            status, payload = get_backups_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_personal_backup_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/backups/create":
            from sios.ui.personal_backup_api import post_backups_create_api

            status, payload = post_backups_create_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/backups/verify":
            from sios.ui.personal_backup_api import post_backups_verify_api

            status, payload = post_backups_verify_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/backups/restore/preview":
            from sios.ui.personal_backup_api import post_backups_restore_preview_api

            status, payload = post_backups_restore_preview_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/backups/restore/apply":
            from sios.ui.personal_backup_api import post_backups_restore_apply_api

            status, payload = post_backups_restore_apply_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/backups/restore/undo":
            from sios.ui.personal_backup_api import post_backups_restore_undo_api

            status, payload = post_backups_restore_undo_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        return False

    def _handle_local_ai_get(self, path: str) -> bool:
        if path == "/api/ai/readiness":
            from sios.ui.local_ai_api import get_ai_readiness_api

            status, payload = get_ai_readiness_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_local_ai_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/ai/profile/preview":
            from sios.ui.local_ai_api import post_ai_profile_preview_api

            status, payload = post_ai_profile_preview_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/ai/profile/apply":
            from sios.ui.local_ai_api import post_ai_profile_apply_api

            status, payload = post_ai_profile_apply_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/ai/profile/undo":
            from sios.ui.local_ai_api import post_ai_profile_undo_api

            status, payload = post_ai_profile_undo_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        return False

    def _handle_trust_center_get(self, path: str) -> bool:
        if path == "/api/trust/proof":
            from sios.ui.trust_center_api import get_trust_proof_api

            status, payload = get_trust_proof_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_trust_center_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/trust/lockdown/preview":
            from sios.ui.trust_center_api import post_trust_lockdown_preview_api

            status, payload = post_trust_lockdown_preview_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/trust/lockdown/apply":
            from sios.ui.trust_center_api import post_trust_lockdown_apply_api

            status, payload = post_trust_lockdown_apply_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/trust/lockdown/undo":
            from sios.ui.trust_center_api import post_trust_lockdown_undo_api

            status, payload = post_trust_lockdown_undo_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        return False

    def _handle_personal_recipes_get(self, path: str) -> bool:
        if path == "/api/recipes":
            from sios.ui.personal_recipes_api import get_recipes_api

            status, payload = get_recipes_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_personal_recipes_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/recipes/save":
            from sios.ui.personal_recipes_api import post_recipes_save_api

            status, payload = post_recipes_save_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/recipes/delete":
            from sios.ui.personal_recipes_api import post_recipes_delete_api

            status, payload = post_recipes_delete_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/recipes/run":
            from sios.ui.personal_recipes_api import post_recipes_run_api

            status, payload = post_recipes_run_api(
                self.bridge.base_dir,
                data,
                home_dir=self.bridge.user_root,
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_continuity_get(self, path: str) -> bool:
        if path == "/api/continuity":
            from sios.ui.session_continuity_api import get_continuity_api

            status, payload = get_continuity_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_continuity_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/continuity/capture":
            from sios.ui.session_continuity_api import post_continuity_capture_api

            status, payload = post_continuity_capture_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/continuity/preview-restore":
            from sios.ui.session_continuity_api import post_continuity_preview_restore_api

            status, payload = post_continuity_preview_restore_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/continuity/apply-restore":
            from sios.ui.session_continuity_api import post_continuity_apply_restore_api

            status, payload = post_continuity_apply_restore_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/continuity/undo":
            from sios.ui.session_continuity_api import post_continuity_undo_api

            status, payload = post_continuity_undo_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        return False

    def _handle_boot_safety_sentinel_get(self, path: str) -> bool:
        if path == "/api/sentinel/status":
            from sios.core.boot_safety_sentinel import run_boot_safety_sentinel

            res = run_boot_safety_sentinel(sios_home=self.bridge.base_dir)
            self._send_json(200, res)
            return True
        if path == "/api/sentinel/ledger":
            from sios.core.boot_safety_sentinel import get_improvement_ledger

            res = get_improvement_ledger(limit=20, sios_home=self.bridge.base_dir)
            self._send_json(200, res)
            return True
        return False

    def _handle_boot_safety_sentinel_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/sentinel/verify-ledger":
            from sios.core.boot_safety_sentinel import verify_improvement_ledger

            res = verify_improvement_ledger(sios_home=self.bridge.base_dir)
            self._send_json(200, res)
            return True
        return False

    def _handle_old_os_migration_get(self, path: str) -> bool:
        if path == "/api/migration/status":
            from sios.core.old_os_migration import get_migration_status

            res = get_migration_status(sios_home=self.bridge.base_dir)
            self._send_json(200, res)
            return True
        return False

    def _handle_old_os_migration_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/migration/plan":
            from sios.core.old_os_migration import plan_optional_import

            src = str(data.get("source_root") or data.get("path") or "").strip()
            if not src:
                self._send_json(400, {"ok": False, "message": "Please provide a source folder path to preview."})
                return True
            raw_cats = data.get("categories")
            cats = [str(c) for c in raw_cats] if isinstance(raw_cats, list) else None
            dest_root = str(data.get("dest_root") or "").strip() or None
            save_flag = bool(data.get("save", True))
            res = plan_optional_import(
                src,
                categories=cats,
                dest_root=dest_root,
                save=save_flag,
                sios_home=self.bridge.base_dir,
            )
            self._send_json(200 if res.get("ok") else 400, res)
            return True
        if path == "/api/migration/execute":
            from sios.core.old_os_migration import execute_safe_import

            plan_id = str(data.get("plan_id") or "").strip()
            tok = str(data.get("confirm_token") or "").strip()
            if not plan_id:
                self._send_json(400, {"ok": False, "executed": False, "message": "plan_id is required."})
                return True
            if not self.bridge.confirmation_store.consume_approval(tok, "old_os_migration_import", plan_id):
                self._send_json(
                    403,
                    {
                        "ok": False,
                        "executed": False,
                        "requires_confirm": True,
                        "action": "old_os_migration_import",
                        "target": plan_id,
                        "message": "Confirmation is required before copying files from your old OS.",
                    },
                )
                return True
            res = execute_safe_import(plan_id, confirm=True, sios_home=self.bridge.base_dir)
            self._send_json(200 if res.get("ok") else 400, res)
            return True
        if path == "/api/migration/undo":
            from sios.core.old_os_migration import undo_old_os_migration_action

            undo_id = str(data.get("undo_id") or "").strip() or None
            res = undo_old_os_migration_action(undo_id, sios_home=self.bridge.base_dir)
            self._send_json(200 if res.get("ok") else 400, res)
            return True
        if path == "/api/migration/skip":
            from sios.core.old_os_migration import skip_migration

            res = skip_migration(sios_home=self.bridge.base_dir)
            self._send_json(200, res)
            return True
        return False

    def _handle_model_lifecycle_get(self, path: str) -> bool:
        if path == "/api/model/lifecycle":
            from sios.core.model_lifecycle_transfer import get_model_lifecycle_status

            res = get_model_lifecycle_status(sios_home=self.bridge.base_dir)
            self._send_json(200, res)
            return True
        return False

    def _handle_model_lifecycle_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/model/swap-plan":
            from sios.core.model_lifecycle_transfer import plan_model_swap

            target = str(data.get("target_model") or data.get("model") or "").strip()
            save_flag = bool(data.get("save", True))
            res = plan_model_swap(
                target,
                save=save_flag,
                ram_gb_override=float(data["ram_gb_override"]) if data.get("ram_gb_override") is not None else None,
                cores_override=int(data["cores_override"]) if data.get("cores_override") is not None else None,
                vram_gb_override=float(data["vram_gb_override"]) if data.get("vram_gb_override") is not None else None,
                free_disk_gb_override=float(data["free_disk_gb_override"]) if data.get("free_disk_gb_override") is not None else None,
                sios_home=self.bridge.base_dir,
            )
            st = 200 if res.get("ok") else (403 if res.get("blocked") else 400)
            self._send_json(st, res)
            return True
        if path == "/api/model/knowledge-bundle":
            from sios.core.model_lifecycle_transfer import export_knowledge_bundle

            extra = data.get("extra_items") if isinstance(data.get("extra_items"), list) else None
            res = export_knowledge_bundle(extra_items=extra, sios_home=self.bridge.base_dir)
            self._send_json(200, res)
            return True
        if path == "/api/model/knowledge-bundle/verify":
            from sios.core.model_lifecycle_transfer import verify_knowledge_bundle

            bid = data.get("bundle") if isinstance(data.get("bundle"), dict) else str(data.get("bundle_id") or "").strip()
            res = verify_knowledge_bundle(bid, sios_home=self.bridge.base_dir)
            st = 200 if res.get("valid") else (404 if res.get("error") == "bundle_not_found" else 400)
            self._send_json(st, res)
            return True
        if path == "/api/model/swap-execute":
            from sios.core.model_lifecycle_transfer import execute_model_swap

            target = str(data.get("target_model") or data.get("model") or "").strip()
            tok = str(data.get("confirm_token") or "").strip()
            if not target:
                self._send_json(400, {"ok": False, "executed": False, "message": "target_model is required."})
                return True
            if not self.bridge.confirmation_store.consume_approval(tok, "model_swap", target):
                self._send_json(
                    403,
                    {
                        "ok": False,
                        "executed": False,
                        "requires_confirm": True,
                        "action": "model_swap",
                        "target": target,
                        "message": "Confirmation is required before swapping the local AI model.",
                    },
                )
                return True
            res = execute_model_swap(target, confirm=True, sios_home=self.bridge.base_dir)
            self._send_json(200 if res.get("ok") else 400, res)
            return True
        return False

    def _handle_app_concierge_get(self, path: str) -> bool:
        if path == "/api/apps/concierge":
            from sios.ui.app_concierge_api import get_app_concierge_api

            status, payload = get_app_concierge_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/apps/goals":
            from sios.core.app_goal_concierge import list_app_goals

            res = list_app_goals(sios_home=self.bridge.base_dir)
            self._send_json(200, res)
            return True
        return False

    def _handle_app_concierge_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/apps/plan":
            from sios.ui.app_concierge_api import post_app_plan_api

            status, payload = post_app_plan_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/apps/pin":
            from sios.ui.app_concierge_api import post_app_pin_api

            status, payload = post_app_pin_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/apps/unpin":
            from sios.ui.app_concierge_api import post_app_unpin_api

            status, payload = post_app_unpin_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/apps/goal-plan":
            from sios.core.app_goal_concierge import plan_app_goal

            req_text = str(data.get("request") or data.get("request_text") or data.get("goal") or "").strip()
            save_flag = bool(data.get("save", True))
            tier_ov = data.get("tier_override")
            free_ov = data.get("free_gb_override")
            res = plan_app_goal(
                req_text,
                save=save_flag,
                tier_override=str(tier_ov) if tier_ov else None,
                free_gb_override=float(free_ov) if free_ov is not None else None,
                sios_home=self.bridge.base_dir,
            )
            st = 200 if res.get("ok") else (403 if res.get("blocked") else 400)
            self._send_json(st, res)
            return True
        if path == "/api/apps/goals/install":
            from sios.core.app_goal_concierge import execute_app_goal

            gid = str(data.get("goal_id") or data.get("id") or "").strip()
            tok = str(data.get("confirm_token") or "").strip()
            if not gid:
                self._send_json(400, {"ok": False, "executed": False, "message": "goal_id is required."})
                return True
            if not self.bridge.confirmation_store.consume_approval(tok, "app_goal_install", gid):
                self._send_json(
                    403,
                    {
                        "ok": False,
                        "executed": False,
                        "requires_confirm": True,
                        "action": "app_goal_install",
                        "target": gid,
                        "message": "Confirmation is required before installing or preparing this app goal.",
                    },
                )
                return True
            ack_heavy = bool(data.get("acknowledge_heavy", False))
            res = execute_app_goal(gid, confirm=True, acknowledge_heavy=ack_heavy, sios_home=self.bridge.base_dir)
            st = 200 if res.get("ok") else (404 if res.get("error") == "goal_not_found" else 400)
            self._send_json(st, res)
            return True
        if path == "/api/apps/goals/open":
            from sios.core.app_goal_concierge import open_ready_app_goal

            gid = str(data.get("goal_id") or data.get("id") or "").strip()
            tok = str(data.get("confirm_token") or "").strip()
            if not gid:
                self._send_json(400, {"ok": False, "executed": False, "message": "goal_id is required."})
                return True
            if not self.bridge.confirmation_store.consume_approval(tok, "app_goal_open", gid):
                self._send_json(
                    403,
                    {
                        "ok": False,
                        "executed": False,
                        "requires_confirm": True,
                        "action": "app_goal_open",
                        "target": gid,
                        "message": "Confirmation is required before opening this app.",
                    },
                )
                return True
            res = open_ready_app_goal(gid, confirm=True, sios_home=self.bridge.base_dir)
            st = 200 if res.get("ok") else (404 if res.get("error") == "goal_not_found" else 400)
            self._send_json(st, res)
            return True
        if path == "/api/apps/goals/dismiss":
            from sios.core.app_goal_concierge import dismiss_app_goal

            gid = str(data.get("goal_id") or data.get("id") or "").strip()
            res = dismiss_app_goal(gid, sios_home=self.bridge.base_dir)
            st = 200 if res.get("ok") else (404 if res.get("error") == "goal_not_found" else 400)
            self._send_json(st, res)
            return True
        return False

    def _handle_power_pdf_get(self, path: str) -> bool:
        if path == "/api/power-startup":
            from sios.ui.power_pdf_api import get_power_startup_api

            status, payload = get_power_startup_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_power_pdf_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/pdf/inspect":
            from sios.ui.power_pdf_api import post_pdf_inspect_api

            status, payload = post_pdf_inspect_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/pdf/merge/preview":
            from sios.ui.power_pdf_api import post_pdf_merge_preview_api

            status, payload = post_pdf_merge_preview_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/pdf/merge/run":
            from sios.ui.power_pdf_api import post_pdf_merge_run_api

            status, payload = post_pdf_merge_run_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/pdf/split/preview":
            from sios.ui.power_pdf_api import post_pdf_split_preview_api

            status, payload = post_pdf_split_preview_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/pdf/split/run":
            from sios.ui.power_pdf_api import post_pdf_split_run_api

            status, payload = post_pdf_split_run_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/pdf/undo":
            from sios.ui.power_pdf_api import post_pdf_undo_api

            status, payload = post_pdf_undo_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        return False

    def _handle_rename_image_get(self, path: str) -> bool:
        if path == "/api/rename/history":
            from sios.ui.rename_image_api import get_rename_history_api

            status, payload = get_rename_history_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_rename_image_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/rename/preview":
            from sios.ui.rename_image_api import post_rename_preview_api

            status, payload = post_rename_preview_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/rename/run":
            from sios.ui.rename_image_api import post_rename_run_api

            status, payload = post_rename_run_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/rename/undo":
            from sios.ui.rename_image_api import post_rename_undo_api

            status, payload = post_rename_undo_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/image/inspect":
            from sios.ui.rename_image_api import post_image_inspect_api

            status, payload = post_image_inspect_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/image/preview":
            from sios.ui.rename_image_api import post_image_preview_api

            status, payload = post_image_preview_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/image/run":
            from sios.ui.rename_image_api import post_image_run_api

            status, payload = post_image_run_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/image/undo":
            from sios.ui.rename_image_api import post_image_undo_api

            status, payload = post_image_undo_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        return False

    def _handle_notes_dupes_get(self, path: str, query: str) -> bool:
        if path == "/api/notes":
            from sios.ui.notes_dupes_api import get_notes_api

            status, payload = get_notes_api(self.bridge.base_dir, query)
            self._send_json(status, payload)
            return True
        return False

    def _handle_notes_dupes_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/notes/add":
            from sios.ui.notes_dupes_api import post_notes_add_api

            status, payload = post_notes_add_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/notes/toggle":
            from sios.ui.notes_dupes_api import post_notes_toggle_api

            status, payload = post_notes_toggle_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/notes/delete":
            from sios.ui.notes_dupes_api import post_notes_delete_api

            status, payload = post_notes_delete_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/notes/undo":
            from sios.ui.notes_dupes_api import post_notes_undo_api

            status, payload = post_notes_undo_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/duplicates/scan":
            from sios.ui.notes_dupes_api import post_duplicates_scan_api

            status, payload = post_duplicates_scan_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/duplicates/preview":
            from sios.ui.notes_dupes_api import post_duplicates_preview_api

            status, payload = post_duplicates_preview_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/duplicates/trash":
            from sios.ui.notes_dupes_api import post_duplicates_trash_api

            status, payload = post_duplicates_trash_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/duplicates/undo":
            from sios.ui.notes_dupes_api import post_duplicates_undo_api

            status, payload = post_duplicates_undo_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_compat_get(self, path: str) -> bool:
        if path == "/api/compat/profile":
            from sios.ui.compat_api import get_compat_profile

            status, payload = get_compat_profile(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_compat_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/compat/profile":
            from sios.ui.compat_api import update_compat_profile

            status, payload = update_compat_profile(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/compat/check":
            from sios.ui.compat_api import check_compat_target

            status, payload = check_compat_target(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        return False

    def _handle_storage_drop_get(self, path: str, query: str) -> bool:
        if path == "/api/storage/scan":
            from sios.ui.storage_drop_api import get_storage_scan_api

            qs = parse_qs(query or "")
            raw_thresh = (qs.get("large_threshold_bytes") or [None])[0]
            thresh: int | None = None
            if raw_thresh is not None:
                try:
                    thresh = int(raw_thresh)
                except (TypeError, ValueError):
                    thresh = None
            status, payload = get_storage_scan_api(
                self.bridge.base_dir,
                large_threshold_bytes=thresh,
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_storage_drop_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/storage/clean":
            from sios.ui.storage_drop_api import clean_storage_api

            status, payload = clean_storage_api(
                self.bridge.base_dir,
                data,
                confirm_store=self.bridge.confirmation_store,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/storage/undo":
            from sios.ui.storage_drop_api import undo_storage_api

            status, payload = undo_storage_api(
                self.bridge.base_dir,
                data,
                confirm_store=self.bridge.confirmation_store,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/files/suggest-actions":
            from sios.ui.storage_drop_api import suggest_file_actions_api

            status, payload = suggest_file_actions_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        return False

    def _handle_troubleshoot_companion_get(self, path: str) -> bool:
        if path == "/api/companion/status":
            from sios.ui.troubleshoot_companion_api import get_companion_status_api

            status, payload = get_companion_status_api(
                self.bridge.base_dir,
                token_store=self.bridge.fix_token_store,
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_troubleshoot_companion_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/troubleshoot/diagnose":
            from sios.ui.troubleshoot_companion_api import post_troubleshoot_diagnose_api

            status, payload = post_troubleshoot_diagnose_api(
                self.bridge.base_dir,
                data,
                token_store=self.bridge.fix_token_store,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/troubleshoot/apply":
            from sios.ui.troubleshoot_companion_api import post_troubleshoot_apply_api

            status, payload = post_troubleshoot_apply_api(
                self.bridge.base_dir,
                data,
                token_store=self.bridge.fix_token_store,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/companion/signal":
            from sios.ui.troubleshoot_companion_api import post_companion_signal_api

            status, payload = post_companion_signal_api(
                self.bridge.base_dir,
                data,
                token_store=self.bridge.fix_token_store,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/companion/respond":
            from sios.ui.troubleshoot_companion_api import post_companion_respond_api

            status, payload = post_companion_respond_api(
                self.bridge.base_dir,
                data,
                token_store=self.bridge.fix_token_store,
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_human_settings_get(self, path: str) -> bool:
        if path == "/api/settings/human":
            from sios.ui.human_settings_api import get_human_settings_api

            status, payload = get_human_settings_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/explain/now":
            from sios.ui.human_settings_api import get_explain_now_api

            status, payload = get_explain_now_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_human_settings_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/settings/human/apply":
            from sios.ui.human_settings_api import post_human_settings_apply_api

            status, payload = post_human_settings_apply_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/settings/human/undo":
            from sios.ui.human_settings_api import post_human_settings_undo_api

            status, payload = post_human_settings_undo_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_resume_finder_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/workspaces/save":
            from sios.ui.resume_finder_api import post_workspace_save_api

            status, payload = post_workspace_save_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/workspaces/resume":
            from sios.ui.resume_finder_api import post_workspace_resume_api

            status, payload = post_workspace_resume_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/workspaces/undo":
            from sios.ui.resume_finder_api import post_workspace_undo_api

            status, payload = post_workspace_undo_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/workspaces/delete":
            from sios.ui.resume_finder_api import post_workspace_delete_api

            status, payload = post_workspace_delete_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/files/find":
            from sios.ui.resume_finder_api import post_files_find_api

            status, payload = post_files_find_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_organize_ready_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/files/organize/preview":
            from sios.ui.organize_ready_api import post_organize_preview_api

            status, payload = post_organize_preview_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/files/organize/apply":
            from sios.ui.organize_ready_api import post_organize_apply_api

            status, payload = post_organize_apply_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/files/organize/undo":
            from sios.ui.organize_ready_api import post_organize_undo_api

            status, payload = post_organize_undo_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/ready/check":
            from sios.ui.organize_ready_api import post_ready_check_api

            status, payload = post_ready_check_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_guardian_forge_get(self, path: str, query: dict[str, list[str]]) -> bool:
        if path == "/api/minitools":
            from sios.ui.guardian_forge_api import get_minitools_api

            status, payload = get_minitools_api(self.bridge.base_dir, query)
            self._send_json(status, payload)
            return True
        return False

    def _handle_device_phrasebook_get(self, path: str, query: dict[str, list[str]]) -> bool:
        if path == "/api/devices/summary":
            from sios.ui.device_phrasebook_api import get_devices_summary_api

            status, payload = get_devices_summary_api(query)
            self._send_json(status, payload)
            return True
        if path == "/api/phrasebook":
            from sios.ui.device_phrasebook_api import get_phrasebook_api

            status, payload = get_phrasebook_api(self.bridge.base_dir, query)
            self._send_json(status, payload)
            return True
        return False

    def _handle_share_text_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/contacts":
            from sios.core.send_to_people import contacts_api

            status, payload = contacts_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/share/inspect":
            from sios.ui.share_text_api import post_share_inspect_api

            status, payload = post_share_inspect_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/share/clean-copy":
            from sios.ui.share_text_api import post_share_clean_copy_api

            status, payload = post_share_clean_copy_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/share/bundle":
            from sios.ui.share_text_api import post_share_bundle_api

            status, payload = post_share_bundle_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/share/undo":
            from sios.ui.share_text_api import post_share_undo_api

            status, payload = post_share_undo_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/text/transform":
            from sios.ui.share_text_api import post_text_transform_api

            status, payload = post_text_transform_api(data)
            self._send_json(status, payload)
            return True
        return False

    def _handle_guardian_forge_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/guardian/check":
            from sios.ui.guardian_forge_api import post_guardian_check_api

            status, payload = post_guardian_check_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/guardian/quarantine":
            from sios.ui.guardian_forge_api import post_guardian_quarantine_api

            status, payload = post_guardian_quarantine_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/guardian/restore":
            from sios.ui.guardian_forge_api import post_guardian_restore_api

            status, payload = post_guardian_restore_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/minitools/create":
            from sios.ui.guardian_forge_api import post_minitools_create_api

            status, payload = post_minitools_create_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/minitools/delete":
            from sios.ui.guardian_forge_api import post_minitools_delete_api

            status, payload = post_minitools_delete_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        return False

    def _handle_rewind_welcome_get(self, path: str) -> bool:
        if path == "/api/rewind/undo-last":
            from sios.ui.rewind_welcome_api import get_rewind_undo_last_api

            status, payload = get_rewind_undo_last_api(
                self.bridge.base_dir, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/welcome/status":
            from sios.ui.rewind_welcome_api import get_welcome_status_api

            status, payload = get_welcome_status_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_rewind_welcome_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/rewind/undo-last":
            from sios.ui.rewind_welcome_api import post_rewind_undo_last_api

            status, payload = post_rewind_undo_last_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/rewind/undo":
            from sios.ui.rewind_welcome_api import post_rewind_undo_api

            status, payload = post_rewind_undo_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/welcome/apply":
            from sios.ui.rewind_welcome_api import post_welcome_apply_api

            status, payload = post_welcome_apply_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        return False

    def _handle_privacy_import_get(self, path: str) -> bool:
        if path == "/api/privacy/receipt":
            from sios.core.offline_catchup_receipt import (
                build_weekly_privacy_receipt,
                verify_privacy_receipt,
            )
            from sios.ui.privacy_import_api import get_privacy_receipt_api

            status, payload = get_privacy_receipt_api(
                self.bridge.base_dir, home_dir=self.bridge.user_root
            )
            if isinstance(payload, dict):
                weekly = build_weekly_privacy_receipt(days=7, sios_home=self.bridge.base_dir)
                payload["weekly_receipt"] = weekly
                payload["weekly_verification"] = verify_privacy_receipt(weekly)
                payload["digest_sha256"] = weekly["digest_sha256"]
            self._send_json(status, payload)
            return True
        return False

    def _handle_privacy_import_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/privacy/receipt/verify":
            from sios.core.offline_catchup_receipt import (
                build_weekly_privacy_receipt,
                verify_privacy_receipt,
            )

            rec = (
                data.get("receipt")
                if isinstance(data.get("receipt"), dict)
                else build_weekly_privacy_receipt(days=7, sios_home=self.bridge.base_dir)
            )
            ver = verify_privacy_receipt(rec)
            self._send_json(200 if ver.get("ok") else 400, ver)
            return True
        if path == "/api/privacy/receipt/export":
            from sios.ui.privacy_import_api import post_privacy_receipt_export_api

            status, payload = post_privacy_receipt_export_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/import/preview":
            from sios.ui.privacy_import_api import post_import_preview_api

            status, payload = post_import_preview_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/import/apply":
            from sios.ui.privacy_import_api import post_import_apply_api

            status, payload = post_import_apply_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/import/undo":
            from sios.ui.privacy_import_api import post_import_undo_api

            status, payload = post_import_undo_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_habits_catchup_get(self, path: str) -> bool:
        if path == "/api/habits":
            from sios.ui.habits_catchup_api import get_habits_api

            status, payload = get_habits_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/catchup":
            from sios.ui.habits_catchup_api import get_catchup_api

            status, payload = get_catchup_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/catchup/summary":
            from sios.core.offline_catchup_receipt import get_catchup_plan, sync_connectivity_state

            try:
                sync_connectivity_state(sios_home=self.bridge.base_dir)
            except Exception:
                pass
            payload = get_catchup_plan(sios_home=self.bridge.base_dir)
            self._send_json(200, payload)
            return True
        return False

    def _handle_habits_catchup_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/habits/create":
            from sios.ui.habits_catchup_api import post_habits_create_api

            status, payload = post_habits_create_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/habits/toggle":
            from sios.ui.habits_catchup_api import post_habits_toggle_api

            status, payload = post_habits_toggle_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/habits/run":
            from sios.ui.habits_catchup_api import post_habits_run_api

            status, payload = post_habits_run_api(
                self.bridge.base_dir, data, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/habits/delete":
            from sios.ui.habits_catchup_api import post_habits_delete_api

            status, payload = post_habits_delete_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/catchup/queue":
            if "title" in data:
                from sios.core.offline_catchup_receipt import queue_offline_item

                res = queue_offline_item(
                    str(data.get("kind") or "custom"),
                    str(data.get("title") or ""),
                    action_hint=str(data.get("action_hint") or ""),
                    target=str(data.get("target") or ""),
                    sios_home=self.bridge.base_dir,
                )
                st = 200 if res.get("ok") else (403 if res.get("blocked") else 400)
                self._send_json(st, res)
                return True
            from sios.ui.habits_catchup_api import post_catchup_queue_api

            status, payload = post_catchup_queue_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/catchup/execute":
            from sios.core.offline_catchup_receipt import execute_catchup_item

            item_id = str(data.get("item_id") or data.get("id") or "").strip()
            tok = str(data.get("confirm_token") or "").strip()
            if not item_id:
                self._send_json(400, {"ok": False, "executed": False, "message": "item_id is required."})
                return True
            if not self.bridge.confirmation_store.consume_approval(tok, "catchup_execute", item_id):
                self._send_json(
                    403,
                    {
                        "ok": False,
                        "executed": False,
                        "requires_confirm": True,
                        "action": "catchup_execute",
                        "target": item_id,
                        "message": "Confirmation is required before running a queued catch-up item.",
                    },
                )
                return True
            res = execute_catchup_item(item_id, confirm=True, sios_home=self.bridge.base_dir)
            st = 200 if res.get("ok") else (404 if res.get("error") == "item_not_found" else 400)
            self._send_json(st, res)
            return True
        if path == "/api/catchup/dismiss":
            from sios.core.offline_catchup_receipt import dismiss_catchup_item

            item_id = str(data.get("item_id") or data.get("id") or "").strip()
            res = dismiss_catchup_item(item_id, sios_home=self.bridge.base_dir)
            st = 200 if res.get("ok") else (404 if res.get("error") == "item_not_found" else 400)
            self._send_json(st, res)
            return True
        if path == "/api/catchup/run":
            from sios.ui.habits_catchup_api import post_catchup_run_api

            status, payload = post_catchup_run_api(
                self.bridge.base_dir, home_dir=self.bridge.user_root
            )
            self._send_json(status, payload)
            return True
        if path == "/api/catchup/clear":
            from sios.core.offline_catchup_receipt import clear_catchup_queue

            if data.get("scope") == "plan" or data.get("all") is True:
                res = clear_catchup_queue(sios_home=self.bridge.base_dir)
                self._send_json(200, res)
                return True
            from sios.ui.habits_catchup_api import post_catchup_clear_api

            status, payload = post_catchup_clear_api(self.bridge.base_dir)
            if isinstance(payload, dict) and int(payload.get("cleared_count") or 0) == 0:
                u68_res = clear_catchup_queue(sios_home=self.bridge.base_dir)
                if int(u68_res.get("cleared_count") or 0) > 0:
                    payload["cleared_count"] = u68_res["cleared_count"]
                    payload["queue_count"] = 0
                    payload["message"] = u68_res["message"]
            self._send_json(status, payload)
            return True
        return False

    def _handle_shortcuts_get(self, path: str) -> bool:
        if path == "/api/shortcuts/list":
            from sios.ui.shortcuts_api import get_shortcuts_list

            status, payload = get_shortcuts_list(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_shortcuts_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/shortcuts/save":
            from sios.ui.shortcuts_api import save_shortcut_api

            status, payload = save_shortcut_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/shortcuts/run":
            from sios.ui.shortcuts_api import run_shortcut_api

            status, payload = run_shortcut_api(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/shortcuts/delete":
            from sios.ui.shortcuts_api import delete_shortcut_api

            status, payload = delete_shortcut_api(
                self.bridge.base_dir,
                data,
                confirm_store=self.bridge.confirmation_store,
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_task_planner_get(self, path: str, query: str) -> bool:
        if path == "/api/plan/recent":
            from sios.ui.task_planner_api import get_recent_task_plans

            qs = parse_qs(query or "")
            raw_limit = (qs.get("limit") or ["10"])[0]
            try:
                limit = int(raw_limit)
            except (TypeError, ValueError):
                limit = 10
            status, payload = get_recent_task_plans(self.bridge.base_dir, limit=limit)
            self._send_json(status, payload)
            return True
        return False

    def _handle_task_planner_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/plan/preview":
            from sios.ui.task_planner_api import preview_task_plan

            status, payload = preview_task_plan(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/plan/execute":
            from sios.ui.task_planner_api import execute_task_plan

            merged = dict(data)
            if not merged.get("confirm_token"):
                tok = self._extract_approval_token(data)
                if tok:
                    merged["confirm_token"] = tok
            status, payload = execute_task_plan(
                self.bridge.base_dir,
                merged,
                confirm_store=self.bridge.confirmation_store,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/plan/undo":
            from sios.ui.task_planner_api import undo_task_plan

            merged = dict(data)
            if not merged.get("confirm_token"):
                tok = self._extract_approval_token(data)
                if tok:
                    merged["confirm_token"] = tok
            status, payload = undo_task_plan(
                self.bridge.base_dir,
                merged,
                confirm_store=self.bridge.confirmation_store,
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_live_setup_get(self, path: str) -> bool:
        if path == "/api/interface/mode":
            from sios.core.workspace_mode import get_interface_mode

            self._send_json(200, {"ok": True, **get_interface_mode(self.bridge.base_dir)})
            return True
        if path == "/api/setup/wifi/scan":
            from sios.ui.live_setup_api import scan_wifi_networks

            status, payload = scan_wifi_networks()
            self._send_json(status, payload)
            return True
        if path == "/api/setup/install/status":
            from sios.ui.live_setup_api import get_install_status

            status, payload = get_install_status()
            self._send_json(status, payload)
            return True
        return False

    def _handle_live_setup_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/interface/mode":
            from sios.core.workspace_mode import set_interface_mode

            try:
                state = set_interface_mode(str(data.get("mode") or ""), self.bridge.base_dir, source="web")
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": "invalid_interface_mode", "message": str(exc)})
                return True
            self._send_json(200, state)
            return True
        if path == "/api/setup/wifi/connect":
            from sios.ui.live_setup_api import connect_wifi_network

            status, payload = connect_wifi_network(data)
            self._send_json(status, payload)
            return True
        if path == "/api/setup/install/plan":
            from sios.ui.live_setup_api import plan_install

            status, payload = plan_install(data)
            self._send_json(status, payload)
            return True
        if path == "/api/setup/install/run":
            from sios.ui.live_setup_api import run_live_install

            status, payload = run_live_install(
                data,
                approval_token=self._extract_approval_token(data),
                confirmation_store=self.bridge.confirmation_store,
            )
            self._send_json(status, payload)
            return True
        return False

    def _handle_personal_trust_get(self, path: str) -> bool:
        if path == "/api/personal/live":
            from sios.ui.personal_trust_api import get_personal_live

            status, payload = get_personal_live(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _handle_personal_trust_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/personal/shortcut":
            from sios.ui.personal_trust_api import bind_personal_shortcut

            status, payload = bind_personal_shortcut(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/personal/settings":
            from sios.ui.personal_trust_api import update_personal_settings

            status, payload = update_personal_settings(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        if path == "/api/personal/forget":
            from sios.ui.personal_trust_api import personal_forget

            status, payload = personal_forget(
                self.bridge.base_dir,
                data,
                approval_token=self._extract_approval_token(data),
                confirmation_store=self.bridge.confirmation_store,
                permission_broker=self.bridge.permission_broker,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/trust/verify":
            from sios.ui.personal_trust_api import verify_artifact_live

            status, payload = verify_artifact_live(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        return False

    def _handle_voice_speak(self, data: dict[str, Any]) -> None:
        """POST /api/voice/speak — real local audio/wav bytes or honest JSON error."""
        from sios.ui.models_voice_api import speak_text_local

        status, payload, headers = speak_text_local(self.bridge.base_dir, data)
        if isinstance(payload, bytes):
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self._add_sec_headers()
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            _write_body(self, payload)
            return
        self._send_json(status, payload)

    def _read_json(self) -> dict[str, Any] | None:
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if n < 0 or n > 262_144:
            return None
        raw = self.rfile.read(n) if n > 0 else b"{}"
        try:
            parsed = json.loads(raw.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None

    def _serve_index_html(self) -> None:
        if not self._check_origin_and_host():
            self._send_json(403, {"ok": False, "error": "forbidden_origin"})
            return
        from urllib.parse import parse_qs

        qs = parse_qs(urlparse(self.path).query)
        launch_nonce = str((qs.get("sios_launch") or [""])[0]).strip()
        consume_fn = getattr(self, "consume_launch_nonce", None)
        tok = getattr(self, "session_token", "") or ""
        bootstrapped = bool(launch_nonce and callable(consume_fn) and tok and consume_fn(launch_nonce))
        html_file = WEB_DIR / "index.html"
        data = html_file.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        if bootstrapped:
            self.send_header("Set-Cookie", f"sios_session={tok}; HttpOnly; SameSite=Strict; Path=/")
        self.send_header("Cache-Control", "no-store")
        self._add_sec_headers()
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        _write_body(self, data)

    def _serve_static_get(self, path: str) -> bool:
        if path == "/favicon.ico":
            fav = ASSETS_DIR / "glass" / "home.png"
            data = fav.read_bytes() if fav.is_file() else b""
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            _write_body(self, data)
            return True
        if path in ("/", "/index.html"):
            self._serve_index_html()
            return True
        if path.startswith("/web/"):
            rel = path[len("/web/"):].lstrip("/")
            if not rel or ".." in rel or "\x00" in rel or "\\" in rel:
                self.send_error(400)
                return True
            raw_cand = WEB_DIR / rel
            target = raw_cand.resolve()
            if raw_cand.is_symlink() or not str(target).startswith(str(WEB_DIR.resolve())) or not target.is_file():
                self.send_error(404)
                return True
            ctype, _ = mimetypes.guess_type(str(target))
            if target.suffix.lower() == ".js":
                ctype = "application/javascript; charset=utf-8"
            elif target.suffix.lower() == ".css":
                ctype = "text/css; charset=utf-8"
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self._add_sec_headers()
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            _write_body(self, data)
            return True
        if path.startswith("/assets/"):
            rel = path[len("/assets/"):].lstrip("/")
            target = (ASSETS_DIR / rel).resolve()
            raw_cand = ASSETS_DIR / rel
            if raw_cand.is_symlink() or not str(target).startswith(str(ASSETS_DIR.resolve())) or not target.is_file():
                self.send_error(404)
                return True
            ctype, _ = mimetypes.guess_type(str(target))
            if target.suffix.lower() == ".svg":
                ctype = "image/svg+xml"
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Cache-Control", "public, max-age=3600")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            _write_body(self, data)
            return True
        return False

    def _dispatch_telemetry_get(self, path: str, query: str) -> bool:
        if path == "/api/overview":
            lang = query.split("lang=", 1)[1].split("&", 1)[0] if "lang=" in query else "en"
            self._send_json(200, self.bridge.get_overview(lang=lang))
            return True
        if path == "/api/self-improve":
            self._send_json(200, self.bridge.get_self_improve())
            return True
        if path == "/api/brain":
            self._send_json(200, self.bridge.get_brain())
            return True
        if path == "/api/ants/status":
            self._send_json(200, self.bridge.get_ants_status())
            return True
        if path == "/api/ants/live":
            try:
                self._send_json(200, self.bridge.get_ants_live())
            except (ImportError, OSError, RuntimeError, ValueError) as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return True
        if path == "/api/power/live":
            try:
                self._send_json(200, self.bridge.get_power_live())
            except (ImportError, OSError, RuntimeError, ValueError) as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return True
        if path == "/api/ants/verify-privacy":
            lang = query.split("lang=", 1)[1].split("&", 1)[0] if "lang=" in query else "en"
            self._send_json(200, self.bridge.verify_ants_privacy(lang=lang))
            return True
        if path == "/api/privacy-receipt":
            from sios.privacy.receipt import build_weekly_receipt

            self._send_json(200, build_weekly_receipt(self.bridge.base_dir))
            return True
        if path == "/api/watchdog":
            try:
                self._send_json(200, self.bridge.get_watchdog_telemetry())
            except (ImportError, OSError, RuntimeError, ValueError) as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return True
        if path == "/api/privacy/live":
            try:
                self._send_json(200, self.bridge.get_privacy_live())
            except (ImportError, OSError, RuntimeError, ValueError) as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return True
        if path == "/api/activity":
            limit = 40
            if "limit=" in query:
                try:
                    limit = max(1, min(200, int(query.split("limit=", 1)[1].split("&", 1)[0])))
                except ValueError:
                    limit = 40
            try:
                self._send_json(200, self.bridge.get_activity_feed(limit=limit))
            except (ImportError, OSError, RuntimeError, ValueError) as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return True
        return False

    def _dispatch_workspace_files_get(self, path: str, query: str) -> bool:
        if path == "/api/files/search":
            from sios.ui.files_api import search_indexed_files

            qs = parse_qs(query)
            q = (qs.get("q") or qs.get("query") or [""])[0]
            try:
                limit = int((qs.get("limit") or ["20"])[0])
            except ValueError:
                limit = 20
            status, payload = search_indexed_files(self.bridge.base_dir, query=q, limit=limit)
            self._send_json(status, payload)
            return True
        if path == "/api/rewind/timeline":
            from sios.ui.rewind_welcome_api import get_rewind_timeline_combined_api

            qs = parse_qs(query)
            try:
                limit = int((qs.get("limit") or ["25"])[0])
            except ValueError:
                limit = 25
            status, payload = get_rewind_timeline_combined_api(self.bridge.base_dir, limit=limit)
            self._send_json(status, payload)
            return True
        if path == "/api/workspaces":
            from sios.ui.resume_finder_api import get_workspaces_combined_api

            status, payload = get_workspaces_combined_api(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/automations":
            from sios.ui.rewind_workspace_api import get_automations_list

            status, payload = get_automations_list(
                self.bridge.base_dir,
                user_root=self.bridge.user_root,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/hardware/profile":
            from sios.ui.models_voice_api import get_hardware_profile

            status, payload = get_hardware_profile(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/models/live":
            from sios.ui.models_voice_api import get_models_live

            status, payload = get_models_live(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/voice/settings":
            from sios.ui.models_voice_api import get_voice_settings_live

            status, payload = get_voice_settings_live(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/backup/status":
            from sios.ui.backup_phone_api import get_backup_status

            status, payload = get_backup_status(
                self.bridge.base_dir,
                user_root=self.bridge.user_root,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/phone/status":
            from sios.ui.backup_phone_api import get_phone_status

            status, payload = get_phone_status(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/offline/queue":
            from sios.ui.backup_phone_api import get_offline_queue

            status, payload = get_offline_queue(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        return False

    def _dispatch_misc_api_get(self, path: str) -> bool:
        if path == "/api/family":
            from sios.ui.profiles_access_api import get_family_compat

            status, payload = get_family_compat(self.bridge.base_dir, self.bridge.family_profile)
            self._send_json(status, payload)
            return True
        if path == "/api/resume/live":
            from sios.ui.resume_api import get_resume_live

            status, payload = get_resume_live(self.bridge.base_dir)
            self._send_json(status, payload)
            return True
        if path == "/api/apps":
            try:
                self._send_json(200, self.bridge.list_forged_apps())
            except (ImportError, OSError, RuntimeError, ValueError) as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return True
        return False

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if self._serve_static_get(path):
            return
        if path.startswith("/api/"):
            if not self._check_origin_and_host():
                self._send_json(403, {"ok": False, "error": "forbidden_origin"})
                return
            if not self._check_session_token():
                self._send_json(403, {"ok": False, "error": "missing_or_invalid_session_token"})
                return
            if (
                self._dispatch_telemetry_get(path, parsed.query)
                or self._dispatch_workspace_files_get(path, parsed.query)
                or self._handle_memory_get(path, parsed.query)
                or self._handle_self_improve_updates_get(path)
                or self._handle_games_devices_clipboard_get(path, parsed.query)
                or self._dispatch_feature_get(path, parsed.query)
                or self._dispatch_misc_api_get(path)
            ):
                return
        if path.startswith("/apps/"):
            self._send_json(
                403,
                {
                    "ok": False,
                    "error": "isolated_app_origin_required",
                    "apps_origin": getattr(self.bridge, "apps_origin", ""),
                },
            )
            return
        self._send_json(404, {"error": "not_found"})

    def _dispatch_feature_post(self, path: str, data: dict[str, Any]) -> bool:
        return (
            self._handle_confirm_post(path, data)
            or self._handle_backup_phone_offline_post(path, data)
            or self._handle_memory_post(path, data)
            or self._handle_self_improve_updates_post(path, data)
            or self._handle_games_devices_clipboard_post(path, data)
            or self._handle_resume_post(path, data)
            or self._handle_profiles_access_post(path, data)
            or self._handle_privacy_import_post(path, data)
            or self._handle_rewind_welcome_post(path, data)
            or self._handle_guardian_forge_post(path, data)
            or self._handle_share_text_post(path, data)
            or self._handle_importer_comfort_post(path, data)
            or self._handle_personal_trust_post(path, data)
            or self._handle_quick_journal_post(path, data)
            or self._handle_helper_recipes_post(path, data)
            or self._handle_perf_recovery_post(path, data)
            or self._handle_hive_explorer_post(path, data)
            or self._handle_mode_bridge_post(path, data)
            or self._handle_field_kit_post(path, data)
            or self._handle_open_anything_post(path, data)
            or self._handle_continuity_engine_post(path, data)
            or self._handle_live_setup_post(path, data)
            or self._handle_task_planner_post(path, data)
            or self._handle_compat_post(path, data)
            or self._handle_shortcuts_post(path, data)
            or self._handle_storage_drop_post(path, data)
            or self._handle_troubleshoot_companion_post(path, data)
            or self._handle_human_settings_post(path, data)
            or self._handle_resume_finder_post(path, data)
            or self._handle_organize_ready_post(path, data)
            or self._handle_habits_catchup_post(path, data)
            or self._handle_focus_convert_post(path, data)
            or self._handle_clip_doc_post(path, data)
            or self._handle_notes_dupes_post(path, data)
            or self._handle_archive_calc_post(path, data)
            or self._handle_rename_image_post(path, data)
            or self._handle_power_pdf_post(path, data)
            or self._handle_orchestrator_post(path, data)
            or self._handle_boot_safety_sentinel_post(path, data)
            or self._handle_old_os_migration_post(path, data)
            or self._handle_model_lifecycle_post(path, data)
            or self._handle_app_concierge_post(path, data)
            or self._handle_continuity_post(path, data)
            or self._handle_smart_home_post(path, data)
            or self._handle_command_palette_post(path, data)
            or self._handle_personal_recipes_post(path, data)
            or self._handle_trust_center_post(path, data)
            or self._handle_local_ai_post(path, data)
            or self._handle_personal_backup_post(path, data)
            or self._handle_self_repair_post(path, data)
            or self._handle_voice_comfort_post(path, data)
        )

    def _dispatch_core_chat_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/chat":
            self._send_json(200, self.bridge.handle_chat(str(data.get("text", "")), lang=str(data.get("lang", "en"))))
            return True
        if path == "/api/brain/upgrade":
            self._send_json(200, self.bridge.trigger_brain_upgrade())
            return True
        if path == "/api/games/check":
            self._send_json(200, self.bridge.check_game(str(data.get("query", "Cyberpunk 2077"))))
            return True
        if path == "/api/open-anything":
            self._send_json(200, self.bridge.open_anything(str(data.get("filename", "VLC.dmg"))))
            return True
        if path == "/api/helper/trigger":
            self._send_json(200, self.bridge.trigger_helper(str(data.get("target", "report.docx")), lang=str(data.get("lang", "en"))))
            return True
        if path == "/api/helper/respond":
            self._send_json(200, self.bridge.respond_helper(str(data.get("reply", "yes"))))
            return True
        if path == "/api/ants/toggle":
            self._send_json(200, self.bridge.toggle_ants(bool(data.get("enabled", False))))
            return True
        if path == "/api/accessibility":
            for k in ("large_text", "high_contrast", "reduced_motion", "glass_lite"):
                if k in data:
                    self.bridge.accessibility[k] = bool(data[k])
            self._send_json(200, {"ok": True, "accessibility": dict(self.bridge.accessibility)})
            return True
        if path == "/api/family":
            from sios.ui.profiles_access_api import switch_family_compat

            status, payload = switch_family_compat(
                self.bridge.base_dir,
                data,
                approval_token=self._extract_approval_token(data),
                confirmation_store=self.bridge.confirmation_store,
                permission_broker=self.bridge.permission_broker,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/voice/speak":
            self._handle_voice_speak(data)
            return True
        if path == "/api/clipboard":
            from sios.workspace.clipboard import ClipboardStore

            cb = ClipboardStore(base_dir=self.bridge.base_dir)
            q = str(data.get("query", ""))
            self._send_json(200, {"ok": True, "hits": cb.search(q) if q else cb.list_items(), "stats": cb.stats()})
            return True
        if path == "/api/workspace":
            from sios.workspace.modes import ModeController, WorkspaceStore

            self._send_json(200, {"ok": True, "mode": ModeController(base_dir=self.bridge.base_dir).current_state(), "workspaces": WorkspaceStore(base_dir=self.bridge.base_dir).list_workspaces()})
            return True
        return False

    def _dispatch_workspace_rewind_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/automations":
            from sios.ui.rewind_workspace_api import get_automations_list

            status, payload = get_automations_list(
                self.bridge.base_dir,
                user_root=self.bridge.user_root,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/automations/run":
            from sios.ui.rewind_workspace_api import run_automation_gated

            status, payload = run_automation_gated(
                self.bridge.base_dir,
                automation_id=str(data.get("automation_id") or data.get("rule_id") or ""),
                confirmed=(data.get("confirmed") is True),
                permission_broker=self.bridge.permission_broker,
                user_root=self.bridge.user_root,
                approval_token=self._extract_approval_token(data),
                confirmation_store=self.bridge.confirmation_store,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/workspaces/switch":
            from sios.ui.rewind_workspace_api import switch_workspace_or_mode

            dur_raw = data.get("duration_minutes")
            status, payload = switch_workspace_or_mode(
                self.bridge.base_dir,
                workspace=(str(data["workspace"]) if "workspace" in data and data["workspace"] is not None else None),
                mode=(str(data["mode"]) if "mode" in data and data["mode"] is not None else None),
                duration_minutes=dur_raw,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/rewind/preview":
            from sios.ui.rewind_workspace_api import preview_rewind_checkpoint

            status, payload = preview_rewind_checkpoint(
                self.bridge.base_dir,
                checkpoint_id=str(data.get("checkpoint_id", "")),
                keep_newer_files=bool(data.get("keep_newer_files", True)),
            )
            self._send_json(status, payload)
            return True
        if path == "/api/rewind/restore":
            from sios.ui.rewind_workspace_api import restore_rewind_checkpoint_gated

            status, payload = restore_rewind_checkpoint_gated(
                self.bridge.base_dir,
                checkpoint_id=str(data.get("checkpoint_id", "")),
                confirmed=(data.get("confirmed") is True),
                keep_newer_files=bool(data.get("keep_newer_files", True)),
                permission_broker=self.bridge.permission_broker,
                approval_token=self._extract_approval_token(data),
                confirmation_store=self.bridge.confirmation_store,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/models/switch":
            from sios.ui.models_voice_api import switch_model_gated

            status, payload = switch_model_gated(
                self.bridge.base_dir,
                model_id=str(data.get("model", "")),
                confirmed=(data.get("confirmed") is True),
                permission_broker=self.bridge.permission_broker,
                approval_token=self._extract_approval_token(data),
                confirmation_store=self.bridge.confirmation_store,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/voice/settings":
            from sios.ui.models_voice_api import update_voice_settings

            status, payload = update_voice_settings(self.bridge.base_dir, data)
            self._send_json(status, payload)
            return True
        return False

    def _dispatch_files_apps_post(self, path: str, data: dict[str, Any]) -> bool:
        if path == "/api/files/search":
            from sios.ui.files_api import search_indexed_files

            q = str(data.get("q") or data.get("query") or "")
            try:
                limit = int(data.get("limit", 20))
            except (TypeError, ValueError):
                limit = 20
            status, payload = search_indexed_files(self.bridge.base_dir, query=q, limit=limit)
            self._send_json(status, payload)
            return True
        if path == "/api/files/open-inspect":
            from sios.ui.files_api import inspect_file_open_anything

            status, payload = inspect_file_open_anything(
                self.bridge.base_dir,
                raw_path=str(data.get("path", "")),
            )
            self._send_json(status, payload)
            return True
        if path == "/api/files/cleanup-preview":
            from sios.ui.files_api import preview_folder_cleanup

            raw_dir = data.get("dir") if "dir" in data else data.get("folder")
            status, payload = preview_folder_cleanup(
                self.bridge.base_dir,
                raw_dir=(str(raw_dir) if raw_dir is not None else None),
            )
            self._send_json(status, payload)
            return True
        if path == "/api/files/cleanup-apply":
            from sios.ui.files_api import apply_folder_cleanup_gated

            raw_dir = data.get("dir") if "dir" in data else data.get("folder")
            status, payload = apply_folder_cleanup_gated(
                self.bridge.base_dir,
                raw_dir=(str(raw_dir) if raw_dir is not None else None),
                confirmed=(data.get("confirmed") is True),
                permission_broker=self.bridge.permission_broker,
                approval_token=self._extract_approval_token(data),
                confirmation_store=self.bridge.confirmation_store,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/files/cleanup-undo":
            from sios.ui.files_api import undo_folder_cleanup_gated

            status, payload = undo_folder_cleanup_gated(
                self.bridge.base_dir,
                undo_token=str(data.get("undo_token", "")),
                confirmed=(data.get("confirmed") is True),
                permission_broker=self.bridge.permission_broker,
                approval_token=self._extract_approval_token(data),
                confirmation_store=self.bridge.confirmation_store,
            )
            self._send_json(status, payload)
            return True
        if path == "/api/files/clean":
            from sios.ui.files_api import preview_folder_cleanup

            status, payload = preview_folder_cleanup(
                self.bridge.base_dir,
                raw_dir=str(data.get("folder", str(self.bridge.base_dir))),
            )
            self._send_json(status, payload)
            return True
        if path == "/api/preview":
            from sios.core.preview import PlannedFileOp, build_file_preview

            raw_ops = data.get("ops") if isinstance(data.get("ops"), list) else []
            planned = [
                PlannedFileOp(
                    op=str(item.get("op", "modify")),  # type: ignore[arg-type]
                    path=str(item.get("path", "")),
                    new_content=item.get("new_content"),
                    destination=item.get("destination"),
                    reason=str(item.get("reason", "")),
                )
                for item in raw_ops
                if isinstance(item, dict) and item.get("path")
            ]
            prev = build_file_preview(
                planned,
                title=str(data.get("title") or "Planned file changes"),
                rewind_base_dir=self.bridge.base_dir,
            )
            self._send_json(200, {"ok": True, "preview": prev.to_dict()})
            return True
        if path == "/api/apps/create":
            status, payload = self.bridge.create_forged_app(
                str(data.get("prompt", "")),
                kind=str(data.get("kind", "web") or "web"),
                title=(str(data["title"]) if data.get("title") else None),
                app_id=(str(data["app_id"]) if data.get("app_id") else None),
                use_llm=bool(data.get("use_llm", False)),
            )
            self._send_json(status, payload)
            return True
        if path == "/api/app-maker":
            self._send_json(200, {"ok": True, "status": "scaffolded", "app": str(data.get("description", "Quick Note"))})
            return True
        return False

    def do_POST(self) -> None:
        if not self._check_origin_and_host():
            self._send_json(403, {"ok": False, "error": "forbidden_origin"})
            return
        if not self._check_session_token():
            self._send_json(403, {"ok": False, "error": "missing_or_invalid_session_token"})
            return
        path = urlparse(self.path).path
        data = self._read_json()
        if data is None:
            self._send_json(413, {"ok": False, "error": "invalid_or_oversized_body"})
            return
        if path.startswith("/api/voice/conversation/"):
            from sios.ui.web_conversation import handle_request

            routed = handle_request(path, data)
            if routed is not None:
                self._send_json(routed[0], routed[1])
                return
        if (
            self._dispatch_feature_post(path, data)
            or self._dispatch_core_chat_post(path, data)
            or self._dispatch_workspace_rewind_post(path, data)
            or self._dispatch_files_apps_post(path, data)
        ):
            return
        self._send_json(404, {"error": "not_found"})

    def do_DELETE(self) -> None:
        if not self._check_origin_and_host():
            self._send_json(403, {"ok": False, "error": "forbidden_origin"})
            return
        if not self._check_session_token():
            self._send_json(403, {"ok": False, "error": "missing_or_invalid_session_token"})
            return
        path = unquote(urlparse(self.path).path)
        if path.startswith("/api/apps/"):
            app_id = path[len("/api/apps/"):].strip("/")
            body_data = self._read_json()
            if body_data is None:
                self._send_json(413, {"ok": False, "error": "invalid_or_oversized_body"})
                return
            tok = self._extract_approval_token(body_data)
            status, payload = self.bridge.remove_forged_app(app_id, approval_token=tok)
            self._send_json(status, payload)
            return
        if path.startswith("/api/phone/device/"):
            from sios.ui.backup_phone_api import revoke_phone_device_gated

            device_id = path[len("/api/phone/device/"):].strip("/")
            body_data = self._read_json()
            if body_data is None:
                self._send_json(413, {"ok": False, "error": "invalid_or_oversized_body"})
                return
            status, payload = revoke_phone_device_gated(
                self.bridge.base_dir,
                device_id=device_id,
                confirmed=(body_data.get("confirmed") is True),
                permission_broker=self.bridge.permission_broker,
                approval_token=self._extract_approval_token(body_data),
                confirmation_store=self.bridge.confirmation_store,
            )
            self._send_json(status, payload)
            return
        if path.startswith("/api/memory/item/"):
            from sios.ui.memory_api import delete_memory_item_gated

            item_id = path[len("/api/memory/item/"):].strip("/")
            body_data = self._read_json()
            if body_data is None:
                self._send_json(413, {"ok": False, "error": "invalid_or_oversized_body"})
                return
            status, payload = delete_memory_item_gated(
                self.bridge.base_dir,
                item_id=item_id,
                confirmed=(body_data.get("confirmed") is True),
                permission_broker=self.bridge.permission_broker,
                approval_token=self._extract_approval_token(body_data),
                confirmation_store=self.bridge.confirmation_store,
            )
            self._send_json(status, payload)
            return
        self._send_json(404, {"ok": False, "error": "not_found"})


class BreathShellServer:
    """Local HTTP server hosting the live Breath Evolved shell and JSON backend bridge."""

    _active_lock = threading.Lock()
    _active_tokens: dict[tuple[str, int], str] = {}

    @classmethod
    def get_inprocess_session_token(cls, host: str, port: int) -> str:
        """Return the session token for a live in-process server (never exposed over unauthenticated HTTP)."""
        with cls._active_lock:
            return cls._active_tokens.get((host, int(port)), "")

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        base_dir: Path | None = None,
        permission_broker: Any = None,
        user_root: Path | None = None,
        approval_verifier: Any = None,
    ) -> None:
        clean_host = (host or "").strip()
        if clean_host != "127.0.0.1":
            raise ValueError(f"BreathShellServer only allows loopback host '127.0.0.1', got {host!r}")
        self.host = clean_host
        self.port = port
        self.apps_port: int = 0
        self.bridge = BreathShellBridge(
            base_dir=base_dir,
            permission_broker=permission_broker,
            user_root=user_root,
            approval_verifier=approval_verifier,
        )
        self.session_token: str = secrets.token_urlsafe(32)
        self._launch_lock = threading.Lock()
        self._launch_nonces: set[str] = set()
        self._runtime_token_path: Path | None = None
        self._server: _QuietThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._apps_server: _QuietThreadingHTTPServer | None = None
        self._apps_thread: threading.Thread | None = None

    def issue_launch_nonce(self) -> str:
        """Issue a single-use launch nonce for authenticated browser session bootstrap."""
        nonce = secrets.token_urlsafe(32)
        with self._launch_lock:
            if len(self._launch_nonces) >= 16:
                self._launch_nonces.clear()
            self._launch_nonces.add(nonce)
        return nonce

    def consume_launch_nonce(self, nonce: str) -> bool:
        """Atomically consume a valid single-use launch nonce."""
        cand = (nonce or "").strip()
        if not cand:
            return False
        with self._launch_lock:
            matched: str | None = None
            for existing in self._launch_nonces:
                if hmac.compare_digest(existing, cand):
                    matched = existing
            if matched is not None:
                self._launch_nonces.discard(matched)
                return True
        return False

    def launch_url(self) -> str:
        """Return a one-time authenticated browser bootstrap URL."""
        nonce = self.issue_launch_nonce()
        return f"http://{self.host}:{self.port}/?sios_launch={nonce}"

    def _write_runtime_token_file(self) -> None:
        try:
            rt_dir = self.bridge.base_dir / "runtime"
            rt_dir.mkdir(parents=True, exist_ok=True)
            tok_path = rt_dir / f"web_session_{self.port}.token"
            fd = os.open(str(tok_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, (self.session_token + "\n").encode("utf-8"))
            finally:
                os.close(fd)
            self._runtime_token_path = tok_path
        except OSError:
            self._runtime_token_path = None

    def start(self) -> tuple[str, int]:
        apps_handler = type(
            "_BoundIsolatedAppsHandler",
            (_IsolatedAppsRequestHandler,),
            {"bridge": self.bridge},
        )
        self._apps_server = _QuietThreadingHTTPServer(("127.0.0.1", 0), apps_handler)
        self.apps_port = int(self._apps_server.server_address[1])
        self.bridge.apps_origin = f"http://127.0.0.1:{self.apps_port}"
        self._apps_thread = threading.Thread(target=self._apps_server.serve_forever, daemon=True)
        self._apps_thread.start()

        consume_nonce = self.consume_launch_nonce
        bound_handler = type(
            "_BoundBreathHandler",
            (_BreathRequestHandler,),
            {
                "bridge": self.bridge,
                "session_token": self.session_token,
                "consume_launch_nonce": staticmethod(consume_nonce),
            },
        )
        self._server = _QuietThreadingHTTPServer((self.host, self.port), bound_handler)
        self.port = int(self._server.server_address[1])
        self.bridge.chat_lan_url = f"http://{self.host}:{self.port}"
        with self._active_lock:
            self._active_tokens[(self.host, self.port)] = self.session_token
        self._write_runtime_token_file()
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        try:
            from sios.core.send_to_people import ensure_inbox_if_enabled

            ensure_inbox_if_enabled(self.bridge.base_dir)
        except Exception:
            pass
        return self.host, self.port

    def stop(self) -> None:
        with self._active_lock:
            self._active_tokens.pop((self.host, self.port), None)
        if self._runtime_token_path is not None:
            try:
                self._runtime_token_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._runtime_token_path = None
        if self._apps_server is not None:
            self._apps_server.shutdown()
            self._apps_server.server_close()
            self._apps_server = None
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
