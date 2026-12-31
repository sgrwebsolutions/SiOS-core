(() => {
  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  };
  const badge = (text, tone) => {
    const cls = tone === "ok"
      ? "badge cc-badge-ok"
      : tone === "warn"
        ? "badge cc-badge-warn"
        : tone === "err"
          ? "badge cc-badge-err"
          : "badge off";
    return el("span", cls, text);
  };
  const metric = (label, value, sub) => {
    const box = el("div", "cc-metric");
    box.appendChild(el("div", "cc-metric-label", label));
    box.appendChild(el("div", "cc-metric-value", value));
    if (sub) box.appendChild(el("div", "cc-metric-sub", sub));
    return box;
  };
  const safeAppUrl = (raw) => {
    if (typeof raw !== "string") return null;
    if (raw.includes("..") || raw.includes("\\")) return null;
    if (/^http:\/\/127\.0\.0\.1:\d+\/apps\//.test(raw)) return raw;
    return null;
  };
  const shortTs = (ts) => {
    if (!ts) return "";
    const s = String(ts);
    return s.length > 19 ? s.slice(0, 19).replace("T", " ") : s;
  };
  const getSessionToken = () => {
    const m = document.querySelector('meta[name="sios-token"]');
    return m ? (m.getAttribute("content") || "") : "";
  };
  // Chrome can abort a request that is still waiting to be sent while a burst of
  // lazy tab GETs is completing (seen with a password-manager extension active):
  // the POST never reaches the server and fetch rejects with "Failed to fetch".
  // Mutating requests therefore wait (bounded) until in-flight GETs have settled.
  let inFlightGets = 0;
  let lastGetFinished = null;
  const GET_SETTLE_MS = 250;
  const GET_WAIT_LIMIT_MS = 4000;
  const waitForGetBurstToSettle = async () => {
    const started = Date.now();
    while (inFlightGets > 0 && Date.now() - started < GET_WAIT_LIMIT_MS) {
      await new Promise((r) => setTimeout(r, 20));
    }
    if (Date.now() - started < GET_WAIT_LIMIT_MS) {
      await new Promise((r) => setTimeout(r, GET_SETTLE_MS));
    }
  };
  const fetchJson = async (url, opts) => {
    const mergedOpts = Object.assign({ credentials: "same-origin" }, opts || {});
    const hdrs = Object.assign({}, mergedOpts.headers || {});
    const tok = getSessionToken();
    if (tok && !hdrs["X-SiOS-Token"]) hdrs["X-SiOS-Token"] = tok;
    mergedOpts.headers = hdrs;
    const method = String(mergedOpts.method || "GET").toUpperCase();
    let res;
    if (method === "GET") {
      inFlightGets += 1;
      try {
        try {
          res = await fetch(url, mergedOpts);
        } catch (_err) {
          await new Promise((r) => setTimeout(r, 100));
          res = await fetch(url, mergedOpts);
        }
      } finally {
        inFlightGets -= 1;
        lastGetFinished = Date.now();
      }
    } else {
      // Tab loads are scheduled with setTimeout(0). A save clicked in the same
      // turn as opening a tab runs before those GETs start, so yield one task
      // first; otherwise the POST would race the burst it is meant to avoid.
      await new Promise((r) => setTimeout(r, 0));
      // Chrome can also abort a mutation sent just after the last GET finished.
      const recentlyFinished = String(url) === "/api/workspaces/save" && lastGetFinished !== null && Date.now() - lastGetFinished < GET_SETTLE_MS;
      if (inFlightGets > 0 || recentlyFinished) {
        await waitForGetBurstToSettle();
      }
      res = await fetch(url, mergedOpts);
    }
    let data = null;
    try {
      data = await res.json();
    } catch (_err) {
      data = null;
    }
    if (!res.ok) {
      const msg = (data && (data.error || data.reason)) || ("HTTP " + res.status);
      throw new Error(String(msg));
    }
    return data;
  };

  let isOpen = false;
  let activeTab = "health";
  let activeConfirm = null;

  const closeConfirmModal = () => {
    const modal = $("cc-confirm-modal");
    const backdropEl = $("cc-confirm-backdrop");
    const errEl = $("cc-confirm-error");
    const approveBtn = $("cc-confirm-approve-btn");
    const cancelBtn = $("cc-confirm-cancel-btn");
    if (modal) modal.hidden = true;
    if (backdropEl) backdropEl.hidden = true;
    if (errEl) {
      errEl.hidden = true;
      errEl.textContent = "";
    }
    if (approveBtn) approveBtn.disabled = false;
    if (cancelBtn) cancelBtn.disabled = false;
  };

  const cancelActiveConfirm = async () => {
    if (!activeConfirm) return;
    const current = activeConfirm;
    activeConfirm = null;
    closeConfirmModal();
    if (current.challengeId) {
      try {
        await fetchJson("/api/confirm/deny", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ challenge_id: current.challengeId }),
        });
      } catch (_err) {
        // Best-effort challenge cancellation
      }
    }
    current.resolve(null);
  };

  let lastConfirmPin = "";
  const ensureConfirmPinRow = (modal, show) => {
    if (!modal) return null;
    let wrap = $("cc-confirm-pin-wrap");
    if (!wrap) {
      wrap = el("div", "cc-confirm-pin-wrap");
      wrap.id = "cc-confirm-pin-wrap";
      wrap.style.marginTop = "10px";
      const lbl = el("label", "", "Profile PIN: ");
      lbl.htmlFor = "cc-confirm-pin";
      const inp = document.createElement("input");
      inp.id = "cc-confirm-pin";
      inp.type = "password";
      inp.inputMode = "numeric";
      inp.autocomplete = "off";
      inp.placeholder = "Enter PIN";
      inp.style.marginLeft = "6px";
      inp.style.padding = "4px 8px";
      inp.style.borderRadius = "8px";
      inp.style.border = "1px solid rgba(24,26,36,0.22)";
      wrap.appendChild(lbl);
      wrap.appendChild(inp);
      const errEl = $("cc-confirm-error");
      if (errEl && errEl.parentNode) errEl.parentNode.insertBefore(wrap, errEl);
      else modal.appendChild(wrap);
    }
    const pinInput = $("cc-confirm-pin");
    if (pinInput) pinInput.value = "";
    wrap.hidden = !show;
    return pinInput;
  };

  const requestInteractiveConfirmation = async ({ action, target, summary, title, requirePin }) => {
    lastConfirmPin = "";
    if (activeConfirm) {
      await cancelActiveConfirm();
    }
    const modal = $("cc-confirm-modal");
    const backdropEl = $("cc-confirm-backdrop");
    const titleEl = $("cc-confirm-title");
    const badgeEl = $("cc-confirm-action-badge");
    const targetEl = $("cc-confirm-target");
    const summaryEl = $("cc-confirm-summary");
    const errEl = $("cc-confirm-error");
    const approveBtn = $("cc-confirm-approve-btn");
    const cancelBtn = $("cc-confirm-cancel-btn");

    const ch = await fetchJson("/api/confirm/challenge", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action, target, summary }),
    });

    if (titleEl) titleEl.textContent = title || "Confirm Protected Action";
    if (badgeEl) {
      badgeEl.textContent = String(ch.action || action);
      badgeEl.className = "badge cc-badge-warn";
    }
    if (targetEl) targetEl.textContent = "Target: " + String(ch.target || target);
    if (summaryEl) summaryEl.textContent = String(ch.summary || summary || "");
    if (errEl) {
      errEl.hidden = true;
      errEl.textContent = "";
    }
    if (approveBtn) approveBtn.disabled = false;
    if (cancelBtn) cancelBtn.disabled = false;
    const pinInput = ensureConfirmPinRow(modal, Boolean(requirePin));
    if (backdropEl) backdropEl.hidden = false;
    if (modal) modal.hidden = false;
    if (requirePin && pinInput) pinInput.focus();
    else if (approveBtn) approveBtn.focus();

    return new Promise((resolve) => {
      activeConfirm = {
        challengeId: String(ch.challenge_id || ""),
        resolve,
      };
    });
  };

  const confirmApproveBtn = $("cc-confirm-approve-btn");
  if (confirmApproveBtn) {
    confirmApproveBtn.addEventListener("click", async () => {
      if (!activeConfirm) return;
      const current = activeConfirm;
      const errEl = $("cc-confirm-error");
      confirmApproveBtn.disabled = true;
      try {
        const pinEl = $("cc-confirm-pin");
      lastConfirmPin = pinEl ? String(pinEl.value || "") : "";
      const res = await fetchJson("/api/confirm/approve", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-SiOS-Confirm": "1",
          },
          body: JSON.stringify({ challenge_id: current.challengeId }),
        });
        activeConfirm = null;
        closeConfirmModal();
        current.resolve(String(res.approval_token || ""));
      } catch (err) {
        confirmApproveBtn.disabled = false;
        if (errEl) {
          errEl.hidden = false;
          errEl.textContent = "Confirmation failed: " + (err && err.message ? err.message : String(err));
        }
      }
    });
  }

  const confirmCancelBtn = $("cc-confirm-cancel-btn");
  if (confirmCancelBtn) {
    confirmCancelBtn.addEventListener("click", () => {
      cancelActiveConfirm();
    });
  }
  const confirmBackdrop = $("cc-confirm-backdrop");
  if (confirmBackdrop) {
    confirmBackdrop.addEventListener("click", () => {
      cancelActiveConfirm();
    });
  }

  const setTab = (tabName) => {
    activeTab = tabName;
    document.querySelectorAll(".cc-tab").forEach((btn) => {
      const on = btn.getAttribute("data-cc-tab") === tabName;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-selected", String(on));
    });
    document.querySelectorAll(".cc-panel").forEach((panel) => {
      const on = panel.getAttribute("data-cc-panel") === tabName;
      panel.classList.toggle("active", on);
      panel.hidden = !on;
    });
    if (isOpen) {
      loadActiveTab();
    }
  };

  const renderError = (container, prefix, err) => {
    container.replaceChildren(el("div", "cc-error", prefix + ": " + (err && err.message ? err.message : String(err))));
  };

  // --- Tab 1: Health & Activity ---
  const loadWatchdog = async () => {
    const box = $("cc-watchdog-content");
    if (!box) return;
    try {
      const data = await fetchJson("/api/watchdog");
      const snap = data.snapshot || {};
      const mem = snap.memory || {};
      const cpu = snap.cpu || {};
      const disks = Array.isArray(snap.disks) ? snap.disks : [];
      const services = Array.isArray(snap.services) ? snap.services : [];

      const overall = String(snap.overall_status || "unknown");
      const tone = overall === "healthy" ? "ok" : overall === "degraded" ? "warn" : "err";
      const statusBadge = $("cc-watchdog-badge");
      if (statusBadge) {
        statusBadge.textContent = overall;
        statusBadge.className = tone === "ok" ? "badge cc-badge-ok" : tone === "warn" ? "badge cc-badge-warn" : "badge cc-badge-err";
      }

      const grid = el("div", "cc-metrics-grid");
      const ramPct = mem.used_percent !== undefined ? mem.used_percent + "%" : "n/a";
      const ramSub = mem.available_mb !== undefined && mem.total_mb !== undefined
        ? Math.round(mem.available_mb) + " / " + Math.round(mem.total_mb) + " MB free"
        : String(mem.pressure || "");
      grid.appendChild(metric("Memory", ramPct, ramSub));

      const primaryDisk = disks[0] || {};
      const diskPct = primaryDisk.free_percent !== undefined ? primaryDisk.free_percent + "% free" : "n/a";
      const diskSub = primaryDisk.free_gb !== undefined && primaryDisk.total_gb !== undefined
        ? primaryDisk.free_gb + " / " + primaryDisk.total_gb + " GB (" + (primaryDisk.mount_label || "disk") + ")"
        : "";
      grid.appendChild(metric("Disk", diskPct, diskSub));

      const loadVal = cpu.load_1m !== undefined ? String(cpu.load_1m) : "n/a";
      const cpuSub = (cpu.cores ? cpu.cores + " cores" : "") + (cpu.max_temp_c !== null && cpu.max_temp_c !== undefined ? " • " + cpu.max_temp_c + "°C" : " • no thermal sensor");
      grid.appendChild(metric("CPU Load (1m)", loadVal, cpuSub.trim()));

      const svcList = el("ul", "cc-list");
      services.forEach((svc) => {
        const li = el("li", "cc-list-item");
        const row = el("div", "cc-list-row");
        row.appendChild(el("strong", "", svc.name || "service"));
        row.appendChild(badge(svc.healthy ? "healthy" : "offline", svc.healthy ? "ok" : "warn"));
        li.appendChild(row);
        li.appendChild(el("div", "cc-meta", (svc.detail || "") + (svc.latency_ms !== undefined ? " (" + svc.latency_ms + " ms)" : "")));
        svcList.appendChild(li);
      });

      const frag = document.createDocumentFragment();
      frag.appendChild(grid);
      if (services.length > 0) {
        const subTitle = el("div", "cc-meta", "Probed services");
        subTitle.style.margin = "10px 0 4px";
        frag.appendChild(subTitle);
        frag.appendChild(svcList);
      }
      box.replaceChildren(frag);
    } catch (err) {
      renderError(box, "Watchdog unavailable", err);
    }
  };

  const loadActivity = async () => {
    const box = $("cc-activity-content");
    if (!box) return;
    try {
      const data = await fetchJson("/api/activity?limit=20");
      const items = Array.isArray(data.items) ? data.items : [];
      const sources = data.sources || {};
      const countEl = $("cc-activity-badge");
      if (countEl) countEl.textContent = String(data.count || items.length);

      const frag = document.createDocumentFragment();
      const srcSummary = "Broker: " + (sources.broker || 0)
        + " • Rewind: " + (sources.rewind || 0)
        + " • Watchdog: " + (sources.watchdog || 0)
        + " • Self-Improve: " + (sources.self_improve || 0);
      frag.appendChild(el("div", "cc-meta", srcSummary));

      if (items.length === 0) {
        frag.appendChild(el("p", "cc-empty", "No recent system events recorded yet."));
      } else {
        const ul = el("ul", "cc-list");
        ul.style.marginTop = "8px";
        items.slice(0, 15).forEach((item) => {
          const li = el("li", "cc-list-item");
          const row = el("div", "cc-list-row");
          row.appendChild(el("strong", "", (item.source || "event") + " / " + (item.kind || "")));
          row.appendChild(el("span", "cc-meta", shortTs(item.timestamp)));
          li.appendChild(row);
          if (item.summary) li.appendChild(el("div", "", item.summary));
          ul.appendChild(li);
        });
        frag.appendChild(ul);
      }
      box.replaceChildren(frag);
    } catch (err) {
      renderError(box, "Activity feed unavailable", err);
    }
  };

  // --- Tab 2: Privacy & Kernel ---
  const loadPrivacyLive = async () => {
    const box = $("cc-privacy-content");
    if (!box) return;
    try {
      const data = await fetchJson("/api/privacy/live");
      const mode = String(data.mode || "local");
      const kn = data.kernel_network || {};
      const ks = data.key_sealing || {};
      const outbound = Array.isArray(kn.active_outbound_remote) ? kn.active_outbound_remote : [];
      const nonLoopListeners = Array.isArray(kn.non_loopback_listeners) ? kn.non_loopback_listeners : [];
      const allListeners = Array.isArray(kn.listening_sockets) ? kn.listening_sockets : [];

      const modeBadge = $("cc-privacy-mode-badge");
      if (modeBadge) {
        modeBadge.textContent = mode.toUpperCase();
        modeBadge.className = mode === "local" ? "badge cc-badge-ok" : "badge cc-badge-warn";
      }

      const grid = el("div", "cc-metrics-grid");
      grid.appendChild(metric("Outbound Remote", String(outbound.length), kn.proc_readable ? "live /proc/net scan" : "/proc/net unreadable"));
      grid.appendChild(metric("Listeners", String(allListeners.length), (kn.loopback_listeners_count || 0) + " loopback • " + nonLoopListeners.length + " external"));
      grid.appendChild(metric("Sealed Keys", String(ks.sealed_envelopes || 0), String(ks.backend || "unknown") + (ks.tpm2_available ? " (TPM2)" : "")));
      grid.appendChild(metric("Plaintext Keys", String(ks.legacy_plaintext_keys || 0), (ks.legacy_plaintext_keys || 0) === 0 ? "clean" : "needs migration"));

      const frag = document.createDocumentFragment();
      frag.appendChild(grid);
      if (kn.summary) {
        const sumEl = el("div", "cc-meta", kn.summary);
        sumEl.style.marginTop = "8px";
        frag.appendChild(sumEl);
      }

      if (outbound.length > 0) {
        const outHead = el("div", "cc-meta", "Active non-loopback outbound sockets (up to 8 shown)");
        outHead.style.margin = "10px 0 4px";
        frag.appendChild(outHead);
        const ul = el("ul", "cc-list");
        outbound.slice(0, 8).forEach((s) => {
          const li = el("li", "cc-list-item");
          const row = el("div", "cc-list-row");
          row.appendChild(el("strong", "", (s.proto || "tcp").toUpperCase() + " → " + (s.remote_ip || "?") + ":" + (s.remote_port ?? "?")));
          row.appendChild(badge(s.state || "ACTIVE", "warn"));
          li.appendChild(row);
          const procLabel = s.process ? s.process + (s.pid ? " (pid " + s.pid + ")" : "") : "unattributed socket";
          li.appendChild(el("div", "cc-meta", "local " + (s.local_ip || "?") + ":" + (s.local_port ?? "?") + " • " + procLabel));
          ul.appendChild(li);
        });
        frag.appendChild(ul);
      } else {
        frag.appendChild(el("p", "cc-empty", "Zero active non-loopback outbound sockets detected in /proc/net."));
      }
      box.replaceChildren(frag);
    } catch (err) {
      renderError(box, "Kernel privacy monitor unavailable", err);
    }
  };

  // --- Tab 3: Local Apps (App Forge) ---
  const loadApps = async () => {
    const box = $("cc-apps-list");
    if (!box) return;
    try {
      const data = await fetchJson("/api/apps");
      const apps = Array.isArray(data.apps) ? data.apps : [];
      const badgeEl = $("cc-apps-badge");
      if (badgeEl) badgeEl.textContent = String(apps.length);

      if (apps.length === 0) {
        box.replaceChildren(el("p", "cc-empty", "No local apps forged yet. Ask for one above to build and verify it offline."));
        return;
      }
      const ul = el("ul", "cc-list");
      apps.forEach((app) => {
        const li = el("li", "cc-list-item");
        const row = el("div", "cc-list-row");
        row.appendChild(el("strong", "", app.title || app.app_id || "App"));
        const right = el("div", "cc-list-row");
        right.appendChild(badge(app.verified ? "verified" : (app.verify_reason || "unverified"), app.verified ? "ok" : "err"));
        const href = safeAppUrl(app.url || (app.app_id ? "/apps/" + app.app_id + "/" : ""));
        if (href && app.kind === "web" && app.verified) {
          const launchBtn = el("button", "mini-btn cc-launch-link", "Launch");
          launchBtn.type = "button";
          launchBtn.setAttribute("data-app-url", href);
          launchBtn.addEventListener("click", () => {
            let host = $("cc-app-sandbox-host");
            if (!host) {
              host = el("div", "cc-app-sandbox-host");
              host.id = "cc-app-sandbox-host";
              box.appendChild(host);
            }
            const frame = document.createElement("iframe");
            frame.setAttribute("sandbox", "allow-scripts allow-forms");
            frame.setAttribute("referrerpolicy", "no-referrer");
            frame.setAttribute("title", String(app.title || app.app_id || "Forged App"));
            frame.style.width = "100%";
            frame.style.height = "420px";
            frame.style.border = "1px solid rgba(255,255,255,0.14)";
            frame.style.borderRadius = "12px";
            frame.src = href;
            host.replaceChildren(frame);
          });
          right.appendChild(launchBtn);
        }
        if (app.app_id) {
          const delBtn = el("button", "mini-btn cc-danger-btn", "Delete");
          delBtn.type = "button";
          delBtn.setAttribute("data-cc-app-delete", String(app.app_id));
          delBtn.addEventListener("click", () => runDeleteApp(String(app.app_id), String(app.title || app.app_id)));
          right.appendChild(delBtn);
        }
        row.appendChild(right);
        li.appendChild(row);
        li.appendChild(el("div", "cc-meta", (app.app_id || "") + " • " + (app.kind || "web") + (app.created_at ? " • " + shortTs(app.created_at) : "")));
        ul.appendChild(li);
      });
      box.replaceChildren(ul);
    } catch (err) {
      renderError(box, "Local App Forge list unavailable", err);
    }
  };

  const runDeleteApp = async (appId, title) => {
    const statusBox = $("cc-app-status");
    try {
      const token = await requestInteractiveConfirmation({
        action: "app_remove",
        target: appId,
        title: "Delete Local App",
        summary: "Remove forged app '" + title + "' (" + appId + "). A Rewind checkpoint will be created before removal.",
      });
      if (!token) {
        if (statusBox) {
          statusBox.hidden = false;
          statusBox.className = "cc-status-msg";
          statusBox.textContent = "Deletion cancelled.";
        }
        return;
      }
      await fetchJson("/api/apps/" + encodeURIComponent(appId), {
        method: "DELETE",
        headers: {
          "Content-Type": "application/json",
          "X-SiOS-Approval-Token": token,
        },
        body: JSON.stringify({ approval_token: token }),
      });
      if (statusBox) {
        statusBox.hidden = false;
        statusBox.className = "cc-status-msg";
        statusBox.textContent = "Removed app '" + title + "' (Rewind checkpoint saved).";
      }
      await loadApps();
    } catch (err) {
      if (statusBox) {
        statusBox.hidden = false;
        statusBox.className = "cc-status-msg err";
        statusBox.textContent = "Delete blocked: " + (err && err.message ? err.message : String(err));
      }
    }
  };

  // --- Tab 4: Ants & Power ---
  const loadAntsLive = async () => {
    const box = $("cc-ants-content");
    if (!box) return;
    try {
      const data = await fetchJson("/api/ants/live");
      const badgeEl = $("cc-ants-live-badge");
      const enabled = Boolean(data.ants_enabled);
      if (badgeEl) {
        badgeEl.textContent = enabled ? String(data.ants_level || "ON").toUpperCase() : "OFF";
        badgeEl.className = enabled ? "badge cc-badge-ok" : "badge off";
      }
      const grid = el("div", "cc-metrics-grid");
      grid.appendChild(metric("Chain Height", String(data.chain_height ?? 0), (data.block_count ?? 0) + " block(s)"));
      grid.appendChild(metric("Known Peers", String(data.known_peers_count ?? 0), data.sync_allowed ? "sync allowed" : "sync paused"));
      grid.appendChild(metric("Quarantined", String(data.quarantined_peers_count ?? 0), "poison-peer guard"));
      const cursor = data.sync_cursor || {};
      grid.appendChild(metric("Synced Blocks", String(cursor.total_blocks_synced ?? 0), data.tip_hash ? "tip " + String(data.tip_hash).slice(0, 12) + "…" : "genesis"));

      const frag = document.createDocumentFragment();
      frag.appendChild(grid);
      if (data.transport) {
        const tr = el("div", "cc-meta", "Transport: " + data.transport);
        tr.style.marginTop = "8px";
        frag.appendChild(tr);
      }
      const adaptive = data.adaptive_verification;
      if (adaptive && typeof adaptive === "object") {
        const c = adaptive.counts || {};
        const line = el("div", "cc-meta", "Adaptive verification: phase " + String(adaptive.phase || "unknown")
          + " • " + String(c.sealed || 0) + " sealed, " + String(c.pending || 0) + " pending, " + String(c.rejected || 0) + " rejected");
        line.id = "cc-ants-adaptive-phase";
        line.style.marginTop = "8px";
        frag.appendChild(line);
        if (adaptive.note) {
          const note = el("div", "cc-meta", String(adaptive.note));
          note.id = "cc-ants-adaptive-note";
          frag.appendChild(note);
        }
      }
      box.replaceChildren(frag);
    } catch (err) {
      renderError(box, "Ants Hive live status unavailable", err);
    }
  };

  const loadPowerLive = async () => {
    const box = $("cc-power-content");
    if (!box) return;
    try {
      const data = await fetchJson("/api/power/live");
      const badgeEl = $("cc-power-live-badge");
      const active = Boolean(data.borrow_enabled || data.lend_enabled);
      if (badgeEl) {
        badgeEl.textContent = active ? "ACTIVE" : "IDLE";
        badgeEl.className = active ? "badge cc-badge-ok" : "badge off";
      }
      const att = data.active_worker_attestation || {};
      const grid = el("div", "cc-metrics-grid");
      grid.appendChild(metric("Completed Jobs", String(data.completed_jobs ?? 0), (data.rejected_jobs ?? 0) + " rejected"));
      grid.appendChild(metric("Credits", String(data.credit_balance ?? 0), (data.verified_credits ?? 0) + " verified"));
      grid.appendChild(metric("Quarantined", String(data.quarantined_workers_count ?? 0), "cheating-worker guard"));
      grid.appendChild(metric("Attestation", att.verified ? "verified" : "none", att.worker_id ? att.worker_id : (data.sandbox_required || "bwrap")));

      const frag = document.createDocumentFragment();
      frag.appendChild(grid);
      const detail = el("div", "cc-meta", "Sandbox: " + (data.sandbox_required || "bwrap --unshare-net") + " • Borrow: " + (data.borrow_enabled ? "on" : "off") + " • Lend: " + (data.lend_enabled ? "on" : "off"));
      detail.style.marginTop = "8px";
      frag.appendChild(detail);
      box.replaceChildren(frag);
    } catch (err) {
      renderError(box, "Borrow-Power live status unavailable", err);
    }
  };


  // --- Tab 5: Smart Files & Open Anything ---
  const formatBytes = (n) => {
    const num = Number(n || 0);
    if (!Number.isFinite(num) || num <= 0) return "0 B";
    if (num < 1024) return num + " B";
    if (num < 1024 * 1024) return (num / 1024).toFixed(1) + " KB";
    return (num / (1024 * 1024)).toFixed(2) + " MB";
  };

  let lastCleanupDir = "";
  let lastUndoToken = "";

  const loadFilesIndexSummary = async () => {
    const b = $("cc-files-indexed-badge");
    if (!b) return;
    try {
      const data = await fetchJson("/api/files/search?q=&limit=1");
      b.textContent = String(data.total_indexed || 0) + " indexed";
    } catch (_err) {
      b.textContent = "local";
    }
  };

  const runOpenInspect = async (filePath) => {
    const box = $("cc-open-inspect-result");
    const statusBadge = $("cc-open-inspect-badge");
    if (!box) return;
    const trimmed = String(filePath || "").trim();
    if (!trimmed) return;
    box.replaceChildren(el("p", "cc-empty", "Inspecting magic bytes..."));
    try {
      const data = await fetchJson("/api/files/open-inspect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: trimmed }),
      });
      const safety = data.safety || {};
      const action = String(safety.action || "allow");
      const tone = action === "refuse" ? "err" : action === "sandbox" ? "warn" : "ok";
      if (statusBadge) {
        statusBadge.textContent = String(data.detected_kind || "unknown");
        statusBadge.className = tone === "ok" ? "badge cc-badge-ok" : tone === "warn" ? "badge cc-badge-warn" : "badge cc-badge-err";
      }

      const wrap = el("div", "cc-list");
      const card = el("div", "cc-list-item");
      const head = el("div", "cc-list-row");
      head.appendChild(el("strong", "", String(data.name || trimmed)));
      head.appendChild(badge(action + " • " + String(safety.risk_level || "low"), tone));
      card.appendChild(head);
      card.appendChild(el("div", "cc-meta", "Detected: " + String(data.detected_kind || "unknown")
        + " • Strategy: " + String(data.strategy || "inspect")
        + " • Size: " + formatBytes(data.size)
        + " • Archive safe: " + (safety.archive_safe === false ? "NO" : "yes")));
      card.appendChild(el("div", "", String(data.recommended_action || "")));
      if (Array.isArray(safety.reasons) && safety.reasons.length > 0) {
        card.appendChild(el("div", "cc-meta", "Safety notes: " + safety.reasons.join(" | ")));
      }
      if (Array.isArray(data.alternatives) && data.alternatives.length > 0) {
        card.appendChild(el("div", "cc-meta", "Options: " + data.alternatives.join(" • ")));
      }
      wrap.appendChild(card);
      box.replaceChildren(wrap);
    } catch (err) {
      if (statusBadge) {
        statusBadge.textContent = "blocked";
        statusBadge.className = "badge cc-badge-err";
      }
      renderError(box, "Inspect failed", err);
    }
  };

  const runFileSearch = async (query) => {
    const box = $("cc-files-search-results");
    const countBadge = $("cc-files-indexed-badge");
    if (!box) return;
    const q = String(query || "").trim();
    if (!q) {
      box.replaceChildren(el("p", "cc-empty", "Enter a filename or keyword to search the local FTS5 index."));
      return;
    }
    try {
      const data = await fetchJson("/api/files/search?q=" + encodeURIComponent(q) + "&limit=20");
      if (countBadge) countBadge.textContent = String(data.total_indexed || 0) + " indexed";
      const hits = Array.isArray(data.hits) ? data.hits : [];
      if (hits.length === 0) {
        box.replaceChildren(el("p", "cc-empty", "No indexed files matched '" + q + "'."));
        return;
      }
      const list = el("ul", "cc-list");
      hits.forEach((h) => {
        const li = el("li", "cc-list-item");
        const row = el("div", "cc-list-row");
        row.appendChild(el("strong", "", String(h.name || "file")));
        const right = el("div", "cc-actions-row");
        right.appendChild(badge(String(h.category || "other"), "off"));
        const inspBtn = el("button", "mini-btn", "Inspect");
        inspBtn.type = "button";
        inspBtn.addEventListener("click", () => {
          const inp = $("cc-open-inspect-input");
          if (inp) inp.value = String(h.path || "");
          runOpenInspect(String(h.path || ""));
        });
        right.appendChild(inspBtn);
        row.appendChild(right);
        li.appendChild(row);
        li.appendChild(el("div", "cc-path-code", String(h.path || "")));
        li.appendChild(el("div", "cc-meta", formatBytes(h.size) + (h.ext ? " • " + String(h.ext) : "")));
        if (h.snippet) li.appendChild(el("div", "cc-meta", String(h.snippet)));
        list.appendChild(li);
      });
      box.replaceChildren(list);
    } catch (err) {
      renderError(box, "Search failed", err);
    }
  };

  const runCleanupPreview = async () => {
    const dirInput = $("cc-cleanup-dir-input");
    const box = $("cc-cleanup-result");
    const statusBox = $("cc-cleanup-status");
    const badgeEl = $("cc-cleanup-badge");
    const applyBtn = $("cc-cleanup-apply-btn");
    if (!box) return;
    const rawDir = dirInput ? dirInput.value.trim() : "";
    if (statusBox) statusBox.hidden = true;
    try {
      const payload = rawDir ? { dir: rawDir } : {};
      const data = await fetchJson("/api/files/cleanup-preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      lastCleanupDir = String(data.dir || rawDir);
      const moves = Array.isArray(data.moves) ? data.moves : [];
      if (badgeEl) {
        badgeEl.textContent = moves.length + " planned";
        badgeEl.className = moves.length > 0 ? "badge cc-badge-warn" : "badge cc-badge-ok";
      }
      if (applyBtn) applyBtn.disabled = moves.length === 0;

      const wrap = el("div", "cc-list");
      const grid = el("div", "cc-metrics-grid");
      grid.appendChild(metric("Planned Moves", String(data.move_count || 0), data.rewind_ready ? "Rewind ready" : "Rewind unavailable"));
      grid.appendChild(metric("Duplicates", String(data.duplicate_count || 0), formatBytes(data.byte_savings) + " savings"));
      wrap.appendChild(grid);

      if (moves.length === 0) {
        wrap.appendChild(el("p", "cc-empty", "Folder is already organized (" + lastCleanupDir + ")."));
      } else {
        const list = el("ul", "cc-list");
        moves.slice(0, 12).forEach((m) => {
          const li = el("li", "cc-list-item");
          const srcName = String(m.src || "").split("/").pop() || String(m.src || "");
          const row = el("div", "cc-list-row");
          row.appendChild(el("strong", "", srcName));
          row.appendChild(badge(String(m.category || "other"), "ok"));
          li.appendChild(row);
          li.appendChild(el("div", "cc-diff-arrow", "-> " + String(m.category || "other") + "/" + srcName));
          list.appendChild(li);
        });
        wrap.appendChild(list);
      }
      box.replaceChildren(wrap);
    } catch (err) {
      if (applyBtn) applyBtn.disabled = true;
      renderError(box, "Cleanup preview failed", err);
    }
  };

  const runCleanupApply = async () => {
    const dirInput = $("cc-cleanup-dir-input");
    const statusBox = $("cc-cleanup-status");
    const undoBtn = $("cc-cleanup-undo-btn");
    const applyBtn = $("cc-cleanup-apply-btn");
    const targetDir = (dirInput && dirInput.value.trim()) || lastCleanupDir;
    if (applyBtn) applyBtn.disabled = true;
    try {
      const token = await requestInteractiveConfirmation({
        action: "files_cleanup_apply",
        target: targetDir || "Downloads",
        title: "Apply Folder Cleanup",
        summary: "Organize files in " + (targetDir || "Downloads") + " into category folders with an automatic Rewind checkpoint.",
      });
      if (!token) {
        if (applyBtn) applyBtn.disabled = false;
        if (statusBox) {
          statusBox.hidden = false;
          statusBox.className = "cc-status-msg";
          statusBox.textContent = "Cleanup cancelled.";
        }
        return;
      }
      const payload = targetDir
        ? { dir: targetDir, confirmed: true, approval_token: token }
        : { confirmed: true, approval_token: token };
      const data = await fetchJson("/api/files/cleanup-apply", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-SiOS-Approval-Token": token,
        },
        body: JSON.stringify(payload),
      });
      lastUndoToken = String(data.undo_token || "");
      if (undoBtn) undoBtn.disabled = !lastUndoToken;
      if (statusBox) {
        statusBox.hidden = false;
        statusBox.className = "cc-status-msg";
        statusBox.textContent = "Organized " + String(data.moved || 0) + " file(s) • Rewind " + String(data.rewind_snapshot_id || "ready");
      }
      await runCleanupPreview();
    } catch (err) {
      if (statusBox) {
        statusBox.hidden = false;
        statusBox.className = "cc-status-msg err";
        statusBox.textContent = "Cleanup blocked: " + (err && err.message ? err.message : String(err));
      }
    }
  };

  const runCleanupUndo = async () => {
    const statusBox = $("cc-cleanup-status");
    const undoBtn = $("cc-cleanup-undo-btn");
    if (!lastUndoToken) return;
    if (undoBtn) undoBtn.disabled = true;
    try {
      const token = await requestInteractiveConfirmation({
        action: "files_cleanup_undo",
        target: lastUndoToken,
        title: "Undo Folder Cleanup",
        summary: "Restore the folder to its pre-cleanup Rewind checkpoint.",
      });
      if (!token) {
        if (undoBtn) undoBtn.disabled = false;
        if (statusBox) {
          statusBox.hidden = false;
          statusBox.className = "cc-status-msg";
          statusBox.textContent = "Undo cancelled.";
        }
        return;
      }
      const data = await fetchJson("/api/files/cleanup-undo", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-SiOS-Approval-Token": token,
        },
        body: JSON.stringify({ undo_token: lastUndoToken, confirmed: true, approval_token: token }),
      });
      lastUndoToken = "";
      if (statusBox) {
        statusBox.hidden = false;
        statusBox.className = "cc-status-msg";
        statusBox.textContent = "Restored " + String(data.files_restored || 0) + " file(s) via Rewind.";
      }
      await runCleanupPreview();
    } catch (err) {
      if (undoBtn) undoBtn.disabled = false;
      if (statusBox) {
        statusBox.hidden = false;
        statusBox.className = "cc-status-msg err";
        statusBox.textContent = "Undo failed: " + (err && err.message ? err.message : String(err));
      }
    }
  };

  // --- Tab 6: Rewind & Focus (Workspaces, Focus/Gaming Modes, Rewind Timeline, Automations) ---
  const showStatus = (id, text, isErr) => {
    const box = $(id);
    if (!box) return;
    box.hidden = false;
    box.className = isErr ? "cc-status-msg err" : "cc-status-msg";
    box.textContent = text;
  };

  const renderWorkspacesState = (data) => {
    const mode = String(data.mode || "normal");
    const modeBadge = $("cc-focus-mode-badge");
    if (modeBadge) {
      modeBadge.textContent = mode;
      modeBadge.className = mode === "normal" ? "badge off" : "badge cc-badge-ok";
    }
    document.querySelectorAll(".cc-mode-pill").forEach((btn) => {
      const on = btn.getAttribute("data-cc-mode") === mode;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-pressed", String(on));
    });

    const listBox = $("cc-workspaces-list");
    if (!listBox) return;
    const workspaces = Array.isArray(data.workspaces) ? data.workspaces : [];
    const activeWs = String(data.active_workspace || "");
    if (!workspaces.length) {
      listBox.replaceChildren(el("p", "cc-empty", "No named workspaces saved yet."));
      return;
    }
    const wrap = el("div", "cc-ws-grid");
    workspaces.forEach((ws) => {
      const wsId = String(ws.id || ws.name || "");
      const wsName = String(ws.name || wsId);
      const isActive = activeWs === wsId;
      const btn = el("button", isActive ? "mini-btn cc-ws-pill active" : "mini-btn cc-ws-pill", wsName);
      btn.type = "button";
      btn.setAttribute("data-cc-workspace", wsId);
      btn.setAttribute("aria-pressed", String(isActive));
      btn.addEventListener("click", () => switchWorkspaceOrMode({ workspace: wsId }));
      wrap.appendChild(btn);
    });
    listBox.replaceChildren(wrap);
  };

  // Workspace reads can finish out of order, especially when a mutation proceeds
  // after the bounded wait for lazy tab loads. Never let an older response replace
  // a newer workspace list.
  let workspaceReadSeq = 0;
  let workspaceRenderedSeq = 0;

  const loadWorkspaces = async () => {
    const listBox = $("cc-workspaces-list");
    if (!listBox) return;
    const seq = ++workspaceReadSeq;
    try {
      const data = await fetchJson("/api/workspaces");
      if (seq <= workspaceRenderedSeq) return;
      workspaceRenderedSeq = seq;
      renderWorkspacesState(data);
      if (typeof renderSmartWorkspaces === "function") {
        renderSmartWorkspaces(data);
      }
    } catch (err) {
      if (seq <= workspaceRenderedSeq) return;
      renderError(listBox, "Workspaces unavailable", err);
    }
  };

  const switchWorkspaceOrMode = async (payload) => {
    try {
      const data = await fetchJson("/api/workspaces/switch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      workspaceReadSeq += 1;
      workspaceRenderedSeq = workspaceReadSeq;
      renderWorkspacesState(data);
      const parts = [];
      if (payload.mode) parts.push("Mode: " + String(data.mode || payload.mode));
      if (payload.workspace) parts.push("Workspace: " + String((data.workspace && data.workspace.name) || data.active_workspace || payload.workspace));
      showStatus("cc-workspaces-status", "Switched (" + parts.join(" • ") + ").", false);
    } catch (err) {
      showStatus("cc-workspaces-status", "Switch failed: " + (err && err.message ? err.message : String(err)), true);
    }
  };

  const runRewindPreview = async (checkpointId) => {
    const box = $("cc-rewind-preview-box");
    if (!box) return;
    showStatus("cc-rewind-status", "Computing read-only Rewind diff preview...", false);
    try {
      const data = await fetchJson("/api/rewind/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ checkpoint_id: checkpointId }),
      });
      const card = el("div", "cc-preview-card");
      const head = el("div", "cc-list-row");
      head.appendChild(el("strong", "", "Preview: " + String(data.label || data.checkpoint_id)));
      head.appendChild(badge(data.protected_core_untouched ? "Core protected" : "Check core", data.protected_core_untouched ? "ok" : "warn"));
      card.appendChild(head);
      card.appendChild(el("div", "cc-meta", String(data.summary || "")));

      const toRestore = Array.isArray(data.files_to_restore) ? data.files_to_restore : [];
      const toDelete = Array.isArray(data.files_to_delete) ? data.files_to_delete : [];
      const keptNewer = Array.isArray(data.files_kept_newer) ? data.files_kept_newer : [];
      card.appendChild(
        el(
          "div",
          "cc-meta",
          "Restore: " + String(toRestore.length) + " • Remove: " + String(toDelete.length) + " • Newer kept: " + String(keptNewer.length)
        )
      );
      if (toRestore.length) {
        toRestore.slice(0, 8).forEach((p) => {
          card.appendChild(el("div", "cc-path-code", "restore -> " + String(p)));
        });
      }
      box.hidden = false;
      box.replaceChildren(card);
      showStatus("cc-rewind-status", "Read-only preview ready for " + String(data.checkpoint_id) + ".", false);
    } catch (err) {
      showStatus("cc-rewind-status", "Preview failed: " + (err && err.message ? err.message : String(err)), true);
    }
  };

  const runRewindRestore = async (checkpointId) => {
    try {
      const token = await requestInteractiveConfirmation({
        action: "rewind_restore",
        target: checkpointId,
        title: "Restore Rewind Checkpoint",
        summary: "Restore checkpoint '" + checkpointId + "'. A pre-rewind safety snapshot will be created first.",
      });
      if (!token) {
        showStatus("cc-rewind-status", "Restore cancelled.", false);
        return;
      }
      showStatus("cc-rewind-status", "Creating safety checkpoint and restoring...", false);
      const data = await fetchJson("/api/rewind/restore", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-SiOS-Approval-Token": token,
        },
        body: JSON.stringify({ checkpoint_id: checkpointId, confirmed: true, approval_token: token }),
      });
      const safetyNote = data.pre_rewind_snapshot_id ? " • Safety snapshot: " + String(data.pre_rewind_snapshot_id) : "";
      showStatus(
        "cc-rewind-status",
        "Restored " + String(data.files_restored || 0) + " file(s) from " + String(data.checkpoint_id) + safetyNote,
        false
      );
      await loadRewindTimeline();
    } catch (err) {
      showStatus("cc-rewind-status", "Restore blocked: " + (err && err.message ? err.message : String(err)), true);
    }
  };

  const loadRewindTimeline = async () => {
    const box = $("cc-rewind-timeline");
    if (!box) return;
    try {
      const data = await fetchJson("/api/rewind/timeline");
      const items = Array.isArray(data.checkpoints) ? data.checkpoints : [];
      const countBadge = $("cc-rewind-count-badge");
      if (countBadge) countBadge.textContent = String(items.length);

      if (!items.length) {
        box.replaceChildren(el("p", "cc-empty", "No Rewind checkpoints recorded yet."));
        return;
      }
      const list = el("div", "cc-list");
      items.slice().reverse().slice(0, 15).forEach((cp) => {
        const item = el("div", "cc-list-item");
        const row = el("div", "cc-list-row");
        row.appendChild(el("strong", "", String(cp.label || cp.trigger || cp.id)));
        row.appendChild(badge(cp.protected_core_ok ? "core ok" : "warn", cp.protected_core_ok ? "ok" : "warn"));
        item.appendChild(row);
        item.appendChild(
          el(
            "div",
            "cc-meta",
            shortTs(cp.timestamp) + " • " + String(cp.file_count || 0) + " file(s) • " + String(cp.id)
          )
        );
        const actions = el("div", "cc-actions-row");
        const prevBtn = el("button", "mini-btn", "Preview diff");
        prevBtn.type = "button";
        prevBtn.setAttribute("data-cc-rewind-preview", String(cp.id));
        prevBtn.addEventListener("click", () => runRewindPreview(String(cp.id)));
        const restoreBtn = el("button", "glass-bar-submit", "Restore");
        restoreBtn.type = "button";
        restoreBtn.setAttribute("data-cc-rewind-restore", String(cp.id));
        restoreBtn.addEventListener("click", () => runRewindRestore(String(cp.id)));
        actions.appendChild(prevBtn);
        actions.appendChild(restoreBtn);
        item.appendChild(actions);
        list.appendChild(item);
      });
      box.replaceChildren(list);
    } catch (err) {
      renderError(box, "Rewind timeline unavailable", err);
    }
  };

  const runAutomationNow = async (automationId, resultBadgeEl) => {
    try {
      const token = await requestInteractiveConfirmation({
        action: "automation_run",
        target: automationId,
        title: "Run Local Automation",
        summary: "Execute local automation '" + automationId + "' now.",
      });
      if (!token) {
        showStatus("cc-automations-status", "Automation cancelled.", false);
        return;
      }
      showStatus("cc-automations-status", "Running local automation...", false);
      const data = await fetchJson("/api/automations/run", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-SiOS-Approval-Token": token,
        },
        body: JSON.stringify({ automation_id: automationId, confirmed: true, approval_token: token }),
      });
      const r = data.result || {};
      const detail = r.moved !== undefined
        ? "moved " + String(r.moved)
        : r.files !== undefined
          ? "backed up " + String(r.files)
          : "done";
      if (resultBadgeEl) {
        resultBadgeEl.textContent = "ok (" + detail + ")";
        resultBadgeEl.className = "badge cc-badge-ok";
      }
      showStatus("cc-automations-status", "Ran '" + String(data.name || automationId) + "' (" + detail + ").", false);
      await loadAutomations();
    } catch (err) {
      if (resultBadgeEl) {
        resultBadgeEl.textContent = "blocked";
        resultBadgeEl.className = "badge cc-badge-err";
      }
      showStatus("cc-automations-status", "Automation blocked: " + (err && err.message ? err.message : String(err)), true);
    }
  };

  const loadAutomations = async () => {
    const box = $("cc-automations-list");
    if (!box) return;
    try {
      const data = await fetchJson("/api/automations");
      const items = Array.isArray(data.automations) ? data.automations : [];
      const countBadge = $("cc-automations-badge");
      if (countBadge) countBadge.textContent = String(items.length);

      if (!items.length) {
        box.replaceChildren(el("p", "cc-empty", "No local automations saved yet."));
        return;
      }
      const list = el("div", "cc-list");
      items.forEach((rule) => {
        const item = el("div", "cc-list-item");
        const row = el("div", "cc-list-row");
        row.appendChild(el("strong", "", String(rule.name || rule.id)));
        const liveBadge = badge(rule.enabled ? "enabled" : "paused", rule.enabled ? "ok" : "warn");
        liveBadge.setAttribute("data-cc-auto-badge", String(rule.id));
        row.appendChild(liveBadge);
        item.appendChild(row);
        const lastRun = rule.last_run ? " • Last run: " + shortTs(rule.last_run) : " • Never run";
        item.appendChild(el("div", "cc-meta", String(rule.trigger || rule.trigger_type || "") + lastRun));
        const actions = el("div", "cc-actions-row");
        const runBtn = el("button", "mini-btn", "Run now");
        runBtn.type = "button";
        runBtn.setAttribute("data-cc-auto-run", String(rule.id));
        runBtn.addEventListener("click", () => runAutomationNow(String(rule.id), liveBadge));
        actions.appendChild(runBtn);
        item.appendChild(actions);
        list.appendChild(item);
      });
      box.replaceChildren(list);
    } catch (err) {
      renderError(box, "Automations unavailable", err);
    }
  };

  document.querySelectorAll(".cc-mode-pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      const m = btn.getAttribute("data-cc-mode");
      if (m) switchWorkspaceOrMode({ mode: m });
    });
  });

  // --- Tab 7: Hardware Profile, Model Scout & Voice ---
  const loadHardwareProfile = async () => {
    const box = $("cc-hw-profile-content");
    if (!box) return;
    try {
      const data = await fetchJson("/api/hardware/profile");
      const tier = String(data.tier || "mid");
      const tierBadge = $("cc-hw-tier-badge");
      if (tierBadge) {
        tierBadge.textContent = tier.toUpperCase();
        tierBadge.className = (tier === "strong" || tier === "workstation")
          ? "badge cc-badge-ok"
          : tier === "mid"
            ? "badge"
            : "badge cc-badge-warn";
      }

      const cpu = data.cpu || {};
      const mem = data.memory || {};
      const disk = data.disk || {};
      const rec = data.recommended_model_tier || {};
      const gpus = Array.isArray(data.gpus) ? data.gpus : [];

      const grid = el("div", "cc-metrics-grid");
      grid.appendChild(metric(
        "CPU",
        String(cpu.cores || 1) + " cores",
        String(cpu.threads || cpu.cores || 1) + " threads • " + String(cpu.arch || "")
      ));
      grid.appendChild(metric(
        "Memory",
        String(mem.total_gb !== undefined ? mem.total_gb : "0") + " GB",
        String(mem.available_gb !== undefined ? mem.available_gb : "0") + " GB available"
      ));
      grid.appendChild(metric(
        "GPU",
        gpus.length ? String(gpus[0].name || "Detected") : "CPU-only",
        gpus.length ? (String(data.vram_gb || 0) + " GB VRAM • " + String(rec.gpu_offload || "cpu_only")) : "No discrete GPU detected"
      ));
      grid.appendChild(metric(
        "Disk Free",
        String(disk.free_gb !== undefined ? disk.free_gb : "0") + " GB",
        "of " + String(disk.total_gb !== undefined ? disk.total_gb : "0") + " GB (" + String(disk.path || "/") + ")"
      ));

      const recNote = el(
        "div",
        "cc-meta",
        "Recommended local stack: " + String(rec.llm_model || "local") +
        " (" + String(rec.llm_quant || "Q4_K_M") + ") • STT " +
        String(rec.stt_model || "base") + " • TTS " + String(rec.tts_model || "piper-medium")
      );
      box.replaceChildren(grid, recNote);
    } catch (err) {
      renderError(box, "Hardware profile unavailable", err);
    }
  };

  const switchModelInteractive = async (modelId) => {
    try {
      const token = await requestInteractiveConfirmation({
        action: "model_switch",
        target: modelId,
        title: "Switch Active Local Model",
        summary: "Switch SiOS local brain to '" + modelId + "'. Previous model and all local knowledge stores are preserved.",
      });
      if (!token) {
        showStatus("cc-models-status", "Model switch cancelled.", false);
        return;
      }
      showStatus("cc-models-status", "Switching local model to " + modelId + "...", false);
      const res = await fetchJson("/api/models/switch", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-SiOS-Approval-Token": token,
        },
        body: JSON.stringify({ model: modelId, confirmed: true, approval_token: token }),
      });
      const preserved = res.knowledge_preserved ? "knowledge stores intact" : "knowledge check flagged";
      showStatus(
        "cc-models-status",
        "Switched active local model to " + String(res.active_model || modelId) + " (" + preserved + ").",
        false
      );
      await loadModelsLive();
    } catch (err) {
      showStatus("cc-models-status", "Model switch blocked: " + (err && err.message ? err.message : String(err)), true);
    }
  };

  const loadModelsLive = async () => {
    const box = $("cc-models-list");
    const knowBox = $("cc-models-knowledge-box");
    if (!box) return;
    try {
      const data = await fetchJson("/api/models/live");
      const activeModel = String(data.active_model || "local");
      const activeBadge = $("cc-active-model-badge");
      if (activeBadge) {
        activeBadge.textContent = activeModel;
        activeBadge.className = "badge cc-badge-ok";
      }

      if (knowBox) {
        const kt = data.knowledge_transfer || {};
        const stores = kt.stores || {};
        const cat = data.catalog || {};
        const summary = el(
          "div",
          "cc-meta",
          "Mode: " + String(data.mode || "local").toUpperCase() +
          (data.cloud_models_allowed ? " (cloud allowed)" : " (cloud models hard-blocked)") +
          " • Catalog: " + (cat.verified ? "signed & verified" : "unverified") +
          " • Knowledge stores: " + String(kt.total_items !== undefined ? kt.total_items : 0) +
          " items (" + String(stores.facts || 0) + " facts, " +
          String(stores.learned_recipes || 0) + " recipes, " +
          String(stores.rewind_snapshots || 0) + " Rewind)"
        );
        knowBox.replaceChildren(summary);
      }

      const catalog = (data.catalog && Array.isArray(data.catalog.models)) ? data.catalog.models : [];
      if (!catalog.length) {
        box.replaceChildren(el("p", "cc-empty", "No local models listed in catalog."));
        return;
      }

      const list = el("div", "cc-list");
      catalog.forEach((m) => {
        const mid = String(m.id || "");
        const isActive = Boolean(m.active || mid === activeModel);
        const item = el("div", "cc-list-item");
        const row = el("div", "cc-list-row");
        row.appendChild(el("strong", "", String(m.name || mid)));
        if (isActive) {
          row.appendChild(badge("active", "ok"));
        } else if (m.installed) {
          row.appendChild(badge("installed", "ok"));
        } else if (m.fits) {
          row.appendChild(badge("fits", "ok"));
        } else {
          row.appendChild(badge("heavy", "warn"));
        }
        item.appendChild(row);

        const metaParts = [mid];
        if (m.params_b) metaParts.push(String(m.params_b) + "B");
        if (m.quant) metaParts.push(String(m.quant));
        if (m.license) metaParts.push(String(m.license));
        if (m.fit_score !== undefined) metaParts.push("fit " + String(m.fit_score) + "/100");
        item.appendChild(el("div", "cc-meta", metaParts.join(" • ")));

        const actions = el("div", "cc-actions-row");
        const switchBtn = el("button", isActive ? "mini-btn" : "glass-bar-submit", isActive ? "Active model" : "Switch model");
        switchBtn.type = "button";
        switchBtn.disabled = isActive;
        switchBtn.setAttribute("data-cc-model-switch", mid);
        if (!isActive) {
          switchBtn.addEventListener("click", () => switchModelInteractive(mid));
        }
        actions.appendChild(switchBtn);
        item.appendChild(actions);
        list.appendChild(item);
      });
      box.replaceChildren(list);
    } catch (err) {
      renderError(box, "Model Scout unavailable", err);
    }
  };

  const renderVoiceSettingsState = (data) => {
    const persona = String(data.persona || "male");
    const engineBadge = $("cc-voice-engine-badge");
    if (engineBadge) {
      engineBadge.textContent = String(data.engine || "auto");
      engineBadge.className = data.engine && data.engine !== "off" ? "badge cc-badge-ok" : "badge off";
    }
    document.querySelectorAll(".cc-voice-persona-btn").forEach((btn) => {
      const on = btn.getAttribute("data-cc-voice-persona") === persona;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-pressed", String(on));
    });
    const speedSel = $("cc-voice-speed-select");
    if (speedSel && data.speed !== undefined) {
      const targetVal = String(Number(data.speed));
      if (Array.from(speedSel.options).some((o) => o.value === targetVal)) {
        speedSel.value = targetVal;
      }
    }
    const hfToggle = $("cc-voice-handsfree-toggle");
    if (hfToggle) {
      hfToggle.checked = Boolean(data.hands_free);
    }
    const httToggle = $("cc-voice-htt-toggle");
    if (httToggle && data.global_hold_to_talk_enabled !== undefined) {
      httToggle.checked = Boolean(data.global_hold_to_talk_enabled);
    }
    const httKeySel = $("cc-voice-htt-key-select");
    if (httKeySel && data.global_hold_to_talk_key) {
      const kVal = String(data.global_hold_to_talk_key);
      if (Array.from(httKeySel.options).some((o) => o.value === kVal)) {
        httKeySel.value = kVal;
      }
      httKeySel.disabled = data.global_hold_to_talk_enabled === false;
    }
    const convToggle = $("cc-voice-conversation-toggle");
    if (convToggle) convToggle.checked = Boolean(data.conversation_mode_enabled && data.mic_consent_granted);
    const convHold = $("cc-voice-conversation-hold-toggle");
    if (convHold) convHold.checked = Boolean(data.hold_to_talk_only);
    const convTimeout = $("cc-voice-conversation-timeout");
    if (convTimeout && data.conversation_silence_timeout_s !== undefined) {
      convTimeout.value = String(data.conversation_silence_timeout_s);
    }
    const autoInstall = $("cc-auto-app-install-toggle");
    if (autoInstall) autoInstall.checked = Boolean(data.allow_auto_app_installs);
    const aecToggle = $("cc-voice-aec-toggle");
    if (aecToggle && data.echo_cancel_enabled !== undefined) {
      aecToggle.checked = Boolean(data.echo_cancel_enabled);
    }
    const audioStatusEl = $("cc-voice-audio-status");
    if (audioStatusEl) {
      const aecInfo = data.aec_status || {};
      const micInfo = data.mic_status || {};
      const aecLabel = String(aecInfo.label || (data.echo_cancel_enabled === false ? "Off" : "Auto"));
      const micLabel = String(micInfo.mic_name || micInfo.chosen_mic || "Auto-select on first use");
      const lvlLabel = String(micInfo.level_label || "Not checked yet");
      const msgPart = micInfo.message ? (" — " + String(micInfo.message)) : "";
      audioStatusEl.textContent =
        "Echo cancel: " + aecLabel +
        " • Mic: " + micLabel +
        " • Last levels: " + lvlLabel + msgPart;
    }
    const metaEl = $("cc-voice-meta");
    if (metaEl) {
      const httOn = data.global_hold_to_talk_enabled !== false;
      const httKey = String(data.global_hold_to_talk_key || "RightAlt");
      metaEl.textContent =
        "Voice: " + String(data.voice_id || persona) +
        " • Effective speed: " + String(data.effective_supertonic_speed || data.speed || 1.0) + "x" +
        " • Wake: " + (data.hands_free ? ("ON ('" + String(data.wake_word_phrase || "hey sios") + "')") : "OFF (push-to-talk)") +
        " • Hold-to-talk: " + (httOn ? ("ON (" + httKey + ")") : "OFF");
    }
  };

  const loadVoiceSettings = async () => {
    try {
      const data = await fetchJson("/api/voice/settings");
      renderVoiceSettingsState(data);
    } catch (err) {
      showStatus("cc-voice-status", "Voice settings unavailable: " + (err && err.message ? err.message : String(err)), true);
    }
  };

  const saveVoiceSettings = async (patch) => {
    try {
      showStatus("cc-voice-status", "Saving voice settings...", false);
      const data = await fetchJson("/api/voice/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      });
      renderVoiceSettingsState(data);
      showStatus(
        "cc-voice-status",
        "Saved voice: " + String(data.persona_label || data.persona) + " at " + String(data.speed) + "x (hands-free " + (data.hands_free ? "ON" : "OFF") + ").",
        false
      );
    } catch (err) {
      showStatus("cc-voice-status", "Voice save failed: " + (err && err.message ? err.message : String(err)), true);
    }
  };

  document.querySelectorAll(".cc-voice-persona-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const p = btn.getAttribute("data-cc-voice-persona");
      if (p) saveVoiceSettings({ persona: p });
    });
  });

  const voiceSpeedSelect = $("cc-voice-speed-select");
  if (voiceSpeedSelect) {
    voiceSpeedSelect.addEventListener("change", () => {
      const val = Number(voiceSpeedSelect.value);
      if (Number.isFinite(val)) saveVoiceSettings({ speed: val });
    });
  }

  const voiceHandsFreeToggle = $("cc-voice-handsfree-toggle");
  if (voiceHandsFreeToggle) {
    voiceHandsFreeToggle.addEventListener("change", () => {
      saveVoiceSettings({ hands_free: Boolean(voiceHandsFreeToggle.checked) });
    });
  }

  const voiceHttToggle = $("cc-voice-htt-toggle");
  if (voiceHttToggle) {
    voiceHttToggle.addEventListener("change", () => {
      saveVoiceSettings({ global_hold_to_talk_enabled: Boolean(voiceHttToggle.checked) });
    });
  }

  const voiceHttKeySelect = $("cc-voice-htt-key-select");
  if (voiceHttKeySelect) {
    voiceHttKeySelect.addEventListener("change", () => {
      const val = String(voiceHttKeySelect.value || "");
      if (val) saveVoiceSettings({ global_hold_to_talk_key: val });
    });
  }

  const conversationMic = $("cc-voice-conversation-toggle");
  if (conversationMic) {
    conversationMic.addEventListener("change", () => {
      const allowed = Boolean(conversationMic.checked);
      saveVoiceSettings({ mic_consent_granted: allowed, conversation_mode_enabled: allowed });
    });
  }
  const conversationHold = $("cc-voice-conversation-hold-toggle");
  if (conversationHold) {
    conversationHold.addEventListener("change", () => {
      const hold = Boolean(conversationHold.checked);
      saveVoiceSettings(hold ? { hold_to_talk_only: true } : { hold_to_talk_only: false, conversation_mode_enabled: true });
    });
  }
  const conversationTimeout = $("cc-voice-conversation-timeout");
  if (conversationTimeout) {
    conversationTimeout.addEventListener("change", () => {
      const value = Number(conversationTimeout.value);
      if (!Number.isFinite(value) || value < 5 || value > 300) {
        showStatus("cc-voice-status", "Choose a silence timeout between 5 and 300 seconds.", true);
        return;
      }
      saveVoiceSettings({ conversation_silence_timeout_s: value });
    });
  }
  const autoAppInstall = $("cc-auto-app-install-toggle");
  if (autoAppInstall) {
    autoAppInstall.addEventListener("change", () => {
      saveVoiceSettings({ allow_auto_app_installs: Boolean(autoAppInstall.checked) });
    });
  }
  const voiceAecToggle = $("cc-voice-aec-toggle");
  if (voiceAecToggle) {
    voiceAecToggle.addEventListener("change", () => {
      saveVoiceSettings({ echo_cancel_enabled: Boolean(voiceAecToggle.checked) });
    });
  }

  // --- Tab 8: Encrypted Backups, Phone Pairing QR & Offline Catch-Up ---
  let lastBackupDefaultSource = "";

  const setBoxStatus = (id, msg, isErr) => {
    const box = $(id);
    if (!box) return;
    box.hidden = false;
    box.className = isErr ? "cc-status-msg err" : "cc-status-msg";
    box.textContent = msg;
  };

  const loadBackupStatus = async () => {
    const box = $("cc-backup-status-content");
    const snapsBox = $("cc-backup-snapshots");
    const keyBadge = $("cc-backup-key-badge");
    if (!box) return;
    try {
      const data = await fetchJson("/api/backup/status");
      lastBackupDefaultSource = String(data.default_source_dir || "");
      const srcInput = $("cc-backup-source-input");
      if (srcInput && !srcInput.value && lastBackupDefaultSource) {
        srcInput.placeholder = "Default: " + lastBackupDefaultSource;
      }

      const sk = data.sealed_key || {};
      if (keyBadge) {
        if (sk.sealed) {
          keyBadge.textContent = "KEY SEALED (" + (sk.backend || "sealed") + ")";
          keyBadge.className = "badge cc-badge-ok";
        } else if (sk.plaintext_present) {
          keyBadge.textContent = "PLAINTEXT KEY";
          keyBadge.className = "badge cc-badge-err";
        } else {
          keyBadge.textContent = "READY";
          keyBadge.className = "badge";
        }
      }

      const grid = el("div", "cc-grid");
      const addMetric = (label, value) => {
        const card = el("div", "cc-metric");
        card.appendChild(el("div", "cc-metric-label", label));
        card.appendChild(el("div", "cc-metric-val", value));
        grid.appendChild(card);
      };
      addMetric("Snapshots", String(data.snapshot_count || 0));
      addMetric("Chunks", String(data.chunk_count || 0));
      addMetric("Dedup Stored", formatBytes(data.deduplicated_bytes || 0));
      addMetric("Last Backup", data.last_backup_at ? String(data.last_backup_at) : "Never");

      const meta = el(
        "div",
        "cc-meta",
        "Cipher: " + String(data.cipher || "ChaCha20-Poly1305")
          + (data.last_snapshot_id ? " • Latest: " + String(data.last_snapshot_id) : "")
      );
      box.replaceChildren(grid, meta);

      if (snapsBox) {
        const snaps = Array.isArray(data.snapshots) ? data.snapshots : [];
        if (snaps.length === 0) {
          snapsBox.replaceChildren(el("p", "cc-empty", "No encrypted snapshots yet."));
        } else {
          const list = el("div", "cc-list");
          snaps.slice(0, 6).forEach((s) => {
            const row = el("div", "cc-row");
            const left = el("div", "cc-row-main");
            left.appendChild(el("div", "cc-row-title", String(s.snapshot_id || "")));
            left.appendChild(
              el("div", "cc-row-sub", (s.timestamp || "") + (s.label ? " • " + s.label : ""))
            );
            row.appendChild(left);
            row.appendChild(badge("encrypted", "ok"));
            list.appendChild(row);
          });
          snapsBox.replaceChildren(list);
        }
      }
    } catch (err) {
      renderError(box, "Backup status unavailable", err);
    }
  };

  const runBackupVerify = async () => {
    const btn = $("cc-backup-verify-btn");
    if (btn) btn.disabled = true;
    setBoxStatus("cc-backup-action-status", "Verifying Ed25519 signatures and ChaCha20-Poly1305 chunks...", false);
    try {
      const res = await fetchJson("/api/backup/verify", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      const isErr = !res.empty && !res.verified;
      setBoxStatus("cc-backup-action-status", String(res.message || "Verification complete."), isErr);
    } catch (err) {
      setBoxStatus(
        "cc-backup-action-status",
        "Verify failed: " + (err && err.message ? err.message : String(err)),
        true
      );
    } finally {
      if (btn) btn.disabled = false;
    }
  };

  const runBackupNow = async () => {
    const btn = $("cc-backup-run-btn");
    const srcInput = $("cc-backup-source-input");
    if (!(srcInput && srcInput.value.trim()) && !lastBackupDefaultSource) {
      // Lazy tabs may not have loaded the default source yet; fetch it before asking.
      await loadBackupStatus();
    }
    const chosenSource = (srcInput ? srcInput.value.trim() : "") || lastBackupDefaultSource;
    if (!chosenSource) {
      setBoxStatus("cc-backup-action-status", "No backup source folder available.", true);
      return;
    }
    if (btn) btn.disabled = true;
    try {
      const token = await requestInteractiveConfirmation({
        action: "backup_run",
        target: chosenSource,
        title: "Confirm Encrypted Backup",
        summary: "Create a client-side encrypted ChaCha20-Poly1305 backup snapshot of " + chosenSource + " (secret folders excluded).",
      });
      if (!token) {
        setBoxStatus("cc-backup-action-status", "Backup cancelled.", false);
        return;
      }
      setBoxStatus("cc-backup-action-status", "Running encrypted backup snapshot...", false);
      const res = await fetchJson("/api/backup/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          source_dir: chosenSource,
          confirmed: true,
          approval_token: token,
        }),
      });
      setBoxStatus(
        "cc-backup-action-status",
        String(res.message || ("Backed up snapshot " + (res.snapshot_id || ""))),
        !res.ok
      );
      await loadBackupStatus();
    } catch (err) {
      setBoxStatus(
        "cc-backup-action-status",
        "Backup failed: " + (err && err.message ? err.message : String(err)),
        true
      );
    } finally {
      if (btn) btn.disabled = false;
    }
  };

  const loadPhoneStatus = async () => {
    const metaBox = $("cc-phone-meta");
    const listBox = $("cc-phone-devices-list");
    const e2eeBadge = $("cc-phone-e2ee-badge");
    if (!metaBox || !listBox) return;
    try {
      const data = await fetchJson("/api/phone/status");
      const sk = data.sealed_key || {};
      if (e2eeBadge) {
        e2eeBadge.textContent = sk.sealed ? "E2EE • SEALED" : "E2EE";
        e2eeBadge.className = sk.plaintext_present ? "badge cc-badge-err" : "badge cc-badge-ok";
      }
      metaBox.replaceChildren(
        el(
          "div",
          "cc-meta",
          "Node: " + String(data.pc_node_id || "")
            + " • Active devices: " + String(data.active_count || 0)
            + " • Cipher: " + String((data.e2ee && data.e2ee.cipher) || "X25519 + ChaCha20-Poly1305")
        )
      );

      const devices = Array.isArray(data.devices) ? data.devices : [];
      if (devices.length === 0) {
        listBox.replaceChildren(el("p", "cc-empty", "No paired phones yet. Click Show pairing QR to pair."));
        return;
      }
      const list = el("div", "cc-list");
      devices.forEach((d) => {
        const row = el("div", "cc-row");
        const left = el("div", "cc-row-main");
        left.appendChild(el("div", "cc-row-title", String(d.name || d.device_id || "Phone")));
        left.appendChild(el("div", "cc-row-sub", "ID: " + String(d.device_id || "")));
        row.appendChild(left);
        if (d.revoked) {
          row.appendChild(badge("revoked", "err"));
        } else {
          const revBtn = el("button", "mini-btn", "Revoke");
          revBtn.type = "button";
          revBtn.setAttribute("data-cc-phone-revoke", String(d.device_id || ""));
          revBtn.addEventListener("click", () => revokePhoneDevice(String(d.device_id || "")));
          row.appendChild(revBtn);
        }
        list.appendChild(row);
      });
      listBox.replaceChildren(list);
    } catch (err) {
      renderError(metaBox, "Phone status unavailable", err);
    }
  };

  const generatePhonePairQr = async () => {
    const btn = $("cc-phone-qr-btn");
    const qrBox = $("cc-phone-qr-box");
    const qrImg = $("cc-phone-qr-img");
    const qrMeta = $("cc-phone-qr-meta");
    if (btn) btn.disabled = true;
    setBoxStatus("cc-phone-action-status", "Generating fresh ISO-18004 pairing QR...", false);
    try {
      const res = await fetchJson("/api/phone/pair-qr", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ lan_url: window.location.origin }),
      });
      if (qrImg && res.qr_svg_b64) {
        qrImg.src = "data:image/svg+xml;base64," + String(res.qr_svg_b64);
      }
      if (qrMeta) {
        qrMeta.replaceChildren(
          el("span", "cc-code-pill", String(res.short_code || "")),
          el("div", "", "Expires: " + String(res.expires_at || "")),
          el("div", "", String(res.pair_url || ""))
        );
      }
      if (qrBox) qrBox.hidden = false;
      setBoxStatus("cc-phone-action-status", "Pairing QR ready (ISO/IEC 18004). Scan with SiOS Phone Companion.", false);
    } catch (err) {
      setBoxStatus(
        "cc-phone-action-status",
        "QR generation failed: " + (err && err.message ? err.message : String(err)),
        true
      );
    } finally {
      if (btn) btn.disabled = false;
    }
  };

  const revokePhoneDevice = async (deviceId) => {
    if (!deviceId) return;
    try {
      const token = await requestInteractiveConfirmation({
        action: "phone_revoke",
        target: deviceId,
        title: "Revoke Paired Phone",
        summary: "Immediately revoke E2EE session access for paired device '" + deviceId + "'.",
      });
      if (!token) {
        setBoxStatus("cc-phone-action-status", "Revocation cancelled.", false);
        return;
      }
      const res = await fetchJson("/api/phone/device/" + encodeURIComponent(deviceId), {
        method: "DELETE",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirmed: true, approval_token: token }),
      });
      setBoxStatus("cc-phone-action-status", String(res.message || ("Revoked " + deviceId)), false);
      await loadPhoneStatus();
    } catch (err) {
      setBoxStatus(
        "cc-phone-action-status",
        "Revoke failed: " + (err && err.message ? err.message : String(err)),
        true
      );
    }
  };

  const loadOfflineQueue = async () => {
    const metaBox = $("cc-offline-meta");
    const listBox = $("cc-offline-queue-list");
    const modeBadge = $("cc-offline-mode-badge");
    const syncBtn = $("cc-offline-sync-btn");
    if (!metaBox || !listBox) return;
    try {
      const data = await fetchJson("/api/offline/queue");
      const mode = String(data.mode || "local").toLowerCase();
      const allowed = Boolean(data.sync_allowed);
      if (modeBadge) {
        modeBadge.textContent = mode.toUpperCase() + (allowed ? "" : " • BLOCKED");
        modeBadge.className = allowed ? "badge cc-badge-ok" : "badge cc-badge-warn";
      }
      if (syncBtn) {
        syncBtn.disabled = !allowed;
        syncBtn.title = allowed
          ? "Drain eligible offline catch-up items"
          : "Blocked in Local mode — switch to Connected mode to sync";
      }
      const lag = Number(data.sync_lag_seconds || 0);
      metaBox.replaceChildren(
        el(
          "div",
          "cc-meta",
          "Pending: " + String(data.pending_count || 0)
            + " • Sync lag: " + lag.toFixed(0) + "s"
            + " • Budget left: " + String(data.remaining_budget_mb ?? 0) + " MB"
            + (allowed ? "" : " • Outbound catch-up blocked in Local mode")
        )
      );
      const items = Array.isArray(data.items) ? data.items : [];
      if (items.length === 0) {
        listBox.replaceChildren(el("p", "cc-empty", "Offline catch-up queue is empty."));
        return;
      }
      const list = el("div", "cc-list");
      items.slice(0, 12).forEach((item) => {
        const row = el("div", "cc-row");
        const left = el("div", "cc-row-main");
        left.appendChild(el("div", "cc-row-title", String(item.prompt || item.task_id || "")));
        left.appendChild(
          el("div", "cc-row-sub", String(item.priority || "user_goal") + " • ~" + String(item.estimated_mb ?? 0) + " MB")
        );
        row.appendChild(left);
        const st = String(item.status || "pending");
        row.appendChild(badge(st, st === "done" ? "ok" : (st === "queued" || st === "pending" || st === "deferred_budget") ? "warn" : "off"));
        list.appendChild(row);
      });
      listBox.replaceChildren(list);
    } catch (err) {
      renderError(metaBox, "Offline queue unavailable", err);
    }
  };

  const runOfflineCatchup = async () => {
    const btn = $("cc-offline-sync-btn");
    if (btn) btn.disabled = true;
    try {
      const token = await requestInteractiveConfirmation({
        action: "offline_sync",
        target: "offline_queue",
        title: "Confirm Offline Catch-Up Sync",
        summary: "Drain eligible queued tasks in Connected mode within your weekly data budget.",
      });
      if (!token) {
        setBoxStatus("cc-offline-action-status", "Catch-up cancelled.", false);
        return;
      }
      setBoxStatus("cc-offline-action-status", "Running offline catch-up...", false);
      const res = await fetchJson("/api/offline/sync", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirmed: true, approval_token: token }),
      });
      setBoxStatus("cc-offline-action-status", String(res.summary || "Catch-up complete."), !res.ok);
      await loadOfflineQueue();
    } catch (err) {
      setBoxStatus(
        "cc-offline-action-status",
        "Catch-up blocked: " + (err && err.message ? err.message : String(err)),
        true
      );
    } finally {
      await loadOfflineQueue();
    }
  };

  const backupVerifyBtn = $("cc-backup-verify-btn");
  if (backupVerifyBtn) backupVerifyBtn.addEventListener("click", runBackupVerify);
  const backupRunBtn = $("cc-backup-run-btn");
  if (backupRunBtn) backupRunBtn.addEventListener("click", runBackupNow);
  const phoneQrBtn = $("cc-phone-qr-btn");
  if (phoneQrBtn) phoneQrBtn.addEventListener("click", generatePhonePairQr);
  const offlineSyncBtn = $("cc-offline-sync-btn");
  if (offlineSyncBtn) offlineSyncBtn.addEventListener("click", runOfflineCatchup);

  // --- Tab 9: Memory & Habits ---
  const renderMemoryItems = (items) => {
    const box = $("cc-memory-items-list");
    if (!box) return;
    const list = Array.isArray(items) ? items : [];
    if (!list.length) {
      box.replaceChildren(el("p", "cc-empty", "No matching adaptive memory items."));
      return;
    }
    const ul = el("ul", "cc-list");
    list.forEach((item) => {
      const li = el("li", "cc-list-item");
      const row = el("div", "cc-list-row");
      const left = el("div", "");
      left.appendChild(el("strong", "", String(item.title || item.key || item.id || "item")));
      left.appendChild(document.createTextNode(" "));
      left.appendChild(badge(String(item.kind || "fact"), "ok"));
      row.appendChild(left);

      const forgetBtn = el("button", "mini-btn", "Forget");
      forgetBtn.type = "button";
      forgetBtn.setAttribute("data-memory-forget-id", String(item.id || ""));
      forgetBtn.addEventListener("click", async () => {
        const statusEl = $("cc-memory-action-status");
        try {
          const tok = await requestTwoStepApproval({
            action: "memory_delete",
            target: String(item.id || ""),
            title: "Forget Memory Item",
            summary: "Remove '" + String(item.title || item.id) + "' from local adaptive memory (a Rewind checkpoint will be created first).",
          });
          if (!tok) return;
          const res = await fetchJson("/api/memory/item/" + encodeURIComponent(String(item.id || "")), {
            method: "DELETE",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ confirmed: true, approval_token: tok }),
          });
          if (statusEl) {
            statusEl.hidden = false;
            statusEl.className = "cc-status-msg";
            statusEl.textContent = "Forgot item " + String(res.item_id || item.id)
              + (res.rewind_snapshot_id ? " • Rewind " + String(res.rewind_snapshot_id) : "");
          }
          await loadMemoryLive();
        } catch (err) {
          if (statusEl) {
            statusEl.hidden = false;
            statusEl.className = "cc-status-msg err";
            statusEl.textContent = "Forget failed: " + (err && err.message ? err.message : String(err));
          }
        }
      });
      row.appendChild(forgetBtn);
      li.appendChild(row);
      li.appendChild(el("div", "cc-meta", String(item.content || "")));
      ul.appendChild(li);
    });
    box.replaceChildren(ul);
  };

  const loadMemoryLive = async () => {
    const metricsBox = $("cc-memory-metrics");
    const habitsBox = $("cc-memory-habits-list");
    const transferBox = $("cc-memory-transfer-meta");
    if (!metricsBox) return;
    try {
      const data = await fetchJson("/api/memory/live");
      const stats = data.stats || {};
      const byKind = stats.by_kind || {};
      const habits = Array.isArray(data.habits) ? data.habits : [];
      const kt = data.knowledge_transfer || {};
      const keyStatus = kt.key_status || {};

      const grid = el("div", "cc-metrics-grid");
      grid.appendChild(metric("Memory Items", String(stats.total_items || 0), (byKind.preference || 0) + " prefs • " + (byKind.workflow || 0) + " workflows"));
      grid.appendChild(metric("Usage Events", String(stats.total_events || 0), "100% local SQLite FTS5"));
      grid.appendChild(metric("Detected Habits", String(habits.length), "Requires approval"));
      metricsBox.replaceChildren(grid);

      renderMemoryItems(data.items || []);

      const habitsBadge = $("cc-memory-habits-badge");
      if (habitsBadge) {
        habitsBadge.textContent = habits.length + (habits.length === 1 ? " habit" : " habits");
        habitsBadge.className = habits.length ? "badge cc-badge-ok" : "badge off";
      }
      if (habitsBox) {
        if (!habits.length) {
          habitsBox.replaceChildren(el("p", "cc-empty", "No repeated habits detected yet."));
        } else {
          const ul = el("ul", "cc-list");
          habits.forEach((h) => {
            const li = el("li", "cc-list-item");
            const row = el("div", "cc-list-row");
            row.appendChild(el("strong", "", String(h.title || "Habit")));
            row.appendChild(badge(String(h.occurrences || 0) + "x • " + Math.round(Number(h.confidence || 0) * 100) + "%", "ok"));
            li.appendChild(row);
            li.appendChild(el("div", "cc-meta", String(h.explanation || "")));
            li.appendChild(el("div", "cc-meta", "Suggestion: " + String(h.suggestion || "")));
            ul.appendChild(li);
          });
          habitsBox.replaceChildren(ul);
        }
      }

      if (transferBox) {
        const wrap = el("div", "");
        wrap.appendChild(el("div", "cc-meta", "Signing key: " + String(keyStatus.backend || "sealed") + (keyStatus.sealed ? " (sealed)" : " (ready on first export)")));
        if (kt.last_bundle) {
          const lb = kt.last_bundle;
          wrap.appendChild(el("div", "cc-meta", "Latest bundle: " + String(lb.filename || "") + " • sha256 " + String(lb.content_sha256 || "").slice(0, 16) + "... (" + (lb.verified ? "verified" : "unverified") + ")"));
        } else {
          wrap.appendChild(el("div", "cc-meta", "No signed bundles exported yet. Export creates an Ed25519-signed model-agnostic bundle."));
        }
        transferBox.replaceChildren(wrap);
      }
    } catch (err) {
      renderError(metricsBox, "Adaptive memory", err);
    }
  };

  const renderSelfImproveHistory = (items) => {
    const box = $("cc-si-history-list");
    if (!box) return;
    if (!Array.isArray(items) || items.length === 0) {
      box.replaceChildren(el("div", "cc-empty", "No self-improvement cycles recorded yet."));
      return;
    }
    const ul = el("ul", "cc-list");
    items.slice(0, 12).forEach((entry) => {
      const li = el("li", "cc-row");
      const left = el("div");
      left.appendChild(el("div", "cc-row-title", String(entry.title || entry.id || "Improvement")));
      const detail = [
        entry.what_changed || entry.reason || "",
        entry.timestamp ? shortTs(entry.timestamp) : "",
      ].filter(Boolean).join(" · ");
      if (detail) left.appendChild(el("div", "cc-row-sub", detail));
      const dec = String(entry.decision || "unknown");
      const tone = dec === "applied" ? "ok" : (dec === "rolled_back" || dec === "deferred" ? "warn" : "err");
      li.appendChild(left);
      li.appendChild(badge(dec, tone));
      ul.appendChild(li);
    });
    box.replaceChildren(ul);
  };

  const loadSelfImproveLive = async () => {
    const metricsBox = $("cc-si-metrics");
    if (!metricsBox) return;
    try {
      const data = await fetchJson("/api/self-improve/live");
      const s = data.settings || {};
      const sb = data.sandbox || {};
      const cd = data.cooldown || {};
      metricsBox.replaceChildren(
        metric("Lab Status", data.active ? "Active" : "Paused", "Mode: " + String(data.mode || "local")),
        metric("Sandbox", sb.available ? "bwrap ready" : "bwrap missing", "Fail-closed isolation"),
        metric("Cooldown", cd.allowed ? "Ready" : "Cooling", String(cd.max_cycles_per_hour || 4) + "/hr max"),
        metric("Rollback", data.rollback_ready ? "Ready" : "None applied", String(data.history_count || 0) + " ledger entries")
      );
      const pausedEl = $("cc-si-paused-toggle");
      if (pausedEl) pausedEl.checked = Boolean(s.paused);
      const appEl = $("cc-si-approval-toggle");
      if (appEl) appEl.checked = Boolean(s.approval_required);
      const antsEl = $("cc-si-ants-toggle");
      if (antsEl) antsEl.checked = Boolean(s.share_via_ants);
      renderSelfImproveHistory(data.history || []);
    } catch (err) {
      renderError(metricsBox, "Self-Improvement Lab", err);
    }
  };

  const loadUpdatesStatus = async () => {
    const metricsBox = $("cc-upd-metrics");
    if (!metricsBox) return;
    try {
      const data = await fetchJson("/api/updates/status");
      const trust = data.ed25519_trust || {};
      const staged = data.staged || {};
      const rb = data.rollback || {};
      metricsBox.replaceChildren(
        metric("Version", String(data.current_version || "unknown"), "Mode: " + String(data.mode || "local")),
        metric("Ed25519 Trust", trust.ready ? ("Root v" + String(trust.version || 1)) : "No root anchored", String(trust.keys_count || 0) + " key(s)"),
        metric("Staged Bundles", String(staged.count || 0), data.network_fetch_allowed ? "Connected mode" : "Local mode (offline)"),
        metric("Rollback", rb.rewind_ready ? "Rewind + A/B" : "Unavailable", String(rb.rewind_snapshots || 0) + " snapshot(s)")
      );
    } catch (err) {
      renderError(metricsBox, "Safe Signed Updates", err);
    }
  };

  const loadHelperStatus = async () => {
    const metricsBox = $("cc-helper-metrics");
    if (!metricsBox) return;
    try {
      const data = await fetchJson("/api/helper/status");
      const priv = data.privacy || {};
      metricsBox.replaceChildren(
        metric("Helper", data.enabled ? "Enabled" : "Disabled", "Opt-in manual mode"),
        metric("Privacy", priv.in_memory_only ? "In-memory only" : "Local", "0 cloud bytes"),
        metric("Sensitive Guard", priv.sensitive_windows_redacted ? "Redacted" : "Active", "Passwords excluded"),
        metric("Assists", String(data.accepted_total || 0), String(data.declined_total || 0) + " declined")
      );
      const toggleEl = $("cc-helper-enabled-toggle");
      if (toggleEl) toggleEl.checked = Boolean(data.enabled);
    } catch (err) {
      renderError(metricsBox, "Manual-Mode Helper", err);
    }
  };

  const renderGameCheckResult = (data) => {
    const box = $("cc-games-check-result");
    if (!box) return;
    box.hidden = false;
    const nodes = [];
    const titleText = data.known
      ? String(data.name || data.query || "Game") + " — ProtonDB: " + String(data.protondb_tier || "unknown").toUpperCase()
      : String(data.query || "Unknown title") + " — Not in local ProtonDB dataset";
    nodes.push(el("strong", "", titleText));

    const ac = data.anti_cheat || {};
    const acSummary = ac.blocked
      ? "Anti-Cheat: BLOCKED (" + String(ac.anti_cheat_name || ac.anti_cheat || "kernel") + ")"
      : "Anti-Cheat: " + String(ac.anti_cheat_name || ac.anti_cheat || "none");
    nodes.push(el("div", "cc-meta", acSummary));

    if (data.compat_layer && data.compat_layer.proton_version) {
      nodes.push(
        el(
          "div",
          "cc-meta",
          "Runner: " + String(data.compat_layer.proton_version) + (data.recipe && data.recipe.launch_args ? " • Flags: " + String(data.recipe.launch_args) : "")
        )
      );
    }

    const plan = Array.isArray(data.dry_run_plan) ? data.dry_run_plan : [];
    for (const step of plan) {
      nodes.push(el("div", "cc-meta", "• " + String(step)));
    }
    box.replaceChildren(...nodes);
  };

  const loadGamesLive = async () => {
    const grid = $("cc-games-metrics");
    const list = $("cc-games-recipes");
    if (!grid) return;
    try {
      const data = await fetchJson("/api/games/live");
      const rt = data.runtimes || {};
      const ds = data.dataset || {};
      const gpu = data.gpu || {};
      const storeVal =
        Number(data.installed_store_count || 0) > 0
          ? (data.installed_stores || []).join(", ")
          : "None installed (on-demand)";
      grid.replaceChildren(
        metric("Proton / Wine", rt.proton_installed ? "Proton ready" : (rt.wine_installed ? "Wine installed" : "On-demand"), rt.vulkan_ready ? "Vulkan ready" : "No Vulkan ICD"),
        metric("Game Stores", storeVal, data.stores_never_preinstalled ? "Never pre-installed" : "Check policy"),
        metric("ProtonDB Dataset", ds.verified ? "Verified" : "Unverified", String(ds.entry_count || 0) + " titles • " + String(ds.mode || "local")),
        metric("GPU & Drivers", String(gpu.name || "None detected"), gpu.driver_ok ? "Driver OK" : String(gpu.driver_detail || "Headless / CPU"))
      );
      if (list) {
        const recipes = Array.isArray(data.recipes) ? data.recipes.slice(0, 6) : [];
        if (!recipes.length) {
          list.replaceChildren(el("div", "cc-empty", "No per-game recipes loaded."));
        } else {
          const items = recipes.map((r) => {
            const row = el("div", "cc-item");
            const left = el("div");
            left.appendChild(el("div", "cc-item-title", String(r.name || r.slug || "Game")));
            left.appendChild(
              el(
                "div",
                "cc-meta",
                "Runner: " + String(r.preferred_proton || "Proton Experimental") +
                  (r.protondb_tier ? " • Tier: " + String(r.protondb_tier).toUpperCase() : "") +
                  (r.anti_cheat && r.anti_cheat !== "none" ? " • AC: " + String(r.anti_cheat) : "")
              )
            );
            const badge = el("span", "badge " + (r.linux_supported === false ? "off" : "on"), r.linux_supported === false ? "Blocked" : String(r.protondb_tier || "Recipe"));
            row.appendChild(left);
            row.appendChild(badge);
            return row;
          });
          list.replaceChildren(...items);
        }
      }
    } catch (err) {
      grid.replaceChildren(el("div", "cc-empty", "Games hub unavailable: " + String(err.message || err)));
    }
  };

  const loadPeripheralsStatus = async () => {
    const grid = $("cc-periph-metrics");
    const list = $("cc-periph-list");
    if (!grid) return;
    try {
      const data = await fetchJson("/api/peripherals/status");
      const audio = data.audio || {};
      const input = data.input || {};
      const displays = data.displays || {};
      const usb = data.usb || {};
      const printers = data.printers || {};
      const bt = data.bluetooth || {};
      grid.replaceChildren(
        metric("Displays", String(displays.count || 0), data.headless ? "Headless mode" : "Connected"),
        metric("Audio & Capture", String(audio.card_count || 0) + " cards", String((audio.mics || []).length) + " mics • " + String((audio.cameras || []).length) + " cams"),
        metric("Input & USB", String(input.count || 0) + " input", String(usb.count || 0) + " USB devices"),
        metric("Printers & BT", String(printers.count || 0) + " printers", bt.adapter_present ? String(bt.device_count || 0) + " BT devices" : "No BT adapter")
      );
      if (list) {
        const rows = [];
        for (const d of (displays.connected || []).slice(0, 3)) {
          rows.push({ title: String(d.name || "Display"), meta: "Display • " + String(d.status || "connected") });
        }
        for (const c of (audio.cards || []).slice(0, 3)) {
          rows.push({ title: String(c.description || c.id || "Audio Card"), meta: "ALSA card #" + String(c.index || "0") });
        }
        for (const u of (usb.devices || []).slice(0, 4)) {
          rows.push({ title: String(u.product || u.bus_id || "USB Device"), meta: "USB " + String(u.vendor_id || "") + ":" + String(u.product_id || "") });
        }
        if (!rows.length) {
          list.replaceChildren(el("div", "cc-empty", "No external peripherals detected (headless / minimal Linux environment)."));
        } else {
          list.replaceChildren(
            ...rows.map((r) => {
              const row = el("div", "cc-item");
              const left = el("div");
              left.appendChild(el("div", "cc-item-title", r.title));
              left.appendChild(el("div", "cc-meta", r.meta));
              row.appendChild(left);
              return row;
            })
          );
        }
      }
    } catch (err) {
      grid.replaceChildren(el("div", "cc-empty", "Peripherals probe unavailable: " + String(err.message || err)));
    }
  };

  const loadClipboardStatus = async () => {
    const grid = $("cc-clip-metrics");
    const list = $("cc-clip-list");
    if (!grid) return;
    try {
      const data = await fetchJson("/api/clipboard/status");
      const st = data.stats || {};
      grid.replaceChildren(
        metric("Stored Entries", String(st.item_count || 0), String(st.pinned_count || 0) + " pinned"),
        metric("Secrets Blocked", String(st.secrets_skipped_count || 0), "Never stored or exposed"),
        metric("Storage", st.sealed ? "Sealed local" : "Local only", "Cloud egress: 0 B")
      );
      if (list) {
        const items = Array.isArray(data.items) ? data.items : [];
        if (!items.length) {
          list.replaceChildren(el("div", "cc-empty", "Clipboard history is empty."));
        } else {
          list.replaceChildren(
            ...items.slice(0, 10).map((it) => {
              const row = el("div", "cc-item");
              const left = el("div");
              left.appendChild(el("div", "cc-item-title", String(it.preview || "")));
              left.appendChild(
                el(
                  "div",
                  "cc-meta",
                  String(it.kind || "text") +
                    (it.source_app ? " • " + String(it.source_app) : "") +
                    " • " + String(it.char_count || 0) + " chars" +
                    (it.pinned ? " • Pinned" : "")
                )
              );
              const badge = el("span", "badge " + (it.redacted ? "off" : "on"), it.redacted ? "Redacted" : "Safe");
              row.appendChild(left);
              row.appendChild(badge);
              return row;
            })
          );
        }
      }
    } catch (err) {
      grid.replaceChildren(el("div", "cc-empty", "Clipboard status unavailable: " + String(err.message || err)));
    }
  };

  // --- Resource Comfort & Autopilot (Health tab, ADR 0093) ---
  const fmtBytes = (n) => {
    if (typeof n !== "number" || !isFinite(n)) return "n/a";
    let v = n;
    const units = ["B", "KB", "MB", "GB", "TB"];
    let i = 0;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
    return (i === 0 ? String(Math.round(v)) : v.toFixed(1)) + " " + units[i];
  };
  const naOr = (v, suffix) => (v === null || v === undefined ? "n/a" : String(v) + (suffix || ""));

  const renderComfort = (data) => {
    const box = $("cc-comfort-content");
    const sn = data.sensors || {};
    const disk = sn.disk || {};
    if (box) {
      const grid = el("div", "cc-metrics-grid");
      grid.appendChild(metric("CPU", naOr(sn.cpu_percent, "%"), "load " + naOr(sn.cpu_load_1m) + " / " + naOr(sn.cpu_cores) + " cores"));
      grid.appendChild(metric("RAM", naOr(sn.ram_used_percent, "%"), naOr(sn.ram_used_mb) + " of " + naOr(sn.ram_total_mb) + " MB used"));
      grid.appendChild(metric("RAM pressure", naOr(sn.ram_pressure, "%"), ""));
      grid.appendChild(metric("Disk free", fmtBytes(disk.free_bytes), "of " + fmtBytes(disk.total_bytes)));
      grid.appendChild(metric("Temperature", naOr(sn.temperature_c, " °C"), sn.temperature_c === null || sn.temperature_c === undefined ? "no thermal sensor" : ""));
      grid.appendChild(metric("Battery", naOr(sn.battery_percent, "%"), sn.on_battery === null || sn.on_battery === undefined ? "no battery" : (sn.on_battery ? "on battery" : "plugged in")));
      box.replaceChildren(grid);
    }
    const preset = String(data.preset || "balanced");
    const badgeEl = $("cc-comfort-preset-badge");
    if (badgeEl) badgeEl.textContent = preset;
    document.querySelectorAll(".cc-comfort-preset-btn").forEach((b) => {
      const on = b.getAttribute("data-comfort-preset") === preset;
      b.setAttribute("aria-pressed", String(on));
      b.classList.toggle("active", on);
    });
    const bud = $("cc-comfort-budget");
    const b = data.budget || {};
    if (bud) bud.replaceChildren(el("p", "cc-meta", "AI compute budget (" + preset + "): " + String(b.description || "")));
    const hwBox = $("cc-comfort-hw");
    const hw = data.hardware_autopilot || {};
    if (hwBox) {
      const lines = [el("p", "cc-meta", "Hardware Autopilot: " + String(hw.summary || "unavailable"))];
      (Array.isArray(hw.gpus) ? hw.gpus : []).forEach((g) => lines.push(el("div", "cc-meta", "GPU: " + String(g))));
      hwBox.replaceChildren(...lines);
    }
  };

  const loadComfortLive = async () => {
    const box = $("cc-comfort-content");
    if (!box) return;
    try {
      renderComfort(await fetchJson("/api/comfort/live"));
    } catch (err) {
      renderError(box, "Resource comfort unavailable", err);
    }
  };

  const setComfortPreset = async (preset) => {
    try {
      const data = await fetchJson("/api/comfort/budget", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ preset }),
      });
      renderComfort(data);
      setBoxStatus("cc-comfort-action-status", "AI budget preset set to " + String(data.preset || preset) + ".", false);
    } catch (err) {
      setBoxStatus("cc-comfort-action-status", "Could not change preset: " + (err && err.message ? err.message : String(err)), true);
    }
  };

  document.querySelectorAll(".cc-comfort-preset-btn").forEach((b) => {
    b.addEventListener("click", () => setComfortPreset(String(b.getAttribute("data-comfort-preset") || "")));
  });

  // --- Optional Old-OS Import (Backup & Phone tab, ADR 0093) ---
  const importCategories = () => Array.from(document.querySelectorAll(".cc-import-cat"))
    .filter((c) => c.checked)
    .map((c) => String(c.value));

  const importSource = () => {
    const input = $("cc-import-source-input");
    return input ? input.value.trim() : "";
  };

  const loadImportLive = async () => {
    const box = $("cc-import-sources");
    if (!box) return;
    try {
      const data = await fetchJson("/api/import/live");
      const mounted = Array.isArray(data.mounted_sources) ? data.mounted_sources : [];
      const detected = Array.isArray(data.detected) ? data.detected : [];
      const nodes = [];
      if (!mounted.length) {
        nodes.push(el("p", "cc-empty", "No other OS partitions mounted — import is always optional"));
      }
      detected.forEach((d) => {
        const row = el("div", "cc-item");
        const left = el("div");
        left.appendChild(el("div", "cc-item-title", String(d.os_label || "Old OS") + " (" + String(d.fstype || "") + ")"));
        left.appendChild(el("div", "cc-meta", String(d.device || "") + " • " + fmtBytes(d.size_bytes) + (d.mounted ? " • mounted at " + String(d.mountpoint) : " • not mounted")));
        row.appendChild(left);
        if (d.mounted) {
          const use = el("button", "mini-btn", "Use");
          use.type = "button";
          use.addEventListener("click", () => {
            const input = $("cc-import-source-input");
            if (input) input.value = String(d.mountpoint || "");
          });
          row.appendChild(use);
        } else {
          row.appendChild(badge("not mounted", "warn"));
        }
        nodes.push(row);
      });
      box.replaceChildren(...nodes);
      const rec = $("cc-import-receipts");
      const receipts = Array.isArray(data.receipts) ? data.receipts : [];
      if (rec) {
        if (!receipts.length) {
          rec.replaceChildren(el("p", "cc-empty", "No previous imports."));
        } else {
          rec.replaceChildren(...receipts.map((r) => el(
            "div",
            "cc-meta",
            shortTs(r.at) + " • copied " + String(r.copied_count || 0) + " file(s) from " + String(r.source_root || "")
          )));
        }
      }
    } catch (err) {
      renderError(box, "Old-OS import status unavailable", err);
    }
  };

  const previewImport = async () => {
    const src = importSource();
    const cats = importCategories();
    const out = $("cc-import-preview");
    if (!src) {
      setBoxStatus("cc-import-action-status", "Enter the folder path of the old OS or mounted folder first.", true);
      return null;
    }
    if (!cats.length) {
      setBoxStatus("cc-import-action-status", "Select at least one category.", true);
      return null;
    }
    try {
      const data = await fetchJson("/api/import/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ source_root: src, categories: cats }),
      });
      if (out) {
        const nodes = [el("p", "cc-meta", "Preview (read-only): " + String(data.file_count || 0) + " file(s), "
          + fmtBytes(data.total_bytes) + ", " + String(data.bookmark_count || 0) + " bookmark(s).")];
        (Array.isArray(data.sample_paths) ? data.sample_paths : []).forEach((pth) => nodes.push(el("div", "cc-meta", String(pth))));
        const skipped = Array.isArray(data.skipped_sensitive) ? data.skipped_sensitive : [];
        if (skipped.length) {
          nodes.push(el("p", "cc-meta", "Never copied (secrets / symlinks): " + String(data.skipped_sensitive_count || skipped.length)));
          skipped.forEach((sk) => nodes.push(el("div", "cc-meta", String(sk.path || "") + " — " + String(sk.reason || ""))));
        }
        out.replaceChildren(...nodes);
      }
      setBoxStatus("cc-import-action-status", "Preview ready. Nothing was copied.", false);
      return data;
    } catch (err) {
      setBoxStatus("cc-import-action-status", "Preview failed: " + (err && err.message ? err.message : String(err)), true);
      return null;
    }
  };

  const runImportCopy = async () => {
    const btn = $("cc-import-run-btn");
    const preview = await previewImport();
    if (!preview) return;
    if (btn) btn.disabled = true;
    try {
      const token = await requestInteractiveConfirmation({
        action: "import_run",
        target: String(preview.confirm_target || ""),
        title: "Confirm Copy-Only Import",
        summary: "Copy " + String(preview.file_count || 0) + " file(s) (" + fmtBytes(preview.total_bytes)
          + ") from " + String(preview.source_root || "") + " into SiOS. The source is never modified.",
      });
      if (!token) {
        setBoxStatus("cc-import-action-status", "Import cancelled. Nothing was copied.", false);
        return;
      }
      const res = await fetchJson("/api/import/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          source_root: String(preview.source_root || ""),
          categories: preview.categories || importCategories(),
          confirmed: true,
          approval_token: token,
        }),
      });
      setBoxStatus("cc-import-action-status", String(res.message || "Import complete."), !res.ok);
      await loadImportLive();
    } catch (err) {
      setBoxStatus("cc-import-action-status", "Import failed: " + (err && err.message ? err.message : String(err)), true);
    } finally {
      if (btn) btn.disabled = false;
    }
  };

  const importPreviewBtn = $("cc-import-preview-btn");
  if (importPreviewBtn) importPreviewBtn.addEventListener("click", previewImport);
  const importRunBtn = $("cc-import-run-btn");
  if (importRunBtn) importRunBtn.addEventListener("click", runImportCopy);


  // --- What SiOS Learned (Memory & Habits tab, ADR 0094) ---
  const personalAction = async (url, body, okMsg) => {
    try {
      const res = await fetchJson(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      renderPersonal(res);
      setBoxStatus("cc-personal-action-status", String(res.message || okMsg), false);
      return res;
    } catch (err) {
      setBoxStatus("cc-personal-action-status", "Action failed: " + (err && err.message ? err.message : String(err)), true);
      return null;
    }
  };

  const personalRoutineRow = (key, label, meta) => {
    const row = el("div", "cc-item");
    row.setAttribute("data-personal-key", key);
    const left = el("div");
    left.appendChild(el("div", "cc-item-title", label || key));
    if (meta) left.appendChild(el("div", "cc-meta", meta));
    row.appendChild(left);
    const actions = el("div", "cc-actions-row");
    const forget = el("button", "mini-btn", "Forget");
    forget.type = "button";
    forget.setAttribute("data-personal-forget", key);
    forget.addEventListener("click", () => personalAction("/api/personal/forget", { mode: "forget", key }, "Forgot."));
    const dont = el("button", "mini-btn", "Don't Learn");
    dont.type = "button";
    dont.setAttribute("data-personal-dont-learn", key);
    dont.addEventListener("click", () => personalAction("/api/personal/forget", { mode: "dont_learn", key }, "Will not learn."));
    actions.appendChild(forget);
    actions.appendChild(dont);
    row.appendChild(actions);
    return row;
  };

  const renderPersonal = (data) => {
    const st = data.settings || {};
    const on = Boolean(st.enabled) && !st.paused;
    const badgeEl = $("cc-personal-badge");
    if (badgeEl) {
      badgeEl.textContent = on ? "learning on" : (st.paused ? "paused" : "learning off");
      badgeEl.className = on ? "badge cc-badge-ok" : "badge off";
    }
    const toggle = $("cc-personal-enabled-toggle");
    if (toggle) toggle.checked = Boolean(st.enabled);
    const routines = Array.isArray(data.routines) ? data.routines : [];
    const shortcuts = Array.isArray(data.shortcuts) ? data.shortcuts : [];
    const summary = $("cc-personal-summary");
    if (summary) {
      const pre = data.prewarm || {};
      summary.replaceChildren(
        el("p", "cc-meta", "100% local. " + String(routines.length) + " learned routine(s), "
          + String(shortcuts.length) + " shortcut(s). Learning is " + (on ? "on" : "off") + "."),
        el("p", "cc-meta", "Pre-warm plan: " + String(pre.reason || "none"))
      );
    }
    const rBox = $("cc-personal-routines");
    if (rBox) {
      if (!routines.length) {
        rBox.replaceChildren(el("p", "cc-empty", "No routines learned yet."));
      } else {
        rBox.replaceChildren(...routines.map((r) => personalRoutineRow(
          String(r.key || ""),
          String(r.label || r.key || ""),
          String(r.time_bucket || "") + " • seen " + String(r.count || 0) + "x • confidence "
            + Math.round(Number(r.confidence || 0) * 100) + "%"
        )));
      }
    }
    const sBox = $("cc-personal-suggestions");
    if (sBox) {
      const sugs = (Array.isArray(data.suggestions) ? data.suggestions : []).filter((x) => x && x.kind !== "gentle_intro");
      const nodes = [el("p", "cc-meta", "Suggestions")];
      if (!sugs.length) nodes.push(el("p", "cc-empty", "No suggestions right now."));
      sugs.forEach((x) => nodes.push(personalRoutineRow(String(x.key || ""), String(x.title || ""), String(x.why || ""))));
      sBox.replaceChildren(...nodes);
    }
    const scBox = $("cc-personal-shortcuts");
    const scBadge = $("cc-personal-shortcuts-badge");
    if (scBadge) scBadge.textContent = String(shortcuts.length);
    if (scBox) {
      if (!shortcuts.length) {
        scBox.replaceChildren(el("p", "cc-empty", "No personal shortcuts bound yet."));
      } else {
        scBox.replaceChildren(...shortcuts.map((sc) => {
          const row = el("div", "cc-item");
          const left = el("div");
          left.appendChild(el("div", "cc-item-title", "'" + String(sc.phrase || "") + "'"));
          left.appendChild(el("div", "cc-meta", "→ " + String(sc.label || sc.routine_key || "") + " (" + String(sc.routine_key || "") + ")"));
          row.appendChild(left);
          return row;
        }));
      }
    }
  };

  const loadPersonalLive = async () => {
    const box = $("cc-personal-summary");
    if (!box) return;
    try {
      renderPersonal(await fetchJson("/api/personal/live"));
    } catch (err) {
      renderError(box, "Personal learning unavailable", err);
    }
  };

  const personalToggle = $("cc-personal-enabled-toggle");
  if (personalToggle) {
    personalToggle.addEventListener("change", () => {
      personalAction("/api/personal/settings", { enabled: Boolean(personalToggle.checked) }, "Settings saved.");
    });
  }

  const personalForm = $("cc-personal-shortcut-form");
  if (personalForm) {
    personalForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const phraseEl = $("cc-personal-phrase-input");
      const keyEl = $("cc-personal-routine-input");
      const phrase = phraseEl ? phraseEl.value.trim() : "";
      const routineKey = keyEl ? keyEl.value.trim() : "";
      if (!phrase || !routineKey) {
        setBoxStatus("cc-personal-action-status", "Enter both a phrase and a routine key.", true);
        return;
      }
      const res = await personalAction("/api/personal/shortcut", { phrase, routine_key: routineKey }, "Shortcut bound.");
      if (res && phraseEl) phraseEl.value = "";
      if (res && keyEl) keyEl.value = "";
    });
  }

  const personalResetBtn = $("cc-personal-reset-btn");
  if (personalResetBtn) {
    personalResetBtn.addEventListener("click", async () => {
      personalResetBtn.disabled = true;
      try {
        const token = await requestInteractiveConfirmation({
          action: "personal_reset",
          target: "all",
          title: "Confirm Reset of Learned Routines",
          summary: "Forget all locally learned routines and personal shortcuts. Learning settings are kept.",
        });
        if (!token) {
          setBoxStatus("cc-personal-action-status", "Reset cancelled. Nothing was changed.", false);
          return;
        }
        await personalAction("/api/personal/forget", {
          mode: "reset", confirmed: true, approval_token: token,
        }, "Learned routines reset.");
      } catch (err) {
        setBoxStatus("cc-personal-action-status", "Reset failed: " + (err && err.message ? err.message : String(err)), true);
      } finally {
        personalResetBtn.disabled = false;
      }
    });
  }

  // --- Artifact Trust & Provenance Verifier (Privacy tab, ADR 0094) ---
  const renderTrust = (data) => {
    const box = $("cc-trust-result");
    if (!box) return;
    const verdict = String(data.verdict || "");
    const tone = verdict === "verified" ? "ok" : verdict === "mismatch" ? "err" : "warn";
    const nodes = [
      el("div", "cc-item-title", String(data.artifact_name || "artifact")),
      badge(verdict === "verified" ? "VERIFIED" : verdict === "mismatch" ? "NOT VERIFIED" : "DIGEST ONLY", tone),
      el("div", "cc-meta cc-path-code", "SHA-256: " + String(data.sha256 || "")),
    ];
    if (data.expected_match === true) nodes.push(el("div", "cc-meta", "Expected SHA-256: matches"));
    if (data.expected_match === false) nodes.push(el("div", "cc-meta", "Expected SHA-256: does not match"));
    if (data.provenance) {
      nodes.push(el("div", "cc-meta", "Provenance: " + (data.provenance.ok ? "valid" : "invalid") + " — " + String(data.provenance.message || "")));
    }
    nodes.push(el("p", "cc-meta", String(data.explanation || "")));
    nodes.push(el("p", "cc-meta", "Read-only check: the artifact was not executed."));
    box.replaceChildren(...nodes);
  };

  const verifyArtifact = async () => {
    const art = $("cc-trust-artifact-input");
    const exp = $("cc-trust-expected-input");
    const prov = $("cc-trust-provenance-input");
    const artifactPath = art ? art.value.trim() : "";
    if (!artifactPath) {
      setBoxStatus("cc-trust-action-status", "Enter the artifact file path first.", true);
      return;
    }
    const body = { artifact_path: artifactPath };
    if (exp && exp.value.trim()) body.expected_sha256 = exp.value.trim();
    if (prov && prov.value.trim()) body.provenance_path = prov.value.trim();
    try {
      const data = await fetchJson("/api/trust/verify", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      renderTrust(data);
      setBoxStatus("cc-trust-action-status", "Verification finished (" + String(data.verdict || "") + ").", data.verdict === "mismatch");
    } catch (err) {
      setBoxStatus("cc-trust-action-status", "Verification failed: " + (err && err.message ? err.message : String(err)), true);
    }
  };

  const trustBtn = $("cc-trust-verify-btn");
  if (trustBtn) trustBtn.addEventListener("click", verifyArtifact);

  // --- Action Journal & Undo (Rewind & Focus tab, ADR 0095) ---
  let journalBusy = false;

  const renderJournal = (data) => {
    const list = $("cc-journal-list");
    const badgeEl = $("cc-journal-count-badge");
    const entries = Array.isArray(data && data.entries) ? data.entries : [];
    if (badgeEl) badgeEl.textContent = String(data && data.total !== undefined ? data.total : entries.length);
    if (!list) return;
    if (!entries.length) {
      list.replaceChildren(el("p", "cc-empty", "No actions recorded yet."));
      return;
    }
    const rows = entries.map((e) => {
      const row = el("div", "cc-item cc-journal-entry");
      row.setAttribute("data-journal-id", String(e.id || ""));
      const head = el("div", "cc-item-head");
      head.appendChild(el("span", "cc-item-title", String(e.description || e.action || "Action")));
      if (e.undone) head.appendChild(badge("undone", "warn"));
      else if (!e.undoable) head.appendChild(badge("cannot undo"));
      row.appendChild(head);
      row.appendChild(el("div", "cc-meta", [shortTs(e.at), String(e.action || "")].filter(Boolean).join(" · ")));
      if (e.undoable && !e.undone) {
        const btn = el("button", "mini-btn cc-journal-undo-btn", "Undo");
        btn.type = "button";
        btn.setAttribute("data-journal-undo", String(e.id || ""));
        btn.addEventListener("click", () => undoJournal(String(e.id || ""), String(e.description || "this action")));
        row.appendChild(btn);
      }
      return row;
    });
    list.replaceChildren(...rows);
  };

  const loadJournalLive = async () => {
    const list = $("cc-journal-list");
    if (!list) return;
    try {
      renderJournal(await fetchJson("/api/journal/live"));
    } catch (err) {
      list.replaceChildren(el("p", "cc-error", "Action journal unavailable: " + (err && err.message ? err.message : String(err))));
    }
  };

  const undoJournal = async (entryId, label) => {
    if (journalBusy) return;
    journalBusy = true;
    try {
      const token = await requestInteractiveConfirmation({
        action: "journal_undo",
        target: entryId,
        title: "Undo Action",
        summary: "Undo " + label + "? SiOS restores the previous state where possible.",
      });
      if (!token) {
        setBoxStatus("cc-journal-status", "Undo cancelled. Nothing was changed.", false);
        return;
      }
      const res = await fetchJson("/api/journal/undo", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ entry_id: entryId, confirmed: true, approval_token: token }),
      });
      renderJournal(res);
      setBoxStatus("cc-journal-status", String(res.message || "Undo finished."), !res.undone);
    } catch (err) {
      setBoxStatus("cc-journal-status", "Undo failed: " + (err && err.message ? err.message : String(err)), true);
    } finally {
      journalBusy = false;
    }
  };

  const journalUndoLastBtn = $("cc-journal-undo-last-btn");
  if (journalUndoLastBtn) journalUndoLastBtn.addEventListener("click", () => undoJournal("last", "the last undoable action"));
  const journalRefreshBtn = $("cc-journal-refresh-btn");
  if (journalRefreshBtn) journalRefreshBtn.addEventListener("click", () => loadJournalLive());

  // --- Quick Settings & Wi-Fi (Games & Devices tab, ADR 0095) ---
  const qsSetValue = (id, value) => {
    const node = $(id);
    if (node) node.value = String(value);
  };

  const qsSetChecked = (id, value) => {
    const node = $(id);
    if (node) node.checked = Boolean(value);
  };

  const qsSelectValue = (id, value) => {
    const node = $(id);
    if (!node) return;
    const want = String(value);
    const match = Array.from(node.options).find((o) => o.value === want || Number(o.value) === Number(want) && want !== "");
    if (match) {
      node.value = match.value;
    } else if (want === "firefox-esr") {
      node.value = "firefox";
    }
  };

  const renderQuickSettings = (data) => {
    const st = (data && data.settings) || {};
    qsSetValue("cc-qs-volume", st.volume_pct);
    qsSetValue("cc-qs-brightness", st.brightness_pct);
    qsSetChecked("cc-qs-muted", st.muted);
    qsSetChecked("cc-qs-wifi", st.wifi_enabled);
    qsSetChecked("cc-qs-bluetooth", st.bluetooth_enabled);
    qsSelectValue("cc-qs-scale", st.display_scale);
    qsSelectValue("cc-qs-layout", st.keyboard_layout);
    qsSelectValue("cc-qs-browser", st.default_browser);
    const vol = $("cc-qs-volume-value");
    if (vol) vol.textContent = String(st.volume_pct) + "%" + (st.muted ? " (muted)" : "");
    const bri = $("cc-qs-brightness-value");
    if (bri) bri.textContent = String(st.brightness_pct) + "%";
    if (data && (data.scanned || data.wifi_scan_note)) {
      const note = $("cc-qs-wifi-note");
      if (note && data.wifi_scan_note) note.textContent = String(data.wifi_scan_note);
    }
    if (data && data.scanned) {
      const box = $("cc-qs-networks");
      const nets = Array.isArray(data.networks) ? data.networks : [];
      if (box) {
        box.replaceChildren(...nets.map((n) => {
          const row = el("div", "cc-item cc-qs-network");
          row.appendChild(el("span", "cc-item-title", String(n.ssid || "(hidden)")));
          row.appendChild(el("span", "cc-meta", String(n.security || "open") + " · signal " + String(n.signal || 0) + "%"));
          return row;
        }));
      }
    }
  };

  const loadQuickSettingsLive = async () => {
    if (!$("cc-quick-settings-card")) return;
    try {
      renderQuickSettings(await fetchJson("/api/quick-settings/live"));
      await loadLiveSetupPanels();
    } catch (err) {
      setBoxStatus("cc-qs-status", "Quick settings unavailable: " + (err && err.message ? err.message : String(err)), true);
    }
  };

  const updateQuickSetting = async (key, value) => {
    try {
      const res = await fetchJson("/api/quick-settings/update", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key, value }),
      });
      renderQuickSettings(res);
      setBoxStatus("cc-qs-status", String(res.message || "Saved."), false);
    } catch (err) {
      setBoxStatus("cc-qs-status", "Could not save: " + (err && err.message ? err.message : String(err)), true);
      await loadQuickSettingsLive();
    }
  };

  const qsBind = (id, event, handler) => {
    const node = $(id);
    if (node) node.addEventListener(event, handler);
  };
  qsBind("cc-qs-volume", "input", () => {
    const v = $("cc-qs-volume-value");
    if (v) v.textContent = String($("cc-qs-volume").value) + "%";
  });
  qsBind("cc-qs-volume", "change", () => updateQuickSetting("volume", Number($("cc-qs-volume").value)));
  qsBind("cc-qs-brightness", "input", () => {
    const v = $("cc-qs-brightness-value");
    if (v) v.textContent = String($("cc-qs-brightness").value) + "%";
  });
  qsBind("cc-qs-brightness", "change", () => updateQuickSetting("brightness", Number($("cc-qs-brightness").value)));
  qsBind("cc-qs-muted", "change", () => updateQuickSetting("muted", Boolean($("cc-qs-muted").checked)));
  qsBind("cc-qs-wifi", "change", () => updateQuickSetting("wifi", Boolean($("cc-qs-wifi").checked)));
  qsBind("cc-qs-bluetooth", "change", () => updateQuickSetting("bluetooth", Boolean($("cc-qs-bluetooth").checked)));
  qsBind("cc-qs-scale", "change", () => updateQuickSetting("display_scale", Number($("cc-qs-scale").value)));
  qsBind("cc-qs-layout", "change", () => updateQuickSetting("keyboard_layout", String($("cc-qs-layout").value)));
  qsBind("cc-qs-browser", "change", () => updateQuickSetting("default_browser", String($("cc-qs-browser").value)));
  const renderSetupWifi = (payload) => {
    const note = $("cc-qs-wifi-note");
    const list = $("cc-qs-networks");
    if (note) note.textContent = String((payload && payload.note) || "Wi-Fi status loaded.");
    if (!list) return;
    list.textContent = "";
    const nets = (payload && Array.isArray(payload.networks)) ? payload.networks : [];
    if (!nets.length) {
      const p = el("p", "cc-empty", payload && payload.simulated ? "No Wi-Fi adapter detected (preview mode)." : "No Wi-Fi networks found.");
      list.appendChild(p);
      return;
    }
    nets.forEach((n) => {
      const row = el("div", "cc-row");
      const info = el("span", "", String(n.ssid || "") + " (" + String(n.signal || 0) + "% • " + String(n.security || "Open") + (n.active ? " • Connected" : "") + ")");
      const pick = el("button", "mini-btn", "Select");
      pick.type = "button";
      pick.addEventListener("click", () => {
        const ssidEl = $("cc-setup-wifi-ssid");
        if (ssidEl) ssidEl.value = String(n.ssid || "");
      });
      row.appendChild(info);
      row.appendChild(pick);
      list.appendChild(row);
    });
  };

  let installStatusCache = null;
  const renderInstallStatus = (payload) => {
    installStatusCache = payload || null;
    const badge = $("cc-install-live-badge");
    const note = $("cc-install-note");
    const diskSel = $("cc-install-disk");
    const pwInput = $("cc-install-password");
    const runBtn = $("cc-install-run-btn");
    const isLive = Boolean(payload && payload.live_iso);
    if (badge) {
      badge.textContent = isLive ? "Live ISO Ready" : "Installed System (Preview Only)";
      badge.classList.toggle("off", !isLive);
    }
    if (note) note.textContent = String((payload && payload.note) || "");
    if (diskSel) {
      diskSel.textContent = "";
      const disks = (payload && Array.isArray(payload.disks) && payload.disks.length)
        ? payload.disks
        : [{ path: "/dev/sda", label: "/dev/sda (dry-run preview)" }];
      disks.forEach((d) => {
        const opt = document.createElement("option");
        opt.value = String(d.path || "/dev/sda");
        opt.textContent = String(d.label || d.path || "/dev/sda");
        diskSel.appendChild(opt);
      });
    }
    if (pwInput) pwInput.hidden = !isLive;
    if (runBtn) runBtn.hidden = !isLive;
  };

  const loadLiveSetupPanels = async () => {
    if (!$("cc-setup-install-card")) return;
    try {
      const [wifiData, instData] = await Promise.all([
        fetchJson("/api/setup/wifi/scan"),
        fetchJson("/api/setup/install/status"),
      ]);
      renderSetupWifi(wifiData);
      renderInstallStatus(instData);
    } catch (err) {
      setBoxStatus("cc-install-status", "Setup status unavailable: " + (err && err.message ? err.message : String(err)), true);
    }
  };

  qsBind("cc-qs-scan-btn", "click", async () => {
    const note = $("cc-qs-wifi-note");
    if (note) note.textContent = "Scanning for Wi-Fi networks...";
    try {
      renderSetupWifi(await fetchJson("/api/setup/wifi/scan"));
    } catch (err) {
      if (note) note.textContent = "Wi-Fi scan failed: " + (err && err.message ? err.message : String(err));
    }
  });

  qsBind("cc-setup-wifi-connect-btn", "click", async () => {
    const ssid = $("cc-setup-wifi-ssid") ? String($("cc-setup-wifi-ssid").value || "").trim() : "";
    const password = $("cc-setup-wifi-pass") ? String($("cc-setup-wifi-pass").value || "") : "";
    if (!ssid) {
      setBoxStatus("cc-setup-wifi-status", "Enter or select a Wi-Fi network name first.", true);
      return;
    }
    setBoxStatus("cc-setup-wifi-status", "Connecting to " + ssid + "...", false);
    try {
      const res = await fetchJson("/api/setup/wifi/connect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ssid, password }),
      });
      if ($("cc-setup-wifi-pass")) $("cc-setup-wifi-pass").value = "";
      setBoxStatus("cc-setup-wifi-status", String(res.message || "Wi-Fi updated."), !res.ok);
    } catch (err) {
      setBoxStatus("cc-setup-wifi-status", "Wi-Fi connect failed: " + (err && err.message ? err.message : String(err)), true);
    }
  });

  const selectedInstallChoice = () => {
    const checked = document.querySelector('input[name="cc-install-choice"]:checked');
    return checked ? String(checked.value || "alongside") : "alongside";
  };

  qsBind("cc-install-plan-btn", "click", async () => {
    const choice = selectedInstallChoice();
    const targetDisk = $("cc-install-disk") ? String($("cc-install-disk").value || "/dev/sda") : "/dev/sda";
    const box = $("cc-install-plan-box");
    setBoxStatus("cc-install-status", "Building dry-run install plan...", false);
    try {
      const res = await fetchJson("/api/setup/install/plan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ choice, target_disk: targetDisk }),
      });
      if (box) {
        box.textContent = "";
        const head = el("p", "cc-meta", String(res.summary || "Dry-run plan ready."));
        box.appendChild(head);
        const ul = document.createElement("ul");
        ul.style.margin = "4px 0 0 18px";
        (res.steps || []).forEach((step) => {
          const li = document.createElement("li");
          li.textContent = String(step);
          ul.appendChild(li);
        });
        box.appendChild(ul);
      }
      setBoxStatus("cc-install-status", "Dry-run plan ready (no disk changes made).", false);
    } catch (err) {
      setBoxStatus("cc-install-status", "Could not build install plan: " + (err && err.message ? err.message : String(err)), true);
    }
  });

  qsBind("cc-install-run-btn", "click", async () => {
    if (!installStatusCache || !installStatusCache.live_iso) {
      setBoxStatus("cc-install-status", "Disk installation is only allowed from the live SiOS ISO.", true);
      return;
    }
    const choice = selectedInstallChoice();
    const targetDisk = $("cc-install-disk") ? String($("cc-install-disk").value || "") : "";
    const password = $("cc-install-password") ? String($("cc-install-password").value || "") : "";
    if (!password) {
      setBoxStatus("cc-install-status", "Enter your account password to authorize disk installation.", true);
      return;
    }
    const label = choice === "replace" ? "Replace everything with SiOS only" : "Alongside your current OS";
    const token = await requestInteractiveConfirmation({
      action: "live_install_disk",
      target: choice + ":" + targetDisk,
      title: "Confirm Disk Installation",
      summary: label + " on " + targetDisk + ". This will write partitions to the selected disk.",
    });
    if (!token) {
      setBoxStatus("cc-install-status", "Installation cancelled.", false);
      return;
    }
    setBoxStatus("cc-install-status", "Installing SiOS to " + targetDisk + "...", false);
    try {
      const res = await fetchJson("/api/setup/install/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          choice,
          target_disk: targetDisk,
          confirmed: true,
          confirm_replace: choice === "replace",
          approval_token: token,
          password,
        }),
      });
      if ($("cc-install-password")) $("cc-install-password").value = "";
      setBoxStatus("cc-install-status", String(res.message || "Installed."), !res.ok);
    } catch (err) {
      if ($("cc-install-password")) $("cc-install-password").value = "";
      setBoxStatus("cc-install-status", "Install failed: " + (err && err.message ? err.message : String(err)), true);
    }
  });

  // --- Manual Mode Helper (Rewind & Focus tab, ADR 0096) ---
  const renderManualHelper = (data) => {
    const st = (data && data.settings) || {};
    const en = $("cc-manual-helper-enabled");
    if (en) en.checked = Boolean(st.enabled);
    const sens = $("cc-manual-helper-sensitivity");
    if (sens && st.sensitivity) sens.value = String(st.sensitivity);
    const quiet = $("cc-manual-helper-quiet");
    if (quiet) quiet.checked = Boolean(st.quiet_hours);
    const nud = $("cc-manual-helper-nudges");
    if (nud) {
      nud.textContent = "Recent nudges: " + String(data.nudge_count || 0) + " · dismissals: " + String(data.dismissal_count || 0)
        + " · helper is " + (st.enabled ? "on" : "off");
    }
    const pb = $("cc-helper-privacy-badge");
    if (pb && data.local_only) pb.textContent = "100% local — never uploads screenshots";
  };

  const loadManualHelperLive = async () => {
    if (!$("cc-manual-helper-card")) return;
    try {
      renderManualHelper(await fetchJson("/api/helper/live"));
    } catch (err) {
      setBoxStatus("cc-manual-helper-status", "Helper status unavailable: " + (err && err.message ? err.message : String(err)), true);
    }
  };

  const saveManualHelper = async (patch) => {
    try {
      const res = await fetchJson("/api/helper/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      });
      renderManualHelper(res);
      setBoxStatus("cc-manual-helper-status", String(res.message || "Helper settings saved."), false);
    } catch (err) {
      setBoxStatus("cc-manual-helper-status", "Could not save helper settings: " + (err && err.message ? err.message : String(err)), true);
      await loadManualHelperLive();
    }
  };

  const mhEnabled = $("cc-manual-helper-enabled");
  if (mhEnabled) mhEnabled.addEventListener("change", () => saveManualHelper({ enabled: Boolean(mhEnabled.checked) }));
  const mhSens = $("cc-manual-helper-sensitivity");
  if (mhSens) mhSens.addEventListener("change", () => saveManualHelper({ sensitivity: String(mhSens.value) }));
  const mhQuiet = $("cc-manual-helper-quiet");
  if (mhQuiet) mhQuiet.addEventListener("change", () => saveManualHelper({ quiet_hours: Boolean(mhQuiet.checked) }));

  const renderHelperPreview = (data) => {
    const box = $("cc-manual-helper-preview-box");
    if (!box) return;
    const wrap = el("div", "cc-item cc-helper-preview");
    wrap.appendChild(el("div", "cc-item-title", "1. " + String(data.offer_prompt || "Do you want some help?")));
    wrap.appendChild(el("div", "cc-item-title", "2. " + String(data.confirm_prompt || "")));
    wrap.appendChild(el("div", "cc-meta", "Confidence: " + String(Math.round(Number(data.confidence || 0) * 100)) + "% · dry run"));
    const steps = Array.isArray(data.proposed_steps) ? data.proposed_steps : [];
    if (steps.length) {
      const ol = el("ol", "cc-helper-steps");
      steps.forEach((st) => ol.appendChild(el("li", "", String(st))));
      wrap.appendChild(ol);
    }
    wrap.appendChild(el("p", "cc-meta", String(data.note || "Dry-run preview only.")));
    box.replaceChildren(wrap);
    box.hidden = false;
  };

  const mhForm = $("cc-manual-helper-preview-form");
  if (mhForm) {
    mhForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const inp = $("cc-manual-helper-situation");
      const situation = inp ? String(inp.value || "").trim() : "";
      if (!situation) {
        setBoxStatus("cc-manual-helper-status", "Describe a situation to preview.", true);
        return;
      }
      try {
        const res = await fetchJson("/api/helper/preview", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ situation }),
        });
        renderHelperPreview(res);
        setBoxStatus("cc-manual-helper-status", "Dry-run preview ready. Nothing was executed.", false);
      } catch (err) {
        setBoxStatus("cc-manual-helper-status", "Preview failed: " + (err && err.message ? err.message : String(err)), true);
      }
    });
  }

  // --- Goal Recipes & Capabilities (Local Apps tab, ADR 0096) ---
  let recipesCache = [];
  let recipeRemoveBusy = false;

  const renderRecipesList = () => {
    const list = $("cc-recipes-list");
    if (!list) return;
    const q = String(($("cc-recipes-search") || {}).value || "").trim().toLowerCase();
    const filter = String(($("cc-recipes-filter") || {}).value || "all");
    const shown = recipesCache.filter((r) => {
      if (filter !== "all" && r.source !== filter) return false;
      if (!q) return true;
      return [r.id, r.name, r.description, r.domain].some((v) => String(v || "").toLowerCase().includes(q));
    });
    if (!shown.length) {
      list.replaceChildren(el("p", "cc-empty", "No recipes match."));
      return;
    }
    list.replaceChildren(...shown.map((r) => {
      const row = el("div", "cc-item cc-recipe-entry");
      row.setAttribute("data-recipe-id", String(r.id || ""));
      const head = el("div", "cc-item-head");
      head.appendChild(el("span", "cc-item-title", String(r.name || r.id)));
      head.appendChild(badge(String(r.source || ""), r.source === "self-written" ? "warn" : ""));
      if (r.sandboxed) head.appendChild(badge("sandboxed", "on"));
      row.appendChild(head);
      row.appendChild(el("div", "cc-meta", [String(r.id || ""), String(r.domain || ""), String(r.steps_count || 1) + " step(s)"].join(" · ")));
      if (r.description && r.description !== r.name) row.appendChild(el("div", "cc-meta", String(r.description)));
      if (r.source === "self-written") {
        const btn = el("button", "mini-btn cc-recipe-remove-btn", "Remove");
        btn.type = "button";
        btn.setAttribute("data-recipe-remove", String(r.id || ""));
        btn.addEventListener("click", () => removeRecipe(String(r.id || ""), String(r.name || r.id)));
        row.appendChild(btn);
      }
      return row;
    }));
  };

  const renderRecipes = (data) => {
    const sm = (data && data.summary) || {};
    recipesCache = Array.isArray(data && data.recipes) ? data.recipes : [];
    const setText = (id, text) => {
      const n = $(id);
      if (n) n.textContent = text;
    };
    setText("cc-recipes-total-badge", String(sm.total || 0));
    setText("cc-recipes-builtin-pill", "Built-in: " + String(sm.built_in || 0));
    setText("cc-recipes-custom-pill", "Self-written: " + String(sm.self_written || 0));
    setText("cc-recipes-caps-pill", "Capabilities: " + String(sm.capabilities_count || 0));
    renderRecipesList();
  };

  const loadRecipesLive = async () => {
    if (!$("cc-recipes-card")) return;
    try {
      renderRecipes(await fetchJson("/api/recipes/live"));
    } catch (err) {
      const list = $("cc-recipes-list");
      if (list) list.replaceChildren(el("p", "cc-error", "Recipes unavailable: " + (err && err.message ? err.message : String(err))));
    }
  };

  const removeRecipe = async (recipeId, name) => {
    if (recipeRemoveBusy) return;
    recipeRemoveBusy = true;
    try {
      // First call without a token: the server answers 409 with a confirmation challenge.
      let challengeSeen = false;
      try {
        await fetchJson("/api/recipes/remove", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ recipe_id: recipeId }),
        });
      } catch (_err) {
        challengeSeen = true;
      }
      if (!challengeSeen) {
        setBoxStatus("cc-recipes-status", "Unexpected response; nothing was removed.", true);
        return;
      }
      const token = await requestInteractiveConfirmation({
        action: "recipe.remove",
        target: recipeId,
        title: "Remove Self-Written Recipe",
        summary: "Remove the self-written recipe '" + name + "'? Built-in recipes are never affected.",
      });
      if (!token) {
        setBoxStatus("cc-recipes-status", "Removal cancelled. Nothing was changed.", false);
        return;
      }
      const res = await fetchJson("/api/recipes/remove", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ recipe_id: recipeId, confirm_token: token }),
      });
      renderRecipes(res);
      setBoxStatus("cc-recipes-status", String(res.message || "Recipe removed."), !res.removed);
    } catch (err) {
      setBoxStatus("cc-recipes-status", "Remove failed: " + (err && err.message ? err.message : String(err)), true);
    } finally {
      recipeRemoveBusy = false;
    }
  };

  const recipesSearch = $("cc-recipes-search");
  if (recipesSearch) recipesSearch.addEventListener("input", renderRecipesList);
  const recipesFilter = $("cc-recipes-filter");
  if (recipesFilter) recipesFilter.addEventListener("change", renderRecipesList);

  const recipesForm = $("cc-recipes-preview-form");
  if (recipesForm) {
    recipesForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const inp = $("cc-recipes-goal");
      const goal = inp ? String(inp.value || "").trim() : "";
      const box = $("cc-recipes-preview-box");
      if (!goal) {
        setBoxStatus("cc-recipes-status", "Describe a goal to preview.", true);
        return;
      }
      try {
        const res = await fetchJson("/api/recipes/preview", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ goal }),
        });
        if (box) {
          const wrap = el("div", "cc-item cc-recipe-preview");
          const m = res.matched_recipe;
          wrap.appendChild(el("div", "cc-item-title", m ? "Matched recipe: " + String(m.name || m.id) : "No single recipe matched"));
          const steps = Array.isArray(res.steps) ? res.steps : [];
          if (steps.length) {
            const ol = el("ol", "cc-recipe-steps");
            steps.forEach((st) => ol.appendChild(el("li", "", String(st.title || st.id))));
            wrap.appendChild(ol);
          }
          const caps = Array.isArray(res.required_capabilities) ? res.required_capabilities : [];
          wrap.appendChild(el("div", "cc-meta", "Required capabilities: " + (caps.length ? caps.map(String).join(", ") : "none")));
          wrap.appendChild(el("p", "cc-meta", String(res.note || "Dry-run preview only.")));
          box.replaceChildren(wrap);
          box.hidden = false;
        }
        setBoxStatus("cc-recipes-status", "Dry-run preview ready. Nothing was executed or installed.", false);
      } catch (err) {
        setBoxStatus("cc-recipes-status", "Preview failed: " + (err && err.message ? err.message : String(err)), true);
      }
    });
  }

  // --- Performance Diet & Diagnostics (Health tab, ADR 0097) ---
  const setTxt = (id, text) => {
    const n = $(id);
    if (n) n.textContent = String(text);
  };

  const renderPerfDiet = (data) => {
    const diet = (data && data.diet) || {};
    const proc = (data && data.process) || {};
    const hw = (data && data.hardware) || {};
    const budgets = (data && data.budgets) || {};
    const badge = $("cc-perf-tier-badge");
    if (badge) {
      badge.textContent = String(data.tier_label || data.tier || "unknown");
      badge.className = "badge cc-badge-ok";
    }
    setTxt("cc-perf-anim-pill", "Animations: " + String(diet.animations || "-"));
    setTxt("cc-perf-workers-pill", "Workers: " + String(diet.worker_concurrency != null ? diet.worker_concurrency : "-"));
    setTxt("cc-perf-ram-pill", "RAM ceiling: " + String(diet.ram_ceiling_mb != null ? diet.ram_ceiling_mb : "-") + " MB");
    setTxt("cc-perf-model-pill", "Model: " + String(diet.model_tier_guidance || "-"));
    const box = $("cc-perf-diet-content");
    if (!box) return;
    const wrap = el("div", "cc-item");
    wrap.appendChild(el("div", "cc-item-title", "Tier " + String(data.tier_label || data.tier) + " · "
      + String(hw.ram_gb != null ? hw.ram_gb : "?") + " GB RAM · " + String(hw.cores != null ? hw.cores : "?") + " core(s)"));
    wrap.appendChild(el("div", "cc-meta", "Live process RSS: " + String(proc.rss_mb != null ? proc.rss_mb : "?") + " MB"
      + (proc.within_ram_ceiling === false ? " (above the idle ceiling)" : "")));
    wrap.appendChild(el("div", "cc-meta", "Budgets: CLI import <= " + String(budgets.max_cli_import_ms) + " ms · first reply <= "
      + String(budgets.max_first_reply_ms) + " ms · UI style " + String(diet.ui_style || "-")));
    wrap.appendChild(el("div", "cc-meta", "Python " + String(proc.python_version || "?") + " · " + String(proc.os || "")));
    box.replaceChildren(wrap);
  };

  const loadPerfDietLive = async () => {
    if (!$("cc-perf-diet-card")) return;
    try {
      renderPerfDiet(await fetchJson("/api/perf/live"));
    } catch (err) {
      const box = $("cc-perf-diet-content");
      if (box) box.replaceChildren(el("p", "cc-error", "Performance diet unavailable: " + (err && err.message ? err.message : String(err))));
    }
  };

  const diagBtn = $("cc-perf-diagnostics-btn");
  if (diagBtn) {
    diagBtn.addEventListener("click", async () => {
      const out = $("cc-perf-diagnostics-output");
      diagBtn.disabled = true;
      try {
        const res = await fetchJson("/api/perf/diagnostics", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        if (out) {
          out.textContent = JSON.stringify(res, null, 2);
          out.hidden = false;
        }
        setBoxStatus("cc-perf-diagnostics-status",
          res.privacy_scrubbed ? "Scrubbed diagnostics ready. Nothing was uploaded or changed." : "Diagnostics returned without the scrub flag.",
          !res.privacy_scrubbed);
      } catch (err) {
        setBoxStatus("cc-perf-diagnostics-status", "Diagnostics failed: " + (err && err.message ? err.message : String(err)), true);
      } finally {
        diagBtn.disabled = false;
      }
    });
  }

  // --- Safe Recovery & Protected Core (Health tab, ADR 0097) ---
  const renderRecovery = (data) => {
    const badge = $("cc-recovery-health-badge");
    if (badge) {
      badge.textContent = data.protected_core_healthy ? "Protected core healthy" : "Protected core needs attention";
      badge.className = data.protected_core_healthy ? "badge cc-badge-ok" : "badge cc-badge-warn";
    }
    setTxt("cc-recovery-paths-pill", "Protected paths: " + String(data.paths_ok || 0) + "/" + String(data.paths_total || 0));
    setTxt("cc-recovery-snapshots-pill", "Checkpoints: " + String(data.snapshots_count || 0));
    setTxt("cc-recovery-ready-pill", "Recovery: " + (data.recovery_ready ? "ready" : "unavailable"));
    const box = $("cc-recovery-content");
    if (!box) return;
    const wrap = el("div", "cc-item");
    wrap.appendChild(el("div", "cc-item-title", data.rollback_ready
      ? "Latest checkpoint: " + String(data.latest_snapshot || "")
      : "No recovery checkpoint available"));
    const snaps = Array.isArray(data.snapshots) ? data.snapshots : [];
    if (snaps.length) {
      const ul = el("ul", "cc-recovery-snapshots");
      snaps.slice(0, 5).forEach((sn) => ul.appendChild(el("li", "", String(sn.id || "") + " · " + String(sn.kind || "checkpoint"))));
      wrap.appendChild(ul);
    }
    wrap.appendChild(el("p", "cc-meta", String(data.note || "")));
    box.replaceChildren(wrap);
  };

  const loadRecoveryLive = async () => {
    if (!$("cc-safe-recovery-card")) return;
    try {
      renderRecovery(await fetchJson("/api/recovery/live"));
    } catch (err) {
      const box = $("cc-recovery-content");
      if (box) box.replaceChildren(el("p", "cc-error", "Recovery status unavailable: " + (err && err.message ? err.message : String(err))));
    }
  };

  const renderVerify = (res) => {
    const box = $("cc-recovery-verify-result");
    if (!box) return;
    const wrap = el("div", "cc-item cc-recovery-verify");
    wrap.appendChild(el("div", "cc-item-title", res.healthy ? "Integrity check: healthy" : "Integrity check: problems found"));
    const ul = el("ul", "cc-recovery-paths");
    (Array.isArray(res.paths) ? res.paths : []).forEach((pth) => {
      ul.appendChild(el("li", "", String(pth.path || "") + ": " + String(pth.status || "")));
    });
    wrap.appendChild(ul);
    wrap.appendChild(el("p", "cc-meta", String(res.paths_ok || 0) + " of " + String(res.paths_total || 0) + " protected paths ok. Read-only check."));
    box.replaceChildren(wrap);
  };

  const verifyBtn = $("cc-recovery-verify-btn");
  if (verifyBtn) {
    verifyBtn.addEventListener("click", async () => {
      verifyBtn.disabled = true;
      try {
        const res = await fetchJson("/api/recovery/verify", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        renderVerify(res);
        setBoxStatus("cc-recovery-status", res.healthy
          ? "Core integrity verified: all protected paths are ok."
          : "Core integrity check found missing or unreadable protected paths.", !res.healthy);
      } catch (err) {
        setBoxStatus("cc-recovery-status", "Verify failed: " + (err && err.message ? err.message : String(err)), true);
      } finally {
        verifyBtn.disabled = false;
      }
    });
  }

  let rollbackBusy = false;
  const rollbackBtn = $("cc-recovery-rollback-btn");
  if (rollbackBtn) {
    rollbackBtn.addEventListener("click", async () => {
      if (rollbackBusy) return;
      rollbackBusy = true;
      try {
        // First call without a token: the server answers 409 with a confirmation challenge.
        let challengeSeen = false;
        try {
          await fetchJson("/api/recovery/rollback", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({}),
          });
        } catch (_err) {
          challengeSeen = true;
        }
        if (!challengeSeen) {
          setBoxStatus("cc-recovery-status", "Unexpected response; nothing was rolled back.", true);
          return;
        }
        const token = await requestInteractiveConfirmation({
          action: "recovery.rollback",
          target: "last_change",
          title: "Rollback Last Change",
          summary: "Roll back the last change? SiOS restores the most recent recovery checkpoint.",
        });
        if (!token) {
          setBoxStatus("cc-recovery-status", "Rollback cancelled. Nothing was changed.", false);
          return;
        }
        const res = await fetchJson("/api/recovery/rollback", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ confirm_token: token }),
        });
        renderRecovery(res);
        setBoxStatus("cc-recovery-status", String(res.message || "Rollback finished."), false);
      } catch (err) {
        setBoxStatus("cc-recovery-status", "Rollback failed: " + (err && err.message ? err.message : String(err)), true);
      } finally {
        rollbackBusy = false;
      }
    });
  }

  // --- Hive Chain & Privacy Proof (Ants & Power tab, ADR 0098) ---
  const shortHash = (h) => {
    const s = String(h || "");
    return s ? s.slice(0, 16) : "none";
  };

  const renderHiveChain = (data) => {
    const chain = (data && data.chain) || {};
    const rep = (data && data.reputation) || {};
    const credits = (data && data.credits) || {};
    const badge = $("cc-hive-chain-badge");
    if (badge) {
      if (!chain.initialized) {
        badge.textContent = "No local chain yet";
        badge.className = "badge off";
      } else {
        badge.textContent = chain.chain_valid ? "Chain valid" : "Chain invalid";
        badge.className = chain.chain_valid ? "badge cc-badge-ok" : "badge cc-badge-err";
      }
    }
    setTxt("cc-hive-height-pill", "Height: " + String(chain.height != null ? chain.height : 0));
    setTxt("cc-hive-tip-pill", "Tip: " + shortHash(chain.tip_hash));
    setTxt("cc-hive-honey-pill", "Honey: " + String(rep.honey != null ? rep.honey : 0)
      + " · reputation " + String(rep.reputation != null ? rep.reputation : 0));
    setTxt("cc-hive-credits-pill", "Borrow Power credits: " + String(credits.balance != null ? credits.balance : 0));
    const box = $("cc-hive-chain-content");
    if (box) {
      const wrap = el("div", "cc-item");
      wrap.appendChild(el("div", "cc-item-title", chain.initialized
        ? "Local chain: " + String(chain.block_count || 0) + " block(s), height " + String(chain.height || 0)
        : "No local Ants chain has been created yet (height 0)"));
      wrap.appendChild(el("div", "cc-meta", "Genesis: " + shortHash(chain.genesis_hash)
        + " · Peers: " + String(rep.peer_count || 0)
        + " · Verified contributions: " + String(rep.verified_contributions || 0)));
      wrap.appendChild(el("div", "cc-meta", "Borrow Power: earned " + String(credits.earned_total || 0)
        + " · spent " + String(credits.spent_total || 0)
        + " · free baseline " + String(credits.free_baseline != null ? credits.free_baseline : 0)));
      const issues = Array.isArray(chain.issues) ? chain.issues : [];
      if (issues.length) {
        const ul = el("ul", "cc-hive-issues");
        issues.slice(0, 10).forEach((it) => ul.appendChild(el("li", "", String(it))));
        wrap.appendChild(ul);
      }
      box.replaceChildren(wrap);
    }
    const list = $("cc-hive-blocks-list");
    if (list) {
      const blocks = Array.isArray(chain.recent_blocks) ? chain.recent_blocks : [];
      const items = blocks.map((b) => el("li", "cc-hive-block",
        "#" + String(b.height != null ? b.height : b.index) + " · " + shortHash(b.hash)
        + " · prev " + shortHash(b.prev_hash) + " · " + String(b.tx_count != null ? b.tx_count : 0)
        + " tx · " + String(b.summary || b.kind || "")));
      if (!items.length) items.push(el("li", "cc-empty", "No blocks recorded yet."));
      list.replaceChildren(...items);
    }
    if (data && data.privacy_guarantee) setTxt("cc-hive-privacy-guarantee", data.privacy_guarantee);
  };

  const loadHiveChainLive = async () => {
    if (!$("cc-hive-chain-card")) return;
    try {
      renderHiveChain(await fetchJson("/api/ants/chain/live"));
    } catch (err) {
      const box = $("cc-hive-chain-content");
      if (box) box.replaceChildren(el("p", "cc-error", "Hive chain unavailable: " + (err && err.message ? err.message : String(err))));
    }
  };

  const hiveVerifyBtn = $("cc-hive-verify-btn");
  if (hiveVerifyBtn) {
    hiveVerifyBtn.addEventListener("click", async () => {
      hiveVerifyBtn.disabled = true;
      try {
        const res = await fetchJson("/api/ants/chain/verify", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        const out = $("cc-hive-verify-result");
        if (out) {
          const wrap = el("div", "cc-item cc-hive-verify");
          wrap.appendChild(el("div", "cc-item-title", res.ok
            ? "Chain & privacy proof: verified"
            : "Chain & privacy proof: problems found"));
          wrap.appendChild(el("div", "cc-meta", "Chain valid: " + (res.chain_valid ? "yes" : "no")
            + " · Privacy clean: " + (res.privacy_clean ? "yes" : "no")
            + " · Blocks checked: " + String(res.blocks_checked || 0)));
          const issues = Array.isArray(res.issues) ? res.issues : [];
          if (issues.length) {
            const ul = el("ul", "cc-hive-verify-issues");
            issues.slice(0, 20).forEach((it) => ul.appendChild(el("li", "", String(it))));
            wrap.appendChild(ul);
          }
          wrap.appendChild(el("p", "cc-meta", String(res.privacy_guarantee || "") + " · " + shortTs(res.verified_at)));
          out.replaceChildren(wrap);
        }
        setBoxStatus("cc-hive-verify-status", res.ok
          ? "Verified locally: chain intact and no personal data found. Nothing was sent or changed."
          : "Verification found " + String((res.issues || []).length) + " issue(s). Nothing was sent or changed.",
          !res.ok);
      } catch (err) {
        setBoxStatus("cc-hive-verify-status", "Verification failed: " + (err && err.message ? err.message : String(err)), true);
      } finally {
        hiveVerifyBtn.disabled = false;
      }
    });
  }

  // Lazy loading: each tab fetches only its own live data, and only while the drawer is open.
  const TAB_LOADERS = {
    health: () => [loadTodayHubLive(), loadWatchdog(), loadActivity(), loadComfortLive(), loadPerfDietLive(), loadRecoveryLive(), loadCompanionStatusLive(), loadHumanSettingsLive(), loadExplainNowLive(), loadOsCheckupLive(), loadPowerStartupLive(), loadSelfRepairLive()],
    privacy: () => [loadTrustCenterLive(), loadPrivacyLive(), loadBootSafetySentinelLive(), loadWeeklyPrivacyReceiptLive(), loadPrivacyReceiptLive(), loadMiniToolsLive()],
    apps: () => [loadApps(), loadRecipesLive(), loadAppGoalConciergeLive(), loadAppConciergeLive()],
    ants: () => [loadAntsLive(), loadPowerLive(), loadHiveChainLive()],
    files: () => [loadFilesIndexSummary(), loadStorageScanLive(), loadConvertFormatsLive(), loadRenameHistoryLive()],
    rewind: () => [loadPersonalBackupsLive(), loadContinuityLive(), loadWorkspaces(), loadRewindTimeline(), loadRewindHubLive(), loadWelcomeLive(), loadAutomations(), loadResumeLive(), loadJournalLive(), loadManualHelperLive(), loadShortcutsLive(), loadHabitsLive(), loadCatchupLive(), loadFocusShieldLive(), loadClipboardVaultLive(), loadQuickNotesLive(), loadCalcHistoryLive()],
    models: () => [loadVoiceComfortLive(), loadLocalAiAdvisorLive(), loadModelLifecycleLive(), loadHardwareProfile(), loadModelsLive(), loadVoiceSettings()],
    backup: () => [loadBackupStatus(), loadPhoneStatus(), loadOfflineCatchupPlanLive(), loadOfflineQueue(), loadImportLive(), loadOldOsMigrationLive()],
    memory: () => [loadLivingContinuityLive(), loadPersonalRecipesLive(), loadMemoryLive(), loadPersonalLive()],
    "self-improve": () => [loadSelfImproveLive(), loadUpdatesStatus(), loadHelperStatus()],
    "games-devices": () => [loadGamesLive(), loadPeripheralsStatus(), loadClipboardStatus(), loadQuickSettingsLive(), loadCompatTunerLive(), loadDevicePhrasebookLive()],
    profiles: () => [loadProfilesLive(), loadAccessibilityLive()],
  };

  let pendingTabLoadTimer = null;
  const runActiveTabLoad = () => {
    const factory = TAB_LOADERS[activeTab] || TAB_LOADERS.health;
    return Promise.allSettled(factory());
  };
  const loadActiveTab = () => {
    if (pendingTabLoadTimer !== null) clearTimeout(pendingTabLoadTimer);
    return new Promise((resolve) => {
      pendingTabLoadTimer = setTimeout(() => {
        pendingTabLoadTimer = null;
        if (isOpen) runActiveTabLoad().then(resolve);
        else resolve([]);
      }, 0);
    });
  };

  // Manual Refresh reloads only the currently active tab.
  const refreshAll = async () => {
    await loadActiveTab();
  };

  const setOpen = (open) => {
    isOpen = Boolean(open);
    const drawer = $("control-center-drawer");
    const backdrop = $("cc-backdrop");
    const btn = $("btn-control-center");
    if (drawer) {
      drawer.classList.toggle("open", isOpen);
      drawer.hidden = !isOpen;
      drawer.setAttribute("aria-hidden", String(!isOpen));
    }
    if (backdrop) {
      backdrop.classList.toggle("open", isOpen);
      backdrop.hidden = !isOpen;
    }
    if (btn) {
      btn.setAttribute("aria-expanded", String(isOpen));
      btn.classList.toggle("active", isOpen);
    }
    if (isOpen) {
      loadActiveTab();
    }
  };

  // Wire buttons & tabs
  const toggleBtn = $("btn-control-center");
  if (toggleBtn) toggleBtn.addEventListener("click", () => setOpen(!isOpen));
  const closeBtn = $("cc-close");
  if (closeBtn) closeBtn.addEventListener("click", () => setOpen(false));
  const backdrop = $("cc-backdrop");
  if (backdrop) backdrop.addEventListener("click", () => setOpen(false));
  const refreshBtn = $("cc-refresh");
  if (refreshBtn) refreshBtn.addEventListener("click", () => refreshAll());

  document.querySelectorAll(".cc-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (typeof closePalette === "function") closePalette();
      const target = btn.getAttribute("data-cc-tab");
      if (target) setTab(target);
    });
  });

  // Wire inline "Ask for an app" form
  const appForm = $("cc-app-form");
  if (appForm) {
    appForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const input = $("cc-app-prompt");
      const kindSel = $("cc-app-kind");
      const statusBox = $("cc-app-status");
      const submitBtn = $("cc-app-submit");
      const prompt = (input ? input.value : "").trim();
      const kind = kindSel ? kindSel.value : "web";
      if (!prompt) return;

      if (submitBtn) submitBtn.disabled = true;
      if (statusBox) {
        statusBox.hidden = false;
        statusBox.className = "cc-status-msg";
        statusBox.textContent = "Forging and verifying in Bubblewrap sandbox...";
      }
      try {
        const res = await fetchJson("/api/apps/create", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ prompt, kind }),
        });
        const sb = res.sandbox || {};
        const msg = "Forged '" + (res.title || res.app_id) + "' • verified in "
          + (sb.backend || "sandbox") + (sb.duration_ms ? " (" + sb.duration_ms + " ms)" : "")
          + (res.rewind_snapshot_id ? " • Rewind " + res.rewind_snapshot_id : "");
        if (statusBox) {
          statusBox.className = "cc-status-msg";
          statusBox.textContent = msg;
        }
        if (input) input.value = "";
        await loadApps();
      } catch (err) {
        if (statusBox) {
          statusBox.className = "cc-status-msg err";
          statusBox.textContent = "Forge failed: " + (err && err.message ? err.message : String(err));
        }
      } finally {
        if (submitBtn) submitBtn.disabled = false;
      }
    });
  }

  // Wire Memory & Habits search, export, and two-step confirmed clear
  const memSearchForm = $("cc-memory-search-form");
  if (memSearchForm) {
    memSearchForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const input = $("cc-memory-search-input");
      const statusEl = $("cc-memory-action-status");
      const q = (input ? input.value : "").trim();
      try {
        const res = await fetchJson("/api/memory/search?q=" + encodeURIComponent(q));
        renderMemoryItems(res.items || []);
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "cc-status-msg";
          statusEl.textContent = q
            ? "Found " + String(res.count || 0) + " local match(es) for '" + q + "'."
            : "Showing " + String(res.count || 0) + " recent adaptive memory item(s).";
        }
      } catch (err) {
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "cc-status-msg err";
          statusEl.textContent = "Search failed: " + (err && err.message ? err.message : String(err));
        }
      }
    });
  }

  const memExportBtn = $("cc-memory-export-btn");
  if (memExportBtn) {
    memExportBtn.addEventListener("click", async () => {
      const statusEl = $("cc-memory-action-status");
      memExportBtn.disabled = true;
      try {
        const res = await fetchJson("/api/memory/export", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "cc-status-msg";
          statusEl.textContent = "Exported signed bundle " + String(res.filename || "")
            + " • sha256 " + String(res.content_sha256 || "").slice(0, 16) + "... • Ed25519 verified";
        }
        await loadMemoryLive();
      } catch (err) {
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "cc-status-msg err";
          statusEl.textContent = "Export failed: " + (err && err.message ? err.message : String(err));
        }
      } finally {
        memExportBtn.disabled = false;
      }
    });
  }

  const memClearBtn = $("cc-memory-clear-btn");
  if (memClearBtn) {
    memClearBtn.addEventListener("click", async () => {
      const statusEl = $("cc-memory-action-status");
      try {
        const tok = await requestTwoStepApproval({
          action: "memory_clear",
          target: "adaptive_memory",
          title: "Clear Adaptive Memory",
          summary: "Clear all local adaptive memory items and usage events. A Rewind checkpoint will be created first.",
        });
        if (!tok) return;
        const res = await fetchJson("/api/memory/clear", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ confirmed: true, approval_token: tok }),
        });
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "cc-status-msg";
          statusEl.textContent = "Cleared " + String(res.items_cleared || 0) + " item(s) and "
            + String(res.events_cleared || 0) + " event(s)"
            + (res.rewind_snapshot_id ? " • Rewind " + String(res.rewind_snapshot_id) : "");
        }
        await loadMemoryLive();
      } catch (err) {
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "cc-status-msg err";
          statusEl.textContent = "Clear failed: " + (err && err.message ? err.message : String(err));
        }
      }
    });
  }

  const filesSearchForm = $("cc-files-search-form");
  if (filesSearchForm) {
    filesSearchForm.addEventListener("submit", (e) => {
      e.preventDefault();
      const inp = $("cc-files-search-input");
      runFileSearch(inp ? inp.value : "");
    });
  }
  const openInspectForm = $("cc-open-inspect-form");
  if (openInspectForm) {
    openInspectForm.addEventListener("submit", (e) => {
      e.preventDefault();
      const inp = $("cc-open-inspect-input");
      runOpenInspect(inp ? inp.value : "");
    });
  }
  const cleanupPreviewBtn = $("cc-cleanup-preview-btn");
  if (cleanupPreviewBtn) cleanupPreviewBtn.addEventListener("click", runCleanupPreview);
  const cleanupApplyBtn = $("cc-cleanup-apply-btn");
  if (cleanupApplyBtn) cleanupApplyBtn.addEventListener("click", runCleanupApply);
  const cleanupUndoBtn = $("cc-cleanup-undo-btn");
  if (cleanupUndoBtn) cleanupUndoBtn.addEventListener("click", runCleanupUndo);

  // Keyboard-first fluid shortcuts (ADR 0126 + ADR 0141):
  // / focuses central Breath input, Ctrl+K/Cmd+K toggles Command Palette,
  // Ctrl+Z/Cmd+Z (outside text inputs) opens Undo Last Change preview, Esc closes cleanly & restores focus.
  let lastFocusBeforeOverlay = null;
  const rememberOverlayFocus = () => {
    const active = document.activeElement;
    if (active && active !== document.body && typeof active.focus === "function") {
      lastFocusBeforeOverlay = active;
    }
  };
  const restoreOverlayFocus = (fallbackEl) => {
    const target = (lastFocusBeforeOverlay && lastFocusBeforeOverlay.isConnected)
      ? lastFocusBeforeOverlay
      : fallbackEl;
    lastFocusBeforeOverlay = null;
    if (target && typeof target.focus === "function") {
      try { target.focus(); } catch (_err) { /* ignore */ }
    }
  };
  const isEditableTarget = (target) => {
    if (!target || typeof target !== "object") return false;
    const tag = String(target.tagName || "").toUpperCase();
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
    if (target.isContentEditable) return true;
    if (typeof target.closest === "function" && target.closest('[contenteditable=""], [contenteditable="true"]')) {
      return true;
    }
    return false;
  };
  document.addEventListener("keydown", (e) => {
    const keyLower = String(e.key || "").toLowerCase();
    if ((e.ctrlKey || e.metaKey) && keyLower === "k") {
      e.preventDefault();
      if (paletteOpen) {
        closePalette();
      } else {
        rememberOverlayFocus();
        openPalette();
        if (!isOpen) setOpen(true);
      }
      return;
    }
    if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && keyLower === "z" && !isEditableTarget(e.target)) {
      e.preventDefault();
      if (undoLastModal && !undoLastModal.hidden) {
        closeUndoLastModal();
      } else {
        rememberOverlayFocus();
        openUndoLastPreview();
      }
      return;
    }
    if (e.key === "/" && !e.ctrlKey && !e.metaKey && !e.altKey && !isEditableTarget(e.target)) {
      const stage = $("breath-stage");
      const hybridInput = $("hybrid-chat-input");
      const chatInput = $("chat-input");
      const targetInput = (stage && stage.classList.contains("hidden") && hybridInput) ? hybridInput : chatInput;
      if (targetInput && typeof targetInput.focus === "function") {
        e.preventDefault();
        targetInput.focus();
      }
      return;
    }
    if (e.key === "Escape" && activeConfirm) {
      e.preventDefault();
      cancelActiveConfirm();
      restoreOverlayFocus($("chat-input"));
      return;
    }
    if (e.key === "Escape" && undoLastModal && !undoLastModal.hidden) {
      e.preventDefault();
      closeUndoLastModal();
      return;
    }
    if (e.key === "Escape" && paletteOpen) {
      e.preventDefault();
      closePalette();
      return;
    }
    if (e.key === "Escape" && isOpen) {
      e.preventDefault();
      setOpen(false);
      restoreOverlayFocus($("btn-control-center"));
    }
  });

  const updateSelfImproveSetting = async (patch) => {
    const statusEl = $("cc-si-status");
    try {
      const res = await fetchJson("/api/self-improve/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      });
      if (statusEl) {
        statusEl.hidden = false;
        statusEl.className = "cc-status-msg";
        statusEl.textContent = "Settings updated (" + (res.active ? "Active" : "Paused") + ").";
      }
      await loadSelfImproveLive();
    } catch (err) {
      if (statusEl) {
        statusEl.hidden = false;
        statusEl.className = "cc-status-msg err";
        statusEl.textContent = "Setting blocked: " + (err && err.message ? err.message : String(err));
      }
      await loadSelfImproveLive();
    }
  };

  const siPausedEl = $("cc-si-paused-toggle");
  if (siPausedEl) {
    siPausedEl.addEventListener("change", () => {
      updateSelfImproveSetting({ paused: Boolean(siPausedEl.checked) });
    });
  }
  const siApprovalEl = $("cc-si-approval-toggle");
  if (siApprovalEl) {
    siApprovalEl.addEventListener("change", () => {
      updateSelfImproveSetting({ approval_required: Boolean(siApprovalEl.checked) });
    });
  }
  const siAntsEl = $("cc-si-ants-toggle");
  if (siAntsEl) {
    siAntsEl.addEventListener("change", () => {
      updateSelfImproveSetting({ share_via_ants: Boolean(siAntsEl.checked) });
    });
  }

  const siCycleBtn = $("cc-si-cycle-btn");
  if (siCycleBtn) {
    siCycleBtn.addEventListener("click", async () => {
      const statusEl = $("cc-si-status");
      try {
        const token = await requestInteractiveConfirmation({
          action: "self_improve_cycle",
          target: "self_improve_lab",
          title: "Run Sandboxed Self-Improvement Cycle",
          summary: "Execute one isolated bwrap observe-propose-measure cycle with watchdog auto-rollback.",
        });
        if (!token) return;
        const res = await fetchJson("/api/self-improve/cycle", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ confirmed: true, approval_token: token }),
        });
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "cc-status-msg";
          statusEl.textContent = "Cycle verdict: " + String(res.status || "done") + (res.reason ? " — " + String(res.reason) : "");
        }
        await loadSelfImproveLive();
      } catch (err) {
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "cc-status-msg err";
          statusEl.textContent = "Cycle failed: " + (err && err.message ? err.message : String(err));
        }
      }
    });
  }

  const siRollbackBtn = $("cc-si-rollback-btn");
  if (siRollbackBtn) {
    siRollbackBtn.addEventListener("click", async () => {
      const statusEl = $("cc-si-status");
      try {
        const token = await requestInteractiveConfirmation({
          action: "self_improve_rollback",
          target: "last_improvement",
          title: "Roll Back Last Self-Improvement",
          summary: "Restore the atomic snapshot from before the last applied self-improvement.",
        });
        if (!token) return;
        const res = await fetchJson("/api/self-improve/rollback", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ confirmed: true, approval_token: token }),
        });
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "cc-status-msg";
          statusEl.textContent = String(res.message || (res.rolled_back ? "Rolled back." : "Nothing to roll back."));
        }
        await loadSelfImproveLive();
      } catch (err) {
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "cc-status-msg err";
          statusEl.textContent = "Rollback failed: " + (err && err.message ? err.message : String(err));
        }
      }
    });
  }

  const updVerifyForm = $("cc-upd-verify-form");
  if (updVerifyForm) {
    updVerifyForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const inp = $("cc-upd-bundle-input");
      const statusEl = $("cc-upd-verify-status");
      const bundlePath = inp ? inp.value.trim() : "";
      try {
        const res = await fetchJson("/api/updates/verify", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ bundle_path: bundlePath }),
        });
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "cc-status-msg";
          statusEl.textContent = String(res.message || "Update bundle verified.");
        }
      } catch (err) {
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "cc-status-msg err";
          statusEl.textContent = "Verification failed: " + (err && err.message ? err.message : String(err));
        }
      }
    });
  }

  const helperToggleEl = $("cc-helper-enabled-toggle");
  if (helperToggleEl) {
    helperToggleEl.addEventListener("change", async () => {
      const statusEl = $("cc-helper-status");
      try {
        const res = await fetchJson("/api/helper/toggle", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: Boolean(helperToggleEl.checked) }),
        });
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "cc-status-msg";
          statusEl.textContent = res.enabled
            ? "Manual-Mode Struggle Helper enabled (local-only, sensitive windows redacted)."
            : "Manual-Mode Struggle Helper disabled.";
        }
        await loadHelperStatus();
      } catch (err) {
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "cc-status-msg err";
          statusEl.textContent = "Helper toggle failed: " + (err && err.message ? err.message : String(err));
        }
      }
    });
  }

  const gamesForm = $("cc-games-check-form");
  if (gamesForm) {
    gamesForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const input = $("cc-games-query");
      const box = $("cc-games-check-result");
      const q = (input ? input.value : "").trim();
      if (!q) return;
      if (box) {
        box.hidden = false;
        box.replaceChildren(el("div", "cc-meta", "Checking signed ProtonDB dataset..."));
      }
      try {
        const res = await fetchJson("/api/games/check?q=" + encodeURIComponent(q));
        renderGameCheckResult(res);
      } catch (err) {
        if (box) {
          box.hidden = false;
          box.replaceChildren(el("div", "cc-status-msg err", "Check failed: " + String(err.message || err)));
        }
      }
    });
  }

  const clipClearBtn = $("cc-clip-clear-btn");
  if (clipClearBtn) {
    clipClearBtn.addEventListener("click", async () => {
      const statusEl = $("cc-clip-status");
      try {
        const token = await requestInteractiveConfirmation({
          action: "clipboard_clear",
          target: "clipboard_history",
          title: "Clear Clipboard History",
          summary: "Wipe local Secret-Safe Clipboard history entries on this machine.",
        });
        if (!token) return;
        const res = await fetchJson("/api/clipboard/clear", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ confirmed: true, approval_token: token }),
        });
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "cc-status-msg";
          statusEl.textContent = "Cleared " + String(res.cleared || 0) + " clipboard entries (" + String(res.remaining || 0) + " remaining).";
        }
        await loadClipboardStatus();
      } catch (err) {
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "cc-status-msg err";
          statusEl.textContent = "Clear failed: " + String(err.message || err);
        }
      }
    });
  }

  // Expose minimal safe hook for programmatic verification / accessibility
  // --- Pick Up Where I Left Off (session continuity) ---
  let resumeLatestId = "";

  const loadResumeLive = async () => {
    const box = $("cc-resume-list");
    if (!box) return;
    try {
      const data = await fetchJson("/api/resume/live");
      const sessions = Array.isArray(data.sessions) ? data.sessions : [];
      const badgeEl = $("cc-resume-count-badge");
      if (badgeEl) badgeEl.textContent = String(data.count || 0);
      const latest = data.latest || null;
      resumeLatestId = latest ? String(latest.snapshot_id || "") : "";
      const restoreBtn = $("cc-resume-restore-btn");
      if (restoreBtn) restoreBtn.disabled = !resumeLatestId;
      if (!sessions.length) {
        box.replaceChildren(el("p", "cc-empty", "No saved sessions yet. Use 'Save current session' to record one."));
        return;
      }
      const rows = sessions.map((sn) => {
        const row = el("div", "cc-item");
        const left = el("div");
        const ws = sn.workspace ? " • workspace " + String(sn.workspace) : "";
        left.appendChild(el("div", "cc-item-title", String(sn.topic || "Working session") + " (" + String(sn.snapshot_id || "") + ")"));
        left.appendChild(el("div", "cc-meta", String(sn.timestamp || "") + ws + " • " + String(sn.mode || "normal") + " mode"));
        left.appendChild(el("div", "cc-meta", String(sn.summary || "")));
        const c = sn.counts || {};
        left.appendChild(
          el(
            "div",
            "cc-meta",
            String(c.windows || 0) + " window(s) • " + String(c.documents || 0) + " document(s) • " +
              String(c.browser_tabs || 0) + " tab(s) • " + String(c.terminals || 0) + " terminal(s) • " +
              String(c.goals_in_progress || 0) + " task(s)" +
              (sn.notes ? " • notes: " + String(sn.notes) : "")
          )
        );
        row.appendChild(left);
        row.appendChild(badge(sn.crash_recovery ? "Crash recovery" : "Saved", sn.crash_recovery ? "warn" : "ok"));
        return row;
      });
      const restored = data.last_restored;
      if (restored && restored.snapshot_id) {
        rows.push(el("p", "cc-meta", "Last resumed: " + String(restored.snapshot_id) + " at " + String(restored.restored_at || "")));
      }
      box.replaceChildren(...rows);
    } catch (err) {
      renderError(box, "Saved sessions unavailable", err);
    }
  };

  const captureResumeSession = async () => {
    showStatus("cc-resume-status", "Saving current session...", false);
    try {
      const data = await fetchJson("/api/resume/capture", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      showStatus("cc-resume-status", String(data.message || "Session saved."), false);
      await loadResumeLive();
    } catch (err) {
      showStatus("cc-resume-status", "Save failed: " + (err && err.message ? err.message : String(err)), true);
    }
  };

  const restoreResumeSession = async () => {
    const sid = resumeLatestId;
    if (!sid) {
      showStatus("cc-resume-status", "No saved session to resume.", false);
      return;
    }
    try {
      const token = await requestInteractiveConfirmation({
        action: "resume_restore",
        target: sid,
        title: "Resume Saved Session",
        summary: "Resume saved session '" + sid + "'. Nothing is restored until you confirm.",
      });
      if (!token) {
        showStatus("cc-resume-status", "Resume cancelled. Nothing was changed.", false);
        return;
      }
      const data = await fetchJson("/api/resume/restore", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-SiOS-Approval-Token": token },
        body: JSON.stringify({ snapshot_id: sid, confirmed: true, approval_token: token }),
      });
      showStatus("cc-resume-status", String(data.message || "Session resumed."), false);
      await loadResumeLive();
    } catch (err) {
      showStatus("cc-resume-status", "Resume blocked: " + (err && err.message ? err.message : String(err)), true);
    }
  };

  const resumeCaptureBtn = $("cc-resume-capture-btn");
  if (resumeCaptureBtn) resumeCaptureBtn.addEventListener("click", () => captureResumeSession());
  const resumeRestoreBtn = $("cc-resume-restore-btn");
  if (resumeRestoreBtn) resumeRestoreBtn.addEventListener("click", () => restoreResumeSession());

  // --- Profiles & Access: local profiles + live accessibility (ADR 0091) ---
  const applyAccessibility = (settings) => {
    const root = document.documentElement;
    const st = settings || {};
    if (st.reduced_motion === true) root.setAttribute("data-reduced-motion", "true");
    else root.removeAttribute("data-reduced-motion");
    if (st.high_contrast === true) root.setAttribute("data-high-contrast", "true");
    else root.removeAttribute("data-high-contrast");
    const scale = Number(st.text_scale);
    if (Number.isFinite(scale) && Math.abs(scale - 1) > 0.001) {
      root.style.setProperty("--sios-font-scale", String(scale));
      root.setAttribute("data-text-scaled", "true");
    } else {
      root.style.removeProperty("--sios-font-scale");
      root.removeAttribute("data-text-scaled");
    }
    if (st.spoken_replies === true) root.setAttribute("data-spoken-replies", "true");
    else root.removeAttribute("data-spoken-replies");
    window.__siosAccessibility = st;
  };

  const loadAccessibilityLive = async () => {
    try {
      const data = await fetchJson("/api/accessibility/live");
      const st = data.settings || {};
      applyAccessibility(st);
      const setChecked = (id, v) => {
        const node = $(id);
        if (node) node.checked = v === true;
      };
      setChecked("cc-a11y-high-contrast", st.high_contrast);
      setChecked("cc-a11y-reduced-motion", st.reduced_motion);
      setChecked("cc-a11y-spoken-replies", st.spoken_replies);
      const range = $("cc-a11y-text-scale");
      const scale = Number(st.text_scale || 1);
      if (range) range.value = String(scale);
      const val = $("cc-a11y-text-scale-value");
      if (val) val.textContent = scale.toFixed(2);
    } catch (err) {
      const box = $("cc-a11y-status");
      if (box && activeTab === "profiles") showStatus("cc-a11y-status", "Accessibility settings unavailable", true);
    }
  };

  const saveAccessibility = async (patch) => {
    try {
      const data = await fetchJson("/api/accessibility/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      });
      applyAccessibility(data.settings || {});
      showStatus("cc-a11y-status", String(data.message || "Accessibility settings saved."), false);
      await loadAccessibilityLive();
    } catch (err) {
      showStatus("cc-a11y-status", "Could not save: " + (err && err.message ? err.message : String(err)), true);
      await loadAccessibilityLive();
    }
  };

  [
    ["cc-a11y-high-contrast", "high_contrast"],
    ["cc-a11y-reduced-motion", "reduced_motion"],
    ["cc-a11y-spoken-replies", "spoken_replies"],
  ].forEach(([id, key]) => {
    const node = $(id);
    if (node) node.addEventListener("change", () => saveAccessibility({ [key]: Boolean(node.checked) }));
  });
  const scaleRange = $("cc-a11y-text-scale");
  if (scaleRange) {
    scaleRange.addEventListener("input", () => {
      const val = $("cc-a11y-text-scale-value");
      if (val) val.textContent = Number(scaleRange.value).toFixed(2);
    });
    scaleRange.addEventListener("change", () => saveAccessibility({ text_scale: Number(scaleRange.value) }));
  }

  const switchProfile = async (pid, name) => {
    try {
      const token = await requestInteractiveConfirmation({
        action: "profile_switch",
        target: pid,
        title: "Switch Profile",
        summary: "Switch the active profile to '" + name + "'. Nothing changes until you confirm.",
        requirePin: true,
      });
      if (!token) {
        showStatus("cc-profiles-status", "Profile switch cancelled. Nothing was changed.", false);
        return;
      }
      const data = await fetchJson("/api/profiles/switch", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-SiOS-Approval-Token": token },
        body: JSON.stringify({ profile_id: pid, pin: lastConfirmPin, confirmed: true, approval_token: token }),
      });
      showStatus("cc-profiles-status", String(data.message || "Profile switched."), false);
    } catch (err) {
      showStatus("cc-profiles-status", "Profile switch blocked: " + (err && err.message ? err.message : String(err)), true);
    }
    await loadProfilesLive();
    await loadHeaderProfiles();
  };

  // --- Unified header profile switcher (ADR 0092) ---
  // The Breath Evolved header dropdown lists the real profiles from
  // GET /api/profiles/live and routes every change through the same
  // frosted-glass two-step confirmation + POST /api/profiles/switch.
  const loadHeaderProfiles = async () => {
    const sel = $("family-select");
    if (!sel) return;
    try {
      // Uses the read-only legacy view so Control Center tab data stays lazy-loaded.
      const data = await fetchJson("/api/family");
      const profiles = Array.isArray(data.profile_details) ? data.profile_details : [];
      const activeId = String(data.active_profile || "");
      const active = profiles.find((pr) => String(pr.profile_id || "") === activeId) || null;
      const activeRestricted = Boolean(active && active.restricted);
      const options = [];
      if (!profiles.length) {
        const none = el("option", "", "No profiles");
        none.value = "";
        options.push(none);
      }
      profiles.forEach((pr) => {
        const pid = String(pr.profile_id || "");
        const opt = el("option", "", String(pr.name || pid) + " (" + String(pr.role || "") + ")");
        opt.value = pid;
        opt.setAttribute("data-profile-option", pid);
        const privileged = pr.role === "owner" || pr.role === "member";
        if (activeRestricted && privileged && pid !== activeId) {
          opt.disabled = true;
          opt.title = "Restricted profiles cannot switch to an owner or member profile.";
        }
        if (pid === activeId) opt.selected = true;
        options.push(opt);
      });
      sel.replaceChildren(...options);
      sel.disabled = profiles.length === 0;
      sel.dataset.activeProfile = activeId;
      sel.value = activeId;
    } catch (_err) {
      sel.disabled = true;
    }
  };

  const headerSelect = $("family-select");
  if (headerSelect) {
    headerSelect.addEventListener("change", async () => {
      const pid = String(headerSelect.value || "");
      const prev = String(headerSelect.dataset.activeProfile || "");
      const idx = headerSelect.selectedIndex;
      const label = idx >= 0 && headerSelect.options[idx] ? String(headerSelect.options[idx].textContent || pid) : pid;
      headerSelect.value = prev;
      if (!pid || pid === prev) return;
      await switchProfile(pid, label);
      headerSelect.value = String(headerSelect.dataset.activeProfile || "");
    });
  }
  loadHeaderProfiles();

  const loadProfilesLive = async () => {
    const box = $("cc-profiles-list");
    if (!box) return;
    try {
      const data = await fetchJson("/api/profiles/live");
      const profiles = Array.isArray(data.profiles) ? data.profiles : [];
      const badgeEl = $("cc-profiles-count-badge");
      if (badgeEl) badgeEl.textContent = String(data.count || 0);
      const active = data.active || null;
      const activeRestricted = Boolean(active && active.restrictions && active.restrictions.restricted);
      if (!profiles.length) {
        box.replaceChildren(el("p", "cc-empty", "No local family profiles are set up on this PC yet."));
      } else {
        const rows = profiles.map((pr) => {
          const row = el("div", "cc-item");
          row.setAttribute("data-profile-id", String(pr.profile_id || ""));
          const left = el("div");
          const r = pr.restrictions || {};
          left.appendChild(el("div", "cc-item-title", String(pr.name || pr.profile_id || "")));
          const bits = ["role " + String(pr.role || "")];
          if (r.kid_safe) bits.push("kid-safe");
          else if (r.restricted) bits.push("restricted");
          if (r.screen_time_minutes !== null && r.screen_time_minutes !== undefined) {
            bits.push("screen time " + String(r.screen_time_minutes) + " min");
          }
          if (r.install_requires_guardian) bits.push("installs need guardian");
          left.appendChild(el("div", "cc-meta", bits.join(" • ")));
          row.appendChild(left);
          if (pr.active) {
            row.appendChild(badge("Active", "ok"));
          } else {
            const privileged = pr.role === "owner" || pr.role === "member";
            const btn = el("button", "mini-btn cc-profile-switch-btn", "Switch");
            btn.type = "button";
            btn.setAttribute("data-profile-switch", String(pr.profile_id || ""));
            if (activeRestricted && privileged) {
              btn.disabled = true;
              btn.title = "Restricted profiles cannot switch to an owner or member profile.";
            }
            btn.addEventListener("click", () => switchProfile(String(pr.profile_id || ""), String(pr.name || "")));
            row.appendChild(btn);
          }
          return row;
        });
        box.replaceChildren(...rows);
      }
      const imp = $("cc-old-os-import");
      if (imp) {
        const o = data.old_os_import || {};
        imp.textContent = "Old-OS file import: optional (never required) • state " + String(o.state || "pending");
      }
    } catch (err) {
      renderError(box, "Profiles unavailable", err);
    }
  };

  loadAccessibilityLive();

  const KNOWN_TABS = new Set(Object.keys(TAB_LOADERS));
  const openTab = (tabId) => {
    if (!KNOWN_TABS.has(tabId)) return false;
    setOpen(true);
    setTab(tabId);
    return true;
  };

  const renderPlanCard = (plan) => {
    const host = $("plan-card-host");
    if (!host || !plan || typeof plan !== "object") return;

    const card = el("article", "plan-card");
    card.setAttribute("data-plan-id", String(plan.plan_id || ""));
    card.setAttribute("data-plan-status", String(plan.status || "preview"));

    const head = el("div", "plan-card-head");
    const titleWrap = el("div", "plan-card-title-wrap");
    titleWrap.appendChild(el("h3", "plan-card-title", String(plan.goal || "Task Plan")));
    titleWrap.appendChild(el("p", "plan-card-summary", String(plan.summary || "")));
    const statusText = String(plan.status || "preview");
    const statusClass =
      statusText === "done" ? "badge on" :
      statusText === "blocked" ? "badge off" :
      statusText === "undone" ? "badge" : "badge cc-badge-warn";
    head.appendChild(titleWrap);
    head.appendChild(el("span", statusClass, statusText.toUpperCase()));
    card.appendChild(head);

    const list = el("ol", "plan-steps-list");
    const steps = Array.isArray(plan.steps) ? plan.steps : [];
    steps.forEach((step, idxNum) => {
      const li = el("li", "plan-step-row");
      li.setAttribute("data-step-status", String(step.status || "pending"));
      const top = el("div", "plan-step-top");
      top.appendChild(el("span", "plan-step-title", String(idxNum + 1) + ". " + String(step.title || "Step")));
      const st = String(step.status || "pending");
      const stCls = st === "done" ? "badge on" : (st === "blocked" ? "badge off" : "badge");
      top.appendChild(el("span", stCls, st));
      li.appendChild(top);
      if (step.description) {
        li.appendChild(el("div", "plan-step-desc", String(step.description)));
      }
      if (step.detail) {
        li.appendChild(el("div", "plan-step-detail", String(step.detail)));
      }
      list.appendChild(li);
    });
    card.appendChild(list);

    const statusLine = el("div", "plan-status-msg", String(plan.result_summary || ""));
    if (!plan.result_summary) statusLine.hidden = true;
    card.appendChild(statusLine);

    const actions = el("div", "plan-actions");

    if (statusText === "preview") {
      const runBtn = el("button", "glass-bar-submit", "Run plan");
      runBtn.type = "button";
      runBtn.id = "plan-run-btn";
      runBtn.addEventListener("click", async () => {
        runBtn.disabled = true;
        try {
          let confirmToken = "";
          if (plan.requires_confirmation) {
            const approved = await requestInteractiveConfirmation({
              action: "plan_execute",
              target: String(plan.plan_id || ""),
              summary: String(plan.summary || "Run this multi-step plan"),
              title: "Confirm Task Plan",
            });
            if (!approved) {
              runBtn.disabled = false;
              return;
            }
            confirmToken = approved;
          }
          const body = { plan_id: String(plan.plan_id || "") };
          if (confirmToken) body.confirm_token = confirmToken;
          const res = await fetchJson("/api/plan/execute", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
          });
          if (res && res.plan) {
            renderPlanCard(res.plan);
          }
        } catch (err) {
          statusLine.hidden = false;
          statusLine.textContent = "Could not run plan: " + String(err && err.message ? err.message : err);
          runBtn.disabled = false;
        }
      });
      actions.appendChild(runBtn);
    }

    if (plan.undo_available) {
      const undoBtn = el("button", "mini-btn", "Undo");
      undoBtn.type = "button";
      undoBtn.id = "plan-undo-btn";
      undoBtn.addEventListener("click", async () => {
        undoBtn.disabled = true;
        try {
          const approved = await requestInteractiveConfirmation({
            action: "plan_undo",
            target: String(plan.plan_id || "latest"),
            summary: "Undo: " + String(plan.summary || "Restore prior state"),
            title: "Confirm Plan Undo",
          });
          if (!approved) {
            undoBtn.disabled = false;
            return;
          }
          const res = await fetchJson("/api/plan/undo", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ plan_id: String(plan.plan_id || ""), confirm_token: approved }),
          });
          if (res && res.plan) {
            renderPlanCard(res.plan);
          } else {
            statusLine.hidden = false;
            statusLine.textContent = String((res && res.summary) || "Undone.");
          }
        } catch (err) {
          statusLine.hidden = false;
          statusLine.textContent = "Undo failed: " + String(err && err.message ? err.message : err);
          undoBtn.disabled = false;
        }
      });
      actions.appendChild(undoBtn);
    }

    const cancelBtn = el("button", "mini-btn", statusText === "preview" ? "Cancel" : "Close");
    cancelBtn.type = "button";
    cancelBtn.id = "plan-cancel-btn";
    cancelBtn.addEventListener("click", () => {
      host.hidden = true;
      host.replaceChildren();
    });
    actions.appendChild(cancelBtn);

    card.appendChild(actions);
    host.replaceChildren(card);
    host.hidden = false;
  };

  const previewPlanRequest = async (requestText) => {
    const clean = String(requestText || "").trim();
    if (!clean) return null;
    try {
      const res = await fetchJson("/api/plan/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ request: clean }),
      });
      if (res && res.plan) {
        renderPlanCard(res.plan);
        return res.plan;
      }
    } catch (err) {
      const host = $("plan-card-host");
      if (host) {
        const box = el("article", "plan-card");
        box.appendChild(el("p", "plan-status-msg", "Plan preview failed: " + String(err && err.message ? err.message : err)));
        host.replaceChildren(box);
        host.hidden = false;
      }
    }
    return null;
  };


  // --- Run Anything & PC Tuning (Games & Devices tab, ADR 0101) ---
  const renderTuningProfile = (data) => {
    if (!data) return;
    const badge = $("cc-tune-tier-badge");
    const summary = $("cc-tune-summary");
    const limits = $("cc-tune-limits");
    const active = String(data.profile || "balanced");
    if (badge) {
      const hw = data.hardware || {};
      badge.textContent = String(data.hardware_tier || "Mid") + " PC · " + String(hw.cores || "?") + " core(s), " + String(hw.ram_gb || "?") + " GB";
    }
    if (summary) {
      summary.textContent = String(data.what_this_pc_can_run || data.plain_summary || "");
    }
    if (limits) {
      const runtimes = Array.isArray(data.available_runtimes) ? data.available_runtimes : [];
      const rtText = runtimes.length ? "Ready locally: " + runtimes.slice(0, 8).join(", ") : "No extra runtimes detected yet";
      limits.textContent =
        "Profile: " + String(data.label || active) +
        " · Workers: " + String(data.max_background_workers || 1) +
        " · Animations: " + (data.animations_enabled ? "On" : "Off") +
        " · " + rtText;
    }
    document.querySelectorAll(".cc-tune-pill").forEach((btn) => {
      const isMatch = btn.getAttribute("data-tune-profile") === active;
      btn.setAttribute("aria-pressed", String(isMatch));
      btn.classList.toggle("active", isMatch);
    });
  };

  const renderWindowsSupportStatus = (data) => {
    // Local Windows app support readiness (ADR 0199), shown only when this tab is opened.
    const statusEl = $("cc-tune-status");
    const anchor = statusEl || $("cc-compat-result");
    if (!anchor || !anchor.parentNode) return;
    let el = $("cc-windows-support-status");
    if (!el) {
      el = document.createElement("div");
      el.id = "cc-windows-support-status";
      el.className = "cc-status-msg";
      anchor.parentNode.insertBefore(el, anchor.nextSibling);
    }
    const ws = data && data.windows_support ? data.windows_support : null;
    el.textContent = ws && ws.message ? "Windows apps: " + String(ws.message) : "";
    el.hidden = !el.textContent;
  };

  const loadCompatTunerLive = async () => {
    const statusEl = $("cc-tune-status");
    try {
      const data = await fetchJson("/api/compat/profile");
      renderTuningProfile(data);
      renderWindowsSupportStatus(data);
      if (statusEl) statusEl.hidden = true;
    } catch (err) {
      if (statusEl) {
        statusEl.hidden = false;
        statusEl.className = "cc-status-msg err";
        statusEl.textContent = "Could not load PC tuning: " + String(err && err.message ? err.message : err);
      }
    }
  };

  document.querySelectorAll(".cc-tune-pill").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const profile = btn.getAttribute("data-tune-profile");
      const statusEl = $("cc-tune-status");
      if (!profile) return;
      try {
        const res = await fetchJson("/api/compat/profile", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ profile }),
        });
        renderTuningProfile(res);
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "cc-status-msg";
          statusEl.textContent = String(res.plain_summary || ("Switched to " + profile + " mode."));
        }
      } catch (err) {
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "cc-status-msg err";
          statusEl.textContent = "Could not update tuning: " + String(err && err.message ? err.message : err);
        }
      }
    });
  });

  const renderCompatAdvice = (advice, errorMsg) => {
    const box = $("cc-compat-result");
    if (!box) return;
    box.replaceChildren();
    if (!advice && errorMsg) {
      box.appendChild(el("p", "cc-status-msg err", String(errorMsg)));
      box.hidden = false;
      return;
    }
    if (!advice) {
      box.hidden = true;
      return;
    }
    const head = el("div", "cc-section-head");
    head.appendChild(el("strong", "", String(advice.target || "Compatibility Check")));
    const fitLabel = advice.blocked
      ? "Blocked"
      : (advice.hardware_fit === "great" ? "Great fit" : (advice.hardware_fit === "heavy_for_this_pc" ? "Heavy for this PC" : "OK fit"));
    head.appendChild(el("span", "badge", fitLabel + " · " + String(advice.strategy || "")));
    box.appendChild(head);
    box.appendChild(el("p", "", String(advice.plain_summary || "")));
    if (advice.hardware_note) {
      box.appendChild(el("p", "cc-meta", String(advice.hardware_note)));
    }
    if (Array.isArray(advice.missing_runtimes) && advice.missing_runtimes.length) {
      box.appendChild(el("p", "cc-meta", "Needs setup (on demand only): " + advice.missing_runtimes.join(", ")));
    }
    if (Array.isArray(advice.dry_run_steps) && advice.dry_run_steps.length) {
      const list = document.createElement("ul");
      list.className = "cc-list";
      advice.dry_run_steps.forEach((step) => {
        const li = document.createElement("li");
        li.textContent = String(step);
        list.appendChild(li);
      });
      box.appendChild(list);
    }
    box.hidden = false;
  };

  const compatForm = $("cc-compat-check-form");
  if (compatForm) {
    compatForm.addEventListener("submit", async (evt) => {
      evt.preventDefault();
      const input = $("cc-compat-target");
      const target = input ? String(input.value || "").trim() : "";
      if (!target) return;
      try {
        const res = await fetchJson("/api/compat/check", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ target }),
        });
        renderCompatAdvice(res && res.advice, res && res.error);
      } catch (err) {
        renderCompatAdvice(null, err && err.message ? err.message : String(err));
      }
    });
  }


  // --- My Shortcuts & First-Week Adaptation Digest (Rewind & Focus tab, ADR 0102) ---
  const formatShortcutStep = (action) => {
    if (!action || typeof action !== "object") return "Safe step";
    const t = String(action.type || "");
    if (t === "set_interface_mode") return "Switch to " + String(action.value || "") + " mode";
    if (t === "set_tune_profile") return "Set power to " + String(action.value || "");
    if (t === "health_summary") return "Check system health";
    if (t === "compat_check") return "Check compatibility for " + String(action.target || "");
    if (t === "plan_preview") return "Preview plan: " + String(action.goal || "");
    return "Safe step";
  };

  const renderShortcutsAndDigest = (data) => {
    const badge = $("cc-shortcuts-count-badge");
    const digestEl = $("cc-adaptation-digest");
    const listEl = $("cc-shortcuts-list");
    const items = Array.isArray(data && data.shortcuts) ? data.shortcuts : [];
    const digest = data && data.digest ? data.digest : null;

    if (badge) badge.textContent = String(items.length);

    if (digestEl && digest) {
      digestEl.textContent = "";
      const heading = el("strong", "", "How SiOS adapted to you: ");
      digestEl.appendChild(heading);
      const sentences = Array.isArray(digest.sentences) ? digest.sentences.slice(0, 3) : [];
      const body = sentences.length ? sentences.join(" ") : String(digest.summary || "");
      digestEl.appendChild(document.createTextNode(body));
    }

    if (!listEl) return;
    listEl.textContent = "";
    if (!items.length) {
      const empty = el("p", "cc-empty", "No personal shortcuts yet. Teach SiOS one above using plain English.");
      listEl.appendChild(empty);
      return;
    }

    items.forEach((sc) => {
      const row = el("div", "cc-row");
      const info = el("div", "cc-row-main");
      const title = el("strong", "", String(sc.name || "Shortcut"));
      const actions = Array.isArray(sc.actions) ? sc.actions : [];
      const stepsText = actions.map(formatShortcutStep).join(" · ");
      const runs = Number(sc.run_count || 0);
      const meta = el("div", "cc-meta", stepsText + (runs > 0 ? " (" + String(runs) + " run(s))" : ""));
      info.appendChild(title);
      info.appendChild(meta);

      const btns = el("div", "cc-btn-row");
      const runBtn = el("button", "mini-btn", "Run");
      runBtn.type = "button";
      runBtn.setAttribute("data-shortcut-run", String(sc.id || ""));
      runBtn.addEventListener("click", async () => {
        const statusEl = $("cc-shortcuts-status");
        runBtn.disabled = true;
        try {
          const res = await fetchJson("/api/shortcuts/run", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ id: sc.id }),
          });
          if (statusEl) {
            statusEl.hidden = false;
            statusEl.className = "cc-status-msg";
            statusEl.textContent = String(res.summary || "Shortcut ran.");
          }
          await loadShortcutsLive();
        } catch (err) {
          if (statusEl) {
            statusEl.hidden = false;
            statusEl.className = "cc-status-msg err";
            statusEl.textContent = "Could not run shortcut: " + String(err && err.message ? err.message : err);
          }
        } finally {
          runBtn.disabled = false;
        }
      });

      const delBtn = el("button", "mini-btn", "Remove");
      delBtn.type = "button";
      delBtn.setAttribute("data-shortcut-delete", String(sc.id || ""));
      delBtn.addEventListener("click", async () => {
        const statusEl = $("cc-shortcuts-status");
        try {
          const token = await requestInteractiveConfirmation({
            action: "shortcut_delete",
            target: String(sc.id || ""),
            title: "Remove Personal Shortcut",
            summary: "Remove shortcut '" + String(sc.name || "") + "'? You can teach it again anytime.",
          });
          if (!token) return;
          const res = await fetchJson("/api/shortcuts/delete", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ id: sc.id, confirm_token: token }),
          });
          if (statusEl) {
            statusEl.hidden = false;
            statusEl.className = "cc-status-msg";
            statusEl.textContent = "Removed shortcut '" + String(res.deleted_name || sc.name || "") + "'.";
          }
          await loadShortcutsLive();
        } catch (err) {
          if (statusEl) {
            statusEl.hidden = false;
            statusEl.className = "cc-status-msg err";
            statusEl.textContent = "Could not remove shortcut: " + String(err && err.message ? err.message : err);
          }
        }
      });

      btns.appendChild(runBtn);
      btns.appendChild(delBtn);
      row.appendChild(info);
      row.appendChild(btns);
      listEl.appendChild(row);
    });
  };

  const loadShortcutsLive = async () => {
    const statusEl = $("cc-shortcuts-status");
    try {
      const data = await fetchJson("/api/shortcuts/list");
      renderShortcutsAndDigest(data);
    } catch (err) {
      if (statusEl) {
        statusEl.hidden = false;
        statusEl.className = "cc-status-msg err";
        statusEl.textContent = "Could not load shortcuts: " + String(err && err.message ? err.message : err);
      }
    }
  };

  const shortcutForm = $("cc-shortcut-form");
  if (shortcutForm) {
    shortcutForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const input = $("cc-shortcut-input");
      const statusEl = $("cc-shortcuts-status");
      const sentence = input ? String(input.value || "").trim() : "";
      if (!sentence) return;
      try {
        const res = await fetchJson("/api/shortcuts/save", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ sentence }),
        });
        if (input) input.value = "";
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "cc-status-msg";
          statusEl.textContent = "Saved shortcut '" + String(res && res.shortcut ? res.shortcut.name : "") + "'.";
        }
        await loadShortcutsLive();
      } catch (err) {
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "cc-status-msg err";
          statusEl.textContent = String(err && err.message ? err.message : err);
        }
      }
    });
  }


  // --- Safe Space Cleanup & Smart File Actions (Files tab, ADR 0103) ---
  let lastStorageCandidates = [];

  const setStorageStatus = (msg, isErr) => {
    const statusEl = $("cc-storage-status");
    if (!statusEl) return;
    statusEl.hidden = !msg;
    statusEl.className = isErr ? "cc-status-msg err" : "cc-status-msg";
    statusEl.textContent = String(msg || "");
  };

  const selectedStorageIds = () => {
    const box = $("cc-storage-candidates");
    if (!box) return [];
    const checks = box.querySelectorAll("input[type='checkbox'][data-storage-id]:checked");
    const ids = [];
    checks.forEach((cb) => {
      const id = cb.getAttribute("data-storage-id");
      if (id) ids.push(id);
    });
    return ids;
  };

  const updateStorageCleanBtn = () => {
    const btn = $("cc-storage-clean-btn");
    if (btn) btn.disabled = selectedStorageIds().length === 0;
  };

  const renderStorageTrashBatches = (batches) => {
    const box = $("cc-storage-trash-list");
    if (!box) return;
    const list = Array.isArray(batches) ? batches : [];
    const restorable = list.filter((b) => b && b.restorable);
    if (!restorable.length) {
      box.replaceChildren(el("p", "cc-empty", "No reversible cleanup batches waiting to undo."));
      return;
    }
    const nodes = restorable.slice(0, 5).map((b) => {
      const row = el("div", "cc-item");
      const info = el("div", "cc-item-main");
      info.appendChild(el("div", "cc-item-title", "Trash batch " + String(b.batch_id || "")));
      info.appendChild(
        el(
          "div",
          "cc-item-sub",
          String(b.restorable_count || 0) + " file(s) • " + String(b.total_human || "0 B") + " • reversible"
        )
      );
      row.appendChild(info);
      const undoBtn = el("button", "mini-btn", "Undo");
      undoBtn.type = "button";
      undoBtn.setAttribute("data-storage-undo", String(b.batch_id || ""));
      undoBtn.addEventListener("click", async () => {
        try {
          const bid = String(b.batch_id || "");
          const token = await requestInteractiveConfirmation({
            action: "storage_undo",
            target: bid,
            title: "Restore Cleanup Batch",
            summary: "Restore " + String(b.restorable_count || 0) + " file(s) from " + bid + " back to their original folders?",
          });
          if (!token) return;
          const res = await fetchJson("/api/storage/undo", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ batch_id: bid, confirm_token: token }),
          });
          setStorageStatus(String(res && res.summary ? res.summary : "Batch restored."), false);
          await loadStorageScanLive();
        } catch (err) {
          setStorageStatus(String(err && err.message ? err.message : err), true);
        }
      });
      row.appendChild(undoBtn);
      return row;
    });
    box.replaceChildren(...nodes);
  };

  const renderStorageScan = (data) => {
    const badgeEl = $("cc-storage-usage-badge");
    const summaryEl = $("cc-storage-summary");
    const candBox = $("cc-storage-candidates");
    const disk = (data && data.disk) || {};
    if (badgeEl) {
      const pct = disk.used_percent !== undefined ? String(disk.used_percent) + "% used" : "ready";
      badgeEl.textContent = pct;
      badgeEl.className = Number(disk.used_percent || 0) >= 85 ? "badge warn" : "badge ok";
    }
    if (summaryEl && data && data.summary) {
      summaryEl.textContent = String(data.summary);
    }
    const cands = Array.isArray(data && data.candidates) ? data.candidates : [];
    lastStorageCandidates = cands;
    if (candBox) {
      if (!cands.length) {
        candBox.replaceChildren(el("p", "cc-empty", "No large, duplicate, or temporary files found in your standard folders."));
      } else {
        const rows = cands.slice(0, 12).map((item) => {
          const row = el("label", "cc-item");
          const cb = document.createElement("input");
          cb.type = "checkbox";
          cb.setAttribute("data-storage-id", String(item.id || ""));
          cb.addEventListener("change", updateStorageCleanBtn);
          row.appendChild(cb);
          const info = el("div", "cc-item-main");
          info.appendChild(el("div", "cc-item-title", String(item.name || "") + " (" + String(item.size_human || "") + ")"));
          info.appendChild(el("div", "cc-item-sub", String(item.reason || "")));
          row.appendChild(info);
          return row;
        });
        candBox.replaceChildren(...rows);
      }
    }
    updateStorageCleanBtn();
    renderStorageTrashBatches(data && data.trash_batches);
  };

  async function loadStorageScanLive() {
    try {
      const data = await fetchJson("/api/storage/scan");
      renderStorageScan(data);
    } catch (err) {
      setStorageStatus(String(err && err.message ? err.message : err), true);
    }
  }

  const storageScanBtn = $("cc-storage-scan-btn");
  if (storageScanBtn) {
    storageScanBtn.addEventListener("click", async () => {
      setStorageStatus("Scanning standard folders...", false);
      await loadStorageScanLive();
      setStorageStatus("", false);
    });
  }

  const storageCleanBtn = $("cc-storage-clean-btn");
  if (storageCleanBtn) {
    storageCleanBtn.addEventListener("click", async () => {
      const ids = selectedStorageIds();
      if (!ids.length) return;
      const target = ids.slice().sort().join(",");
      try {
        const token = await requestInteractiveConfirmation({
          action: "storage_clean",
          target,
          title: "Move Selected Files to Reversible Trash",
          summary: "Move " + String(ids.length) + " safe item(s) into reversible SiOS trash? You can undo this in one click.",
        });
        if (!token) return;
        const res = await fetchJson("/api/storage/clean", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ item_ids: ids, confirm_token: token }),
        });
        setStorageStatus(String(res && res.summary ? res.summary : "Moved to reversible trash."), false);
        await loadStorageScanLive();
      } catch (err) {
        setStorageStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const dropForm = $("cc-drop-advisor-form");
  if (dropForm) {
    dropForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const input = $("cc-drop-path-input");
      const out = $("cc-drop-result");
      const rawPath = input ? input.value.trim() : "";
      if (!rawPath || !out) return;
      try {
        const res = await fetchJson("/api/files/suggest-actions", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ path: rawPath }),
        });
        const wrap = el("div", "cc-preview-card");
        wrap.appendChild(el("div", "cc-item-title", String(res.plain_summary || "")));
        const actions = Array.isArray(res.actions) ? res.actions : [];
        actions.forEach((act) => {
          const item = el("div", "cc-item");
          const info = el("div", "cc-item-main");
          info.appendChild(el("div", "cc-item-title", String(act.label || "")));
          info.appendChild(el("div", "cc-item-sub", String(act.description || "")));
          item.appendChild(info);
          wrap.appendChild(item);
        });
        out.replaceChildren(wrap);
      } catch (err) {
        out.replaceChildren(el("p", "cc-empty", String(err && err.message ? err.message : err)));
      }
    });
  }

  // --- Fix It For Me & Help Companion (ADR 0104, lazy-loaded, DOM-safe) ---
  let companionEnabled = true;

  function setFixStatus(msg, isError) {
    const st = $("cc-fix-status");
    if (!st) return;
    st.textContent = String(msg || "");
    st.hidden = !msg;
    st.classList.toggle("error", Boolean(isError));
  }

  function renderTroubleshootDiagnosis(diag) {
    const host = $("cc-fix-result");
    if (!host || !diag || typeof diag !== "object") return;
    const wrap = el("div", "cc-preview-card");
    const head = el("div", "cc-item-title", String(diag.headline || "Diagnosis complete."));
    wrap.appendChild(head);
    wrap.appendChild(el("div", "cc-item-sub", "Category: " + String(diag.category || "general")));
    const fixes = Array.isArray(diag.suggested_fixes) ? diag.suggested_fixes : [];
    if (!fixes.length) {
      wrap.appendChild(el("p", "cc-empty", "No automatic fixes are needed right now."));
    } else {
      fixes.forEach((fx) => {
        const row = el("div", "cc-item");
        const info = el("div", "cc-item-main");
        info.appendChild(el("div", "cc-item-title", String(fx.label || fx.action_id || "Fix")));
        info.appendChild(el("div", "cc-item-sub", String(fx.plain_description || "")));
        const btn = el("button", "mini-btn", String(fx.label || "Apply Fix"));
        btn.type = "button";
        btn.setAttribute("data-fix-action", String(fx.action_id || ""));
        btn.addEventListener("click", async () => {
          btn.disabled = true;
          try {
            const res = await fetchJson("/api/troubleshoot/apply", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                action_id: fx.action_id,
                confirm_token: fx.confirm_token || "",
                params: fx.params || {},
              }),
            });
            setFixStatus(String(res && res.message ? res.message : "Fix applied safely."), false);
          } catch (err) {
            setFixStatus(String(err && err.message ? err.message : err), true);
            btn.disabled = false;
          }
        });
        row.appendChild(info);
        row.appendChild(btn);
        wrap.appendChild(row);
      });
    }
    host.replaceChildren(wrap);
  }

  async function runTroubleshootDiagnose(query, category) {
    setFixStatus("", false);
    const body = {};
    if (query) body.query = query;
    if (category) body.category = category;
    try {
      const diag = await fetchJson("/api/troubleshoot/diagnose", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      renderTroubleshootDiagnosis(diag);
    } catch (err) {
      setFixStatus(String(err && err.message ? err.message : err), true);
    }
  }

  function buildOfferNodes(offer, onDone) {
    const wrap = el("div", "cc-preview-card");
    wrap.appendChild(el("div", "cc-item-title", String(offer.step1_prompt || "Do you want some help?")));
    const step2 = el("div", "cc-item-sub", String(offer.step2_confirm || ""));
    step2.hidden = true;
    const actionsRow = el("div", "cc-actions-row");
    const yesStep1 = el("button", "glass-bar-submit", "Yes, show me");
    yesStep1.type = "button";
    const dismissBtn = el("button", "mini-btn", "No thanks");
    dismissBtn.type = "button";
    const acceptBtn = el("button", "glass-bar-submit", "Yes, that's what I wanted");
    acceptBtn.type = "button";
    acceptBtn.hidden = true;

    yesStep1.addEventListener("click", () => {
      step2.hidden = false;
      yesStep1.hidden = true;
      acceptBtn.hidden = false;
    });

    acceptBtn.addEventListener("click", async () => {
      acceptBtn.disabled = true;
      try {
        const res = await fetchJson("/api/companion/respond", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            action: "accept",
            offer_id: offer.offer_id,
            confirm_token: offer.confirm_token || "",
          }),
        });
        if (res && res.engine === "troubleshooter" && res.handoff) {
          renderTroubleshootDiagnosis(res.handoff);
        }
        setFixStatus("Companion handed off to " + String(res && res.engine ? res.engine : "troubleshooter") + ".", false);
        if (onDone) onDone();
      } catch (err) {
        setFixStatus(String(err && err.message ? err.message : err), true);
        acceptBtn.disabled = false;
      }
    });

    dismissBtn.addEventListener("click", async () => {
      try {
        await fetchJson("/api/companion/respond", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action: "dismiss", offer_id: offer.offer_id }),
        });
      } catch (_err) {
        // ignore dismiss errors
      }
      if (onDone) onDone();
    });

    actionsRow.appendChild(yesStep1);
    actionsRow.appendChild(acceptBtn);
    actionsRow.appendChild(dismissBtn);
    wrap.appendChild(step2);
    wrap.appendChild(actionsRow);
    return wrap;
  }

  function renderCompanionState(data) {
    const badge = $("cc-companion-badge");
    const toggleBtn = $("cc-companion-toggle-btn");
    const host = $("cc-companion-offer");
    companionEnabled = Boolean(data && data.enabled !== false);
    if (badge) {
      badge.textContent = companionEnabled ? "active" : "paused";
      badge.classList.toggle("off", !companionEnabled);
    }
    if (toggleBtn) {
      toggleBtn.textContent = companionEnabled ? "Pause Companion" : "Resume Companion";
    }
    if (!host) return;
    if (!companionEnabled) {
      host.replaceChildren(el("p", "cc-empty", "Help Companion is paused. Resume anytime."));
      return;
    }
    if (data && data.has_offer && data.offer) {
      host.replaceChildren(buildOfferNodes(data.offer, () => { loadCompanionStatusLive(); }));
    } else {
      host.replaceChildren(el("p", "cc-empty", "No active help offers right now (" + String((data && data.signal_count) || 0) + " local signal(s))."));
    }
  }

  async function loadCompanionStatusLive() {
    try {
      const data = await fetchJson("/api/companion/status");
      renderCompanionState(data);
    } catch (_err) {
      // stay quiet if offline
    }
  }

  const fixForm = $("cc-fix-form");
  if (fixForm) {
    fixForm.addEventListener("submit", (e) => {
      e.preventDefault();
      const inp = $("cc-fix-query");
      const q = inp ? inp.value.trim() : "";
      runTroubleshootDiagnose(q, q ? null : "general");
    });
  }
  const fixScanBtn = $("cc-fix-scan-btn");
  if (fixScanBtn) {
    fixScanBtn.addEventListener("click", () => { runTroubleshootDiagnose("", "general"); });
  }
  const compToggleBtn = $("cc-companion-toggle-btn");
  if (compToggleBtn) {
    compToggleBtn.addEventListener("click", async () => {
      try {
        await fetchJson("/api/companion/respond", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action: "toggle", enabled: !companionEnabled }),
        });
        await loadCompanionStatusLive();
      } catch (err) {
        setFixStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }
  const compClearBtn = $("cc-companion-clear-btn");
  if (compClearBtn) {
    compClearBtn.addEventListener("click", async () => {
      try {
        await fetchJson("/api/companion/respond", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action: "clear" }),
        });
        await loadCompanionStatusLive();
      } catch (err) {
        setFixStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  // Lightweight Hybrid/Manual-mode "Need help?" button (only queries on explicit click, zero eager polling)
  const hybridNeedHelpBtn = $("btn-hybrid-need-help");
  if (hybridNeedHelpBtn) {
    hybridNeedHelpBtn.addEventListener("click", async () => {
      const banner = $("companion-offer-banner");
      const body = $("companion-offer-banner-body");
      if (!banner || !body) return;
      try {
        let data = await fetchJson("/api/companion/status");
        if (!data || !data.has_offer) {
          data = await fetchJson("/api/companion/signal", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ event_type: "user_stuck", topic: "manual mode help" }),
          });
        }
        if (data && data.offer) {
          body.replaceChildren(
            buildOfferNodes(data.offer, () => {
              banner.hidden = true;
              banner.classList.remove("visible");
            })
          );
          banner.hidden = false;
          banner.classList.add("visible");
        }
      } catch (_err) {
        // stay quiet on error
      }
    });
  }

  // --- Quick Switches (Human Settings + Undo) & Live PC Explainer (ADR 0105) ---
  function applyHumanSettingsToDocument(st) {
    if (!st || typeof st !== "object") return;
    const root = document.documentElement;
    const size = String(st.text_size || "normal");
    if (size === "large") {
      root.setAttribute("data-text-size", "large");
      root.setAttribute("data-text-scaled", "true");
      root.style.setProperty("--sios-font-scale", "1.15");
    } else if (size === "extra_large") {
      root.setAttribute("data-text-size", "extra_large");
      root.setAttribute("data-text-scaled", "true");
      root.style.setProperty("--sios-font-scale", "1.3");
    } else {
      root.removeAttribute("data-text-size");
      root.removeAttribute("data-text-scaled");
      root.style.removeProperty("--sios-font-scale");
    }
    if (st.high_contrast === true) {
      root.setAttribute("data-high-contrast", "true");
    } else {
      root.removeAttribute("data-high-contrast");
    }
    if (st.warm_screen === true) {
      root.setAttribute("data-warm-screen", "true");
    } else {
      root.removeAttribute("data-warm-screen");
    }
  }

  function setHumanSettingsStatus(msg, isErr) {
    const box = $("cc-hs-status");
    if (!box) return;
    box.textContent = String(msg || "");
    box.hidden = !msg;
    box.classList.toggle("err", !!isErr);
  }

  function renderHumanSettings(data) {
    const host = $("cc-hs-controls");
    const undoBtn = $("cc-hs-undo-btn");
    const undoBadge = $("cc-hs-undo-badge");
    if (!host) return;
    const st = (data && data.settings) || {};
    const undoCount = Number((data && data.undo_count) || 0);
    if (undoBtn) undoBtn.disabled = !(data && data.can_undo);
    if (undoBadge) {
      undoBadge.textContent = undoCount + " undo";
      undoBadge.className = "badge " + (undoCount > 0 ? "ok" : "off");
    }

    const frag = document.createDocumentFragment();

    const makeChoiceCard = (title, key, choices, currentVal) => {
      const card = el("div", "cc-hs-item");
      card.appendChild(el("div", "cc-hs-label", title));
      const row = el("div", "cc-hs-btn-row");
      choices.forEach(([val, lbl]) => {
        const b = el("button", "mini-btn" + (currentVal === val ? " active" : ""), lbl);
        b.type = "button";
        b.setAttribute("data-hs-key", key);
        b.setAttribute("data-hs-val", String(val));
        b.addEventListener("click", () => applyHumanSettingStructured(key, val));
        row.appendChild(b);
      });
      card.appendChild(row);
      return card;
    };

    const makeToggleCard = (title, key, currentBool, onLabel, offLabel) => {
      const card = el("div", "cc-hs-item");
      card.appendChild(el("div", "cc-hs-label", title));
      const row = el("div", "cc-hs-btn-row");
      const b = el("button", "mini-btn" + (currentBool ? " active" : ""), currentBool ? onLabel : offLabel);
      b.type = "button";
      b.setAttribute("data-hs-key", key);
      b.setAttribute("data-hs-toggle", "true");
      b.addEventListener("click", () => applyHumanSettingStructured(key, !currentBool));
      row.appendChild(b);
      card.appendChild(row);
      return card;
    };

    frag.appendChild(makeChoiceCard("Text Size", "text_size", [["normal", "Normal"], ["large", "Large"], ["extra_large", "Extra Large"]], st.text_size));
    frag.appendChild(makeToggleCard("High Contrast", "high_contrast", !!st.high_contrast, "On", "Off"));
    frag.appendChild(makeToggleCard("Warm Screen", "warm_screen", !!st.warm_screen, "On", "Off"));
    frag.appendChild(makeToggleCard("Quiet Mode", "quiet_mode", !!st.quiet_mode, "On", "Off"));
    frag.appendChild(makeToggleCard("Voice Replies", "voice_muted", !!st.voice_muted, "Muted", "Active"));
    frag.appendChild(makeChoiceCard("Voice Speed", "voice_speed", [["slower", "Slower"], ["normal", "Normal"], ["faster", "Faster"]], st.voice_speed));
    frag.appendChild(makeChoiceCard("Interface Mode", "interface_mode", [["talk", "Talk"], ["hybrid", "Hybrid"], ["manual", "Manual"]], st.interface_mode));
    frag.appendChild(makeChoiceCard("Power Profile", "power_profile", [["eco", "Eco"], ["balanced", "Balanced"], ["full", "Full"]], st.power_profile));

    host.replaceChildren(frag);
  }

  async function loadHumanSettingsLive() {
    try {
      const data = await fetchJson("/api/settings/human");
      if (data && data.settings) {
        renderHumanSettings(data);
      }
    } catch (err) {
      setHumanSettingsStatus(String(err && err.message ? err.message : err), true);
    }
  }

  async function applyHumanSettingStructured(key, value) {
    try {
      const data = await fetchJson("/api/settings/human/apply", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key, value }),
      });
      if (data && data.settings) {
        applyHumanSettingsToDocument(data.settings);
        renderHumanSettings(data);
        setHumanSettingsStatus(data.message || "Updated.", false);
        loadExplainNowLive();
      }
    } catch (err) {
      setHumanSettingsStatus(String(err && err.message ? err.message : err), true);
    }
  }

  async function applyHumanSettingRequest(reqText) {
    const clean = String(reqText || "").trim();
    if (!clean) return;
    try {
      const data = await fetchJson("/api/settings/human/apply", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ request: clean }),
      });
      if (data && data.settings) {
        applyHumanSettingsToDocument(data.settings);
        renderHumanSettings(data);
        setHumanSettingsStatus(data.message || "Updated.", false);
        loadExplainNowLive();
      }
    } catch (err) {
      setHumanSettingsStatus(String(err && err.message ? err.message : err), true);
    }
  }

  function renderExplainNow(data) {
    const host = $("cc-explain-now-box");
    if (!host) return;
    if (!data || !data.ok) {
      host.replaceChildren(el("p", "cc-empty", "Live PC summary unavailable."));
      return;
    }
    const frag = document.createDocumentFragment();
    const lines = Array.isArray(data.summary_lines) ? data.summary_lines : [];
    lines.forEach((ln) => {
      frag.appendChild(el("p", "cc-meta", String(ln)));
    });
    const apps = Array.isArray(data.top_apps) ? data.top_apps : [];
    if (apps.length) {
      const ul = el("ul", "cc-list");
      apps.slice(0, 5).forEach((a) => {
        ul.appendChild(el("li", "", String(a.name) + " — " + String(a.memory_mb) + " MB (" + String(a.instances) + " proc)"));
      });
      frag.appendChild(ul);
    }
    if (data.network && data.network.plain) {
      frag.appendChild(el("p", "cc-meta", String(data.network.plain)));
    }
    host.replaceChildren(frag);
  }

  async function loadExplainNowLive() {
    try {
      const data = await fetchJson("/api/explain/now");
      renderExplainNow(data);
    } catch (_err) {
      const host = $("cc-explain-now-box");
      if (host) host.replaceChildren(el("p", "cc-empty", "Could not load live PC status."));
    }
  }

  const hsForm = $("cc-hs-form");
  if (hsForm) {
    hsForm.addEventListener("submit", (e) => {
      e.preventDefault();
      const inp = $("cc-hs-input");
      if (inp && inp.value.trim()) {
        applyHumanSettingRequest(inp.value.trim());
        inp.value = "";
      }
    });
  }
  const hsUndoBtn = $("cc-hs-undo-btn");
  if (hsUndoBtn) {
    hsUndoBtn.addEventListener("click", async () => {
      try {
        const data = await fetchJson("/api/settings/human/undo", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        if (data && data.settings) {
          applyHumanSettingsToDocument(data.settings);
          renderHumanSettings(data);
          setHumanSettingsStatus(data.message || "Undone.", false);
          loadExplainNowLive();
        }
      } catch (err) {
        setHumanSettingsStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }
  const hsResetBtn = $("cc-hs-reset-btn");
  if (hsResetBtn) {
    hsResetBtn.addEventListener("click", async () => {
      try {
        const data = await fetchJson("/api/settings/human/apply", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action: "reset_display" }),
        });
        if (data && data.settings) {
          applyHumanSettingsToDocument(data.settings);
          renderHumanSettings(data);
          setHumanSettingsStatus(data.message || "Display reset.", false);
        }
      } catch (err) {
        setHumanSettingsStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }
  const explainRefreshBtn = $("cc-explain-refresh-btn");
  if (explainRefreshBtn) {
    explainRefreshBtn.addEventListener("click", () => { loadExplainNowLive(); });
  }

  // --- Upgrade 32: Smart Workspaces & Everyday File Finder (ADR 0106, lazy & DOM-safe) ---
  const pendingWorkspaceDeletes = new Map();

  function setSmartWsStatus(msg, isError) {
    const box = $("cc-smart-ws-status");
    if (!box) return;
    box.textContent = String(msg || "");
    box.hidden = !msg;
    box.className = "cc-status-msg" + (isError ? " err" : " ok");
  }

  function setHumanFinderStatus(msg, isError) {
    const box = $("cc-human-finder-status");
    if (!box) return;
    box.textContent = String(msg || "");
    box.hidden = !msg;
    box.className = "cc-status-msg" + (isError ? " err" : " ok");
  }

  function renderSmartWorkspaces(data) {
    const listBox = $("cc-smart-ws-list");
    const countBadge = $("cc-smart-ws-count-badge");
    const undoBtn = $("cc-smart-ws-undo-btn");
    if (!listBox) return;
    const items = Array.isArray(data && data.smart_workspaces) ? data.smart_workspaces : [];
    const lastActive = (data && data.last_active) || "";
    const canUndo = Boolean(data && data.can_undo);
    if (countBadge) {
      countBadge.textContent = String(items.length) + " saved";
      countBadge.className = "badge" + (items.length ? " ok" : " off");
    }
    if (undoBtn) {
      undoBtn.disabled = !canUndo;
      undoBtn.title = (data && data.undo_summary) ? String(data.undo_summary) : "Undo last workspace switch";
    }
    if (!items.length) {
      listBox.replaceChildren(el("p", "cc-empty", "No Smart Workspaces saved yet. Save your current moment above."));
      return;
    }
    const frag = document.createDocumentFragment();
    items.forEach((ws) => {
      const card = el("div", "cc-list-card");
      const head = el("div", "cc-list-row");
      const title = el("strong", "", String(ws.name || ""));
      head.appendChild(title);
      if (ws.name && ws.name === lastActive) {
        head.appendChild(badge("last active", "ok"));
      }
      card.appendChild(head);
      if (ws.highlights) {
        card.appendChild(el("div", "cc-meta", String(ws.highlights)));
      }
      if (ws.note) {
        card.appendChild(el("div", "cc-meta", "Note: " + String(ws.note)));
      }
      if (ws.folder_label || ws.folder) {
        card.appendChild(el("div", "cc-meta", "Folder: " + String(ws.folder_label || ws.folder)));
      }
      const actions = el("div", "cc-actions-row");
      const resumeBtn = el("button", "mini-btn", "Resume");
      resumeBtn.type = "button";
      resumeBtn.setAttribute("data-smart-ws-resume", String(ws.name || ""));
      resumeBtn.addEventListener("click", async () => {
        await resumeSmartWorkspace(String(ws.name || ""));
      });
      actions.appendChild(resumeBtn);

      const wsName = String(ws.name || "");
      const hasToken = pendingWorkspaceDeletes.has(wsName);
      const delBtn = el("button", "mini-btn", hasToken ? "Confirm Delete" : "Delete");
      delBtn.type = "button";
      delBtn.setAttribute("data-smart-ws-delete", wsName);
      delBtn.addEventListener("click", async () => {
        await handleSmartWorkspaceDelete(wsName);
      });
      actions.appendChild(delBtn);

      card.appendChild(actions);
      frag.appendChild(card);
    });
    listBox.replaceChildren(frag);
  }

  async function refreshSmartWorkspacesLive() {
    // Called after a workspace mutation: reads started before it are stale.
    workspaceRenderedSeq = workspaceReadSeq;
    const seq = ++workspaceReadSeq;
    try {
      const data = await fetchJson("/api/workspaces");
      if (seq <= workspaceRenderedSeq) return;
      workspaceRenderedSeq = seq;
      renderWorkspacesState(data);
      renderSmartWorkspaces(data);
    } catch (err) {
      if (seq <= workspaceRenderedSeq) return;
      setSmartWsStatus(String(err && err.message ? err.message : err), true);
    }
  }

  async function resumeSmartWorkspace(name) {
    try {
      const payload = name ? { name } : {};
      const data = await fetchJson("/api/workspaces/resume", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (data && data.applied_state && data.applied_state.human_settings && typeof applyHumanSettingsToDocument === "function") {
        applyHumanSettingsToDocument(data.applied_state.human_settings);
      }
      setSmartWsStatus(String((data && data.message) || "Workspace resumed."), false);
      await refreshSmartWorkspacesLive();
    } catch (err) {
      setSmartWsStatus(String(err && err.message ? err.message : err), true);
    }
  }

  async function handleSmartWorkspaceDelete(name) {
    try {
      const existingToken = pendingWorkspaceDeletes.get(name);
      if (!existingToken) {
        const step1 = await fetchJson("/api/workspaces/delete", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name }),
        });
        if (step1 && step1.confirm_token) {
          pendingWorkspaceDeletes.set(name, String(step1.confirm_token));
          setSmartWsStatus("Click 'Confirm Delete' on '" + name + "' to remove it.", false);
          await refreshSmartWorkspacesLive();
        }
        return;
      }
      const step2 = await fetchJson("/api/workspaces/delete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, confirm_token: existingToken }),
      });
      pendingWorkspaceDeletes.delete(name);
      setSmartWsStatus(String((step2 && step2.message) || "Workspace deleted."), false);
      await refreshSmartWorkspacesLive();
    } catch (err) {
      pendingWorkspaceDeletes.delete(name);
      setSmartWsStatus(String(err && err.message ? err.message : err), true);
    }
  }

  function renderHumanFinderResults(data) {
    const box = $("cc-human-finder-results");
    const badgeEl = $("cc-human-finder-badge");
    if (!box) return;
    const matches = Array.isArray(data && data.matches) ? data.matches : [];
    if (badgeEl) {
      badgeEl.textContent = String(matches.length) + " match" + (matches.length === 1 ? "" : "es");
      badgeEl.className = "badge" + (matches.length ? " ok" : " off");
    }
    if (!matches.length) {
      box.replaceChildren(el("p", "cc-empty", String((data && data.summary) || "No matching files found.")));
      return;
    }
    const frag = document.createDocumentFragment();
    matches.forEach((m) => {
      const card = el("div", "cc-list-card");
      const head = el("div", "cc-list-row");
      head.appendChild(el("strong", "", String(m.name || "")));
      head.appendChild(badge(String(m.folder || "Safe"), "ok"));
      card.appendChild(head);
      card.appendChild(
        el(
          "div",
          "cc-meta",
          String(m.size_human || "") + " • " + String(m.modified_human || "") + " • " + String(m.relative_path || "")
        )
      );
      if (m.next_step) {
        card.appendChild(el("div", "cc-meta", "Suggested next step: " + String(m.next_step)));
      }
      frag.appendChild(card);
    });
    box.replaceChildren(frag);
  }

  async function runHumanFinder(query) {
    const clean = String(query || "").trim();
    if (!clean) {
      setHumanFinderStatus("Enter a plain-English file search first.", true);
      return;
    }
    try {
      const data = await fetchJson("/api/files/find", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ query: clean, limit: 10 }),
      });
      setHumanFinderStatus(String((data && data.summary) || ""), false);
      renderHumanFinderResults(data);
    } catch (err) {
      setHumanFinderStatus(String(err && err.message ? err.message : err), true);
    }
  }

  const smartWsSaveForm = $("cc-smart-ws-save-form");
  if (smartWsSaveForm) {
    smartWsSaveForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const nameEl = $("cc-smart-ws-name");
      const noteEl = $("cc-smart-ws-note");
      const folderEl = $("cc-smart-ws-folder");
      const nameVal = nameEl ? String(nameEl.value || "").trim() : "";
      const noteVal = noteEl ? String(noteEl.value || "").trim() : "";
      const folderVal = folderEl ? String(folderEl.value || "").trim() : "";
      if (!nameVal) {
        setSmartWsStatus("Give your workspace a short name first.", true);
        return;
      }
      try {
        const body = { name: nameVal, note: noteVal };
        if (folderVal) body.folder = folderVal;
        const data = await fetchJson("/api/workspaces/save", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        if (nameEl) nameEl.value = "";
        if (noteEl) noteEl.value = "";
        if (folderEl) folderEl.value = "";
        setSmartWsStatus(String((data && data.message) || "Workspace saved."), false);
        await refreshSmartWorkspacesLive();
      } catch (err) {
        setSmartWsStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const smartWsResumeLastBtn = $("cc-smart-ws-resume-last-btn");
  if (smartWsResumeLastBtn) {
    smartWsResumeLastBtn.addEventListener("click", () => { resumeSmartWorkspace(""); });
  }

  const smartWsUndoBtn = $("cc-smart-ws-undo-btn");
  if (smartWsUndoBtn) {
    smartWsUndoBtn.addEventListener("click", async () => {
      try {
        const data = await fetchJson("/api/workspaces/undo", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        if (data && data.restored_state && data.restored_state.human_settings && typeof applyHumanSettingsToDocument === "function") {
          applyHumanSettingsToDocument(data.restored_state.human_settings);
        }
        setSmartWsStatus(String((data && data.message) || "Workspace switch undone."), false);
        await refreshSmartWorkspacesLive();
      } catch (err) {
        setSmartWsStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const humanFinderForm = $("cc-human-finder-form");
  if (humanFinderForm) {
    humanFinderForm.addEventListener("submit", (ev) => {
      ev.preventDefault();
      const inp = $("cc-human-finder-input");
      runHumanFinder(inp ? inp.value : "");
    });
  }

  document.querySelectorAll(".cc-finder-chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      const q = chip.getAttribute("data-finder-query") || "";
      const inp = $("cc-human-finder-input");
      if (inp) inp.value = q;
      runHumanFinder(q);
    });
  });

  // ---- Upgrade 33: Smart Folder Organizer & Ready-to-Run Pre-Flight Check (ADR 0107) ----
  let pendingOrgConfirmToken = "";

  function setOrgStatus(msg, isErr) {
    const box = $("cc-org-status");
    if (!box) return;
    box.textContent = String(msg || "");
    box.className = "cc-status-msg" + (isErr ? " err" : "");
    box.hidden = !msg;
  }

  function setReadyStatus(msg, isErr) {
    const box = $("cc-ready-status");
    if (!box) return;
    box.textContent = String(msg || "");
    box.className = "cc-status-msg" + (isErr ? " err" : "");
    box.hidden = !msg;
  }

  function renderOrgPreview(data) {
    const box = $("cc-org-results");
    const badgeEl = $("cc-org-badge");
    const applyBtn = $("cc-org-apply-btn");
    if (!box) return;
    const moves = Array.isArray(data && data.moves) ? data.moves : [];
    pendingOrgConfirmToken = data && data.confirm_token ? String(data.confirm_token) : "";
    if (applyBtn) applyBtn.disabled = !pendingOrgConfirmToken;
    if (badgeEl) {
      badgeEl.textContent = moves.length ? String(moves.length) + " to tidy" : "tidy";
      badgeEl.className = "badge" + (moves.length ? " ok" : " off");
    }
    if (!moves.length) {
      box.replaceChildren(el("p", "cc-empty", String((data && data.summary) || "Folder is already tidy.")));
      return;
    }
    const frag = document.createDocumentFragment();
    moves.slice(0, 25).forEach((m) => {
      const card = el("div", "cc-list-card");
      const row = el("div", "cc-list-row");
      row.appendChild(el("strong", "", String(m.name || m.original_name || "")));
      row.appendChild(badge(String(m.category || "Other"), "ok"));
      card.appendChild(row);
      card.appendChild(el("div", "cc-meta", "-> " + String(m.category || "Other") + "/" + String(m.final_name || m.name || "")));
      frag.appendChild(card);
    });
    box.replaceChildren(frag);
  }

  function renderReadyResult(data) {
    const box = $("cc-ready-result");
    const badgeEl = $("cc-ready-badge");
    if (!box) return;
    const isReady = Boolean(data && data.ready);
    if (badgeEl) {
      badgeEl.textContent = isReady ? "Ready" : "Needs attention";
      badgeEl.className = "badge" + (isReady ? " ok" : " off");
    }
    const card = el("div", "cc-list-card");
    const head = el("div", "cc-list-row");
    head.appendChild(el("strong", "", String((data && data.target) || "")));
    head.appendChild(badge(isReady ? "Ready to run" : "Not ready", isReady ? "ok" : "off"));
    card.appendChild(head);
    card.appendChild(el("div", "cc-meta", String((data && data.prompt) || "")));
    if (data && data.power_profile_tip) {
      card.appendChild(el("div", "cc-meta", String(data.power_profile_tip)));
    }
    const steps = Array.isArray(data && data.next_steps) ? data.next_steps : [];
    if (steps.length) {
      const ul = document.createElement("ul");
      ul.className = "cc-meta";
      steps.forEach((s) => {
        const li = document.createElement("li");
        li.textContent = String(s || "");
        ul.appendChild(li);
      });
      card.appendChild(ul);
    }
    box.replaceChildren(card);
  }

  const orgPreviewBtn = $("cc-org-preview-btn");
  if (orgPreviewBtn) {
    orgPreviewBtn.addEventListener("click", async () => {
      const sel = $("cc-org-folder");
      const folder = sel ? String(sel.value || "Downloads") : "Downloads";
      try {
        const data = await fetchJson("/api/files/organize/preview", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ folder }),
        });
        setOrgStatus(String((data && data.summary) || ""), false);
        renderOrgPreview(data);
      } catch (err) {
        pendingOrgConfirmToken = "";
        const applyBtn = $("cc-org-apply-btn");
        if (applyBtn) applyBtn.disabled = true;
        setOrgStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const orgApplyBtn = $("cc-org-apply-btn");
  if (orgApplyBtn) {
    orgApplyBtn.addEventListener("click", async () => {
      if (!pendingOrgConfirmToken) {
        setOrgStatus("Run Preview Tidy first to confirm what will move.", true);
        return;
      }
      const tokenToUse = pendingOrgConfirmToken;
      pendingOrgConfirmToken = "";
      orgApplyBtn.disabled = true;
      try {
        const data = await fetchJson("/api/files/organize/apply", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ confirm_token: tokenToUse }),
        });
        setOrgStatus(String((data && data.summary) || "Folder tidied."), false);
        const box = $("cc-org-results");
        if (box) box.replaceChildren(el("p", "cc-empty", String((data && data.summary) || "Folder tidied.")));
        const badgeEl = $("cc-org-badge");
        if (badgeEl) {
          badgeEl.textContent = "tidied";
          badgeEl.className = "badge ok";
        }
      } catch (err) {
        setOrgStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const orgUndoBtn = $("cc-org-undo-btn");
  if (orgUndoBtn) {
    orgUndoBtn.addEventListener("click", async () => {
      try {
        const data = await fetchJson("/api/files/organize/undo", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        setOrgStatus(String((data && data.summary) || "Undone."), false);
        const box = $("cc-org-results");
        if (box) box.replaceChildren(el("p", "cc-empty", String((data && data.summary) || "Undone.")));
        const badgeEl = $("cc-org-badge");
        if (badgeEl) {
          badgeEl.textContent = "restored";
          badgeEl.className = "badge ok";
        }
      } catch (err) {
        setOrgStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  async function runReadyCheck(target) {
    const clean = String(target || "").trim();
    if (!clean) {
      setReadyStatus("Enter an app, game, or file name first.", true);
      return;
    }
    try {
      const data = await fetchJson("/api/ready/check", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ target: clean }),
      });
      setReadyStatus(String((data && data.prompt) || ""), false);
      renderReadyResult(data);
    } catch (err) {
      setReadyStatus(String(err && err.message ? err.message : err), true);
    }
  }

  const readyForm = $("cc-ready-form");
  if (readyForm) {
    readyForm.addEventListener("submit", (ev) => {
      ev.preventDefault();
      const inp = $("cc-ready-input");
      runReadyCheck(inp ? inp.value : "");
    });
  }

  document.querySelectorAll(".cc-ready-chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      const tgt = chip.getAttribute("data-ready-target") || "";
      const inp = $("cc-ready-input");
      if (inp) inp.value = tgt;
      runReadyCheck(tgt);
    });
  });

  // --- Upgrade 34: Personal Habits & Offline Catch-Up (ADR 0108, lazy & DOM-safe) ---
  const pendingHabitDeletes = new Map();

  function setHabitStatus(msg, isError) {
    const box = $("cc-habit-status");
    if (!box) return;
    box.textContent = String(msg || "");
    box.hidden = !msg;
    box.className = "cc-status-msg" + (isError ? " err" : " ok");
  }

  function setCatchupStatus(msg, isError) {
    const box = $("cc-catchup-status");
    if (!box) return;
    box.textContent = String(msg || "");
    box.hidden = !msg;
    box.className = "cc-status-msg" + (isError ? " err" : " ok");
  }

  function renderHabitsList(data) {
    const listBox = $("cc-habits-list");
    const badge = $("cc-habits-badge");
    const habits = (data && Array.isArray(data.habits)) ? data.habits : [];
    if (badge) {
      badge.textContent = habits.length + " habit" + (habits.length === 1 ? "" : "s");
      badge.className = "badge " + (habits.length > 0 ? "ok" : "off");
    }
    if (!listBox) return;
    if (!habits.length) {
      listBox.replaceChildren(el("p", "cc-empty", "No personal habits saved yet. Try a suggestion above or type one in plain English."));
      return;
    }
    const frag = document.createDocumentFragment();
    habits.forEach((h) => {
      const hid = String(h.id || "");
      const enabled = h.enabled !== false;
      const row = el("div", "cc-row");
      const info = el("div", "cc-row-main");
      const titleEl = el("div", "cc-row-title", String(h.title || h.request_text || hid));
      const metaText = (enabled ? "Active" : "Paused")
        + (h.last_result_summary ? " • Last: " + String(h.last_result_summary) : " • Ready to run");
      const metaEl = el("div", "cc-row-sub", metaText);
      info.appendChild(titleEl);
      info.appendChild(metaEl);

      const actions = el("div", "cc-row-actions");
      const runBtn = el("button", "mini-btn", "Run Now");
      runBtn.type = "button";
      runBtn.addEventListener("click", async () => {
        try {
          const res = await fetchJson("/api/habits/run", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ habit_id: hid }),
          });
          setHabitStatus(String((res && (res.summary || res.message)) || "Habit ran."), !(res && res.ok));
          await loadHabitsLive();
        } catch (err) {
          setHabitStatus(String(err && err.message ? err.message : err), true);
        }
      });

      const toggleBtn = el("button", "mini-btn", enabled ? "Pause" : "Enable");
      toggleBtn.type = "button";
      toggleBtn.addEventListener("click", async () => {
        try {
          const res = await fetchJson("/api/habits/toggle", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ habit_id: hid, enabled: !enabled }),
          });
          setHabitStatus(String((res && res.message) || "Updated habit."), !(res && res.ok));
          await loadHabitsLive();
        } catch (err) {
          setHabitStatus(String(err && err.message ? err.message : err), true);
        }
      });

      const hasTok = pendingHabitDeletes.has(hid);
      const delBtn = el("button", "mini-btn", hasTok ? "Confirm Delete" : "Delete");
      delBtn.type = "button";
      delBtn.addEventListener("click", async () => {
        try {
          const tok = pendingHabitDeletes.get(hid) || "";
          if (!tok) {
            const step1 = await fetchJson("/api/habits/delete", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ habit_id: hid }),
            });
            if (step1 && step1.confirm_token) {
              pendingHabitDeletes.set(hid, String(step1.confirm_token));
              setHabitStatus("Click 'Confirm Delete' to permanently remove this habit.", false);
              renderHabitsList(data);
            }
            return;
          }
          pendingHabitDeletes.delete(hid);
          const step2 = await fetchJson("/api/habits/delete", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ habit_id: hid, confirm_token: tok }),
          });
          setHabitStatus(String((step2 && step2.message) || "Deleted habit."), !(step2 && step2.ok));
          await loadHabitsLive();
        } catch (err) {
          pendingHabitDeletes.delete(hid);
          setHabitStatus(String(err && err.message ? err.message : err), true);
        }
      });

      actions.appendChild(runBtn);
      actions.appendChild(toggleBtn);
      actions.appendChild(delBtn);
      row.appendChild(info);
      row.appendChild(actions);
      frag.appendChild(row);
    });
    listBox.replaceChildren(frag);
  }

  async function loadHabitsLive() {
    const listBox = $("cc-habits-list");
    if (!listBox) return;
    try {
      const data = await fetchJson("/api/habits");
      renderHabitsList(data);
    } catch (err) {
      renderError(listBox, "Personal habits unavailable", err);
    }
  }

  function renderCatchupState(data) {
    const listBox = $("cc-catchup-list");
    const badge = $("cc-catchup-conn-badge");
    const conn = (data && data.connectivity) || {};
    if (badge) {
      badge.textContent = String(conn.label || "Local");
      badge.className = "badge " + (conn.online ? "ok" : "off");
    }
    if (!listBox) return;
    const pending = (data && Array.isArray(data.pending_items)) ? data.pending_items : [];
    const completed = (data && Array.isArray(data.completed_items)) ? data.completed_items : [];
    const frag = document.createDocumentFragment();

    if (data && data.plain_status) {
      frag.appendChild(el("p", "cc-meta", String(data.plain_status)));
    }
    if (!pending.length && !completed.length) {
      frag.appendChild(el("p", "cc-empty", "Your catch-up queue is clear. Add a reminder or safe check above."));
      listBox.replaceChildren(frag);
      return;
    }
    pending.forEach((it) => {
      const row = el("div", "cc-row");
      const info = el("div", "cc-row-main");
      info.appendChild(el("div", "cc-row-title", String(it.text || "")));
      info.appendChild(el("div", "cc-row-sub", "Pending • " + String(it.kind_label || it.kind || "")));
      row.appendChild(info);
      frag.appendChild(row);
    });
    completed.slice(-5).forEach((it) => {
      const row = el("div", "cc-row");
      const info = el("div", "cc-row-main");
      info.appendChild(el("div", "cc-row-title", String(it.text || "")));
      info.appendChild(el("div", "cc-row-sub", "Reviewed • " + String(it.result_summary || "")));
      row.appendChild(info);
      frag.appendChild(row);
    });
    listBox.replaceChildren(frag);
  }

  async function loadCatchupLive() {
    const listBox = $("cc-catchup-list");
    if (!listBox) return;
    try {
      const data = await fetchJson("/api/catchup");
      renderCatchupState(data);
    } catch (err) {
      renderError(listBox, "Offline catch-up unavailable", err);
    }
  }

  const habitForm = $("cc-habit-form");
  if (habitForm) {
    habitForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const inp = $("cc-habit-input");
      const txt = inp ? String(inp.value || "").trim() : "";
      if (!txt) {
        setHabitStatus("Type a plain-English habit first.", true);
        return;
      }
      try {
        const res = await fetchJson("/api/habits/create", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text: txt }),
        });
        setHabitStatus(String((res && res.message) || "Habit saved."), !(res && res.ok));
        if (res && res.ok && inp) inp.value = "";
        await loadHabitsLive();
      } catch (err) {
        setHabitStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  document.querySelectorAll(".cc-habit-chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      const txt = chip.getAttribute("data-habit-text") || "";
      const inp = $("cc-habit-input");
      if (inp) inp.value = txt;
    });
  });

  const catchupForm = $("cc-catchup-form");
  if (catchupForm) {
    catchupForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const inp = $("cc-catchup-input");
      const txt = inp ? String(inp.value || "").trim() : "";
      if (!txt) {
        setCatchupStatus("Type a safe reminder or check to queue first.", true);
        return;
      }
      try {
        const res = await fetchJson("/api/catchup/queue", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text: txt }),
        });
        setCatchupStatus(String((res && res.message) || "Queued."), !(res && res.ok));
        if (res && res.ok && inp) inp.value = "";
        await loadCatchupLive();
      } catch (err) {
        setCatchupStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const catchupRunBtn = $("cc-catchup-run-btn");
  if (catchupRunBtn) {
    catchupRunBtn.addEventListener("click", async () => {
      try {
        const res = await fetchJson("/api/catchup/run", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        setCatchupStatus(String((res && res.headline) || "Briefing complete."), !(res && res.ok));
        await loadCatchupLive();
      } catch (err) {
        setCatchupStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const catchupClearBtn = $("cc-catchup-clear-btn");
  if (catchupClearBtn) {
    catchupClearBtn.addEventListener("click", async () => {
      try {
        const res = await fetchJson("/api/catchup/clear", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        setCatchupStatus(String((res && res.message) || "Cleared."), !(res && res.ok));
        await loadCatchupLive();
      } catch (err) {
        setCatchupStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }


  // --- Privacy Proof Receipt & Optional Old-OS Import (Privacy tab, ADR 0109) ---
  let pendingReceiptExportToken = "";
  let pendingOldOsImportToken = "";

  function setPrStatus(msg, isError) {
    const box = $("cc-pr-status-msg");
    if (!box) return;
    if (!msg) {
      box.textContent = "";
      box.hidden = true;
      return;
    }
    box.textContent = String(msg);
    box.classList.toggle("err", Boolean(isError));
    box.hidden = false;
  }

  function setOldOsStatus(msg, isError) {
    const box = $("cc-oldos-status-msg");
    if (!box) return;
    if (!msg) {
      box.textContent = "";
      box.hidden = true;
      return;
    }
    box.textContent = String(msg);
    box.classList.toggle("err", Boolean(isError));
    box.hidden = false;
  }

  function renderPrivacyReceipt(data) {
    const summaryEl = $("cc-pr-summary");
    const badgeEl = $("cc-pr-status-badge");
    const listEl = $("cc-pr-checks-list");
    if (!listEl) return;
    if (!data || !data.ok) {
      const p = el("p", "cc-empty", "Privacy receipt unavailable.");
      listEl.replaceChildren(p);
      return;
    }
    if (summaryEl) {
      summaryEl.textContent = String(data.plain_english_summary || "");
    }
    if (badgeEl) {
      const status = String(data.overall_status || "PASS");
      badgeEl.textContent = status + " · " + String(data.receipt_sha256 || "").slice(0, 12);
    }
    const wrap = el("div", "cc-list");
    const fpRow = el("div", "cc-item");
    fpRow.appendChild(el("div", "cc-item-title", "SHA-256 Fingerprint"));
    fpRow.appendChild(el("div", "cc-item-sub", String(data.receipt_sha256 || "")));
    wrap.appendChild(fpRow);

    const checks = Array.isArray(data.checks) ? data.checks : [];
    checks.forEach((chk) => {
      const row = el("div", "cc-item");
      row.appendChild(el("div", "cc-item-title", "[" + String(chk.status || "") + "] " + String(chk.label || "")));
      row.appendChild(el("div", "cc-item-sub", String(chk.detail || "")));
      wrap.appendChild(row);
    });
    listEl.replaceChildren(wrap);
  }

  async function loadPrivacyReceiptLive() {
    const listEl = $("cc-pr-checks-list");
    if (!listEl) return;
    try {
      const data = await fetchJson("/api/privacy/receipt");
      renderPrivacyReceipt(data);
    } catch (err) {
      setPrStatus("Could not load privacy receipt: " + String(err && err.message ? err.message : err), true);
    }
  }

  const prRefreshBtn = $("cc-pr-refresh-btn");
  if (prRefreshBtn) {
    prRefreshBtn.addEventListener("click", () => {
      setPrStatus("", false);
      loadPrivacyReceiptLive();
    });
  }

  const prExportBtn = $("cc-pr-export-btn");
  const prExportConfirmBtn = $("cc-pr-export-confirm-btn");
  if (prExportBtn) {
    prExportBtn.addEventListener("click", async () => {
      setPrStatus("", false);
      try {
        const res = await fetchJson("/api/privacy/receipt/export", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        if (res && res.ok && res.confirm_token) {
          pendingReceiptExportToken = String(res.confirm_token);
          if (prExportConfirmBtn) prExportConfirmBtn.hidden = false;
          setPrStatus(String(res.message || "Click Confirm Export to write to Documents."), false);
        } else {
          setPrStatus(String((res && res.message) || "Export step 1 failed."), true);
        }
      } catch (err) {
        setPrStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  if (prExportConfirmBtn) {
    prExportConfirmBtn.addEventListener("click", async () => {
      if (!pendingReceiptExportToken) return;
      const tok = pendingReceiptExportToken;
      pendingReceiptExportToken = "";
      prExportConfirmBtn.hidden = true;
      try {
        const res = await fetchJson("/api/privacy/receipt/export", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ confirm_token: tok }),
        });
        setPrStatus(String((res && res.message) || "Exported."), !(res && res.ok));
      } catch (err) {
        setPrStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  function renderOldOsPreview(data) {
    const box = $("cc-oldos-preview-box");
    const applyBtn = $("cc-oldos-apply-btn");
    if (!box) return;
    const wrap = el("div", "cc-list");
    const head = el("div", "cc-item");
    head.appendChild(el("div", "cc-item-title", String(data.summary || "")));
    head.appendChild(el("div", "cc-item-sub", "Skipped sensitive/hidden/symlink entries: " + String(data.skipped_count || 0)));
    wrap.appendChild(head);

    const byCat = data.by_category || {};
    Object.keys(byCat).forEach((cat) => {
      const info = byCat[cat] || {};
      if ((info.file_count || 0) > 0) {
        const row = el("div", "cc-item");
        row.appendChild(el("div", "cc-item-title", String(cat)));
        row.appendChild(el("div", "cc-item-sub", String(info.file_count) + " file(s) (" + String(info.total_bytes) + " bytes)"));
        wrap.appendChild(row);
      }
    });
    box.replaceChildren(wrap);
    if (applyBtn) {
      applyBtn.hidden = !(data.confirm_token && (data.total_files || 0) > 0);
    }
  }

  const oldOsPreviewBtn = $("cc-oldos-preview-btn");
  if (oldOsPreviewBtn) {
    oldOsPreviewBtn.addEventListener("click", async () => {
      const input = $("cc-oldos-source-input");
      const src = input ? String(input.value || "").trim() : "";
      setOldOsStatus("", false);
      pendingOldOsImportToken = "";
      try {
        const res = await fetchJson("/api/import/preview", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ source_root: src }),
        });
        if (res && res.ok) {
          pendingOldOsImportToken = String(res.confirm_token || "");
          renderOldOsPreview(res);
          setOldOsStatus(String(res.summary || "Preview ready."), false);
        } else {
          setOldOsStatus(String((res && res.message) || "Preview rejected."), true);
        }
      } catch (err) {
        setOldOsStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const oldOsApplyBtn = $("cc-oldos-apply-btn");
  if (oldOsApplyBtn) {
    oldOsApplyBtn.addEventListener("click", async () => {
      if (!pendingOldOsImportToken) return;
      const tok = pendingOldOsImportToken;
      pendingOldOsImportToken = "";
      oldOsApplyBtn.hidden = true;
      try {
        const res = await fetchJson("/api/import/apply", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ confirm_token: tok }),
        });
        setOldOsStatus(String((res && res.message) || "Import finished."), !(res && res.ok));
      } catch (err) {
        setOldOsStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const oldOsUndoBtn = $("cc-oldos-undo-btn");
  if (oldOsUndoBtn) {
    oldOsUndoBtn.addEventListener("click", async () => {
      setOldOsStatus("", false);
      try {
        const res = await fetchJson("/api/import/undo", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        setOldOsStatus(String((res && res.message) || "Undo completed."), !(res && res.ok));
      } catch (err) {
        setOldOsStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }


  // --- Unified Rewind Anything Hub & 15-Second Meet SiOS Welcome (Rewind tab, ADR 0110) ---
  let pendingRewindHubToken = "";
  let pendingRewindHubMeta = null;

  function setRewindHubStatus(msg, isError) {
    const box = $("cc-rh-status-msg");
    if (!box) return;
    if (!msg) {
      box.textContent = "";
      box.hidden = true;
      return;
    }
    box.textContent = String(msg);
    box.classList.toggle("err", Boolean(isError));
    box.hidden = false;
  }

  function clearRewindHubConfirm() {
    pendingRewindHubToken = "";
    pendingRewindHubMeta = null;
    const box = $("cc-rh-confirm-box");
    if (!box) return;
    while (box.firstChild) box.removeChild(box.firstChild);
    box.hidden = true;
  }

  function showRewindHubConfirm(preview) {
    const box = $("cc-rh-confirm-box");
    if (!box) return;
    while (box.firstChild) box.removeChild(box.firstChild);
    pendingRewindHubToken = String((preview && preview.confirm_token) || "");
    pendingRewindHubMeta = (preview && preview.entry) || null;

    const p = document.createElement("p");
    p.className = "cc-meta";
    p.textContent = String((preview && (preview.description || preview.message)) || "Confirm rewind?");
    box.appendChild(p);

    const row = document.createElement("div");
    row.className = "cc-actions-row";
    const confirmBtn = document.createElement("button");
    confirmBtn.type = "button";
    confirmBtn.id = "cc-rh-confirm-apply-btn";
    confirmBtn.className = "glass-bar-submit";
    confirmBtn.textContent = "Confirm Undo";
    confirmBtn.addEventListener("click", async () => {
      if (!pendingRewindHubToken) return;
      const body = { confirm_token: pendingRewindHubToken };
      if (pendingRewindHubMeta) {
        body.source = String(pendingRewindHubMeta.source || "");
        body.entry_id = String(pendingRewindHubMeta.entry_id || "");
      }
      try {
        const res = await fetchJson("/api/rewind/undo", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        clearRewindHubConfirm();
        setRewindHubStatus(String((res && res.message) || "Rewound change."), !(res && res.ok));
        await loadRewindHubLive();
      } catch (err) {
        setRewindHubStatus(String(err && err.message ? err.message : err), true);
      }
    });

    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.className = "mini-btn";
    cancelBtn.textContent = "Cancel";
    cancelBtn.addEventListener("click", () => clearRewindHubConfirm());

    row.appendChild(confirmBtn);
    row.appendChild(cancelBtn);
    box.appendChild(row);
    box.hidden = false;
  }

  async function requestRewindHubPreview(source, entryId) {
    setRewindHubStatus("", false);
    const body = {};
    if (source) body.source = String(source);
    if (entryId) body.entry_id = String(entryId);
    try {
      const res = await fetchJson("/api/rewind/undo", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (res && res.ok && res.needs_confirm && res.confirm_token) {
        showRewindHubConfirm(res);
      } else {
        clearRewindHubConfirm();
        setRewindHubStatus(String((res && res.message) || "Nothing reversible to undo."), true);
      }
    } catch (err) {
      clearRewindHubConfirm();
      setRewindHubStatus(String(err && err.message ? err.message : err), true);
    }
  }

  function renderRewindHubTimeline(data) {
    const badge = $("cc-rh-count-badge");
    const summaryEl = $("cc-rh-summary");
    const listEl = $("cc-rh-timeline-list");
    if (!listEl) return;
    const entries = Array.isArray(data && data.entries) ? data.entries : [];
    const revCount = Number((data && data.reversible_count) || 0);
    if (badge) badge.textContent = String(revCount);
    if (summaryEl) {
      summaryEl.textContent = String(
        (data && data.hub_summary) || "Unified undo timeline across settings, workspaces, files, notes, PDFs, archives, focus sessions, and plans."
      );
    }
    while (listEl.firstChild) listEl.removeChild(listEl.firstChild);
    if (!entries.length) {
      const empty = document.createElement("p");
      empty.className = "cc-empty";
      empty.textContent = "No reversible actions recorded yet.";
      listEl.appendChild(empty);
      return;
    }
    for (const entry of entries) {
      const row = document.createElement("div");
      row.className = "cc-item-row";

      const meta = document.createElement("div");
      meta.className = "cc-item-main";
      const title = document.createElement("strong");
      title.textContent = "[" + String(entry.source_label || entry.source || "Action") + "] " + String(entry.summary || "");
      const sub = document.createElement("div");
      sub.className = "cc-meta";
      sub.textContent = String(entry.timestamp || "") + (entry.reversible ? " • reversible" : " • already undone");
      meta.appendChild(title);
      meta.appendChild(sub);
      row.appendChild(meta);

      if (entry.reversible) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "mini-btn";
        btn.textContent = "Undo";
        btn.addEventListener("click", () => requestRewindHubPreview(entry.source, entry.entry_id));
        row.appendChild(btn);
      }
      listEl.appendChild(row);
    }
  }

  async function loadRewindHubLive() {
    try {
      const data = await fetchJson("/api/rewind/timeline?limit=20");
      renderRewindHubTimeline(data);
    } catch (err) {
      setRewindHubStatus(String(err && err.message ? err.message : err), true);
    }
  }

  function setWelcomeStatus(msg, isError) {
    const box = $("cc-welcome-status-msg");
    if (!box) return;
    if (!msg) {
      box.textContent = "";
      box.hidden = true;
      return;
    }
    box.textContent = String(msg);
    box.classList.toggle("err", Boolean(isError));
    box.hidden = false;
  }

  function renderWelcomePrompts(prompts) {
    const container = $("cc-welcome-prompts-list");
    if (!container) return;
    while (container.firstChild) container.removeChild(container.firstChild);
    const arr = Array.isArray(prompts) ? prompts : [];
    if (!arr.length) return;
    const head = document.createElement("p");
    head.className = "cc-meta";
    head.textContent = "Try saying:";
    container.appendChild(head);
    for (const p of arr) {
      const chip = document.createElement("div");
      chip.className = "cc-meta";
      chip.textContent = "• " + String(p);
      container.appendChild(chip);
    }
  }

  function renderWelcomeStatus(data) {
    const badge = $("cc-welcome-badge");
    const hwEl = $("cc-welcome-hw");
    if (badge) {
      const done = Boolean(data && data.completed);
      const skipped = Boolean(data && data.skipped);
      badge.textContent = done ? "saved" : (skipped ? "skipped" : "ready");
      badge.classList.toggle("off", !done);
    }
    const hw = (data && data.hardware_summary) || {};
    if (hwEl) {
      hwEl.textContent = String(hw.summary || "Detected local hardware ready.");
    }
    const active = (data && data.active) || {};
    if ($("cc-welcome-mode") && active.mode) $("cc-welcome-mode").value = String(active.mode);
    if ($("cc-welcome-power") && active.power_profile) $("cc-welcome-power").value = String(active.power_profile);
    if ($("cc-welcome-comfort") && active.comfort) $("cc-welcome-comfort").value = String(active.comfort);
    if ($("cc-welcome-local-only") && typeof active.local_only === "boolean") {
      $("cc-welcome-local-only").checked = active.local_only;
    }
    renderWelcomePrompts(data && data.starter_prompts);
  }

  async function loadWelcomeLive() {
    try {
      const data = await fetchJson("/api/welcome/status");
      renderWelcomeStatus(data);
    } catch (err) {
      setWelcomeStatus(String(err && err.message ? err.message : err), true);
    }
  }

  const rhRefreshBtn = $("cc-rh-refresh-btn");
  if (rhRefreshBtn) {
    rhRefreshBtn.addEventListener("click", () => {
      clearRewindHubConfirm();
      loadRewindHubLive();
    });
  }

  const rhUndoLatestBtn = $("cc-rh-undo-latest-btn");
  if (rhUndoLatestBtn) {
    rhUndoLatestBtn.addEventListener("click", () => requestRewindHubPreview("", ""));
  }

  const welcomeApplyBtn = $("cc-welcome-apply-btn");
  if (welcomeApplyBtn) {
    welcomeApplyBtn.addEventListener("click", async () => {
      setWelcomeStatus("", false);
      const body = {
        mode: $("cc-welcome-mode") ? $("cc-welcome-mode").value : "talk",
        power_profile: $("cc-welcome-power") ? $("cc-welcome-power").value : "balanced",
        comfort: $("cc-welcome-comfort") ? $("cc-welcome-comfort").value : "normal",
        local_only: $("cc-welcome-local-only") ? Boolean($("cc-welcome-local-only").checked) : true,
      };
      try {
        const res = await fetchJson("/api/welcome/apply", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        setWelcomeStatus(String((res && res.message) || "Saved welcome preferences."), !(res && res.ok));
        if (res && res.ok) {
          renderWelcomePrompts(res.starter_prompts);
          await loadWelcomeLive();
          await loadRewindHubLive();
        }
      } catch (err) {
        setWelcomeStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const welcomeSkipBtn = $("cc-welcome-skip-btn");
  if (welcomeSkipBtn) {
    welcomeSkipBtn.addEventListener("click", async () => {
      setWelcomeStatus("", false);
      try {
        const res = await fetchJson("/api/welcome/apply", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skip: true }),
        });
        setWelcomeStatus(String((res && res.message) || "Skipped welcome."), !(res && res.ok));
        await loadWelcomeLive();
      } catch (err) {
        setWelcomeStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  // --- Download Guardian & Offline Mini-Tool Maker (ADR 0111, lazy on Privacy & Kernel tab) ---
  let guardianConfirmToken = "";
  const miniToolPendingDeletes = Object.create(null);

  function setGuardianStatus(text, isErr) {
    const box = $("cc-guardian-status-msg");
    if (!box) return;
    if (!text) {
      box.hidden = true;
      box.textContent = "";
      return;
    }
    box.hidden = false;
    box.className = "cc-status-msg" + (isErr ? " err" : " ok");
    box.textContent = String(text);
  }

  function setMiniToolStatus(text, isErr) {
    const box = $("cc-minitool-status-msg");
    if (!box) return;
    if (!text) {
      box.hidden = true;
      box.textContent = "";
      return;
    }
    box.hidden = false;
    box.className = "cc-status-msg" + (isErr ? " err" : " ok");
    box.textContent = String(text);
  }

  function renderGuardianResult(res) {
    const box = $("cc-guardian-result-box");
    const qBtn = $("cc-guardian-quarantine-btn");
    if (!box) return;
    box.textContent = "";
    guardianConfirmToken = "";
    if (qBtn) qBtn.hidden = true;

    if (!res || !res.ok) {
      box.appendChild(el("p", "cc-empty", String((res && res.error) || "Inspection refused.")));
      return;
    }

    const card = el("div", "cc-item");
    const head = el("div", "cc-item-head");
    head.appendChild(el("strong", "", String(res.filename || "file")));
    const v = String(res.verdict || "safe_document");
    const tone = v === "warning_mismatch" ? "err" : v === "caution_installer" ? "warn" : "on";
    head.appendChild(badge(v, tone));
    card.appendChild(head);
    card.appendChild(el("p", "cc-meta", String(res.explanation || "")));
    card.appendChild(
      el(
        "p",
        "cc-meta",
        "Detected: " + String(res.detected_label || res.detected_kind || "unknown") +
          " • SHA-256: " + String(res.sha256 || "").slice(0, 16) + "..."
      )
    );
    const steps = Array.isArray(res.next_steps) ? res.next_steps : [];
    if (steps.length) {
      const ul = el("ul", "cc-list");
      steps.forEach((s) => ul.appendChild(el("li", "cc-meta", String(s))));
      card.appendChild(ul);
    }
    box.appendChild(card);

    if (res.confirm_token && qBtn) {
      guardianConfirmToken = String(res.confirm_token);
      qBtn.hidden = false;
    }
  }

  function renderMiniToolPreview(title, htmlDoc) {
    const host = $("cc-minitool-preview-host");
    if (!host) return;
    host.textContent = "";
    host.hidden = false;
    const head = el("div", "cc-section-head");
    head.appendChild(el("strong", "", "Sandboxed Preview: " + String(title || "Mini-Tool")));
    const closeBtn = el("button", "mini-btn", "Close Preview");
    closeBtn.type = "button";
    closeBtn.addEventListener("click", () => {
      host.textContent = "";
      host.hidden = true;
    });
    head.appendChild(closeBtn);
    host.appendChild(head);

    const frame = document.createElement("iframe");
    frame.setAttribute("sandbox", "allow-scripts");
    frame.setAttribute("title", "Sandboxed Mini-Tool Preview");
    frame.style.width = "100%";
    frame.style.height = "340px";
    frame.style.border = "1px solid rgba(255,255,255,0.14)";
    frame.style.borderRadius = "12px";
    frame.srcdoc = String(htmlDoc || "");
    host.appendChild(frame);
  }

  async function loadMiniToolsLive() {
    const listEl = $("cc-minitool-list");
    const countBadge = $("cc-minitool-count-badge");
    if (!listEl) return;
    try {
      const data = await fetchJson("/api/minitools");
      const tools = Array.isArray(data && data.tools) ? data.tools : [];
      if (countBadge) countBadge.textContent = String(tools.length);
      listEl.textContent = "";
      if (!tools.length) {
        listEl.appendChild(el("p", "cc-empty", "No offline mini-tools created yet."));
        return;
      }
      tools.forEach((tool) => {
        const tid = String(tool.tool_id || "");
        const row = el("div", "cc-item");
        const head = el("div", "cc-item-head");
        head.appendChild(el("strong", "", String(tool.title || tid)));
        head.appendChild(badge(String(tool.template_label || tool.template || "tool"), "on"));
        row.appendChild(head);

        const actions = el("div", "cc-actions-row");
        const previewBtn = el("button", "mini-btn", "Preview");
        previewBtn.type = "button";
        previewBtn.addEventListener("click", async () => {
          setMiniToolStatus("", false);
          try {
            const got = await fetchJson("/api/minitools?id=" + encodeURIComponent(tid));
            if (got && got.ok && got.html) {
              renderMiniToolPreview(tool.title || tid, got.html);
            } else {
              setMiniToolStatus(String((got && got.error) || "Could not load mini-tool."), true);
            }
          } catch (err) {
            setMiniToolStatus(String(err && err.message ? err.message : err), true);
          }
        });
        actions.appendChild(previewBtn);

        const pendingTok = miniToolPendingDeletes[tid] || "";
        const delBtn = el("button", "mini-btn", pendingTok ? "Confirm Delete" : "Delete");
        delBtn.type = "button";
        delBtn.addEventListener("click", async () => {
          setMiniToolStatus("", false);
          try {
            const body = pendingTok ? { tool_id: tid, confirm_token: pendingTok } : { tool_id: tid };
            const res = await fetchJson("/api/minitools/delete", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(body),
            });
            if (res && res.needs_confirm && res.confirm_token) {
              miniToolPendingDeletes[tid] = String(res.confirm_token);
              setMiniToolStatus("Click 'Confirm Delete' to permanently remove this mini-tool.", false);
              await loadMiniToolsLive();
            } else if (res && res.deleted) {
              delete miniToolPendingDeletes[tid];
              setMiniToolStatus(String(res.message || "Deleted mini-tool."), false);
              await loadMiniToolsLive();
            } else {
              delete miniToolPendingDeletes[tid];
              setMiniToolStatus(String((res && res.error) || "Delete failed."), true);
            }
          } catch (err) {
            delete miniToolPendingDeletes[tid];
            setMiniToolStatus(String(err && err.message ? err.message : err), true);
          }
        });
        actions.appendChild(delBtn);

        row.appendChild(actions);
        listEl.appendChild(row);
      });
    } catch (err) {
      listEl.textContent = "";
      listEl.appendChild(el("p", "cc-empty", String(err && err.message ? err.message : err)));
    }
  }

  const guardianCheckBtn = $("cc-guardian-check-btn");
  if (guardianCheckBtn) {
    guardianCheckBtn.addEventListener("click", async () => {
      setGuardianStatus("", false);
      const inp = $("cc-guardian-path-input");
      const rawPath = inp ? inp.value.trim() : "";
      if (!rawPath) {
        setGuardianStatus("Enter a file path inside your allowed folders first.", true);
        return;
      }
      try {
        const res = await fetchJson("/api/guardian/check", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ path: rawPath }),
        });
        renderGuardianResult(res);
        setGuardianStatus(
          res && res.ok ? "Inspection complete (read-only)." : String((res && res.error) || "Refused."),
          !(res && res.ok)
        );
      } catch (err) {
        renderGuardianResult({ ok: false, error: String(err && err.message ? err.message : err) });
        setGuardianStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const guardianQuarantineBtn = $("cc-guardian-quarantine-btn");
  if (guardianQuarantineBtn) {
    guardianQuarantineBtn.addEventListener("click", async () => {
      if (!guardianConfirmToken) return;
      setGuardianStatus("", false);
      try {
        const res = await fetchJson("/api/guardian/quarantine", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ confirm_token: guardianConfirmToken }),
        });
        guardianConfirmToken = "";
        guardianQuarantineBtn.hidden = true;
        setGuardianStatus(
          String((res && (res.message || res.error)) || "Quarantined."),
          !(res && res.ok)
        );
      } catch (err) {
        setGuardianStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const guardianRestoreBtn = $("cc-guardian-restore-btn");
  if (guardianRestoreBtn) {
    guardianRestoreBtn.addEventListener("click", async () => {
      setGuardianStatus("", false);
      try {
        const res = await fetchJson("/api/guardian/restore", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        setGuardianStatus(
          String((res && (res.message || res.error)) || "Restored."),
          !(res && res.ok)
        );
      } catch (err) {
        setGuardianStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const miniToolCreateBtn = $("cc-minitool-create-btn");
  if (miniToolCreateBtn) {
    miniToolCreateBtn.addEventListener("click", async () => {
      setMiniToolStatus("", false);
      const inp = $("cc-minitool-request-input");
      const req = inp ? inp.value.trim() : "";
      if (!req) {
        setMiniToolStatus("Describe a mini-tool (e.g. 'make me a pomodoro timer').", true);
        return;
      }
      try {
        const res = await fetchJson("/api/minitools/create", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ request: req }),
        });
        if (res && res.ok) {
          if (inp) inp.value = "";
          setMiniToolStatus(String(res.message || "Created mini-tool."), false);
          if (res.html) {
            renderMiniToolPreview((res.tool && res.tool.title) || req, res.html);
          }
          await loadMiniToolsLive();
        } else {
          setMiniToolStatus(String((res && res.error) || "Could not create mini-tool."), true);
        }
      } catch (err) {
        setMiniToolStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  // --- Connected Devices & Offline Human Phrasebook (Games & Devices tab, ADR 0112) ---
  function setPhraseStatus(msg, isError) {
    const box = $("cc-phrase-status");
    if (!box) return;
    if (!msg) {
      box.textContent = "";
      box.hidden = true;
      box.classList.remove("err");
      return;
    }
    box.textContent = String(msg);
    box.classList.toggle("err", Boolean(isError));
    box.hidden = false;
  }

  function fillBreathInputWithPhrase(phrase) {
    const text = String(phrase || "").trim();
    if (!text) return;
    const mainInput = $("chat-input");
    if (mainInput) {
      mainInput.value = text;
      mainInput.dispatchEvent(new Event("input", { bubbles: true }));
      try { mainInput.focus(); } catch (_e) {}
    }
    const hybridInput = $("hybrid-chat-input");
    if (hybridInput) {
      hybridInput.value = text;
      hybridInput.dispatchEvent(new Event("input", { bubbles: true }));
    }
    setPhraseStatus('Filled in Breath bar: "' + text + '" — press Go to run.', false);
  }

  function makePhraseChip(item) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "mini-btn cc-phrase-chip";
    btn.dataset.phrase = String(item.phrase || "");
    btn.title = String(item.description || "");
    btn.textContent = String(item.phrase || "");
    btn.addEventListener("click", () => fillBreathInputWithPhrase(item.phrase));
    return btn;
  }

  function renderConnectedDevices(data) {
    const badge = $("cc-dev-count-badge");
    const summaryEl = $("cc-dev-summary");
    const listEl = $("cc-dev-list");
    const stepsEl = $("cc-dev-next-steps");
    if (!listEl) return;

    const counts = (data && data.counts) || {};
    const total =
      Number(counts.usb_drives || 0) +
      Number(counts.displays || 0) +
      Number(counts.cameras || 0) +
      Number(counts.bluetooth_adapters || 0) +
      Number(counts.audio_outputs || 0);
    if (badge) badge.textContent = total === 1 ? "1 device" : String(total) + " devices";
    if (summaryEl) {
      summaryEl.textContent = String((data && data.summary) || "Unable to read connected devices.");
    }

    while (listEl.firstChild) listEl.removeChild(listEl.firstChild);

    const addGroup = (title, items, emptyText) => {
      const row = document.createElement("div");
      row.className = "cc-item-row";
      const main = document.createElement("div");
      main.className = "cc-item-main";
      const strong = document.createElement("strong");
      strong.textContent = title;
      main.appendChild(strong);
      if (!items.length) {
        const sub = document.createElement("div");
        sub.className = "cc-meta";
        sub.textContent = emptyText;
        main.appendChild(sub);
      } else {
        for (const text of items) {
          const sub = document.createElement("div");
          sub.className = "cc-meta";
          sub.textContent = text;
          main.appendChild(sub);
        }
      }
      row.appendChild(main);
      listEl.appendChild(row);
    };

    const usbItems = (Array.isArray(data && data.usb_drives) ? data.usb_drives : []).map((d) => {
      const where = d.mounted ? "mounted at " + String(d.mount_path || "") : "not mounted yet";
      return String(d.label || d.name || "USB drive") + " (" + String(d.human_size || "") + ", " + where + ")";
    });
    addGroup("USB & Removable Drives", usbItems, "No removable USB drives plugged in.");

    const dispItems = (Array.isArray(data && data.displays) ? data.displays : []).map(
      (d) => String(d.connector || d.id || "Display") + " — " + String(d.resolution || "")
    );
    addGroup("Displays", dispItems, String((data && data.display_summary) || "No physical display detected on this headless host."));

    const camItems = (Array.isArray(data && data.cameras) ? data.cameras : []).map(
      (c) => String(c.label || c.name || "Camera") + " (" + String(c.device_path || "") + ")"
    );
    const btItems = (Array.isArray(data && data.bluetooth) ? data.bluetooth : []).map(
      (b) => String(b.label || b.name || "Bluetooth")
    );
    const audio = (data && data.audio) || {};
    const audioLines = [];
    if (audio.note) audioLines.push(String(audio.note));
    addGroup("Cameras, Bluetooth & Audio", camItems.concat(btItems, audioLines), "No cameras, Bluetooth adapters, or audio daemon detected.");

    if (stepsEl) {
      const steps = Array.isArray(data && data.next_steps) ? data.next_steps : [];
      stepsEl.textContent = steps.length ? "Next steps: " + steps.join(" • ") : "";
    }
  }

  function renderPhrasebookData(data, isSearch) {
    const modeBadge = $("cc-phrase-mode-badge");
    const chipsEl = $("cc-phrase-chips");
    const catsEl = $("cc-phrase-categories");
    if (modeBadge && data && data.mode_label) {
      modeBadge.textContent = String(data.mode_label) + " mode";
    }
    if (chipsEl) {
      while (chipsEl.firstChild) chipsEl.removeChild(chipsEl.firstChild);
      const list = isSearch
        ? (Array.isArray(data && data.matches) ? data.matches : [])
        : (Array.isArray(data && data.starter_phrases) ? data.starter_phrases : []);
      if (!list.length) {
        const empty = document.createElement("span");
        empty.className = "cc-meta";
        empty.textContent = isSearch ? "No matching phrases found. Try 'usb', 'undo', 'pomodoro', or 'tidy'." : "No starter phrases available.";
        chipsEl.appendChild(empty);
      } else {
        for (const item of list) {
          chipsEl.appendChild(makePhraseChip(item));
        }
      }
    }
    if (catsEl && !isSearch) {
      while (catsEl.firstChild) catsEl.removeChild(catsEl.firstChild);
      const cats = Array.isArray(data && data.categories) ? data.categories : [];
      for (const cat of cats) {
        const row = document.createElement("div");
        row.className = "cc-item-row";
        const main = document.createElement("div");
        main.className = "cc-item-main";
        const head = document.createElement("strong");
        head.textContent = String(cat.label || "") + " (" + String(cat.count || 0) + ")";
        main.appendChild(head);
        const chipRow = document.createElement("div");
        chipRow.className = "cc-btn-row";
        chipRow.style.marginTop = "4px";
        chipRow.style.flexWrap = "wrap";
        chipRow.style.gap = "6px";
        for (const item of (Array.isArray(cat.phrases) ? cat.phrases : [])) {
          chipRow.appendChild(makePhraseChip(item));
        }
        main.appendChild(chipRow);
        row.appendChild(main);
        catsEl.appendChild(row);
      }
    }
  }

  async function loadConnectedDevicesLive() {
    try {
      const data = await fetchJson("/api/devices/summary");
      renderConnectedDevices(data);
    } catch (err) {
      const summaryEl = $("cc-dev-summary");
      if (summaryEl) summaryEl.textContent = String(err && err.message ? err.message : err);
    }
  }

  async function loadPhrasebookLive(queryText) {
    const q = String(queryText || "").trim();
    const url = q ? "/api/phrasebook?q=" + encodeURIComponent(q) + "&limit=12" : "/api/phrasebook";
    try {
      const data = await fetchJson(url);
      renderPhrasebookData(data, Boolean(q));
      if (q) {
        const n = Number((data && data.total_matches) || 0);
        setPhraseStatus('Found ' + String(n) + ' phrase(s) for "' + q + '". Tap any chip to fill chat.', false);
      }
    } catch (err) {
      setPhraseStatus(String(err && err.message ? err.message : err), true);
    }
  }

  async function loadDevicePhrasebookLive() {
    await Promise.allSettled([loadConnectedDevicesLive(), loadPhrasebookLive("")]);
  }

  const devRefreshBtn = $("cc-dev-refresh-btn");
  if (devRefreshBtn) {
    devRefreshBtn.addEventListener("click", () => {
      loadConnectedDevicesLive();
    });
  }

  const phraseSearchForm = $("cc-phrase-search-form");
  if (phraseSearchForm) {
    phraseSearchForm.addEventListener("submit", (ev) => {
      ev.preventDefault();
      const inp = $("cc-phrase-search-input");
      loadPhrasebookLive(inp ? inp.value : "");
    });
  }

  // ---------- Safe Share & Offline Text Helper (ADR 0113, lazy user-triggered) ----------
  let lastShareCleanToken = "";
  let lastShareBundleToken = "";

  function setShareStatus(msg, isErr) {
    setBoxStatus("cc-share-status-msg", msg, Boolean(isErr));
  }

  function setTextHelperStatus(msg, isErr) {
    setBoxStatus("cc-text-helper-status-msg", msg, Boolean(isErr));
  }

  function renderShareResult(res) {
    const box = $("cc-share-result-box");
    if (!box) return;
    while (box.firstChild) box.removeChild(box.firstChild);
    const wrap = document.createElement("div");
    wrap.className = "cc-item-row";
    const main = document.createElement("div");
    main.className = "cc-item-main";
    const title = document.createElement("strong");
    title.textContent = String((res && (res.file_name || res.output_name || res.batch_id)) || "Safe Share Result");
    main.appendChild(title);
    const summary = document.createElement("p");
    summary.className = "cc-meta";
    summary.textContent = String((res && (res.plain_summary || res.error)) || "");
    main.appendChild(summary);
    const metaTypes = Array.isArray(res && res.metadata_types) ? res.metadata_types : [];
    if (metaTypes.length) {
      const mLine = document.createElement("p");
      mLine.className = "cc-meta";
      mLine.textContent = "Detected metadata: " + metaTypes.join(", ");
      main.appendChild(mLine);
    }
    if (res && res.output_path) {
      const outLine = document.createElement("p");
      outLine.className = "cc-meta";
      outLine.textContent = "Saved copy: " + String(res.output_path);
      main.appendChild(outLine);
    }
    wrap.appendChild(main);
    box.appendChild(wrap);
  }

  function renderTextHelperResult(res) {
    const box = $("cc-text-helper-output");
    if (!box) return;
    while (box.firstChild) box.removeChild(box.firstChild);
    const pre = document.createElement("pre");
    pre.className = "cc-code-block";
    pre.style.whiteSpace = "pre-wrap";
    pre.textContent = String((res && res.output) || "");
    box.appendChild(pre);
  }

  const shareInspectBtn = $("cc-share-inspect-btn");
  if (shareInspectBtn) {
    shareInspectBtn.addEventListener("click", async () => {
      const inp = $("cc-share-path-input");
      const cleanBtn = $("cc-share-clean-btn");
      lastShareCleanToken = "";
      if (cleanBtn) cleanBtn.hidden = true;
      const rawPath = inp ? String(inp.value || "").trim() : "";
      if (!rawPath) {
        setShareStatus("Enter a file path inside your 6 standard folders first.", true);
        return;
      }
      try {
        const res = await fetchJson("/api/share/inspect", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ path: rawPath }),
        });
        renderShareResult(res);
        setShareStatus(String(res.plain_summary || "Inspection complete."), false);
        if (res && res.confirm_token) {
          lastShareCleanToken = String(res.confirm_token);
          if (cleanBtn) cleanBtn.hidden = false;
        }
      } catch (err) {
        setShareStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const shareCleanBtn = $("cc-share-clean-btn");
  if (shareCleanBtn) {
    shareCleanBtn.addEventListener("click", async () => {
      if (!lastShareCleanToken) {
        setShareStatus("Check a photo first to get a single-use token.", true);
        return;
      }
      const tok = lastShareCleanToken;
      lastShareCleanToken = "";
      shareCleanBtn.hidden = true;
      try {
        const res = await fetchJson("/api/share/clean-copy", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ confirm_token: tok }),
        });
        renderShareResult(res);
        setShareStatus(String(res.plain_summary || "Clean copy created."), false);
      } catch (err) {
        setShareStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const shareUndoBtn = $("cc-share-undo-btn");
  if (shareUndoBtn) {
    shareUndoBtn.addEventListener("click", async () => {
      try {
        const res = await fetchJson("/api/share/undo", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        renderShareResult(res);
        setShareStatus(String(res.plain_summary || "Undid last Safe Share action."), false);
      } catch (err) {
        setShareStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const shareBundlePreviewBtn = $("cc-share-bundle-preview-btn");
  if (shareBundlePreviewBtn) {
    shareBundlePreviewBtn.addEventListener("click", async () => {
      const inp = $("cc-share-bundle-input");
      const nameInp = $("cc-share-bundle-name-input");
      const confirmBtn = $("cc-share-bundle-confirm-btn");
      lastShareBundleToken = "";
      if (confirmBtn) confirmBtn.hidden = true;
      const rawPaths = inp ? String(inp.value || "").trim() : "";
      if (!rawPaths) {
        setShareStatus("Enter 1-20 comma-separated file paths inside your 6 standard folders.", true);
        return;
      }
      const paths = rawPaths.split(",").map((s) => s.trim()).filter(Boolean);
      const bundleName = nameInp ? String(nameInp.value || "").trim() : "";
      try {
        const res = await fetchJson("/api/share/bundle", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ paths, bundle_name: bundleName || undefined }),
        });
        renderShareResult(res);
        setShareStatus(String(res.plain_summary || "Bundle preview ready."), false);
        if (res && res.confirm_token) {
          lastShareBundleToken = String(res.confirm_token);
          if (confirmBtn) confirmBtn.hidden = false;
        }
      } catch (err) {
        setShareStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const shareBundleConfirmBtn = $("cc-share-bundle-confirm-btn");
  if (shareBundleConfirmBtn) {
    shareBundleConfirmBtn.addEventListener("click", async () => {
      if (!lastShareBundleToken) {
        setShareStatus("Preview a bundle first to get a single-use token.", true);
        return;
      }
      const tok = lastShareBundleToken;
      lastShareBundleToken = "";
      shareBundleConfirmBtn.hidden = true;
      try {
        const res = await fetchJson("/api/share/bundle", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ confirm_token: tok }),
        });
        renderShareResult(res);
        setShareStatus(String(res.plain_summary || "Bundle created."), false);
      } catch (err) {
        setShareStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const textHelperRunBtn = $("cc-text-helper-run-btn");
  if (textHelperRunBtn) {
    textHelperRunBtn.addEventListener("click", async () => {
      const modeEl = $("cc-text-mode-select");
      const inpEl = $("cc-text-helper-input");
      const mode = modeEl ? String(modeEl.value || "clean_text") : "clean_text";
      const text = inpEl ? String(inpEl.value || "") : "";
      try {
        const res = await fetchJson("/api/text/transform", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ mode, text }),
        });
        renderTextHelperResult(res);
        setTextHelperStatus(String(res.plain_summary || "Transformed offline."), false);
      } catch (err) {
        setTextHelperStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  // --- Upgrade 40: Unified Plain-English OS Checkup (ADR 0114, lazy & DOM-safe) ---
  function setOsCheckupStatus(msg, isErr) {
    setBoxStatus("cc-checkup-status", msg, Boolean(isErr));
  }

  function renderOsCheckup(data) {
    const host = $("cc-checkup-result-box");
    const pill = $("cc-checkup-grade-pill");
    if (!host) return;
    if (!data || !data.ok) {
      if (pill) {
        pill.textContent = "Unavailable";
        pill.className = "badge off";
      }
      host.replaceChildren(el("p", "cc-empty", "Could not run OS checkup right now."));
      return;
    }
    const isGood = data.grade === "all_good";
    if (pill) {
      pill.textContent = String(data.grade_label || (isGood ? "All Good" : "Needs Attention"));
      pill.className = isGood ? "badge ok" : "badge warn";
    }
    const frag = document.createDocumentFragment();
    frag.appendChild(el("p", "cc-meta", String(data.headline || "")));

    const pillars = Array.isArray(data.pillars) ? data.pillars : [];
    const list = el("div", "cc-list");
    for (const p of pillars) {
      const row = el("div", "cc-list-row");
      const head = el("div", "cc-section-head");
      head.appendChild(el("strong", "", String(p.label || p.id || "Pillar")));
      const statusStr = String(p.status || "PASS");
      head.appendChild(el("span", statusStr === "PASS" ? "badge ok" : "badge warn", statusStr));
      row.appendChild(head);
      row.appendChild(el("p", "cc-meta", String(p.summary || "")));
      list.appendChild(row);
    }
    frag.appendChild(list);

    const recs = Array.isArray(data.recommendations) ? data.recommendations : [];
    if (recs.length) {
      const recWrap = el("div", "cc-list");
      recWrap.appendChild(el("strong", "", "Recommendations"));
      for (const r of recs) {
        recWrap.appendChild(el("p", "cc-meta", "• " + String(r)));
      }
      frag.appendChild(recWrap);
    }
    host.replaceChildren(frag);
  }

  async function loadOsCheckupLive(explicitClick) {
    if (explicitClick) setOsCheckupStatus("Running read-only OS checkup...", false);
    try {
      const data = await fetchJson("/api/checkup");
      renderOsCheckup(data);
      if (explicitClick) setOsCheckupStatus("Checkup complete (read-only).", false);
    } catch (err) {
      const host = $("cc-checkup-result-box");
      if (host) host.replaceChildren(el("p", "cc-empty", "Could not run OS checkup right now."));
      if (explicitClick) setOsCheckupStatus(String(err && err.message ? err.message : err), true);
    }
  }

  const checkupRunBtn = $("cc-checkup-run-btn");
  if (checkupRunBtn) {
    checkupRunBtn.addEventListener("click", () => { loadOsCheckupLive(true); });
  }

  // --- Upgrade 41: Focus & Distraction Shield + Everyday File Converter (ADR 0115, lazy & DOM-safe) ---
  function setFocusShieldStatus(msg, isErr) {
    setBoxStatus("cc-focus-shield-status", msg, Boolean(isErr));
  }

  function renderFocusShield(data) {
    const box = $("cc-focus-shield-box");
    const badge = $("cc-focus-shield-badge");
    if (!box) return;
    if (!data || !data.ok) {
      if (badge) {
        badge.textContent = "unavailable";
        badge.className = "badge off";
      }
      box.replaceChildren(el("p", "cc-empty", "Could not load Focus Shield status right now."));
      return;
    }
    const active = Boolean(data.active);
    if (badge) {
      badge.textContent = active ? ("active • " + String(data.remaining_human || "")) : "off";
      badge.className = active ? "badge ok" : "badge off";
    }
    const frag = document.createDocumentFragment();
    frag.appendChild(el("p", "cc-meta", String(data.summary || "")));

    const hist = Array.isArray(data.history) ? data.history.slice(0, 5) : [];
    if (hist.length) {
      const list = el("div", "cc-list");
      list.appendChild(el("strong", "", "Recent Focus Sessions"));
      for (const item of hist) {
        const mins = Math.max(1, Math.round(Number(item.elapsed_seconds || 0) / 60));
        const txt = String(item.label || "Deep Focus") + " (" + String(item.preset || "quiet") + ") • " + mins + "m • " + String(item.reason || "ended");
        list.appendChild(el("p", "cc-meta", "• " + txt));
      }
      frag.appendChild(list);
    }
    box.replaceChildren(frag);
  }

  async function loadFocusShieldLive() {
    try {
      const data = await fetchJson("/api/focus");
      renderFocusShield(data);
    } catch (err) {
      const box = $("cc-focus-shield-box");
      if (box) box.replaceChildren(el("p", "cc-empty", "Could not load Focus Shield status."));
    }
  }

  const focusStartBtn = $("cc-focus-start-btn");
  if (focusStartBtn) {
    focusStartBtn.addEventListener("click", async () => {
      const minsEl = $("cc-focus-minutes-input");
      const labelEl = $("cc-focus-label-input");
      const presetEl = $("cc-focus-preset-select");
      const minutes = minsEl ? Number(minsEl.value || 25) : 25;
      const label = labelEl ? String(labelEl.value || "Deep Focus") : "Deep Focus";
      const preset = presetEl ? String(presetEl.value || "quiet") : "quiet";
      setFocusShieldStatus("Starting Focus Shield...", false);
      try {
        const res = await fetchJson("/api/focus/start", {
          method: "POST",
          body: JSON.stringify({ minutes, label, preset }),
        });
        renderFocusShield(res);
        setFocusShieldStatus(String(res.summary || "Focus Shield started."), false);
      } catch (err) {
        setFocusShieldStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const focusStopBtn = $("cc-focus-stop-btn");
  if (focusStopBtn) {
    focusStopBtn.addEventListener("click", async () => {
      setFocusShieldStatus("Stopping Focus Shield and restoring settings...", false);
      try {
        const res = await fetchJson("/api/focus/stop", {
          method: "POST",
          body: JSON.stringify({ reason: "user_ended" }),
        });
        renderFocusShield(res);
        setFocusShieldStatus(String(res.summary || "Focus Shield stopped."), false);
      } catch (err) {
        setFocusShieldStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  let lastConvertToken = "";
  let lastConvertUndoId = "";

  function setConvertStatus(msg, isErr) {
    setBoxStatus("cc-convert-status", msg, Boolean(isErr));
  }

  function renderConvertBox(lines) {
    const box = $("cc-convert-result-box");
    if (!box) return;
    const frag = document.createDocumentFragment();
    for (const line of lines) {
      frag.appendChild(el("p", "cc-meta", String(line)));
    }
    box.replaceChildren(frag);
  }

  async function loadConvertFormatsLive() {
    const badge = $("cc-convert-formats-badge");
    try {
      const data = await fetchJson("/api/convert/formats");
      const convs = Array.isArray(data.conversions) ? data.conversions.filter((c) => c.available) : [];
      if (badge) {
        badge.textContent = convs.length + " offline";
        badge.className = "badge ok";
      }
      renderConvertBox([String(data.summary || "Offline conversions ready.")]);
    } catch (err) {
      if (badge) {
        badge.textContent = "unavailable";
        badge.className = "badge off";
      }
    }
  }

  const convertPreviewBtn = $("cc-convert-preview-btn");
  if (convertPreviewBtn) {
    convertPreviewBtn.addEventListener("click", async () => {
      const srcEl = $("cc-convert-source-input");
      const dstEl = $("cc-convert-target-select");
      const runBtn = $("cc-convert-run-btn");
      lastConvertToken = "";
      if (runBtn) runBtn.hidden = true;
      const source_path = srcEl ? String(srcEl.value || "").trim() : "";
      const target_format = dstEl ? String(dstEl.value || "txt").trim() : "txt";
      if (!source_path) {
        setConvertStatus("Enter a file path inside Desktop, Documents, Downloads, Pictures, Music, or Videos.", true);
        return;
      }
      setConvertStatus("Checking file and building safe preview...", false);
      try {
        const res = await fetchJson("/api/convert/preview", {
          method: "POST",
          body: JSON.stringify({ source_path, target_format }),
        });
        if (!res.ok) {
          setConvertStatus(String(res.error || "Conversion preview refused."), true);
          return;
        }
        lastConvertToken = String(res.confirm_token || "");
        if (runBtn && lastConvertToken) runBtn.hidden = false;
        renderConvertBox([
          String(res.summary || "Preview ready."),
          "Output: " + String(res.output_path || ""),
        ]);
        setConvertStatus("Preview ready. Click Convert Now to create the new file.", false);
      } catch (err) {
        setConvertStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const convertRunBtn = $("cc-convert-run-btn");
  if (convertRunBtn) {
    convertRunBtn.addEventListener("click", async () => {
      const undoBtn = $("cc-convert-undo-btn");
      if (!lastConvertToken) {
        setConvertStatus("Preview a conversion first.", true);
        return;
      }
      setConvertStatus("Converting offline...", false);
      try {
        const res = await fetchJson("/api/convert/run", {
          method: "POST",
          body: JSON.stringify({ confirm_token: lastConvertToken }),
        });
        lastConvertToken = "";
        convertRunBtn.hidden = true;
        if (!res.ok) {
          setConvertStatus(String(res.error || "Conversion failed."), true);
          return;
        }
        lastConvertUndoId = String(res.undo_id || "");
        if (undoBtn && lastConvertUndoId) undoBtn.hidden = false;
        renderConvertBox([
          String(res.summary || "Conversion complete."),
          "Saved to: " + String(res.output_path || ""),
        ]);
        setConvertStatus("Done! Original file untouched.", false);
      } catch (err) {
        setConvertStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const convertUndoBtn = $("cc-convert-undo-btn");
  if (convertUndoBtn) {
    convertUndoBtn.addEventListener("click", async () => {
      if (!lastConvertUndoId) return;
      setConvertStatus("Undoing last conversion...", false);
      try {
        const res = await fetchJson("/api/convert/undo", {
          method: "POST",
          body: JSON.stringify({ undo_id: lastConvertUndoId }),
        });
        lastConvertUndoId = "";
        convertUndoBtn.hidden = true;
        renderConvertBox([String(res.summary || "Undone.")]);
        setConvertStatus(String(res.summary || "Conversion undone."), false);
      } catch (err) {
        setConvertStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  // ---------- Upgrade 42: Privacy-First Clipboard Helper & Everyday Document Reader ----------
  let clipVaultPaused = false;
  let lastClipClearToken = "";
  let lastDocExportToken = "";

  function setClipStatus(msg, isError) {
    const node = $("cc-clip-status");
    if (!node) return;
    if (!msg) {
      node.hidden = true;
      node.textContent = "";
      return;
    }
    node.hidden = false;
    node.textContent = String(msg);
    node.classList.toggle("err", Boolean(isError));
  }

  function renderClipboardVault(data) {
    const box = $("cc-clip-vault-box");
    const badge = $("cc-clip-vault-badge");
    const pauseBtn = $("cc-clip-pause-btn");
    if (!box) return;
    clipVaultPaused = Boolean(data && data.paused);
    if (badge) {
      badge.textContent = clipVaultPaused ? "paused" : String((data && data.total_count) || 0) + " local";
      badge.className = "badge " + (clipVaultPaused ? "off" : "on");
    }
    if (pauseBtn) {
      pauseBtn.textContent = clipVaultPaused ? "Resume" : "Pause";
    }
    const items = (data && Array.isArray(data.items)) ? data.items : [];
    const frag = document.createDocumentFragment();
    if (!items.length) {
      frag.appendChild(el("p", "cc-empty", String((data && data.summary) || "Your local clipboard history is empty.")));
      box.replaceChildren(frag);
      return;
    }
    const list = el("div", "cc-list");
    for (const item of items.slice(0, 15)) {
      const row = el("div", "cc-item-row");
      const textWrap = el("div", "cc-item-main");
      const title = (item.pinned ? "[Pinned] " : "") + String(item.preview || "");
      textWrap.appendChild(el("p", "", title));
      textWrap.appendChild(el("p", "cc-meta", String(item.word_count || 0) + " words • " + String(item.char_count || 0) + " chars"));
      row.appendChild(textWrap);

      const actions = el("div", "cc-actions-row");
      const pinBtn = el("button", "mini-btn", item.pinned ? "Unpin" : "Pin");
      pinBtn.type = "button";
      pinBtn.addEventListener("click", async () => {
        try {
          const res = await fetchJson("/api/clipboard/pin", {
            method: "POST",
            body: JSON.stringify({ item_id: item.id }),
          });
          setClipStatus(String(res.summary || "Updated pin."), !res.ok);
          await loadClipboardVaultLive();
        } catch (err) {
          setClipStatus(String(err && err.message ? err.message : err), true);
        }
      });
      const delBtn = el("button", "mini-btn", "Delete");
      delBtn.type = "button";
      delBtn.addEventListener("click", async () => {
        try {
          const res = await fetchJson("/api/clipboard/delete", {
            method: "POST",
            body: JSON.stringify({ item_id: item.id }),
          });
          setClipStatus(String(res.summary || "Removed clip."), !res.ok);
          await loadClipboardVaultLive();
        } catch (err) {
          setClipStatus(String(err && err.message ? err.message : err), true);
        }
      });
      actions.appendChild(pinBtn);
      actions.appendChild(delBtn);
      row.appendChild(actions);
      list.appendChild(row);
    }
    frag.appendChild(list);
    box.replaceChildren(frag);
  }

  async function loadClipboardVaultLive() {
    const searchEl = $("cc-clip-search-input");
    const q = searchEl ? String(searchEl.value || "").trim() : "";
    const url = q ? "/api/clipboard?q=" + encodeURIComponent(q) : "/api/clipboard";
    try {
      const data = await fetchJson(url);
      renderClipboardVault(data);
    } catch (err) {
      const box = $("cc-clip-vault-box");
      if (box) box.replaceChildren(el("p", "cc-empty", "Could not load local clipboard history."));
    }
  }

  const clipSearchInput = $("cc-clip-search-input");
  if (clipSearchInput) {
    clipSearchInput.addEventListener("input", () => {
      loadClipboardVaultLive();
    });
  }

  const clipAddBtn = $("cc-clip-add-btn");
  if (clipAddBtn) {
    clipAddBtn.addEventListener("click", async () => {
      const inp = $("cc-clip-add-input");
      const cleanEl = $("cc-clip-clean-check");
      const text = inp ? String(inp.value || "") : "";
      const clean = Boolean(cleanEl && cleanEl.checked);
      if (!text.trim()) {
        setClipStatus("Enter some text to save locally.", true);
        return;
      }
      try {
        const res = await fetchJson("/api/clipboard/add", {
          method: "POST",
          body: JSON.stringify({ text, clean, source: "ui" }),
        });
        if (inp && res.saved) inp.value = "";
        setClipStatus(String(res.summary || res.error || "Done."), !res.ok || Boolean(res.skipped_sensitive));
        await loadClipboardVaultLive();
      } catch (err) {
        setClipStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const clipPauseBtn = $("cc-clip-pause-btn");
  if (clipPauseBtn) {
    clipPauseBtn.addEventListener("click", async () => {
      try {
        const res = await fetchJson("/api/clipboard/pause", {
          method: "POST",
          body: JSON.stringify({ paused: !clipVaultPaused }),
        });
        setClipStatus(String(res.summary || "Updated pause state."), !res.ok);
        await loadClipboardVaultLive();
      } catch (err) {
        setClipStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const clipClearPreviewBtn = $("cc-clip-clear-preview-btn");
  if (clipClearPreviewBtn) {
    clipClearPreviewBtn.addEventListener("click", async () => {
      const runBtn = $("cc-clip-clear-run-btn");
      try {
        const res = await fetchJson("/api/clipboard/clear/preview", {
          method: "POST",
          body: JSON.stringify({ include_pinned: false }),
        });
        lastClipClearToken = String(res.confirm_token || "");
        if (runBtn) runBtn.hidden = !(lastClipClearToken && Number(res.count || 0) > 0);
        setClipStatus(String(res.summary || "Preview ready."), !res.ok);
      } catch (err) {
        setClipStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const clipClearRunBtn = $("cc-clip-clear-run-btn");
  if (clipClearRunBtn) {
    clipClearRunBtn.addEventListener("click", async () => {
      if (!lastClipClearToken) return;
      try {
        const res = await fetchJson("/api/clipboard/clear/run", {
          method: "POST",
          body: JSON.stringify({ confirm_token: lastClipClearToken }),
        });
        lastClipClearToken = "";
        clipClearRunBtn.hidden = true;
        setClipStatus(String(res.summary || "Cleared."), !res.ok);
        await loadClipboardVaultLive();
      } catch (err) {
        setClipStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  function setDocStatus(msg, isError) {
    const node = $("cc-doc-status");
    if (!node) return;
    if (!msg) {
      node.hidden = true;
      node.textContent = "";
      return;
    }
    node.hidden = false;
    node.textContent = String(msg);
    node.classList.toggle("err", Boolean(isError));
  }

  function renderDocBox(lines) {
    const box = $("cc-doc-result-box");
    if (!box) return;
    const frag = document.createDocumentFragment();
    for (const line of lines) {
      frag.appendChild(el("p", "cc-meta", String(line)));
    }
    box.replaceChildren(frag);
  }

  const docInspectBtn = $("cc-doc-inspect-btn");
  if (docInspectBtn) {
    docInspectBtn.addEventListener("click", async () => {
      const inp = $("cc-doc-path-input");
      const path = inp ? String(inp.value || "").trim() : "";
      if (!path) {
        setDocStatus("Enter a document path inside your standard user folders.", true);
        return;
      }
      setDocStatus("Reading document offline...", false);
      try {
        const res = await fetchJson("/api/doc/inspect", {
          method: "POST",
          body: JSON.stringify({ path }),
        });
        if (!res.ok) {
          setDocStatus(String(res.error || "Could not inspect document."), true);
          return;
        }
        const lines = [String(res.summary || "")];
        if (res.preview) lines.push(String(res.preview));
        renderDocBox(lines);
        setDocStatus("Document inspected offline (read-only).", false);
      } catch (err) {
        setDocStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const docExportPreviewBtn = $("cc-doc-export-preview-btn");
  if (docExportPreviewBtn) {
    docExportPreviewBtn.addEventListener("click", async () => {
      const inp = $("cc-doc-path-input");
      const runBtn = $("cc-doc-export-run-btn");
      const sourcePath = inp ? String(inp.value || "").trim() : "";
      if (!sourcePath) {
        setDocStatus("Enter a document path first.", true);
        return;
      }
      setDocStatus("Preparing safe .txt export preview...", false);
      try {
        const res = await fetchJson("/api/doc/export/preview", {
          method: "POST",
          body: JSON.stringify({ source_path: sourcePath }),
        });
        if (!res.ok) {
          lastDocExportToken = "";
          if (runBtn) runBtn.hidden = true;
          setDocStatus(String(res.error || "Preview refused."), true);
          return;
        }
        lastDocExportToken = String(res.confirm_token || "");
        if (runBtn) runBtn.hidden = !lastDocExportToken;
        renderDocBox([
          String(res.summary || "Preview ready."),
          "Output: " + String(res.output_path || ""),
        ]);
        setDocStatus("Preview ready. Click Export .txt Now to write the plain-text copy.", false);
      } catch (err) {
        setDocStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const docExportRunBtn = $("cc-doc-export-run-btn");
  if (docExportRunBtn) {
    docExportRunBtn.addEventListener("click", async () => {
      if (!lastDocExportToken) {
        setDocStatus("Preview the export first.", true);
        return;
      }
      setDocStatus("Exporting plain text...", false);
      try {
        const res = await fetchJson("/api/doc/export/run", {
          method: "POST",
          body: JSON.stringify({ confirm_token: lastDocExportToken }),
        });
        lastDocExportToken = "";
        docExportRunBtn.hidden = true;
        if (!res.ok) {
          setDocStatus(String(res.error || "Export failed."), true);
          return;
        }
        renderDocBox([
          String(res.summary || "Export complete."),
          "Saved to: " + String(res.output_path || ""),
        ]);
        setDocStatus("Done! Original document untouched.", false);
      } catch (err) {
        setDocStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }


  // ---------- Upgrade 43: Everyday Notes & Reminders + Smart Duplicate File Finder ----------
  let lastDupesScanPaths = [];
  let lastDupesConfirmToken = "";

  function setNotesStatus(msg, isError) {
    const st = $("cc-notes-status");
    if (!st) return;
    st.textContent = msg;
    st.className = "cc-status-msg" + (isError ? " err" : "");
    st.hidden = !msg;
  }

  function renderQuickNotes(data) {
    const box = $("cc-quick-notes-box");
    const badge = $("cc-quick-notes-badge");
    if (!box) return;
    const openCount = Number((data && data.open_count) || 0);
    if (badge) {
      badge.textContent = String(openCount) + " open";
      badge.className = "badge " + (openCount > 0 ? "on" : "off");
    }
    const notes = (data && Array.isArray(data.notes)) ? data.notes : [];
    const frag = document.createDocumentFragment();
    if (!notes.length) {
      frag.appendChild(el("p", "cc-empty", String((data && data.summary) || "No local notes right now.")));
      box.replaceChildren(frag);
      return;
    }
    const list = el("div", "cc-list");
    for (const note of notes.slice(0, 20)) {
      const row = el("div", "cc-item-row");
      const main = el("div", "cc-item-main");
      const prefix = (note.done ? "[Done] " : "") + (note.pinned ? "[Pinned] " : "");
      main.appendChild(el("p", "", prefix + String(note.text || "")));
      const metaParts = [];
      if (note.tag) metaParts.push("#" + String(note.tag));
      if (note.due_label) metaParts.push("Due: " + String(note.due_label));
      if (note.created_at) metaParts.push(String(note.created_at));
      if (metaParts.length) main.appendChild(el("span", "cc-meta", metaParts.join(" · ")));
      row.appendChild(main);

      const actions = el("div", "cc-item-actions");
      const doneBtn = el("button", "mini-btn", note.done ? "Reopen" : "Done");
      doneBtn.type = "button";
      doneBtn.addEventListener("click", async () => {
        try {
          const res = await fetchJson("/api/notes/toggle", {
            method: "POST",
            body: JSON.stringify({ note_id: note.id, action: "done" }),
          });
          setNotesStatus(String(res.summary || "Updated note."), !res.ok);
          await loadQuickNotesLive();
        } catch (err) {
          setNotesStatus(String(err && err.message ? err.message : err), true);
        }
      });
      actions.appendChild(doneBtn);

      const pinBtn = el("button", "mini-btn", note.pinned ? "Unpin" : "Pin");
      pinBtn.type = "button";
      pinBtn.addEventListener("click", async () => {
        try {
          const res = await fetchJson("/api/notes/toggle", {
            method: "POST",
            body: JSON.stringify({ note_id: note.id, action: "pin" }),
          });
          setNotesStatus(String(res.summary || "Updated pin."), !res.ok);
          await loadQuickNotesLive();
        } catch (err) {
          setNotesStatus(String(err && err.message ? err.message : err), true);
        }
      });
      actions.appendChild(pinBtn);

      const delBtn = el("button", "mini-btn", "Delete");
      delBtn.type = "button";
      delBtn.addEventListener("click", async () => {
        try {
          const res = await fetchJson("/api/notes/delete", {
            method: "POST",
            body: JSON.stringify({ note_id: note.id }),
          });
          setNotesStatus(String(res.summary || "Removed note."), !res.ok);
          await loadQuickNotesLive();
        } catch (err) {
          setNotesStatus(String(err && err.message ? err.message : err), true);
        }
      });
      actions.appendChild(delBtn);

      row.appendChild(actions);
      list.appendChild(row);
    }
    frag.appendChild(list);
    box.replaceChildren(frag);
  }

  async function loadQuickNotesLive() {
    const searchEl = $("cc-notes-search-input");
    const doneEl = $("cc-notes-include-done");
    const params = new URLSearchParams();
    const q = searchEl ? String(searchEl.value || "").trim() : "";
    if (q) params.set("q", q);
    if (doneEl && doneEl.checked) params.set("include_done", "1");
    const qs = params.toString();
    const url = qs ? "/api/notes?" + qs : "/api/notes";
    try {
      const data = await fetchJson(url);
      renderQuickNotes(data);
    } catch (err) {
      setNotesStatus(String(err && err.message ? err.message : err), true);
    }
  }

  const notesSearchInput = $("cc-notes-search-input");
  if (notesSearchInput) {
    notesSearchInput.addEventListener("input", () => { loadQuickNotesLive(); });
  }
  const notesIncludeDone = $("cc-notes-include-done");
  if (notesIncludeDone) {
    notesIncludeDone.addEventListener("change", () => { loadQuickNotesLive(); });
  }
  const notesAddBtn = $("cc-notes-add-btn");
  if (notesAddBtn) {
    notesAddBtn.addEventListener("click", async () => {
      const textEl = $("cc-notes-text-input");
      const tagEl = $("cc-notes-tag-input");
      const dueEl = $("cc-notes-due-input");
      const text = textEl ? String(textEl.value || "").trim() : "";
      if (!text) {
        setNotesStatus("Write a note or reminder first.", true);
        return;
      }
      try {
        const res = await fetchJson("/api/notes/add", {
          method: "POST",
          body: JSON.stringify({
            text,
            tag: tagEl ? String(tagEl.value || "").trim() : "",
            due_label: dueEl ? String(dueEl.value || "").trim() : "",
          }),
        });
        if (res.ok) {
          if (textEl) textEl.value = "";
          if (tagEl) tagEl.value = "";
          if (dueEl) dueEl.value = "";
        }
        setNotesStatus(String(res.summary || res.error || "Saved."), !res.ok);
        await loadQuickNotesLive();
      } catch (err) {
        setNotesStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }
  const notesUndoBtn = $("cc-notes-undo-btn");
  if (notesUndoBtn) {
    notesUndoBtn.addEventListener("click", async () => {
      try {
        const res = await fetchJson("/api/notes/undo", {
          method: "POST",
          body: JSON.stringify({}),
        });
        setNotesStatus(String(res.summary || res.error || "Restored."), !res.ok);
        await loadQuickNotesLive();
      } catch (err) {
        setNotesStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  function setDupesStatus(msg, isError) {
    const st = $("cc-dupes-status");
    if (!st) return;
    st.textContent = msg;
    st.className = "cc-status-msg" + (isError ? " err" : "");
    st.hidden = !msg;
  }

  function renderDupesBox(groups, summaryText) {
    const box = $("cc-dupes-result-box");
    const badge = $("cc-dupes-badge");
    if (!box) return;
    const frag = document.createDocumentFragment();
    frag.appendChild(el("p", "cc-meta", String(summaryText || "")));
    if (badge) {
      badge.textContent = groups.length ? String(groups.length) + " groups" : "clean";
      badge.className = "badge " + (groups.length ? "on" : "off");
    }
    if (groups.length) {
      const list = el("div", "cc-list");
      for (const grp of groups.slice(0, 12)) {
        const row = el("div", "cc-item-row");
        const main = el("div", "cc-item-main");
        main.appendChild(el("p", "", "Keep: " + String(grp.keep_path || "") + " (" + String(grp.size_human || "") + ")"));
        const extras = Array.isArray(grp.duplicate_paths) ? grp.duplicate_paths : [];
        main.appendChild(el("span", "cc-meta", "Extra copies (" + String(extras.length) + "): " + extras.join(", ")));
        row.appendChild(main);
        list.appendChild(row);
      }
      frag.appendChild(list);
    }
    box.replaceChildren(frag);
  }

  const dupesScanBtn = $("cc-dupes-scan-btn");
  if (dupesScanBtn) {
    dupesScanBtn.addEventListener("click", async () => {
      const folderEl = $("cc-dupes-folder-input");
      const previewBtn = $("cc-dupes-preview-btn");
      const trashBtn = $("cc-dupes-trash-btn");
      const folderPath = folderEl ? String(folderEl.value || "").trim() : "";
      lastDupesConfirmToken = "";
      if (trashBtn) trashBtn.hidden = true;
      setDupesStatus("Scanning allowlisted folders for exact duplicates...", false);
      try {
        const res = await fetchJson("/api/duplicates/scan", {
          method: "POST",
          body: JSON.stringify(folderPath ? { folder_path: folderPath } : {}),
        });
        if (!res.ok) {
          lastDupesScanPaths = [];
          if (previewBtn) previewBtn.hidden = true;
          setDupesStatus(String(res.error || "Scan refused."), true);
          return;
        }
        const groups = Array.isArray(res.groups) ? res.groups : [];
        lastDupesScanPaths = [];
        for (const g of groups) {
          for (const p of (Array.isArray(g.duplicate_paths) ? g.duplicate_paths : [])) {
            lastDupesScanPaths.push(String(p));
          }
        }
        if (previewBtn) previewBtn.hidden = lastDupesScanPaths.length === 0;
        renderDupesBox(groups, String(res.summary || "Scan complete."));
        setDupesStatus("Read-only scan complete.", false);
      } catch (err) {
        setDupesStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const dupesPreviewBtn = $("cc-dupes-preview-btn");
  if (dupesPreviewBtn) {
    dupesPreviewBtn.addEventListener("click", async () => {
      const trashBtn = $("cc-dupes-trash-btn");
      if (!lastDupesScanPaths.length) {
        setDupesStatus("Run a scan first.", true);
        return;
      }
      setDupesStatus("Verifying last-copy protection...", false);
      try {
        const res = await fetchJson("/api/duplicates/preview", {
          method: "POST",
          body: JSON.stringify({ paths: lastDupesScanPaths }),
        });
        if (!res.ok) {
          lastDupesConfirmToken = "";
          if (trashBtn) trashBtn.hidden = true;
          setDupesStatus(String(res.error || "Preview refused."), true);
          return;
        }
        lastDupesConfirmToken = String(res.confirm_token || "");
        if (trashBtn) trashBtn.hidden = !lastDupesConfirmToken;
        setDupesStatus(String(res.summary || "Preview ready. Click Move Extras to Trash."), false);
      } catch (err) {
        setDupesStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const dupesTrashBtn = $("cc-dupes-trash-btn");
  if (dupesTrashBtn) {
    dupesTrashBtn.addEventListener("click", async () => {
      if (!lastDupesConfirmToken) {
        setDupesStatus("Preview safe cleanup first.", true);
        return;
      }
      setDupesStatus("Moving extra duplicates to reversible SiOS trash...", false);
      try {
        const res = await fetchJson("/api/duplicates/trash", {
          method: "POST",
          body: JSON.stringify({ confirm_token: lastDupesConfirmToken }),
        });
        lastDupesConfirmToken = "";
        dupesTrashBtn.hidden = true;
        if (!res.ok) {
          setDupesStatus(String(res.error || "Cleanup failed."), true);
          return;
        }
        lastDupesScanPaths = [];
        const previewBtn = $("cc-dupes-preview-btn");
        if (previewBtn) previewBtn.hidden = true;
        renderDupesBox([], String(res.summary || "Moved duplicates to reversible trash."));
        setDupesStatus("Done! You can restore them anytime with Undo Last Cleanup.", false);
      } catch (err) {
        setDupesStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const dupesUndoBtn = $("cc-dupes-undo-btn");
  if (dupesUndoBtn) {
    dupesUndoBtn.addEventListener("click", async () => {
      setDupesStatus("Restoring last duplicate cleanup batch...", false);
      try {
        const res = await fetchJson("/api/duplicates/undo", {
          method: "POST",
          body: JSON.stringify({}),
        });
        setDupesStatus(String(res.summary || res.error || "Undo finished."), !res.ok);
      } catch (err) {
        setDupesStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  // --- Upgrade 44: Safe Archive & Zip Helper + Everyday Calculator & World Clock (ADR 0118) ---
  let lastArchiveExtractToken = "";
  let lastArchiveZipToken = "";

  function setArchiveStatus(msg, isError) {
    const el = $("cc-archive-status");
    if (!el) return;
    el.textContent = String(msg || "");
    el.hidden = !msg;
    el.classList.toggle("err", Boolean(isError));
  }

  function renderArchiveBox(summary, entries, warnings) {
    const box = $("cc-archive-box");
    if (!box) return;
    const frag = document.createDocumentFragment();
    const p = document.createElement("p");
    p.className = "cc-meta";
    p.textContent = String(summary || "");
    frag.appendChild(p);
    if (Array.isArray(warnings) && warnings.length) {
      const warnList = document.createElement("ul");
      warnList.className = "cc-list";
      for (const w of warnings.slice(0, 10)) {
        const li = document.createElement("li");
        li.className = "cc-item err";
        li.textContent = String(w);
        warnList.appendChild(li);
      }
      frag.appendChild(warnList);
    }
    if (Array.isArray(entries) && entries.length) {
      const list = document.createElement("ul");
      list.className = "cc-list";
      for (const e of entries.slice(0, 20)) {
        const li = document.createElement("li");
        li.className = "cc-item";
        li.textContent = String(e.name || "") + " (" + String(e.size_human || "0 B") + ")";
        list.appendChild(li);
      }
      frag.appendChild(list);
    }
    box.replaceChildren(frag);
  }

  const archiveInspectBtn = $("cc-archive-inspect-btn");
  if (archiveInspectBtn) {
    archiveInspectBtn.addEventListener("click", async () => {
      const inputEl = $("cc-archive-path-input");
      const badge = $("cc-archive-badge");
      const pathVal = inputEl ? String(inputEl.value || "").trim() : "";
      if (!pathVal) {
        setArchiveStatus("Enter an archive path inside your user folders.", true);
        return;
      }
      setArchiveStatus("Inspecting archive safety...", false);
      try {
        const res = await fetchJson("/api/archive/inspect", {
          method: "POST",
          body: JSON.stringify({ archive_path: pathVal }),
        });
        if (!res.ok) {
          if (badge) badge.textContent = "blocked";
          setArchiveStatus(String(res.error || "Inspection refused."), true);
          return;
        }
        if (badge) badge.textContent = res.safe ? "safe" : "blocked";
        renderArchiveBox(res.summary, res.entries, res.warnings);
        setArchiveStatus(res.safe ? "Read-only inspection passed." : "Unsafe archive blocked.", !res.safe);
      } catch (err) {
        setArchiveStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const archiveExtPrevBtn = $("cc-archive-extract-preview-btn");
  if (archiveExtPrevBtn) {
    archiveExtPrevBtn.addEventListener("click", async () => {
      const inputEl = $("cc-archive-path-input");
      const runBtn = $("cc-archive-extract-run-btn");
      const pathVal = inputEl ? String(inputEl.value || "").trim() : "";
      lastArchiveExtractToken = "";
      if (runBtn) runBtn.hidden = true;
      if (!pathVal) {
        setArchiveStatus("Enter an archive path to preview extraction.", true);
        return;
      }
      setArchiveStatus("Checking archive before extraction...", false);
      try {
        const res = await fetchJson("/api/archive/extract/preview", {
          method: "POST",
          body: JSON.stringify({ archive_path: pathVal }),
        });
        if (!res.ok) {
          setArchiveStatus(String(res.error || "Extract preview refused."), true);
          return;
        }
        lastArchiveExtractToken = String(res.confirm_token || "");
        if (runBtn) runBtn.hidden = !lastArchiveExtractToken;
        renderArchiveBox(res.summary, [], []);
        setArchiveStatus("Preview ready. Click Confirm Extract to unpack into a new folder.", false);
      } catch (err) {
        setArchiveStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const archiveExtRunBtn = $("cc-archive-extract-run-btn");
  if (archiveExtRunBtn) {
    archiveExtRunBtn.addEventListener("click", async () => {
      if (!lastArchiveExtractToken) {
        setArchiveStatus("Preview extraction first.", true);
        return;
      }
      setArchiveStatus("Extracting safely with size-cap protection...", false);
      try {
        const res = await fetchJson("/api/archive/extract/run", {
          method: "POST",
          body: JSON.stringify({ confirm_token: lastArchiveExtractToken }),
        });
        lastArchiveExtractToken = "";
        archiveExtRunBtn.hidden = true;
        if (!res.ok) {
          setArchiveStatus(String(res.error || "Extraction failed."), true);
          return;
        }
        renderArchiveBox(res.summary, [], []);
        setArchiveStatus("Extracted safely. You can undo anytime.", false);
      } catch (err) {
        setArchiveStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const archiveZipPrevBtn = $("cc-archive-zip-preview-btn");
  if (archiveZipPrevBtn) {
    archiveZipPrevBtn.addEventListener("click", async () => {
      const inputEl = $("cc-archive-path-input");
      const nameEl = $("cc-archive-zip-name-input");
      const runBtn = $("cc-archive-zip-run-btn");
      const pathVal = inputEl ? String(inputEl.value || "").trim() : "";
      const zipName = nameEl ? String(nameEl.value || "").trim() : "";
      lastArchiveZipToken = "";
      if (runBtn) runBtn.hidden = true;
      if (!pathVal) {
        setArchiveStatus("Enter a file or folder path to zip.", true);
        return;
      }
      setArchiveStatus("Preparing collision-safe zip preview...", false);
      try {
        const res = await fetchJson("/api/archive/zip/preview", {
          method: "POST",
          body: JSON.stringify({ source_paths: [pathVal], zip_name: zipName || undefined }),
        });
        if (!res.ok) {
          setArchiveStatus(String(res.error || "Zip preview refused."), true);
          return;
        }
        lastArchiveZipToken = String(res.confirm_token || "");
        if (runBtn) runBtn.hidden = !lastArchiveZipToken;
        renderArchiveBox(res.summary, [], []);
        setArchiveStatus("Preview ready. Click Confirm Zip to create archive.", false);
      } catch (err) {
        setArchiveStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const archiveZipRunBtn = $("cc-archive-zip-run-btn");
  if (archiveZipRunBtn) {
    archiveZipRunBtn.addEventListener("click", async () => {
      if (!lastArchiveZipToken) {
        setArchiveStatus("Preview zip creation first.", true);
        return;
      }
      setArchiveStatus("Creating zip archive...", false);
      try {
        const res = await fetchJson("/api/archive/zip/run", {
          method: "POST",
          body: JSON.stringify({ confirm_token: lastArchiveZipToken }),
        });
        lastArchiveZipToken = "";
        archiveZipRunBtn.hidden = true;
        if (!res.ok) {
          setArchiveStatus(String(res.error || "Zip creation failed."), true);
          return;
        }
        renderArchiveBox(res.summary, [], []);
        setArchiveStatus("Zip created. Originals untouched.", false);
      } catch (err) {
        setArchiveStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const archiveUndoBtn = $("cc-archive-undo-btn");
  if (archiveUndoBtn) {
    archiveUndoBtn.addEventListener("click", async () => {
      setArchiveStatus("Undoing last archive action...", false);
      try {
        const res = await fetchJson("/api/archive/undo", {
          method: "POST",
          body: JSON.stringify({}),
        });
        setArchiveStatus(String(res.summary || res.error || "Undo finished."), !res.ok);
      } catch (err) {
        setArchiveStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  function setCalcStatus(msg, isError) {
    const el = $("cc-calc-status");
    if (!el) return;
    el.textContent = String(msg || "");
    el.hidden = !msg;
    el.classList.toggle("err", Boolean(isError));
  }

  function renderCalcBox(latestSummary, entries) {
    const box = $("cc-calc-result-box");
    const badge = $("cc-calc-badge");
    if (!box) return;
    if (badge) badge.textContent = String(Array.isArray(entries) ? entries.length : 0) + " saved";
    const frag = document.createDocumentFragment();
    if (latestSummary) {
      const strong = document.createElement("p");
      strong.className = "cc-section-title";
      strong.textContent = String(latestSummary);
      frag.appendChild(strong);
    }
    if (Array.isArray(entries) && entries.length) {
      const list = document.createElement("ul");
      list.className = "cc-list";
      for (const item of entries.slice(0, 10)) {
        const li = document.createElement("li");
        li.className = "cc-item";
        li.textContent = String(item.query || "") + " = " + String(item.result || "");
        list.appendChild(li);
      }
      frag.appendChild(list);
    } else if (!latestSummary) {
      const empty = document.createElement("p");
      empty.className = "cc-empty";
      empty.textContent = "No recent calculations yet. Try '100 km to miles' or 'what time is it in Tokyo'.";
      frag.appendChild(empty);
    }
    box.replaceChildren(frag);
  }

  async function loadCalcHistoryLive() {
    try {
      const res = await fetchJson("/api/calc/history");
      if (res && res.ok) {
        renderCalcBox("", Array.isArray(res.entries) ? res.entries : []);
      }
    } catch (_err) {
      // Keep quiet on offline/lazy failure
    }
  }

  const calcEvalBtn = $("cc-calc-eval-btn");
  const calcQueryInput = $("cc-calc-query-input");
  async function runCalcEval() {
    const q = calcQueryInput ? String(calcQueryInput.value || "").trim() : "";
    if (!q) {
      setCalcStatus("Type a calculation, unit conversion, or city timezone.", true);
      return;
    }
    setCalcStatus("Calculating offline...", false);
    try {
      const res = await fetchJson("/api/calc/eval", {
        method: "POST",
        body: JSON.stringify({ query: q }),
      });
      if (!res.ok) {
        setCalcStatus(String(res.error || "Could not evaluate query."), true);
        return;
      }
      setCalcStatus(String(res.summary || res.result || "Done."), false);
      const hist = await fetchJson("/api/calc/history");
      renderCalcBox(res.summary || res.result, hist && hist.ok ? hist.entries : []);
    } catch (err) {
      setCalcStatus(String(err && err.message ? err.message : err), true);
    }
  }
  if (calcEvalBtn) {
    calcEvalBtn.addEventListener("click", () => { runCalcEval(); });
  }
  if (calcQueryInput) {
    calcQueryInput.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        runCalcEval();
      }
    });
  }


  // --- Upgrade 45: Safe Batch File Renamer + Photo & Image Quick-Fixer (ADR 0119) ---
  let lastRenameToken = "";
  let lastImageToken = "";

  function setRenameStatus(msg, isError) {
    const el = $("cc-rename-status");
    if (!el) return;
    el.textContent = String(msg || "");
    el.hidden = !msg;
    el.classList.toggle("err", Boolean(isError));
  }

  function renderRenameBox(summary, changes, batches) {
    const box = $("cc-rename-box");
    if (!box) return;
    const frag = document.createDocumentFragment();
    if (summary) {
      const p = document.createElement("p");
      p.className = "cc-meta";
      p.textContent = String(summary);
      frag.appendChild(p);
    }
    if (Array.isArray(changes) && changes.length) {
      const ul = document.createElement("ul");
      ul.className = "cc-list";
      for (const ch of changes.slice(0, 20)) {
        const li = document.createElement("li");
        li.className = "cc-item";
        li.textContent = String(ch.old_name || "") + " -> " + String(ch.new_name || "");
        ul.appendChild(li);
      }
      frag.appendChild(ul);
    } else if (Array.isArray(batches) && batches.length) {
      const ul = document.createElement("ul");
      ul.className = "cc-list";
      for (const b of batches.slice(0, 6)) {
        const li = document.createElement("li");
        li.className = "cc-item";
        const state = b.undone ? "undone" : "applied";
        li.textContent = String(b.batch_id || "") + " (" + String(b.rule || "") + ", " + String(b.renamed_count || 0) + " files, " + state + ")";
        ul.appendChild(li);
      }
      frag.appendChild(ul);
    }
    box.replaceChildren(frag);
  }

  async function loadRenameHistoryLive() {
    try {
      const res = await fetchJson("/api/rename/history");
      if (res && res.ok) {
        const badge = $("cc-rename-badge");
        if (badge) badge.textContent = String(res.count || 0) + " batches";
        if (Array.isArray(res.batches) && res.batches.length) {
          renderRenameBox("Recent local rename batches (100% undoable):", [], res.batches);
        }
      }
    } catch (_err) {
      // keep idle state
    }
  }

  const rnPreviewBtn = $("cc-rename-preview-btn");
  const rnRunBtn = $("cc-rename-run-btn");
  const rnUndoBtn = $("cc-rename-undo-btn");

  if (rnPreviewBtn) {
    rnPreviewBtn.addEventListener("click", async () => {
      const folder = String(($("cc-rename-folder-input") || {}).value || "").trim();
      const rule = String(($("cc-rename-rule-select") || {}).value || "clean_names");
      const arg1 = String(($("cc-rename-arg1-input") || {}).value || "");
      const arg2 = String(($("cc-rename-arg2-input") || {}).value || "");
      if (!folder) {
        setRenameStatus("Enter an allowlisted folder path first.", true);
        return;
      }
      const payload = { folder_path: folder, rule };
      if (rule === "find_replace") { payload.find = arg1; payload.replace = arg2; }
      if (rule === "prefix") { payload.prefix = arg1; }
      if (rule === "suffix") { payload.suffix = arg1; }
      if (rule === "number_sequence") { payload.base = arg1 || "item"; }
      setRenameStatus("Previewing rename...", false);
      try {
        const res = await fetchJson("/api/rename/preview", { method: "POST", body: JSON.stringify(payload) });
        if (!res.ok) {
          lastRenameToken = "";
          if (rnRunBtn) rnRunBtn.hidden = true;
          setRenameStatus(String(res.error || "Could not preview rename."), true);
          return;
        }
        lastRenameToken = String(res.confirm_token || "");
        if (rnRunBtn) rnRunBtn.hidden = !lastRenameToken;
        setRenameStatus(String(res.summary || "Preview ready."), false);
        renderRenameBox(res.summary, res.changes || [], []);
      } catch (err) {
        setRenameStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  if (rnRunBtn) {
    rnRunBtn.addEventListener("click", async () => {
      if (!lastRenameToken) return;
      setRenameStatus("Applying batch rename...", false);
      try {
        const res = await fetchJson("/api/rename/run", {
          method: "POST",
          body: JSON.stringify({ confirm_token: lastRenameToken }),
        });
        lastRenameToken = "";
        rnRunBtn.hidden = true;
        if (!res.ok) {
          setRenameStatus(String(res.error || "Rename failed."), true);
          return;
        }
        setRenameStatus(String(res.summary || "Batch renamed."), false);
        renderRenameBox(res.summary, res.changes || [], []);
        loadRenameHistoryLive();
      } catch (err) {
        setRenameStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  if (rnUndoBtn) {
    rnUndoBtn.addEventListener("click", async () => {
      setRenameStatus("Undoing last rename batch...", false);
      try {
        const res = await fetchJson("/api/rename/undo", { method: "POST", body: JSON.stringify({}) });
        if (!res.ok) {
          setRenameStatus(String(res.error || "Nothing to undo."), true);
          return;
        }
        setRenameStatus(String(res.summary || "Restored original names."), false);
        loadRenameHistoryLive();
      } catch (err) {
        setRenameStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  function setImageStatus(msg, isError) {
    const el = $("cc-image-status");
    if (!el) return;
    el.textContent = String(msg || "");
    el.hidden = !msg;
    el.classList.toggle("err", Boolean(isError));
  }

  function renderImageBox(summary, lines) {
    const box = $("cc-image-box");
    if (!box) return;
    const frag = document.createDocumentFragment();
    const p = document.createElement("p");
    p.className = "cc-meta";
    p.textContent = String(summary || "");
    frag.appendChild(p);
    if (Array.isArray(lines) && lines.length) {
      const ul = document.createElement("ul");
      ul.className = "cc-list";
      for (const line of lines) {
        const li = document.createElement("li");
        li.className = "cc-item";
        li.textContent = String(line);
        ul.appendChild(li);
      }
      frag.appendChild(ul);
    }
    box.replaceChildren(frag);
  }

  const imgInspectBtn = $("cc-image-inspect-btn");
  const imgPreviewBtn = $("cc-image-preview-btn");
  const imgRunBtn = $("cc-image-run-btn");
  const imgUndoBtn = $("cc-image-undo-btn");

  if (imgInspectBtn) {
    imgInspectBtn.addEventListener("click", async () => {
      const p = String(($("cc-image-path-input") || {}).value || "").trim();
      if (!p) { setImageStatus("Enter an allowlisted image path first.", true); return; }
      setImageStatus("Inspecting image header...", false);
      try {
        const res = await fetchJson("/api/image/inspect", { method: "POST", body: JSON.stringify({ image_path: p }) });
        if (!res.ok) {
          setImageStatus(String(res.error || "Could not inspect image."), true);
          return;
        }
        setImageStatus(String(res.summary || "Inspected."), false);
        renderImageBox(res.summary, [
          "Format: " + String(res.format || ""),
          "Dimensions: " + String(res.width || 0) + " x " + String(res.height || 0) + " px (" + String(res.megapixels || 0) + " MP)",
          "File size: " + String(res.human_size || ""),
        ]);
      } catch (err) {
        setImageStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  if (imgPreviewBtn) {
    imgPreviewBtn.addEventListener("click", async () => {
      const p = String(($("cc-image-path-input") || {}).value || "").trim();
      const action = String(($("cc-image-action-select") || {}).value || "resize");
      const dimVal = String(($("cc-image-dim-input") || {}).value || "").trim();
      const paramVal = String(($("cc-image-param-input") || {}).value || "").trim();
      if (!p) { setImageStatus("Enter an allowlisted image path first.", true); return; }
      const payload = { image_path: p, action };
      if (action === "resize" && dimVal) {
        payload.max_width = Number(dimVal);
        payload.max_height = Number(dimVal);
      }
      if (action === "rotate" && paramVal) { payload.degrees = Number(paramVal); }
      if (action === "compress" && paramVal) { payload.quality = Number(paramVal); }
      setImageStatus("Preparing preview...", false);
      try {
        const res = await fetchJson("/api/image/preview", { method: "POST", body: JSON.stringify(payload) });
        if (!res.ok) {
          lastImageToken = "";
          if (imgRunBtn) imgRunBtn.hidden = true;
          setImageStatus(String(res.error || "Could not preview fix."), true);
          return;
        }
        lastImageToken = String(res.confirm_token || "");
        if (imgRunBtn) imgRunBtn.hidden = !lastImageToken;
        setImageStatus(String(res.summary || "Preview ready."), false);
        renderImageBox(res.summary, [
          "Output copy: " + String(res.output_name || ""),
          "Estimated size: " + String(res.estimated_width || 0) + " x " + String(res.estimated_height || 0) + " px",
        ]);
      } catch (err) {
        setImageStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  if (imgRunBtn) {
    imgRunBtn.addEventListener("click", async () => {
      if (!lastImageToken) return;
      setImageStatus("Saving fixed copy...", false);
      try {
        const res = await fetchJson("/api/image/run", { method: "POST", body: JSON.stringify({ confirm_token: lastImageToken }) });
        lastImageToken = "";
        imgRunBtn.hidden = true;
        if (!res.ok) {
          setImageStatus(String(res.error || "Image fix failed."), true);
          return;
        }
        setImageStatus(String(res.summary || "Saved copy."), false);
        renderImageBox(res.summary, [
          "Undo ID: " + String(res.undo_id || ""),
          "Saved copy: " + String(res.output_path || ""),
        ]);
      } catch (err) {
        setImageStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  if (imgUndoBtn) {
    imgUndoBtn.addEventListener("click", async () => {
      setImageStatus("Moving last fixed copy to SiOS trash...", false);
      try {
        const res = await fetchJson("/api/image/undo", { method: "POST", body: JSON.stringify({}) });
        if (!res.ok) {
          setImageStatus(String(res.error || "Nothing to undo."), true);
          return;
        }
        setImageStatus(String(res.summary || "Moved to trash."), false);
        renderImageBox(res.summary, []);
      } catch (err) {
        setImageStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }


  // --- Upgrade 46: Battery, Thermal & Startup Advisor + Offline PDF Toolkit (ADR 0120, lazy & DOM-safe) ---
  function setPowerStartupStatus(msg, isErr) {
    setBoxStatus("cc-power-startup-status", msg, Boolean(isErr));
  }

  function renderPowerStartup(data) {
    const host = $("cc-power-startup-box");
    const pill = $("cc-power-startup-pill");
    if (!host) return;
    if (!data || !data.ok) {
      if (pill) {
        pill.textContent = "Unavailable";
        pill.className = "badge off";
      }
      host.replaceChildren(el("p", "cc-empty", "Could not read power and thermal sensors right now."));
      return;
    }
    const tVerdict = String((data.thermals && data.thermals.verdict) || "Unknown");
    const bVerdict = String((data.battery && data.battery.verdict) || "Unknown");
    const isWarn = tVerdict === "Hot" || bVerdict === "Aging";
    if (pill) {
      pill.textContent = isWarn ? "Needs Attention" : (bVerdict + " / " + tVerdict);
      pill.className = isWarn ? "badge warn" : "badge ok";
    }
    const frag = document.createDocumentFragment();
    frag.appendChild(el("p", "cc-meta", String(data.headline || "")));
    const list = el("div", "cc-list");
    const rows = [
      ["Battery & Power", bVerdict, String((data.battery && data.battery.summary) || "")],
      ["Thermals", tVerdict, String((data.thermals && data.thermals.summary) || "")],
      ["Startup & Uptime", String((data.startup && data.startup.autostart_verdict) || "Clean"), String((data.startup && data.startup.summary) || "")],
    ];
    for (const [label, badgeTxt, summary] of rows) {
      const row = el("div", "cc-list-row");
      const head = el("div", "cc-section-head");
      head.appendChild(el("strong", "", label));
      const bad = badgeTxt === "Hot" || badgeTxt === "Aging" || badgeTxt === "Heavy";
      head.appendChild(el("span", bad ? "badge warn" : "badge ok", badgeTxt));
      row.appendChild(head);
      row.appendChild(el("p", "cc-meta", summary));
      list.appendChild(row);
    }
    frag.appendChild(list);
    const recs = Array.isArray(data.recommendations) ? data.recommendations : [];
    for (const rec of recs) {
      frag.appendChild(el("p", "cc-meta", "Tip: " + String(rec)));
    }
    host.replaceChildren(frag);
  }

  async function loadPowerStartupLive(explicitClick) {
    if (explicitClick) setPowerStartupStatus("Checking battery, thermals, and startup...", false);
    try {
      const data = await fetchJson("/api/power-startup");
      renderPowerStartup(data);
      if (explicitClick) setPowerStartupStatus("Power & startup report updated.", false);
    } catch (err) {
      setPowerStartupStatus(String(err && err.message ? err.message : err), true);
    }
  }

  const powerStartupRefreshBtn = $("cc-power-startup-refresh-btn");
  if (powerStartupRefreshBtn) {
    powerStartupRefreshBtn.addEventListener("click", () => { loadPowerStartupLive(true); });
  }

  let lastPdfMergeToken = "";
  let lastPdfSplitToken = "";

  function setPdfStatus(msg, isErr) {
    setBoxStatus("cc-pdf-status", msg, Boolean(isErr));
  }

  function renderPdfBox(summary, lines) {
    const host = $("cc-pdf-box");
    if (!host) return;
    const frag = document.createDocumentFragment();
    if (summary) frag.appendChild(el("p", "cc-meta", String(summary)));
    if (Array.isArray(lines) && lines.length > 0) {
      const list = el("div", "cc-list");
      for (const line of lines) {
        list.appendChild(el("div", "cc-list-row", String(line)));
      }
      frag.appendChild(list);
    }
    host.replaceChildren(frag);
  }

  const pdfInspectBtn = $("cc-pdf-inspect-btn");
  const pdfMergePreviewBtn = $("cc-pdf-merge-preview-btn");
  const pdfMergeRunBtn = $("cc-pdf-merge-run-btn");
  const pdfSplitPreviewBtn = $("cc-pdf-split-preview-btn");
  const pdfSplitRunBtn = $("cc-pdf-split-run-btn");
  const pdfUndoBtn = $("cc-pdf-undo-btn");

  if (pdfInspectBtn) {
    pdfInspectBtn.addEventListener("click", async () => {
      const p = String(($("cc-pdf-path-input") || {}).value || "").trim();
      if (!p) { setPdfStatus("Enter an allowlisted PDF path first.", true); return; }
      setPdfStatus("Inspecting PDF...", false);
      try {
        const res = await fetchJson("/api/pdf/inspect", { method: "POST", body: JSON.stringify({ pdf_path: p }) });
        if (!res.ok) { setPdfStatus(String(res.error || "Could not inspect PDF."), true); return; }
        setPdfStatus(String(res.summary || "Inspected."), false);
        const lines = [
          "Pages: " + String(res.page_count || 0),
          "Size: " + String(res.human_size || ""),
        ];
        if (res.title) lines.push("Title: " + String(res.title));
        if (res.author) lines.push("Author: " + String(res.author));
        renderPdfBox(res.summary, lines);
      } catch (err) {
        setPdfStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  if (pdfMergePreviewBtn) {
    pdfMergePreviewBtn.addEventListener("click", async () => {
      const raw = String(($("cc-pdf-path-input") || {}).value || "").trim();
      const outName = String(($("cc-pdf-outname-input") || {}).value || "").trim();
      const paths = raw.split(/[\n,]+/).map((s) => s.trim()).filter(Boolean);
      if (paths.length < 2) { setPdfStatus("Enter at least 2 comma-separated allowlisted PDF paths to merge.", true); return; }
      setPdfStatus("Preparing merge preview...", false);
      try {
        const res = await fetchJson("/api/pdf/merge/preview", {
          method: "POST",
          body: JSON.stringify({ source_paths: paths, output_name: outName || undefined }),
        });
        if (!res.ok) {
          lastPdfMergeToken = "";
          if (pdfMergeRunBtn) pdfMergeRunBtn.hidden = true;
          setPdfStatus(String(res.error || "Could not preview merge."), true);
          return;
        }
        lastPdfMergeToken = String(res.confirm_token || "");
        if (pdfMergeRunBtn) pdfMergeRunBtn.hidden = !lastPdfMergeToken;
        setPdfStatus(String(res.summary || "Merge preview ready."), false);
        renderPdfBox(res.summary, [
          "Output PDF: " + String(res.output_name || ""),
          "Total pages: " + String(res.total_pages || 0),
        ]);
      } catch (err) {
        setPdfStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  if (pdfMergeRunBtn) {
    pdfMergeRunBtn.addEventListener("click", async () => {
      if (!lastPdfMergeToken) return;
      setPdfStatus("Merging PDFs...", false);
      try {
        const res = await fetchJson("/api/pdf/merge/run", {
          method: "POST",
          body: JSON.stringify({ confirm_token: lastPdfMergeToken }),
        });
        lastPdfMergeToken = "";
        pdfMergeRunBtn.hidden = true;
        if (!res.ok) { setPdfStatus(String(res.error || "PDF merge failed."), true); return; }
        setPdfStatus(String(res.summary || "Merged."), false);
        renderPdfBox(res.summary, [
          "Saved PDF: " + String(res.output_path || ""),
          "Undo ID: " + String(res.undo_id || ""),
        ]);
      } catch (err) {
        setPdfStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  if (pdfSplitPreviewBtn) {
    pdfSplitPreviewBtn.addEventListener("click", async () => {
      const p = String(($("cc-pdf-path-input") || {}).value || "").trim();
      const range = String(($("cc-pdf-range-input") || {}).value || "").trim();
      const outName = String(($("cc-pdf-outname-input") || {}).value || "").trim();
      if (!p || !range) { setPdfStatus("Enter a PDF path and page range (e.g. 1-3) first.", true); return; }
      setPdfStatus("Preparing split preview...", false);
      try {
        const res = await fetchJson("/api/pdf/split/preview", {
          method: "POST",
          body: JSON.stringify({ source_path: p, page_range: range, output_name: outName || undefined }),
        });
        if (!res.ok) {
          lastPdfSplitToken = "";
          if (pdfSplitRunBtn) pdfSplitRunBtn.hidden = true;
          setPdfStatus(String(res.error || "Could not preview split."), true);
          return;
        }
        lastPdfSplitToken = String(res.confirm_token || "");
        if (pdfSplitRunBtn) pdfSplitRunBtn.hidden = !lastPdfSplitToken;
        setPdfStatus(String(res.summary || "Split preview ready."), false);
        renderPdfBox(res.summary, [
          "Output PDF: " + String(res.output_name || ""),
          "Selected pages: " + String((res.pages || []).join(", ")),
        ]);
      } catch (err) {
        setPdfStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  if (pdfSplitRunBtn) {
    pdfSplitRunBtn.addEventListener("click", async () => {
      if (!lastPdfSplitToken) return;
      setPdfStatus("Extracting pages...", false);
      try {
        const res = await fetchJson("/api/pdf/split/run", {
          method: "POST",
          body: JSON.stringify({ confirm_token: lastPdfSplitToken }),
        });
        lastPdfSplitToken = "";
        pdfSplitRunBtn.hidden = true;
        if (!res.ok) { setPdfStatus(String(res.error || "PDF split failed."), true); return; }
        setPdfStatus(String(res.summary || "Split complete."), false);
        renderPdfBox(res.summary, [
          "Saved PDF: " + String(res.output_path || ""),
          "Undo ID: " + String(res.undo_id || ""),
        ]);
      } catch (err) {
        setPdfStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  if (pdfUndoBtn) {
    pdfUndoBtn.addEventListener("click", async () => {
      setPdfStatus("Moving last created PDF to SiOS trash...", false);
      try {
        const res = await fetchJson("/api/pdf/undo", { method: "POST", body: JSON.stringify({}) });
        if (!res.ok) { setPdfStatus(String(res.error || "Nothing to undo."), true); return; }
        setPdfStatus(String(res.summary || "Moved to trash."), false);
        renderPdfBox(res.summary, []);
      } catch (err) {
        setPdfStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  // --- One-Ask App & Game Concierge (ADR 0122) ---
  const setAppConciergeStatus = (msg, isErr) => {
    setBoxStatus("cc-app-concierge-status", msg, Boolean(isErr));
  };

  const renderAppConciergePins = (pinned) => {
    const host = $("cc-app-concierge-pins-box");
    if (!host) return;
    host.replaceChildren();
    const items = Array.isArray(pinned) ? pinned : [];
    if (!items.length) {
      host.appendChild(el("p", "cc-meta", "No pinned apps yet. Enter a name and click Pin to save favorites locally."));
      return;
    }
    const ul = el("ul", "cc-list");
    items.forEach((item) => {
      const li = el("li", "cc-list-item");
      const row = el("div", "cc-list-row");
      const nameTxt = String(item.name || "");
      row.appendChild(el("strong", "", nameTxt + " (" + String(item.category || "app") + ")"));
      const unpinBtn = el("button", "cc-btn", "Unpin");
      unpinBtn.type = "button";
      unpinBtn.addEventListener("click", async () => {
        try {
          const res = await fetchJson("/api/apps/unpin", {
            method: "POST",
            body: JSON.stringify({ name: nameTxt }),
          });
          if (res.ok) {
            setAppConciergeStatus("Unpinned " + nameTxt + ".", false);
            renderAppConciergePins(res.pinned || []);
          }
        } catch (err) {
          setAppConciergeStatus(String(err && err.message ? err.message : err), true);
        }
      });
      row.appendChild(unpinBtn);
      li.appendChild(row);
      ul.appendChild(li);
    });
    host.appendChild(ul);
  };

  const renderAppConciergePlan = (res) => {
    const host = $("cc-app-concierge-plan-box");
    if (!host) return;
    host.hidden = false;
    host.replaceChildren();
    const wrap = el("div", "cc-list-item");
    const head = el("div", "cc-list-row");
    head.appendChild(el("strong", "", String(res.display_name || res.target || "Plan")));
    head.appendChild(badge(String(res.status || "plan"), res.ready ? "ok" : "warn"));
    wrap.appendChild(head);
    wrap.appendChild(el("p", "cc-meta", String(res.summary || res.prompt || "")));
    if (res.recommended_profile || res.hardware_tier) {
      wrap.appendChild(el("p", "cc-meta", "Hardware: " + String(res.hardware_tier || "") + " • Recommended mode: " + String(res.recommended_profile || "")));
    }
    const steps = Array.isArray(res.steps) ? res.steps : [];
    if (steps.length) {
      const ol = el("ol", "cc-list");
      steps.forEach((step) => ol.appendChild(el("li", "cc-meta", String(step))));
      wrap.appendChild(ol);
    }
    const alts = Array.isArray(res.alternatives) ? res.alternatives : [];
    if (alts.length) {
      wrap.appendChild(el("p", "cc-meta", "Alternatives: " + alts.map(String).join(" • ")));
    }
    host.appendChild(wrap);
  };

  const loadAppConciergeLive = async () => {
    const host = $("cc-app-concierge-box");
    const pill = $("cc-app-concierge-pill");
    if (!host) return;
    try {
      const res = await fetchJson("/api/apps/concierge");
      if (!res.ok) {
        host.replaceChildren(el("p", "cc-error", String(res.error || "Could not load App Concierge.")));
        return;
      }
      if (pill) pill.textContent = String(res.total_found || 0) + " apps";
      host.replaceChildren();
      host.appendChild(el("p", "cc-meta", String(res.summary || "")));
      const runtimes = Array.isArray(res.available_runtimes) ? res.available_runtimes : [];
      host.appendChild(el("p", "cc-meta", "Ready runtimes: " + (runtimes.length ? runtimes.join(", ") : "none detected")));
      renderAppConciergePins(res.pinned || []);
    } catch (err) {
      renderError(host, "App Concierge", err);
    }
  };

  const appConciergeForm = $("cc-app-concierge-form");
  if (appConciergeForm) {
    appConciergeForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const input = $("cc-app-concierge-query");
      const query = input ? String(input.value || "").trim() : "";
      if (!query) {
        setAppConciergeStatus("Type an app, game, or installer name first.", true);
        return;
      }
      setAppConciergeStatus("Planning '" + query + "'...", false);
      try {
        const res = await fetchJson("/api/apps/plan", {
          method: "POST",
          body: JSON.stringify({ query }),
        });
        if (!res.ok) {
          setAppConciergeStatus(String(res.prompt || res.error || "Could not plan request."), true);
          return;
        }
        setAppConciergeStatus(String(res.status || "planned"), false);
        renderAppConciergePlan(res);
      } catch (err) {
        setAppConciergeStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const appConciergePinBtn = $("cc-app-concierge-pin-btn");
  if (appConciergePinBtn) {
    appConciergePinBtn.addEventListener("click", async () => {
      const input = $("cc-app-concierge-query");
      const name = input ? String(input.value || "").trim() : "";
      if (!name) {
        setAppConciergeStatus("Type an app or game name to pin.", true);
        return;
      }
      try {
        const res = await fetchJson("/api/apps/pin", {
          method: "POST",
          body: JSON.stringify({ name, category: "app" }),
        });
        if (!res.ok) {
          setAppConciergeStatus(String(res.message || res.error || "Pin failed."), true);
          return;
        }
        setAppConciergeStatus("Pinned " + name + ".", false);
        renderAppConciergePins(res.pinned || []);
      } catch (err) {
        setAppConciergeStatus(String(err && err.message ? err.message : err), true);
      }
    });
  }

  const appConciergeRefreshBtn = $("cc-app-concierge-refresh-btn");
  if (appConciergeRefreshBtn) {
    appConciergeRefreshBtn.addEventListener("click", () => loadAppConciergeLive());
  }

  let pendingContinuityToken = "";
  let pendingContinuityMomentId = "";

  const renderContinuityMoments = (data) => {
    const briefEl = $("cc-continuity-brief");
    const pillEl = $("cc-continuity-pill");
    const listEl = $("cc-continuity-list");
    const undoBtn = $("cc-continuity-undo-btn");
    if (briefEl) {
      briefEl.textContent = (data && data.plain_summary) || "No work moments saved yet.";
    }
    const moments = Array.isArray(data && data.moments) ? data.moments : [];
    const total = Number((data && data.total_count) || moments.length || 0);
    if (pillEl) {
      pillEl.textContent = total + (total === 1 ? " moment" : " moments");
      pillEl.className = "badge " + (total > 0 ? "ok" : "off");
    }
    if (undoBtn) {
      undoBtn.disabled = Number((data && data.undo_count) || 0) <= 0;
    }
    if (!listEl) return;
    if (!moments.length) {
      listEl.replaceChildren(el("p", "cc-empty", "No saved moments yet. Capture your current work moment above."));
      return;
    }
    const frag = document.createDocumentFragment();
    moments.slice(0, 8).forEach((m) => {
      const row = el("div", "cc-row");
      const meta = el("div", "cc-row-main");
      const title = el("strong", "", String(m.label || "Work moment"));
      const desc = el("p", "cc-meta", String(m.summary || ""));
      meta.appendChild(title);
      meta.appendChild(desc);
      if (m.note) {
        meta.appendChild(el("p", "cc-meta", "Note: " + String(m.note)));
      }
      const btn = el("button", "mini-btn", "Preview Restore");
      btn.type = "button";
      btn.addEventListener("click", () => runContinuityPreview(String(m.id || "")));
      row.appendChild(meta);
      row.appendChild(btn);
      frag.appendChild(row);
    });
    listEl.replaceChildren(frag);
  };

  const loadContinuityLive = async () => {
    const card = $("cc-continuity-card");
    if (!card) return;
    try {
      const data = await fetchJson("/api/continuity");
      renderContinuityMoments(data);
    } catch (err) {
      showStatus("cc-continuity-status", "Could not load session continuity: " + String((err && err.message) || err), true);
    }
  };

  const runContinuityPreview = async (momentId) => {
    const box = $("cc-continuity-preview-box");
    const confirmBtn = $("cc-continuity-confirm-btn");
    try {
      const data = await fetchJson("/api/continuity/preview-restore", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(momentId ? { moment_id: momentId } : {}),
      });
      if (!data || !data.ok) {
        showStatus("cc-continuity-status", String((data && data.message) || "Nothing to restore."), true);
        return;
      }
      pendingContinuityToken = String(data.confirm_token || "");
      pendingContinuityMomentId = String((data.moment && data.moment.id) || momentId || "");
      if (box) {
        const wrap = el("div", "cc-row");
        wrap.appendChild(el("p", "cc-meta", String(data.plain_summary || "Preview ready.")));
        box.replaceChildren(wrap);
      }
      if (confirmBtn) confirmBtn.hidden = false;
      showStatus("cc-continuity-status", "Preview ready — click Confirm Restore to apply.", false);
    } catch (err) {
      showStatus("cc-continuity-status", "Preview failed: " + String((err && err.message) || err), true);
    }
  };

  const continuityCaptureForm = $("cc-continuity-capture-form");
  if (continuityCaptureForm) {
    continuityCaptureForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const labelEl = $("cc-continuity-label");
      const noteEl = $("cc-continuity-note");
      try {
        const data = await fetchJson("/api/continuity/capture", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            label: labelEl ? labelEl.value.trim() : "",
            note: noteEl ? noteEl.value.trim() : "",
          }),
        });
        if (labelEl) labelEl.value = "";
        if (noteEl) noteEl.value = "";
        showStatus("cc-continuity-status", String((data && data.plain_summary) || "Moment saved."), false);
        await loadContinuityLive();
      } catch (err) {
        showStatus("cc-continuity-status", "Capture failed: " + String((err && err.message) || err), true);
      }
    });
  }

  const continuityPreviewBtn = $("cc-continuity-preview-btn");
  if (continuityPreviewBtn) {
    continuityPreviewBtn.addEventListener("click", () => runContinuityPreview(""));
  }

  const continuityConfirmBtn = $("cc-continuity-confirm-btn");
  if (continuityConfirmBtn) {
    continuityConfirmBtn.addEventListener("click", async () => {
      if (!pendingContinuityToken) return;
      try {
        const data = await fetchJson("/api/continuity/apply-restore", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            moment_id: pendingContinuityMomentId,
            confirm_token: pendingContinuityToken,
          }),
        });
        pendingContinuityToken = "";
        pendingContinuityMomentId = "";
        continuityConfirmBtn.hidden = true;
        const box = $("cc-continuity-preview-box");
        if (box) box.replaceChildren();
        showStatus("cc-continuity-status", String((data && data.plain_summary) || "Moment restored."), false);
        await loadContinuityLive();
        await loadRewindHubLive();
      } catch (err) {
        showStatus("cc-continuity-status", "Restore failed: " + String((err && err.message) || err), true);
      }
    });
  }

  const continuityUndoBtn = $("cc-continuity-undo-btn");
  if (continuityUndoBtn) {
    continuityUndoBtn.addEventListener("click", async () => {
      try {
        const data = await fetchJson("/api/continuity/undo", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        showStatus("cc-continuity-status", String((data && data.plain_summary) || "Restore undone."), false);
        await loadContinuityLive();
        await loadRewindHubLive();
      } catch (err) {
        showStatus("cc-continuity-status", "Undo failed: " + String((err && err.message) || err), true);
      }
    });
  }

  const continuityRefreshBtn = $("cc-continuity-refresh-btn");
  if (continuityRefreshBtn) {
    continuityRefreshBtn.addEventListener("click", () => loadContinuityLive());
  }


  const renderTodayHub = (data) => {
    const greetEl = $("cc-today-hub-greeting");
    const briefEl = $("cc-today-hub-brief");
    const badgeEl = $("cc-today-hub-badge");
    const cardsEl = $("cc-today-hub-cards");
    if (greetEl) greetEl.textContent = String((data && data.greeting) || "What do you want to do today?");
    if (briefEl) briefEl.textContent = String((data && data.plain_brief) || "Ready locally.");
    const cards = Array.isArray(data && data.cards) ? data.cards : [];
    if (badgeEl) badgeEl.textContent = String(cards.length) + " card" + (cards.length === 1 ? "" : "s");
    if (!cardsEl) return;
    if (!cards.length) {
      cardsEl.replaceChildren(el("p", "cc-empty", "All suggestions dismissed. Click Reset Dismissed to restore them."));
      return;
    }
    const frag = document.createDocumentFragment();
    for (const card of cards) {
      const row = el("div", "cc-row");
      const info = el("div", "cc-row-main");
      info.appendChild(el("strong", "", String(card.title || "")));
      info.appendChild(el("div", "cc-meta", String(card.subtitle || "")));
      row.appendChild(info);
      const actions = el("div", "cc-actions-row");
      if (card.source === "custom") {
        const rmBtn = el("button", "mini-btn", "Unpin");
        rmBtn.type = "button";
        rmBtn.addEventListener("click", async () => {
          try {
            await fetchJson("/api/home/quick-action", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ action: "remove", id: String(card.id || "") }),
            });
            showStatus("cc-today-hub-status", "Removed pinned action.", false);
            await loadTodayHubLive();
          } catch (err) {
            showStatus("cc-today-hub-status", "Unpin failed: " + String((err && err.message) || err), true);
          }
        });
        actions.appendChild(rmBtn);
      } else {
        const disBtn = el("button", "mini-btn", "Dismiss");
        disBtn.type = "button";
        disBtn.addEventListener("click", async () => {
          try {
            await fetchJson("/api/home/dismiss", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ action: "dismiss", card_id: String(card.id || "") }),
            });
            showStatus("cc-today-hub-status", "Suggestion dismissed.", false);
            await loadTodayHubLive();
          } catch (err) {
            showStatus("cc-today-hub-status", "Dismiss failed: " + String((err && err.message) || err), true);
          }
        });
        actions.appendChild(disBtn);
      }
      row.appendChild(actions);
      frag.appendChild(row);
    }
    cardsEl.replaceChildren(frag);
  };

  const loadTodayHubLive = async () => {
    const card = $("cc-today-hub-card");
    if (!card) return;
    try {
      const data = await fetchJson("/api/home/today");
      renderTodayHub(data);
    } catch (err) {
      showStatus("cc-today-hub-status", "Could not load Today Hub: " + String((err && err.message) || err), true);
    }
  };

  const todayAssistForm = $("cc-today-assist-form");
  if (todayAssistForm) {
    todayAssistForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const inputEl = $("cc-today-assist-input");
      const outEl = $("cc-today-assist-result");
      const hint = inputEl ? inputEl.value.trim() : "";
      try {
        const data = await fetchJson("/api/home/assist", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ hint, mode: "hybrid" }),
        });
        if (outEl) {
          const box = el("div", "cc-row");
          const main = el("div", "cc-row-main");
          main.appendChild(el("strong", "", String((data && data.question) || "Is this what you wanted to do?")));
          const steps = Array.isArray(data && data.steps) ? data.steps : [];
          for (const st of steps) {
            main.appendChild(el("div", "cc-meta", "• " + String(st)));
          }
          box.appendChild(main);
          outEl.replaceChildren(box);
        }
        showStatus("cc-today-hub-status", "Preview suggestion ready (no changes made).", false);
      } catch (err) {
        showStatus("cc-today-hub-status", "Hybrid Assist failed: " + String((err && err.message) || err), true);
      }
    });
  }

  const todayQaForm = $("cc-today-qa-form");
  if (todayQaForm) {
    todayQaForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const titleEl = $("cc-today-qa-title");
      const promptEl = $("cc-today-qa-prompt");
      try {
        const data = await fetchJson("/api/home/quick-action", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            action: "add",
            title: titleEl ? titleEl.value.trim() : "",
            prompt: promptEl ? promptEl.value.trim() : "",
          }),
        });
        if (titleEl) titleEl.value = "";
        if (promptEl) promptEl.value = "";
        showStatus("cc-today-hub-status", String((data && data.message) || "Pinned quick action."), false);
        await loadTodayHubLive();
      } catch (err) {
        showStatus("cc-today-hub-status", "Pin failed: " + String((err && err.message) || err), true);
      }
    });
  }

  const todayRefreshBtn = $("cc-today-hub-refresh-btn");
  if (todayRefreshBtn) {
    todayRefreshBtn.addEventListener("click", () => loadTodayHubLive());
  }

  const todayResetBtn = $("cc-today-hub-reset-btn");
  if (todayResetBtn) {
    todayResetBtn.addEventListener("click", async () => {
      try {
        await fetchJson("/api/home/dismiss", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action: "reset" }),
        });
        showStatus("cc-today-hub-status", "Restored all dismissed suggestions.", false);
        await loadTodayHubLive();
      } catch (err) {
        showStatus("cc-today-hub-status", "Reset failed: " + String((err && err.message) || err), true);
      }
    });
  }

  // --- Unified Ctrl+K "Ask Anything" Command Palette (ADR 0126) ---
  let paletteOpen = false;
  let paletteItems = [];
  let paletteSelectedIdx = 0;
  let paletteDebounce = null;
  let paletteReqSeq = 0;

  const paletteOverlay = $("cc-palette-overlay");
  const paletteInput = $("cc-palette-input");
  const paletteResults = $("cc-palette-results");
  const paletteStatus = $("cc-palette-status");
  const paletteCloseBtn = $("cc-palette-close");
  const paletteOpenBtn = $("btn-command-palette");

  const updatePaletteSelection = () => {
    if (!paletteResults) return;
    const btns = paletteResults.querySelectorAll(".cc-palette-item");
    btns.forEach((btn, idx) => {
      const sel = idx === paletteSelectedIdx;
      btn.classList.toggle("selected", sel);
      btn.setAttribute("aria-selected", sel ? "true" : "false");
    });
  };

  const executePaletteItem = async (item) => {
    if (!item) return;
    try {
      await fetchJson("/api/palette/pick", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          item_id: String(item.id || ""),
          title: String(item.title || ""),
          prompt: String(item.prompt || ""),
        }),
      });
    } catch (_err) {
      // Non-blocking recency update
    }
    closePalette();
    if (String(item.id || "") === "quick:undo_last_change") {
      openUndoLastPreview();
      return;
    }
    if (item.kind === "mode" && item.mode) {
      const modeBtn = document.querySelector('.mode-pill-btn[data-interface-mode="' + String(item.mode) + '"]');
      if (modeBtn) modeBtn.click();
      return;
    }
    if (item.prompt) {
      const chatIn = $("chat-input");
      const chatForm = $("chat-form");
      if (chatIn && chatForm) {
        if (isOpen) setOpen(false);
        chatIn.value = String(item.prompt);
        chatForm.dispatchEvent(new Event("submit", { cancelable: true, bubbles: true }));
        return;
      }
    }
    if (item.tab) {
      openTab(String(item.tab));
    }
  };

  const renderPaletteResults = (items, query) => {
    if (!paletteResults) return;
    while (paletteResults.firstChild) paletteResults.removeChild(paletteResults.firstChild);
    paletteItems = Array.isArray(items) ? items : [];
    paletteSelectedIdx = 0;

    if (paletteStatus) {
      paletteStatus.textContent = paletteItems.length
        ? (query ? "Showing " + paletteItems.length + " matching actions for \"" + query + "\"" : "Personalized & top SiOS actions (" + paletteItems.length + ")")
        : "No matching actions found. Try another keyword like pdf, zip, undo, battery, or game.";
    }

    paletteItems.forEach((item, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "cc-palette-item" + (idx === 0 ? " selected" : "");
      btn.setAttribute("role", "option");
      btn.setAttribute("aria-selected", idx === 0 ? "true" : "false");
      btn.setAttribute("data-palette-id", String(item.id || ""));

      const main = document.createElement("span");
      main.className = "cc-palette-item-main";
      const titleEl = document.createElement("span");
      titleEl.className = "cc-palette-item-title";
      titleEl.textContent = String(item.title || "");
      const subEl = document.createElement("span");
      subEl.className = "cc-palette-item-sub";
      subEl.textContent = String(item.subtitle || "");
      main.appendChild(titleEl);
      main.appendChild(subEl);

      const kindEl = document.createElement("span");
      kindEl.className = "cc-palette-kind";
      kindEl.textContent = String(item.kind || "action");

      btn.appendChild(main);
      btn.appendChild(kindEl);
      btn.addEventListener("click", () => executePaletteItem(item));
      paletteResults.appendChild(btn);
    });
  };

  const runPaletteSearch = async (query) => {
    const seq = ++paletteReqSeq;
    const q = String(query || "").trim();
    if (paletteStatus) paletteStatus.textContent = "Searching...";
    try {
      const url = "/api/palette/search?q=" + encodeURIComponent(q) + "&limit=12";
      const data = await fetchJson(url);
      if (seq !== paletteReqSeq) return;
      renderPaletteResults(data.items || [], q);
    } catch (err) {
      if (seq !== paletteReqSeq) return;
      if (paletteStatus) {
        paletteStatus.textContent = "Search failed: " + String((err && err.message) || err);
      }
    }
  };

  function openPalette() {
    if (!paletteOverlay) return;
    paletteOpen = true;
    paletteOverlay.hidden = false;
    if (paletteOpenBtn) paletteOpenBtn.setAttribute("aria-expanded", "true");
    if (paletteInput) {
      paletteInput.value = "";
      paletteInput.focus();
    }
    runPaletteSearch("");
  }

  function closePalette() {
    if (!paletteOverlay) return;
    paletteOpen = false;
    paletteOverlay.hidden = true;
    if (paletteOpenBtn) paletteOpenBtn.setAttribute("aria-expanded", "false");
    restoreOverlayFocus(paletteOpenBtn || $("chat-input"));
  }

  if (paletteOpenBtn) {
    paletteOpenBtn.addEventListener("click", () => {
      if (paletteOpen) closePalette();
      else openPalette();
    });
  }
  if (paletteCloseBtn) {
    paletteCloseBtn.addEventListener("click", () => closePalette());
  }
  if (paletteOverlay) {
    paletteOverlay.addEventListener("click", (e) => {
      if (e.target === paletteOverlay) closePalette();
    });
  }
  if (paletteInput) {
    paletteInput.addEventListener("input", () => {
      if (paletteDebounce) clearTimeout(paletteDebounce);
      const q = paletteInput.value;
      paletteDebounce = setTimeout(() => runPaletteSearch(q), 60);
    });
    paletteInput.addEventListener("keydown", (e) => {
      if (e.key === "ArrowDown" && paletteItems.length) {
        e.preventDefault();
        paletteSelectedIdx = (paletteSelectedIdx + 1) % paletteItems.length;
        updatePaletteSelection();
      } else if (e.key === "ArrowUp" && paletteItems.length) {
        e.preventDefault();
        paletteSelectedIdx = (paletteSelectedIdx - 1 + paletteItems.length) % paletteItems.length;
        updatePaletteSelection();
      } else if (e.key === "Enter" && paletteItems.length) {
        e.preventDefault();
        executePaletteItem(paletteItems[paletteSelectedIdx]);
      }
    });
  }


  const renderPersonalRecipeOutput = (data) => {
    const outEl = $("cc-personal-recipes-output");
    if (!outEl) return;
    if (!data) {
      outEl.replaceChildren();
      return;
    }
    const box = el("div", "cc-row");
    const main = el("div", "cc-row-main");
    const rec = (data && data.recipe) || {};
    const heading = data.requires_confirmation
      ? "Preview (confirmation required): " + String(rec.name || "Recipe")
      : "Result: " + String(rec.name || "Recipe");
    main.appendChild(el("strong", "", heading));
    const lines = String(data.plain_summary || data.message || "").split("\n").filter(Boolean);
    for (const line of lines.slice(0, 8)) {
      main.appendChild(el("div", "cc-meta", line));
    }
    box.appendChild(main);
    if (data.requires_confirmation && data.confirm_token && rec.id) {
      const actions = el("div", "cc-actions-row");
      const confBtn = el("button", "mini-btn", "Confirm & Run");
      confBtn.type = "button";
      confBtn.addEventListener("click", async () => {
        try {
          const confirmed = await fetchJson("/api/recipes/run", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ id: String(rec.id), confirm_token: String(data.confirm_token) }),
          });
          renderPersonalRecipeOutput(confirmed);
          showStatus("cc-personal-recipes-status", "Confirmed and ran '" + String(rec.name || rec.id) + "'.", false);
          await loadPersonalRecipesLive();
        } catch (err) {
          showStatus("cc-personal-recipes-status", "Confirm failed: " + String((err && err.message) || err), true);
        }
      });
      actions.appendChild(confBtn);
      box.appendChild(actions);
    }
    outEl.replaceChildren(box);
  };

  const renderPersonalRecipes = (data) => {
    const badgeEl = $("cc-personal-recipes-badge");
    const listEl = $("cc-personal-recipes-list");
    const recipes = Array.isArray(data && data.recipes) ? data.recipes : [];
    if (badgeEl) {
      badgeEl.textContent = String(recipes.length) + " recipe" + (recipes.length === 1 ? "" : "s");
    }
    if (!listEl) return;
    if (!recipes.length) {
      listEl.replaceChildren(el("p", "cc-empty", "No personal recipes saved yet."));
      return;
    }
    const frag = document.createDocumentFragment();
    for (const rec of recipes) {
      const row = el("div", "cc-row");
      const main = el("div", "cc-row-main");
      const titleLine = String(rec.name || "") + (rec.builtin ? " (built-in)" : " (custom)");
      main.appendChild(el("strong", "", titleLine));
      const desc = String(rec.description || rec.prompt || "");
      const runs = Number(rec.run_count || 0);
      main.appendChild(el("div", "cc-meta", desc + (runs > 0 ? " · ran " + runs + "x" : "")));
      row.appendChild(main);
      const actions = el("div", "cc-actions-row");
      const runBtn = el("button", "mini-btn", "Run");
      runBtn.type = "button";
      runBtn.addEventListener("click", async () => {
        try {
          const res = await fetchJson("/api/recipes/run", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ id: String(rec.id || "") }),
          });
          renderPersonalRecipeOutput(res);
          const msg = res && res.requires_confirmation
            ? "Preview ready — click Confirm & Run to proceed."
            : "Ran '" + String(rec.name || "") + "'.";
          showStatus("cc-personal-recipes-status", msg, false);
          if (res && res.executed) await loadPersonalRecipesLive();
        } catch (err) {
          showStatus("cc-personal-recipes-status", "Run failed: " + String((err && err.message) || err), true);
        }
      });
      actions.appendChild(runBtn);
      if (!rec.builtin) {
        const delBtn = el("button", "mini-btn", "Delete");
        delBtn.type = "button";
        delBtn.addEventListener("click", async () => {
          try {
            await fetchJson("/api/recipes/delete", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ id: String(rec.id || "") }),
            });
            showStatus("cc-personal-recipes-status", "Deleted '" + String(rec.name || "") + "'.", false);
            await loadPersonalRecipesLive();
          } catch (err) {
            showStatus("cc-personal-recipes-status", "Delete failed: " + String((err && err.message) || err), true);
          }
        });
        actions.appendChild(delBtn);
      }
      row.appendChild(actions);
      frag.appendChild(row);
    }
    listEl.replaceChildren(frag);
  };

  const loadPersonalRecipesLive = async () => {
    const card = $("cc-personal-recipes-card");
    if (!card) return;
    try {
      const data = await fetchJson("/api/recipes");
      renderPersonalRecipes(data);
    } catch (err) {
      showStatus("cc-personal-recipes-status", "Could not load recipes: " + String((err && err.message) || err), true);
    }
  };

  const personalRecipesForm = $("cc-personal-recipes-form");
  if (personalRecipesForm) {
    personalRecipesForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const nameEl = $("cc-personal-recipe-name");
      const promptEl = $("cc-personal-recipe-prompt");
      const name = nameEl ? nameEl.value.trim() : "";
      const prompt = promptEl ? promptEl.value.trim() : "";
      if (!name || !prompt) {
        showStatus("cc-personal-recipes-status", "Enter both a recipe name and plain-English steps.", true);
        return;
      }
      try {
        const res = await fetchJson("/api/recipes/save", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name, prompt }),
        });
        if (nameEl) nameEl.value = "";
        if (promptEl) promptEl.value = "";
        showStatus("cc-personal-recipes-status", String((res && res.message) || "Recipe saved."), false);
        await loadPersonalRecipesLive();
      } catch (err) {
        showStatus("cc-personal-recipes-status", "Save failed: " + String((err && err.message) || err), true);
      }
    });
  }

  const personalRecipesRefreshBtn = $("cc-personal-recipes-refresh-btn");
  if (personalRecipesRefreshBtn) {
    personalRecipesRefreshBtn.addEventListener("click", () => loadPersonalRecipesLive());
  }

  // ---------- Trust & Privacy Proof Center + Reversible Offline Lockdown (ADR 0128) ----------
  let trustLockdownActive = false;
  let trustPendingToken = "";
  let trustPendingEnable = true;

  const renderTrustCenter = (data) => {
    const badge = $("cc-trust-center-badge");
    const summaryEl = $("cc-trust-center-summary");
    const shaEl = $("cc-trust-center-sha");
    const listEl = $("cc-trust-center-checks");
    const previewBtn = $("cc-trust-lockdown-preview-btn");
    const confirmBtn = $("cc-trust-lockdown-confirm-btn");
    trustLockdownActive = Boolean(data && data.lockdown_active);
    if (badge) {
      const ok = data && data.overall_status === "verified";
      badge.textContent = (trustLockdownActive ? "LOCKDOWN ON" : "LOCAL") + " · " + (ok ? "VERIFIED" : "ATTENTION");
      badge.className = "badge " + (ok ? "cc-badge-ok" : "off");
    }
    if (summaryEl && data && data.plain_summary) {
      summaryEl.textContent = String(data.plain_summary);
    }
    if (shaEl && data && data.proof_sha256) {
      shaEl.textContent = "Proof SHA-256: " + String(data.proof_sha256);
    }
    if (previewBtn) {
      previewBtn.textContent = trustLockdownActive ? "Preview Disable Lockdown" : "Preview Offline Lockdown";
    }
    if (confirmBtn && !trustPendingToken) {
      confirmBtn.hidden = true;
    }
    if (!listEl) return;
    const checks = Array.isArray(data && data.checks) ? data.checks : [];
    const frag = document.createDocumentFragment();
    for (const chk of checks) {
      const row = document.createElement("div");
      row.className = "cc-row";
      const main = document.createElement("div");
      main.className = "cc-row-main";
      const title = document.createElement("strong");
      title.textContent = String(chk.title || chk.id || "Check");
      main.appendChild(title);
      const sub = document.createElement("div");
      sub.className = "cc-meta";
      sub.textContent = String(chk.summary || "");
      main.appendChild(sub);
      row.appendChild(main);
      const pill = document.createElement("span");
      const passed = chk.status === "pass";
      pill.className = "badge " + (passed ? "cc-badge-ok" : "off");
      pill.textContent = passed ? "PASS" : "ATTENTION";
      row.appendChild(pill);
      frag.appendChild(row);
    }
    listEl.replaceChildren(frag);
  };

  const loadTrustCenterLive = async () => {
    const card = $("cc-trust-center-card");
    if (!card) return;
    try {
      const data = await fetchJson("/api/trust/proof");
      renderTrustCenter(data);
    } catch (err) {
      showStatus("cc-trust-center-status", "Could not load trust proof: " + String((err && err.message) || err), true);
    }
  };

  const trustRefreshBtn = $("cc-trust-center-refresh-btn");
  if (trustRefreshBtn) {
    trustRefreshBtn.addEventListener("click", () => loadTrustCenterLive());
  }

  const trustPreviewBtn = $("cc-trust-lockdown-preview-btn");
  if (trustPreviewBtn) {
    trustPreviewBtn.addEventListener("click", async () => {
      try {
        const wantEnable = !trustLockdownActive;
        const res = await fetchJson("/api/trust/lockdown/preview", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enable: wantEnable }),
        });
        trustPendingToken = String((res && res.confirm_token) || "");
        trustPendingEnable = wantEnable;
        const confirmBtn = $("cc-trust-lockdown-confirm-btn");
        if (confirmBtn) {
          confirmBtn.textContent = wantEnable ? "Confirm Enable Lockdown" : "Confirm Disable Lockdown";
          confirmBtn.hidden = !trustPendingToken;
        }
        showStatus("cc-trust-center-status", String((res && res.summary) || "Preview ready."), false);
      } catch (err) {
        showStatus("cc-trust-center-status", "Lockdown preview failed: " + String((err && err.message) || err), true);
      }
    });
  }

  const trustConfirmBtn = $("cc-trust-lockdown-confirm-btn");
  if (trustConfirmBtn) {
    trustConfirmBtn.addEventListener("click", async () => {
      if (!trustPendingToken) return;
      try {
        const res = await fetchJson("/api/trust/lockdown/apply", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enable: trustPendingEnable, confirm_token: trustPendingToken }),
        });
        trustPendingToken = "";
        trustConfirmBtn.hidden = true;
        showStatus("cc-trust-center-status", String((res && res.message) || "Lockdown updated."), false);
        await loadTrustCenterLive();
      } catch (err) {
        showStatus("cc-trust-center-status", "Lockdown apply failed: " + String((err && err.message) || err), true);
      }
    });
  }

  const trustUndoBtn = $("cc-trust-lockdown-undo-btn");
  if (trustUndoBtn) {
    trustUndoBtn.addEventListener("click", async () => {
      try {
        const res = await fetchJson("/api/trust/lockdown/undo", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        trustPendingToken = "";
        const confirmBtn = $("cc-trust-lockdown-confirm-btn");
        if (confirmBtn) confirmBtn.hidden = true;
        showStatus("cc-trust-center-status", String((res && res.message) || "Reverted lockdown."), false);
        await loadTrustCenterLive();
      } catch (err) {
        showStatus("cc-trust-center-status", "Undo failed: " + String((err && err.message) || err), true);
      }
    });
  }

  let localAiPendingToken = "";
  let localAiPendingProfile = "";

  const makeLocalAiRow = (titleText, detailText, badgeText, badgeOk) => {
    const row = document.createElement("div");
    row.className = "cc-row";
    const main = document.createElement("div");
    const strong = document.createElement("strong");
    strong.textContent = titleText;
    main.appendChild(strong);
    const sub = document.createElement("div");
    sub.className = "cc-meta";
    sub.textContent = detailText;
    main.appendChild(sub);
    row.appendChild(main);
    const pill = document.createElement("span");
    pill.className = "badge " + (badgeOk ? "cc-badge-ok" : "off");
    pill.textContent = badgeText;
    row.appendChild(pill);
    return row;
  };

  const renderLocalAiAdvisor = (data) => {
    if (!data || !data.ok) return;
    const badge = $("cc-local-ai-tier-badge");
    const summaryEl = $("cc-local-ai-summary");
    const contEl = $("cc-local-ai-continuity");
    const sel = $("cc-local-ai-profile-select");
    const listEl = $("cc-local-ai-details");
    const undoBtn = $("cc-local-ai-undo-btn");

    const tier = String(data.hardware_tier || "Everyday PC");
    const activeProfile = String(data.active_profile || "auto");
    const effectiveProfile = String(data.effective_profile || activeProfile);
    const recProfile = String(data.recommended_profile || "balanced");
    if (badge) {
      badge.textContent = tier.toUpperCase() + " · " + effectiveProfile.toUpperCase();
      badge.className = "badge cc-badge-ok";
    }
    if (summaryEl) {
      summaryEl.textContent = String(data.plain_summary || data.fit_message || "");
    }
    const kc = data.knowledge_continuity || {};
    if (contEl) {
      contEl.textContent = String(kc.guarantee || "");
    }
    if (sel && sel.value !== activeProfile) {
      sel.value = activeProfile;
    }
    if (undoBtn) {
      undoBtn.disabled = Number(data.undo_available || 0) <= 0;
    }
    if (!listEl) return;

    const hw = data.hardware || {};
    const models = data.models || {};
    const voice = data.voice || {};
    const frag = document.createDocumentFragment();
    frag.appendChild(
      makeLocalAiRow(
        "Hardware Fit (" + tier + ")",
        String(hw.cpu_cores || 1) + " cores, " + String(hw.ram_gb || 0) + " GB RAM, " + String(hw.free_disk_gb || 0) + " GB free (" + String(hw.gpu_label || "CPU") + "). Recommended: " + recProfile + ".",
        tier,
        true
      )
    );
    frag.appendChild(
      makeLocalAiRow(
        "Recommended Local Model & Voice",
        "LLM: " + String(data.recommended_model_tier || "") + " | Voice: " + String(data.recommended_voice_tier || ""),
        effectiveProfile,
        effectiveProfile !== "paused"
      )
    );
    frag.appendChild(
      makeLocalAiRow(
        "Local Model & Voice Inventory",
        String(models.count || 0) + " local model file(s) (" + String(models.total_size_gb || 0) + " GB). " + String(voice.summary || ""),
        Number(models.count || 0) > 0 ? String(models.count) + " FOUND" : "READY",
        true
      )
    );
    frag.appendChild(
      makeLocalAiRow(
        "Knowledge Continuity Across Upgrades",
        String(kc.total_items || 0) + " local item(s) across " + String(kc.stores_present || 0) + "/" + String(kc.stores_total || 6) + " portable SIOS_HOME stores stay 100% intact when upgrading models.",
        "100% INTACT",
        true
      )
    );
    listEl.replaceChildren(frag);
  };

  const loadLocalAiAdvisorLive = async () => {
    const card = $("cc-local-ai-card");
    if (!card) return;
    try {
      const data = await fetchJson("/api/ai/readiness");
      renderLocalAiAdvisor(data);
    } catch (err) {
      showStatus("cc-local-ai-status", "Could not load local AI readiness: " + String((err && err.message) || err), true);
    }
  };

  const localAiRefreshBtn = $("cc-local-ai-refresh-btn");
  if (localAiRefreshBtn) {
    localAiRefreshBtn.addEventListener("click", () => loadLocalAiAdvisorLive());
  }

  const localAiPreviewBtn = $("cc-local-ai-preview-btn");
  if (localAiPreviewBtn) {
    localAiPreviewBtn.addEventListener("click", async () => {
      const sel = $("cc-local-ai-profile-select");
      const profile = sel ? String(sel.value || "auto") : "auto";
      try {
        const res = await fetchJson("/api/ai/profile/preview", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ profile }),
        });
        localAiPendingToken = String((res && res.confirm_token) || "");
        localAiPendingProfile = String((res && res.profile) || profile);
        const confirmBtn = $("cc-local-ai-confirm-btn");
        if (confirmBtn) confirmBtn.hidden = !localAiPendingToken;
        showStatus("cc-local-ai-status", String((res && res.summary) || "Preview ready."), false);
      } catch (err) {
        showStatus("cc-local-ai-status", "Preview failed: " + String((err && err.message) || err), true);
      }
    });
  }

  const localAiConfirmBtn = $("cc-local-ai-confirm-btn");
  if (localAiConfirmBtn) {
    localAiConfirmBtn.addEventListener("click", async () => {
      if (!localAiPendingToken) return;
      try {
        const res = await fetchJson("/api/ai/profile/apply", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ profile: localAiPendingProfile, confirm_token: localAiPendingToken }),
        });
        localAiPendingToken = "";
        localAiConfirmBtn.hidden = true;
        showStatus("cc-local-ai-status", String((res && res.summary) || "Profile updated."), false);
        await loadLocalAiAdvisorLive();
      } catch (err) {
        showStatus("cc-local-ai-status", "Apply failed: " + String((err && err.message) || err), true);
      }
    });
  }

  const localAiUndoBtn = $("cc-local-ai-undo-btn");
  if (localAiUndoBtn) {
    localAiUndoBtn.addEventListener("click", async () => {
      try {
        const res = await fetchJson("/api/ai/profile/undo", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        localAiPendingToken = "";
        const confirmBtn = $("cc-local-ai-confirm-btn");
        if (confirmBtn) confirmBtn.hidden = true;
        showStatus("cc-local-ai-status", String((res && res.summary) || "Profile restored."), false);
        await loadLocalAiAdvisorLive();
      } catch (err) {
        showStatus("cc-local-ai-status", "Undo failed: " + String((err && err.message) || err), true);
      }
    });
  }

  let personalBackupPendingToken = "";
  let personalBackupPendingBundleId = "";

  const makePersonalBackupRow = (item) => {
    const row = document.createElement("div");
    row.className = "cc-row";
    const main = document.createElement("div");
    const strong = document.createElement("strong");
    strong.textContent = String(item.label || item.bundle_id || "Personal Backup");
    main.appendChild(strong);
    const sub = document.createElement("div");
    sub.className = "cc-meta";
    const shaShort = item.bundle_sha256 ? String(item.bundle_sha256).slice(0, 12) + "..." : "unverified";
    sub.textContent =
      String(item.bundle_id || "") +
      " · " +
      String(item.stores_count || 0) +
      " store(s) · SHA-256 " +
      shaShort;
    main.appendChild(sub);
    row.appendChild(main);

    const actions = document.createElement("div");
    actions.className = "cc-actions-row";
    const pill = document.createElement("span");
    pill.className = "badge " + (item.verified ? "cc-badge-ok" : "off");
    pill.textContent = item.verified ? "SHA-256 OK" : "Tampered";
    actions.appendChild(pill);

    const verifyBtn = document.createElement("button");
    verifyBtn.type = "button";
    verifyBtn.className = "mini-btn";
    verifyBtn.textContent = "Verify";
    verifyBtn.addEventListener("click", async () => {
      try {
        const res = await fetchJson("/api/backups/verify", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ bundle_id: item.bundle_id }),
        });
        showStatus("cc-personal-backup-status", String((res && res.plain_summary) || "Verified."), !(res && res.verified));
      } catch (err) {
        showStatus("cc-personal-backup-status", "Verify failed: " + String((err && err.message) || err), true);
      }
    });
    actions.appendChild(verifyBtn);

    const previewBtn = document.createElement("button");
    previewBtn.type = "button";
    previewBtn.className = "mini-btn";
    previewBtn.textContent = "Preview Restore";
    previewBtn.addEventListener("click", async () => {
      try {
        const res = await fetchJson("/api/backups/restore/preview", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ bundle_id: item.bundle_id }),
        });
        personalBackupPendingToken = String((res && res.confirm_token) || "");
        personalBackupPendingBundleId = String((res && res.bundle_id) || item.bundle_id || "");
        const confirmBtn = $("cc-personal-backup-confirm-btn");
        if (confirmBtn) confirmBtn.hidden = !personalBackupPendingToken;
        showStatus("cc-personal-backup-status", String((res && res.summary) || "Restore preview ready."), false);
      } catch (err) {
        showStatus("cc-personal-backup-status", "Preview failed: " + String((err && err.message) || err), true);
      }
    });
    actions.appendChild(previewBtn);

    row.appendChild(actions);
    return row;
  };

  async function loadPersonalBackupsLive() {
    const listBox = $("cc-personal-backup-list");
    const pill = $("cc-personal-backup-pill");
    const brief = $("cc-personal-backup-brief");
    const undoBtn = $("cc-personal-backup-undo-btn");
    if (!listBox) return;
    try {
      const data = await fetchJson("/api/backups");
      const items = Array.isArray(data && data.backups) ? data.backups : [];
      if (pill) {
        pill.textContent = String(items.length) + (items.length === 1 ? " backup" : " backups");
        pill.className = "badge " + (items.length > 0 ? "cc-badge-ok" : "off");
      }
      if (brief && data && data.plain_summary) {
        brief.textContent = String(data.plain_summary);
      }
      if (undoBtn) {
        undoBtn.hidden = !(data && data.undo_available);
      }
      while (listBox.firstChild) listBox.removeChild(listBox.firstChild);
      if (items.length === 0) {
        const empty = document.createElement("p");
        empty.className = "cc-empty";
        empty.textContent = "No personal backups yet. Click Create Backup above to save a SHA-256 verified bundle.";
        listBox.appendChild(empty);
      } else {
        for (const item of items) {
          listBox.appendChild(makePersonalBackupRow(item));
        }
      }
    } catch (err) {
      if (brief) brief.textContent = "Could not load personal backups: " + String((err && err.message) || err);
    }
  }

  const personalBackupForm = $("cc-personal-backup-form");
  if (personalBackupForm) {
    personalBackupForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const input = $("cc-personal-backup-label");
      const label = input ? String(input.value || "").trim() : "";
      try {
        const res = await fetchJson("/api/backups/create", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ label }),
        });
        if (input) input.value = "";
        showStatus("cc-personal-backup-status", String((res && res.plain_summary) || "Backup created."), false);
        await loadPersonalBackupsLive();
      } catch (err) {
        showStatus("cc-personal-backup-status", "Backup failed: " + String((err && err.message) || err), true);
      }
    });
  }

  const personalBackupRefreshBtn = $("cc-personal-backup-refresh-btn");
  if (personalBackupRefreshBtn) {
    personalBackupRefreshBtn.addEventListener("click", () => {
      loadPersonalBackupsLive();
    });
  }

  const personalBackupConfirmBtn = $("cc-personal-backup-confirm-btn");
  if (personalBackupConfirmBtn) {
    personalBackupConfirmBtn.addEventListener("click", async () => {
      if (!personalBackupPendingToken || !personalBackupPendingBundleId) return;
      try {
        const res = await fetchJson("/api/backups/restore/apply", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            bundle_id: personalBackupPendingBundleId,
            confirm_token: personalBackupPendingToken,
          }),
        });
        personalBackupPendingToken = "";
        personalBackupPendingBundleId = "";
        personalBackupConfirmBtn.hidden = true;
        showStatus("cc-personal-backup-status", String((res && res.summary) || "Backup restored."), false);
        await loadPersonalBackupsLive();
      } catch (err) {
        showStatus("cc-personal-backup-status", "Restore failed: " + String((err && err.message) || err), true);
      }
    });
  }

  const personalBackupUndoBtn = $("cc-personal-backup-undo-btn");
  if (personalBackupUndoBtn) {
    personalBackupUndoBtn.addEventListener("click", async () => {
      try {
        const res = await fetchJson("/api/backups/restore/undo", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        personalBackupPendingToken = "";
        personalBackupPendingBundleId = "";
        const confirmBtn = $("cc-personal-backup-confirm-btn");
        if (confirmBtn) confirmBtn.hidden = true;
        showStatus("cc-personal-backup-status", String((res && res.summary) || "Restore undone."), false);
        await loadPersonalBackupsLive();
      } catch (err) {
        showStatus("cc-personal-backup-status", "Undo failed: " + String((err && err.message) || err), true);
      }
    });
  }

  // --- Safe Local Self-Repair & Recovery Engine (ADR 0131) ---
  let selfRepairPendingToken = "";
  let selfRepairLastUndoId = "";

  function renderSelfRepairChecks(data) {
    const host = $("cc-self-repair-checks");
    const pill = $("cc-self-repair-pill");
    const brief = $("cc-self-repair-brief");
    if (!host) return;
    const healthy = Boolean(data && data.healthy);
    const fixable = Number((data && data.auto_fixable_count) || 0);
    if (pill) {
      pill.textContent = healthy ? "Healthy" : (fixable > 0 ? String(fixable) + " fixable" : "Attention");
      pill.className = "badge " + (healthy ? "cc-badge-ok" : "off");
    }
    if (brief && data && data.plain_summary) {
      brief.textContent = String(data.plain_summary);
    }
    while (host.firstChild) host.removeChild(host.firstChild);
    const checks = Array.isArray(data && data.checks) ? data.checks : [];
    if (checks.length === 0) {
      const empty = document.createElement("p");
      empty.className = "cc-empty";
      empty.textContent = "No diagnostic results available yet.";
      host.appendChild(empty);
      return;
    }
    for (const item of checks) {
      const row = document.createElement("div");
      row.className = "cc-list-row";
      const head = document.createElement("div");
      head.className = "cc-section-head";
      const title = document.createElement("strong");
      title.textContent = String((item && item.title) || "Check");
      const badge = document.createElement("span");
      const ok = item && item.status === "pass";
      badge.className = "badge " + (ok ? "cc-badge-ok" : "off");
      badge.textContent = ok ? "PASS" : "ATTENTION";
      head.appendChild(title);
      head.appendChild(badge);
      row.appendChild(head);
      const desc = document.createElement("p");
      desc.className = "cc-meta";
      desc.textContent = String((item && item.summary) || "");
      row.appendChild(desc);
      host.appendChild(row);
    }
  }

  async function loadSelfRepairLive(explicitClick) {
    if (!$("cc-self-repair-card")) return;
    if (explicitClick) showStatus("cc-self-repair-status", "Running 5-pillar local diagnostic...", false);
    try {
      const data = await fetchJson("/api/repair/diagnose");
      renderSelfRepairChecks(data);
      if (explicitClick) showStatus("cc-self-repair-status", String((data && data.plain_summary) || "Diagnostic finished."), false);
    } catch (err) {
      showStatus("cc-self-repair-status", "Diagnostic failed: " + String((err && err.message) || err), true);
    }
  }

  const selfRepairDiagBtn = $("cc-self-repair-diagnose-btn");
  if (selfRepairDiagBtn) {
    selfRepairDiagBtn.addEventListener("click", () => { loadSelfRepairLive(true); });
  }

  const selfRepairPreviewBtn = $("cc-self-repair-preview-btn");
  if (selfRepairPreviewBtn) {
    selfRepairPreviewBtn.addEventListener("click", async () => {
      try {
        const res = await fetchJson("/api/repair/preview", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        selfRepairPendingToken = String((res && res.confirm_token) || "");
        const applyBtn = $("cc-self-repair-apply-btn");
        if (applyBtn) applyBtn.hidden = !selfRepairPendingToken;
        if (res && res.diagnosis) renderSelfRepairChecks(res.diagnosis);
        showStatus("cc-self-repair-status", String((res && (res.plain_summary || res.summary)) || "Preview ready."), false);
      } catch (err) {
        showStatus("cc-self-repair-status", "Preview failed: " + String((err && err.message) || err), true);
      }
    });
  }

  const selfRepairApplyBtn = $("cc-self-repair-apply-btn");
  if (selfRepairApplyBtn) {
    selfRepairApplyBtn.addEventListener("click", async () => {
      if (!selfRepairPendingToken) return;
      try {
        const res = await fetchJson("/api/repair/apply", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ confirm_token: selfRepairPendingToken }),
        });
        selfRepairPendingToken = "";
        selfRepairApplyBtn.hidden = true;
        selfRepairLastUndoId = String((res && res.undo_id) || "");
        const undoBtn = $("cc-self-repair-undo-btn");
        if (undoBtn && selfRepairLastUndoId) undoBtn.hidden = false;
        if (res && res.diagnosis) renderSelfRepairChecks(res.diagnosis);
        showStatus("cc-self-repair-status", String((res && res.plain_summary) || "Safe repairs applied."), !(res && res.ok));
      } catch (err) {
        showStatus("cc-self-repair-status", "Repair failed: " + String((err && err.message) || err), true);
      }
    });
  }

  const selfRepairUndoBtn = $("cc-self-repair-undo-btn");
  if (selfRepairUndoBtn) {
    selfRepairUndoBtn.addEventListener("click", async () => {
      try {
        const res = await fetchJson("/api/repair/undo", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(selfRepairLastUndoId ? { undo_id: selfRepairLastUndoId } : {}),
        });
        selfRepairLastUndoId = "";
        selfRepairUndoBtn.hidden = true;
        showStatus("cc-self-repair-status", String((res && res.plain_summary) || "Self-repair undone."), !(res && res.ok));
        await loadSelfRepairLive(false);
      } catch (err) {
        showStatus("cc-self-repair-status", "Undo failed: " + String((err && err.message) || err), true);
      }
    });
  }

  let voiceComfortPendingToken = "";
  let voiceComfortPendingPreset = "";
  let voiceComfortLastUndoId = "";

  function applyComfortCssClasses(profile) {
    const root = document.documentElement;
    if (!root || !profile || typeof profile !== "object") return;
    const reduced = Boolean(profile.reduced_motion);
    const isWeakStill = String(profile.active_preset || "") === "weak_pc_still";
    root.classList.toggle("sios-reduced-motion", reduced || isWeakStill);
    root.classList.toggle("weak-pc-still", isWeakStill);
    if (document.body) {
      document.body.classList.toggle("reduced-motion", reduced || isWeakStill);
      document.body.classList.toggle("weak_pc_still", isWeakStill);
    }
    root.classList.toggle("sios-high-contrast", Boolean(profile.high_contrast));
    const scale = String(profile.text_scale || "normal");
    root.classList.toggle("sios-text-large", scale === "large");
    root.classList.toggle("sios-text-xlarge", scale === "extra_large");
  }

  function renderVoiceComfortProfile(data) {
    if (!data || typeof data !== "object") return;
    const pill = $("cc-voice-comfort-pill");
    const summary = $("cc-voice-comfort-summary");
    const select = $("cc-voice-comfort-preset-select");
    const undoBtn = $("cc-voice-comfort-undo-btn");
    const preset = String(data.active_preset || "default");
    if (pill) {
      pill.textContent = preset.replace(/_/g, " ").toUpperCase();
      pill.className = "badge cc-badge-ok";
    }
    if (summary && data.plain_summary) {
      const fq = data.focus_quiet || {};
      const quietNote = fq.quiet_hours_active ? " Focus Shield quiet hours are active." : "";
      const ve = data.voice_engines || {};
      const engNote = ve.summary ? " " + String(ve.summary) : "";
      summary.textContent = String(data.plain_summary) + quietNote + engNote;
    }
    if (select && preset !== "custom") {
      select.value = preset;
    }
    if (undoBtn) {
      voiceComfortLastUndoId = String(data.latest_undo_id || "");
      undoBtn.hidden = !Boolean(data.undo_available);
    }
    if (data.profile) {
      applyComfortCssClasses(data.profile);
    }
  }

  function renderSpokenBriefBox(brief) {
    const host = $("cc-voice-comfort-brief-box");
    if (!host) return;
    host.replaceChildren();
    if (!brief || !brief.spoken_text) {
      host.appendChild(el("p", "cc-empty", "Click Spoken Daily Brief to build a calm local summary."));
      return;
    }
    const row = el("div", "cc-row");
    const head = el("div", "cc-row-head");
    head.appendChild(el("strong", "", "Spoken Daily Brief"));
    const badgeText = brief.should_speak_aloud
      ? String(brief.voice_persona || "warm") + " · " + String(brief.speech_speed || 0.95) + "x"
      : "QUIET · " + String(brief.quiet_reason || "Muted");
    head.appendChild(el("span", brief.should_speak_aloud ? "badge cc-badge-ok" : "badge off", badgeText));
    row.appendChild(head);
    row.appendChild(el("p", "cc-meta", String(brief.spoken_text)));
    host.appendChild(row);
  }

  async function loadVoiceComfortLive() {
    if (!$("cc-voice-comfort-card")) return;
    try {
      const data = await fetchJson("/api/comfort/profile");
      renderVoiceComfortProfile(data);
    } catch (err) {
      showStatus("cc-voice-comfort-status", "Comfort profile error: " + String((err && err.message) || err), true);
    }
  }

  const vcBriefBtn = $("cc-voice-comfort-brief-btn");
  if (vcBriefBtn) {
    vcBriefBtn.addEventListener("click", async () => {
      try {
        const res = await fetchJson("/api/comfort/brief");
        renderSpokenBriefBox(res);
        showStatus(
          "cc-voice-comfort-status",
          res && res.should_speak_aloud
            ? "Spoken Daily Brief ready."
            : "Spoken Daily Brief ready (quiet mode: " + String((res && res.quiet_reason) || "muted") + ").",
          false
        );
      } catch (err) {
        showStatus("cc-voice-comfort-status", "Brief failed: " + String((err && err.message) || err), true);
      }
    });
  }

  const vcPreviewBtn = $("cc-voice-comfort-preview-btn");
  if (vcPreviewBtn) {
    vcPreviewBtn.addEventListener("click", async () => {
      const sel = $("cc-voice-comfort-preset-select");
      const preset = sel ? String(sel.value || "default") : "default";
      try {
        const res = await fetchJson("/api/comfort/preview", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ preset }),
        });
        voiceComfortPendingToken = String((res && res.confirm_token) || "");
        voiceComfortPendingPreset = preset;
        const applyBtn = $("cc-voice-comfort-apply-btn");
        if (applyBtn) applyBtn.hidden = !voiceComfortPendingToken;
        showStatus("cc-voice-comfort-status", String((res && res.plain_summary) || "Comfort preview ready."), !(res && res.ok));
      } catch (err) {
        showStatus("cc-voice-comfort-status", "Preview failed: " + String((err && err.message) || err), true);
      }
    });
  }

  const vcApplyBtn = $("cc-voice-comfort-apply-btn");
  if (vcApplyBtn) {
    vcApplyBtn.addEventListener("click", async () => {
      if (!voiceComfortPendingToken) return;
      try {
        const res = await fetchJson("/api/comfort/apply", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            preset: voiceComfortPendingPreset,
            confirm_token: voiceComfortPendingToken,
          }),
        });
        voiceComfortPendingToken = "";
        vcApplyBtn.hidden = true;
        if (res && res.profile) applyComfortCssClasses(res.profile);
        showStatus("cc-voice-comfort-status", String((res && res.plain_summary) || "Comfort profile applied."), !(res && res.ok));
        await loadVoiceComfortLive();
      } catch (err) {
        showStatus("cc-voice-comfort-status", "Apply failed: " + String((err && err.message) || err), true);
      }
    });
  }

  const vcUndoBtn = $("cc-voice-comfort-undo-btn");
  if (vcUndoBtn) {
    vcUndoBtn.addEventListener("click", async () => {
      try {
        const res = await fetchJson("/api/comfort/undo", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(voiceComfortLastUndoId ? { undo_id: voiceComfortLastUndoId } : {}),
        });
        if (res && res.profile) applyComfortCssClasses(res.profile);
        showStatus("cc-voice-comfort-status", String((res && res.plain_summary) || "Comfort profile restored."), !(res && res.ok));
        await loadVoiceComfortLive();
      } catch (err) {
        showStatus("cc-voice-comfort-status", "Undo failed: " + String((err && err.message) || err), true);
      }
    });
  }

  // Lazy One-Click "Undo last change" preview + confirm modal (0 eager fetches on load)
  let undoLastPendingToken = "";
  const undoLastBackdrop = $("undo-last-backdrop");
  const undoLastModal = $("undo-last-modal");
  const undoLastBtn = $("btn-undo-last");
  const rewindUndoLastBtn = $("cc-rewind-undo-last-btn");
  const undoLastCancelBtn = $("undo-last-cancel-btn");
  const undoLastConfirmBtn = $("undo-last-confirm-btn");

  const closeUndoLastModal = () => {
    undoLastPendingToken = "";
    if (undoLastBackdrop) undoLastBackdrop.hidden = true;
    if (undoLastModal) undoLastModal.hidden = true;
    if (undoLastBtn) undoLastBtn.setAttribute("aria-expanded", "false");
    restoreOverlayFocus(undoLastBtn || $("chat-input"));
  };

  const openUndoLastPreview = async () => {
    undoLastPendingToken = "";
    if (undoLastBackdrop) undoLastBackdrop.hidden = false;
    if (undoLastModal) undoLastModal.hidden = false;
    if (undoLastBtn) undoLastBtn.setAttribute("aria-expanded", "true");
    if (undoLastCancelBtn && typeof undoLastCancelBtn.focus === "function") {
      try { undoLastCancelBtn.focus(); } catch (_err) { /* ignore */ }
    }
    const badgeEl = $("undo-last-source-badge");
    const whenEl = $("undo-last-when");
    const sumEl = $("undo-last-summary");
    const whatEl = $("undo-last-what");
    const statusEl = $("undo-last-status");
    if (badgeEl) badgeEl.textContent = "checking";
    if (whenEl) whenEl.textContent = "";
    if (sumEl) sumEl.textContent = "Checking your most recent reversible change...";
    if (whatEl) whatEl.textContent = "";
    if (statusEl) {
      statusEl.textContent = "";
      statusEl.hidden = true;
    }
    if (undoLastConfirmBtn) undoLastConfirmBtn.hidden = true;

    try {
      const data = await fetchJson("/api/rewind/undo-last");
      if (!data || !data.has_undo || !data.confirm_token) {
        if (badgeEl) badgeEl.textContent = "up to date";
        if (sumEl) sumEl.textContent = String((data && data.plain_english) || "Nothing to undo right now.");
        if (whatEl) whatEl.textContent = "Any future file overwrite, move, rename, or OS setting change will appear here automatically.";
        return;
      }
      undoLastPendingToken = String(data.confirm_token);
      const entry = data.entry || {};
      if (badgeEl) badgeEl.textContent = String(entry.source_label || entry.source || "ready");
      if (whenEl) whenEl.textContent = data.when ? "Recorded: " + String(data.when) : "";
      if (sumEl) sumEl.textContent = String(data.what_changed || data.plain_english || "Recent reversible change");
      if (whatEl) whatEl.textContent = String(data.what_restore_will_do || "Restores your previous state safely.");
      if (undoLastConfirmBtn) {
        undoLastConfirmBtn.disabled = false;
        undoLastConfirmBtn.hidden = false;
      }
    } catch (err) {
      if (badgeEl) badgeEl.textContent = "error";
      if (sumEl) sumEl.textContent = "Could not load the undo preview.";
      if (statusEl) {
        statusEl.textContent = String((err && err.message) || err);
        statusEl.hidden = false;
      }
    }
  };

  if (undoLastBtn) undoLastBtn.addEventListener("click", () => { openUndoLastPreview(); });
  if (rewindUndoLastBtn) rewindUndoLastBtn.addEventListener("click", () => { openUndoLastPreview(); });
  if (undoLastCancelBtn) undoLastCancelBtn.addEventListener("click", closeUndoLastModal);
  if (undoLastBackdrop) undoLastBackdrop.addEventListener("click", closeUndoLastModal);
  if (undoLastConfirmBtn) {
    undoLastConfirmBtn.addEventListener("click", async () => {
      if (!undoLastPendingToken) return;
      const tokenToUse = undoLastPendingToken;
      undoLastConfirmBtn.disabled = true;
      const statusEl = $("undo-last-status");
      const badgeEl = $("undo-last-source-badge");
      try {
        const res = await fetchJson("/api/rewind/undo-last", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ confirm_token: tokenToUse }),
        });
        undoLastPendingToken = "";
        undoLastConfirmBtn.hidden = true;
        if (badgeEl) badgeEl.textContent = res && res.ok ? "restored" : "failed";
        if (statusEl) {
          statusEl.textContent = String((res && res.message) || (res && res.error) || "Undo completed.");
          statusEl.hidden = false;
        }
      } catch (err) {
        undoLastConfirmBtn.disabled = false;
        if (statusEl) {
          statusEl.textContent = "Undo failed: " + String((err && err.message) || err);
          statusEl.hidden = false;
        }
      }
    });
  }

  // Lazy Real-Hardware & Dual-Boot Pre-Flight card (ADR 0138 — fetches ONLY on explicit click)
  const renderHardwarePreflight = (data) => {
    const verdictEl = $("cc-hardware-preflight-verdict");
    const summaryEl = $("cc-hardware-preflight-summary");
    const listEl = $("cc-hardware-preflight-list");
    if (!data || !listEl) return;
    const verdict = String(data.verdict || "ready");
    const verdictLabel = verdict === "ready" ? "Ready" : verdict === "not_supported" ? "Not supported" : "Ready with notes";
    if (verdictEl) {
      verdictEl.textContent = verdictLabel;
      verdictEl.className = "badge " + (verdict === "ready" ? "on" : "off");
    }
    if (summaryEl && data.plain_summary) {
      summaryEl.textContent = String(data.plain_summary);
    }
    listEl.textContent = "";
    const checks = Array.isArray(data.checks) ? data.checks : [];
    for (const chk of checks) {
      const row = el("div", "cc-list-card");
      const head = el("div", "cc-section-head");
      const title = el("strong", "", String(chk.title || chk.id || "Check"));
      const st = String(chk.status || "ok");
      const badge = el("span", "badge " + (st === "ok" ? "on" : "off"), st === "ok" ? "OK" : st === "unsupported" ? "Unsupported" : "Note");
      head.appendChild(title);
      head.appendChild(badge);
      const msg = el("p", "cc-meta", String(chk.summary || ""));
      row.appendChild(head);
      row.appendChild(msg);
      listEl.appendChild(row);
    }
  };

  const runHardwarePreflightCheck = async () => {
    if (!$("cc-hardware-preflight-card")) return;
    showStatus("cc-hardware-preflight-status", "Checking hardware and dual-boot readiness...", false);
    try {
      const data = await fetchJson("/api/hardware/preflight");
      renderHardwarePreflight(data);
      showStatus("cc-hardware-preflight-status", String((data && data.plain_summary) || "Hardware check complete."), false);
    } catch (err) {
      showStatus("cc-hardware-preflight-status", "Hardware check failed: " + String((err && err.message) || err), true);
    }
  };

  // Lazy Real-Hardware Field Kit in Welcome (ADR 0173 — 0 eager fetches, safe DOM only)
  const renderFieldKitResults = (data) => {
    const verdictEl = $("cc-field-kit-verdict");
    const listEl = $("cc-field-kit-list");
    const previewEl = $("cc-field-kit-preview");
    const saveBtn = $("cc-field-kit-save-btn");
    if (!data || !listEl) return;
    if (verdictEl) {
      verdictEl.textContent = String(data.verdict_label || "Checked");
      verdictEl.className = "badge " + (data.verdict === "ready" ? "on" : "off");
    }
    listEl.textContent = "";
    const checks = Array.isArray(data.checks) ? data.checks : [];
    for (const chk of checks) {
      const row = document.createElement("div");
      row.className = "cc-list-row";
      const badge = document.createElement("span");
      const st = String(chk.status || "info");
      badge.className = "badge " + (st === "green" ? "on" : "off");
      badge.textContent = st.toUpperCase();
      const txt = document.createElement("span");
      txt.textContent = " " + String(chk.title || "") + ": " + String(chk.summary || "");
      row.appendChild(badge);
      row.appendChild(txt);
      listEl.appendChild(row);
    }
    const md = (data.preview && data.preview.markdown) || data.markdown_preview || "";
    if (previewEl && md) {
      previewEl.textContent = String(md);
      previewEl.hidden = false;
    }
    if (saveBtn) saveBtn.disabled = false;
  };

  const fkRunBtn = $("cc-field-kit-run-btn");
  if (fkRunBtn) {
    fkRunBtn.addEventListener("click", async () => {
      showStatus("cc-field-kit-status", "Checking this PC (read-only, offline)...", false);
      try {
        const data = await fetchJson("/api/field-kit/check");
        renderFieldKitResults(data);
        showStatus("cc-field-kit-status", String((data && data.plain_summary) || "Field check complete."), false);
      } catch (err) {
        showStatus("cc-field-kit-status", "Field check failed: " + String((err && err.message) || err), true);
      }
    });
  }

  const fkSaveBtn = $("cc-field-kit-save-btn");
  if (fkSaveBtn) {
    fkSaveBtn.addEventListener("click", async () => {
      showStatus("cc-field-kit-status", "Saving privacy-scrubbed report (mode 0600)...", false);
      try {
        const res = await fetchJson("/api/field-kit/save", { method: "POST", body: JSON.stringify({}) });
        showStatus("cc-field-kit-status", "Saved scrubbed report to " + String((res && res.md_path) || "~/Documents"), false);
      } catch (err) {
        showStatus("cc-field-kit-status", "Save failed: " + String((err && err.message) || err), true);
      }
    });
  }

  const fkMicBtn = $("cc-field-kit-mic-btn");
  const fkMicConfirm = $("cc-field-kit-mic-confirm");
  if (fkMicBtn && fkMicConfirm) {
    fkMicBtn.addEventListener("click", () => { fkMicConfirm.hidden = false; });
  }
  const fkMicNo = $("cc-field-kit-mic-no-btn");
  if (fkMicNo && fkMicConfirm) {
    fkMicNo.addEventListener("click", () => { fkMicConfirm.hidden = true; });
  }
  const fkMicYes = $("cc-field-kit-mic-yes-btn");
  if (fkMicYes) {
    fkMicYes.addEventListener("click", async () => {
      if (fkMicConfirm) fkMicConfirm.hidden = true;
      showStatus("cc-field-kit-status", "Listening for 3 seconds (in memory only)...", false);
      try {
        const res = await fetchJson("/api/field-kit/mic-test", { method: "POST", body: JSON.stringify({ confirmed: true }) });
        showStatus("cc-field-kit-status", String((res && res.message) || "Mic check finished."), !(res && res.ok));
      } catch (err) {
        showStatus("cc-field-kit-status", "Mic test failed: " + String((err && err.message) || err), true);
      }
    });
  }

  const hwPreflightBtn = $("cc-hardware-preflight-btn");
  if (hwPreflightBtn) {
    hwPreflightBtn.addEventListener("click", () => { runHardwarePreflightCheck(); });
  }

  const switchBridgeMode = async (mode) => {
    const res = await fetchJson("/api/mode/switch", {
      method: "POST",
      body: JSON.stringify({ mode: String(mode || ""), reason: "web" }),
    });
    const clean = String((res && res.mode) || mode || "hybrid");
    document.querySelectorAll("#interface-mode-toggle [data-interface-mode]").forEach((btn) => {
      const active = btn.getAttribute("data-interface-mode") === clean;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-pressed", String(active));
    });
    const statusEl = $("mode-bridge-status");
    if (statusEl && res && res.label) {
      statusEl.textContent = String(res.label) + " mode";
      statusEl.hidden = false;
    }
    return res;
  };

  // Lazy Universal Open Anything Concierge card (ADR 0140 — fetches ONLY on explicit submit)
  const renderOpenAnythingPlan = (data) => {
    const tierEl = $("cc-open-anything-tier");
    const box = $("cc-open-anything-result");
    if (!box || !data) return;
    box.textContent = "";
    const tier = String(data.recommended_tier || (data.blocked ? "blocked" : "manual"));
    if (tierEl) {
      const label = tier === "native" ? "Native Linux" : tier === "compatibility" ? "Compatibility" : tier === "extract_or_native" ? "Honest macOS" : tier === "blocked" ? "Blocked" : "Manual";
      tierEl.textContent = label;
      tierEl.className = "badge " + (tier === "native" ? "on" : "off");
    }
    const summaryCard = el("div", "cc-list-card");
    const sHead = el("div", "cc-section-head");
    sHead.appendChild(el("strong", "", String(data.format_label || data.filename || "File plan")));
    if (data.detection_method) {
      sHead.appendChild(el("span", "badge", String(data.detection_method)));
    }
    summaryCard.appendChild(sHead);
    summaryCard.appendChild(el("p", "cc-meta", String(data.plain_summary || "")));
    box.appendChild(summaryCard);

    if (data.native_route && data.native_route.summary) {
      const row = el("div", "cc-list-card");
      const h = el("div", "cc-section-head");
      h.appendChild(el("strong", "", "1. Native Linux route"));
      h.appendChild(el("span", "badge " + (data.native_route.available ? "on" : "off"), data.native_route.available ? "Available" : "No direct match"));
      row.appendChild(h);
      row.appendChild(el("p", "cc-meta", String(data.native_route.summary)));
      box.appendChild(row);
    }
    if (data.compat_route && data.compat_route.applicable && data.compat_route.summary) {
      const row = el("div", "cc-list-card");
      const h = el("div", "cc-section-head");
      h.appendChild(el("strong", "", "2. Compatibility / extraction route"));
      h.appendChild(el("span", "badge " + (data.compat_route.installed ? "on" : "off"), String(data.compat_route.layer || "On-demand")));
      row.appendChild(h);
      row.appendChild(el("p", "cc-meta", String(data.compat_route.summary)));
      if (data.compat_route.honest_note) {
        row.appendChild(el("p", "cc-meta", String(data.compat_route.honest_note)));
      }
      box.appendChild(row);
    }
    if (data.manual_option) {
      const row = el("div", "cc-list-card");
      row.appendChild(el("strong", "", "3. Manual option"));
      row.appendChild(el("p", "cc-meta", String(data.manual_option)));
      box.appendChild(row);
    }
  };

  const planOpenAnythingTarget = async (target) => {
    const inp = $("cc-open-anything-input");
    const clean = String(target !== undefined ? target : (inp ? inp.value : "")).trim();
    if (!clean) {
      showStatus("cc-open-anything-status", "Enter a filename or path first (for example setup.exe or spotify.dmg).", true);
      return null;
    }
    showStatus("cc-open-anything-status", "Planning the safest way to open " + clean + "...", false);
    try {
      const data = await fetchJson("/api/open-anything/plan", {
        method: "POST",
        body: JSON.stringify({ target: clean }),
      });
      renderOpenAnythingPlan(data);
      showStatus("cc-open-anything-status", String((data && data.plain_summary) || "Plan ready."), false);
      return data;
    } catch (err) {
      showStatus("cc-open-anything-status", "Could not plan file: " + String((err && err.message) || err), true);
      return null;
    }
  };

  const openAnyForm = $("cc-open-anything-form");
  if (openAnyForm) {
    openAnyForm.addEventListener("submit", (ev) => {
      ev.preventDefault();
      planOpenAnythingTarget();
    });
  }

  // Lazy Living Continuity & 7-Day Local Adaptation card (ADR 0143 — 0 eager fetches)
  const setLivingContinuityStatus = (msg, isErr) => {
    const st = $("cc-living-continuity-status");
    if (!st) return;
    st.hidden = !msg;
    st.className = isErr ? "cc-status-msg err" : "cc-status-msg";
    st.textContent = String(msg || "");
  };

  const renderLivingContinuityPreview = (data) => {
    const box = $("cc-living-continuity-preview");
    if (!box) return;
    box.textContent = "";
    if (!data || !data.ok) {
      box.hidden = true;
      return;
    }
    box.hidden = false;
    const card = el("div", "cc-list-card");
    const head = el("div", "cc-section-head");
    head.appendChild(el("strong", "", "Preview: " + String((data.item && data.item.title) || "Recent item")));
    head.appendChild(el("span", "badge on", "Preview only"));
    card.appendChild(head);
    card.appendChild(el("p", "cc-meta", String(data.plain_english || "")));
    const steps = Array.isArray(data.steps) ? data.steps : [];
    if (steps.length) {
      const ul = el("ul", "cc-list");
      steps.forEach((step) => {
        const li = el("li", "cc-meta", String(step));
        ul.appendChild(li);
      });
      card.appendChild(ul);
    }
    const itemId = String((data.item && data.item.id) || data.item_id || "");
    const itemTitle = String((data.item && data.item.title) || "Recent item");
    if (itemId) {
      const actRow = el("div", "cc-actions-row");
      const resumeBtn = el("button", "glass-bar-submit", "Resume now");
      resumeBtn.type = "button";
      resumeBtn.id = "cc-living-continuity-resume-btn";
      resumeBtn.addEventListener("click", async () => {
        try {
          const token = await requestInteractiveConfirmation({
            action: "continuity_resume",
            target: itemId,
            title: "Confirm Resume",
            summary: "Resume '" + itemTitle + "' using SiOS open/workspace pipeline.",
          });
          if (!token) return;
          resumeBtn.disabled = true;
          const res = await fetchJson("/api/continuity/resume", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ item_id: itemId, confirm_token: token }),
          });
          setLivingContinuityStatus(String((res && res.message) || "Resumed."), !(res && res.ok));
          await loadLivingContinuityLive();
        } catch (err) {
          setLivingContinuityStatus("Could not resume item: " + String((err && err.message) || err), true);
        } finally {
          resumeBtn.disabled = false;
        }
      });
      actRow.appendChild(resumeBtn);
      card.appendChild(actRow);
    }
    box.appendChild(card);
  };

  const renderLivingContinuity = (data) => {
    const summaryEl = $("cc-living-continuity-summary");
    const phaseEl = $("cc-living-rhythm-phase");
    const progEl = $("cc-living-rhythm-progress");
    const daysEl = $("cc-living-rhythm-days");
    const itemsBox = $("cc-living-continuity-items");
    const traitsBox = $("cc-living-rhythm-traits");
    if (!itemsBox || !traitsBox || !data) return;

    if (summaryEl) {
      summaryEl.textContent = String(data.plain_english || "Pick up where you left off.");
    }
    const ad = data.adaptation || {};
    if (phaseEl) {
      phaseEl.textContent = String(ad.phase_label || "Day 1 — Getting to know you");
    }
    if (progEl) {
      const pct = Math.max(5, Math.min(100, Number(ad.progress_pct || 14)));
      progEl.style.width = String(pct) + "%";
    }
    if (daysEl) {
      const dc = Number(ad.active_day_count || 0);
      daysEl.textContent = dc === 1 ? "1 active day" : String(dc) + " active days";
    }

    itemsBox.textContent = "";
    const items = Array.isArray(data.items) ? data.items : [];
    if (!items.length) {
      itemsBox.appendChild(el("p", "cc-empty", "No recent safe items recorded yet. Secret paths are always skipped."));
    } else {
      items.forEach((item) => {
        const row = el("div", "cc-list-card");
        const head = el("div", "cc-section-head");
        head.appendChild(el("strong", "", String(item.title || "Recent work")));
        head.appendChild(el("span", "badge", String(item.kind || "action")));
        row.appendChild(head);
        const previewInfo = item.resume_preview || {};
        row.appendChild(el("p", "cc-meta", String(previewInfo.suggestion || item.summary || "")));
        const acts = el("div", "cc-actions-row");
        const prevBtn = el("button", "mini-btn", "Preview");
        prevBtn.type = "button";
        prevBtn.addEventListener("click", async () => {
          try {
            const res = await fetchJson("/api/continuity/preview", {
              method: "POST",
              body: JSON.stringify({ item_id: String(item.id || "") }),
            });
            renderLivingContinuityPreview(res);
            setLivingContinuityStatus("Showing safe preview — nothing was opened or changed.", false);
          } catch (err) {
            setLivingContinuityStatus("Could not preview item: " + String((err && err.message) || err), true);
          }
        });
        const forgetBtn = el("button", "mini-btn", "Forget");
        forgetBtn.type = "button";
        forgetBtn.addEventListener("click", async () => {
          try {
            const res = await fetchJson("/api/continuity/forget", {
              method: "POST",
              body: JSON.stringify({ item_id: String(item.id || "") }),
            });
            setLivingContinuityStatus(String((res && res.message) || "Forgot item."), false);
            await loadLivingContinuityLive();
          } catch (err) {
            setLivingContinuityStatus("Could not forget item: " + String((err && err.message) || err), true);
          }
        });
        acts.appendChild(prevBtn);
        acts.appendChild(forgetBtn);
        row.appendChild(acts);
        itemsBox.appendChild(row);
      });
    }

    traitsBox.textContent = "";
    const traits = Array.isArray(ad.learned_traits) ? ad.learned_traits : [];
    if (!traits.length) {
      traitsBox.appendChild(el("p", "cc-empty", "No rhythm traits learned yet — SiOS only records honest local patterns you can forget anytime."));
    } else {
      traits.forEach((tr) => {
        const row = el("div", "cc-list-card");
        const head = el("div", "cc-section-head");
        head.appendChild(el("strong", "", String(tr.label || "")));
        const fBtn = el("button", "mini-btn", "Forget trait");
        fBtn.type = "button";
        fBtn.addEventListener("click", async () => {
          try {
            const res = await fetchJson("/api/continuity/forget", {
              method: "POST",
              body: JSON.stringify({ trait_key: String(tr.trait_key || "") }),
            });
            setLivingContinuityStatus(String((res && res.message) || "Forgot learned trait."), false);
            await loadLivingContinuityLive();
          } catch (err) {
            setLivingContinuityStatus("Could not forget trait: " + String((err && err.message) || err), true);
          }
        });
        head.appendChild(fBtn);
        row.appendChild(head);
        if (tr.detail) {
          row.appendChild(el("p", "cc-meta", String(tr.detail)));
        }
        traitsBox.appendChild(row);
      });
    }
  };

  async function loadLivingContinuityLive() {
    const itemsBox = $("cc-living-continuity-items");
    if (!itemsBox) return null;
    try {
      const data = await fetchJson("/api/continuity/summary");
      renderLivingContinuity(data);
      return data;
    } catch (err) {
      setLivingContinuityStatus("Could not load continuity summary: " + String((err && err.message) || err), true);
      return null;
    }
  }

  const contRefreshBtn = $("cc-living-continuity-refresh-btn");
  if (contRefreshBtn) {
    contRefreshBtn.addEventListener("click", () => {
      loadLivingContinuityLive();
    });
  }
  const contResetBtn = $("cc-living-continuity-reset-btn");
  if (contResetBtn) {
    contResetBtn.addEventListener("click", async () => {
      try {
        const res = await fetchJson("/api/continuity/reset", {
          method: "POST",
          body: JSON.stringify({ clear_adaptation: true }),
        });
        const prevBox = $("cc-living-continuity-preview");
        if (prevBox) {
          prevBox.textContent = "";
          prevBox.hidden = true;
        }
        setLivingContinuityStatus(String((res && res.message) || "Cleared continuity & adaptation data."), false);
        await loadLivingContinuityLive();
      } catch (err) {
        setLivingContinuityStatus("Could not reset continuity: " + String((err && err.message) || err), true);
      }
    });
  }

  // Offline Catch-Up Plan & Verifiable Weekly Privacy Receipt (ADR 0144, lazy + pure DOM)
  let _lastWeeklyReceipt = null;

  const setCatchupPlanStatus = (msg, isError) => {
    const box = $("cc-catchup-plan-status-msg");
    if (!box) return;
    box.textContent = String(msg || "");
    box.hidden = !msg;
    box.classList.toggle("err", Boolean(isError));
  };

  const renderOfflineCatchupPlan = (data) => {
    const badge = $("cc-catchup-plan-badge");
    const summaryEl = $("cc-catchup-plan-summary");
    const listBox = $("cc-catchup-plan-list");
    if (!listBox) return;
    const count = Number((data && data.queue_count) || 0);
    const daysOff = Number((data && data.days_offline) || 0);
    if (badge) {
      badge.textContent = daysOff > 0 ? (count + " QUEUED · " + daysOff + "d OFFLINE") : (count + " QUEUED");
    }
    if (summaryEl && data && data.summary) {
      summaryEl.textContent = String(data.summary);
    }
    listBox.textContent = "";
    const groups = (data && Array.isArray(data.groups)) ? data.groups : [];
    if (!groups.length) {
      listBox.appendChild(el("p", "cc-empty", "No deferred offline requests queued. Preview-only mode keeps you in full control."));
      return;
    }
    groups.forEach((grp) => {
      const gHead = el("div", "cc-catchup-group-head");
      const gTitle = el("strong", "", String(grp.kind_label || grp.kind || "Catch-Up"));
      const gCount = el("span", "badge", Number(grp.count || 0) + " item(s)");
      gHead.appendChild(gTitle);
      gHead.appendChild(gCount);
      listBox.appendChild(gHead);
      (Array.isArray(grp.items) ? grp.items : []).forEach((item) => {
        const row = el("div", "cc-item");
        const head = el("div", "cc-item-head");
        head.appendChild(el("strong", "", String(item.title || "Queued item")));
        const dBtn = el("button", "mini-btn", "Dismiss");
        dBtn.type = "button";
        dBtn.addEventListener("click", async () => {
          try {
            const res = await fetchJson("/api/catchup/dismiss", {
              method: "POST",
              body: JSON.stringify({ item_id: item.id }),
            });
            setCatchupPlanStatus(String((res && res.message) || "Dismissed."), false);
            await loadOfflineCatchupPlanLive();
          } catch (err) {
            setCatchupPlanStatus("Could not dismiss item: " + String((err && err.message) || err), true);
          }
        });
        const runBtn = el("button", "mini-btn", "Run now");
        runBtn.type = "button";
        runBtn.addEventListener("click", async () => {
          try {
            const token = await requestInteractiveConfirmation({
              action: "catchup_execute",
              target: String(item.id || ""),
              title: "Confirm Catch-Up Action",
              summary: "Run queued offline item: " + String(item.title || "Queued item"),
            });
            if (!token) return;
            runBtn.disabled = true;
            const res = await fetchJson("/api/catchup/execute", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ item_id: item.id, confirm_token: token }),
            });
            setCatchupPlanStatus(String((res && res.message) || "Completed catch-up item."), !(res && res.ok));
            await loadOfflineCatchupPlanLive();
          } catch (err) {
            setCatchupPlanStatus("Could not run item: " + String((err && err.message) || err), true);
          } finally {
            runBtn.disabled = false;
          }
        });
        const btnWrap = el("div", "cc-btn-row");
        btnWrap.appendChild(runBtn);
        btnWrap.appendChild(dBtn);
        head.appendChild(btnWrap);
        row.appendChild(head);
        if (item.preview_step) {
          row.appendChild(el("p", "cc-meta", String(item.preview_step)));
        }
        listBox.appendChild(row);
      });
    });
  };

  async function loadOfflineCatchupPlanLive() {
    const listBox = $("cc-catchup-plan-list");
    if (!listBox) return null;
    try {
      const data = await fetchJson("/api/catchup/summary");
      renderOfflineCatchupPlan(data);
      return data;
    } catch (err) {
      setCatchupPlanStatus("Could not load offline catch-up plan: " + String((err && err.message) || err), true);
      return null;
    }
  }

  const catchupPlanAddBtn = $("cc-catchup-plan-add-btn");
  if (catchupPlanAddBtn) {
    catchupPlanAddBtn.addEventListener("click", async () => {
      const kindEl = $("cc-catchup-plan-kind");
      const titleEl = $("cc-catchup-plan-title");
      const title = titleEl ? String(titleEl.value || "").trim() : "";
      const kind = kindEl ? String(kindEl.value || "custom") : "custom";
      if (!title) {
        setCatchupPlanStatus("Enter a short title first.", true);
        return;
      }
      try {
        const res = await fetchJson("/api/catchup/queue", {
          method: "POST",
          body: JSON.stringify({ kind, title }),
        });
        if (titleEl) titleEl.value = "";
        setCatchupPlanStatus(String((res && res.message) || "Queued offline item."), !res || !res.ok);
        await loadOfflineCatchupPlanLive();
      } catch (err) {
        setCatchupPlanStatus("Blocked or failed: " + String((err && err.message) || err), true);
      }
    });
  }

  const catchupPlanClearBtn = $("cc-catchup-plan-clear-btn");
  if (catchupPlanClearBtn) {
    catchupPlanClearBtn.addEventListener("click", async () => {
      try {
        const res = await fetchJson("/api/catchup/clear", {
          method: "POST",
          body: JSON.stringify({ scope: "plan", all: true }),
        });
        setCatchupPlanStatus(String((res && res.message) || "Cleared catch-up queue."), false);
        await loadOfflineCatchupPlanLive();
      } catch (err) {
        setCatchupPlanStatus("Could not clear queue: " + String((err && err.message) || err), true);
      }
    });
  }

  const catchupPlanRefreshBtn = $("cc-catchup-plan-refresh-btn");
  if (catchupPlanRefreshBtn) {
    catchupPlanRefreshBtn.addEventListener("click", () => {
      loadOfflineCatchupPlanLive();
    });
  }

  const setWeeklyPrStatus = (msg, isError) => {
    const box = $("cc-weekly-pr-status-msg");
    if (!box) return;
    box.textContent = String(msg || "");
    box.hidden = !msg;
    box.classList.toggle("err", Boolean(isError));
  };

  const renderWeeklyPrivacyReceipt = (weekly, verification) => {
    const badge = $("cc-weekly-pr-badge");
    const summaryEl = $("cc-weekly-pr-summary");
    const invBox = $("cc-weekly-pr-inventory");
    const digestEl = $("cc-weekly-pr-digest");
    if (!invBox || !weekly) return;
    _lastWeeklyReceipt = weekly;
    const valid = Boolean(verification && verification.valid);
    if (badge) {
      badge.textContent = valid ? "SHA-256 VERIFIED" : "CHECK RECEIPT";
    }
    if (summaryEl) {
      const ants = weekly.ants_p2p || {};
      summaryEl.textContent = "Last " + Number(weekly.period_days || 7) + " days · Ants P2P: " + String(ants.status || "disabled") + " · Guard checks recorded: " + Number(weekly.guard_checks || 0) + " · Zero cloud telemetry.";
    }
    if (digestEl) {
      digestEl.textContent = "SHA-256: " + String(weekly.digest_sha256 || "—");
    }
    invBox.textContent = "";
    const inv = weekly.local_inventory || {};
    const guar = weekly.guarantees || {};
    const rows = [
      ["Continuity items", String(Number(inv.continuity_items || 0))],
      ["Learned traits", String(Number(inv.continuity_traits || 0))],
      ["File snapshots", String(Number(inv.file_snapshots || 0))],
      ["Rewind Hub sources", String(Number(inv.rewind_hub_sources || 0))],
      ["Personal Backup stores", String(Number(inv.personal_backup_stores || 0))],
      ["Offline catch-up queued", String(Number(inv.offline_catchup_queued || 0))],
      ["Local state chmod 0600", guar.local_state_chmod_600 ? "PASS" : "WARN"],
      ["Manual approval for catch-up", guar.manual_approval_required_for_network_catchup ? "PASS" : "WARN"],
    ];
    rows.forEach(([label, val]) => {
      const row = el("div", "cc-item");
      const head = el("div", "cc-item-head");
      head.appendChild(el("span", "", label));
      head.appendChild(el("strong", "", val));
      row.appendChild(head);
      invBox.appendChild(row);
    });
  };

  async function loadWeeklyPrivacyReceiptLive() {
    const invBox = $("cc-weekly-pr-inventory");
    if (!invBox) return null;
    try {
      const data = await fetchJson("/api/privacy/receipt");
      if (data && data.weekly_receipt) {
        renderWeeklyPrivacyReceipt(data.weekly_receipt, data.weekly_verification);
      }
      return data;
    } catch (err) {
      setWeeklyPrStatus("Could not load weekly privacy receipt: " + String((err && err.message) || err), true);
      return null;
    }
  }

  const weeklyVerifyBtn = $("cc-weekly-pr-verify-btn");
  if (weeklyVerifyBtn) {
    weeklyVerifyBtn.addEventListener("click", async () => {
      try {
        const res = await fetchJson("/api/privacy/receipt/verify", {
          method: "POST",
          body: JSON.stringify(_lastWeeklyReceipt ? { receipt: _lastWeeklyReceipt } : {}),
        });
        const badge = $("cc-weekly-pr-badge");
        if (badge) {
          badge.textContent = (res && res.valid) ? "SHA-256 VERIFIED" : "TAMPER / MISMATCH";
        }
        setWeeklyPrStatus(
          String((res && res.message) || "Verification complete.") + (res && res.actual_digest ? " (" + String(res.actual_digest).slice(0, 16) + "…)" : ""),
          !(res && res.valid)
        );
      } catch (err) {
        setWeeklyPrStatus("Could not verify receipt: " + String((err && err.message) || err), true);
      }
    });
  }

  const weeklyRefreshBtn = $("cc-weekly-pr-refresh-btn");
  if (weeklyRefreshBtn) {
    weeklyRefreshBtn.addEventListener("click", () => {
      loadWeeklyPrivacyReceiptLive();
    });
  }

  // --- Goal-to-Ready App & Game Concierge (ADR 0145, lazy pure-DOM) ---
  const formatHardwareFitLabel = (fit) => {
    if (fit === "heavy_for_this_pc") return "Heavy for this PC";
    if (fit === "runs_great") return "Runs great";
    if (fit === "good_fit") return "Good fit";
    return "Hardware-honest";
  };

  const renderAppGoalPlan = (plan) => {
    const box = $("cc-app-goal-plan-result");
    const badge = $("cc-app-goal-fit-badge");
    if (!box) return;
    box.textContent = "";
    if (!plan || !plan.ok) {
      box.hidden = true;
      return;
    }
    if (badge) {
      badge.textContent = formatHardwareFitLabel(plan.hardware_fit);
      badge.className = "badge" + (plan.hardware_fit === "heavy_for_this_pc" ? " off" : "");
    }
    box.hidden = false;

    const card = el("div", "cc-item cc-app-goal-preview");
    const head = el("div", "cc-item-head");
    head.appendChild(el("strong", "", String(plan.app_name || "Requested App")));
    const meta = el(
      "span",
      "badge",
      String(plan.status === "ready" ? "Ready to open" : "Preview plan") +
        " · ~" +
        String(plan.estimated_size_gb != null ? plan.estimated_size_gb : "?") +
        " GB"
    );
    head.appendChild(meta);
    card.appendChild(head);

    if (plan.hardware_note) {
      card.appendChild(el("p", "cc-meta", String(plan.hardware_note)));
    }

    const steps = Array.isArray(plan.steps) ? plan.steps : [];
    if (steps.length) {
      const list = el("div", "cc-app-goal-steps");
      steps.forEach((step) => {
        const row = el("div", "cc-app-goal-step");
        row.appendChild(el("strong", "", String((step && step.tier) || "Step") + ": "));
        row.appendChild(el("span", "", String((step && step.detail) || "")));
        list.appendChild(row);
      });
      card.appendChild(list);
    }

    if (plan.handoff_prompt) {
      const handoff = el("p", "cc-app-goal-handoff", String(plan.handoff_prompt));
      card.appendChild(handoff);
    }
    const planGoalId = String(plan.id || plan.goal_id || "");
    const planAppName = String(plan.app_name || "App");
    if (planGoalId) {
      const actRow = el("div", "cc-actions-row");
      if (plan.status === "ready") {
        const openBtn = el("button", "glass-bar-submit", "Open " + planAppName + " now");
        openBtn.type = "button";
        openBtn.id = "cc-app-goal-open-btn";
        openBtn.addEventListener("click", async () => {
          try {
            const token = await requestInteractiveConfirmation({
              action: "app_goal_open",
              target: planGoalId,
              title: "Open " + planAppName,
              summary: "Open " + planAppName + " now.",
            });
            if (!token) return;
            openBtn.disabled = true;
            const res = await fetchJson("/api/apps/goals/open", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ goal_id: planGoalId, confirm_token: token }),
            });
            showStatus("cc-app-goal-status", String((res && res.message) || "Opened " + planAppName + "."), !(res && res.ok));
          } catch (err) {
            showStatus("cc-app-goal-status", "Could not open " + planAppName + ": " + String((err && err.message) || err), true);
          } finally {
            openBtn.disabled = false;
          }
        });
        actRow.appendChild(openBtn);
      } else {
        const isHeavy = plan.hardware_fit === "heavy_for_this_pc";
        const instBtn = el("button", "glass-bar-submit", isHeavy ? "Install anyway (heavy)" : "Install & prepare");
        instBtn.type = "button";
        instBtn.id = "cc-app-goal-install-btn";
        instBtn.addEventListener("click", async () => {
          try {
            const warnText = isHeavy
              ? "Warning: " + String(plan.hardware_note || planAppName + " may be heavy on this PC.") + " Proceed with installing " + planAppName + "?"
              : "Install and prepare " + planAppName + " through SiOS app concierge.";
            const token = await requestInteractiveConfirmation({
              action: "app_goal_install",
              target: planGoalId,
              title: isHeavy ? "Confirm Heavy App Install" : "Confirm App Install",
              summary: warnText,
            });
            if (!token) return;
            instBtn.disabled = true;
            showStatus("cc-app-goal-status", "Preparing " + planAppName + "...", false);
            const res = await fetchJson("/api/apps/goals/install", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ goal_id: planGoalId, confirm_token: token, acknowledge_heavy: isHeavy }),
            });
            showStatus("cc-app-goal-status", String((res && res.message) || "Ready."), !(res && res.ok));
            if (res && res.ok) {
              renderAppGoalPlan({ ...plan, status: "ready", handoff_prompt: res.handoff_prompt });
            }
            await loadAppGoalConciergeLive();
          } catch (err) {
            showStatus("cc-app-goal-status", "Install failed: " + String((err && err.message) || err), true);
          } finally {
            instBtn.disabled = false;
          }
        });
        actRow.appendChild(instBtn);
      }
      card.appendChild(actRow);
    }
    box.appendChild(card);
  };

  const renderSavedAppGoals = (data) => {
    const listBox = $("cc-app-goal-saved-list");
    if (!listBox) return;
    listBox.textContent = "";
    const goals = (data && Array.isArray(data.goals)) ? data.goals : [];
    if (!goals.length) {
      listBox.appendChild(el("p", "cc-empty", "No saved app or game goals yet — type a request above and click Plan it."));
      return;
    }
    goals.forEach((goal) => {
      const row = el("div", "cc-item");
      const head = el("div", "cc-item-head");
      const title = el("strong", "", String(goal.app_name || goal.request_text || "App goal"));
      const pill = el("span", "badge", formatHardwareFitLabel(goal.hardware_fit) + " · " + String(goal.status || "planned"));
      head.appendChild(title);
      head.appendChild(pill);
      row.appendChild(head);

      if (goal.handoff_prompt) {
        row.appendChild(el("p", "cc-meta", String(goal.handoff_prompt)));
      }

      const actions = el("div", "cc-btn-row");
      const dismissBtn = el("button", "mini-btn", "Dismiss");
      dismissBtn.type = "button";
      dismissBtn.addEventListener("click", async () => {
        try {
          const res = await fetchJson("/api/apps/goals/dismiss", {
            method: "POST",
            body: JSON.stringify({ goal_id: String(goal.id || "") }),
          });
          showStatus("cc-app-goal-status", String((res && res.message) || "Goal dismissed."), false);
          await loadAppGoalConciergeLive();
        } catch (err) {
          showStatus("cc-app-goal-status", "Could not dismiss goal: " + String((err && err.message) || err), true);
        }
      });
      actions.appendChild(dismissBtn);
      row.appendChild(actions);
      listBox.appendChild(row);
    });
  };

  async function loadAppGoalConciergeLive() {
    const listBox = $("cc-app-goal-saved-list");
    if (!listBox) return null;
    try {
      const data = await fetchJson("/api/apps/goals");
      renderSavedAppGoals(data);
      return data;
    } catch (err) {
      showStatus("cc-app-goal-status", "Could not load saved app goals: " + String((err && err.message) || err), true);
      return null;
    }
  }

  const appGoalForm = $("cc-app-goal-form");
  if (appGoalForm) {
    appGoalForm.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const inp = $("cc-app-goal-input");
      const req = inp ? String(inp.value || "").trim() : "";
      if (!req) {
        showStatus("cc-app-goal-status", "Type an app, game, or task first (for example: edit a video or VLC).", true);
        return;
      }
      showStatus("cc-app-goal-status", "Checking hardware fit and planning " + req + "...", false);
      try {
        const plan = await fetchJson("/api/apps/goal-plan", {
          method: "POST",
          body: JSON.stringify({ request: req, save: true }),
        });
        renderAppGoalPlan(plan);
        showStatus("cc-app-goal-status", String((plan && plan.handoff_prompt) || "Plan ready."), false);
        await loadAppGoalConciergeLive();
      } catch (err) {
        showStatus("cc-app-goal-status", "Could not plan goal: " + String((err && err.message) || err), true);
      }
    });
  }

  // Local Model Lifecycle & Zero-Loss Knowledge Transfer (ADR 0147, pure DOM, lazy)
  const renderModelLifecycleFit = (data) => {
    const box = $("cc-ml-fit-box");
    const tierBadge = $("cc-ml-tier-badge");
    if (!box) return;
    box.textContent = "";
    const rec = data && data.recommendation ? data.recommendation : null;
    if (!rec) {
      box.appendChild(el("p", "cc-empty", "Model fit details unavailable."));
      return;
    }
    if (tierBadge) {
      tierBadge.textContent = String(rec.tier_label || rec.tier || "ready");
    }
    const card = el("div", "cc-item");
    const head = el("div", "cc-item-head");
    head.appendChild(el("strong", "", "Recommended: " + String(rec.recommended_model || "local")));
    head.appendChild(
      el(
        "span",
        "badge",
        String(rec.reserved_for_user_gb != null ? rec.reserved_for_user_gb : "?") + " GB RAM reserved"
      )
    );
    card.appendChild(head);
    if (rec.why_it_fits) {
      card.appendChild(el("p", "cc-meta", String(rec.why_it_fits)));
    }
    const hw = rec.hardware || {};
    card.appendChild(
      el(
        "p",
        "cc-meta",
        "Host: " +
          String(hw.ram_gb != null ? hw.ram_gb : "?") +
          " GB RAM · " +
          String(hw.cores != null ? hw.cores : "?") +
          " cores · " +
          String(hw.free_disk_gb != null ? hw.free_disk_gb : "?") +
          " GB free disk · Glitch-free guarantee active"
      )
    );
    box.appendChild(card);
  };

  const renderModelKnowledgeBundles = (bundles) => {
    const listBox = $("cc-ml-bundles-list");
    const vBadge = $("cc-ml-verified-badge");
    if (!listBox) return;
    listBox.textContent = "";
    const items = Array.isArray(bundles) ? bundles : [];
    if (!items.length) {
      listBox.appendChild(el("p", "cc-empty", "No knowledge transfer bundles exported yet."));
      if (vBadge) vBadge.hidden = true;
      return;
    }
    if (vBadge) {
      const topValid = Boolean(items[0] && items[0].valid);
      vBadge.hidden = false;
      vBadge.textContent = topValid ? "SHA-256 VERIFIED" : "VERIFY FAILED";
      vBadge.className = topValid ? "badge ok" : "badge off";
    }
    items.slice(0, 5).forEach((b) => {
      const row = el("div", "cc-item");
      const head = el("div", "cc-item-head");
      head.appendChild(el("strong", "", String(b.bundle_id || "bundle")));
      head.appendChild(
        el("span", b.valid ? "badge ok" : "badge off", b.valid ? "SHA-256 VERIFIED" : "TAMPERED")
      );
      row.appendChild(head);
      const digestShort = String(b.digest_sha256 || "").slice(0, 16);
      row.appendChild(
        el(
          "p",
          "cc-meta",
          String(b.item_count || 0) +
            " safe item(s) · secrets excluded · sha256:" +
            digestShort +
            "..."
        )
      );
      listBox.appendChild(row);
    });
  };

  const renderModelSwapPlan = (plan) => {
    const box = $("cc-ml-swap-plan-box");
    if (!box) return;
    box.textContent = "";
    if (!plan || !plan.ok) {
      box.appendChild(el("p", "cc-empty", String((plan && plan.message) || "Could not build swap plan.")));
      return;
    }
    const card = el("div", "cc-item");
    const head = el("div", "cc-item-head");
    head.appendChild(el("strong", "", "Preview-only swap plan: " + String(plan.target_model || "")));
    head.appendChild(
      el("span", plan.fits_comfortably ? "badge ok" : "badge", plan.fits_comfortably ? "Fits comfortably" : "Tight fit")
    );
    card.appendChild(head);
    if (plan.summary) {
      card.appendChild(el("p", "cc-meta", String(plan.summary)));
    }
    const steps = Array.isArray(plan.steps) ? plan.steps : [];
    if (steps.length) {
      const list = el("div", "cc-ml-steps");
      steps.forEach((step) => {
        const row = el("div", "cc-ml-step");
        row.appendChild(el("strong", "", String(step.step || "") + ". " + String(step.title || "") + " — "));
        row.appendChild(el("span", "", String(step.detail || "")));
        list.appendChild(row);
      });
      card.appendChild(list);
    }
    const targetModel = String(plan.target_model || "");
    if (targetModel) {
      const actRow = el("div", "cc-actions-row");
      const swapBtn = el("button", "glass-bar-submit", "Confirm & Swap Model");
      swapBtn.type = "button";
      swapBtn.id = "cc-ml-execute-swap-btn";
      swapBtn.addEventListener("click", async () => {
        try {
          const token = await requestInteractiveConfirmation({
            action: "model_swap",
            target: targetModel,
            title: "Confirm Local AI Model Swap",
            summary: "Export & SHA-256 verify your local knowledge bundle, then swap local AI to " + targetModel + ".",
          });
          if (!token) return;
          swapBtn.disabled = true;
          showStatus("cc-ml-status", "Exporting verified knowledge bundle and swapping to " + targetModel + "...", false);
          const res = await fetchJson("/api/model/swap-execute", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ target_model: targetModel, confirm_token: token }),
          });
          showStatus("cc-ml-status", String((res && res.message) || "Model swap finished."), !(res && res.ok));
          await loadModelLifecycleLive();
        } catch (err) {
          showStatus("cc-ml-status", "Model swap failed: " + String((err && err.message) || err), true);
        } finally {
          swapBtn.disabled = false;
        }
      });
      actRow.appendChild(swapBtn);
      card.appendChild(actRow);
    }
    box.appendChild(card);
  };

  async function loadModelLifecycleLive() {
    const box = $("cc-ml-fit-box");
    if (!box) return null;
    try {
      const data = await fetchJson("/api/model/lifecycle");
      renderModelLifecycleFit(data);
      renderModelKnowledgeBundles(data && data.bundles);
      return data;
    } catch (err) {
      showStatus("cc-ml-status", "Could not load model lifecycle status: " + String((err && err.message) || err), true);
      return null;
    }
  }

  const mlExportBtn = $("cc-ml-export-bundle-btn");
  if (mlExportBtn) {
    mlExportBtn.addEventListener("click", async () => {
      mlExportBtn.disabled = true;
      showStatus("cc-ml-status", "Exporting and SHA-256 verifying local knowledge bundle...", false);
      try {
        const res = await fetchJson("/api/model/knowledge-bundle", {
          method: "POST",
          body: JSON.stringify({}),
        });
        const ver = await fetchJson("/api/model/knowledge-bundle/verify", {
          method: "POST",
          body: JSON.stringify({ bundle_id: String((res && res.bundle_id) || "") }),
        });
        const vBadge = $("cc-ml-verified-badge");
        if (vBadge) {
          vBadge.hidden = false;
          vBadge.textContent = ver && ver.valid ? "SHA-256 VERIFIED" : "VERIFY FAILED";
          vBadge.className = ver && ver.valid ? "badge ok" : "badge off";
        }
        showStatus("cc-ml-status", String((ver && ver.message) || (res && res.message) || "Knowledge bundle exported."), !(ver && ver.valid));
        await loadModelLifecycleLive();
      } catch (err) {
        showStatus("cc-ml-status", "Could not export bundle: " + String((err && err.message) || err), true);
      } finally {
        mlExportBtn.disabled = false;
      }
    });
  }

  const mlPlanBtn = $("cc-ml-plan-swap-btn");
  if (mlPlanBtn) {
    mlPlanBtn.addEventListener("click", async () => {
      const sel = $("cc-ml-target-select");
      const target = sel ? String(sel.value || "").trim() : "qwen2.5:3b";
      mlPlanBtn.disabled = true;
      showStatus("cc-ml-status", "Building preview-only swap plan for " + target + "...", false);
      try {
        const plan = await fetchJson("/api/model/swap-plan", {
          method: "POST",
          body: JSON.stringify({ target_model: target, save: true }),
        });
        renderModelSwapPlan(plan);
        showStatus("cc-ml-status", String((plan && plan.summary) || "Preview-only swap plan ready."), false);
      } catch (err) {
        showStatus("cc-ml-status", "Could not build swap plan: " + String((err && err.message) || err), true);
      } finally {
        mlPlanBtn.disabled = false;
      }
    });
  }

  // Optional Old-OS Migration Assistant (ADR 0148, pure DOM, lazy)
  const renderOldOsMigrationStatus = (data) => {
    const summaryEl = $("cc-mig-summary");
    const badgeEl = $("cc-mig-optional-badge");
    const listBox = $("cc-mig-sources-list");
    if (summaryEl && data && data.summary) {
      summaryEl.textContent = String(data.summary);
    }
    if (badgeEl) {
      if (data && data.skipped) {
        badgeEl.textContent = "Skipped (re-open anytime)";
        badgeEl.className = "badge off";
      } else {
        badgeEl.textContent = "Optional — skip anytime";
        badgeEl.className = "badge ok";
      }
    }
    if (!listBox) return;
    listBox.textContent = "";
    const sources = data && Array.isArray(data.sources) ? data.sources : [];
    if (!sources.length) {
      listBox.appendChild(el("p", "cc-empty", "No old-OS drives detected right now. Start fresh, or enter a folder path below to preview."));
      return;
    }
    sources.forEach((src) => {
      const row = el("div", "cc-mig-source-row");
      const info = el("div", "cc-mig-source-info");
      info.appendChild(el("strong", "", String(src.label || src.os_type || "Drive")));
      const cats = Array.isArray(src.available_categories) && src.available_categories.length
        ? src.available_categories.join(", ")
        : "No standard folders";
      info.appendChild(el("div", "cc-meta", String(src.source_root || "") + " • " + cats));
      row.appendChild(info);
      const useBtn = el("button", "mini-btn", "Use path");
      useBtn.type = "button";
      useBtn.addEventListener("click", () => {
        const inp = $("cc-mig-source-input");
        if (inp) inp.value = String(src.source_root || "");
      });
      row.appendChild(useBtn);
      listBox.appendChild(row);
    });
  };

  const renderOldOsMigrationPreview = (plan) => {
    const box = $("cc-mig-preview-box");
    if (!box) return;
    box.textContent = "";
    if (!plan || !plan.ok) {
      box.appendChild(el("p", "cc-empty", String((plan && plan.message) || "Could not build import preview.")));
      return;
    }
    const card = el("div", "cc-mig-preview-card");
    const head = el("div", "cc-section-head");
    head.appendChild(el("strong", "", String(plan.os_type || "Old OS") + " — Preview Only"));
    head.appendChild(el("span", "badge ok", String(plan.total_safe_files || 0) + " safe • " + String(plan.excluded_secret_count || 0) + " secrets excluded"));
    card.appendChild(head);
    card.appendChild(el("p", "cc-meta", String(plan.summary || "")));
    card.appendChild(el("p", "cc-meta", "Destination: " + String(plan.dest_folder || "") + " • Free disk: " + String(plan.free_disk_mb || 0) + " MB (" + (plan.disk_ok ? "Space OK" : "Low disk space") + ")"));
    if (plan.rollback_note) {
      card.appendChild(el("p", "cc-meta", String(plan.rollback_note)));
    }
    const planId = String(plan.plan_id || "");
    const safeCount = Number(plan.total_safe_files || 0);
    if (planId && safeCount > 0) {
      const actRow = el("div", "cc-actions-row");
      const impBtn = el("button", "glass-bar-submit", "Import these files");
      impBtn.type = "button";
      impBtn.id = "cc-mig-execute-btn";
      impBtn.addEventListener("click", async () => {
        try {
          const token = await requestInteractiveConfirmation({
            action: "old_os_migration_import",
            target: planId,
            title: "Confirm Old-OS File Import",
            summary:
              "Copy " +
              String(safeCount) +
              " safe file(s) from " +
              String(plan.os_type || "Old OS") +
              " into " +
              String(plan.dest_folder || "your SiOS home") +
              " (read-only on source, 1-click undoable).",
          });
          if (!token) return;
          impBtn.disabled = true;
          showStatus("cc-mig-status", "Copying safe files safely (read-only on old drive)...", false);
          const res = await fetchJson("/api/migration/execute", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ plan_id: planId, confirm_token: token }),
          });
          showStatus("cc-mig-status", String((res && res.summary) || (res && res.message) || "Import finished."), !(res && res.ok));
          if (res && res.ok && res.undo_id) {
            const undoBtn = el("button", "mini-btn", "1-Click Undo Import");
            undoBtn.type = "button";
            undoBtn.id = "cc-mig-undo-btn";
            undoBtn.addEventListener("click", async () => {
              undoBtn.disabled = true;
              try {
                const uRes = await fetchJson("/api/migration/undo", {
                  method: "POST",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({ undo_id: String(res.undo_id) }),
                });
                showStatus("cc-mig-status", String((uRes && uRes.message) || "Import undone."), !(uRes && uRes.ok));
                await loadOldOsMigrationLive();
              } catch (uErr) {
                showStatus("cc-mig-status", "Undo failed: " + String((uErr && uErr.message) || uErr), true);
              } finally {
                undoBtn.disabled = false;
              }
            });
            actRow.appendChild(undoBtn);
          }
          await loadOldOsMigrationLive();
          if (typeof loadImportLive === "function") {
            try {
              await loadImportLive();
            } catch (_e) {}
          }
        } catch (err) {
          showStatus("cc-mig-status", "Import failed: " + String((err && err.message) || err), true);
        } finally {
          impBtn.disabled = false;
        }
      });
      actRow.appendChild(impBtn);
      card.appendChild(actRow);
    }
    box.appendChild(card);
  };

  async function loadOldOsMigrationLive() {
    const card = $("cc-old-os-migration-card");
    if (!card) return null;
    try {
      const data = await fetchJson("/api/migration/status");
      renderOldOsMigrationStatus(data);
      return data;
    } catch (err) {
      showStatus("cc-mig-status", "Could not load migration status: " + String((err && err.message) || err), true);
      return null;
    }
  }

  const migPreviewBtn = $("cc-mig-preview-btn");
  if (migPreviewBtn) {
    migPreviewBtn.addEventListener("click", async () => {
      const inp = $("cc-mig-source-input");
      const srcPath = inp ? inp.value.trim() : "";
      if (!srcPath) {
        showStatus("cc-mig-status", "Enter a folder or drive path to preview (or click Skip for now).", true);
        return;
      }
      migPreviewBtn.disabled = true;
      showStatus("cc-mig-status", "Scanning safely (read-only, excluding secrets and cookies)...", false);
      try {
        const plan = await fetchJson("/api/migration/plan", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ source_root: srcPath, save: true }),
        });
        renderOldOsMigrationPreview(plan);
        showStatus("cc-mig-status", String(plan.summary || "Preview ready."), !plan.ok);
        await loadOldOsMigrationLive();
      } catch (err) {
        showStatus("cc-mig-status", "Preview failed: " + String((err && err.message) || err), true);
      } finally {
        migPreviewBtn.disabled = false;
      }
    });
  }

  const migSkipBtn = $("cc-mig-skip-btn");
  if (migSkipBtn) {
    migSkipBtn.addEventListener("click", async () => {
      migSkipBtn.disabled = true;
      try {
        const res = await fetchJson("/api/migration/skip", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        showStatus("cc-mig-status", String((res && res.message) || "Skipped optional old-OS import."), false);
        await loadOldOsMigrationLive();
      } catch (err) {
        showStatus("cc-mig-status", "Could not skip right now: " + String((err && err.message) || err), true);
      } finally {
        migSkipBtn.disabled = false;
      }
    });
  }

  // --- Boot-Safety Sentinel & Verifiable Self-Improvement Audit Ledger (ADR 0150, lazy pure-DOM) ---
  const renderSentinelPillars = (data) => {
    const badge = $("cc-sentinel-verdict-badge");
    const summary = $("cc-sentinel-summary");
    const box = $("cc-sentinel-pillars");
    if (badge) {
      badge.textContent = String((data && data.verdict_label) || "READY").toUpperCase();
      badge.className = "badge " + (data && data.verdict === "all_safe" ? "cc-badge-ok" : "cc-badge-warn");
    }
    if (summary && data && data.summary) {
      summary.textContent = String(data.summary) + (data.duration_ms != null ? " (" + String(data.duration_ms) + " ms)" : "");
    }
    if (!box) return;
    const pillars = (data && Array.isArray(data.pillars)) ? data.pillars : [];
    if (!pillars.length) {
      const p = document.createElement("p");
      p.className = "cc-empty";
      p.textContent = "No safety pillars reported.";
      box.replaceChildren(p);
      return;
    }
    const frag = document.createDocumentFragment();
    pillars.forEach((pl) => {
      const row = document.createElement("div");
      row.className = "cc-sentinel-pillar-row";
      const left = document.createElement("div");
      left.className = "cc-sentinel-pillar-info";
      const title = document.createElement("strong");
      title.textContent = String(pl.title || pl.id || "Pillar");
      const desc = document.createElement("div");
      desc.className = "cc-meta";
      desc.textContent = String(pl.summary || "");
      left.appendChild(title);
      left.appendChild(desc);
      const st = document.createElement("span");
      st.className = "badge " + (pl.status === "safe" ? "cc-badge-ok" : "cc-badge-warn");
      st.textContent = String(pl.status || "check").toUpperCase();
      row.appendChild(left);
      row.appendChild(st);
      frag.appendChild(row);
    });
    box.replaceChildren(frag);
  };

  const renderSentinelLedger = (ledgerData) => {
    const chainBadge = $("cc-sentinel-chain-badge");
    const listBox = $("cc-sentinel-ledger-list");
    const ver = (ledgerData && ledgerData.verification) || {};
    if (chainBadge) {
      chainBadge.textContent = String(ver.status_label || (ver.valid === false ? "TAMPER DETECTED" : "CHAIN VERIFIED"));
      chainBadge.className = "badge " + (ver.valid === false ? "cc-badge-warn" : "cc-badge-ok");
    }
    if (!listBox) return;
    const entries = (ledgerData && Array.isArray(ledgerData.entries)) ? ledgerData.entries : [];
    if (!entries.length) {
      const p = document.createElement("p");
      p.className = "cc-empty";
      p.textContent = "No self-improvement cycles recorded yet — chain anchor intact.";
      listBox.replaceChildren(p);
      return;
    }
    const frag = document.createDocumentFragment();
    entries.slice(0, 6).forEach((entry) => {
      const row = document.createElement("div");
      row.className = "cc-sentinel-ledger-row";
      const head = document.createElement("div");
      head.className = "cc-sentinel-ledger-head";
      const title = document.createElement("strong");
      title.textContent = String(entry.title || entry.entry_id || "Cycle");
      const out = document.createElement("span");
      out.className = "badge " + (entry.outcome === "applied" ? "cc-badge-ok" : "cc-badge-warn");
      out.textContent = String(entry.outcome || "recorded").toUpperCase();
      head.appendChild(title);
      head.appendChild(out);
      const meta = document.createElement("div");
      meta.className = "cc-meta";
      const hashShort = String(entry.entry_hash || "").slice(0, 12);
      meta.textContent = String(entry.measure || entry.observe || "") + (hashShort ? " · SHA-256 " + hashShort : "");
      row.appendChild(head);
      row.appendChild(meta);
      frag.appendChild(row);
    });
    listBox.replaceChildren(frag);
  };

  async function loadBootSafetySentinelLive() {
    const box = $("cc-sentinel-pillars");
    if (!box) return null;
    try {
      const [statusData, ledgerData] = await Promise.all([
        fetchJson("/api/sentinel/status"),
        fetchJson("/api/sentinel/ledger"),
      ]);
      renderSentinelPillars(statusData);
      renderSentinelLedger(ledgerData);
      return { status: statusData, ledger: ledgerData };
    } catch (err) {
      renderError(box, "Boot-Safety Sentinel unavailable", err);
      return null;
    }
  }

  const sentinelCheckBtn = $("cc-sentinel-check-btn");
  if (sentinelCheckBtn) {
    sentinelCheckBtn.addEventListener("click", async () => {
      sentinelCheckBtn.disabled = true;
      try {
        const res = await loadBootSafetySentinelLive();
        if (res && res.status) {
          showStatus("cc-sentinel-status-msg", String(res.status.verdict_label || "Check complete") + ": " + String(res.status.summary || ""), res.status.verdict === "attention_needed");
        }
      } catch (err) {
        showStatus("cc-sentinel-status-msg", "Safety check failed: " + String((err && err.message) || err), true);
      } finally {
        sentinelCheckBtn.disabled = false;
      }
    });
  }

  const sentinelVerifyBtn = $("cc-sentinel-verify-btn");
  if (sentinelVerifyBtn) {
    sentinelVerifyBtn.addEventListener("click", async () => {
      sentinelVerifyBtn.disabled = true;
      try {
        const ver = await fetchJson("/api/sentinel/verify-ledger", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        const chainBadge = $("cc-sentinel-chain-badge");
        if (chainBadge) {
          chainBadge.textContent = String((ver && ver.status_label) || (ver && ver.valid ? "CHAIN VERIFIED" : "TAMPER DETECTED"));
          chainBadge.className = "badge " + (ver && ver.valid ? "cc-badge-ok" : "cc-badge-warn");
        }
        showStatus("cc-sentinel-status-msg", String((ver && ver.message) || "Ledger verified."), !(ver && ver.valid));
      } catch (err) {
        showStatus("cc-sentinel-status-msg", "Ledger verification failed: " + String((err && err.message) || err), true);
      } finally {
        sentinelVerifyBtn.disabled = false;
      }
    });
  }

  window.__siosControlCenter = { open: () => setOpen(true), close: () => setOpen(false), openPalette, closePalette, openUndoLastPreview, closeUndoLastModal, runHardwarePreflightCheck, switchBridgeMode, planOpenAnythingTarget, loadLivingContinuityLive, loadOfflineCatchupPlanLive, loadWeeklyPrivacyReceiptLive, loadBootSafetySentinelLive, loadAppGoalConciergeLive, loadModelLifecycleLive, loadOldOsMigrationLive, setTab, openTab, refreshAll, refreshActiveTab: refreshAll, refreshHeaderProfiles: loadHeaderProfiles, requestConfirmation: requestInteractiveConfirmation, renderPlanCard, previewPlanRequest };
  if (Array.isArray(window.__siosEarlyCcQueue) && window.__siosEarlyCcQueue.length) {
    const queued = window.__siosEarlyCcQueue.splice(0);
    queued.forEach((ev) => {
      if (ev && ev.type === "toggle") setOpen(!isOpen);
      else if (ev && ev.type === "tab" && ev.tab) setTab(ev.tab);
    });
  }

  // ---------- Contacts & Sending Files (ADR 0194, lazy user-triggered) ----------
  function setContactsStatus(msg, isErr) {
    setBoxStatus("cc-contacts-status-msg", String(msg || ""), Boolean(isErr));
  }

  function renderContacts(list) {
    const box = $("cc-contacts-list");
    if (!box) return;
    while (box.firstChild) box.removeChild(box.firstChild);
    const items = Array.isArray(list) ? list : [];
    if (!items.length) {
      const empty = document.createElement("p");
      empty.className = "cc-empty";
      empty.textContent = "No contacts yet. Add one above, or say 'add Alex as a contact, email alex@example.com'.";
      box.appendChild(empty);
      return;
    }
    items.forEach((c) => {
      const row = document.createElement("div");
      row.className = "cc-item-row";
      const main = document.createElement("div");
      main.className = "cc-item-main";
      const title = document.createElement("strong");
      title.textContent = String((c && c.name) || "");
      main.appendChild(title);
      const meta = document.createElement("span");
      const bits = [];
      if (c && c.email) bits.push(String(c.email));
      if (c && c.device && c.device.host) bits.push("nearby device " + String(c.device.host));
      meta.textContent = bits.join(" · ") || "no email or device yet";
      main.appendChild(meta);
      row.appendChild(main);
      box.appendChild(row);
    });
  }

  async function contactsRequest(body) {
    return fetchJson("/api/contacts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  }

  const contactsLoadBtn = $("cc-contacts-load-btn");
  if (contactsLoadBtn) {
    contactsLoadBtn.addEventListener("click", async () => {
      try {
        const res = await contactsRequest({ action: "list" });
        renderContacts(res && res.contacts);
        setContactsStatus(String((res && res.message) || "Contacts loaded."), !(res && res.ok));
      } catch (err) {
        setContactsStatus("Could not load contacts: " + String((err && err.message) || err), true);
      }
    });
  }

  const contactsSaveBtn = $("cc-contacts-save-btn");
  if (contactsSaveBtn) {
    contactsSaveBtn.addEventListener("click", async () => {
      const nameEl = $("cc-contacts-name-input");
      const emailEl = $("cc-contacts-email-input");
      const devEl = $("cc-contacts-device-input");
      try {
        const res = await contactsRequest({
          action: "save",
          name: nameEl ? String(nameEl.value || "").trim() : "",
          email: emailEl ? String(emailEl.value || "").trim() : "",
          device_host: devEl ? String(devEl.value || "").trim() : "",
        });
        setContactsStatus(String((res && res.message) || ""), !(res && res.ok));
        if (res && res.ok) renderContacts(res.contacts);
      } catch (err) {
        setContactsStatus("Could not save contact: " + String((err && err.message) || err), true);
      }
    });
  }

  let contactsDiscoveryOn = false;
  let contactsInboxOn = false;

  function syncContactsFlags(res) {
    if (!res) return;
    if (typeof res.discovery_enabled === "boolean") contactsDiscoveryOn = res.discovery_enabled;
    if (typeof res.inbox_enabled === "boolean") contactsInboxOn = res.inbox_enabled;
  }

  const contactsRemoveBtn = $("cc-contacts-remove-btn");
  if (contactsRemoveBtn) {
    contactsRemoveBtn.addEventListener("click", async () => {
      const nameEl = $("cc-contacts-name-input");
      try {
        const res = await contactsRequest({ action: "remove", name: nameEl ? String(nameEl.value || "").trim() : "" });
        syncContactsFlags(res);
        setContactsStatus(String((res && res.message) || ""), !(res && res.ok));
        if (res && res.ok) renderContacts(res.contacts);
      } catch (err) {
        setContactsStatus("Could not remove contact: " + String((err && err.message) || err), true);
      }
    });
  }

  const contactsPairBtn = $("cc-contacts-pair-code-btn");
  if (contactsPairBtn) {
    contactsPairBtn.addEventListener("click", async () => {
      const nameEl = $("cc-contacts-name-input");
      const box = $("cc-contacts-pairing-box");
      const qr = $("cc-contacts-pairing-qr");
      try {
        const res = await contactsRequest({ action: "start_pairing", name: nameEl ? String(nameEl.value || "").trim() : "" });
        syncContactsFlags(res);
        setContactsStatus(String((res && res.message) || ""), !(res && res.ok));
        if (box && res && res.ok) {
          box.textContent = "Pairing code: " + String(res.code || "") + " · Key: " + String(res.fingerprint || "").slice(0, 12);
          box.hidden = false;
        }
        if (qr && res && res.qr_svg_b64) {
          qr.src = "data:image/svg+xml;base64," + String(res.qr_svg_b64);
          qr.hidden = false;
        }
      } catch (err) {
        setContactsStatus("Could not start pairing: " + String((err && err.message) || err), true);
      }
    });
  }

  const contactsDiscBtn = $("cc-contacts-discovery-btn");
  if (contactsDiscBtn) {
    contactsDiscBtn.addEventListener("click", async () => {
      try {
        const res = await contactsRequest({ action: "discovery_toggle", enabled: !contactsDiscoveryOn });
        syncContactsFlags(res);
        setContactsStatus(String((res && res.message) || ""), !(res && res.ok));
      } catch (err) {
        setContactsStatus("Could not toggle discovery: " + String((err && err.message) || err), true);
      }
    });
  }

  const contactsInboxBtn = $("cc-contacts-inbox-btn");
  if (contactsInboxBtn) {
    contactsInboxBtn.addEventListener("click", async () => {
      try {
        const res = await contactsRequest({ action: "inbox_toggle", enabled: !contactsInboxOn });
        syncContactsFlags(res);
        setContactsStatus(String((res && res.message) || ""), !(res && res.ok));
      } catch (err) {
        setContactsStatus("Could not toggle receiving: " + String((err && err.message) || err), true);
      }
    });
  }
})();
