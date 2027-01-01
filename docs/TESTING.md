# Testing SiOS 0.2.5 beta

Thank you for trying SiOS. This is an early beta. Please read the safety notes first.

For a short overview, see [Is SiOS safe?](IS_IT_SAFE.md).

## Before you start

- **Back up your files first.** SiOS changes disk partitions when you install it. A mistake, a power cut, or a bug could cost you data.
- Use a spare PC, an old laptop, or a virtual machine if you can. Do not test on the only computer that holds things you cannot lose.
- SiOS runs on normal 64-bit PCs (Intel/AMD), including older Intel Macs. It does not run on Apple Silicon (M-series) Macs.
- SiOS has mostly been tested in virtual machines. Real hardware feedback is exactly what we need.

## 1. Download the USB maker

From the [SiOS 0.2.5 beta release](https://github.com/sgrwebsolutions/SiOS-core/releases/tag/v0.2.5-beta), download the USB maker for your computer:

- Windows: `sios-usb-maker-windows-amd64.exe`
- macOS (Intel): `sios-usb-maker-macos-intel`
- Linux: `sios-usb-maker-linux-amd64` (or `sios-usb-maker-linux-arm64`)

The USB maker automatically downloads the latest SiOS beta image, currently 0.2.5 beta (about 1.2 GB), from the official GitHub release and checks it against that release's `SHA256SUMS`. If you already downloaded `sios-0.2.5-beta-amd64.iso`, you can choose that local file instead; the maker checks it the same way. Checking files needs an internet connection.

Optional: check your downloads yourself using `SHA256SUMS` from the same release:

- Windows (PowerShell): `Get-FileHash .\sios-usb-maker-windows-amd64.exe -Algorithm SHA256`
- macOS / Linux: `shasum -a 256 sios-usb-maker-linux-amd64`, or download all files and run `sha256sum -c SHA256SUMS`

The result must match the line for that file in `SHA256SUMS`. If it does not match, download again and do not use the file.

**Known limit:** release signing keys have not been created yet, so the downloads are not signed. A matching checksum shows that the image matches the official release, but it is not a digital signature. Until signing begins, automatic self-updates from the SiOS "mother" repository stay off in this beta.

## 2. Make the USB stick

You need a USB stick of 4 GB or more. **Everything on the stick will be erased.**

- **Windows**: open `sios-usb-maker-windows-amd64.exe`.
- **macOS (Intel)** (in the download folder):
  `chmod +x sios-usb-maker-macos-intel && ./sios-usb-maker-macos-intel`
- **Linux** (in the download folder):
  `chmod +x sios-usb-maker-linux-amd64 && ./sios-usb-maker-linux-amd64`

The maker opens a small page in your browser. Pick your USB stick (only removable USB drives are shown) and click **Make SiOS USB**. It downloads and checks the image, and shows **Beta build — checked against the official release checksum (not yet signed)**. Then it asks for permission, writes the stick, and reads it back to check it. If the checksum is missing or does not match, it stops without writing.

Windows SmartScreen and macOS Gatekeeper may warn that the app is from an unidentified developer, because the apps are not code-signed yet.

You can also write the ISO with another tool such as balenaEtcher or Rufus (DD mode), or `dd` on Linux/macOS. Double-check the target drive.

## 3. Boot from the USB stick

1. Plug the stick into the PC you want to test and restart it.
2. Open the boot menu (often F12, F11, F10, Esc, or Option on Intel Macs) and choose the USB stick.
3. SiOS asks **one question**:
   - **Install alongside your current OS**: SiOS shrinks your current system to make room and keeps it. After install, the boot menu shows only **SiOS** and **Your old OS**.
   - **Replace everything with SiOS only**: the whole disk is erased and only SiOS is installed.
4. If you are not sure, and you have a backup, "alongside" is the safer choice. If BitLocker or Windows Fast Startup is on, SiOS stops and tells you what to do instead of touching the disk.

## 4. Things to try

- Answer the first-boot questions (language, voice, mic consent, "Let SiOS install and set up apps for me", local or connected mode, Ants).
- **Talk naturally (Conversation Mode):** Tap the mic button once and speak normally across multiple turns — no need to click between turns. Say "bye", "thanks", or "stop" (or tap the mic again, or stay quiet for 45 s) to end the session.
- **Act first, offer undo:** Try everyday actions ("open Downloads", "volume 60%", "open portable-clock.exe", "undo" / "rewind my last change"). Reversible actions run right away with zero popups and let you say "undo" anytime. Only genuinely risky actions (like permanent deletion or rebooting) ask a plain yes/no question you can answer by voice or text.
- **Correct yourself:** say "set volume to 50", then "actually make it 30%". Ask SiOS to list files and say "open it", "the second one", or "the other one". Short corrections also work in French and Russian, and the desktop and browser view share the recent conversation.
- Say "pick up where I left off" after doing a few things.
- Say "I wanna use the pc manually" to switch to a normal desktop, and switch back.
- Restart and check that SiOS (and your old OS, if you chose alongside) still boots.

## Real-Mic & Speaker Tips (Jarvis Mode)

- **Headset vs. laptop speakers**: A USB or Bluetooth headset gives the cleanest hands-free experience and fastest barge-in, because SiOS never has to separate your voice from speaker playback. Plugging in a headset switches your mic automatically.
- **Using laptop speakers**: PipeWire WebRTC echo cancellation is enabled by default on the ISO so SiOS does not interrupt itself. Keep speakers at a normal listening volume (avoid max volume right next to the mic) so you can interrupt mid-sentence cleanly.
- **If SiOS says it can't hear you**: Move closer to the mic, check that no hardware mute key is active, or pick another input.
- **Check Control Center**: Open **Control Center → Models & Voice** to see plain-language status for **Echo cancel** (On / Fallback / Off), **Mic** (which input was picked), and **Last levels** (Good / Very quiet / Clipping / Noisy room).

## Web shell conversation (Upgrade 116)

- Open the SiOS page, tap **Mic** next to **Go**, and allow the microphone when the browser asks. The line under the bar should say **In conversation — listening**.
- Say two or three things in a row without clicking again, for example "open downloads" and then "turn the volume up". Each answer should come back and listening should continue.
- Talk while SiOS is answering: the reply should stop.
- Say "bye" to end. Start again and tap **Mic** to end. Start again and stay quiet for about 45 seconds: it should end by itself.
- Block the microphone in the browser's site settings and tap **Mic**: you should see a plain message and typing should still work.

## Turn-taking polish (Upgrade 117)

- Start a conversation and say "set volume to 50". While SiOS is still answering, say "actually make it 30%". Both should be handled, in that order, and the volume should end at 30%.
- Start a conversation and stay silent for a couple of seconds before speaking normally: no "I can't hear you well" message should appear. With a muted microphone, the message should still appear after about 6 seconds.
- In the web shell, hold **Mic** (or Space) in hold-to-talk mode and release it immediately, before the recording indicator appears. Recording should not stay on.
- Automated check: `python3 tests/bench/turn_taking_bench_u117.py` and `python3 -m unittest tests.test_turn_taking_u117`.

## 5. Ants (off by default)

Ants is the optional peer-to-peer network where computers share tested improvements. It is **off by default** and never turns itself on.

- See the current level: `sios ants level`
- Only receive improvements: `sios ants level receive`
- Receive and share tested improvements: `sios ants level full`
- Turn it off again: `sios ants level off`

See [ANTS.md](ANTS.md) for details.

## 6. Send a field report

A field report describes your hardware and what worked, so problems on real PCs can be fixed. It is scrubbed of personal details and is **never sent automatically**. You decide whether to share it.

```bash
sios field-report            # show the scrubbed report
sios field-report --save     # save it to a USB stick or ~/Documents
```

Please look through the report before sharing, then post it in the forum thread or GitHub issue where you found SiOS, together with what you tried and what went wrong.

Thank you for helping test SiOS.

## Conversational corrections and context (Upgrade 118 / ADR 0192)

```bash
python3 tests/bench/corrections_context_bench_u118.py
SIOS_HOME=$(mktemp -d) SIOS_LLM=mock SIOS_COMFORT=off SIOS_ROOT=$PWD PYTHONPATH=src:tests python3 -m unittest tests.test_conversation_corrections_u118
```

The bench was frozen before implementation (sha256 `80eb21057c7163fb365570cde022ca393accd75f266f1278c2f0ce4489d9ccfd`). It uses a fake audio runner, so host volume is not changed, and needs no microphone or speech engine. `test_headless_chrome_files_tab_across_viewports` now waits for headless Chrome and its helper processes to exit and tolerates late profile writes during cleanup.

## Conversation context hardening (Upgrade 119 / ADR 0193)

```bash
python3 tests/bench/context_hardening_bench_u119.py
SIOS_HOME=$(mktemp -d) SIOS_LLM=mock SIOS_COMFORT=off SIOS_ROOT=$PWD PYTHONPATH=src:tests python3 -m unittest tests.test_context_hardening_u119
```

The bench was frozen before implementation (sha256 `30e27f6e4f8089332c137f6fa3f1f719f935af4768afc970f1e02486160e8879`). It uses a fake audio runner, needs no microphone or speech engine, starts a second process to check that context is shared, and never assumes a file listing order. The QEMU ISO proof includes `u119_context_hardening_ok`.

## Send files to people (Upgrade 121 / ADR 0194)

```bash
python3 tests/bench/send_to_people_bench_u121.py
SIOS_HOME=$(mktemp -d) SIOS_LLM=mock SIOS_COMFORT=off SIOS_ROOT=$PWD PYTHONPATH=src:tests python3 -m unittest tests.test_send_to_people_u121
```

The bench was frozen before implementation (sha256 `ed9235546260401d643c4228ab9368194b9a7b8b210360948f0346c509484008`); before implementation it passed 2/24. Mail apps and nearby devices are fakes injected through `set_mail_launcher` and `set_device_sender`, so no real mail client, external network or speech engine is needed; share links are fetched over loopback only. The QEMU ISO proof includes `u121_send_to_people_ok`.


## Encrypted nearby file transfer (Upgrade 122 / ADR 0195)

```bash
python3 tests/bench/nearby_transfer_bench_u122.py
SIOS_HOME=$(mktemp -d) SIOS_LLM=mock SIOS_COMFORT=off SIOS_ROOT=$PWD PYTHONPATH=src:tests python3 -m unittest tests.test_nearby_transfer_u122
```

The bench was frozen before implementation (sha256 `bf7411574653e5c1ff4784ed0b5c07a47c68965d0c546af2a1d7a756eb13c56d`); before implementation it passed 1/20. All TLS, pairing, discovery and persistent-service tests run strictly on loopback (`127.0.0.1`) with no external network or speech engines. The QEMU ISO proof includes `u122_nearby_transfer_ok`.

## Open Anything reliability (Upgrade 123 / ADR 0196)

```bash
python3 tests/bench/open_anything_bench_u123.py
```

The bench was frozen before implementation (sha256 `d23acc3e24ee9cb602941963c44bb8cfce29520b526a0f2014adccdde6ee2f76`); before implementation it passed 24/38. Fixtures are small synthetic files generated at run time (no committed binaries). Launches, installs and Wine use the simulated opener system (`SIOS_OPEN=simulate`), so no real Wine, network or display is needed; low disk is simulated by patching `shutil.disk_usage` in the bench process. The QEMU ISO proof includes `u123_open_anything_ok`.

## Real Wine proof and real offline detection (Upgrade 124 / ADR 0197)

```bash
python3 tests/bench/open_anything_bench_u124.py
SIOS_HOME=$(mktemp -d) SIOS_LLM=mock SIOS_COMFORT=off SIOS_ROOT=$PWD PYTHONPATH=src:tests python3 -m unittest tests.test_u124_real_wine_and_offline
```

The bench v2 was frozen before implementation (sha256 `20a425e1a5d2ac63af723e609129a3e375d612f0cd6a5c75fa4f61b8122d2128`); before implementation it passed 2/15. It verifies meaning-based natural wording for the Wine-missing + installs-off reply and exercises real offline detection with dependency-injected probes (NetworkManager states, `/proc/net/route`, Local vs Connected mode, cache TTL, and <= 300 ms latency bound). The untouched U123 bench (`d23acc3e24ee9cb602941963c44bb8cfce29520b526a0f2014adccdde6ee2f76`) scores 37/38 because its wording test required literal `"?"` and `"yes"`. The QEMU ISO proof includes `u124_real_offline_ok` and `u124_real_wine_ok`, compiling tiny x86-64 Windows console and GUI `.exe` binaries at test time with `mingw-w64` (never committed) and running them plus pinned-SHA-256 `jq` 1.7.1 through real `Opener(system=RealSystem())` inside the installed VM.

## Lightweight Wine spaces (Upgrade 125 / ADR 0198)

```bash
python3 tests/bench/wine_spaces_bench_u125.py
SIOS_HOME=$(mktemp -d) SIOS_LLM=mock SIOS_COMFORT=off SIOS_ROOT=$PWD PYTHONPATH=src:tests python3 -m unittest tests.test_wine_spaces_u125
```

The bench was frozen before implementation (sha256 `5fd1197669bcc5bf9d612b85cf9b1d162c048673e2eb6351b0d5181024e187f9`); before implementation it passed 1/21 and after implementation 21/21. Real Wine measurements run on the host under Xvfb and inside the QEMU-installed ISO (`u125_wine_spaces_ok`), measuring per-app unique disk usage, CoW mode, first/second launch times, and undo cleanup.

## Weak-PC responsiveness (Upgrade 128 / ADR 0200)

```bash
PYTHONPATH=src python3 tests/bench/weak_pc_bench_u128.py --out host.json
python3 tools/e2e/qemu_weak_pc_bench_u128.py --iso path/to/sios.iso --disk /tmp/u128/installed.qcow2 --boots 2 --out vm.json
python3 -m unittest tests.test_weak_pc_u128
```

The QEMU proof also runs a u128 probe: the idle nearby service exits, core
preview exports stay available without being imported by the nearby service,
and the summon file watch is present.

The Wine part of the QEMU proof waits for temporary guest CPU pressure to settle
(up to 120 s) if the background add-on download was deferred by the comfort
budget, then retries the normal background preparation with all safety checks
intact. Under TCG, the opener can return before Wine has printed its output or
shown a window. The proof therefore waits up to 120 s for the console output and
up to 120 s for the GUI window. Both are still required for the proof to pass.
