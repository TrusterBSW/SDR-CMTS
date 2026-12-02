# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 BILLY Rémi - see LICENSE and COMMERCIAL.md
"""Edge PHY: the physical layer on an FPGA board over Ethernet instead of a B210 on USB
(sdr_cmts.py --sdr edgephy, --radio-process). The board (Fishball / Pluto+ clone, xc7z010 or
xc7z020 + AD9363; firmware, images and limits in the edge-phy repository, https://github.com/TrusterBSW/edge-phy) runs the same J.83-A chain as cmts/j83a.py
and cmts/dsdsp.c on 4 adjacent 8 MHz channels (FREQ + k x 8 MHz, 41.712 MS/s, 6 samples per
symbol). One sample counter (the tick, 41.712 MHz) times both directions: no clock line between
the downstream and the upstream.

This module replaces the device in the radio process (cmts/radio.py radio_main -> edgephy_main):
the MAC's blocks of TS packets go out as numbered J.83-A randomization groups.

Protocol (little-endian):
  data, UDP 1100, PC -> board: "EPH1" u32 | group u64 | channel mask u32 | for each channel of the
      mask (slot 0..3, ascending), 8 x 188 bytes. Group n goes on the air at tick T0 + n x G
      exactly (G = 9792 in 256-QAM, 13056 in 64-QAM); a group missing in time is sent as 8 null
      packets, so the rule always holds.
  control, UDP 1101: "EPHQ" u32 | nonce u64 -> "EPHR" (REPLY_FMT): tick now, T0, epoch, counters.
      The board sends the upstream results to the address of the last query.
  HTTP 8080: /set?freq=&qam=&mask=&invert=&scale=&att=&us_freq=&us_enable=&us_gate=.

Two kinds of board (board_kind, from its /status): the Fishball 7020 image "cmts" demodulates
the upstream in its FPGA down to the MAC frames (US_GATE=3): the MAC process sends it one command
per MAP interval and gets the frames back (cmts/edge_upstream.py, UDP 1102), and this process
only gives it the time base (base, and the board's clock every second). Any other board (the
Fishball 7010) is downstream only, its upstream off: its raw upstream samples (sdr-cmts up to the
tag edgephy-7010-us) could not be processed correctly next to 4 DS.

Time base: the CMTS keeps its device ticks (TX sample 0 at round(t_start x mcr)); here
device tick = board tick - base, base chosen at start so that the MAC's block 0 begins with group
n0, t_start seconds ahead. DOCSIS timestamps then follow from the group numbers exactly, as from
the B210's sample counter; the network latency never enters them. The board's fixed delay after
its DAC interface (AD9363 interpolation filters, analog) is a constant the ranging absorbs.

Transmission: the board starts silent (attenuation 89.75 dB). The CMTS never lowers it unless
told (--edgephy-att): on the coax of a live network it would transmit."""
import json
import math
import os
import socket
import struct
import threading
import time
import urllib.parse
import urllib.request

import numpy as np

from cmts.radio import ClockShare  # noqa: F401 - the primary's schedule (also a B210's, run_split)

MAGIC_DATA = 0x31485045          # "EPH1"
MAGIC_QUERY = 0x51485045         # "EPHQ"
MAGIC_REPLY = 0x52485045         # "EPHR"
REPLY_FMT = "<IIQQQQIIIIII6I6Q"
REPLY_KEYS = ["magic", "version", "nonce", "tick", "t0", "groups", "epoch", "started", "sample_rate",
              "samples_per_group", "qam", "mask", "fpga_nulls", "fpga_late", "fpga_early", "fpga_resync",
              "fpga_syncerr", "dac_underflows", "rx_ok", "rx_late", "rx_early", "rx_bad", "skipped", "pushed"]
DATA_PORT, CTL_PORT, US_PORT, HTTP_PORT = 1100, 1101, 1102, 8080
SLOTS, SPACING = 4, 8e6
FS = 41.712e6                    # board sample rate = tick rate
SPS = 6
US_DECIM = 4                     # the board's upstream DDC (41.712 -> 10.428 MS/s)
TS_LEN, GROUP = 188, 8
SILENT_ATT = 89.75               # the board's attenuation at start: nothing on the coax
MUTE_S = 3                       # seconds of null groups only, the groups sent in time: TX DMA stuck
SILENT_S = 10                    # a follower without control replies that long: given up (then started again)


SYMRATE = 6.952e6                # EuroDOCSIS downstream symbol rate


def group_samples(qam, sps=SPS):
    """Samples of one J.83-A randomization group (8 TS packets, 204 bytes each after RS) at sps per symbol."""
    return GROUP * 204 * 8 // {64: 6, 256: 8}[qam] * sps


def ds_plan(freqs, spacing=SPACING, nslots=SLOTS):
    """The board's channel layout for the CMTS's downstream frequencies (MAC order, primary
    first): (frequency of slot 0, slot of each channel, channel mask). The board's channels are
    nslots adjacent ones (4 on the 7020; its /status says), FREQ + k x 8 MHz."""
    if not freqs or len(freqs) > nslots:
        raise ValueError(f"edge PHY : 1 à {nslots} canaux descendants par carte ({len(freqs)} demandés)")
    if abs(spacing - SPACING) > 1:
        raise ValueError("edge PHY : canaux espacés de 8 MHz uniquement (--ds-spacing 8e6)")
    f0 = min(freqs)
    slots = []
    for f in freqs:
        k = (f - f0) / SPACING
        if abs(k - round(k)) > 1e-6 or round(k) >= nslots:
            raise ValueError(f"edge PHY : {f / 1e6:.3f} MHz hors des {nslots} canaux contigus à partir de "
                             f"{f0 / 1e6:.3f} MHz")
        slots.append(int(round(k)))
    if len(set(slots)) != len(slots):
        raise ValueError("edge PHY : deux canaux sur la même fréquence")
    return f0, slots, sum(1 << s for s in slots)


def ds_load(nch, qam, mtu=1500):
    """What the downstream costs a board: (groups/s, Ethernet frames/s, Mbit/s). One datagram per
    group (16 + 8 x 188 bytes per channel), cut into IP fragments of mtu - 20 bytes. The ARM of a
    7010 stops near 23,000 frames/s, whatever their size (its session, 2026-11-27: 6 DS in
    64-QAM, 22,400 frames/s, pass; 5 DS in 256-QAM, 25,600, 9.5 % of the groups late; 6 DS in
    256-QAM, 29,800, its daemon fell): the frames count, not the bytes."""
    gps = SYMRATE * {64: 6, 256: 8}[qam] / (GROUP * 204 * 8)
    size = 16 + GROUP * TS_LEN * nch + 8                    # (+ the UDP header)
    frames = -(-size // (mtu - 20))
    return gps, gps * frames, gps * size * 8 / 1e6


def pack_group(g, mask, by_slot):
    """One data datagram: group g, by_slot[s] = (8, 188) uint8 for each slot s of the mask."""
    parts = [struct.pack("<IQI", MAGIC_DATA, g, mask)]
    for s in range(mask.bit_length()):
        if mask >> s & 1:
            parts.append(np.ascontiguousarray(by_slot[s], np.uint8).tobytes())
    return b"".join(parts)


def parse_reply(data):
    n = struct.calcsize(REPLY_FMT)
    if len(data) < n:
        return None
    r = dict(zip(REPLY_KEYS, struct.unpack(REPLY_FMT, data[:n])))
    return r if r["magic"] == MAGIC_REPLY else None


class Control:
    """The control link: queries, and the board's tick against the host's perf_counter (best round
    trips; the board's oscillator drifts a few ppm against the host's, refitted every second)."""

    def __init__(self, host, port=CTL_PORT, iface=None):
        self.addr = (host, port)
        self.s = bind_iface(socket.socket(socket.AF_INET, socket.SOCK_DGRAM), iface)
        self.s.settimeout(0.2)
        self.nonce = 0
        self.ref = None                       # (host perf_counter, board tick) of a good round trip
        self.rate = FS                        # board ticks per host second
        self._pts = []                        # recent (host, tick) of good round trips

    def query(self):
        """One round trip -> the reply dict with 'rtt' and 'host' (perf_counter at mid-trip), or None."""
        self.nonce += 1
        t1 = time.perf_counter()
        self.s.sendto(struct.pack("<IQ", MAGIC_QUERY, self.nonce), self.addr)
        while True:
            try:
                data, _ = self.s.recvfrom(1024)
            except (socket.timeout, OSError):
                return None
            t2 = time.perf_counter()
            r = parse_reply(data)
            if r is not None and r["nonce"] == self.nonce:
                r["rtt"], r["host"] = t2 - t1, (t1 + t2) / 2
                return r

    def fit(self, n=5):
        """n round trips: the best one becomes a clock point. -> its reply (None: no answer)."""
        best = None
        for _ in range(n):
            r = self.query()
            if r is not None and (best is None or r["rtt"] < best["rtt"]):
                best = r
        if best is None:
            return None
        self._pts.append((best["host"], best["tick"]))
        self._pts = [p for p in self._pts if best["host"] - p[0] < 60.0][-120:]
        if len(self._pts) >= 5 and self._pts[-1][0] - self._pts[0][0] > 4.0:
            a = np.array(self._pts, np.float64)
            k, c = np.polyfit(a[:, 0] - a[-1, 0], a[:, 1] - a[-1, 1], 1)
            self.rate = float(k)
            self.ref = (float(a[-1, 0]), float(a[-1, 1] + c))
        else:
            self.rate = best["sample_rate"] or FS
            self.ref = (best["host"], float(best["tick"]))
        return best

    def tick_at(self, host_t):
        return self.ref[1] + (host_t - self.ref[0]) * self.rate

    def host_at(self, tick):
        return self.ref[0] + (tick - self.ref[1]) / self.rate

    def close(self):
        self.s.close()


def bind_iface(s, iface):
    """The socket on that network interface (SO_BINDTODEVICE): a host with Wi-Fi and wired links
    on the board's subnet would otherwise send its 205 Mbit/s of groups over the Wi-Fi."""
    if iface:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, iface.encode())
    return s


def configure(host, settings, port=HTTP_PORT, timeout=3.0):
    """HTTP /set on the board; -> its answer (text)."""
    q = urllib.parse.urlencode(settings)
    with urllib.request.urlopen(f"http://{host}:{port}/set?{q}", timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def ports():
    """(data, control, upstream, HTTP) ports of the board; SDR_CMTS_EDGEPHY_PORTS for the tests."""
    import os
    if os.environ.get("SDR_CMTS_EDGEPHY_PORTS"):
        v = [int(x) for x in os.environ["SDR_CMTS_EDGEPHY_PORTS"].split(",")]
        return tuple(v[:4])
    return DATA_PORT, CTL_PORT, US_PORT, HTTP_PORT


def board_info(host, port=HTTP_PORT, timeout=3.0):
    """What the board's /status says: kind 'bursts' (it demodulates the upstream itself: the 7020
    image "cmts", us.bursts.present = 1) or 'ds-only' (a 7010, or a /status that is not JSON),
    slots (downstream channels its image can send, ds.slots, 4 when not said), id (board.id: the
    MAC address of its eth0, '' when not said), max_fps (ds.max_frames_per_s: the Ethernet frames
    its daemon can take, None when not said). Raises OSError when the board does not answer."""
    st = status_text(host, port, timeout)
    out = dict(kind="ds-only", slots=SLOTS, id="", max_fps=None, us_channels=0)
    if isinstance(st, dict):
        b = (st.get("us") or {}).get("bursts") or {}
        if isinstance(b, dict) and b.get("present"):
            out["kind"] = "bursts"
            try:                               # upstream channels its image demodulates (us.channels: 1 or 2)
                out["us_channels"] = max(1, int((st.get("us") or {}).get("channels", 1)))
            except (TypeError, ValueError, AttributeError):
                out["us_channels"] = 1
        try:
            out["slots"] = max(1, int((st.get("ds") or {}).get("slots", SLOTS)))
        except (TypeError, ValueError, AttributeError):
            pass
        out["id"] = str((st.get("board") or {}).get("id", "") or "") if isinstance(st.get("board"), dict) else ""
        try:
            v = (st.get("ds") or {}).get("max_frames_per_s")
            out["max_fps"] = int(v) if v else None
        except (TypeError, ValueError, AttributeError):
            pass
    return out


def board_kind(host, port=HTTP_PORT, timeout=3.0):
    return board_info(host, port, timeout)["kind"]


def follow_step(n_ideal, next_n, hyst=0.75):
    """A follower's first group number for a block: (number, action). n_ideal: where the
    primary's schedule puts the block on this board (groups, fractional); next_n: the number
    after the previous block's last group. action +1: one number skipped (its FPGA sends 8 null
    packets there: the block later by one group), -1: one group to drop from the block (earlier
    by one group), 0: none; 2: resynchronized (too far off, or the first block)."""
    if next_n is None or abs(n_ideal - next_n) > 4:
        return int(round(n_ideal)), 2
    err = n_ideal - next_n
    if err > hyst:
        return next_n + 1, 1
    if err < -hyst:
        return next_n, -1
    return next_n, 0


def mdns_resolve(name, timeout=1.0, tries=3, server=("224.0.0.251", 5353)):
    """IPv4 address of `name` (a .local name) by a multicast DNS query, as a "legacy unicast" one
    (RFC 6762 6.7: from a port other than 5353, the responder answers to it directly): no
    avahi / nss-mdns needed on the host (the 9500 has neither); a board's avahi answers for its
    hostname (the Fishball 7020: fishball7020.local). None when nothing answers."""
    qname = b"".join(bytes([len(x)]) + x.encode() for x in name.rstrip(".").split(".")) + b"\0"
    qid = int.from_bytes(os.urandom(2), "big")
    query = struct.pack(">HHHHHH", qid, 0, 1, 0, 0, 0) + qname + struct.pack(">HH", 1, 0x8001)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
        s.settimeout(timeout)
        for _ in range(tries):
            s.sendto(query, server)
            try:
                while True:
                    d, _src = s.recvfrom(1500)
                    ip = _mdns_a(d, qname)
                    if ip:
                        return ip
            except socket.timeout:
                continue
    finally:
        s.close()
    return None


def _mdns_a(d, qname):
    """The A record of `qname` in a DNS answer, or None."""
    def skip_name(i):
        while i < len(d):
            n = d[i]
            if n == 0:
                return i + 1
            if n & 0xC0 == 0xC0:
                return i + 2
            i += 1 + n
        return len(d)

    def read_name(i, depth=0):
        out = b""
        while i < len(d) and depth < 8:
            n = d[i]
            if n == 0:
                return out + b"\0"
            if n & 0xC0 == 0xC0:
                return out + read_name(((n & 0x3F) << 8) | d[i + 1], depth + 1)
            out += d[i:i + 1 + n]
            i += 1 + n
        return out

    if len(d) < 12:
        return None
    _id, flags, qd, an, ns, ar = struct.unpack(">HHHHHH", d[:12])
    if not flags & 0x8000:                            # a query, not an answer
        return None
    i = 12
    for _ in range(qd):
        i = skip_name(i) + 4
    for _ in range(an + ns + ar):
        nm = read_name(i)
        i = skip_name(i)
        if i + 10 > len(d):
            return None
        typ, _cls, _ttl, rdlen = struct.unpack(">HHIH", d[i:i + 10])
        i += 10
        if typ == 1 and rdlen == 4 and nm.lower() == qname.lower():
            return socket.inet_ntoa(d[i:i + 4])
        i += rdlen
    return None


def resolve_host(h, log=print):
    """A board's address: as given, or, for a name, resolved (a .local name by mDNS, see
    mdns_resolve; others by the system). SystemExit when it cannot be found."""
    try:
        socket.inet_aton(h)
        return h
    except OSError:
        pass
    ip = mdns_resolve(h) if h.endswith(".local") else None
    if ip is None:
        try:
            ip = socket.gethostbyname(h)
        except OSError:
            ip = None
    if ip is None:
        raise SystemExit(f"--edgephy-host : {h} introuvable" + (" (pas de réponse mDNS : carte éteinte, ou son avahi "
                                                                "arrêté ?)" if h.endswith(".local") else ""))
    log(f"edge PHY {h} : {ip}")
    return ip


def board_settings(p):
    """The /set parameters for the radio parameters p (sdr_cmts.py run_split)."""
    s = dict(freq=int(round(p["ep_freq0"])), qam=p["qams"][0], mask=p["ep_mask"], invert=int(bool(p["invert"])),
             scale=f"{p['scale']:.4f}")
    # (diagnostic: SDR_CMTS_EP_MASK="host=0xb,...": some of a board's channels left off the air while the
    # MDD / RCC still announce them, e.g. to tell an I/Q image from LO leakage)
    for item in filter(None, os.environ.get("SDR_CMTS_EP_MASK", "").split(",")):
        h, _, mk = item.partition("=")
        if h.strip() == p.get("ep_host"):
            s["mask"] = p["ep_mask"] & int(mk, 0)
    if p.get("ep_us_freq"):                    # (the 7020 image: the bursts' results, no samples)
        s.update(us_freq=int(round(p["ep_us_freq"])), us_enable=1, us_gate=3,
                 # second upstream channel (image with two us_front), 0 = none
                 us_freq1=int(round(p.get("ep_us_freq1") or 0)))
    else:
        s["us_enable"] = 0                     # (downstream only: a 7010, or --no-edgephy-us)
    if p.get("ep_att") is not None:
        s["att"] = f"{p['ep_att']:.2f}"
    return s


def describe(p, r):
    att = p.get("ep_att")
    return (f"edge PHY {p['ep_host']} : DS {len(p['ep_slots'])} canaux à partir de {p['ep_freq0'] / 1e6:.3f} MHz "
            f"(masque {p['ep_mask']:#x}), {p['qams'][0]}-QAM, {r['sample_rate'] / 1e6:.3f} MS/s, "
            f"{r['samples_per_group']} éch./groupe ; "
            + (f"US {p['ep_us_freq'] / 1e6:.2f} MHz"
               + (f" et {p['ep_us_freq1'] / 1e6:.2f} MHz" if p.get("ep_us_freq1") else "")
               + " démodulé(s) par la carte ; " if p.get("ep_us_freq")
               else "descendant seul ; ")
            + (f"atténuation {att:.2f} dB" if att is not None else
               "atténuation laissée telle quelle (89,75 dB au démarrage de la carte : rien sur le câble)"))


def edgephy_main(p, pk, q, stop_ev, log, clock=None):
    """The radio process's loop with an edge PHY board (radio_main calls it, p["driver"] ==
    "edgephy"): same messages to the MAC process as with a B210 ('started', 'status', 'log',
    'fatal'), 'started' with the time base of the board too. pk: the PacketRing of TS blocks.

    Several boards (sdr_cmts.py, --edgephy-host a,b,...): one radio process each. The primary
    (p["follow"] false) carries the DOCSIS time base and publishes its schedule in `clock`
    (ClockShare); a follower numbers its groups so that its block k goes on the air when the
    primary's does, on its own clock (its own tick, T0, sample rate): a number skipped when it
    would be more than 3/4 of a group early (its FPGA sends 8 null packets), a group dropped
    from the block (the one with the most null packets) when as late. The offset between the
    boards stays within ~180 us, far inside the modem's resequencing window."""
    host = p["ep_host"]
    follow = bool(p.get("follow"))
    tag = p.get("ep_tag", "EDGEPHY")
    share = ClockShare(clock) if clock is not None else None
    ports = p.get("ep_ports", (DATA_PORT, CTL_PORT, US_PORT))
    mcr, t_start = p["mcr"], p["t_start"]
    lead_s = p.get("ep_lead_s", 0.015)        # groups handed over this long before their air time
    # spacing of the data datagrams, in group air times (SDR_CMTS_EDGE_PACE, 0 = back to back as before);
    # not for a block with less than pace_min_s of margin left
    pace = float(os.environ.get("SDR_CMTS_EDGE_PACE", "0.5"))
    pace_min_s = 0.004
    stop = threading.Event()
    if p.get("ep_http", HTTP_PORT):
        try:
            ans = configure(host, board_settings(p), port=p.get("ep_http", HTTP_PORT))
            log(f"[{tag}] réglages envoyés à {host} : {ans.strip()[:200]}")
        except Exception as e:                 # noqa: BLE001 - reported to the main process
            q.put(("fatal", f"edge PHY {host} : réglage HTTP impossible ({e})"))
            return
    iface = p.get("ep_iface")
    ctl = Control(host, ports[1], iface)
    r = None
    t_end = time.monotonic() + 10
    while time.monotonic() < t_end and not stop_ev.value:
        r = ctl.fit(20)
        if r is not None and r["started"]:
            break
        time.sleep(0.2)                        # (a new qam or invert restarts the core: new T0)
    if r is None or not r["started"]:
        q.put(("fatal", f"edge PHY {host} : pas de réponse de contrôle (UDP {ports[1]}) ou cœur arrêté ; "
                        f"image edgephy chargée ? (sh /boot/bascule.sh edgephy)"))
        return
    rate = float(r["sample_rate"])            # this board's ticks per second (a follower's may differ)
    sps_b = int(round(rate / SYMRATE))
    G = group_samples(p["qams"][0], sps_b)
    err = None
    if not follow and abs(rate - mcr) > 1:
        err = f"cadence {r['sample_rate']} au lieu de {mcr:.0f}"
    elif abs(rate - sps_b * SYMRATE) > 1:
        err = f"cadence {r['sample_rate']} : pas un nombre entier d'échantillons par symbole"
    elif r["samples_per_group"] != G:
        err = f"{r['samples_per_group']} éch./groupe au lieu de {G} (modulation ?)"
    elif r["qam"] not in (0, p["qams"][0]) or (r["mask"] and r["mask"] != board_settings(p)["mask"]):
        err = f"carte en {r['qam']}-QAM masque {r['mask']:#x}, attendu {p['qams'][0]} / {board_settings(p)['mask']:#x}"
    if err:
        q.put(("fatal", f"edge PHY {host} : {err}"))
        return
    log(f"[{tag}] {describe(p, r)}")
    log(f"[{tag}] horloge : aller-retour {r['rtt'] * 1e3:.2f} ms, epoch {r['epoch']}, T0 {r['t0']}")
    T0, epoch = r["t0"], r["epoch"]
    gpb = p["pk_shape"][1] // GROUP            # groups per MAC block
    by_ch = {s: i for i, s in enumerate(p["ep_slots"])}
    mask = p["ep_mask"]
    sd = bind_iface(socket.socket(socket.AF_INET, socket.SOCK_DGRAM), iface)
    sd.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 << 20)
    data_addr = (host, ports[0])
    counters = dict(U=0, L=0, O=0, sent=0, skipped=0)
    st = dict(m_min=float("inf"), board=r)
    fol = dict(err=0.0, ins=0, drop=0, resync=0, next=None, seq=None)     # (a follower's realignment)
    if follow:
        # a follower: the primary's schedule, once it has published it
        t_end = time.monotonic() + 10
        while share is None or share.host_of_block(0) is None:
            if stop_ev.value or time.monotonic() > t_end:
                q.put(("fatal", f"edge PHY {host} : pas d'horaire de la carte principale"))
                return
            time.sleep(0.01)
        n0 = air0 = base = None
        wall0 = time.time() + share.host_of_block(0) - time.perf_counter()
        q.put(("started", wall0, None))
        log(f"[{tag}] émission calée sur la carte principale, {gpb} groupes par bloc, avance {lead_s * 1e3:.0f} ms")
    else:
        # time base: the MAC's block 0 = group n0, t_start ahead; device tick = board tick - base
        now = time.perf_counter()
        n0 = math.ceil((ctl.tick_at(now) + t_start * mcr - T0) / G)
        air0 = T0 + n0 * G
        tick0 = round(t_start * mcr)
        base = air0 - tick0
        if share is not None:
            share.publish(ctl.ref[0], ctl.ref[1], ctl.rate, air0, gpb * G)
        wall0 = None

    def wall_of_air0():
        """Unix time of the board tick air0 (device tick tick0: TX sample 0), on its clock as fitted now."""
        return time.time() + (air0 - ctl.tick_at(time.perf_counter())) / mcr

    if not follow:
        wall0 = wall_of_air0()
        q.put(("started", wall0, base))
        rx_how = "démodulée par la carte (processus MAC)" if p.get("ep_us_freq") else "aucune"
        log(f"[{tag}] émission : bloc 0 = groupe {n0} (tick {air0}), {gpb} groupes par bloc, avance "
            f"{lead_s * 1e3:.0f} ms, espacement {pace:g} groupe ; réception montante {rx_how}")

    def ctl_loop():
        nonlocal T0, epoch
        last_log = time.monotonic()
        prev = dict(r)
        sent_prev, mute_s = counters["sent"], 0
        t_reply = time.monotonic()
        while not stop.is_set():
            time.sleep(1.0)
            rr = ctl.fit(3)
            if rr is None:
                log(f"[{tag}] !! pas de réponse de contrôle de {host}")
                if follow and time.monotonic() - t_reply > SILENT_S:
                    # (rebooted or unplugged: its process stops, the MAC starts it again, sdr_cmts.py)
                    q.put(("fatal", f"edge PHY {host} : muette depuis {time.monotonic() - t_reply:.0f} s"))
                    stop.set()
                    return
                continue
            t_reply = time.monotonic()
            if rr["t0"] != T0 or rr["epoch"] != epoch:
                # the primary carries the DOCSIS time: it cannot follow, the CMTS starts again; a
                # follower only has to be set up again on the primary's schedule (sdr_cmts.py)
                q.put(("fatal", f"edge PHY {host} : le cœur a redémarré (epoch {epoch} -> {rr['epoch']}, nouveau T0) ; "
                                + ("la suiveuse est relancée" if follow
                                   else "le temps DOCSIS ne peut pas suivre, redémarrage du CMTS")))
                stop.set()
                return
            st["board"] = rr
            if share is not None and not follow:
                share.publish(ctl.ref[0], ctl.ref[1], ctl.rate, air0, gpb * G)
            d = {k: rr[k] - prev[k] for k in ("fpga_nulls", "fpga_late", "rx_late", "dac_underflows")}
            counters["U"] += d["dac_underflows"]
            # groups handed over in time, but the board's core encoding only null groups: its TX DMA
            # stuck. A daemon started again without the board being restarted (S99 after a crash,
            # a restart) never takes the stream again (sessions of the 7010 / 7020, 2026-11-27):
            # said plainly instead of waiting on a silent coax
            d_groups, d_sent = rr["groups"] - prev["groups"], counters["sent"] - sent_prev
            sent_prev = counters["sent"]
            if d_groups > 0 and d_sent >= d_groups // 2 and d["fpga_nulls"] >= 0.9 * d_groups:
                mute_s += 1
            else:
                mute_s = 0
            if mute_s >= MUTE_S:
                q.put(("fatal", f"edge PHY {host} : la carte reçoit les groupes mais n'émet que des paquets nuls depuis "
                                f"{mute_s} s ({d['fpga_nulls']} nuls sur {d_groups} groupes) : DMA d'émission bloqué, "
                                f"démon relancé sans redémarrage de la carte ? Redémarrer la carte (reboot)"))
                stop.set()
                return
            if (any(d.values()) and time.monotonic() - last_log > 5) or time.monotonic() - last_log > 300:
                last_log = time.monotonic()
                log(f"[{tag}] carte : groupes nuls +{d['fpga_nulls']}, en retard +{d['fpga_late']} (FPGA) / "
                    f"+{d['rx_late']} (démon), sous-débits DAC +{d['dac_underflows']} ; aller-retour "
                    f"{rr['rtt'] * 1e3:.2f} ms, dérive {(ctl.rate / rate - 1) * 1e6:+.2f} ppm"
                    + (f" ; recalage sur la principale : écart {fol['err'] * G / rate * 1e6:+.0f} µs, groupes "
                       f"+{fol['ins']} / -{fol['drop']}, resynchronisations {fol['resync']}" if follow else ""))
            prev = rr

    def watch_stop():
        while not stop_ev.value and not stop.is_set():
            time.sleep(0.1)
        stop.set()

    workers = [threading.Thread(target=f, daemon=True) for f in (ctl_loop, watch_stop)]
    for t in workers:
        t.start()
    t_status = time.monotonic()
    g_s = G / rate                             # (the same on every board: 8 TS packets on the air)
    if follow:
        from cmts.radio import regroup

    def follower_first(seq, blk):
        """A follower: the block's first group number on this board, the block regrouped if need be."""
        h = share.host_of_block(seq)
        if h is None:
            h = share.host_of_block(seq)                    # (the primary writing it: once more)
        if h is None:
            return None, blk
        n_ideal = (ctl.tick_at(h) - T0) / G
        nxt = fol["next"] if fol["seq"] is not None and seq == fol["seq"] + 1 else None
        n_first, act = follow_step(n_ideal, nxt)
        if act == -1 and blk.shape[1] >= 2 * GROUP:
            blk = regroup(blk, -1)
            fol["drop"] += 1
        elif act == 1:
            fol["ins"] += 1
        elif act == 2:
            fol["resync"] += 1
        fol["err"] = n_ideal - n_first
        fol["seq"], fol["next"] = seq, n_first + blk.shape[1] // GROUP
        return n_first, blk

    try:
        while not stop.is_set():
            blk = pk.get()
            if blk is None:
                continue
            seq = pk.last_seq
            if follow:
                n_first, blk = follower_first(seq, blk)
                if n_first is None:
                    continue
            else:
                n_first = n0 + seq * gpb
            ng = blk.shape[1] // GROUP
            air = T0 + n_first * G
            wait = ctl.host_at(air - lead_s * rate) - time.perf_counter()
            if wait > 0:
                if stop.wait(wait):
                    break
            ahead = (air - ctl.tick_at(time.perf_counter())) / rate
            if ahead < 0:                      # late: the board would drop them (null groups)
                counters["L"] += ng
                counters["skipped"] += 1
                continue
            st["m_min"] = min(st["m_min"], ahead)
            # The groups of a block spaced out (pace x a group's air time between two datagrams) instead of
            # sent back to back: each 6 KB group is 5 IP fragments, and a block of 8 at 1 Gbit/s (40 frames in
            # ~0.4 ms) overflowed the receive FIFO of the 7020's Ethernet under load (T93, 2026-12-02: 644
            # overruns in 6 min, each one a group lost). Deadlines from the block's start, so that a late
            # wake-up does not add up; a block already short of margin goes out at once.
            t_blk = time.perf_counter()
            paced = pace > 0 and ahead > pace_min_s
            for j in range(ng):
                if paced and j:
                    dt = t_blk + j * pace * g_s - time.perf_counter()
                    if dt > 0:
                        time.sleep(dt)
                by_slot = {s: blk[i, j * GROUP:(j + 1) * GROUP] for s, i in by_ch.items()}
                sd.sendto(pack_group(n_first + j, mask, by_slot), data_addr)
            counters["sent"] += ng
            if time.monotonic() - t_status > 1.0:
                t_status = time.monotonic()
                q.put(("status", dict(U=counters["U"], L=counters["L"], L_ms=counters["L"] * g_s * 1e3,
                                      O=counters["O"], gap_ms=0.0, margin_ms=st["m_min"] * 1e3,
                                      **({} if follow else dict(wall0=wall_of_air0())))))
                st["m_min"] = float("inf")
    finally:
        stop.set()
        for t in workers:
            t.join(1.0)
        if counters["L"]:
            log(f"!! edge PHY {host} : {counters['L']} groupes envoyés trop tard (~{counters['L'] * g_s * 1e3:.0f} ms de downstream)")
        sd.close()
        ctl.close()


def status_text(host, port=HTTP_PORT, timeout=2.0):
    """The board's /status (JSON when it gives JSON), for diagnostics."""
    with urllib.request.urlopen(f"http://{host}:{port}/status", timeout=timeout) as r:
        t = r.read().decode("utf-8", "replace")
    try:
        return json.loads(t)
    except ValueError:
        return t
