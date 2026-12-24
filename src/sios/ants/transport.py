"""Real Hive transport: pull from git & HTTP(S) mirrors, split-view detection, submit.

All user machines remain strictly pull-only: nothing on a user's computer
ever listens for inbound connections. Mirrors are static append-only logs
served over git or HTTP(S). Full bees submit signed packets via:
  - HTTP(S) POST /submit to a validated relay, or
  - git push to an inbox/<author_id> branch (or main when configured).

Multi-mirror verification compares entry chains and signed heads across all
configured mirrors and refuses to proceed on any split view or truncation.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from sios.ants import settings
from sios.ants.log import GENESIS, HiveLog
from sios.ants.packet import packet_id


def _mirror_cache_dir(url: str) -> Path:
    key = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    d = settings.hive_dir() / "mirrors" / key
    d.mkdir(parents=True, exist_ok=True)
    return d


def is_http_mirror(url: str) -> bool:
    return url.startswith("http://") or url.startswith("https://")


def is_git_mirror(url: str) -> bool:
    if url.startswith("git+") or url.startswith("file://") or url.endswith(".git"):
        return True
    if is_http_mirror(url):
        return False
    p = Path(url)
    if (p / "HEAD").is_file() and (p / "objects").is_dir():
        return True
    if (p / ".git").exists():
        return True
    return False


def _git_url(url: str) -> str:
    return url[4:] if url.startswith("git+") else url


def _run_git(args: list[str], cwd: Path | None = None, timeout: int = 30) -> tuple[int, str]:
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip()


def fetch_git_mirror(url: str) -> tuple[HiveLog | None, str]:
    """Pull a git mirror into the local mirror cache (read-only)."""
    remote = _git_url(url)
    cache = _mirror_cache_dir("git:" + remote) / "repo"
    if not (cache / ".git").exists():
        if cache.exists():
            shutil.rmtree(cache, ignore_errors=True)
        code, out = _run_git(["clone", "--quiet", remote, str(cache)])
        if code != 0:
            return None, f"git clone failed for {url}: {out}"
    else:
        code, out = _run_git(["fetch", "--quiet", "origin"], cwd=cache)
        if code != 0:
            return None, f"git fetch failed for {url}: {out}"
        # Fast-forward / reset local cache copy to origin/HEAD or origin/main/master.
        for ref in ("origin/HEAD", "origin/main", "origin/master"):
            c2, _ = _run_git(["reset", "--hard", "--quiet", ref], cwd=cache)
            if c2 == 0:
                break
    return HiveLog(cache), ""


def fetch_http_mirror(url: str, timeout: float = 10.0) -> tuple[HiveLog | None, str]:
    """Pull an HTTP/HTTPS mirror into the local mirror cache (read-only)."""
    base = url.rstrip("/")
    cache = _mirror_cache_dir("http:" + base) / "log"
    log = HiveLog(cache)
    log.ensure()
    try:
        with urllib.request.urlopen(base + "/head.json", timeout=timeout) as resp:
            head_info = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        return None, f"could not reach mirror {url}: {exc}"

    entries = head_info.get("entries") or []
    heads = head_info.get("heads") or []

    # Keep only entries advertised by this mirror so truncation/split-view is visible.
    want_entries = set(entries)
    for existing in list(log.entries_dir.glob("*.json")):
        if existing.name not in want_entries:
            existing.unlink()

    for name in entries:
        dest = log.entries_dir / name
        if dest.is_file():
            continue
        try:
            with urllib.request.urlopen(f"{base}/entries/{name}", timeout=timeout) as resp:
                raw = resp.read()
            entry = json.loads(raw.decode("utf-8"))
            dest.write_bytes(raw)
            pkt = entry.get("packet")
            if isinstance(pkt, dict):
                pid = str(entry.get("packet_id") or packet_id(pkt))
                pkt_path = log.packets_dir / f"{pid}.json"
                if not pkt_path.exists():
                    pkt_path.write_text(json.dumps(pkt, sort_keys=True, indent=1) + "\n", encoding="utf-8")
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            return None, f"failed fetching entry {name} from {url}: {exc}"

    for name in heads:
        dest = log.heads_dir / name
        if dest.is_file():
            continue
        try:
            with urllib.request.urlopen(f"{base}/heads/{name}", timeout=timeout) as resp:
                dest.write_bytes(resp.read())
        except (urllib.error.URLError, TimeoutError, OSError):
            continue

    return log, ""


def fetch_mirror(url: str) -> tuple[HiveLog | None, str]:
    if is_http_mirror(url):
        return fetch_http_mirror(url)
    if is_git_mirror(url):
        return fetch_git_mirror(url)
    p = Path(url).expanduser().resolve()
    if not p.exists():
        return None, f"mirror path does not exist: {url}"
    return HiveLog(p), ""


def compare_mirrors(
    mirror_logs: dict[str, HiveLog],
    known_size: int = 0,
    known_head: str = "",
) -> tuple[bool, str, str | None]:
    """Compare all mirrors for integrity, truncation, and split-view conflicts.

    Returns (ok, message, best_mirror_url).
    """
    if not mirror_logs:
        return False, "no mirrors available", None

    entries_by_mirror: dict[str, list[dict[str, Any]]] = {}
    for url, mlog in mirror_logs.items():
        ok, why = mlog.verify()
        if not ok:
            return False, f"mirror {url} failed integrity check: {why}", None
        entries_by_mirror[url] = mlog.entries()

    # Pairwise prefix comparison across all mirrors -> catches split-view attacks.
    urls = list(entries_by_mirror.keys())
    for i in range(len(urls)):
        for j in range(i + 1, len(urls)):
            u1, u2 = urls[i], urls[j]
            e1, e2 = entries_by_mirror[u1], entries_by_mirror[u2]
            common = min(len(e1), len(e2))
            for k in range(common):
                if e1[k].get("hash") != e2[k].get("hash"):
                    return (
                        False,
                        f"split-view detected between mirrors {u1} and {u2} at entry #{k + 1}; refusing to proceed",
                        None,
                    )

    if known_size and known_head:
        for url, mlog in mirror_logs.items():
            ok_c, why_c = mlog.check_consistency(known_size, known_head)
            if not ok_c:
                return False, f"mirror {url} disagrees with remembered history (possible truncation/rewrite): {why_c}", None

    # Also cross-check signed heads across mirrors at identical sizes.
    seen_heads: dict[int, tuple[str, str]] = {}
    for url, mlog in mirror_logs.items():
        for h in mlog.signed_heads():
            sz = int(h.get("size", 0))
            hd = str(h.get("head", ""))
            if sz <= 0 or not hd:
                continue
            if sz in seen_heads and seen_heads[sz][0] != hd:
                return (
                    False,
                    f"conflicting signed heads at size {sz} between {seen_heads[sz][1]} and {url} (split-view); refusing to proceed",
                    None,
                )
            seen_heads[sz] = (hd, url)

    best_url = max(urls, key=lambda u: len(entries_by_mirror[u]))
    return True, f"checked {len(urls)} mirror(s): all consistent (longest has {len(entries_by_mirror[best_url])} entries)", best_url


def sync_mirrors(
    local_log: HiveLog,
    mirrors: list[str],
    *,
    known_size: int = 0,
    known_head: str = "",
) -> tuple[bool, str, dict[str, Any]]:
    """Pull from all mirrors, detect split-view/truncation, and sync into local_log."""
    fetched: dict[str, HiveLog] = {}
    errors: list[str] = []
    for url in mirrors:
        mlog, err = fetch_mirror(url)
        if err or mlog is None:
            errors.append(err or f"failed to fetch {url}")
            continue
        fetched[url] = mlog

    if not fetched:
        return False, "Could not reach any mirror: " + "; ".join(errors), {"errors": errors}

    # Include local_log if it already has entries so we also detect divergence from local history.
    compare_set = dict(fetched)
    if local_log.entries():
        compare_set["<local>"] = local_log

    ok, msg, best = compare_mirrors(compare_set, known_size=known_size, known_head=known_head)
    if not ok or best is None:
        return False, msg, {"errors": errors, "mirrors_checked": list(fetched.keys())}

    source = compare_set[best]
    local_log.ensure()
    copied = 0
    if source.root.resolve() != local_log.root.resolve():
        for src_entry in sorted(source.entries_dir.glob("*.json")):
            dst = local_log.entries_dir / src_entry.name
            if not dst.exists():
                shutil.copy2(src_entry, dst)
                copied += 1
        for src_pkt in sorted(source.packets_dir.glob("*.json")):
            dst = local_log.packets_dir / src_pkt.name
            if not dst.exists():
                shutil.copy2(src_pkt, dst)
        for src_head in sorted(source.heads_dir.glob("*.json")):
            dst = local_log.heads_dir / src_head.name
            if not dst.exists():
                shutil.copy2(src_head, dst)

    ok_v, why_v = local_log.verify()
    if not ok_v:
        return False, f"local log failed verification after sync: {why_v}", {}

    size, head, root = local_log.head()
    return True, msg, {
        "mirrors_checked": list(fetched.keys()),
        "best_mirror": best,
        "copied_entries": copied,
        "size": size,
        "head": head,
        "merkle_root": root,
        "errors": errors,
    }


def submit_http(url: str, packet: dict[str, Any], timeout: float = 15.0) -> tuple[bool, str, dict[str, Any] | None]:
    endpoint = url.rstrip("/")
    if not endpoint.endswith("/submit"):
        endpoint += "/submit"
    data = json.dumps(packet, sort_keys=True, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        endpoint, data=data, method="POST", headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            return True, f"submitted to {endpoint} ({payload.get('status', 'ok')})", payload.get("entry")
    except urllib.error.HTTPError as exc:
        try:
            err = json.loads(exc.read().decode("utf-8")).get("error", str(exc))
        except Exception:
            err = str(exc)
        return False, f"relay rejected packet ({exc.code}): {err}", None
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        return False, f"submit to {endpoint} failed: {exc}", None


def submit_git(
    url: str,
    packet: dict[str, Any],
    *,
    branch: str | None = None,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Append a signed packet to a clone of a git mirror and push to an inbox branch."""
    remote = _git_url(url)
    work = _mirror_cache_dir("git-submit:" + remote) / "work"
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    code, out = _run_git(["clone", "--quiet", remote, str(work)])
    if code != 0:
        return False, f"git clone for submit failed: {out}", None
    _run_git(["config", "user.name", "SiOS Bee"], cwd=work)
    _run_git(["config", "user.email", "bee@sios.local"], cwd=work)

    target_branch = branch or f"inbox/{packet.get('author_id', 'bee')}"
    if target_branch not in {"main", "master"}:
        _run_git(["checkout", "-B", target_branch], cwd=work)

    log = HiveLog(work)
    entry = log.append(packet)
    _run_git(["add", "entries", "packets"], cwd=work)
    c_commit, out_commit = _run_git(["commit", "-q", "-m", f"hive: {packet['type']} {entry['packet_id'][:12]}"], cwd=work)
    if c_commit != 0:
        return False, f"git commit failed: {out_commit}", None
    c_push, out_push = _run_git(["push", "-q", "origin", f"HEAD:{target_branch}"], cwd=work)
    if c_push != 0:
        return False, f"git push to {target_branch} failed: {out_push}", None
    return True, f"pushed to {url} ({target_branch})", entry


def init_git_mirror(source_log: HiveLog, bare_repo: Path) -> Path:
    """Helper: create a bare git mirror initialized with the contents of source_log."""
    bare_repo = Path(bare_repo).resolve()
    if bare_repo.exists():
        shutil.rmtree(bare_repo)
    bare_repo.mkdir(parents=True, exist_ok=True)
    _run_git(["init", "--bare", "--quiet", "-b", "main", str(bare_repo)])
    work = bare_repo.parent / (bare_repo.name + ".seed")
    if work.exists():
        shutil.rmtree(work)
    _run_git(["clone", "--quiet", str(bare_repo), str(work)])
    _run_git(["config", "user.name", "SiOS Mirror"], cwd=work)
    _run_git(["config", "user.email", "mirror@sios.local"], cwd=work)
    dst_log = HiveLog(work)
    dst_log.ensure()
    if source_log.entries_dir.is_dir():
        for p in source_log.entries_dir.glob("*.json"):
            shutil.copy2(p, dst_log.entries_dir / p.name)
    if source_log.packets_dir.is_dir():
        for p in source_log.packets_dir.glob("*.json"):
            shutil.copy2(p, dst_log.packets_dir / p.name)
    if source_log.heads_dir.is_dir():
        for p in source_log.heads_dir.glob("*.json"):
            shutil.copy2(p, dst_log.heads_dir / p.name)
    (work / ".hive-mirror").write_text("SiOS Hive mirror\n", encoding="utf-8")
    _run_git(["add", "."], cwd=work)
    _run_git(["commit", "-q", "-m", "hive mirror snapshot"], cwd=work)
    _run_git(["push", "-q", "origin", "HEAD:main"], cwd=work)
    shutil.rmtree(work, ignore_errors=True)
    return bare_repo
