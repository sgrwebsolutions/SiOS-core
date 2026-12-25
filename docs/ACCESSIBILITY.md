# Accessibility

Breath evolved stays the visual base.

- Screen reader labels are set on the glass UI controls. Orca reads the AT-SPI tree.
- Large text and high contrast are settings. High contrast uses black and white while keeping the same layout.
- Reduced motion disables transitions.
- Keyboard focus stays on buttons, so a switch device that sends Enter or Space can operate them.
- Slow or impaired speech can use a longer endpointing window (1500 ms).
- Spoken replies are written as captions.
- Atkinson Hyperlegible is the dyslexia-friendly font option.

The automated audit walks the AT-SPI tree on Xvfb and fails if an interactive control has no name.
