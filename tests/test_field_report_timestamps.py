from __future__ import annotations

import unittest

from sios.core.field_kit import render_field_report_markdown, scrub_field_report, scrub_text


class FieldReportTimestampTests(unittest.TestCase):
    def test_iso8601_timestamps_survive(self) -> None:
        for timestamp in (
            "2026-12-30T21:17:03Z",
            "2026-12-30T21:17:03",
            "2026-12-30T21:17:03.12Z",
            "2026-12-30T21:17:03.123456+00:00",
            "2026-12-30T21:17:03,123-05:00",
            "2026-12-30T21:17:03+0100",
            "2026-12-30 21:17:03",
            "2026-12-30t21:17:03z",
        ):
            with self.subTest(timestamp=timestamp):
                text = f'{{"checked_at": "{timestamp}"}}'
                self.assertEqual(scrub_text(text), text)
                report = scrub_field_report({"checked_at": timestamp})
                self.assertIn(timestamp, render_field_report_markdown(report))

    def test_ip_addresses_are_still_redacted_near_timestamps(self) -> None:
        timestamp = "2026-12-30T21:17:03.123Z"
        for address in (
            "192.168.42.77",
            "10.0.0.1",
            "2001:0db8:0000:0000:0000:ff00:0042:8329",
            "2001:db8:85a3::8a2e:370:7334",
            "2001:db8::1",
            "fd12:3456::78",
            "fe80::1",
            "::1",
            "::ffff:192.0.2.1",
        ):
            with self.subTest(address=address):
                self.assertEqual(scrub_text(address), "[REDACTED_IP]")
                text = f"{timestamp} from {address}, then {timestamp}"
                self.assertEqual(
                    scrub_text(text),
                    f"{timestamp} from [REDACTED_IP], then {timestamp}",
                )

    def test_invalid_dates_do_not_exempt_address_like_text(self) -> None:
        self.assertEqual(
            scrub_text("2026-13-40T12:34:56Z"),
            "2026-13-40T[REDACTED_IP]Z",
        )
        # Timestamps must not shield IPv6 addresses or other private identifiers.
        self.assertEqual(
            scrub_text("2026-12-30T21:17:03Z hostname=alex-pc"),
            "2026-12-30T21:17:03Z hostname=[REDACTED_HOSTNAME]",
        )


if __name__ == "__main__":
    unittest.main()
