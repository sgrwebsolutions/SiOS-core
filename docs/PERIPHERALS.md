# Everyday peripherals

SiOS handles everyday devices from chat or voice. It extends hardware autopilot (ADR 0038): missing drivers stay there; using the device is `sios.hw_autopilot.peripherals`.

## What you can say

| Action | English | French | Russian |
| --- | --- | --- | --- |
| Headphones | connect my headphones | connecte mon casque | подключи мои наушники |
| Print preview | print preview notes.txt | aperçu avant impression notes.txt | предпросмотр печати notes.txt |
| Displays | mirror the displays | dupliquer l'écran | — |
| Battery | battery status | niveau de batterie | сколько заряда |
| Phone photos | copy my photos from the phone | copier mes photos | скопируй мои фото |
| Mic | test my mic | tester le micro | проверь микрофон |

If two headphones are found, SiOS asks which one. If Bluetooth hardware is missing, it points to driver repair instead of stopping.

## Proof

```bash
python3 tools/peripherals_proof.py
```

Real on this box: CUPS + `ippeveprinter`, udisks2 + loop device, UPower, Xvfb + xrandr query, SANE device listing, PulseAudio microphone listing.

Mocked, because the hardware is absent: Bluetooth pairing and audio profiles, a second monitor layout, laptop battery percentage, MTP phone photos.

Xvfb accepts RandR queries but rejects scaling transforms. SiOS saves the scale preference and says scaling is unavailable.

Autorun files on a removable drive are recorded and never executed.
