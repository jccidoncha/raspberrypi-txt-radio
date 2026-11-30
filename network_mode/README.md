# Network Mode (NMP-1) - vendored from MTP-Protocol-NM

- Source: https://github.com/sofiavaleero/MTP-Protocol-NM
- Revision: `c77ce6959531351560f9ad25df1831b20b7e6d04` ("v1", 2026-11-23)
- Upstream author: esm2001 (Sofia Valeero) - the Network Mode implementation
  shared by all MTP teams.

`main.py`, `nmp.py`, `radio.py`, `test_nmp.py` and `README-upstream.md` are
verbatim copies of that revision. Upstream ships no LICENSE. Basis for
integrating it here: the code is the implementation shared by all MTP teams
for this practice, and team C's owner (Juan Carlos Cidoncha) confirmed in his
own WhatsApp message of 2026-11-30 that the team may use it and adapt it
("implementa su codigo en el nuestro"). That confirmation is recorded in the
team conversation; this file only documents it.

Team C adaptations do NOT live in this directory: PCB pins, the GO/STOP
button and the USB flow are in `../nm_mode.py` and `../usb_autorun.py`. Do
not edit the files here; bump the vendored revision as a whole instead.

The pin table in README-upstream.md still lists the old team defaults
(GPIO22/17); on the team C PCB the adapter runs it with CE=BCM25,
CSN=spidev0.0 and STOP on BCM20 (see ../network-mode.md).

Run the upstream host tests from the repo root:
`python3 -m unittest discover -s network_mode` (also wired into CI through
tests/test_nm_upstream.py).
