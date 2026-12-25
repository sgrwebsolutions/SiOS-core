"""Week-One Learning ("Like a Pet") adaptation engine (ADR 0052).

Strictly local-only, explainable ("because you usually..."), reversible, with confidence
thresholds, habit decay, hardware-aware pre-warming, and zero destructive autonomy.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sios.personal.model import (
    PersonalProfile,
    PersonalSettings,
    RoutinePattern,
    is_destructive_text,
    load_personal_profile,
    load_personal_settings,
    personal_root,
    save_personal_profile,
    save_personal_settings,
    time_bucket,
)


@dataclass
class PersonalSuggestion:
    key: str
    kind: str  # "routine" | "shortcut_offer" | "app_maker_offer" | "gentle_intro"
    title: str
    action_prompt: str
    why: str
    confidence: float
    can_autopilot: bool = False
    heavy: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PrewarmPlan:
    lean_mode: bool
    items: list[str] = field(default_factory=list)
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class PersonalLearningEngine:
    """Adapts SiOS to its owner over week one while staying transparent and reversible."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self.root = personal_root(base_dir)

    def settings(self) -> PersonalSettings:
        return load_personal_settings(self.root)

    def save_settings(self, st: PersonalSettings) -> None:
        save_personal_settings(st, self.root)

    def profile(self) -> PersonalProfile:
        return load_personal_profile(self.root)

    def save_profile(self, prof: PersonalProfile) -> None:
        save_personal_profile(prof, self.root)

    def observe_event(
        self,
        *,
        routine_key: str,
        label: str,
        hour: int = 9,
        day: int = 1,
        apps: list[str] | None = None,
        files: list[str] | None = None,
        goal_prompt: str = "",
        lang: str = "",
        default_kind: str = "",
        default_value: str = "",
        manual_task_key: str = "",
        heavy: bool = False,
    ) -> bool:
        """Record one local observation; returns False if paused, disabled, or blocked."""
        st = self.settings()
        if not st.enabled or st.paused:
            return False
        if routine_key in st.do_not_learn_keys:
            return False
        if is_destructive_text(goal_prompt) or is_destructive_text(label):
            return False  # Never learn destructive patterns

        prof = self.profile()
        if not prof.routines and not prof.journal:
            prof.first_seen_day = day
        else:
            prof.first_seen_day = min(prof.first_seen_day, day)

        if lang in ("en", "fr", "ru"):
            prof.language_counts[lang] = prof.language_counts.get(lang, 0) + 1
        if default_kind and default_value:
            prof.defaults[default_kind] = default_value
        if manual_task_key and manual_task_key not in st.do_not_learn_keys:
            prof.repetitive_manual_tasks[manual_task_key] = prof.repetitive_manual_tasks.get(manual_task_key, 0) + 1

        tb = time_bucket(hour)
        pat = prof.routines.get(routine_key)
        if pat is None:
            pat = RoutinePattern(key=routine_key, label=label, time_bucket=tb, heavy=heavy)
        pat.count += 1
        pat.time_bucket = tb
        pat.last_seen_day = max(pat.last_seen_day, day)
        pat.heavy = pat.heavy or heavy
        for a in (apps or []):
            if a and a not in pat.apps: pat.apps.append(a)
        for f in (files or []):
            if f and f not in pat.files: pat.files.append(f)
        if goal_prompt and goal_prompt not in pat.goal_prompts:
            pat.goal_prompts.append(goal_prompt)
        # Smooth confidence curve: 1->0.25, 2->0.48, 3->0.68, 5->0.86, 7->0.94
        pat.confidence = round(min(0.98, 1.0 - math.exp(-0.35 * pat.count)), 3)
        prof.routines[routine_key] = pat
        prof.journal.append({"day": day, "action": "observe", "key": routine_key, "count": pat.count, "confidence": pat.confidence})
        self.save_profile(prof)
        return True

    def apply_decay(self, current_day: int, *, half_life_days: float = 7.0) -> int:
        """Fade confidence of routines not seen recently; returns number of decayed patterns."""
        prof = self.profile()
        changed = 0
        for pat in prof.routines.values():
            age = max(0, current_day - pat.last_seen_day)
            if age > 0:
                factor = 0.5 ** (age / max(1.0, half_life_days))
                new_c = round(pat.confidence * factor, 3)
                if new_c != pat.confidence:
                    pat.confidence = new_c
                    changed += 1
        if changed:
            prof.journal.append({"day": current_day, "action": "decay", "decayed": changed})
            self.save_profile(prof)
        return changed

    def record_feedback(self, key: str, *, accepted: bool, day: int = 1) -> None:
        """Unified accept/refuse learning (also feeds Helper refusal suppression)."""
        prof = self.profile()
        pat = prof.routines.get(key)
        if accepted:
            if pat is not None:
                pat.accepted += 1
                pat.confidence = round(min(0.99, pat.confidence + 0.08), 3)
        else:
            prof.refused_keys[key] = prof.refused_keys.get(key, 0) + 1
            if pat is not None:
                pat.refused += 1
                pat.confidence = round(max(0.05, pat.confidence * 0.4), 3)
        prof.journal.append({"day": day, "action": "feedback", "key": key, "accepted": accepted})
        self.save_profile(prof)

    def bind_shortcut(self, phrase: str, routine_key: str) -> bool:
        """Bind a personal shortcut phrase (e.g. 'the usual', 'my thesis stuff') to a routine."""
        prof = self.profile()
        pat = prof.routines.get(routine_key)
        if pat is None:
            return False
        low = phrase.strip().lower()
        pat.shortcut_word = low
        prof.shortcuts[low] = {"routine_key": routine_key, "label": pat.label, "apps": list(pat.apps), "files": list(pat.files), "goal": pat.goal_prompts[0] if pat.goal_prompts else pat.label}
        prof.journal.append({"action": "bind_shortcut", "phrase": low, "key": routine_key})
        self.save_profile(prof)
        return True

    def approve_autopilot(self, routine_key: str) -> tuple[bool, str]:
        """Allow autopilot ONLY for explicitly approved non-destructive routines."""
        prof = self.profile()
        pat = prof.routines.get(routine_key)
        if pat is None:
            return False, f"Unknown routine '{routine_key}'."
        if is_destructive_text(pat.label) or any(is_destructive_text(g) for g in pat.goal_prompts):
            return False, "Destructive actions can never be placed on autopilot."
        st = self.settings()
        if routine_key not in st.autopilot_approved:
            st.autopilot_approved.append(routine_key)
            self.save_settings(st)
        return True, f"Autopilot approved for '{pat.label}'."

    def dont_learn(self, key: str) -> None:
        st = self.settings()
        if key not in st.do_not_learn_keys:
            st.do_not_learn_keys.append(key)
            self.save_settings(st)
        self.forget(key)

    def forget(self, key: str) -> bool:
        prof = self.profile()
        removed = False
        if key in prof.routines:
            del prof.routines[key]; removed = True
        if key in prof.repetitive_manual_tasks:
            del prof.repetitive_manual_tasks[key]; removed = True
        for ph in [k for k, v in prof.shortcuts.items() if k == key.lower() or v.get("routine_key") == key]:
            del prof.shortcuts[ph]; removed = True
        if removed:
            prof.journal.append({"action": "forget", "key": key})
            self.save_profile(prof)
        return removed

    def reset(self) -> None:
        """Full reset of learned personal model (keeps settings.enabled)."""
        self.save_profile(PersonalProfile())
        st = self.settings()
        st.autopilot_approved = []
        self.save_settings(st)

    def get_suggestions(
        self,
        *,
        current_day: int = 7,
        hour: int = 9,
        local_ram_gb: float = 8.0,
    ) -> list[PersonalSuggestion]:
        """Day-by-day pet-like suggestions for the glass bar ('What do you want to do today?')."""
        st = self.settings()
        if not st.enabled or st.paused:
            return []
        prof = self.profile()
        elapsed_day = max(1, current_day - prof.first_seen_day + 1)
        tb = time_bucket(hour)
        weak_pc = local_ram_gb < 6.0

        # Day 1: gently observe, ask little
        if elapsed_day <= 1:
            return [PersonalSuggestion(
                key="day1_intro", kind="gentle_intro",
                title="Tell me what you'd like to do — I'll quietly learn your usual flow this week",
                action_prompt="", why="Day 1: observing locally (never leaves your PC).",
                confidence=1.0, can_autopilot=False,
            )]

        ranked = []
        for pat in prof.routines.values():
            if pat.key in st.do_not_learn_keys or prof.refused_keys.get(pat.key, 0) >= 2:
                continue
            if pat.confidence < 0.45:
                continue
            score = pat.confidence + (0.25 if pat.time_bucket == tb else 0.0)
            if weak_pc and pat.heavy:
                score -= 0.15  # Stay gentle on weak PCs
            ranked.append((score, pat))
        ranked.sort(key=lambda kv: -kv[0])

        out: list[PersonalSuggestion] = []
        # Day 3-5: offer 1-word shortcut for repeated multi-app routine + App Maker offer for repetitive tasks
        if 2 <= elapsed_day <= 5:
            for _sc, pat in ranked[:2]:
                if pat.count >= 2 and not pat.shortcut_word and (len(pat.apps) >= 2 or len(pat.files) >= 1):
                    bundle = " + ".join((pat.apps + [Path(f).name for f in pat.files])[:3])
                    out.append(PersonalSuggestion(
                        key=pat.key, kind="shortcut_offer",
                        title=f"You open {bundle} every {pat.time_bucket}: want one word for that?",
                        action_prompt=pat.goal_prompts[0] if pat.goal_prompts else f"open {pat.label}",
                        why=f"Because you opened {bundle} {pat.count} times in the {pat.time_bucket}.",
                        confidence=pat.confidence, can_autopilot=False, heavy=pat.heavy,
                    ))
        else:
            # Day 7+: 2-3 personalised one-tap glass bar suggestions
            for _sc, pat in ranked[:3]:
                bundle = " + ".join((pat.apps + [Path(f).name for f in pat.files])[:3]) or pat.label
                out.append(PersonalSuggestion(
                    key=pat.key, kind="routine",
                    title=f"{pat.label}",
                    action_prompt=pat.goal_prompts[0] if pat.goal_prompts else f"open {pat.label}",
                    why=f"Because you usually open {bundle} on {pat.time_bucket}s ({pat.count}x).",
                    confidence=pat.confidence,
                    can_autopilot=(pat.key in st.autopilot_approved),
                    heavy=pat.heavy,
                ))

        # App Maker tie-in: suggest a mini-app when user repeats a manual task >= 3 times
        for task_k, cnt in sorted(prof.repetitive_manual_tasks.items(), key=lambda kv: -kv[1]):
            if cnt >= 3 and task_k not in st.do_not_learn_keys and prof.refused_keys.get(task_k, 0) < 2 and len(out) < 3:
                out.append(PersonalSuggestion(
                    key=task_k, kind="app_maker_offer",
                    title=f"Make a 1-tap mini-app for '{task_k}'?",
                    action_prompt=f"make me an app for {task_k}",
                    why=f"Because you did '{task_k}' manually {cnt} times this week.",
                    confidence=min(0.95, 0.5 + 0.1 * cnt),
                ))
        return out[:3]

    def plan_prewarm(self, *, current_day: int = 7, hour: int = 9, local_ram_gb: float = 8.0) -> PrewarmPlan:
        """Hardware autopilot tie-in: pre-warm likely apps/models on strong PCs; stay lean on weak PCs."""
        if local_ram_gb < 6.0:
            return PrewarmPlan(lean_mode=True, items=[], reason="Weak PC (<6 GB RAM): staying lean, no background pre-warming.")
        tb = time_bucket(hour)
        prof = self.profile()
        items: list[str] = []
        for pat in sorted(prof.routines.values(), key=lambda p: -p.confidence):
            if pat.time_bucket == tb and pat.confidence >= 0.65:
                for a in pat.apps[:2]:
                    if a not in items: items.append(a)
        return PrewarmPlan(
            lean_mode=False, items=items[:3],
            reason=f"Strong PC ({local_ram_gb:.0f} GB RAM): invisibly pre-warming {len(items[:3])} usual {tb} item(s)." if items else "No high-confidence routine to pre-warm yet.",
        )

    def resolve_personal_phrase(self, text: str, *, hour: int = 9) -> dict[str, Any] | None:
        """Resolve personal shortcuts like 'the usual', 'my thesis stuff', 'comme d'habitude', 'как обычно'."""
        low = (text or "").strip().lower()
        prof = self.profile()
        for ph, info in prof.shortcuts.items():
            if ph and ph in low:
                return {"matched_phrase": ph, **info}
        # Generic "the usual" -> highest-confidence routine for current time of day
        if any(k in low for k in ("the usual", "my usual", "comme d'habitude", "как обычно")):
            tb = time_bucket(hour)
            cands = sorted(prof.routines.values(), key=lambda p: (p.time_bucket == tb, p.confidence), reverse=True)
            if cands and cands[0].confidence >= 0.45:
                p = cands[0]
                return {"matched_phrase": "the usual", "routine_key": p.key, "label": p.label, "apps": p.apps, "files": p.files, "goal": p.goal_prompts[0] if p.goal_prompts else p.label}
        # Match by routine label token (e.g. "my thesis stuff")
        for pat in sorted(prof.routines.values(), key=lambda p: -p.confidence):
            if pat.key in low or any(w in low for w in pat.label.lower().split() if len(w) >= 4):
                return {"matched_phrase": pat.label, "routine_key": pat.key, "label": pat.label, "apps": pat.apps, "files": pat.files, "goal": pat.goal_prompts[0] if pat.goal_prompts else pat.label}
        return None

    def export_self_improve_candidates(self) -> list[dict[str, Any]]:
        """Expose high-confidence personal preferences as measured self-improvement candidates."""
        prof = self.profile()
        out: list[dict[str, Any]] = []
        for pat in prof.routines.values():
            if pat.confidence >= 0.7 and pat.accepted >= 1:
                out.append({"kind": "personal_shortcut", "key": pat.key, "label": pat.label, "confidence": pat.confidence, "accepted": pat.accepted})
        return out

    def what_do_you_know(self) -> dict[str, Any]:
        """Plain-language 'What do you know about me?' summary."""
        prof = self.profile()
        st = self.settings()
        return {
            "local_only": True,
            "paused": st.paused,
            "preferred_language": prof.preferred_language(),
            "preferred_style": prof.preferred_style,
            "defaults": prof.defaults,
            "shortcuts": prof.shortcuts,
            "routines": [r.to_dict() for r in sorted(prof.routines.values(), key=lambda x: -x.confidence)],
            "do_not_learn": st.do_not_learn_keys,
            "autopilot_approved": st.autopilot_approved,
            "journal_entries": len(prof.journal),
        }
