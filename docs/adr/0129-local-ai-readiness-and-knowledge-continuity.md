# ADR 0129: Local AI Model Readiness, Hardware-Fit Advisor & Knowledge Continuity

- **Status:** Accepted
- **Date:** 2026-12-27

## Context
SiOS runs on everything from modest 4 GB laptops to 64 GB+ GPU workstations. Everyday users should never have to guess which local LLM or offline voice engine fits their PC, nor worry that upgrading or swapping a local model will erase their personal notes, saved work moments, recipes, or preferences.

## Decision
Add `src/sios/core/local_ai_advisor.py` with:
1. **Zero-sudo, zero-network Hardware-Fit Advisor**: probes CPU cores, RAM, free disk, and read-only GPU presence (`/sys/class/drm` / binary lookup without invoking blocking commands or starting `ollama`), classifying machines into four warm, zero-shaming tiers (`Light PC`, `Everyday PC`, `Power PC`, `Workstation`) with matching LLM + offline voice recommendations.
2. **Local Model & Voice Inventory**: scans `SIOS_MODELS_DIR`, `/workspace/sios-models`, and `~/.ollama/models` (or injectable `models_dirs`) for local model weights/manifests, and checks `ollama`, `piper`, and `importlib.util.find_spec("faster_whisper")` with zero import overhead.
3. **Knowledge Continuity Proof**: counts real portable personal knowledge items across `SIOS_HOME` (`session_continuity.json`, `personal_recipes.json`, `quick_notes.json`, `smart_home_hub.json`, `app_concierge.json`, `command_palette.json`) and affirms in plain English that upgrading or swapping models keeps 100% of personal OS knowledge intact.
4. **Reversible AI Profile Switching**: preview-first, single-use 15-minute `confirm_token` gated switching across `auto`, `light-fast`, `balanced`, `deep-quality`, and `paused`, persisted atomically with `0o600` permissions in `SIOS_HOME/local_ai_advisor.json` and integrated as the 17th Rewind Hub subsystem.
5. **Full SiOS Surface Integration**: authenticated `/api/ai/*` endpoints (`local_ai_api.py` + `web_shell.py`), lazy DOM-safe `#cc-local-ai-card` in the existing Models & Voice Control Center tab (12 tabs unchanged, 0 eager fetches on initial load), lazy CLI subcommands `sios ai-ready` and `sios ai-profile`, `chat_router.py`, 26th capability in `human_orchestrator.py`, and `command_palette.py` indexing.

## Consequences
- Users on any PC get clear, encouraging guidance on local AI & voice fit without terminal commands.
- Model upgrades remain decoupled from personal knowledge, and every profile change is reversible via CLI, UI, or Rewind Hub.
