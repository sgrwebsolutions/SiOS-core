# ADR 0006: Installer is dry-run first and asks one question

## Status

Accepted

## Context

Installation is the first experience. It must work from a USB created
on Windows, macOS, or Linux, and it must not surprise the user with
disk jargon.

## Decision

Ship a simulated installer that detects disks and OSes, asks one
question (alongside or replace), and prints a plan. Dry-run is the
default. Real disk writes stay unimplemented and refused until a live
ISO exists. The later boot menu shows only `SiOS` and, for dual-boot,
`Your old OS`.

## Consequences

- The concept is testable now without risking the development machine.
- The real ISO path is documented: Debian live-build, GRUB, first boot.
