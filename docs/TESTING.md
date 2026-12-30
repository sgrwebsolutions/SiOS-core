# Testing SiOS 0.2 beta

Thank you for trying SiOS. This is an early beta. Please read the safety notes first.

## Before you start

- **Back up your files first.** SiOS changes disk partitions when you install it. A mistake, a power cut, or a bug could cost you data.
- Use a spare PC, an old laptop, or a virtual machine if you can. Do not test on the only computer that holds things you cannot lose.
- SiOS runs on normal 64-bit PCs (Intel/AMD), including older Intel Macs. It does not run on Apple Silicon (M-series) Macs.
- SiOS has mostly been tested in virtual machines. Real hardware feedback is exactly what we need.

## 1. Download and check the files

From the [SiOS 0.2 beta release](https://github.com/sgrwebsolutions/SiOS-core/releases/tag/v0.2.0-beta), download:

- `sios-0.2.0-beta-amd64.iso` (the SiOS installer image, about 1.2 GB)
- `SHA256SUMS`
- The USB maker for your computer:
  - Windows: `sios-usb-maker-windows-amd64.exe`
  - macOS (Intel): `sios-usb-maker-macos-intel`
  - Linux: `sios-usb-maker-linux-amd64` (or `sios-usb-maker-linux-arm64`)

Check the download before you use it:

- Windows (PowerShell): `Get-FileHash .\sios-0.2.0-beta-amd64.iso -Algorithm SHA256`
- macOS / Linux: `shasum -a 256 sios-0.2.0-beta-amd64.iso` or `sha256sum -c SHA256SUMS`

The result must match the line for that file in `SHA256SUMS`. If it does not match, download again and do not use the file.

**Known limit:** release signing keys have not been created yet, so the downloads are not signed. Checking the SHA-256 yourself is the way to confirm you got the right file. For the same reason, automatic self-updates from the SiOS "mother" repository stay off in this beta.

## 2. Make the USB stick

You need a USB stick of 4 GB or more. **Everything on the stick will be erased.**

Because the beta is not signed yet, the USB maker refuses to write it unless you allow unsigned images explicitly. Only do this after the SHA-256 check above passed.

- **Windows** (PowerShell, in the download folder):
  `.\sios-usb-maker-windows-amd64.exe --allow-unsigned-dev --iso .\sios-0.2.0-beta-amd64.iso`
- **macOS (Intel)**:
  `chmod +x sios-usb-maker-macos-intel && ./sios-usb-maker-macos-intel --allow-unsigned-dev --iso ./sios-0.2.0-beta-amd64.iso`
- **Linux**:
  `chmod +x sios-usb-maker-linux-amd64 && ./sios-usb-maker-linux-amd64 --allow-unsigned-dev --iso ./sios-0.2.0-beta-amd64.iso`

The maker opens a small page in your browser. Pick your USB stick (only removable USB drives are shown) and click **Make SiOS USB**. It asks for permission, writes the stick, and reads it back to check it.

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

- Answer the first-boot questions (language, voice, local or connected mode, Ants).
- In the glass bar, type what you want, for example "what do you want to do today?" style requests: "how much RAM do I have?", "find the file notes", "organize my Downloads by type".
- Try voice if you have a microphone.
- Open a file, including a Windows `.exe`, and see if SiOS can run it.
- Change something, then say "undo" or try Rewind.
- Say "pick up where I left off" after doing a few things.
- Say "I wanna use the pc manually" to switch to a normal desktop, and switch back.
- Restart and check that SiOS (and your old OS, if you chose alongside) still boots.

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
