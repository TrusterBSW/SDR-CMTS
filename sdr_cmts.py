#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 BILLY Rémi - see LICENSE and COMMERCIAL.md
"""sdr-cmts: a EuroDOCSIS 3.0 CMTS on software radios (USRP B210, several B210s, bladeRF 2.0 micro).

  radio TX (B210 TX/RX) : downstream, J.83 annex A, up to 6 bonded 8 MHz channels per B210
  radio RX (B210 RX2)   : upstream bursts, TDMA / ATDMA up to 64-QAM, 1-4 channels (5-65 MHz)

EuroDOCSIS only: North American DOCSIS (J.83 annex B, 6 MHz channels) is not implemented.
Both directions share the radio's master clock, so every DOCSIS timestamp maps to an exact RX
sample: the receiver knows where each MAP interval lands and measures the modem's timing
error to a few ns. The modem is taken through initial ranging (RNG-REQ -> RNG-RSP with a
temporary SID), unicast Station Maintenance until "success", then periodic maintenance.
Bandwidth requests (REQ, piggyback) get data grants (IUC 5/6); the modem's Ethernet frames are
bridged to a Linux TAP (cmts0) and back, and registration is handled (REG-REQ -> REG-RSP with
SFIDs/SIDs -> REG-ACK: online). DHCP, TFTP and ToD come from provision.py (--all-in-one starts it)
or from any server on cmts0.

  ./sdr_cmts.py --all-in-one             # everything: CMTS + DHCP/TFTP/ToD (provision.py, sudo)
  ./sdr_cmts.py                          # CMTS only, bench defaults (306 MHz, gain 49, US gain 20)
  ./sdr_cmts.py --no-rsp                 # listen only: decode the RNG-REQ
  ./sdr_cmts.py --save-bursts captures/bursts
  ./sdr_cmts.py --sim 3                  # full loop with a simulated modem

Every hardware run writes captures/cmts_<date>_<time>.log (the console, without colours);
--log none to skip it. --pcap adds captures/cmts_<date>_<time>.pcap (decoded upstream frames
+ RNG-RSP sent).

NEVER connect this to the operator's network: closed coax lab only, with attenuators.
"""
import argparse
import atexit
import collections
import cProfile
import glob
import itertools
import multiprocessing as mp
import os
import subprocess
import queue
import re
import shlex
import signal
import sys
import threading
import time

import numpy as np

from cmts import docsis_mac as mac
from cmts import cdsp, edgephy, hoststate, modeminfo, netpkt, tomlconf
from cmts.bridge import TapFeed, BondedForwarder, TapBridge, ensure_tap
from cmts.downstream import CoDel, DownstreamMux, SecondaryMux, SYMRATE
from cmts.edge_upstream import EdgeBoard, EdgeUpstream, NoUpstream
from cmts.j83a import PulseShaper
from cmts.pcap import PcapWriter
from cmts.sdrdev import BLADERF2_RX_MIN_HZ, TX_CAL_RX_BW
from cmts.usproc import RemoteUpstream, SampleRing, ShmError
from cmts.stallwatch import StallWatch
from cmts import termcolor
from cmts.ranging import CmtsCore
from cmts.ts_demux import DocsisDemux
from cmts.termcolor import log
from cmts.upstream import TS_RATE, Timebase, UpstreamRx

US_SYM_UNIT = 160e3


def lo_folds(a, lo):
    """Downstream channels the RX LO's harmonics fold onto the upstream channel: the AD9361's
    mixer also mixes with 5 x LO (f -> f - 5 LO) and 3 x LO (mirrored, f -> 3 LO - f), so a
    downstream channel at 5 LO + (us - LO) or 3 LO - (us - LO) lands on the upstream burst. Seen
    twice: 5 x 56.5 MHz folded 286-294 MHz into the upstream (2026-10-13), 5 x 64.2 MHz folded the
    314 and 322 MHz channels of 5 DS onto the 60 MHz upstream, MER 21 -> 17 dB, no data burst
    decoded (2026-11-11). Widths: the symbol rates (the roll-offs only touch)."""
    d = a.us_freq - lo
    half_us = a.us_rate * US_SYM_UNIT / 2
    half_ds = SYMRATE / 2
    hit = []
    for c in (5 * lo + d, 3 * lo - d):
        hit += [f for _, f in ds_channels(a) if abs(f - c) < half_us + half_ds]
    return hit


def tx_center_for(freqs, fs, spacing=8e6):
    """TX LO frequency for downstream channels at `freqs` sent at `fs` samples/s: their middle,
    moved by half a channel when that falls inside a channel (an odd count laid out evenly) and
    the samples still hold every channel. The B210's TX LO leakage (a carrier ~-28 dBc of a
    channel) then sits on the boundary of two channels, where both spectra vanish, not on the
    centre of one: with 5 DS around 306 MHz it was on the primary, an SDR modem's MER capped at
    21.5 dB and its MPEG sync lost (2026-11-11). Returns (frequency, moved)."""
    c = (min(freqs) + max(freqs)) / 2
    # (one channel: the single-channel chain does not shift it, its centre stays the LO)
    if len(freqs) < 2 or not any(abs(f - c) < spacing / 4 for f in freqs):
        return c, False
    for shift in (spacing / 2, -spacing / 2):
        reach = max(abs(f - (c + shift)) for f in freqs) + SYMRATE * 1.15 / 2
        if reach <= fs / 2 - 0.5e6:
            return c + shift, True
    return c, False


def rx_lo_offset(a):
    """UHD does not tune the B210 below 50 MHz: the LO sits beside the upstream channel (3 MHz
    away from it at least, so the burst never sits on the DC / LO leakage) and the FPGA shifts it
    back. Above the channel by default; below it (if the LO stays >= 52 MHz) when the LO's
    harmonics would fold fewer downstream channels onto the upstream that way (lo_folds)."""
    if a.us_lo_offset is not None:
        return a.us_lo_offset
    half_bw = a.us_rate * US_SYM_UNIT * 1.25 / 2          # channel half width (roll-off 0.25)
    off = max(3e6, half_bw + 1e6, 52e6 - a.us_freq)       # LO leakage outside the channel
    cands = [off] + ([-off] if a.us_freq - off >= 52e6 else [])
    return min(cands, key=lambda o: len(lo_folds(a, a.us_freq + o)))


def us_channels(a):
    """[(UCID, frequency)] of the upstream channels: --us-freq, then every --us-spacing."""
    return [(k + 1, a.us_freq + k * a.us_spacing) for k in range(a.us_channels)]


def _ds_gap(v):
    """--ds-gap F:G -> (F, G) in Hz."""
    try:
        f, g = (float(x) for x in v.split(":"))
    except ValueError:
        raise argparse.ArgumentTypeError("F:G attendu (Hz), par exemple 306e6:48e6") from None
    return f, g


def ds_channels(a):
    """[(DCID, frequency)] of the downstream channels; the first one is primary."""
    k = 0                                           # index of the primary among the frequencies
    if getattr(a, "ds_layout", "up") == "around":
        # --freq (the primary: where the Sagem looks first) in the middle, the others on both
        # sides. 6 channels 306-346 MHz: the modem left 25-47 % of its upstream grants empty
        # under upload; 290-330 MHz with 306 primary: 0 %, 20.9 Mbit/s up, 247 down (2026-10-11).
        # Likely the same cause as the upstream noise found on 2026-10-12: the RX LO harmonics
        # (5 x 56.5 = 282.5, 6 x 56.5 = 339 MHz with 2 upstream channels) fold the downstream
        # channels within ~6.7 MHz of them into the upstream channels; 306-346 sat on the 6th
        k = (a.ds_channels - 1) // 2
    freqs = [a.freq + (j - k) * a.ds_spacing for j in range(a.ds_channels)]
    if getattr(a, "ds_gap", None):                 # "F:G": the channels above F moved up by G (Hz)
        above, gap = a.ds_gap
        freqs = [f + gap if f > above else f for f in freqs]
    if os.environ.get("SDR_CMTS_PRIMARY_IDX"):     # diagnostic: the k-th frequency is the primary
        k = int(os.environ["SDR_CMTS_PRIMARY_IDX"])
    freqs = [freqs[k]] + freqs[:k] + freqs[k + 1:]
    return [(j + 1, f) for j, f in enumerate(freqs)]


def physical_cores():
    """Physical cores of this host (hyperthreads counted once), from the CPU topology."""
    cores = set()
    for d in glob.glob("/sys/devices/system/cpu/cpu[0-9]*/topology"):
        try:
            with open(f"{d}/physical_package_id") as f:
                pkg = f.read().strip()
            with open(f"{d}/core_id") as f:
                cores.add((pkg, f.read().strip()))
        except OSError:
            pass
    return len(cores) or (os.cpu_count() or 1)


def us_decode_threads(a):
    """Decoding threads per upstream process (--us-decode-threads, 0 = auto): 3 when the host has
    cores enough for the transmit side, the USB interrupts and two cores per upstream channel, else
    1 (decoding in the process's own loop, as before). With the equalizer cache warm, 2/3/4 threads
    decode 1.3/1.8/2.2x faster (tests/test_us_decode_threads.py, the Python part holds the GIL). 2026-11-11, Xeon E5-2630 v4 (10 cores at
    2.4 GHz), 4 DS + 2 US: one thread decoding the segments of a channel was 91-100 % busy and up
    to 190 ms behind under an upload, 33.5 Mbit/s upstream where the i5-9500 gave 48-52."""
    if getattr(a, "us_decode_threads", 0):
        return max(1, a.us_decode_threads)
    need = tx_cores(a) + 1 + 2 * max(1, a.us_channels)
    return 3 if physical_cores() >= need else 1


def synth_threads(a, nr):
    """J.83 encoding + shaping threads of a radio sending nr downstream channels."""
    if nr < 4:
        return a.synth_threads
    # one synthesis thread per 2 channels (each thread encodes and synthesizes its own
    # channels, AVX2: ~0.2 core per channel at 55.6 MS/s on an i5-9500). One per channel
    # (6 at 55.6 MS/s) was 9 real-time threads on 4 CPUs: the RX read waited, upstream
    # decoding up to 220 ms behind, ping 86-388 ms (2026-10-10). On a slower core one thread
    # per 2 channels is too much: a Xeon E5-2630 v4 (2.4 GHz all cores, Broadwell) needs
    # ~0.6 core per channel, 1.2 per thread, and 6 DS fell behind for good (2026-11-10). With
    # enough physical cores (the channels + 4: the USB send and receive, the MAC, the
    # upstream), one thread per channel; every B210 has its own radio process and threads
    nrad = max(1, int(getattr(a, "ds_radios", 1) or 1))
    per_ch = physical_cores() >= nrad * nr + 4
    return max(a.synth_threads, nr if per_ch else (nr + 1) // 2)


def radio_channels(a):
    """Downstream channels per B210: the largest share of --ds-channels over --ds-radios (edge
    PHY boards behind the B210s, --edgephy-host: the largest share the B210s keep)."""
    if getattr(a, "usb_channels", None):
        return a.usb_channels
    return -(-a.ds_channels // max(1, int(getattr(a, "ds_radios", 1) or 1)))


def radio_groups(chans, nradios):
    """Bonded channels -> one list of indices into `chans` per B210: blocks of adjacent frequencies
    (each device synthesizes a band of at most 6 x 8 MHz around its own TX centre)."""
    order = sorted(range(len(chans)), key=lambda i: chans[i][1])
    n = -(-len(chans) // nradios)
    return [order[r * n:(r + 1) * n] for r in range(nradios) if order[r * n:(r + 1) * n]]


def board_groups(chans, slots, usb=0, why=""):
    """Bonded channels -> one list of indices into `chans` per edge PHY board (board order kept):
    adjacent frequencies, at most slots[b] on board b, the primary channel (chans[0]) on board 0,
    every board at least one channel. Among the ways to cut them, the one filling the boards most
    evenly. usb: the first `usb` radios are B210s (a CMTS with edge PHY boards behind its B210s):
    as few channels on them as the boards allow first (each one costs the host a share of a core
    and USB bandwidth, a board's costs nearly nothing), then the most even. ValueError when there
    is none (why: added to its text)."""
    order = sorted(range(len(chans)), key=lambda i: chans[i][1])
    kp, nb, n = order.index(0), len(slots), len(chans)
    best = None
    for perm in itertools.permutations(range(nb)):          # the boards from the lowest frequency up
        for cuts in itertools.combinations(range(1, n), nb - 1):
            bounds = (0,) + cuts + (n,)
            seg = [order[bounds[i]:bounds[i + 1]] for i in range(nb)]
            if any(len(seg[i]) > slots[perm[i]] for i in range(nb)):
                continue
            if perm[next(i for i in range(nb) if bounds[i] <= kp < bounds[i + 1])] != 0:
                continue
            score = (max([len(seg[i]) for i in range(nb) if perm[i] < usb] or [0]),
                     max(len(seg[i]) / slots[perm[i]] for i in range(nb)))
            if best is None or score < best[0]:
                out = [None] * nb
                for i in range(nb):
                    out[perm[i]] = seg[i]
                best = (score, out)
    if best is None:
        raise ValueError(f"{n} canaux sur des radios de {'/'.join(map(str, slots))} canaux contigus, le primaire sur "
                         f"la première : aucun découpage (essayer --ds-layout up, ou moins de canaux){why}")
    return best[1]


def edgephy_hosts(a):
    """--edgephy-host as a list of addresses: names (a .local name by mDNS: the Fishball 7020's DHCP
    address changes, fishball7020.local does not) resolved once, the first time."""
    hosts = [h.strip() for h in str(getattr(a, "edgephy_host", "") or "").split(",") if h.strip()]
    if any(not re.fullmatch(r"[0-9.]+", h) for h in hosts):
        hosts = [edgephy.resolve_host(h, log) for h in hosts]
        a.edgephy_host = ",".join(hosts)
    return hosts


def edgephy_atts(a, n):
    """--edgephy-att: one attenuation for every board, or one per board (a,b,...); None = left as it is."""
    v = [x.strip() for x in str(a.edgephy_att).split(",")] if a.edgephy_att not in (None, "") else []
    try:
        atts = [float(x) if x not in ("", "none") else None for x in v]
    except ValueError:
        sys.exit(f"--edgephy-att : des nombres (dB), un pour toutes les cartes ou un par carte ({a.edgephy_att})")
    if len(atts) == 1:
        atts = atts * n
    if atts and len(atts) != n:
        sys.exit(f"--edgephy-att : {len(atts)} valeurs pour {n} cartes")
    if any(x is not None and not 0 <= x <= edgephy.SILENT_ATT for x in atts):
        sys.exit(f"--edgephy-att : entre 0 et {edgephy.SILENT_ATT} dB")
    return atts or [None] * n


def edge_boards(a, hosts, what):
    """Each board's /status (cmts/edgephy.py board_info), the same board behind two addresses
    refused; and the channels its Ethernet frame rate allows at --qam (its max_frames_per_s):
    (boards, slots for board_groups, the text telling why some board takes fewer)."""
    if len(set(hosts)) != len(hosts):
        sys.exit(f"{what} : la même adresse deux fois dans --edgephy-host")
    boards = []
    http = edgephy.ports()[3]
    for h in hosts:
        info = dict(kind="ds-only", slots=edgephy.SLOTS, id="", max_fps=None)
        if not a.sim:
            try:
                info = edgephy.board_info(h, http)
            except OSError as e:
                sys.exit(f"{what} : pas de réponse HTTP de la carte {h}:{http} ({e}) ; image chargée ? "
                         f"(sh /boot/bascule.sh cmts sur un 7020, edgephy sur un 7010)")
        boards.append(dict(info, host=h))
    ids = [b["id"] for b in boards if b["id"]]
    if len(set(ids)) != len(ids):
        sys.exit(f"{what} : deux adresses de --edgephy-host mènent à la même carte (même board.id dans "
                 "/status : " + ", ".join(f"{b['host']} {b['id']}" for b in boards) + ")")
    slots, notes = [], []
    for b in boards:
        n = b["slots"]
        while n > 1 and b["max_fps"] and edgephy.ds_load(n, a.qam)[1] > b["max_fps"]:
            n -= 1
        if n < b["slots"]:
            cap = f"{b['max_fps']:,}".replace(",", " ")
            notes.append(f"{b['host']} : {n} DS au plus en {a.qam}-QAM ({cap} trames Ethernet/s, son /status)")
        slots.append(n)
    why = (" ; " + ", ".join(notes) + " ; --qam 64 en permet plus") if notes else ""
    return boards, slots, why


def edge_load_check(a, boards, groups, what):
    """Each board's Ethernet load (b["load"]), refused beyond what its /status says it takes."""
    for b, g in zip(boards, groups):
        gps, fps, mbps = edgephy.ds_load(len(g), a.qam)
        b["load"] = (fps, mbps)
        if b["max_fps"] and fps > b["max_fps"]:
            need, cap = f"{fps:,.0f}".replace(",", " "), f"{b['max_fps']:,}".replace(",", " ")
            sys.exit(f"{what} : {len(g)} DS en {a.qam}-QAM demandent à la carte {b['host']} {need} trames "
                     f"Ethernet/s ({mbps:.0f} Mbit/s), elle en prend {cap} au plus (son /status) : ses groupes "
                     f"partiraient en retard. Moins de canaux sur elle, ou --qam 64")


def edge_followers_check(a):
    """--sdr b210 (or bladerf) with --edgephy-host: edge PHY boards (a Fishball 7010, a 7020 with its
    upstream off) adding downstream channels behind the USB radio(s). The first B210 stays the
    primary (primary channel, SYNC / MAP, the upstream, the ranging); each board puts its blocks
    on the air with the B210's, on its own clock (cmts/radio.py ClockShare, cmts/edgephy.py)."""
    what = f"--sdr {a.sdr} --edgephy-host"
    hosts = edgephy_hosts(a)
    if not a.radio_process:
        sys.exit(f"{what} : avec --radio-process uniquement")
    if a.sim:
        sys.exit(f"{what} : pas avec --sim (radio simulée dans le processus MAC)")
    a.edgephy_atts = edgephy_atts(a, len(hosts))
    a.edgephy_boards, slots, why = edge_boards(a, hosts, what)
    n_usb = a.ds_radios
    try:
        chans = ds_channels(a)
        groups = board_groups(chans, [6] * n_usb + slots, usb=n_usb, why=why)
        for b, g in zip(a.edgephy_boards, groups[n_usb:]):
            b["plan"] = edgephy.ds_plan([chans[i][1] for i in g], a.ds_spacing, b["slots"])
    except ValueError as e:
        sys.exit(f"{what} : {e}")
    edge_load_check(a, a.edgephy_boards, groups[n_usb:], what)
    a.mixed_groups, a.usb_radios = groups, n_usb
    a.usb_channels = max(len(g) for g in groups[:n_usb])
    for b in a.edgephy_boards:
        if b["kind"] == "bursts":
            log(f"edge PHY {b['host']} : descendant seul (son récepteur montant n'est pas utilisé, le montant reste "
                f"sur la radio USB)")


def edgephy_check(a):
    """--sdr edgephy: what the boards can carry (cmts/edgephy.py), checked before anything starts.
    One board or several (--edgephy-host a,b,...): the first one is the primary (primary channel,
    SYNC / MAP, the upstream if it demodulates it: the Fishball 7020 image "cmts"), the others add
    downstream channels (a Fishball 7010: downstream only)."""
    hosts = edgephy_hosts(a)
    if not hosts:
        sys.exit("--sdr edgephy : --edgephy-host (adresse de la carte) manquant")
    if a.us_channels not in (1, 2):
        sys.exit("--sdr edgephy : un ou deux canaux montants (--us-channels), ceux de la première carte")
    if a.ds_radios > 1 and a.ds_radios != len(hosts):
        sys.exit(f"--sdr edgephy : --ds-radios {a.ds_radios} pour {len(hosts)} cartes (--edgephy-host) ; inutile ici")
    a.ds_radios = len(hosts)
    a.edgephy_atts = edgephy_atts(a, len(hosts))
    # its RX LO stops at 70 MHz and the channel must stay within ~17 MHz of it
    for _, f in us_channels(a):
        if not 53e6 <= f <= 65e6:
            sys.exit(f"--sdr edgephy : canaux montants entre 53 et 65 MHz ({f / 1e6:.2f} MHz avec --us-freq "
                     f"{a.us_freq / 1e6:.2f} MHz, --us-spacing {a.us_spacing / 1e6:.2f} MHz)")
    # each board's /status: the 7020 image "cmts" demodulates the upstream itself
    # (cmts/edge_upstream.py), any other (a 7010) is downstream only; its downstream channels
    a.edgephy_boards, slots, why = edge_boards(a, hosts, "--sdr edgephy")
    try:
        chans = ds_channels(a)
        a.edgephy_groups = board_groups(chans, slots, why=why)
        for b, g in zip(a.edgephy_boards, a.edgephy_groups):
            b["plan"] = edgephy.ds_plan([chans[i][1] for i in g], a.ds_spacing, b["slots"])
    except ValueError as e:
        sys.exit(f"--sdr edgephy : {e}")
    edge_load_check(a, a.edgephy_boards, a.edgephy_groups, "--sdr edgephy")
    a.edgephy_kind = a.edgephy_boards[0]["kind"] if a.edgephy_us else "ds-only"
    if a.edgephy_us and not a.sim and a.edgephy_kind != "bursts":
        log(f"!! edge PHY {hosts[0]} : pas de récepteur de rafales montantes (pas l'image « cmts » du Fishball 7020) : "
            f"descendant seul, aucun modem ne pourra se caler")
    if a.us_channels > 1 and not a.sim and (a.edgephy_kind != "bursts"
                                            or a.edgephy_boards[0].get("us_channels", 1) < a.us_channels):
        sys.exit(f"--sdr edgephy : --us-channels {a.us_channels}, mais {hosts[0]} n'en démodule que "
                 f"{a.edgephy_boards[0].get('us_channels', 0)} (image « cmts » à deux us_front du Fishball 7020)")
    for b in a.edgephy_boards[1:]:
        if b["kind"] == "bursts":
            log(f"edge PHY {b['host']} : son récepteur montant n'est pas utilisé (seul celui de la première carte l'est)")
    if a.edgephy_kind == "bursts" and abs(a.us_rate * US_SYM_UNIT - 5.12e6) > 1:
        sys.exit(f"--sdr edgephy : la carte ne démodule que 5,12 Msym/s (--us-rate 32, pas "
                 f"{a.us_rate * US_SYM_UNIT / 1e6:.2f} Msym/s)")


def mixed(a):
    """Edge PHY boards behind the B210s (--sdr b210 or bladerf with --edgephy-host)."""
    return getattr(a, "sdr", "b210") != "edgephy" and bool(edgephy_hosts(a))


def build(a, log=print):
    a.ds_radios = max(1, int(getattr(a, "ds_radios", 1) or 1))
    if getattr(a, "sdr", "b210") == "edgephy":
        edgephy_check(a)
    elif mixed(a):
        edge_followers_check(a)
    if a.gain is None:                         # same level per channel whatever their number
        # 45 for one channel (~12 dBmV at the Sagem); bonded: +10 log10(N) to keep each channel's
        # level, +2 dB (the 2-channel bench ran at 50 for its best results, 2026-10-10)
        a.gain = 45 + round(10 * np.log10(max(1, radio_channels(a)))) + (2 if a.ds_channels > 1 else 0)
    if a.ds_channels > 6 * a.ds_radios and not mixed(a):
        sys.exit(f"--ds-channels : 1 à 6 par B210 ({6 * a.ds_radios} avec --ds-radios {a.ds_radios}) ; "
                 f"au-delà, la bande du B210 et l'USB ne suivent plus")
    if a.ds_radios > 1 and not a.radio_process:
        sys.exit("--ds-radios > 1 : avec --radio-process uniquement")
    nr = radio_channels(a)                     # channels per B210 (the largest share)
    if a.ds_channels > 1:
        # N 8 MHz channels side by side, each shaped at `sps` samples per symbol = master clock and
        # shifted around the TX centre.
        # 1-3 channels: 27.808 MS/s (3 channels at -8/0/+8 MHz fill +-12 of the +-13.9 MHz band).
        # 4 channels: 34.760 MS/s (5 per symbol; -12/-4/+4/+12 MHz fill +-16 of +-17.38): online on
        # 4 channels, 156 Mbit/s carried (2026-10-10, Proxmox host, --radio-process).
        # Above 34.76 MHz the Sagem used not to lock: UHD's TX quadrature calibration ran with the
        # RX filter at the upstream width and failed from 41.712 MHz on (sdrdev.TX_CAL_RX_BW).
        # Since that fix it locks at 41.712 and 55.616 MHz; 5-6 channels at 55.616 MS/s run on the
        # Proxmox host with the AVX2 synthesis and 16 KB USB frames (2026-10-11).
        a.sps = 4 if nr <= 3 else (5 if nr <= 4 else 8)
        a.synth_threads = synth_threads(a, nr)
        if os.environ.get("SDR_CMTS_DS_SPS"):     # diagnostic: force the samples per symbol
            a.sps = int(os.environ["SDR_CMTS_DS_SPS"])
        a.mcr_mult, a.docsis30 = int(os.environ.get("SDR_CMTS_MCR_MULT", "1")), True   # (diagnostic override)
    if getattr(a, "sdr", "b210") == "bladerf":
        # its TX and RX share one sample rate and its counters count samples: one tick per sample
        a.mcr_mult = 1
    if getattr(a, "sdr", "b210") == "edgephy":
        # the board: 6 samples per symbol (41.712 MS/s) whatever the channel count, its tick at
        # that rate, the upstream decimated by 4 in its FPGA (10.428 MS/s, 2.04 per symbol)
        a.sps, a.mcr_mult = edgephy.SPS, 1
    if a.mcr_mult is None:   # 27.8 MHz is enough while the offset stays inside the AD9361 passband
        a.mcr_mult = 2 if abs(rx_lo_offset(a)) <= 8e6 else 4
    mux = DownstreamMux(qam=a.qam, sps=a.sps, us_freq=a.us_freq, us_symrate_mult=a.us_rate,
                        map_lead_ms=float(os.environ.get("SDR_CMTS_MAP_LEAD_MS", 4)),   # (diagnostic override)
                        # (diagnostic: long IM regions in every MAP, to find an unranged modem's bursts
                        # wherever they land, e.g. SDR_CMTS_IM_LEN=240 SDR_CMTS_IM_EVERY=1)
                        im_len=int(os.environ.get("SDR_CMTS_IM_LEN", 48)),
                        im_every=int(os.environ.get("SDR_CMTS_IM_EVERY", 5)),
                        minislot_ticks=a.minislot, cmts_mac=a.mac, invert=not a.no_invert)
    core = CmtsCore(mux, target_db=a.us_target, sm_period=a.sm_period, respond=not a.no_rsp, log=log,
                    secret=a.shared_secret, strict_mic=a.strict_mic, grant_ahead_s=a.grant_ahead_ms / 1e3,
                    grant_ahead_hold=a.grant_ahead_hold, grant_ahead_every=a.grant_ahead_every,
                    grant_ahead_scale=a.grant_ahead_scale)
    core.docsis_version = 2 if a.us_mode == "atdma" else 1     # REG-RSP cap (3 with REG-REQ-MP)
    mux.scheduler = core.schedule
    mux.im_busy, mux.im_every_idle = core.acquiring, a.im_every_idle
    mcr = a.sps * SYMRATE * a.mcr_mult
    symrate = a.us_rate * US_SYM_UNIT
    # lowest RX rate with >= 2.5 samples per symbol; any integer decimation (41.712 MHz / 3 and
    # 55.616 / 4 give the same 13.904 MS/s as 27.808 / 2)
    decim = max(1, int(mcr // (2.5 * symrate)))
    if os.environ.get("SDR_CMTS_DECIM"):          # diagnostic: force the RX decimation
        decim = int(os.environ["SDR_CMTS_DECIM"])
    if getattr(a, "sdr", "b210") == "edgephy":
        decim = edgephy.US_DECIM
    tb = Timebase(mcr, 0, a.sps)
    rx_kw = dict(gate_db=a.gate_db, save_dir=a.save_bursts, im_slack_us=a.im_slack_us,
                 ko_dir=None if a.sim else "captures/bursts_ko", decode_threads=us_decode_threads(a))
    if getattr(a, "edgephy_kind", None) == "bursts":
        # the board demodulates (Fishball 7020, image "cmts"): commands per MAP interval, frames back
        _, ctl_port, us_port, _ = edgephy.ports()
        board = EdgeBoard(edgephy_hosts(a)[0], ctl_port, us_port, iface=a.edgephy_iface or None)
        rx = EdgeUpstream(board, tb, mux.ms_counts, core.on_burst, symrate=symrate, im_slack_us=a.im_slack_us,
                          log=log)
        if a.us_channels > 1:
            # two upstream channels demodulated by the same board (one us_front each, a shared engine): one
            # receiver per channel (its channel number in the commands and the results), channel 1 the one
            # modems range on, the others with their own UCD and MAP stream (as build_us_bonding)
            chans = us_channels(a)
            rxs = [rx]
            for k, (ucid, f) in enumerate(chans[1:], start=1):
                def on_burst(ev, ucid=ucid):
                    ev.us_ch = ucid
                    core.on_burst(ev)
                r = EdgeUpstream(board, tb, mux.ms_counts, on_burst, chan=k, symrate=symrate,
                                 im_slack_us=a.im_slack_us, log=log)
                mux.add_upstream(ucid, f, scheduler=core.channel_scheduler(ucid),
                                 on_grants=lambda g, r=r: r.add_grants(core.mark_grants(g)),
                                 ack_ms=lambda r=r: int(r.processed_ts // mux.ms_counts), im=False)
                rxs.append(r)
            core.us_rx = rxs
            rx.all_channels = rxs
            core.us_chans = chans
            log(f"{len(chans)} canaux montants démodulés par la carte : "
                + ", ".join(f"{u}@{f / 1e6:.2f} MHz" for u, f in chans))
    elif getattr(a, "sdr", "b210") == "edgephy":
        rx = NoUpstream()                      # a board that only transmits (a 7010, or --no-edgephy-us)
    elif a.us_process and not a.sim:           # upstream worker in its own process (cmts/usproc.py)
        rx = RemoteUpstream(mcr / decim, decim, symrate, tb, mux.ms_counts, core.on_burst, a.us_mode,
                            {"qpsk": 2, "16qam": 4, "64qam": 6}[a.us_mod], log=log, **rx_kw)
    else:
        rx = UpstreamRx(mcr / decim, decim, symrate, tb, mux.ms_counts, core.on_burst, log=log, **rx_kw)
    core.ms_syms = int(round(a.minislot * 6.25e-6 * symrate))
    core.us_bits = {"qpsk": 2, "16qam": 4, "64qam": 6}[a.us_mod]
    if isinstance(rx, EdgeUpstream):
        # (MTC segments; channel 1 here, the board's other channels wired above with their own MAP stream)
        mux.on_grants = lambda g: rx.add_grants(core.mark_grants(g))
    elif a.us_channels > 1 or getattr(a, "sdr", "b210") == "bladerf":
        # (the bladeRF also with one channel: no FPGA tuning there, the DDC of the upstream process
        # takes the channel out of the wideband stream, away from an LO that cannot go below 70 MHz)
        rx, decim = build_us_bonding(a, mux, core, tb, mcr, symrate, rx_kw, log)
        mux.on_grants = lambda g: rx.add_grants(core.mark_grants(g))     # segment grants flagged
    else:
        mux.on_grants = rx.add_grants
    mux.ack_ms = lambda: int(rx.processed_ts // mux.ms_counts)   # MAP Ack Time: upstream really processed
    # back-pressure: a channel whose receiver falls behind gets fewer grants (CmtsCore.rx_lag_ms)
    rx_by_ch = dict(zip([u for u, _ in us_channels(a)], getattr(rx, "all_channels", None) or [rx]))
    core.rx_lag_ms = lambda ch: getattr(rx_by_ch.get(ch), "lag_now_ms", 0.0)
    core.lag_ahead_ms, core.lag_data_ms = a.us_lag_limit / 2, a.us_lag_limit
    core.mtc_std = a.mtc_std
    core.mtc_owed = a.mtc_owed
    mux.data_max_ms = a.ds_queue_ms
    if a.ds_aqm:
        mux.aqm = CoDel(a.ds_aqm)
    mux.secondary = []
    if a.docsis30:                             # MAC Domain Descriptor: the modem runs in DOCSIS 3.0 mode
        chans = ds_channels(a)
        plan = [(cid, f, a.qam, cid == 1) for cid, f in chans]
        if os.environ.get("SDR_CMTS_MDD_MAX"):   # diagnostic: only the first k channels in the MDD
            plan = plan[:int(os.environ["SDR_CMTS_MDD_MAX"])]
        ucids = [u for u, _ in us_channels(a)]
        # several upstream channels: ranging only on the first one (ambiguity resolution list),
        # transmit power reporting on (without it no CM may get more than one upstream channel)
        mdd_kw = dict(ambiguity=[1], power_report=True) if len(ucids) > 1 else {}
        # CM-STATUS reports enabled (2026-10-10): a secondary channel the modem fails to acquire
        # at registration, then acquires (or a lost upstream channel...), is reported, not unknown
        mux.mdd = mac.mdd_msg(mux.sa, 1, 1, plan, ucids, status_events=sorted(mac.CM_STATUS_EVENTS), **mdd_kw)
        for cid, f in chans[1:]:
            m2 = SecondaryMux(qam=a.qam, cmts_mac=a.mac, invert=not a.no_invert)
            m2.mdd = mac.mdd_msg(mux.sa, 1, cid, plan, ucids, **mdd_kw)
            m2.data_max_ms = a.ds_queue_ms
            if a.ds_aqm:
                m2.aqm = CoDel(a.ds_aqm)
            mux.secondary.append(m2)
        if len(chans) > 1:
            core.bonding = chans
            if os.environ.get("SDR_CMTS_RCC_MAX"):   # diagnostic: only the first k bonded (all transmitted)
                core.bonding = chans[:int(os.environ["SDR_CMTS_RCC_MAX"])]
    return mux, core, rx, tb, mcr, decim


def build_us_bonding(a, mux, core, tb, mcr, symrate, rx_kw, log):
    """Several upstream channels (DOCSIS 3.0 upstream bonding): the B210 receives one wideband
    stream centred between the channels, at the lowest master clock / decim rate that holds them
    (at 55.616 MHz, 5-6 DS, the full rate would be 445 MB/s of USB with the TX); one upstream
    process per channel takes its channel out of the shared ring (cmts/usproc.py, C DDC).
    Channel 1 is the one modems range on; the others get their own UCD and MAP stream.
    Returns (receiver of channel 1, RX decimation)."""
    chans = us_channels(a)
    if a.sim or not a.us_process:
        sys.exit("--us-channels > 1 : sur le matériel, avec --us-process, uniquement")
    a.us_center = (chans[0][1] + chans[-1][1]) / 2
    width = symrate * 1.25
    span = abs(chans[-1][1] - chans[0][1]) + width
    if getattr(a, "sdr", "b210") == "bladerf" and a.us_center < BLADERF2_RX_MIN_HZ:
        # its RX LO stops at 70 MHz: the channels below it, the DDC shifts them back
        a.us_center = BLADERF2_RX_MIN_HZ
        reach = max(abs(f - a.us_center) for _, f in chans) + width / 2
        if reach > 0.42 * mcr:
            sys.exit(f"bladeRF : réception à partir de 70 MHz seulement ; le canal montant le plus éloigné en est "
                     f"à {reach / 1e6:.1f} MHz (bord compris), plus que les {0.42 * mcr / 1e6:.1f} MHz utiles à "
                     f"{mcr / 1e6:.3f} MS/s : un seul canal montant, entre ~59 et 65 MHz (--us-freq 61.8e6)")
        span = 2 * reach
    if max(f for _, f in chans) + width / 2 > 65e6:
        log(f"!! canal montant au-delà de 65 MHz : hors de la bande montante EuroDOCSIS, le modem refuse "
            f"le TCC (REG-ACK 209, reject-bad-tcc, vu le 2026-10-10 avec 67 MHz)")
    if span > 0.8 * mcr and getattr(a, "sdr", "b210") != "bladerf":
        sys.exit(f"--us-channels/--us-spacing : {span / 1e6:.1f} MHz à "
                 f"recevoir, plus que les {0.8 * mcr / 1e6:.1f} MHz utiles à {mcr / 1e6:.3f} MS/s")
    # powers of 2 only: the B210's FPGA decimates by 2 with half-band filters; an odd factor goes
    # through its CIC alone, and 5 DS + 2 US at 55.616 MHz / 3 left the upstream at MER 14 dB
    # instead of 26 (2026-10-10). At /2 the same pair took 333 MB/s of USB: TX late, RX overflows.
    decim = max((d for d in (1, 2, 4, 8) if span <= 0.8 * mcr / d), default=1)
    if getattr(a, "sdr", "b210") == "bladerf":
        decim = 1                               # (no FPGA decimation: the upstream processes decimate)
        if mcr > 30.72e6:
            log(f"!! bladeRF : émission ET réception à {mcr / 1e6:.3f} MS/s ({mcr * 8 / 1e6:.0f} Mo/s d'USB) : "
                f"au-delà de ce que tient un bladeRF 2.0 en 16 bits ; 3 DS au plus (27,808 MS/s)")
    if (mcr + mcr / decim) * 4 > 300e6:
        log(f"!! USB : {(mcr + mcr / decim) * 4 / 1e6:.0f} Mo/s (émission + réception large bande) : au-delà "
            f"d'environ 300 Mo/s, le B210 décroche (essai du 2026-10-10)")
    if os.environ.get("SDR_CMTS_DECIM"):          # diagnostic: force the RX decimation
        decim = int(os.environ["SDR_CMTS_DECIM"])
    fs = mcr / decim
    ring = SampleRing(fs, decim, history_s=0.5)
    # decimated before demodulation down to >= 2.3 samples per symbol (5.12 Msym/s occupies 6.4 MHz):
    # 24.332 MS/s / 2 = 2.38 per symbol, MER 35.8 dB instead of 36.7 on the real burst of
    # tests/test_usproc.py, for about half the demodulation work (2026-10-10)
    factor = max(1, int(fs // (2.3 * symrate)))
    bits = {"qpsk": 2, "16qam": 4, "64qam": 6}[a.us_mod]
    rxs = []
    for ucid, f in chans:
        def on_burst(ev, ucid=ucid):
            ev.us_ch = ucid
            core.on_burst(ev)
        rxs.append(RemoteUpstream(fs, decim, symrate, tb, mux.ms_counts, on_burst, a.us_mode, bits,
                                  history_s=1.0, log=log, ring=ring, name=f"upstream{ucid}",
                                  ddc=dict(offset=f - a.us_center, factor=factor, cutoff=width / 2 + 1e6),
                                  **rx_kw))
    for (ucid, f), r in zip(chans[1:], rxs[1:]):
        mux.add_upstream(ucid, f, scheduler=core.channel_scheduler(ucid),
                         on_grants=lambda g, r=r: r.add_grants(core.mark_grants(g)),
                         ack_ms=lambda r=r: int(r.processed_ts // mux.ms_counts), im=False)
    core.us_rx = rxs
    rxs[0].all_channels = rxs
    core.us_chans = chans
    log(f"{len(chans)} canaux montants : " + ", ".join(f"{u}@{f / 1e6:.2f} MHz" for u, f in chans)
        + f" ; réception large bande {fs / 1e6:.3f} MS/s centrée sur {a.us_center / 1e6:.2f} MHz, "
          f"1 processus par canal (DDC /{factor})")
    return rxs[0], decim


def attach_pcap(path, mux, rx, wall_of_ts):
    """Every decoded upstream frame (RNG-REQ, REQ...) and every unicast message the CMTS sends
    (RNG-RSP) into a DLT_DOCSIS pcap. Both are stamped on the DOCSIS time base (burst arrival,
    RNG-RSP air time), so the gaps between them in Wireshark are the real ones on the cable;
    wall_of_ts() maps that time base to the Unix clock (to a few ms)."""
    pcap = PcapWriter(path)
    for r in getattr(rx, "all_channels", None) or [rx]:
        def tap(ev, on_burst=r.on_burst):
            if ev.burst is not None and ev.burst.frame:
                pcap.write(wall_of_ts(ev.rx_ts), ev.burst.frame)
            on_burst(ev)
        r.on_burst = tap
    mux.on_ucast = lambda frame, air_ts: pcap.write(wall_of_ts(air_ts), frame)
    for m2 in getattr(mux, "secondary", []):
        m2.on_ucast = lambda frame, _ts: pcap.write(time.time(), frame)
    return pcap


class LineLimiter:
    """At most `rate` lines per second for a chatty source; the rest is counted."""
    def __init__(self, rate=20):
        self.rate, self.t, self.n, self.dropped = rate, 0.0, 0, 0

    def ok(self):
        now = time.time()
        if now - self.t >= 1:
            self.t, self.n = now, 0
        self.n += 1
        if self.n > self.rate:
            self.dropped += 1
            return False
        return True


RESTART = 75                    # run_split's return code when the status page asked for a restart
RADIO_LOST = 3                  # the radio process died (SDR unplugged...): exit non-zero, systemd restarts
_restart = threading.Event()


def web_config(a):
    """The "Configuration" form of the status page (cmts/webconfig.py), on the bench file of
    --config; changes from this machine only unless --status-edit on (cmts/webconfig.py)."""
    from cmts import webconfig
    import provision
    path = getattr(a, "config_path", None)
    why = f"{path} non modifiable par ce processus" if path and not os.access(path, os.W_OK) else ""

    def restart(what):
        log(f"[WEB] configuration changée depuis la page d'état ({what}) : redémarrage du CMTS")
        _restart.set()
    return webconfig.WebConfig(a, os.path.abspath(path) if path else None, getattr(a, "cli_locked", ()),
                               parse=lambda argv: parser().parse_args(argv),
                               channels=lambda ns: ([f for _, f in ds_channels(ns)], [f for _, f in us_channels(ns)]),
                               to_argv=lambda p: tomlconf.to_argv(p, parser(), provision.parser()),
                               restart=restart, edit=a.status_edit, why=why)


def start_status_page(a, info):
    """The status page (cmts/webstatus.py) on --status-http; None when off or the port is taken."""
    from cmts import webstatus
    addr = webstatus.parse_addr(a.status_http)
    if addr is None:
        return None
    board = webstatus.StatusBoard(info)
    try:
        webstatus.StatusServer(board, *addr, log=log, config=web_config(a))
    except OSError as e:
        log(f"!! page d'état sur {addr[0]}:{addr[1]} impossible ({e.strerror or e}) : le CMTS tourne sans")
        return None
    termcolor.listeners.append(board.alert)
    return board


def start_bridge(a, mux, core, stop, batched=False):
    """Modems <-> Linux TAP (a.tap): upstream Packet PDUs out on the TAP, frames from the TAP
    into downstream Packet PDUs. batched: the TAP read by batches into a TapFeed (br.feed) that
    the TS block encoder pumps (run_split); otherwise every frame is queued by the TAP thread."""
    if not a.tap:
        core.on_data = lambda eth, ok, sid: log(f"[PONT] ↑ {netpkt.summary(eth)} (pas de --tap : jetée)")
        return None
    br = TapBridge(a.tap, log)
    lim = LineLimiter()                        # console
    flim = LineLimiter(200)                    # log file: every frame up to 200 lines/s, then counted

    def up(eth, ok, sid):
        if not ok:
            br.stats["bad_fcs"] += 1
            log(f"[PONT] !! ↑ FCS Ethernet faux, trame de SID {sid:#06x} jetée ({len(eth)} octets)")
            return
        fwd.learn(eth, sid)                        # which modem this address sits behind
        br.upstream(eth)
        dh = modeminfo.dhcp_of_frame(eth)          # what the modem and the devices behind it say
        if dh is not None:
            m = core.by_sid.get(sid)
            if m is not None:
                if not hasattr(m, "devices"):
                    m.devices = {}
                info = modeminfo.from_dhcp(dh)
                m.devices[info["MAC"]] = {**m.devices.get(info["MAC"], {}), **info}
        if flim.ok():
            log(f"[PONT] ↑ {netpkt.summary(eth)}", console=lim.ok())

    fwd = BondedForwarder([mux] + list(getattr(mux, "secondary", [])), core, mac)
    if os.environ.get("SDR_CMTS_BOND_CH"):         # diagnostic: SDR_CMTS_BOND_CH=2 -> channel 2 only
        fwd.force_ch = int(os.environ["SDR_CMTS_BOND_CH"]) - 1
    mux.per_chan = fwd.per_chan

    def down(eth, t=None):
        fwd.send(eth, t)
        if flim.ok():
            log(f"[PONT] ↓ {netpkt.summary(eth)}", console=lim.ok())
    core.on_data = up
    br.feed = None
    if batched:
        plane = None
        if a.ds_dataplane and cdsp.DS_AVAILABLE:
            # the frames' path in C (cdsp.DataPlane): PDUs, channel, queues, CoDel, TS packets
            plane = cdsp.DataPlane(len(fwd.channels))
            for i, m in enumerate(fwd.channels):
                aqm = getattr(m, "aqm", None)
                plane.config(i, m.data_max_ms / 1e3, aqm.target if aqm else 0.0, aqm.interval if aqm else 0.1)
            fwd.attach_plane(plane)
            log(f"[PONT] chemin des trames descendantes en C ({len(fwd.channels)} canaux)")
        elif a.ds_dataplane:
            log("[PONT] !! dsdsp.c non compilé : chemin des trames descendantes en Python")

        def peek(eth):                         # the first frame of every batch, in the log
            if flim.ok():
                log(f"[PONT] ↓ {netpkt.summary(eth)}", console=lim.ok())
        br.feed = TapFeed(down, max_age_s=mux.data_max_ms / 1e3, plane=plane,
                          sync=fwd.sync if plane else None, peek=peek if plane else None)
    br.start(down, stop, feed=br.feed)
    log(f"[PONT] modems <-> {a.tap} (état {br.link_up()})")
    return br


def start_provision(a):
    """--all-in-one: provision.py (DHCP, TFTP, ToD) as root on the TAP, its lines in our log.
    Started before the real-time priority is raised, so that it does not inherit it."""
    cmd = ["sudo", sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "provision.py"),
           "--iface", a.tap, "--secret", a.shared_secret] + shlex.split(a.prov_args)
    log(f"[PROV] lancement : {' '.join(cmd)}")
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)

    def relay():
        for line in p.stdout:
            log(line.rstrip())
        if p.poll() not in (None, 0, -15):
            log(f"[PROV] !! provision.py s'est arrêté (code {p.returncode})")
    threading.Thread(target=relay, name="provision", daemon=True).start()

    def stop():
        if p.poll() is None:
            subprocess.run(["sudo", "kill", str(p.pid)], stderr=subprocess.DEVNULL)
            for c in [c for c in _children(p.pid)]:
                subprocess.run(["sudo", "kill", str(c)], stderr=subprocess.DEVNULL)
    atexit.register(stop)
    return p


def _children(pid):
    try:
        with open(f"/proc/{pid}/task/{pid}/children") as f:
            return [int(x) for x in f.read().split()]
    except OSError:
        return []


def _take_lag(r):
    lag, r.lag_max_ms = r.lag_max_ms, 0.0
    return lag


_mtc_t = [time.monotonic()]


def mtc_line(core):
    """Diagnostic (SDR_CMTS_TIMING): Multiple Transmit Channel mode upstream since the last
    line, per second: grants (asked / in advance, mini-slots -> raw bytes at the data profile),
    bytes carried by the segments, padding, queue-depth requests, reassembly waits."""
    now = time.monotonic()
    dt, _mtc_t[0] = max(1e-3, now - _mtc_t[0]), now
    st, core.mtc_stat = core.mtc_stat, collections.defaultdict(collections.Counter)
    bpm = core.ms_syms * getattr(core, "us_bits", 6) / 8      # raw bytes per mini-slot
    parts = []
    for ch in sorted(c for c in st if c):
        c = st[ch]
        parts.append(f"US{ch}: grants {c['req_grants'] / dt:.0f}+{c['ahead_grants'] / dt:.0f} av./s "
                     f"{(c['req_ms'] + c['ahead_ms']) * bpm / dt / 1e3:.0f} ko/s bruts, segments {c['segs'] / dt:.0f}/s "
                     f"données {c['data_bytes'] / dt / 1e3:.0f} ko/s, bourrage {c['pad_bytes'] / dt / 1e3:.0f} ko/s "
                     f"({c['pad_segs'] / dt:.0f} seg/s vides)")
    r = st.get(0, {})
    if r:
        parts.append(f"requêtes {r['reqs'] / dt:.0f}/s moy {r['req_bytes'] / max(1, r['reqs']):.0f} o max {r['req_max']} o")
    waits = [m.reasm.wait for m in core.modems.values() if getattr(m, "reasm", None)]
    for w in waits:
        parts.append(f"réassemblage : {w[0] / dt:.0f} seg/s attendus, moy {w[1] / max(1, w[0]) * 1e3:.0f} ms max {w[2] * 1e3:.0f} ms")
        w[:] = [0, 0.0, 0.0]
    return "[MTC] " + " | ".join(parts)


def status_line(mux, core, rx, extra=""):
    st = rx.stats
    fl = rx.noise_dbfs()
    mods = "; ".join(f"{m['mac']} SID {m['sid']:#06x} {m['state']}"
                     + (f" ({m['err_us']:+.2f} µs, {m['power']:.1f} dBFS, {m['freq']:+.0f} Hz, MER {m['mer']:.1f})"
                        if 'err_us' in m else "")
                     + (" + " + ", ".join(f"US{u} SID {sid:#06x} {st}" for u, (sid, st) in sorted(m['links'].items()))
                        if m.get('links') else "")
                     + (f" [segments {m['reasm']['segments']}, trames {m['reasm']['frames']}, perdus {m['reasm']['lost']}]"
                        if m.get('reasm') else "") for m in core.summary()) or "aucun modem"
    lag, rx.lag_max_ms = rx.lag_max_ms, 0.0
    if os.environ.get("SDR_CMTS_TIMING") and rx.timing:   # diagnostic: worker time per window type
        log("[TEMPS] " + ", ".join(f"{k}: {v[0]} × {v[1] * 1e3 / max(v[0], 1):.2f} ms = {v[1]:.2f} s"
                                   for k, v in sorted(rx.timing.items())))
        rx.timing.clear()
        if core.mtc_stat:
            log(mtc_line(core))
    return (f"[{time.strftime('%H:%M:%S')}] {extra}US: bruit {'?' if fl is None else f'{fl:.1f}'} dBFS, "
            f"retard max {lag:.0f} ms" + (f" (file {st['windows_queued']}, abandonnées {st['late']})"
                                          if 'windows_queued' in st else "")
            + f", rafales {st['bursts']} (décodées {st['decoded']}, en C {st.get('fast', 0)}, énergie brute {st['raw']}"
            + (f", profil inversé {st['iuc_swap']}" if st.get('iuc_swap') else "") + "), "
            + "".join(f" | US{k + 2} : bruit {'?' if r.noise_dbfs() is None else f'{r.noise_dbfs():.1f}'} dBFS, "
                      f"retard max {_take_lag(r):.0f} ms, rafales {r.stats['bursts']} (décodées {r.stats['decoded']}, "
                      f"en C {r.stats.get('fast', 0)}"
                      + (f", profil inversé {r.stats['iuc_swap']}" if r.stats.get('iuc_swap') else "") + ")"
                      for k, r in enumerate(getattr(rx, "all_channels", [rx])[1:]))
            + f", RNG-RSP {core.n_rsp} | grants {core.n['req']} demandés + {core.n['ahead']} en avance "
            f"({core.n['empty']} vides), concat {core.n['concat']}"
            + ("".join(f", retenus {k} {v} MAP" for k, v in sorted(core.n_held.items())) if core.n_held else "")
            + f" | {mods}")


# ---------------------------------------------------------------- offline simulation
def run_sim(a, log=print):
    from cmts.sim_modem import SimModem
    mux, core, rx, tb, mcr, decim = build(a, log)
    wall0 = time.time()
    pcap = attach_pcap(a.pcap, mux, rx, lambda ts: wall0 + ts / TS_RATE) if a.pcap else None
    rx.push(0, np.zeros(0, np.complex64))       # RX sample 0 = device tick 0
    modem = SimModem(bytes.fromhex("0024d1c0ffee"), rx, delay_us=a.sim_delay_us, power_db=a.sim_power,
                     freq_hz=a.sim_freq, snr_db=a.sim_snr, symrate=a.us_rate * US_SYM_UNIT,
                     ms_counts=mux.ms_counts, log=log)
    dm = DocsisDemux()
    pending = []
    latency = int(a.sim_latency_ms * 1e-3 * TS_RATE)   # downstream generation -> air time
    rendered = 0
    t_last = 0
    log(f"simulation: {a.sim} s, modem {a.sim_delay_us} µs de retard, {a.sim_power} dBFS, {a.sim_freq:+.0f} Hz, "
        f"SNR {a.sim_snr} dB, latence TX {a.sim_latency_ms} ms; RX {mcr / decim / 1e6:.3f} MS/s")
    while mux.now_ts < a.sim * TS_RATE:
        for _ in range(64):
            ts = mux.pkt_air_ts(mux.p)
            dm.push_packet(mux.next_packet())
            if dm.frames:
                pending.extend((ts, f) for f in dm.frames)
                dm.frames.clear()
        now = mux.now_ts - latency                     # what is on the air right now
        while pending and pending[0][0] <= now:
            ts, f = pending.pop(0)
            modem.on_frame(f, ts)
        modem.tick_time(now)
        n_end = int(rx.sample_of_ts(now))
        if n_end > rendered:
            rx.push(rx.rx_tick0 + rendered * decim, modem.render(rendered, n_end - rendered))
            rendered = n_end
        rx.process()
        rx.scan_raw()
        if now - t_last > TS_RATE:
            t_last = now
            log(status_line(mux, core, rx, f"t={now / TS_RATE:.1f}s "))
    res = dict(state=modem.state, residual_us=(modem.delay - modem.offset) / TS_RATE * 1e6,
               power=modem.power, freq=modem.freq, t3=modem.t3_timeouts, tx=modem.tx_count,
               success_s=None if modem.success_ts is None else modem.success_ts / TS_RATE,
               rsp_delays=[e[2]["delay_ms"] for e in core.events if e[1] == "RNG-RSP"],
               reqs=sum(1 for e in core.events if e[1] == "REQ"), stats=dict(rx.stats))
    if pcap:
        pcap.close()
        log(f"pcap: {pcap.count} trames dans {a.pcap}")
    log(f"fin: modem {res['state']}, erreur de timing résiduelle {res['residual_us'] * 1e3:+.1f} ns, puissance "
        f"{res['power']:.2f} dBFS (cible {a.us_target}), fréquence {res['freq']:+.0f} Hz, T3 {res['t3']}, "
        f"rafales émises {res['tx']}, REQ décodées {res['reqs']}, ranging réussi à t={res['success_s']} s")
    return res


# ---------------------------------------------------------------- hardware
RT_HELP = """   pour l'autoriser (une fois, puis ferme et rouvre ta session) :
     sudo mkdir -p /etc/security/limits.d
     printf '@usrp - rtprio 99\\n@usrp - nice -20\\n' | sudo tee /etc/security/limits.d/99-usrp.conf
   (tu es déjà dans le groupe usrp ; vérifie après reconnexion avec : ulimit -r  -> 99)"""


def raise_priority(prio):
    """Real-time scheduling, set before UHD and the worker threads start so that every thread
    of the process inherits it: the desktop or a compilation can no longer delay the TX feed
    (underflows) or the RX reads (overflows). All threads get the same priority on purpose:
    with the Python GIL, a lower-priority thread holding it would block the others."""
    if prio <= 0:
        return "priorité normale (--rt-prio 0)"
    try:
        os.sched_setscheduler(0, os.SCHED_RR, os.sched_param(prio))
        return f"priorité temps réel SCHED_RR {prio}"
    except PermissionError:
        pass
    try:
        os.setpriority(os.PRIO_PROCESS, 0, -20)
        return "!! temps réel refusé, nice -20 seulement\n" + RT_HELP
    except PermissionError:
        return "!! priorité normale : temps réel et nice refusés par le système\n" + RT_HELP


def tx_cores(a):
    """Cores the transmit side (radio, MAC layer, bridge) needs to itself: 6 DS + 2 US with 3
    was late on the Proxmox host; 4 DS + 2 US with 3 and 6 DS + 1 US with 4 ran (2026-10-11)."""
    nr = radio_channels(a)
    per = 4 if nr >= 5 else (3 if nr == 4 else 2)
    return per + 3 * (max(1, int(getattr(a, "ds_radios", 1) or 1)) - 1)   # (a further radio: ~2.2 cores + its share of MAC)


def _all_tasks(pid):
    try:
        return [int(t) for t in os.listdir(f"/proc/{pid}/task")]
    except OSError:
        return [pid]


def split_cpus(child_pids, shared_pids=(), tx_need=2, mode="auto", prio=0, per_proc=1):
    """Give the upstream process (cmts/usproc.py) a physical core of its own, the last one
    allowed, and keep every thread of this process (TX feed, encoder, UHD) on the others: they
    no longer compete for the same cores (2026-10-09: TX gaps of 0.3-2 s under load).
    tx_need: cores the transmit side needs (6 DS: 4). When cores of their own would leave it
    fewer (mode "auto"), or mode "shared": the upstream processes run on every core at a lower
    real-time priority (prio - 10), the transmit side preempting them (2026-10-11, 6 DS + 2 US:
    radio on 3 cores late, or both upstream processes on 1 core 0.6-1.6 s behind).
    per_proc: physical cores per upstream process (2 with decoding threads, us_decode_threads()):
    each process then gets cores of its own; with one mask for all, both processes of 4 DS + 2 US
    often ran on the two hyperthreads of one core (Xeon E5-2630 v4, 2026-11-11)."""
    allowed = sorted(os.sched_getaffinity(0))

    def core(c):
        try:
            with open(f"/sys/devices/system/cpu/cpu{c}/topology/core_id") as f:
                return int(f.read())
        except OSError:
            return c
    cores = sorted({core(c) for c in allowed})
    # (auto: only from 5 DS on, the case measured; fewer channels keep the split below)
    if mode == "shared" or (mode == "auto" and tx_need >= 4 and len(cores) - len(child_pids) < tx_need):
        return share_cpus(child_pids, allowed, prio)
    if per_proc > 1 and len(cores) - per_proc * len(child_pids) >= max(2, tx_need):
        take = cores[-per_proc * len(child_pids):]
        masks = [{c for c in allowed if core(c) in take[i * per_proc:(i + 1) * per_proc]}
                 for i in range(len(child_pids))]
        rest = set(allowed) - set().union(*masks)
        try:
            for pid, m in zip(child_pids, masks):
                for tid in _all_tasks(pid):
                    os.sched_setaffinity(tid, m)
            for tid in _all_tasks(os.getpid()) + [t for pid in shared_pids for t in _all_tasks(pid)]:
                try:
                    os.sched_setaffinity(tid, rest)
                except OSError:
                    pass
        except OSError as e:
            return f"!! répartition des CPU impossible : {e}"
        return (f"processus montants sur les CPU {' / '.join(','.join(map(str, sorted(m))) for m in masks)} "
                f"({per_proc} cœurs chacun), émission sur {','.join(map(str, sorted(rest)))}")
    if len(cores) < 3:
        return f"processus montant : CPU partagés ({','.join(map(str, allowed))}, trop peu de cœurs pour en réserver un)"
    # one physical core per upstream process while at least two stay for the transmit side (a
    # 6-core PC without hyperthreading, 2 upstream channels: 2 cores each side); fewer cores
    # (the 4-core laptop): the last one or two, shared (3+ upstream channels: two)
    if len(cores) - len(child_pids) >= 2:
        take = cores[-len(child_pids):]
    else:
        take = cores[-2:] if len(child_pids) > 2 and len(cores) >= 3 else cores[-1:]
    if os.environ.get("SDR_CMTS_US_CORES"):      # diagnostic: physical cores for the upstream processes
        take = cores[-int(os.environ["SDR_CMTS_US_CORES"]):]
    mine = {c for c in allowed if core(c) in take}
    rest = set(allowed) - mine
    try:
        for pid in child_pids:
            os.sched_setaffinity(pid, mine)
        # this process and the radio process (cmts/radio.py, every thread) share the others
        for tid in _all_tasks(os.getpid()) + [t for pid in shared_pids for t in _all_tasks(pid)]:
            try:
                os.sched_setaffinity(tid, rest)
            except OSError:
                pass
    except OSError as e:
        return f"!! répartition des CPU impossible : {e}"
    return (f"processus montant sur les CPU {','.join(map(str, sorted(mine)))}, émission sur "
            f"{','.join(map(str, sorted(rest)))}")


def share_cpus(child_pids, allowed, prio):
    """split_cpus() without cores of their own: every upstream process on every allowed CPU,
    real-time priority 10 below the transmit side's (SCHED_RR, inherited by their later threads)."""
    us_prio = max(1, prio - 10) if prio > 0 else 0
    try:
        for pid in child_pids:
            for tid in _all_tasks(pid):
                os.sched_setaffinity(tid, allowed)
                if us_prio:
                    os.sched_setscheduler(tid, os.SCHED_RR, os.sched_param(us_prio))
    except OSError as e:
        return f"!! répartition des CPU impossible : {e}"
    return (f"processus montants sur les CPU {','.join(map(str, allowed))}, partagés avec l'émission"
            + (f" (priorité temps réel {us_prio}, l'émission passe devant)" if us_prio else ""))


def tx_dc_calibrate(uhd, usrp, tx_stream, rx_stream, tx_center, rx_restore, log, delta=0.02):
    """Measure the B210's TX LO leakage with its own RX and return the complex constant that,
    added to the TX baseband, cancels it. A channel sitting on the TX centre (3 bonded channels:
    the middle one) had the leakage in its middle, ~-31 dBc measured with the HackRF (2026-10-10).

    The RX is tuned 100 kHz above the TX centre (the leakage at -100 kHz, away from the RX's own
    DC); the TX sends a constant c (c0, c0 +- d, c0 + jd); the leakage power |L + g c|^2 at
    -100 kHz is a paraboloid in c whose minimum c* = -L/g follows from the four powers (no phase
    reference needed). Two rounds, the second around the first estimate with a smaller d.
    The TX is fed by a thread during each capture: send() returns before the samples are on the
    air, and a TX that runs dry in the middle of a capture biased the first version (2026-10-10:
    -18 dB on one start, -2 dB on the next). rx_restore(): retunes the RX to the upstream."""
    fs = usrp.get_rx_rate()
    usrp.set_rx_freq(uhd.types.TuneRequest(tx_center + 100e3, 2e6))
    n = int(fs * 0.02)
    blk_n = int(usrp.get_tx_rate() * 0.002)

    def power(c):
        stop = threading.Event()
        blk = np.full(blk_n, c, np.complex64)

        def feed():
            md = uhd.types.TXMetadata()
            md.start_of_burst, md.end_of_burst = True, False
            while not stop.is_set():
                tx_stream.send(blk, md)
                md.start_of_burst = False
            md.end_of_burst = True
            tx_stream.send(np.zeros(16, np.complex64), md)
        th = threading.Thread(target=feed, daemon=True)
        th.start()
        time.sleep(0.05)                                  # the constant is on the air by now
        buf = np.zeros((1, n), np.complex64)
        rmd = uhd.types.RXMetadata()
        cmd = uhd.types.StreamCMD(uhd.types.StreamMode.num_done)
        cmd.num_samps, cmd.stream_now = n, True
        rx_stream.issue_stream_cmd(cmd)
        got = 0
        while got < n:
            k = rx_stream.recv(buf[:, got:], rmd, 1.0)
            if k == 0:
                break
            got += k
        stop.set()
        th.join(1.0)
        x = buf[0, :got]
        t = np.arange(x.size) / fs
        return float(np.abs(np.mean(x * np.exp(2j * np.pi * 100e3 * t))) ** 2)

    def solve(c0, d):
        p0, p1, p2, p3 = power(c0), power(c0 + d), power(c0 - d), power(c0 + 1j * d)
        g2 = (p1 + p2 - 2 * p0) / (2 * d ** 2)
        if g2 <= 0:
            raise ValueError("mesure incohérente")
        cr = (d ** 2 - (p1 - p0) / g2) / (2 * d)
        ci = (d ** 2 - (p3 - p0) / g2) / (2 * d)
        return c0 + complex(cr, ci), p0
    try:
        c1, p_raw = solve(0j, delta)
        c2, _ = solve(c1, max(0.002, abs(c1) / 2))
        best = min(((power(c), c) for c in (c1, c2)), key=lambda pc: pc[0])
        pc, c = best
        rx_restore()
        if pc >= p_raw or abs(c) > 0.1:
            return 0j, f"calibration de la fuite TX : sans effet ({10 * np.log10(pc / p_raw):+.1f} dB), non appliquée"
        return c, (f"calibration de la fuite TX : correction {c.real:+.4f}{c.imag:+.4f}j (|c| {abs(c):.4f}), "
                   f"fuite {10 * np.log10(pc / p_raw):+.1f} dB")
    except (ValueError, RuntimeError) as e:
        rx_restore()
        return 0j, f"!! calibration de la fuite TX impossible : {e}"


def on_battery():
    """A warning line when the PC runs on battery, else None. On battery the laptop's processor
    is held near 3 GHz instead of 4: on 2026-10-10 the 3 DS + 2 US signal was then produced
    slower than real time and the downstream never started (charger unplugged)."""
    import glob
    mains = [p for p in glob.glob("/sys/class/power_supply/*") if _read(p + "/type") == "Mains"]
    if mains and not any(_read(p + "/online") == "1" for p in mains):
        return ("!! PC SUR BATTERIE (secteur débranché) : processeur bridé, l'émission risque de ne pas "
                "suivre le temps réel (3 DS et plus surtout). Branche le chargeur.")
    return None


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def herd_irqs(irq_cpus):
    """Move every hardware interrupt except the USB host controllers' onto `irq_cpus` (the core
    already left to the B210's USB interrupts). The kernel places them where it likes and moves
    them: the touchpad's i2c interrupt (IRQ 40, 21 million on CPU 3) took the CPU from our
    real-time threads whenever the PC was used (2026-10-09: TX gaps of 0.2-2 s, upstream process
    starved, 12-37 ms per window instead of 0.1). Needs sudo; returns a line for the log."""
    if not irq_cpus:
        return "interruptions : rien à déplacer (CPU de l'USB inconnu)"
    target = ",".join(map(str, sorted(irq_cpus)))
    try:
        with open("/proc/interrupts") as f:
            lines = f.read().splitlines()[1:]
    except OSError:
        return "interruptions : /proc/interrupts illisible"
    irqs = []
    for line in lines:
        head = line.split(":")[0].strip()
        if head.isdigit() and "xhci_hcd" not in line:
            irqs.append(head)
    original = {}
    for irq in irqs:
        try:
            with open(f"/proc/irq/{irq}/smp_affinity_list") as f:
                original[f"/proc/irq/{irq}/smp_affinity_list"] = f.read().strip()
        except OSError:
            pass
    hoststate.remember("irq", original)              # before any change: restored whatever the end
    restore_host_at_exit()
    moved, failed = 0, 0
    tee = ["tee"] if os.geteuid() == 0 else ["sudo", "-n", "tee"]
    for irq in irqs:
        r = subprocess.run([*tee, f"/proc/irq/{irq}/smp_affinity_list"], input=target,
                           capture_output=True, text=True)
        if r.returncode == 0:
            moved += 1
        else:
            failed += 1      # per-CPU timers and managed interrupts (NVMe queues) refuse: fine
    return f"interruptions : {moved} déplacées sur les CPU {target}, {failed} non déplaçables (gérées par le noyau)"


def irq_target():
    """Where the other interrupts go (--irq-herd): the other hyperthread of the core taking the
    B210's USB interrupts (on that CPU itself the network card's interrupts would compete with the
    B210's); without SMT, that CPU itself, which --cpus auto leaves free anyway. Left where the
    kernel put them, the network card's interrupts and their receive work (NET_RX softirq, run
    before any real-time thread) landed on a CMTS core: on the i5-9500 (no SMT) a speedtest from the
    Internet stalled the radio 72 ms and the modem lost 3 channels (2026-10-16); on CPU 0: none."""
    usb = usb_irq_cpus(siblings=False)
    return (usb_irq_cpus() - usb) or usb


def usb_irq_cpus(siblings=True):
    """CPUs that serve the USB host controllers' interrupts, with their SMT siblings."""
    cpus = set()
    try:
        with open("/proc/interrupts") as f:
            lines = f.read().splitlines()
    except OSError:
        return cpus
    for line in lines:
        if "xhci_hcd" not in line:
            continue
        irq = line.split(":")[0].strip()
        try:
            with open(f"/proc/irq/{irq}/effective_affinity_list") as f:
                cpus |= parse_cpus(f.read())
        except (OSError, ValueError):
            pass
    for c in list(cpus) if siblings else []:
        try:
            with open(f"/sys/devices/system/cpu/cpu{c}/topology/thread_siblings_list") as f:
                cpus |= parse_cpus(f.read())
        except (OSError, ValueError):
            pass
    return cpus


def parse_cpus(text):
    out = set()
    for part in text.strip().split(","):
        if part:
            lo, _, hi = part.partition("-")
            out.update(range(int(lo), int(hi or lo) + 1))
    return out


def pin_cpus(spec):
    """Keep every thread of the process (UHD's included: set before they start) off the core that
    takes the B210's USB interrupts. With real-time priority, a thread of ours on that core starves
    the USB softirq work (ksoftirqd runs at normal priority) and the B210 feed stalls for up to
    hundreds of ms (seen on 2026-10-09: U/L bursts, one 550 ms gap)."""
    allowed = os.sched_getaffinity(0)
    if spec == "all":
        return f"CPU: tous ({len(allowed)})"
    if spec == "auto":
        irq = usb_irq_cpus()
        keep = allowed - irq
        if not irq or len(keep) < 2:
            return f"CPU: tous (interruptions USB sur {sorted(irq) or '?'}, pas d'isolement possible)"
        os.sched_setaffinity(0, keep)
        return f"CPU {','.join(map(str, sorted(keep)))} (interruptions USB sur {','.join(map(str, sorted(irq)))}, évitées)"
    keep = parse_cpus(spec)
    os.sched_setaffinity(0, keep)
    return f"CPU {','.join(map(str, sorted(keep)))} (--cpus)"


CPUFREQ = "/sys/devices/system/cpu/cpu[0-9]*/cpufreq/"


def _read_cpufreq(name):
    out = {}
    for path in sorted(glob.glob(CPUFREQ + name)):
        try:
            with open(path) as f:
                out[path] = f.read().strip()
        except OSError:
            pass
    return out


def cpu_governor(want):
    """--performance: every CPU in the 'performance' governor for the run, the previous governor
    and energy/performance preference restored on exit. Otherwise only warn if it is not."""
    gov = _read_cpufreq("scaling_governor")
    if not gov:
        return None
    if all(v == "performance" for v in gov.values()):
        return "gouverneur CPU performance"
    current = sorted(set(gov.values()))
    if not want:
        return (f"!! gouverneur CPU {'/'.join(current)} : la fréquence varie et retarde l'émission. "
                f"Relance avec --performance")
    epp = _read_cpufreq("energy_performance_preference")
    hoststate.remember("cpufreq", {**gov, **epp})        # before any change: restored whatever the end
    restore_host_at_exit()
    err = hoststate.write({p: "performance" for p in gov})
    if err:
        return f"!! gouverneur CPU non modifié ({err}), reste {'/'.join(current)}"
    return f"gouverneur CPU performance (était {'/'.join(current)}, rétabli à l'arrêt)"


_restore_registered = []


def restore_host_at_exit():
    """The host settings changed for the run put back when this process ends (cmts/hoststate.py;
    after a SIGKILL: the service's ExecStopPost, or the next start)."""
    if not _restore_registered:
        _restore_registered.append(True)
        atexit.register(lambda: (lambda m: m and log(m))(hoststate.restore("arrêt")))


# holds the PM QoS request until its stdin closes (our exit, even a crash): the kernel drops it
# with the file descriptor
_LATENCY_HOLDER = ("import os, struct, sys; fd = os.open('/dev/cpu_dma_latency', os.O_WRONLY); "
                   "os.write(fd, struct.pack('i', 0)); sys.stdin.read()")


def cpu_latency(want):
    """--performance: no deep C-state for the run (/dev/cpu_dma_latency = 0, released when the
    file is closed). On the Proxmox host (C10, 890 µs exit) the B210 at 27.8 MS/s both ways
    lost 13 RX overruns and 62 TX underruns in 90 s of benchmark_rate, 0 and 1 with this
    (2026-10-10); in the CMTS, 85 ms TX+RX stalls that cost the modem its second channel."""
    if not want or not os.path.exists("/dev/cpu_dma_latency"):
        return None
    if os.access("/dev/cpu_dma_latency", os.W_OK):
        cmd = [sys.executable, "-c", _LATENCY_HOLDER]
    else:
        cmd = ["sudo", "-n", sys.executable, "-c", _LATENCY_HOLDER]
    try:
        holder = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as e:
        return f"!! états de veille profonds non bloqués ({e})"
    time.sleep(0.3)
    if holder.poll() is not None:
        err = holder.stderr.read().decode(errors="replace").strip().splitlines()
        return f"!! états de veille profonds non bloqués ({err[-1] if err else holder.returncode})"
    globals()["_latency_holder"] = holder       # the pipe stays open as long as we run
    return "états de veille profonds bloqués (/dev/cpu_dma_latency 0) pendant l'exécution"


def ds_fill(mux, prev):
    """Share (%) of the TS packets of each downstream channel that were not null since the last
    call, None for a channel that sent nothing: a channel near 100 % is full. prev: dict kept by
    the caller."""
    out = []
    for k, m in enumerate([mux] + list(getattr(mux, "secondary", []))):
        p, nul = m.p, m.stats["null"]
        p0, n0 = prev.get(k, (p, nul))
        prev[k] = (p, nul)
        out.append(100 * (1 - (nul - n0) / (p - p0)) if p > p0 else None)
    return out


def fill_text(fill):
    return "remplissage " + "/".join("-" if v is None else f"{v:.0f}" for v in fill) + " %, "


def web_snapshot(a, mux, core, rx, radios, br, fill, prev):
    """The status page's view of this status line (cmts/webstatus.py): read before status_line()
    takes the counters it resets. prev: dict kept by the caller (radio counters of the last call)."""
    rad = []
    for rp in radios:
        last = dict(getattr(rp, "last", {}) or {})
        p = prev.setdefault(rp.name, {})
        d = {k: last.get(k, 0) - p.get(k, 0) for k in ("U", "L", "O") if k in last}
        p.update({k: last[k] for k in ("U", "L", "O") if k in last})
        m = last.get("margin_ms")
        rad.append(dict(name=rp.name, alive=rp.alive(), U=last.get("U"), L=last.get("L"), O=last.get("O"),
                        dU=d.get("U", 0), dL=d.get("L", 0), dO=d.get("O", 0), gap_ms=last.get("gap_ms"),
                        margin_ms=m if m is not None and m < float("inf") else None))
    ups = []
    for (ucid, freq), r in zip(us_channels(a), getattr(rx, "all_channels", None) or [rx]):
        ups.append(dict(ucid=ucid, freq=freq, noise_dbfs=r.noise_dbfs(), lag_ms=r.lag_max_ms,
                        bursts=r.stats["bursts"], decoded=r.stats["decoded"], fast=r.stats.get("fast", 0)))
    st = mux.stats
    fd = getattr(br, "feed", None) if br else None
    bridge = dict(up=br.stats["up"], down=br.stats["down"]) if br else {}
    if fd:
        bridge.update(tap_waiting=fd.waiting(), tap_dropped=fd.stats["dropped"], max_batch=fd.stats["max_batch"])
    return dict(radios=rad, upstream=ups, bridge=bridge,
                downstream=dict(fill=fill, queue=mux.queue_len(), wait_max_ms=st["data_max_ms"], dropped=st["data_drop"]),
                modems=core.summary(), rng_rsp=core.n_rsp, grants=dict(core.n))


def web_info(a, chans, groups=None):
    """Fixed part of the status page: channels, radios, modulations."""
    radio_of = {}
    for r, g in enumerate(groups or [list(range(len(chans)))]):
        for i in g:
            radio_of[i] = "radio" if r == 0 else f"radio{r + 1}"
    return dict(sdr=a.sdr + (" + edge PHY" if mixed(a) else ""), qam=f"{a.qam}-QAM", us_mode=a.us_mode.upper(), us_mod=a.us_mod.upper(),
                ds=[dict(dcid=d, freq=f, radio=radio_of.get(i)) for i, (d, f) in enumerate(chans)],
                us=[dict(ucid=u, freq=f) for u, f in us_channels(a)])


def watch_gc(log, slow_ms=15.0):
    """Logs every pause of Python's garbage collector longer than slow_ms in this (MAC) process:
    it holds the GIL, so the encoder thread feeding the radios stops too."""
    import gc
    t0 = [0.0]
    stats = dict(n=0, worst=0.0)

    def cb(phase, info):
        if phase == "start":
            t0[0] = time.perf_counter()
            return
        dt = (time.perf_counter() - t0[0]) * 1e3
        if dt >= slow_ms:
            stats["n"] += 1
            stats["worst"] = max(stats["worst"], dt)
            if info["generation"] == 2:
                stats["refreeze"] = True          # done by the status loop (freeze_gc), not in here
            log(f"[MAC] !! ramasse-miettes Python : {dt:.0f} ms (génération {info['generation']}, "
                f"{info['collected']} objets libérés, {len(gc.get_objects(info['generation']))} suivis)")
    gc.callbacks.append(cb)
    return stats


def freeze_gc(log, why):
    """Moves every object Python's garbage collector tracks to its permanent generation: a full
    collection no longer walks them. The MAC process keeps nearly all its objects to the end
    (tables, channels, modems): on the 2950X a full collection walked 45554 of them for 22 ms,
    freeing none, and held the GIL as long; the encoder thread feeding the radios stopped, both
    B210s ran dry (2026-10-15). Objects frozen and later dropped are still freed by their
    reference count; only a cycle among them would stay."""
    import gc
    n = len(gc.get_objects())
    gc.freeze()
    log(f"[MAC] ramasse-miettes : {n} objets figés ({why}), {gc.get_freeze_count()} en tout")


FOLLOWER_RETRY_S = (2, 5, 10, 20, 30, 60)      # a follower started again after these, then every 60 s
FOLLOWER_HEALTHY_S = 120                       # running that long: back to the first delay


def keep_followers(radios, stop, lock, log, retry_s=FOLLOWER_RETRY_S, healthy_s=FOLLOWER_HEALTHY_S):
    """Starts a follower radio again when it stops (thread of run_split): an edge PHY board
    rebooted, its core restarted (new T0), silent for 10 s, its TX DMA stuck, a B210 unplugged
    then plugged in again. Its channels are missing meanwhile, the rest of the CMTS runs on; the
    new process sets the board up again (/set, the same attenuation) and puts its blocks on the
    air with the primary's again (cmts/radio.py ClockShare). The primary is not restarted here:
    it carries the DOCSIS time, the whole CMTS starts again (RADIO_LOST)."""
    state = [dict(n=0, at=None, since=time.monotonic()) for _ in radios]
    while not stop.wait(1.0):
        for i in range(1, len(radios)):
            rp, st = radios[i], state[i]
            now = time.monotonic()
            if rp.alive() and not rp.failed:
                if st["n"] and rp.started.is_set() and now - st["since"] > healthy_s:
                    log(f"{rp.name} : de nouveau en marche depuis {healthy_s} s")
                    st["n"] = 0
                continue
            if st["at"] is None:
                delay = retry_s[min(st["n"], len(retry_s) - 1)]
                st["at"] = now + delay
                log(f"!! {rp.name} : {rp.failed or 'processus arrêté'} ; ses canaux descendants manquent, "
                    f"le reste continue ; relance dans {delay} s" + (f" (essai {st['n'] + 1})" if st["n"] else ""))
                continue
            if now < st["at"]:
                continue
            with lock:
                if stop.is_set():
                    return
                # a new process with a new ring of blocks; the encoder thread takes it once it is on
                # the air (rp.started), the old ring closed only once nothing writes to it (the
                # encoder skips a dead or failed follower, and that was seconds ago)
                new = rp.respawn()
                radios[i] = new
                rp.stop()
                new.start()
            st.update(n=st["n"] + 1, at=None, since=time.monotonic())
            log(f"{rp.name} : relancée (essai {st['n']})")


def run_split(a, mux, core, rx, tb, mcr, decim, pcap, wall0, args, fs_tx, chans, tx_center):
    """--radio-process: the B210, J.83 encoding, shaping and the timed send in a process of
    their own (cmts/radio.py); this process keeps the MAC layer, the bridge and builds the TS
    packets of every channel. Same time base and start sequence as the single-process loop."""
    from cmts.radio import RadioProcess
    if not isinstance(rx, (RemoteUpstream, EdgeUpstream, NoUpstream)):
        sys.exit("--radio-process : avec --us-process uniquement (la réception écrit dans l'anneau partagé)")
    if a.tx_dc_cal:
        log("!! --tx-dc-cal ignoré avec --radio-process")
    span = (max(f for _, f in chans) - min(f for _, f in chans)) + 8e6
    if a.us_channels > 1 or a.sdr == "bladerf":
        rx_target, lo_off = a.us_center, 0.0
        rx_bw = min(56e6, abs(a.us_spacing) * (a.us_channels - 1) + a.us_rate * US_SYM_UNIT * 1.25 + 4e6)
        if a.sdr == "bladerf":                  # the channels may sit well off its LO (70 MHz minimum)
            reach = max(abs(f - a.us_center) for _, f in us_channels(a)) + a.us_rate * US_SYM_UNIT * 1.25 / 2
            rx_bw = min(56e6, max(rx_bw, 2 * reach + 2e6))
    else:
        rx_target, lo_off = a.us_freq, rx_lo_offset(a)
        rx_bw = min(56e6, 2 * (abs(lo_off) + 2e6))
    t_start = 0.5
    blk_ms = a.block * 204 * 8 / (SYMRATE * mux.m) * 1e3
    nradios = max(1, int(getattr(a, "ds_radios", 1) or 1))
    # the radios: B210s (or a bladeRF) first, then the edge PHY boards (--sdr edgephy: boards
    # only; --sdr b210 --edgephy-host: boards behind the B210s, downstream only)
    n_usb = 0 if a.sdr == "edgephy" else (a.usb_radios if mixed(a) else nradios)
    groups = (a.edgephy_groups if a.sdr == "edgephy" else a.mixed_groups if mixed(a)
              else radio_groups(chans, nradios))
    serials = [s.strip() for s in getattr(a, "radio_serials", "").split(",") if s.strip()]
    if n_usb > 1 and len(serials) < n_usb:
        log("!! --ds-radios > 1 sans --radio-serials pour chaque B210 : UHD choisira lui-même l'appareil de "
            "chaque radio (uhd_find_devices donne les numéros de série)")
    ctx = mp.get_context("spawn")
    origin = ctx.Value("d", 0.0) if len(groups) > 1 else None
    # the primary's schedule (its clock against the host's), for the followers to put each block
    # on the air with its own, whatever their kind (cmts/radio.py ClockShare)
    clock = ctx.Array("d", 6, lock=False) if len(groups) > 1 else None
    radios = []
    for r, g in enumerate(groups):
        edge = r >= n_usb                         # (an edge PHY board: cmts/edgephy.py)
        fr = [chans[i][1] for i in g]
        center = tx_center_for(fr, fs_tx, a.ds_spacing)[0] if len(groups) > 1 else tx_center
        span_r = (max(fr) - min(fr)) + 8e6
        if a.sdr == "bladerf":
            args_r = f"*:serial={serials[r]}" if r < len(serials) else args
        else:
            args_r = args + (f",serial={serials[r]}" if r < len(serials) else "")
        params = dict(args=args_r, mcr=mcr, fs_tx=fs_tx, tx_center=center, tx_bw=min(56e6, max(20e6, 1.5 * span_r)),
                      gain=a.gain, decim=decim, rx_target=rx_target, rx_lo_off=lo_off, rx_bw=rx_bw,
                      rx_gain=a.us_gain, steps=[2 * np.pi * (f - center) / fs_tx for f in fr],
                      qams=[a.qam] * len(g), sps=a.sps, invert=mux.invert, scale=a.scale,
                      synth_threads=a.synth_threads, tx_queue=a.tx_queue, tx_frames=a.tx_frames,
                      tx_untimed=a.tx_untimed, t_start=t_start, blk_ms=blk_ms,
                      pk_shape=(len(g), a.block, 2 if r == 0 else 8), rx=(r == 0), follow=(r > 0),
                      clock_source=getattr(a, "clock_source", "internal"),
                      driver="edgephy" if edge else {"bladerf": "bladerf"}.get(a.sdr, "uhd"),
                      tag="RADIO" if r == 0 else f"RADIO{r + 1}")
        if edge:
            # the MAC order of the channels kept (block row i = channel g[i]); a deeper ring of
            # TS blocks: no USB buffer behind it, the blocks wait here until their air time (a
            # following board deeper still: its blocks are dropped, not waited for, when it is full)
            b = a.edgephy_boards[r - n_usb]
            f0, slots, mask = b["plan"]
            params.update(ep_host=b["host"], ep_freq0=f0, ep_slots=slots, ep_mask=mask,
                          ep_att=a.edgephy_atts[r - n_usb],
                          ep_us_freq=a.us_freq if r == 0 and isinstance(rx, EdgeUpstream) else None,
                          ep_us_freq1=(us_channels(a)[1][1] if r == 0 and isinstance(rx, EdgeUpstream)
                                       and a.us_channels > 1 else None),
                          ep_iface=getattr(a, "edgephy_iface", "") or None,
                          ep_tag="EDGEPHY" if r == 0 else f"EDGEPHY{r + 1}",
                          pk_shape=(len(g), a.block, 2 + a.tx_queue + (6 if r else 0)))
            if os.environ.get("SDR_CMTS_EDGEPHY_PORTS"):    # (tests: data, control, upstream, HTTP)
                ports = edgephy.ports()
                params.update(ep_ports=tuple(ports[:3]), ep_http=ports[3])
        # 2 blocks of TS packets in flight, as the 2 blocks of symbols between encoder and shaper did
        radios.append(RadioProcess(params, rx.ring if r == 0 else None, len(g), a.block, params["pk_shape"][2], log,
                                   origin=origin, name="radio" if r == 0 else f"radio{r + 1}", clock=clock))
        if len(groups) > 1 and edge:
            fps, mbps = a.edgephy_boards[r - n_usb]["load"]
            log(f"[RADIO{r + 1}] edge PHY {a.edgephy_boards[r - n_usb]['host']} : {len(g)} canaux "
                + ", ".join(f"{f / 1e6:.0f}" for f in fr) + " MHz" + (" (primaire)" if r == 0 else "")
                + f", {fps:.0f} trames/s ({mbps:.0f} Mbit/s)")
        elif len(groups) > 1:
            log(f"[RADIO{r + 1}] {len(g)} canaux " + ", ".join(f"{f / 1e6:.0f}" for f in fr)
                + f" MHz, centre {center / 1e6:.0f} MHz" + (f", B210 {serials[r]}" if r < len(serials) else ""))
    radio = radios[0]
    gc_stats = watch_gc(log)
    freeze_gc(log, "démarrage")
    radio.start()                                 # the followers once it is on the air (below):
    stop = threading.Event()                      # two processes opening "a B210" could swap them

    # diagnostic: SDR_CMTS_TSDUMP=<file> writes the TS blocks of every channel (channels x block x
    # 188 bytes per block) for SDR_CMTS_TSDUMP_S seconds once <file>.go exists
    dump = os.environ.get("SDR_CMTS_TSDUMP")
    dump_f, dump_end = None, None

    feed_box = [None]                             # the bridge's TapFeed, once it runs (below)

    def encoder():
        nonlocal dump_f, dump_end
        seq = 0
        t_slow_log = 0.0
        # frames from the TAP turned into PDUs here, before each block (cmts/bridge.py TapFeed):
        # twice what the block carries on every channel, the rest waits for the next blocks
        budget = 2 * a.block * (1 + len(mux.secondary)) * 183
        while not stop.is_set():
            t0 = time.perf_counter()
            if feed_box[0] is not None:
                feed_box[0].pump(budget)
            pks = [mux.packets(a.block)] + [m2.packets(a.block) for m2 in mux.secondary]
            t1 = time.perf_counter()
            if t1 - t0 > 0.010 and t1 - t_slow_log > 1.0:
                # the blocks of every radio wait for this: one late here starves them all together
                t_slow_log = t1
                log(f"[MAC] !! bloc TS produit en {(t1 - t0) * 1e3:.0f} ms (bloc de {blk_ms:.1f} ms à l'antenne)")
            if dump and dump_f is None and dump_end is None and os.path.exists(dump + ".go"):
                dump_f = open(dump, "wb")
                dump_end = time.monotonic() + float(os.environ.get("SDR_CMTS_TSDUMP_S", "10"))
            if dump_f is not None:
                dump_f.write(np.stack(pks).tobytes())
                if time.monotonic() > dump_end:
                    dump_f.close()
                    dump_f = None
                    log(f"[TS] flux enregistré dans {dump}")
            if not radio.pk.put([pks[i] for i in groups[0]], stop, seq):
                return
            for rp, g in zip(radios[1:], groups[1:]):
                # a follower never holds the MAC back: dead or late, its block is dropped (it times
                # every block from its number, so a gap cannot shift it). Nothing before it is on the
                # air: it would drop those blocks itself, and the ~0.8 s its B210 takes to open filled
                # its ring and raised a false "!! 435 blocs jetés" at every start
                if rp.alive() and not rp.failed and rp.started.is_set():
                    if rp.pk.put([pks[i] for i in g], stop, seq, wait=False) is None:
                        rp.dropped += 1
            seq += 1
            mux.last_block_t = time.perf_counter()
            if seq % 4096 == 0:
                for rp in radios[1:]:
                    if rp.dropped > rp.dropped_logged:
                        log(f"[{rp.name.upper()}] !! {rp.dropped - rp.dropped_logged} blocs jetés (anneau plein), "
                            f"{rp.dropped} au total : trous dans ses canaux descendants")
                        rp.dropped_logged = rp.dropped
    threading.Thread(target=encoder, name="encoder", daemon=True).start()
    radio.started.wait()
    if radio.failed:
        stop.set()
        for rp in radios:
            rp.stop()
        log(f"!! {radio.failed}")
        return 1
    for rp in radios[1:]:
        rp.start()
    for rp in radios[1:]:                         # a follower: on air within a few blocks, or missing
        if not rp.started.wait(15) or rp.failed:
            log(f"!! {rp.name} : {rp.failed or 'pas démarrée en 10 s'} ; ses canaux descendants manquent")
    wall0[0] = radio.wall0
    tb.origin += round(t_start * mcr)             # TX sample 0 goes out at tick t_start * mcr
    if isinstance(rx, EdgeUpstream):
        # the board's time base, from the radio process (cmts/edgephy.py); DOCSIS time 0 = TX sample 0,
        # on the board's clock as the radio process refits it every second
        rx.set_clock(radio.base, lambda: radio.wall0_live)
    br = start_bridge(a, mux, core, stop, batched=True)
    feed_box[0] = getattr(br, "feed", None)
    board = start_status_page(a, web_info(a, chans, groups))
    rxs = getattr(rx, "all_channels", None) or [rx]
    for r in rxs:
        r.start()                                 # the time base is final from here on
    log(("réception montante démodulée par la carte edge PHY (cmts/edge_upstream.py)" if isinstance(rx, EdgeUpstream)
         else "pas de réception montante (edge PHY en descendant seul)" if isinstance(rx, NoUpstream)
         else "réception montante dans un processus séparé (cmts/usproc.py)")
        + (f", un par canal ({len(rxs)})" if len(rxs) > 1 else "")
        + f" ; radio : pid {', '.join(str(rp.pid) for rp in radios)}")
    if a.cpus == "auto" and all(r.pid for r in rxs):
        log(split_cpus([r.pid for r in rxs], shared_pids=[rp.pid for rp in radios], tx_need=tx_cores(a),
                       mode=a.us_cpus, prio=a.rt_prio,
                       per_proc=2 if us_decode_threads(a) > 1 else 1))
    keep_lock = threading.Lock()
    if len(radios) > 1:
        threading.Thread(target=keep_followers, args=(radios, stop, keep_lock, log), name="followers",
                         daemon=True).start()
    fill_prev, web_prev = {}, {}
    rc = 0
    try:
        while True:
            if _restart.wait(5):
                rc = RESTART
                break
            if not radio.alive():
                time.sleep(0.6)                # its last events (the reason it stopped) read first
                log(f"!! processus radio arrêté ({radio.failed or 'radio débranchée ou en panne'}) : arrêt du "
                    f"CMTS, code {RADIO_LOST} (le service systemd le relance)")
                rc = RADIO_LOST
                break
            if gc_stats.pop("refreeze", False):
                freeze_gc(log, "après une collecte complète lente")
            st = mux.stats
            split = ("/".join(str(n) for n in mux.per_chan) + " par canal, ") if len(getattr(mux, "per_chan", [])) > 1 else ""
            fd = getattr(br, "feed", None) if br else None
            tapq = f"file TAP {fd.waiting()} (jetées {fd.stats['dropped']}, lot max {fd.stats['max_batch']}), " if fd else ""
            fill = ds_fill(mux, fill_prev)
            pont = (f"pont ↑{br.stats['up']} ↓{br.stats['down']} ({split}{fill_text(fill)}{tapq}file DS "
                    f"{mux.queue_len()}, attente max {st['data_max_ms']:.0f} ms, jetées {st['data_drop']}) | ") if br else ""
            tx = radio.status() + "".join(f"{rp.name} : {rp.status()}" for rp in radios[1:])
            if board:
                board.publish(web_snapshot(a, mux, core, rx, radios, br, fill, web_prev), iface=a.tap)
            if fd:
                fd.stats["max_batch"] = 0
            st["data_max_ms"] = 0.0
            log("\n" + status_line(mux, core, rx, tx + pont))
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGINT, signal.SIG_IGN)   # the stop sequence runs to its end (_sigint_once)
        stop.set()
        with keep_lock:                            # (not while a follower is being started again)
            for rp in radios:
                rp.stop()
        for r in rxs:
            r.stop()
        if not rx._own_ring and rx.ring is not None:
            rx.ring.close()
        log("\narrêt; " + status_line(mux, core, rx))
        if pcap:
            pcap.close()
            log(f"pcap: {pcap.count} trames dans {a.pcap} (wireshark, filtre docsis)"
                + (f", {pcap.dropped} perdues (file pleine)" if pcap.dropped else ""))
    return rc


def run_usrp(a):
    stale = hoststate.restore("laissés par un arrêt brutal")
    if stale:
        log(stale)
    if a.tap and not ensure_tap(a.tap, log):
        log(f"!! interface {a.tap} indisponible : relance avec --tap none pour tourner sans pont")
        return 1
    if a.all_in_one:
        start_provision(a)
    log(pin_cpus(a.cpus))
    if a.cpus == "auto" and a.irq_herd:
        log(herd_irqs(irq_target()))
    log(cdsp.status())
    log(raise_priority(a.rt_prio))
    bat = on_battery()
    if bat:
        log(bat)
    gov = cpu_governor(a.performance)
    if gov:
        log(gov)
    lat = cpu_latency(a.performance)
    if lat:
        log(lat)
    # UHD's own one-letter U/L/O prints are replaced by the dated lines of StallWatch
    os.environ.setdefault("UHD_LOG_FASTPATH_DISABLE", "1")
    if a.sdr != "b210" and not a.radio_process:
        sys.exit(f"--sdr {a.sdr} : avec --radio-process uniquement")
    mux, core, rx, tb, mcr, decim = build(a, log)
    wall0 = [time.time()]                       # Unix time of DOCSIS timestamp 0, set at start
    pcap = attach_pcap(a.pcap, mux, rx, lambda ts: wall0[0] + ts / TS_RATE) if a.pcap else None
    fs_tx = a.sps * SYMRATE
    chans = ds_channels(a)
    tx_center, moved = tx_center_for([f for _, f in chans], fs_tx, a.ds_spacing)
    if moved:
        log(f"centre d'émission à {tx_center / 1e6:.3f} MHz : la fuite de l'OL TX entre deux canaux, pas au milieu d'un")
    if len(chans) > 1:                         # same USB reserve in ms at the higher sample rate
        a.tx_frames = int(a.tx_frames * fs_tx / (2 * SYMRATE))
    # num_send_frames: samples already handed to USB are the only reserve against a delay of the
    # main (send) thread; the --tx-queue blocks before it only cover the encoder and shaper
    args = f"{a.args},master_clock_rate={mcr},num_recv_frames=256,num_send_frames={a.tx_frames}"
    if a.send_frame_size and "send_frame_size" not in a.args:
        # 16 KB USB frames instead of UHD's 8 KB: half the submissions; the send thread at 55.6 MS/s
        # went from 23 to 16 % of a core (kernel time 15.5 -> 10 %), and 6 DS lost its 1-6 ms late
        # sends and channel drops (2026-10-11, T53). --tx-frames halved to keep the same reserve.
        args += f",send_frame_size={a.send_frame_size}"
    if a.recv_frame_size and "recv_frame_size" not in a.args:
        # same on the receive side: 6 DS + 2 US, RX at 27.8 MS/s, the radio's RX thread went
        # from 24 to 14 % of a core (2026-10-11)
        args += f",recv_frame_size={a.recv_frame_size}"
    if a.sdr == "bladerf":
        args = a.sdr_args                       # libbladeRF device identifier ("" = the first one)
    if a.radio_process:
        return run_split(a, mux, core, rx, tb, mcr, decim, pcap, wall0, args, fs_tx, chans, tx_center)
    import uhd
    usrp = uhd.usrp.MultiUSRP(args)
    usrp.set_tx_rate(fs_tx)
    usrp.set_tx_freq(uhd.types.TuneRequest(tx_center))
    # analog TX filter: wide enough for every channel (the outer edges are +-(span/2 + 4 MHz))
    span = (max(f for _, f in chans) - min(f for _, f in chans)) + 8e6
    usrp.set_tx_bandwidth(min(56e6, max(20e6, 1.5 * span)))
    usrp.set_tx_gain(a.gain)
    usrp.set_tx_antenna("TX/RX")
    usrp.set_rx_rate(mcr / decim)
    if a.us_channels > 1:
        # wideband: the LO between the channels (in the gap of --us-spacing - channel width)
        rx_target, lo_off = a.us_center, 0.0
        usrp.set_rx_freq(uhd.types.TuneRequest(rx_target))
        usrp.set_rx_bandwidth(min(56e6, abs(a.us_spacing) * (a.us_channels - 1) + a.us_rate * US_SYM_UNIT * 1.25 + 4e6))
    else:
        rx_target, lo_off = a.us_freq, rx_lo_offset(a)
        usrp.set_rx_freq(uhd.types.TuneRequest(a.us_freq, lo_off))
        usrp.set_rx_bandwidth(min(56e6, 2 * (abs(lo_off) + 2e6)))
    usrp.set_rx_gain(a.us_gain)
    usrp.set_rx_antenna("RX2")
    rx_err = usrp.get_rx_freq() - rx_target
    log(f"master clock {usrp.get_master_clock_rate() / 1e6:.6f} MHz | TX {usrp.get_tx_rate() / 1e6:.6f} MS/s "
          f"@ {usrp.get_tx_freq() / 1e6:.3f} MHz gain {usrp.get_tx_gain()} dB BW {usrp.get_tx_bandwidth() / 1e6:.0f} MHz | RX {usrp.get_rx_rate() / 1e6:.6f} MS/s "
          f"@ {usrp.get_rx_freq() / 1e6:.4f} MHz (LO {rx_target / 1e6 + lo_off / 1e6:.1f} MHz) gain {usrp.get_rx_gain()} dB")
    if abs(rx_err) > 1e3:
        log(f"!! fréquence RX obtenue {usrp.get_rx_freq() / 1e6:.4f} MHz au lieu de {rx_target / 1e6:.4f}: "
              f"essaie --us-lo-offset ou une autre --us-freq")
    if abs(usrp.get_tx_rate() - fs_tx) / fs_tx > 1e-6 or abs(usrp.get_rx_rate() * decim - mcr) > 1:
        log("!! débits inexacts: la base de temps commune TX/RX serait fausse")
        return 1
    tx_args = uhd.usrp.StreamArgs("fc32", "sc16")
    tx_args.args = "underflow_policy=next_packet"     # a late block is dropped, the stream goes on
    rx_bw = usrp.get_rx_bandwidth()
    usrp.set_rx_bandwidth(TX_CAL_RX_BW)       # UHD calibrates the TX quadrature as the streams open
    tx_stream = usrp.get_tx_stream(tx_args)
    rx_stream = usrp.get_rx_stream(uhd.usrp.StreamArgs("fc32", "sc16"))
    usrp.set_rx_bandwidth(rx_bw)
    tx_dc = 0j
    if a.tx_dc_cal:
        rx_freq_now, rx_lo_now = usrp.get_rx_freq(), usrp.get_rx_freq() + lo_off
        tx_dc, msg = tx_dc_calibrate(uhd, usrp, tx_stream, rx_stream, tx_center,
                                     lambda: usrp.set_rx_freq(uhd.types.TuneRequest(rx_freq_now, rx_lo_now - rx_freq_now)), log)
        log(msg)

    stop = threading.Event()
    qsym = queue.Queue(maxsize=2)
    q = queue.Queue(maxsize=a.tx_queue)
    counters = dict(U=0, L=0, O=0)

    # channel k: shaped like the single-channel case, then shifted to its offset from the TX centre,
    # in one C pass per channel (cdsp.ChannelSynth); from 3 channels on, the channels are split
    # into groups computed by parallel threads (the C calls release the GIL)
    steps = [2 * np.pi * (f - tx_center) / fs_tx for _, f in chans]
    taps = PulseShaper(a.sps).phases
    synths = [cdsp.ChannelSynth(taps, steps[k], mux.invert) for k in range(len(chans))]
    scale = a.scale / np.sqrt(len(chans))
    ngroups = 1 if len(chans) <= 2 else min(len(chans), a.synth_threads)
    groups = [list(range(len(chans)))[g::ngroups] for g in range(ngroups)]
    helpers = []
    for g in groups[1:]:
        h = dict(ch=g, todo=queue.Queue(maxsize=1), done=queue.Queue(maxsize=1))
        helpers.append(h)

        def help_loop(h=h):
            while not stop.is_set():
                syms, acc = h["todo"].get()
                for k in h["ch"]:
                    synths[k].add(syms[k], acc)
                h["done"].put(acc)
        threading.Thread(target=help_loop, name="synth", daemon=True).start()

    def encoder():
        while not stop.is_set():
            syms = [mux.enc.encode(mux.packets(a.block))]
            syms += [m2.enc.encode(m2.packets(a.block)) for m2 in mux.secondary]
            qsym.put(syms)

    def shaper():
        while not stop.is_set():
            syms = qsym.get()
            if len(syms) == 1:
                x = mux.shape(syms[0]) * a.scale
                np.clip(x.real, -1, 1, out=x.real)
                np.clip(x.imag, -1, 1, out=x.imag)
            else:
                n = syms[0].size * a.sps
                for h in helpers:
                    h["todo"].put((syms, np.zeros(n, np.complex64)))
                x = np.zeros(n, np.complex64)
                for k in groups[0]:
                    synths[k].add(syms[k], x)
                for h in helpers:
                    cdsp.add_into(x, h["done"].get())
                cdsp.scale_clip(x, scale)
            if tx_dc:
                x += np.complex64(tx_dc)              # cancels the TX LO leakage (tx_dc_calibrate)
            q.put(x)

    last_push = [time.monotonic()]

    def rx_loop():
        buf = np.zeros((1, rx_stream.get_max_num_samps() * 8), dtype=np.complex64)
        md = uhd.types.RXMetadata()
        while not stop.is_set():
            n = rx_stream.recv(buf, md, 0.5)
            if md.error_code == uhd.types.RXMetadataErrorCode.overflow:
                counters["O"] += 1
                log(f"[RX] !! overflow à t={mux.now_ts / TS_RATE:.2f} s (échantillons montants perdus)")
            elif md.error_code not in (uhd.types.RXMetadataErrorCode.none,):
                continue
            if n:
                tick = md.time_spec.get_full_secs() * mcr + round(md.time_spec.get_frac_secs() * mcr)
                rx.push(tick, buf[0, :n].copy())
                now_p = time.monotonic()
                counters["rx_gap_ms"] = max(counters.get("rx_gap_ms", 0.0), (now_p - last_push[0]) * 1e3)
                last_push[0] = now_p

    def worker_timed():
        while not stop.is_set():
            n = rx.process()
            t0 = time.perf_counter()
            rx.scan_raw()
            c = rx.timing.setdefault("scan_raw", [0, 0.0])
            c[0] += 1
            c[1] += time.perf_counter() - t0
            if not n:
                time.sleep(0.002)

    def worker():
        # diagnostic: SDR_CMTS_PROFILE=<file> profiles this thread (pstats, rewritten every 20 s)
        prof_path = os.environ.get("SDR_CMTS_PROFILE")
        prof = cProfile.Profile() if prof_path else None
        t_dump = time.monotonic() + 20
        if prof:
            prof.enable()
        while not stop.is_set():
            n = rx.process()
            rx.scan_raw()
            if not n:
                time.sleep(0.002)
            if prof and time.monotonic() > t_dump:
                prof.dump_stats(prof_path)
                prof.enable()                          # dump_stats() disables it
                t_dump = time.monotonic() + 20

    def async_loop():
        amd = uhd.types.TXAsyncMetadata()
        while not stop.is_set():
            if tx_stream.recv_async_msg(amd, 0.2):
                ec = amd.event_code
                if ec in (uhd.types.TXMetadataEventCode.underflow, uhd.types.TXMetadataEventCode.underflow_in_packet):
                    counters["U"] += 1
                elif ec == uhd.types.TXMetadataEventCode.time_error:
                    counters["L"] += 1

    spp = tx_stream.get_max_num_samps()
    def l_ms(n):                                 # UHD reports one L per late USB packet
        return n * spp / fs_tx * 1e3
    wd = StallWatch(log, counters, lambda: mux.now_ts / TS_RATE, l_ms=l_ms)
    for f in (encoder, shaper, async_loop):
        threading.Thread(target=f, daemon=True).start()
    while q.qsize() < a.tx_queue:
        time.sleep(0.005)
    # common start time for TX and RX
    usrp.set_time_now(uhd.types.TimeSpec(0.0))
    t_start = 0.5
    wall0[0] = time.time() + t_start
    tb.origin += round(t_start * mcr)             # TX sample 0 goes out at tick t_start * mcr
    cmd = uhd.types.StreamCMD(uhd.types.StreamMode.start_cont)
    cmd.stream_now = False
    cmd.time_spec = uhd.types.TimeSpec(t_start)
    rx_stream.issue_stream_cmd(cmd)
    br = start_bridge(a, mux, core, stop)
    remote = isinstance(rx, RemoteUpstream)
    if remote:
        rxs = getattr(rx, "all_channels", None) or [rx]
        for r in rxs:
            r.start()                             # the time base is final from here on
        log("réception montante dans un processus séparé (cmts/usproc.py)"
            + (f", un par canal ({len(rxs)})" if len(rxs) > 1 else ""))
        if a.cpus == "auto":
            log(split_cpus([r.pid for r in rxs], tx_need=tx_cores(a), mode=a.us_cpus, prio=a.rt_prio,
                       per_proc=2 if us_decode_threads(a) > 1 else 1))
    workers = [rx_loop] + ([] if remote else [worker_timed if os.environ.get("SDR_CMTS_TIMING") else worker])
    for f in workers:
        threading.Thread(target=f, daemon=True).start()
    md = uhd.types.TXMetadata()
    md.start_of_burst = True
    md.end_of_burst = False
    md.has_time_spec = True
    md.time_spec = uhd.types.TimeSpec(t_start)
    # Every block carries its own air time (tick of its first sample): after an underflow the
    # B210 resumes on schedule (a gap) instead of late (a shift of the whole downstream, which
    # would break the TX/RX time base), and a block that arrives too late is dropped ("L").
    tick0 = round(t_start * mcr)
    ticks_per_sample = round(mcr / fs_tx)
    n_sent = 0
    blk_ms = a.block * 204 * 8 / (SYMRATE * mux.m) * 1e3
    usb_ms = a.tx_frames * spp / fs_tx * 1e3
    log(f"émission; latence downstream ~{(a.tx_queue + 3) * blk_ms + usb_ms:.0f} ms (T3 du modem: 200 ms), "
        f"réserve USB {usb_ms:.0f} ms. Ctrl-C pour arrêter")
    t_last = time.time()
    # the first blocks fill the USB reserve at once, then send() waits for the stream start time:
    # the watchdog is armed only once the stream runs
    wd.last = time.perf_counter()
    wd.armed_at = wd.last + t_start + 0.5
    sync = (-1e9, 0.0)                          # (perf_counter, B210 time) pair, refreshed every second
    t_skip_log = [0.0]
    catching_up = [False]
    m_min = float("inf")
    threading.Thread(target=wd.run, args=(stop,), name="watchdog", daemon=True).start()
    try:
        while True:
            x = q.get()
            # A block already due (or due within 1 ms) is dropped here, not sent: sent, it would
            # reach the B210 late, be discarded there AND come back as one "late" message per USB
            # packet. On 2026-10-10 (3 DS + 2 US, CPU at its limit) 3 underflows after a speedtest
            # put the stream 0.3 s behind; ~14,000 such messages/s, handled in Python, took the
            # GIL from the encoder and shaper, which fell further behind: -13 s, never caught up.
            # Dropping locally costs nothing; the stream skips to its schedule (a gap on the air,
            # like an underflow, the DOCSIS time base unchanged).
            # Once late, blocks are dropped until a reserve of 8 ms is back (hysteresis): with a
            # plain threshold the stream settled 5 ms late for good after a hiccup, every block
            # late by 0-5 ms sent, discarded by the B210 and answered by "late" messages whose
            # handling kept the producer from catching up (2026-10-10, TX dead after a USB
            # adapter was plugged in).
            if sync[0] > 0 and not a.tx_untimed:
                ahead = t_start + n_sent / fs_tx - (sync[1] + time.perf_counter() - sync[0])
                if ahead < -1e-3:
                    catching_up[0] = True
                elif ahead > 8e-3:
                    catching_up[0] = False
                if catching_up[0]:
                    n_sent += x.size
                    counters["skip"] = counters.get("skip", 0) + 1
                    counters["skip_ms"] = counters.get("skip_ms", 0.0) + x.size / fs_tx * 1e3
                    if time.time() - t_skip_log[0] > 1.0:
                        t_skip_log[0] = time.time()
                        log(f"[TX] !! émission en retard de {-ahead * 1e3:.0f} ms : blocs jetés avant envoi pour "
                            f"rattraper l'horaire ({counters['skip_ms']:.0f} ms jetés au total)")
                    continue
            if n_sent == 0 or not a.tx_untimed:
                md.has_time_spec = True
                md.time_spec = uhd.types.TimeSpec.from_ticks(tick0 + n_sent * ticks_per_sample, mcr)
            n_sent += x.size
            sent = 0
            while sent < x.size:
                sent += tx_stream.send(x[sent:], md, 1.0)
                md.start_of_burst = False
                md.has_time_spec = False
            wd.feed()
            # margin: how long before its air time the end of this block was handed to UHD
            now_p = time.perf_counter()
            if now_p - sync[0] > 1.0 and n_sent * ticks_per_sample > t_start * mcr:
                p0 = time.perf_counter()
                dev = usrp.get_time_now().get_real_secs()
                now_p = time.perf_counter()
                if now_p - p0 < 2e-3:                 # a slow reading (busy USB, GIL) is off by up to
                    sync = ((p0 + now_p) / 2, dev)    # half its round trip: kept only when quick
            if sync[0] > 0:
                m_min = min(m_min, t_start + n_sent / fs_tx - (sync[1] + now_p - sync[0]))
            if time.time() - t_last > 5:
                t_last = time.time()
                marg = f"marge TX min {m_min * 1e3:.1f} ms | " if m_min < float("inf") else ""
                m_min = float("inf")
                st = mux.stats
                split = ("/".join(str(n) for n in mux.per_chan) + " par canal, ") if len(getattr(mux, "per_chan", [])) > 1 else ""
                pont = (f"pont ↑{br.stats['up']} ↓{br.stats['down']} ({split}file DS {mux.queue_len()}, attente max "
                        f"{st['data_max_ms']:.0f} ms, jetées {st['data_drop']}) | ") if br else ""
                st["data_max_ms"] = 0.0
                gap, counters["rx_gap_ms"] = counters.get("rx_gap_ms", 0.0), 0.0
                log("\n" + status_line(mux, core, rx, f"U {counters['U']} L {counters['L']} (~{l_ms(counters['L']):.0f} ms) "
                                                       f"RX écart max {gap:.0f} ms "
                                                       f"O {counters['O']} | {marg}{pont}"))
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGINT, signal.SIG_IGN)   # the stop sequence runs to its end (_sigint_once)
        stop.set()
        rx_stream.issue_stream_cmd(uhd.types.StreamCMD(uhd.types.StreamMode.stop_cont))
        md.end_of_burst = True
        tx_stream.send(np.zeros(1000, dtype=np.complex64), md)
        if isinstance(rx, RemoteUpstream):
            for r in getattr(rx, "all_channels", None) or [rx]:
                r.stop()
            if not rx._own_ring:                  # the wideband ring shared by the channels
                rx.ring.close()
        log("\narrêt; " + status_line(mux, core, rx))
        if pcap:
            pcap.close()
            log(f"pcap: {pcap.count} trames dans {a.pcap} (wireshark, filtre docsis)"
                + (f", {pcap.dropped} perdues (file pleine)" if pcap.dropped else ""))
        if counters["U"] or counters["L"]:
            log(f"!! TX: {counters['U']} underflows, {counters['L']} paquets en retard jetés (~{l_ms(counters['L']):.0f} ms "
                f"de downstream). Le downstream "
                  "reste calé sur la base de temps, mais chaque trou peut faire décrocher le modem un instant")


class _ArgsFileParser(argparse.ArgumentParser):
    """`sdr_cmts.py @configs/lab.args [more options]`: the options of a file, several per line
    if wanted, `#` comments; options given after the file override it (the last one wins)."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        # "--us-spacing -7e6": argparse takes -7, -0.5 for values but -7e6 for an option (its
        # pattern for negative numbers knows no exponent); the README examples write it this way
        self._negative_number_matcher = re.compile(r"^-(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?$")

    def convert_arg_line_to_args(self, line):
        return shlex.split(line, comments=True)


def parser():
    installed = os.path.dirname(os.path.abspath(__file__)) == "/usr/lib/sdr-cmts"     # the Debian package
    ap = _ArgsFileParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                         fromfile_prefix_chars="@", prog="sdr-cmts" if installed else None)
    ap.add_argument("--config", metavar="BENCH.toml",
                    help="bench description in TOML (configs/*.toml, cmts/tomlconf.py): sections [radio], "
                         "[downstream], [upstream], [host]... with the option names as keys, [provisioning] "
                         "for provision.py; options given on the command line win")
    g = ap.add_argument_group("downstream (comme ds_tx.py)")
    g.add_argument("--freq", type=float, default=306e6,
                   help="primary downstream channel (Hz), on the 8 MHz European raster (114 + 8 n: the Sagem "
                        "scans it, 310 MHz is never found). With 2 upstream channels the RX LO sits at 56.5 MHz "
                        "and its 5th harmonic (282.5 MHz) folds the lowest channel of 306 'around' (286-294 MHz) "
                        "into upstream channel 1: noise -47.6 instead of -60.5 dBFS. 314 (298-338 MHz) avoids it "
                        "and halves the lost bursts, but gave ~2 Mbit/s less upstream with 8 flows (50 vs 52, "
                        "2026-10-12): 306 kept. The real cure: a low-pass (diplex) filter before RX2")
    g.add_argument("--gain", type=float, default=None,
                   help="B210 TX gain dB; default 45 (~12 dBmV at the Sagem through one 1:2 splitter; 49 gave "
                        "16.4) plus 10*log10(channels) when bonding, so each channel keeps its level")
    g.add_argument("--qam", type=int, default=256, choices=(64, 256),
                   help="downstream QAM (256 since 2026-10-09: modem SNR 48.6 dB, 40.8 Mbit/s carried)")
    g.add_argument("--sps", type=int, default=2)
    g.add_argument("--mcr-mult", type=int, default=None,
                   help="master clock = sps*6.952M*this; default 2 (27.8 MHz, as validated with ds_tx.py), "
                        "4 (55.6 MHz) only when the RX LO offset is large (upstream below 53 MHz)")
    g.add_argument("--scale", type=float, default=0.3)
    g.add_argument("--mac", default="02:00:00:ca:fe:01")
    g.add_argument("--no-invert", action="store_true")
    g.add_argument("--block", type=int, default=64, help="TS packets per block (multiple of 8)")
    # 3 and 48 since 2026-10-11 (6 and 64 before): downstream latency ~36 -> ~25 ms, ping 100 -> 78 ms,
    # smallest TX margin 6.7 ms instead of 14-17 (6 DS + 2 US, no underflow nor late packet; T58)
    g.add_argument("--tx-queue", type=int, default=3,
                   help="blocks buffered before the send thread (~1.9 ms each; covers encoder delays, adds latency)")
    g.add_argument("--tx-frames", type=int, default=48,
                   help="UHD send frames in flight on USB (~0.3 ms each at 27.8 MS/s with 16 KB frames, scaled "
                        "with the sample rate: 14 ms of reserve): reserve against delays of the sending thread, "
                        "adds the same latency")
    g.add_argument("--send-frame-size", type=int, default=16360,
                   help="UHD USB send frame size (bytes; UHD's default 8176): larger frames, fewer USB "
                        "submissions, less kernel time in the send thread; 0 = UHD's default")
    g.add_argument("--recv-frame-size", type=int, default=16360,
                   help="UHD receive frame size in bytes (UHD: 8176): half the USB transfers of the RX "
                        "stream; 0 = UHD's")
    g.add_argument("--sdr", choices=("b210", "bladerf", "edgephy"), default="b210",
                   help="the SDR: b210 (Ettus, UHD), bladerf (Nuand bladeRF 2.0 micro, libbladeRF; TX and RX at "
                        "the same rate: up to 3 DS + the upstream at 27.8 MS/s; TX1 to the modem, RX1 upstream) or "
                        "edgephy (an FPGA board over Ethernet doing J.83-A itself: up to 4 adjacent DS + 1 US, "
                        "--edgephy-host; cmts/edgephy.py; the Fishball 7020 image \"cmts\" also demodulates the "
                        "upstream bursts, found from its /status: cmts/edge_upstream.py). b210 or bladerf with "
                        "--edgephy-host: edge PHY boards add downstream channels behind the USB radio(s)")
    g.add_argument("--edgephy-host", default="",
                   help="--sdr edgephy: the board's address (UDP 1100-1102, HTTP 8080), or its name (a .local name "
                        "found by mDNS, without avahi on the host: fishball7020.local, whatever its DHCP address); "
                        "several boards: a,b,... "
                        "(the first one primary: primary channel, SYNC/MAP, the upstream; the others add downstream "
                        "channels, e.g. a Fishball 7020 then Fishball 7010s; channels split by what each board's "
                        "/status says it can send). With --sdr b210 (or bladerf): boards behind the B210(s), "
                        "downstream only (a 7010, or a 7020 with its upstream off), on the air with the B210, as "
                        "few channels left on the B210s as the boards allow; the B210 keeps the primary channel "
                        "and the upstream. A following board that stops (rebooted, silent, its core restarted) "
                        "is started again, its channels missing meanwhile")
    g.add_argument("--edgephy-att", default=None,
                   help="--edgephy-host: TX attenuation to set on the board (dB, 0-89.75), one for every board or one "
                        "per board (a,b,...); unset = left as it is: the board starts at 89.75, nothing on the "
                        "coax until it is lowered")
    g.add_argument("--edgephy-iface", default="",
                   help="--edgephy-host: network interface towards the board (e.g. enp4s0), when another link "
                        "(Wi-Fi) is on the same subnet")
    g.add_argument("--edgephy-us", action=argparse.BooleanOptionalAction, default=True,
                   help="--sdr edgephy: the upstream channel demodulated by the board (Fishball 7020, image "
                        "\"cmts\"); --no-edgephy-us, or a board without it (Fishball 7010): downstream only (no "
                        "modem can range there)")
    g.add_argument("--sdr-args", default="",
                   help="--sdr bladerf: libbladeRF device identifier (\"\" = the first one, \"*:serial=...\")")
    g.add_argument("--args", default="type=b200", help="UHD device args")
    g.add_argument("--rt-prio", type=int, default=50,
                   help="real-time priority (SCHED_RR 1-99) of the whole process, 0 = normal")
    g.add_argument("--cpus", default="auto",
                   help="CPUs for the whole process: auto = all but the core taking the USB interrupts, "
                        "all, or a list like 1-3,5-7")
    g.add_argument("--performance", action=argparse.BooleanOptionalAction, default=True,
                   help="put every CPU in the 'performance' governor and block the deep C-states "
                        "(/dev/cpu_dma_latency) for the run (sudo); on exit the governor and energy "
                        "preference go back to the kernel's defaults, the C-states are free again")
    g.add_argument("--tx-dc-cal", action=argparse.BooleanOptionalAction, default=False,
                   help="measure and cancel the TX LO leakage at start (the B210 RX tuned to the TX centre "
                        "for a moment). It lowered the leakage in the middle of 3 channels (-31 dBc) by 2-24 dB "
                        "but did not make the modem acquire channel 2 more often (2026-10-10): off by default")
    g.add_argument("--tx-untimed", action="store_true",
                   help="only the first block is timed (old behaviour: an underflow shifts the downstream)")
    g = ap.add_argument_group("upstream")
    g.add_argument("--us-freq", type=float, default=60e6,
                   help="upstream center frequency (UCD); 53-64 MHz keeps the B210 LO >= 50 MHz with a "
                        "small offset (the modem's origin network uses 60.4 MHz)")
    g.add_argument("--us-rate", type=int, default=32,
                   help="symbol rate in 160 ksym/s units (16 = 2.56 Msym/s, 3.2 MHz; 8 = 1.28 Msym/s)")
    g.add_argument("--us-channels", type=int, default=1,
                   help="upstream channels (DOCSIS 3.0 upstream bonding, experimental): >1 receives one "
                        "wideband stream and runs one upstream process per channel")
    g.add_argument("--us-spacing", type=float, default=-7e6,
                   help="upstream channel spacing (Hz); -7 MHz: the next channel 7 MHz below (60 -> 53 MHz: the "
                        "EuroDOCSIS upstream band ends at 65 MHz), 0.6 MHz between two 5.12 Msym/s channels "
                        "for the RX LO")
    g.add_argument("--us-mod", choices=("qpsk", "16qam", "64qam"), default="64qam",
                   help="modulation of the upstream data bursts (16qam: twice the bits per symbol; 64qam: "
                        "ATDMA only)")
    g.add_argument("--us-mode", choices=("tdma", "atdma"), default="atdma",
                   help="upstream channel type: tdma (DOCSIS 1.x, UCD type 2, up to 2.56 Msym/s 16-QAM) or atdma "
                        "(DOCSIS 2.0, UCD type 29, up to 5.12 Msym/s 64-QAM)")
    g.add_argument("--minislot", type=int, default=4, help="mini-slot size in 6.25 us ticks")
    g.add_argument("--us-gain", type=float, default=20, help="B210 RX gain dB (20: noise -70 dBFS, ranged bursts -20 dBFS)")
    g.add_argument("--us-lo-offset", type=float, default=None,
                   help="RX LO - upstream freq (Hz); default 3 MHz (more if needed to keep the LO >= 52 MHz) "
                        "above the channel, or below it when the LO's 3rd / 5th harmonics would otherwise fold "
                        "downstream channels onto the upstream (5 x 64.2 MHz = 321 MHz: MER 21 -> 17 dB at 5 DS)")
    g.add_argument("--irq-herd", action=argparse.BooleanOptionalAction, default=True,
                   help="with --cpus auto: move every other hardware interrupt off the CMTS cores (sudo), onto the "
                        "USB core's other hyperthread, or the USB core itself without SMT; on exit they go "
                        "back to the kernel's default affinity")
    g.add_argument("--us-process", action=argparse.BooleanOptionalAction, default=True,
                   help="upstream demodulation in a separate process (own GIL and core); "
                        "--no-us-process: a thread, as before 2026-10-09")
    g.add_argument("--us-cpus", choices=("auto", "own", "shared"), default="auto",
                   help="with --cpus auto: 'own' gives each upstream process a core of its own; 'shared' runs "
                        "them on every core at a lower real-time priority than the transmit side; 'auto': "
                        "own cores unless that leaves the transmit side of 5-6 DS fewer than 4 (6 DS + 2 US "
                        "on 6 cores)")
    g.add_argument("--us-decode-threads", type=int, default=0, metavar="N",
                   help="threads decoding the data bursts in each upstream process, results handed on in "
                        "order; 0 = auto: 3 when the host has cores for the transmit side plus 2 per upstream "
                        "channel (each upstream process then gets 2 cores of its own), else 1")
    g.add_argument("--mtc-std", action=argparse.BooleanOptionalAction, default=True,
                   help="multi-channel upstream registration per MULPIv3.0, as a real CMTS (ARRIS) does it: "
                        "Dynamic Range Window in the TCC (action 2, mandatory in MTC mode) instead of the RNG-RSPs, "
                        "47.3 criteria at 0, TLV 52 = 60, TCC references from 0, initialization technique 3 "
                        "(--no-mtc-std: the former registration, no DRW TCC)")
    g.add_argument("--mtc-owed", action=argparse.BooleanOptionalAction, default=True,
                   help="multi-channel upstream: queue-depth requests add up (MULPIv3.0: a request only carries "
                        "bytes not requested before), granted on every channel each MAP, Data Grant Pending "
                        "while bytes are still owed (--no-mtc-owed: each request replaces the previous one)")
    g.add_argument("--us-lag-limit", type=float, default=150.0,
                   help="ms: an upstream channel whose receiver is this far behind its RX stream gets no data "
                        "grant until it catches up (half of it: no grant in advance); 0 = off")
    g.add_argument("--us-target", type=float, default=-14.0,
                   help="burst power the modems are ranged to (dBFS); -14 since 2026-10-10 (64-QAM, raw MER 21 -> 28 dB "
                        "with a -49 dBFS noise floor), -20 before")
    g.add_argument("--gate-db", type=float, default=8.0, help="energy above the noise floor to search a burst")
    g.add_argument("--im-slack-us", type=float, default=1000.0,
                   help="Initial Maintenance: accept bursts this early or late (µs, unranged modems)")
    g.add_argument("--sm-period", type=float, default=1.0, help="Station Maintenance period once ranged (s)")
    g.add_argument("--no-rsp", action="store_true", help="listen only: decode bursts, never answer")
    g.add_argument("--pcap", metavar="FILE", nargs="?", const="auto", default=None,
                   help="DOCSIS pcap of every decoded upstream frame and RNG-RSP sent; --pcap alone = "
                        "captures/cmts_<date>_<time>.pcap")
    g.add_argument("--log", metavar="FILE", default="auto",
                   help="copy of the console without colours; auto = captures/cmts_<date>_<time>.log on "
                        "hardware runs, none = no file")
    g = ap.add_argument_group("réseau et enregistrement des modems")
    g.add_argument("--tap", default="cmts0",
                   help="Linux TAP interface bridged to the modems (created with sudo if missing); none = no bridge")
    g.add_argument("--all-in-one", action="store_true",
                   help="also run provision.py (DHCP, TFTP + generated config file, ToD) on the TAP, through sudo")
    g.add_argument("--status-http", metavar="[ADDR:]PORT", default="127.0.0.1:8090",
                   help="status page (channels, radios, modems, throughput, alerts) on this address; "
                        "none to turn it off; 0.0.0.0:8090 to reach it from the network (closed lab only: "
                        "it shows the modems' MAC addresses)")
    g.add_argument("--restore-host", action="store_true",
                   help="only set the host settings a run changed (CPU governor, energy preference, interrupts) back to "
                        "the kernel's defaults, if the run could not (killed); the systemd service runs it after "
                        "every stop")
    g.add_argument("--status-edit", choices=("auto", "on", "off"), default="auto",
                   help="the Configuration form of the status page writes the --config file and restarts the "
                        "CMTS: auto = from this machine only (its browser, or ssh -L 8090:127.0.0.1:8090), read-only "
                        "from the network; on = from wherever the page is reachable (anyone there could make the "
                        "radio transmit elsewhere); off = read-only")
    g.add_argument("--prov-args", default="", help="extra arguments for provision.py, e.g. \"--config my.cfg\"")
    g.add_argument("--shared-secret", default="docsis-lab", help="CMTS MIC shared secret (same as in the config file)")
    g.add_argument("--strict-mic", action="store_true", help="refuse a REG-REQ whose CMTS MIC is wrong")
    g.add_argument("--ds-aqm", type=float, default=30.0, metavar="MS",
                   help="CoDel on every downstream data queue, target MS (e.g. 15), interval 100 ms: drops one "
                        "frame now and then instead of bursts at the --ds-queue-ms limit; 0 = off")
    g.add_argument("--ds-queue-ms", type=float, default=100.0,
                   help="downstream data frames waiting longer than this are dropped (bounded latency)")
    g.add_argument("--ds-channels", type=int, default=6,
                   help="bonded downstream channels, 8 MHz apart (DOCSIS 3.0), 1-6 per B210 (5-6: master "
                        "clock 55.616 MHz; 6 with --ds-layout around: 234-258 / 21 Mbit/s on the Proxmox host, "
                        "2026-10-11); up to 6 x --ds-radios")
    g.add_argument("--ds-radios", type=int, default=1,
                   help="B210s sharing the downstream channels (2: up to 12 channels, 6 per device, each "
                        "device a block of adjacent channels; the first one also receives the upstream). "
                        "Use --radio-serials and, for no drift between them, --clock-source external")
    g.add_argument("--radio-serials", default="",
                   help="serial numbers of the B210s, comma separated, in --ds-radios order (uhd_find_devices)")
    g.add_argument("--clock-source", default="internal", choices=("internal", "external", "gpsdo"),
                   help="reference of every B210: external = their 10 MHz inputs (one common source, e.g. a "
                        "HackRF CLKOUT through a splitter: no drift between the devices)")
    g.add_argument("--synth-threads", type=int, default=2,
                   help="threads sharing the J.83 encoding and shaping of 3+ bonded downstream channels; "
                        "raised by itself from 4 channels on: one thread per 2 channels, or one per channel "
                        "when the host has at least the channels + 4 physical cores (a slower core, e.g. a "
                        "Xeon E5 v4 at 2.4 GHz, needs ~0.6 core per channel)")
    g.add_argument("--ds-dataplane", action=argparse.BooleanOptionalAction, default=True,
                   help="downstream data frames in C (cmts/dsdsp.c, cdsp.DataPlane): Ethernet frame -> DOCSIS "
                        "PDU, channel of a bonded modem, queues with --ds-queue-ms and CoDel, TS packets, "
                        "without Python per frame (~11 -> ~1 µs per frame); --no-ds-dataplane: the former "
                        "Python path")
    g.add_argument("--radio-process", action=argparse.BooleanOptionalAction, default=True,
                   help="B210, J.83 encoding, shaping and timed send in a process of their own "
                        "(cmts/radio.py): their GIL no longer shared with the MAC layer and the bridge")
    g.add_argument("--ds-spacing", type=float, default=8e6, help="spacing of the bonded downstream channels (Hz)")
    g.add_argument("--ds-gap", type=_ds_gap, default=None, metavar="F:G",
                   help="the downstream channels above F moved up by G (Hz), e.g. 306e6:48e6: two edge PHY boards "
                        "kept apart so that neither one's images at +/-41.712 MHz (its sample rate) fall on the "
                        "other's channels (7020 + 7010 adjacent, 282-338 MHz: 298 and 322 MHz lost again and "
                        "again; 282-306 + 362-386 MHz: 8 channels, 370 Mbit/s, 2026-11-30)")
    g.add_argument("--ds-layout", choices=("up", "around"), default="around",
                   help="bonded downstream channels: 'up' from --freq every --ds-spacing; 'around': --freq (the "
                        "primary) in the middle, the others on both sides (6 channels: the only layout where the "
                        "Sagem used its upstream grants, 2026-10-11)")
    g.add_argument("--docsis30", action="store_true",
                   help="send a MAC Domain Descriptor (MDD): the modem initialises in DOCSIS 3.0 mode "
                        "(experimental, needed for channel bonding)")
    g.add_argument("--grant-ahead-hold", action=argparse.BooleanOptionalAction, default=True,
                   help="keep the grants in advance through 0 piggyback requests and empty grants "
                        "(upload x?, but the upstream receiver must keep up: watch 'retard max')")
    g.add_argument("--im-every-idle", type=int, default=25,
                   help="Initial Maintenance every N MAPs while all known modems are online (5 otherwise)")
    g.add_argument("--grant-ahead-every", type=int, default=3,
                   help="a grant in advance every N MAPs only (fewer, larger bursts with --grant-ahead-scale)")
    g.add_argument("--grant-ahead-scale", type=float, default=4.0,
                   help="size of a grant in advance, in multiples of the last request (max 255 mini-slots)")
    g.add_argument("--grant-ahead-ms", type=float, default=100.0,
                   help="after each request, keep granting that SID the same size in every MAP for this "
                        "long (ms): frames no longer wait one request/MAP round trip each; 0 = off")
    g = ap.add_argument_group("upstream (suite)")
    g.add_argument("--save-bursts", metavar="DIR", help="save every detected burst (IQ .npz)")
    g = ap.add_argument_group("simulation (sans matériel)")
    g.add_argument("--sim", type=float, metavar="SECONDS", help="run with a simulated modem")
    g.add_argument("--sim-delay-us", type=float, default=11.7)
    g.add_argument("--sim-power", type=float, default=-38.0)
    g.add_argument("--sim-freq", type=float, default=2300.0)
    g.add_argument("--sim-snr", type=float, default=28.0)
    g.add_argument("--sim-latency-ms", type=float, default=30.0)
    ap.add_argument("-v", "--verbose", action="count", default=0,
                    help="console detail: -v ranging and requests, -vv every bridged frame, -vvv raw energy "
                         "scan and network noise (the log file always gets everything)")
    ap.add_argument("--color", choices=("auto", "always", "never"), default="auto",
                    help="console colours; auto = only on a terminal (always: keeps them through tee, read with less -R)")
    return ap


def _sigint_once(signum, frame):
    """Ctrl+C / systemctl stop: KeyboardInterrupt once, the next ones ignored. `timeout` signals the
    process and then its group, an impatient user presses twice: a second KeyboardInterrupt landed
    in the stop sequence and left the radios and the shared memory behind (2026-10-15)."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    raise KeyboardInterrupt


def main(argv=None):
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, _sigint_once)
        import faulthandler
        faulthandler.register(signal.SIGUSR1, all_threads=True)    # kill -USR1: every thread's stack
    argv = sys.argv[1:] if argv is None else list(argv)
    path, rest = tomlconf.split_config(argv)
    ap = parser()
    if path:                                      # a TOML bench file: its options first, ours win
        import provision
        try:
            argv = tomlconf.to_argv(path, ap, provision.parser()) + rest
        except (OSError, ValueError) as e:
            sys.exit(f"--config : {e}")
        except Exception as e:                    # noqa: BLE001 - tomllib.TOMLDecodeError
            sys.exit(f"--config {path} : {e}")
    a = ap.parse_args(argv)
    if a.restore_host:
        print(hoststate.restore("--restore-host") or "réglages de l'hôte : rien à rétablir")
        return 0
    a.config_path = path
    opt_dest = {o: act.dest for act in ap._actions for o in act.option_strings}
    a.cli_locked = {opt_dest[t.split("=", 1)[0]] for t in rest if t.split("=", 1)[0] in opt_dest}
    termcolor.setup(a.color)
    termcolor.set_verbosity(a.verbose)
    if a.us_mod == "64qam" and a.us_mode != "atdma":
        sys.exit("--us-mod 64qam demande --us-mode atdma (DOCSIS 1.x TDMA : QPSK ou 16-QAM)")
    # data bursts (TDMA IUC 5/6, ATDMA IUC 9/10) in the chosen modulation; REQ / IM / SM stay QPSK
    mac.configure_upstream(a.us_mode, {"qpsk": 2, "16qam": 4, "64qam": 6}[a.us_mod])
    # UHD's own [INFO] start-up lines only from -v on (its warnings and errors always)
    os.environ.setdefault("UHD_LOG_CONSOLE_LEVEL", "info" if a.verbose else "warning")
    stamp = time.strftime("%Y%m%d_%H%M%S")
    if a.tap == "none":
        a.tap = None
    if a.all_in_one and not a.tap:
        sys.exit("--all-in-one a besoin du pont (--tap)")
    for k in ("pcap", "log"):                   # automatic names; the log only on hardware runs
        v = getattr(a, k)
        if v == "none" or (v == "auto" and a.sim and k == "log"):
            setattr(a, k, None)
        elif v == "auto":
            os.makedirs("captures", exist_ok=True)
            setattr(a, k, os.path.join("captures", f"cmts_{stamp}.{k}"))
    if a.log:
        termcolor.open_log(a.log)
        log(f"journal: {a.log}" + (f" | pcap: {a.pcap}" if a.pcap else ""))
    if a.sim:
        res = run_sim(a, log)
        return 0 if res["state"] == "ranged" else 1
    try:
        rc = run_usrp(a)
    except ShmError as e:
        log(f"!! {e}")
        return 1
    if rc == RESTART:                             # asked by the status page: the same command again
        atexit._run_exitfuncs()                   # provision.py, latency holder: stopped first
        sys.stdout.flush()
        os.execv(sys.executable, [sys.executable, os.path.abspath(sys.argv[0])] + sys.argv[1:])
    return rc


if __name__ == "__main__":
    sys.exit(main())
