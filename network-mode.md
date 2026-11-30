# Network Mode (NMP-1) on the team PCB

Network Mode distributes one small file to every node over broadcast (no pairing,
no acks). The implementation is the one shared by all teams,
[sofiavaleero/MTP-Protocol-NM](https://github.com/sofiavaleero/MTP-Protocol-NM),
vendored verbatim in [network_mode/](network_mode) at commit `c77ce69` ("v1",
2026-11-23); see network_mode/README.md for provenance and attribution.
`nm_mode.py` is the team C adaptation layer (PCB pins, GO/STOP button, USB flow)
and `deploy/install-nm.sh` adds its radio dependency (`pyrf24`, SPIDEV backend)
to the repo venv. Quick Mode (CSTP-24) is untouched; the stick decides the mode.

## Use

- Put an empty `nm.flag` file at the root of the USB stick. Without it the Pi
  behaves exactly as before (Quick Mode).
- **TX node**: also put one `.txt` (max **858 bytes**, the NMP-1 limit; larger
  files are rejected instead of silently truncated). Insert the stick: NM
  starts with GO automatically and rebroadcasts until STOP.
- **RX node(s)**: stick with `nm.flag` and no root `.txt`. The received file is
  staged on the SD and copied to `<stick>/received/` only when **complete**
  (upstream saves nothing on an incomplete STOP; the round then reports an
  error instead of a partial file).
- **STOP**: press the PCB button (BCM20). The white LED means "running, press
  to STOP". Green = round finished; red = error (details in
  `journalctl -u pt-radio`). A SIGTERM (service stop) also triggers the
  upstream STOP-and-save path.
- Radio power: `NM_PA=min|low|high|max` in `/etc/pt-radio.env` (default `low`,
  choose per module/antenna).

## PCB mapping vs upstream defaults

| Signal | This PCB | Upstream README default |
| --- | --- | --- |
| nRF24 CE | BCM25 (CLI `--ce 25`) | GPIO22 (old team pins) |
| nRF24 CSN | spidev0.0 (BCM8, `--csn 0`) | spidev0.0 |
| GO | automatic on start (`--go`) | Enter key |
| STOP | button BCM20 | Ctrl+C |

SPI, IRQ and the rest of the wiring match hardware.md; NM does not use the IRQ
line (its 2 ms slots are timed in software).

## Install

    sudo sh deploy/install-nm.sh   # pip-installs pyrf24 into the repo venv; needs network, run once

## Not yet validated on hardware

Host tests cover the adapter logic only. On the boards the team still has to
check: 2 ms slot timing and backoff under SPI/OS latency on the Pi Zero, the
3-Pi chain with a node cut and restored, the ~500 byte competition file
reaching all nodes within the 5 minute window, the physical STOP button, and
the chosen `NM_PA` level.
