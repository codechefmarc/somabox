# SomaBox — plan

## Hardware
- Raspberry Pi 3B, wired Ethernet (AirPlay 2 timing needs it)
- FiiO E10K USB DAC now (fixed-level output; volume is done by the stereo)
- 3.5" IPS SPI panel (to buy), single clicky rotary encoder (to buy)
- 3D-printed enclosure, walnut front panel

## Decisions
- SomaFM primary, AirPlay 2 secondary (shairport-sync + nqptp + mpv)
- SomaFM data from the public channels.json endpoints (official API retired)
- Channel logos only — no per-track artwork
- Soft standby: stop services, blank screen
- Dwell-to-commit scrubbing: old stream plays until the new station settles
- Menu model: turn to highlight, press to open/select, hold to go back

## Phases
1. Audio/streaming bench bring-up  ✅
2. Display/screen integration  ← current (HDMI stand-in, 480x320 target)
3. Input (encoder/button) logic
4. State machine/logic implementation
5. System optimisation (watchdog, persistence, installer)
6. Enclosure construction
