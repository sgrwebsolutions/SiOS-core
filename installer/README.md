# SiOS installer (concept)

This folder holds the simulated installer. It detects disks and operating
systems, asks one question, and prints a plan.

It does **not** partition disks in this skeleton.

```bash
./installer/dry-run.sh --choice dual-boot
./installer/dry-run.sh --choice replace
```

See [docs/INSTALLER.md](../docs/INSTALLER.md) for the path to a real USB ISO.
