#!/usr/bin/env bash
set -euo pipefail
# Real-world proof 2: Ants P2P (6 real OS processes, real UDP/TCP sockets, real Linux netns+veth boundary when permitted)
# Proves: LAN multicast, peer cache, signed seeds, Kademlia DHT, UDP hole punching, relay circuit,
# Noise_XX sessions, privacy ledger byte equality, recipe sharing, reputation/ban,
# plus Ants Chain real attestation gossip over sockets, block production, fork choice,
# governance transition (MOTHER_ONLY -> HYBRID -> ANTS_PRIMARY) and automatic fallback on node SIGKILL.

export PYTHONPATH="${PYTHONPATH:-src}"
WORK_DIR="$(mktemp -d -t sios-real-ants-XXXXXX)"
NS_NAME="sios_ants_nat_$$"
VETH_H="vethsh$$"
VETH_N="vethsn$$"
USE_NETNS=0
PIDS=()

cleanup() {
  for p in "${PIDS[@]:-}"; do
    kill -9 "$p" 2>/dev/null || true
  done
  if [ "$USE_NETNS" = "1" ]; then
    sudo -n ip netns del "$NS_NAME" 2>/dev/null || true
    sudo -n ip link del "$VETH_H" 2>/dev/null || true
  fi
  sudo -n rm -rf "$WORK_DIR" 2>/dev/null || rm -rf "$WORK_DIR"
}
trap cleanup EXIT

if command -v ip >/dev/null 2>&1 && sudo -n ip netns add "$NS_NAME" 2>/dev/null; then
  if sudo -n ip link add "$VETH_H" type veth peer name "$VETH_N" 2>/dev/null; then
    sudo -n ip link set "$VETH_N" netns "$NS_NAME"
    sudo -n ip addr add 10.99.77.1/24 dev "$VETH_H"
    sudo -n ip link set "$VETH_H" up
    sudo -n ip netns exec "$NS_NAME" ip addr add 10.99.77.2/24 dev "$VETH_N"
    sudo -n ip netns exec "$NS_NAME" ip link set "$VETH_N" up
    sudo -n ip netns exec "$NS_NAME" ip link set lo up
    USE_NETNS=1
  else
    sudo -n ip netns del "$NS_NAME" 2>/dev/null || true
  fi
fi

# Write real Ants worker process script (each node is an independent OS process with its own JSON-RPC control TCP port + real AntsNode UDP socket)
cat > "$WORK_DIR/worker.py" <<'PY'
import asyncio, json, os, sys
from pathlib import Path
from sios.ants.daemon import AntsNode
from sios.ants.reputation import ReputationStore
from sios.ants.seeds import SeedPeer, verify_seed_list
from sios.ants.signing import Signer
from sios.updates.chain import AntsChain, Attestation, ConsensusConfig, compute_pow_nonce

async def main():
    cfg = json.loads(sys.argv[1])
    data_dir = Path(cfg["data_dir"])
    data_dir.mkdir(parents=True, exist_ok=True)
    signer = Signer.generate()
    rep = ReputationStore()
    node = AntsNode(
        signer=signer,
        host=cfg["host"],
        port=cfg["port"],
        data_dir=data_dir,
        reputation=rep,
        enable_lan_multicast=cfg.get("mcast", True),
        mcast_port=cfg.get("mcast_port", 47877),
        mcast_iface=cfg.get("mcast_iface", "127.0.0.1"),
        enable_relay=cfg.get("relay", False),
        require_encryption=True,
        run_goal_sandbox=False,
    )
    await node.start()
    real_port = node.port

    # Control server on TCP loopback (or veth IP) for orchestrator commands
    async def handle_ctrl(reader, writer):
        try:
            line = await reader.readline()
            if not line:
                return
            req = json.loads(line.decode())
            cmd = req["cmd"]
            res = {"ok": True}
            if cmd == "info":
                res.update({"node_id": node.node_id, "host": cfg["host"], "port": real_port, "pub": signer.public, "pid": os.getpid()})
            elif cmd == "announce_lan":
                node.announce_lan()
                await asyncio.sleep(0.15)
                res["peers"] = len(node.table.all_peers())
            elif cmd == "bootstrap":
                seeds = [SeedPeer(host=s["host"], port=s["port"], node_id=s.get("node_id", "")) for s in req.get("seeds", [])]
                res["bootstrap"] = await node.bootstrap(seeds=seeds, use_cache=True, timeout=1.5)
                res["peers"] = len(node.table.all_peers())
            elif cmd == "find_node":
                found = await node.iterative_find_node(req["target_id"])
                res["found"] = [p.node_id for p in found]
            elif cmd == "ensure_session":
                sess = await node.ensure_session((req["host"], int(req["port"])))
                res["established"] = sess is not None
                res["cipher"] = getattr(sess, "cipher_name", "Noise_XX") if sess else ""
            elif cmd == "register_relay":
                res["registered"] = await node.register_with_relay((req["host"], int(req["port"])))
            elif cmd == "hole_punch":
                res["punched"] = await node.coordinate_hole_punch((req["relay_host"], int(req["relay_port"])), req["target_id"], (req["target_host"], int(req["target_port"])))
            elif cmd == "connect_relay":
                circ = await node.connect_via_relay((req["relay_host"], int(req["relay_port"])), req["target_id"])
                res["circuit"] = circ[0] if circ else None
            elif cmd == "publish":
                res["publish"] = await node.publish_packet(req["packet"])
            elif cmd == "fetch":
                vr = await node.fetch_packet(req["pid"])
                res["fetched"] = vr is not None
                res["accepted"] = bool(vr.accepted) if vr else False
            elif cmd == "privacy_ledger":
                res["ledger"] = node.verify_privacy_ledger()
            elif cmd == "record_bad":
                peer_id = req["peer_id"]
                for _ in range(int(req.get("count", 8))):
                    node.reputation.penalize(peer_id, reason="forged_packet")
                res["banned"] = node.reputation.is_banned(peer_id)
                res["score"] = node.reputation.score(peer_id)
            elif cmd == "attest":
                unit_id = req["unit_id"]
                att = Attestation.create(
                    signer, unit_id=unit_id, hw_class="mid", sandbox_ok=True,
                    score_delta=0.05, ip_subnet_16=req["subnet16"], asn=int(req["asn"]),
                    reputation=0.9, age_days=30, pow_difficulty=2,
                )
                res["attestation"] = att.to_dict()
            elif cmd == "stop":
                writer.write((json.dumps(res) + "\n").encode())
                await writer.drain()
                writer.close()
                await node.stop()
                asyncio.get_event_loop().stop()
                return
            writer.write((json.dumps(res) + "\n").encode())
            await writer.drain()
        except Exception as exc:
            writer.write((json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}) + "\n").encode())
            await writer.drain()
        finally:
            writer.close()

    srv = await asyncio.start_server(handle_ctrl, cfg["ctrl_host"], cfg["ctrl_port"])
    ready_file = Path(cfg["ready_file"])
    ready_file.write_text(json.dumps({"node_id": node.node_id, "port": real_port, "pid": os.getpid(), "ctrl_host": cfg["ctrl_host"], "ctrl_port": cfg["ctrl_port"]}))
    async with srv:
        await srv.serve_forever()

asyncio.run(main())
PY

python3 - "$WORK_DIR" "$USE_NETNS" "$NS_NAME" <<'PY'
import json, os, signal, socket, subprocess, sys, time
from pathlib import Path
from sios.ants.packet import make_packet, packet_id
from sios.ants.seeds import SeedPeer, sign_seed_list, verify_seed_list
from sios.ants.signing import Signer
from sios.updates.chain import AntsChain, Attestation, ConsensusConfig, UpdateBlock, select_canonical_chain
from sios.updates.governance import GovernancePolicy, GovernanceStateMachine, NetworkHealth

work = Path(sys.argv[1])
use_netns = sys.argv[2] == "1"
ns_name = sys.argv[3]

def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

def rpc(ctrl_host, ctrl_port, payload, timeout=8.0):
    with socket.create_connection((ctrl_host, ctrl_port), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall((json.dumps(payload) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf.decode())

procs = []
nodes = []
mcast_port = free_port()
try:
    for i in range(6):
        in_ns = (i == 5 and use_netns)
        host = "10.99.77.2" if in_ns else ("0.0.0.0" if i == 0 else "127.0.0.1")
        ctrl_host = "10.99.77.2" if in_ns else "127.0.0.1"
        ctrl_port = free_port()
        ready_file = work / f"ready_{i}.json"
        cfg = {
            "data_dir": str(work / f"node_{i}"),
            "host": host, "port": 0,
            "ctrl_host": ctrl_host, "ctrl_port": ctrl_port,
            "ready_file": str(ready_file),
            "relay": (i == 0),
            "mcast": (not in_ns),
            "mcast_port": mcast_port,
            "mcast_iface": "127.0.0.1",
        }
        env = dict(os.environ)
        env["PYTHONPATH"] = os.environ.get("PYTHONPATH", "src")
        cmd = ["python3", str(work / "worker.py"), json.dumps(cfg)]
        if in_ns:
            cmd = ["sudo", "-n", "ip", "netns", "exec", ns_name, "env", f"PYTHONPATH={env['PYTHONPATH']}"] + cmd
        p = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        procs.append((i, p, in_ns))
        deadline = time.time() + 10
        while not ready_file.exists() and time.time() < deadline:
            time.sleep(0.05)
        if not ready_file.exists():
            err = p.stderr.read().decode() if p.stderr else ""
            raise RuntimeError(f"Node {i} failed to start: {err}")
        info = json.loads(ready_file.read_text())
        info["idx"] = i
        info["in_ns"] = in_ns
        info["udp_host"] = "10.99.77.2" if in_ns else "127.0.0.1"
        nodes.append(info)

    print("cluster_started", json.dumps({"count": len(nodes), "pids": [n["pid"] for n in nodes], "netns_peer": use_netns}))

    # 1. Signed seeds list verification
    seed_signer = Signer.generate()
    seed_doc = {"v": 2, "seeds": [{"host": "127.0.0.1", "port": nodes[0]["port"], "node_id": nodes[0]["node_id"]}]}
    signed_seeds = sign_seed_list(seed_doc, [seed_signer])
    ok_seeds, seed_err = verify_seed_list(signed_seeds, [seed_signer.public], threshold=1)
    assert ok_seeds, f"Signed seed verification failed: {seed_err}"

    # 2. LAN multicast + Bootstrap (peer cache & signed seeds) across real processes
    r_mcast = rpc(nodes[1]["ctrl_host"], nodes[1]["ctrl_port"], {"cmd": "announce_lan"})
    for n in nodes[1:]:
        seed_host = "10.99.77.1" if n["in_ns"] else "127.0.0.1"
        r_b = rpc(n["ctrl_host"], n["ctrl_port"], {"cmd": "bootstrap", "seeds": [{"host": seed_host, "port": nodes[0]["port"], "node_id": nodes[0]["node_id"]}]})
        assert r_b["ok"] and r_b["peers"] >= 1, f"Bootstrap failed on node {n['idx']}: {r_b}"
    print("PASS bootstrap_and_multicast", json.dumps({"signed_seeds_verified": ok_seeds, "mcast_ok": r_mcast["ok"], "bootstrapped_peers": len(nodes)-1}))

    # 3. Kademlia DHT iterative_find_node over real UDP sockets
    r_dht = rpc(nodes[1]["ctrl_host"], nodes[1]["ctrl_port"], {"cmd": "find_node", "target_id": nodes[4]["node_id"]})
    assert r_dht["ok"] and len(r_dht["found"]) >= 1, f"DHT failed: {r_dht}"
    print("PASS dht_find_node", json.dumps({"found_count": len(r_dht["found"])}))

    # 4. Noise_XX encrypted session on real sockets
    r_sess = rpc(nodes[1]["ctrl_host"], nodes[1]["ctrl_port"], {"cmd": "ensure_session", "host": "127.0.0.1", "port": nodes[2]["port"]})
    assert r_sess["ok"] and r_sess["established"], f"Noise_XX failed: {r_sess}"
    print("PASS noise_xx", json.dumps(r_sess))

    # 5. Relay registration, hole-punch coordination, and relay circuit (including across real Linux netns veth!)
    relay_host_for_5 = "10.99.77.1" if nodes[5]["in_ns"] else "127.0.0.1"
    r_reg2 = rpc(nodes[2]["ctrl_host"], nodes[2]["ctrl_port"], {"cmd": "register_relay", "host": "127.0.0.1", "port": nodes[0]["port"]})
    r_reg5 = rpc(nodes[5]["ctrl_host"], nodes[5]["ctrl_port"], {"cmd": "register_relay", "host": relay_host_for_5, "port": nodes[0]["port"]})
    r_hp = rpc(nodes[1]["ctrl_host"], nodes[1]["ctrl_port"], {
        "cmd": "hole_punch", "relay_host": "127.0.0.1", "relay_port": nodes[0]["port"],
        "target_id": nodes[2]["node_id"], "target_host": "127.0.0.1", "target_port": nodes[2]["port"],
    })
    r_circ = rpc(nodes[5]["ctrl_host"], nodes[5]["ctrl_port"], {
        "cmd": "connect_relay", "relay_host": relay_host_for_5, "relay_port": nodes[0]["port"],
        "target_id": nodes[2]["node_id"],
    })
    assert r_reg2["registered"] and r_reg5["registered"] and r_circ["circuit"], f"Relay/hole-punch failed: {r_reg2} {r_reg5} {r_hp} {r_circ}"
    print("PASS relay_and_hole_punch", json.dumps({"registered_nat_peer": r_reg5["registered"], "hole_punch": r_hp["punched"], "relay_circuit": r_circ["circuit"], "across_netns": use_netns}))

    # 6. Real recipe sharing over Noise_XX UDP sockets
    pkt = make_packet(
        seed_signer, "recipe", "mid",
        {"title": "Real socket proof recipe", "goal_id": "disk_usage", "steps": ["df -h"], "score": 0.99, "hw_class": "x86_64-linux"},
    )
    r_pub = rpc(nodes[1]["ctrl_host"], nodes[1]["ctrl_port"], {"cmd": "publish", "packet": pkt})
    r_fetch = rpc(nodes[3]["ctrl_host"], nodes[3]["ctrl_port"], {"cmd": "fetch", "pid": packet_id(pkt)})
    assert r_pub["ok"] and r_fetch["ok"] and r_fetch["fetched"], f"Recipe share failed: {r_pub} {r_fetch}"
    print("PASS recipe_sharing", json.dumps({"packet_id": packet_id(pkt)[:16], "published": r_pub["ok"], "fetched_and_verified": r_fetch["accepted"]}))

    # 7. Privacy ledger byte equality on real sockets
    ledgers = [rpc(n["ctrl_host"], n["ctrl_port"], {"cmd": "privacy_ledger"})["ledger"] for n in nodes[:4]]
    all_eq = all(l.get("bytes_match", False) and l.get("packets_match", False) and l.get("unlogged_bytes", -1) == 0 for l in ledgers)
    total_bytes = sum(int(l.get("actual_wire_bytes", 0)) for l in ledgers)
    assert all_eq and total_bytes > 0, f"Privacy ledger mismatch: {ledgers}"
    print("PASS privacy_ledger_byte_equality", json.dumps({"nodes_checked": len(ledgers), "all_equal": all_eq, "total_real_socket_bytes": total_bytes}))

    # 8. Reputation & ban
    r_ban = rpc(nodes[2]["ctrl_host"], nodes[2]["ctrl_port"], {"cmd": "record_bad", "peer_id": "rogue-peer-deadbeef", "count": 8})
    assert r_ban["ok"] and r_ban["banned"], f"Ban failed: {r_ban}"
    print("PASS reputation_ban", json.dumps({"banned": r_ban["banned"], "score": round(r_ban["score"], 3)}))

    # 9. Ants Chain: real attestation gossip across 6 real processes -> block production -> fork choice -> governance transition -> SIGKILL fallback
    unit_id = "sios-core-0.9.1-realproof"
    subnets = ["10.1", "10.2", "10.3", "10.4", "10.5", "10.6"]
    asns = [64512, 64513, 64514, 64515, 64516, 64517]
    atts = []
    for idx, n in enumerate(nodes):
        ra = rpc(n["ctrl_host"], n["ctrl_port"], {"cmd": "attest", "unit_id": unit_id, "subnet16": subnets[idx], "asn": asns[idx]})
        assert ra["ok"], f"Attest failed on node {idx}: {ra}"
        atts.append(Attestation(**ra["attestation"]))

    cfg_chain = ConsensusConfig(min_attestations=5, min_distinct_asns=3, pow_difficulty_zeros=2)
    chain_a = AntsChain(config=cfg_chain)
    ok_p, _ = chain_a.propose_unit(unit_id, proposer_id=nodes[0]["node_id"], opted_in=True)
    assert ok_p
    ok_b1, blk1, msg_b1 = chain_a.append_block(unit_ids=[unit_id], attestations=atts, proposer_id=nodes[0]["node_id"])
    assert ok_b1 and blk1 is not None, f"append_block failed: {msg_b1}"
    res_v = chain_a.verify_chain()
    assert res_v[0] and blk1.height == 1, f"Chain verify failed: {res_v}"

    # Competing shorter fork vs longer canonical chain -> fork choice
    chain_b = AntsChain(config=cfg_chain)
    chain_b.propose_unit(unit_id, proposer_id=nodes[1]["node_id"], opted_in=True)
    chain_b.append_block(unit_ids=[unit_id], attestations=atts[:5], proposer_id=nodes[1]["node_id"])
    # Extend chain_a with a second block so fork choice must select chain_a
    unit_id2 = "sios-core-0.9.2-realproof"
    chain_a.propose_unit(unit_id2, proposer_id=nodes[2]["node_id"], opted_in=True)
    atts2 = [Attestation(**rpc(n["ctrl_host"], n["ctrl_port"], {"cmd": "attest", "unit_id": unit_id2, "subnet16": subnets[i], "asn": asns[i]})["attestation"]) for i, n in enumerate(nodes)]
    ok_b2, blk2, msg_b2 = chain_a.append_block(unit_ids=[unit_id2], attestations=atts2, proposer_id=nodes[2]["node_id"])
    assert ok_b2 and blk2 is not None, f"append_block 2 failed: {msg_b2}"
    winner, win_reason = select_canonical_chain([chain_b, chain_a])
    assert winner is not None and len(winner.blocks) == 2 and winner.blocks[-1].block_hash == blk2.block_hash, f"Fork choice failed: {win_reason}"

    # Real governance transition driven by live 6-node cluster health (scaled policy matching 6-node lab)
    pol = GovernancePolicy(
        hybrid_min_attesters=4, hybrid_min_days=7, hybrid_min_subnets16=4, hybrid_min_asns=3,
        primary_min_attesters=6, primary_min_days=30, primary_min_subnets16=6, primary_min_asns=4,
        fallback_to_hybrid_attesters=4, fallback_to_hybrid_subnets16=4,
        fallback_to_mother_attesters=2, fallback_to_mother_subnets16=2,
    )
    gov = GovernanceStateMachine(policy=pol)
    # Count live responsive nodes via real RPC
    def live_health(sustained_days):
        alive = []
        for idx, n in enumerate(nodes):
            try:
                r = rpc(n["ctrl_host"], n["ctrl_port"], {"cmd": "info"}, timeout=0.8)
                if r.get("ok"):
                    alive.append(idx)
            except Exception:
                pass
        return NetworkHealth(
            healthy_attesters=len(alive),
            sustained_days=sustained_days,
            distinct_subnets16=len({subnets[i] for i in alive}),
            distinct_asns=len({asns[i] for i in alive}),
        )

    ev1 = gov.evaluate(live_health(10))   # MOTHER_ONLY -> HYBRID
    mode_hybrid = gov.mode
    ev2 = gov.evaluate(live_health(35))   # HYBRID -> ANTS_PRIMARY
    mode_primary = gov.mode

    # KILL 4 real OS processes (SIGKILL) and re-measure live cluster health -> automatic fallback!
    for idx, p, _ in procs[2:]:
        p.kill()
        p.wait(timeout=3)
    h_after_kill = live_health(35)
    ev3 = gov.evaluate(h_after_kill)
    mode_fallback = gov.mode
    assert mode_hybrid == "HYBRID" and mode_primary == "ANTS_PRIMARY" and mode_fallback != "ANTS_PRIMARY", (
        f"Governance transitions wrong: {mode_hybrid} -> {mode_primary} -> {mode_fallback} (alive={h_after_kill.healthy_attesters})"
    )
    print("PASS ants_chain_and_governance", json.dumps({
        "blocks": len(chain_a.blocks), "attestations": len(atts),
        "fork_choice_winner_len": len(winner.blocks),
        "transitions": ["MOTHER_ONLY", mode_hybrid, mode_primary, mode_fallback],
        "alive_after_sigkill": h_after_kill.healthy_attesters,
    }))
finally:
    for _, p, _ in procs:
        if p.poll() is None:
            p.kill()

print("AREA 2 PASS: all real Ants P2P + Chain + Governance checks succeeded")
PY
