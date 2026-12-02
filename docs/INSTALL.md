# Installing sdr-cmts

*[Version française : INSTALL.fr.md](INSTALL.fr.md)*

Two ways: the Debian package (Debian 12 or newer, Ubuntu 24.04 or newer), or the sources (any
Linux with Python 3.11+, UHD and a C compiler). Both need the same hardware and the same care with
the cabling: read the warning at the top of the README and its wiring first. Closed coax only. EuroDOCSIS modems
only (8 MHz channels; North American DOCSIS is not implemented).

## 1. The host

- **CPU**: what the downstream costs grows with the number of channels per radio:
  - 1 to 3 DS + 1 US: a 4-core laptop;
  - 6 DS + 2 US on one B210: a 6-core desktop (i5-9500, single-thread performance matters more
    than core count);
  - 2 B210s with 2 + 2 DS: tested on a 16-core Threadripper 2950X.
- **USB 3**: each B210 on a USB 3 controller of its own, shared with nothing else (no sound card,
  no other SDR, no hub). `lsusb -t` shows the tree. Late or missing samples (`U`, `L`, `O` in the
  status line) usually come from a shared controller, not from the software.
- **Real-time priority**: the radio and upstream processes raise their priority themselves (`--rt-prio`,
  50 by default). The Debian package allows it to the `usrp` group (`/etc/security/limits.d/99-sdr-cmts.conf`)
  and to the service; from the sources: `sudo prlimit --pid $$ --rtprio=99:99 --nice=40:40` in the
  shell that starts it, or the same limits.d lines.
- **Shared memory**: the rings between the processes take a few hundred MB of `/dev/shm`
  (~110 MB for the upstream ring alone). A normal Linux gives half the RAM; a Docker container
  only 64 MB: `docker run --shm-size=1g`. Too small, the CMTS says so at start (exit code 1).
- `sudo` without a password for the user that starts it, or run it as root: it creates the TAP
  `cmts0`, moves interrupts away from the B210's USB core, sets the CPU governor, runs
  `provision.py` (DHCP, TFTP, ToD on privileged ports).

## 2a. The Debian package

```bash
# the latest release, checked against its SHA-256, with its dependencies (and the B210's FPGA images)
curl -fsSL https://raw.githubusercontent.com/TrusterBSW/SDR-CMTS/main/install.sh | sudo sh -s -- --uhd-images
# or a release from https://github.com/TrusterBSW/SDR-CMTS/releases, or one built here:
./packaging/build-deb.sh            # -> sdr-cmts_<version>_all.deb (needs only dpkg-deb)
sudo apt install ./sdr-cmts_*_all.deb
sudo uhd_images_downloader -t b2xx  # B210 FPGA images, once (uhd-host)
```

`apt` pulls the dependencies: Python 3.11+, NumPy, SciPy, gcc (the C kernels are compiled at
installation for this CPU, AVX2 included), iproute2, sudo; recommended: `python3-uhd`, `uhd-host`;
suggested: `bladerf`, `libbladerf2`, `bladerf-fpga-hostedxa4` for a bladeRF, `tshark`, `iperf3`.

What it installs:

| Path | What |
|---|---|
| `/usr/bin/sdr-cmts` | the CMTS (`sdr_cmts.py`), same options; `man sdr-cmts` describes them all |
| `/usr/lib/sdr-cmts/` | the code, `tools/bladerf_check.py`, `tools/clock_drift.py` |
| `/etc/sdr-cmts/sdr-cmts.toml` | the bench of the service (kept on upgrade) |
| `/usr/share/sdr-cmts/configs/` | examples: `b210.toml` (6 DS + 2 US), `2xb210.toml`, `bladerf.toml` |
| `sdr-cmts.service` | the systemd service, **neither enabled nor started** by the installation |
| `/var/lib/sdr-cmts/captures/` | the logs and captures of the service |

Moved the disk to another CPU? `sudo dpkg-reconfigure sdr-cmts` compiles the C kernels again.

## 2b. From the sources

```bash
# Debian / Ubuntu
sudo apt install python3-numpy python3-scipy python3-uhd uhd-host gcc iproute2
# Arch Linux
sudo pacman -S python-numpy python-scipy libuhd gcc iproute2
sudo uhd_images_downloader -t b2xx
git clone https://github.com/TrusterBSW/SDR-CMTS.git && cd SDR-CMTS
python3 tests/run.py                # every test that needs no radio (a few minutes)
```

The C kernels (`cmts/*.c`) are compiled on first use into `cmts/_*.so`; without a C compiler the
Python fallbacks are far too slow for a radio.

## 2c. Trying it without a radio

The simulated radio takes the transmit blocks and gives receive samples at the pace of real time:
the whole CMTS runs (MAC, radio and upstream processes, status page) with no SDR. It is the way to
size a PC before buying one:

```bash
SDR_CMTS_SDR_SIM=1 sdr-cmts --tap none --ds-channels 4 --us-channels 1    # Ctrl+C after a minute
```

The host holds that many channels if the status lines keep `marge TX min` above ~5 ms and no
`!! blocage` appears. No modem answers: the upstream load of a real modem (bursts to decode) comes
on top. `SDR_CMTS_SIM_UNPLUG_S=20` also simulates the SDR unplugged 20 s after start (the CMTS
stops with exit code 3).

## 3. The radio

- **B210**: `uhd_find_devices` must list it, on USB 3 (`uhd_usrp_probe` says `USB 3`).
  A B210 clone with its own FPGA image (e.g. LibreSDR) gets it in `~/.config/uhd.conf`:

  ```ini
  [serial=JN76WAJ]
  fpga=usrp_b210_fpga_libresdr.bin
  ```
- **bladeRF 2.0 micro**: `python3 tools/bladerf_check.py --loop` checks the board, the versions,
  USB 3, the gains and 10 s of TX + RX. Its FPGA must match libbladeRF: see `docs/BLADERF.md`.
- **Wiring**: see the README. Never the RX input without the 8 dB attenuator.
- **Edge PHY boards** (`--sdr edgephy`, instead of the B210, or behind it): Fishball 7020 (4 DS + 1 US
  demodulated in its FPGA) and Fishball 7010 (4 DS). Ready-to-write microSD images, start-up and
  hardware limits: [edge-phy](https://github.com/TrusterBSW/edge-phy) repository (Releases page). In short:
  - 7020: `fw_setenv hostname fishball7020` once (sdr-cmts finds it as `fishball7020.local`, without
    avahi on the host); after each boot, once `eco: interface web arrêtée` is in its
    `/var/log/messages`, `sh /boot/bascule.sh demarre`;
  - 7010: its daemon starts at boot once the start line is added to `/mnt/jffs2/autorun.sh` (see
    edge-phy); otherwise `sh /boot/bascule.sh demarre`;
  - network: the host's wired network; UDP ports 1100 (downstream groups), 1101 (clock and counters),
    1102 (upstream frames to the host: open it in a firewall, if any), HTTP 8080; `--edgephy-iface` when
    the host's Wi-Fi is on the same subnet;
  - bench files: `configs/edgephy-7020.toml` (7020 alone), `edgephy-multi.toml` (7020 + 7010,
    `ds_gap`), `edgephy.toml` (7010 alone: downstream only, no modem can register on it),
    `b210-edgephy.toml` (boards behind a B210).

## 4. First start

```bash
sudo sdr-cmts --config /etc/sdr-cmts/sdr-cmts.toml     # package
python3 sdr_cmts.py --all-in-one --config configs/b210.toml   # sources
sudo sdr-cmts --config /usr/share/sdr-cmts/configs/edgephy-7020.toml --edgephy-att 30 --all-in-one   # edge PHY board 7020
```

Then power the modem on. Within about a minute: `RANGING TERMINÉ`, DHCP, TFTP,
`REG-ACK ok -> MODEM EN LIGNE`. The PC reaches what is behind the modem through `cmts0`
(10.10.0.1/24). Ctrl+C stops it cleanly; power the modem off first.

The status page, on the same machine: <http://127.0.0.1:8090/> (channels, radios, modems and what
they announce, throughput, recent alerts, and a form for the common options that rewrites the bench
file and restarts the CMTS). `--status-http 0.0.0.0:8090` to read it from the lab network (the form
stays read-only from there unless `--status-edit on`; from another PC: `ssh -L
8090:127.0.0.1:8090 <host>` then <http://127.0.0.1:8090/>), `none` to turn it off.

## 5. As a service

```bash
sudoedit /etc/sdr-cmts/sdr-cmts.toml          # the bench: radio, channels, provisioning
sudo systemctl enable --now sdr-cmts
journalctl -u sdr-cmts -f                      # the console of the CMTS
sudo systemctl stop sdr-cmts                   # Ctrl+C for the CMTS: radios stopped cleanly
```

It restarts after a failure (15 s later): an SDR unplugged stops the CMTS (exit code 3) and the
service starts it again every 15 s until the SDR is back. The host settings changed for the run
(CPU governor, interrupts moved off the CMTS cores) are set back to the kernel's defaults after
every stop, even a killed one (`ExecStopPost=sdr-cmts --restore-host`; by hand: `sudo sdr-cmts --restore-host`). The log of
every run is also in `/var/lib/sdr-cmts/captures/cmts_<date>_<time>.log`.

## 6. The bench file

Keys are the options of `sdr-cmts --help` (`--ds-channels` -> `ds_channels`); sections only group
them, except `[provisioning]` (the options of `provision.py`). The command line wins over the file:

```bash
sdr-cmts --config /etc/sdr-cmts/sdr-cmts.toml --ds-channels 2 --status-http none
```

A misspelt key is refused with the nearest names, rather than silently keeping a default.
