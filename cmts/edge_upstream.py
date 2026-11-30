# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 BILLY Rémi - see LICENSE and COMMERCIAL.md
"""The upstream demodulated by the edge PHY board itself (Fishball 7020, image "cmts", the
board's firmware in ~/claude/Pluto-7020/firmware/cmts_us): no upstream samples on the network,
the CPU does the MAC only. Same interface as cmts.usproc.RemoteUpstream, for sdr_cmts.py.

Every MAP interval becomes a command to the FPGA (cmts/edgephy_usr.py: preamble, search window,
length, Reed-Solomon layout, equalizer taps), sent on the board's control port ("EPHM"). The board
answers each one ("EPHB" datagrams carrying "USR1" messages): the MAC frame, decoded and checked
(Reed-Solomon, header check, bit order), with the burst's arrival, level, carrier offset, MER and
the equalizer taps it learnt (LMS), which go back with that modem's next grant.

What the FPGA does not do: a symbol rate other than 5.12 Msym/s, a 16-QAM preamble (DOCSIS 1.x
TDMA), the other data profile when the grant's does not decode (BurstDemod's alt_iuc), more than
one burst per window except in the contention regions (a "multi" command: every request found,
then an end-of-window message; two requests overlapping in time give the stronger one). The windows of one channel never
overlap: each starts where the previous one ended (an Initial Maintenance window stops at the
next interval; the request slots just before an IM are left to its search).

Time: board tick = device tick + base (cmts/edgephy.py, chosen by the radio process at start);
the FPGA labels its matched filter's output MF_TICKS ticks after the symbol's centre. The results'
lateness (lag_now_ms, for CmtsCore's back-pressure) is measured against the radio process's live
clock of the board (wall time of DOCSIS time 0, refitted every second)."""
import collections
import os
import socket
import struct
import threading
import time

import numpy as np

from cmts import docsis_mac as mac
from cmts import edgephy_usr as usr
from cmts import us_phy
from cmts.upstream import DATA_IUCS, BurstEvent

MAGIC_MAP, MAGIC_BURST = 0x4D485045, 0x42485045       # "EPHM", "EPHB"
EPHB_HDR = struct.Struct("<6I")                        # magic, datagram, message, offset, total, lost
MF_TICKS = 4 * usr.MF_DELAY + 23.5                     # FPGA sample label - centre of the symbol (DDC + matched filter)
SEARCH_RANGED = 16                                     # symbols searched each side of a ranged modem's burst
SEARCH_SM = 48                                         # ... of a station maintenance burst
FULL = 16383.0                                         # ADC full scale at the DDC output
CMDS_PER_DGRAM = 80                                    # 80 x 96 bytes: 7.7 KB per EPHM datagram
# A request region is one "multi" command: the FPGA returns every burst it finds there. An idle
# MAP is all contention (cmts/downstream.py): one command per opportunity (1 mini-slot at 5.12
# Msym/s) made ~80,000 commands/s, beyond the board's queue (4096), and their packing in Python
# held the thread that makes the TS blocks (15 ms per 1.9 ms block, 2026-11-27).
TS_RATE = 10.24e6


class Pending:
    __slots__ = ("start_ts", "end_ts", "iuc", "sid", "seg", "gsym", "prof", "tick0", "nsym", "multi")

    def __init__(self, **k):
        for a, v in k.items():
            setattr(self, a, v)


def bind_iface(s, iface):
    if iface:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, iface.encode())
    return s


class EdgeBoard:
    """The board's result datagrams, reassembled, to the EdgeUpstream of each channel. One socket:
    bound to the upstream port (results come there, from the board), and sending the commands to
    its control port."""

    def __init__(self, host, ctl_port=1101, us_port=1102, iface=None, sock=None):
        self.addr = (host, ctl_port)
        self.sock = sock
        if sock is None:
            self.sock = bind_iface(socket.socket(socket.AF_INET, socket.SOCK_DGRAM), iface)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 << 20)
            self.sock.bind(("", us_port))
        self.sock.settimeout(0.2)
        self.chans = {}
        self.stats = collections.Counter()
        self._parts, self._last_seq = {}, None
        self._stop = threading.Event()
        self._thread = None

    def datagram(self, d):
        """One datagram of the board; -> the message (bytes) once complete, else None."""
        if len(d) < EPHB_HDR.size:
            self.stats["dgram_bad"] += 1
            return None
        mg, seq, msg, off, total, _lost = EPHB_HDR.unpack_from(d)
        if mg != MAGIC_BURST or total > 1 << 20:
            self.stats["dgram_bad"] += 1
            return None
        if self._last_seq is not None and seq != (self._last_seq + 1) & 0xFFFFFFFF:
            self.stats["dgram_lost"] += 1
        self._last_seq = seq
        pl = d[EPHB_HDR.size:]
        if off == 0 and len(pl) == total:
            return pl
        buf, got = self._parts.setdefault(msg, (bytearray(total), set()))
        if len(buf) != total or off + len(pl) > total:
            self.stats["dgram_bad"] += 1
            return None
        buf[off:off + len(pl)] = pl
        got.add((off, len(pl)))
        while len(self._parts) > 16:                       # messages that never completed
            self._parts.pop(next(iter(self._parts)))
            self.stats["msg_incomplete"] += 1
        if sum(n for _, n in got) >= total:
            self._parts.pop(msg, None)
            return bytes(buf)
        return None

    def message(self, m):
        """Result messages to their channel."""
        for r in usr.results(m):
            ch = self.chans.get(r["chan"])
            if ch is None:
                self.stats["no_channel"] += 1
            else:
                ch.result(r)

    def send(self, cmds):
        """Commands (96 bytes each, in time order) to the board, 80 per datagram."""
        for i in range(0, len(cmds), CMDS_PER_DGRAM):
            part = cmds[i:i + CMDS_PER_DGRAM]
            try:
                self.sock.sendto(struct.pack("<II", MAGIC_MAP, len(part)) + b"".join(part), self.addr)
            except OSError:
                self.stats["send_error"] += 1

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="edge-upstream", daemon=True)
            self._thread.start()

    def alive(self):
        return self._thread is not None and self._thread.is_alive()

    def _loop(self):
        while not self._stop.is_set():
            try:
                d = self.sock.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                return
            m = self.datagram(d)
            if m is None:
                continue
            try:
                self.message(m)
            except Exception as e:                          # noqa: BLE001 - one bad message must not stop the upstream
                self.stats["errors"] += 1
                if self.stats["errors"] <= 5 or self.stats["errors"] % 1000 == 0:
                    for c in self.chans.values():
                        c.log(f"[US-FPGA] !! message de la carte illisible ({self.stats['errors']}) : {e!r}")
                        break

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(1.0)
        try:
            self.sock.close()
        except OSError:
            pass


class EdgeUpstream:
    """One upstream channel demodulated by the board (cmts.usproc.RemoteUpstream's interface)."""

    def __init__(self, board, timebase, ms_counts, on_burst, chan=0, symrate=usr.SR, im_slack_us=1000.0, log=print,
                 rho=0.5):
        """ms_counts: mini-slot in 10.24 MHz counts. The commands go out once set_clock() has
        given the time base of the board and start() has run."""
        if abs(symrate - usr.SR) > 1:
            raise ValueError(f"la carte ne démodule que 5,12 Msym/s ({symrate / 1e6:.2f} demandés)")
        self.tb, self.ms_counts, self.on_burst = timebase, ms_counts, on_burst
        self.base = None                               # board tick = device tick + base
        self.wall0 = None                              # () -> Unix time of DOCSIS time 0 (the board's clock)
        self.sym_ticks = usr.SPS * 4                   # ADC samples per symbol
        self.im_slack = im_slack_us * 1e-6 * usr.SR    # symbols
        self.rho, self.log = rho, log
        self.prof = us_phy.profiles()
        self.board, self.chan = board, chan
        board.chans[chan] = self
        self.cookie = 0
        self.pend = collections.OrderedDict()          # cookie -> Pending, in time order
        self.lock = threading.Lock()
        self.prev_end = 0                              # end of the last search window (command ticks)
        self._held = None                              # a MAP's last contention region, sent with the next MAP
        self.eq = {}                                   # SID -> dict(w=taps learnt, n=updates)
        self.stats = collections.Counter()
        self.processed_ts = 0
        self.lag_max_ms = 0.0
        self._lag_recent = (0.0, 0.0)                  # (monotonic time, lag ms) of the last result
        self.timing = {}
        self.running = False
        # per profile, once: whether the FPGA takes its preamble, its words in a command
        self._prew = {i: usr.preamble_words(p.preamble) for i, p in self.prof.items() if self._fpga_preamble(p)}
        # (diagnostic: the Initial Maintenance preamble searched on its first N symbols only, e.g.
        # SDR_CMTS_EDGE_IM_PRE=32: L = 32 like the request slots; the burst is found, not decoded)
        n_im = int(os.environ.get("SDR_CMTS_EDGE_IM_PRE", 0))
        if n_im and mac.IUC_INIT_MAINT in self._prew:
            self._prew[mac.IUC_INIT_MAINT] = usr.preamble_words(self.prof[mac.IUC_INIT_MAINT].preamble[:n_im])
            log(f"[US-FPGA] (diagnostic) préambule IM cherché sur ses {n_im} premiers symboles")
        self._rho_w = int(round(rho * 5 * 256))
        # (diagnostic: instead of the MAP's windows, back-to-back Initial Maintenance searches of
        # SDR_CMTS_EDGE_SWEEP_MS each (< 100 ms: npos under 2^20), their results only logged ([SWEEP]):
        # where an unranged modem's bursts are, whatever the windows)
        self.sweep_ts = int(float(os.environ.get("SDR_CMTS_EDGE_SWEEP_MS", 0)) * 1e-3 * TS_RATE)
        self._sweep_next, self._sweep_ck = None, set()
        self._sweep_im = collections.deque(maxlen=4096)    # (command tick of the IM start, of its end)
        # (diagnostic: SDR_CMTS_EDGE_DUMP_DIR=dir: the data bursts' symbols, dumped by the board, saved there)
        self.dump_dir = os.environ.get("SDR_CMTS_EDGE_DUMP_DIR") or None
        self._dump_meta, self._dumps = {}, 0
        if self.dump_dir:
            os.makedirs(self.dump_dir, exist_ok=True)
            log(f"[US-FPGA] (diagnostic) symboles des rafales de données enregistrés dans {self.dump_dir}")
        if self.sweep_ts:
            log(f"[US-FPGA] (diagnostic) balayage : fenêtres IM de {self.sweep_ts / TS_RATE * 1e3:.0f} ms bout à "
                f"bout, aucune rafale remise à la MAC")
        bad = sorted(i for i in self.prof if i not in self._prew)
        if bad:
            log(f"[US-FPGA] !! profils sans préambule QPSK (IUC {', '.join(map(str, bad))}) : pas de démodulation "
                f"de leurs rafales par la carte")

    @staticmethod
    def _fpga_preamble(p):
        pre = p.preamble
        return 8 <= pre.size <= 64 and np.allclose(np.abs(pre.real), np.abs(pre.imag))

    def set_clock(self, base, wall0=None):
        """base: board tick = device tick + base; wall0: () -> Unix time of DOCSIS time 0."""
        self.base, self.wall0 = base, wall0

    # ------------------------------------------------------------ commands
    def _ctick(self, ts):
        """Command tick (FPGA sample label) of a symbol centred on DOCSIS time ts."""
        return self.tb.tick(ts) + self.base + MF_TICKS

    def _ms_syms(self):
        return int(round(self.ms_counts / TS_RATE * usr.SR))

    def add_grants(self, grants):
        """One MAP's intervals, (start_ts, end_ts, iuc | flags, sid) -> commands to the board."""
        if not self.running or self.base is None:
            self.stats["before_start"] += len(grants)
            return
        g = sorted((s, e, i & mac.IUC_MASK, sid, bool(i & mac.IUC_SEG)) for s, e, i, sid in grants)
        if self.sweep_ts:
            self._sweep(g)
            return
        # The contention region that ends a MAP is commanded with the next MAP: when that one starts
        # with an IM, the region is cut short like within a MAP, else its search window would
        # reach the IM and leave nothing of the IM's early slack (the FPGA's windows never overlap,
        # prev_end). A Sagem not yet ranged arrives 135 us before the IM on the 7020 (2026-11-30):
        # every one of its INIT-RNG-REQs fell into the previous request region's search.
        held = g.pop() if g and g[-1][2] == mac.IUC_REQUEST and g[-1][3] == mac.SID_BROADCAST else None
        if self._held is not None:
            g.insert(0, self._held)
        self._held = held
        cmds, out = [], []
        for k, (s, e, iuc, sid, seg) in enumerate(g):
            p = self.prof.get(iuc)
            if p is None:
                continue
            nx = g[k + 1] if k + 1 < len(g) else None
            # an unranged modem may be early: the request slots just before an IM are left to its search
            if iuc == mac.IUC_REQUEST and nx is not None and nx[2] == mac.IUC_INIT_MAINT:
                e = max(s, e - int(self.im_slack / usr.SR * TS_RATE))
            if iuc == mac.IUC_REQUEST and sid == mac.SID_BROADCAST:
                # the whole region in one command, searched up to its last request opportunity
                n = max(1, -(-(p.burst_symbols(6) + p.guard) // self._ms_syms()))
                k_opp = (e - s) // (n * self.ms_counts)
                if k_opp >= 1:
                    cmds.append((s, s + k_opp * n * self.ms_counts, iuc, sid, False, nx,
                                 s + (k_opp - 1) * n * self.ms_counts))
            else:
                cmds.append((s, e, iuc, sid, seg, nx, s))
        with self.lock:
            for s, e, iuc, sid, seg, nx, last in cmds:
                c = self._command(s, e, iuc, sid, seg, nx, last)
                if c:
                    out.append(c)
        self.stats["commands"] += len(out)
        self.board.send(out)

    def _dump_on(self):
        """(diagnostic) dumps only while the file <dump_dir>/on exists (the modem registers first), 400 at most."""
        t = time.monotonic()
        if t - getattr(self, "_dump_chk", 0.0) > 0.5:
            self._dump_chk, self._dump_flag = t, os.path.exists(os.path.join(self.dump_dir, "on"))
        return self._dump_flag and self._dumps + len(self._dump_meta) < 400

    def _sweep(self, g):
        """(diagnostic, SDR_CMTS_EDGE_SWEEP_MS) back-to-back IM searches up to the end of this MAP."""
        p = self.prof[mac.IUC_INIT_MAINT]
        prew = self._prew.get(mac.IUC_INIT_MAINT)
        if prew is None or not g:
            return
        end = max(e for _s, e, *_ in g)
        for s, e, iuc, *_ in g:                        # the IM intervals' own starts, to compare with
            if iuc == mac.IUC_INIT_MAINT:
                self._sweep_im.append((self._ctick(s), self._ctick(e)))
        if self._sweep_next is None:
            self._sweep_next = g[0][0]
        nsym = p.burst_symbols(68) - p.preamble.size
        rs = dict(k=p.fec_k, ns=2 * p.fec_t, mode=3, lcs=p.last_cw_short, fill=0) if p.fec_t else {}
        out = []
        with self.lock:
            while self._sweep_next < end:
                s = self._sweep_next
                self._sweep_next += self.sweep_ts
                a = max(int(self._ctick(s)), self.prev_end)
                npos = min(int((self._ctick(s + self.sweep_ts) - a) // 4), (1 << 20) - 1)
                if npos < 8:
                    continue
                self.prev_end = a + 4 * npos
                ck = self.cookie = (self.cookie + 1) & 0xFFFF
                self.pend[ck] = Pending(start_ts=s, end_ts=s + self.sweep_ts, iuc=mac.IUC_INIT_MAINT,
                                        sid=mac.SID_BROADCAST, seg=False, gsym=None, prof=p, tick0=a, nsym=nsym,
                                        multi=False)
                self._sweep_ck.add(ck)
                out.append(usr.command_fast(ck, p.bps, prew, a, npos, nsym, p.seed if p.scrambler else 0,
                                            self._rho_w, usr.UNIT_WORDS, lms=False, chan=self.chan, mu=12,
                                            multi=False, **rs))
        self.stats["commands"] += len(out)
        self.board.send(out)

    def _sweep_result(self, r, p):
        st = usr.STATUS[r["status"] & 3]
        self.stats[f"sweep_{st}"] += 1
        if st != "found":
            return
        frame = r.get("frame")
        L = p.prof.preamble.size
        t = 4 * r["pos"]
        near = min(self._sweep_im, key=lambda w: abs(t - w[0]), default=None)
        im = (f", IM la plus proche : début {near[0]:.0f}, rafale à {(t - near[0]) / 41.712:+.1f} µs du début "
              f"(IM de {(near[1] - near[0]) / 41.712:.0f} µs)") if near else ""
        self.log(f"[SWEEP] trouvée au tick {4 * r['pos']} (fenêtre {p.tick0}, +{(4 * r['pos'] - p.tick0) / 41.712e3:.3f} ms) "
                 f"P {r['P']} (rho {r['P'] / (5.0 * L * L):.2f}), niveau {10 * np.log10(max(r['level'], 1) / FULL ** 2):.1f} dBFS, "
                 f"{r['freq']:+.0f} Hz, MER {r.get('mer128', 0):.1f} dB, "
                 + (f"trame {frame[:16].hex()}" if frame is not None else f"échec {r.get('fail')} au mot {r.get('badcw')}")
                 + im)

    def _command(self, s, e, iuc, sid, seg, nx, last=None):
        """last: start of the last request opportunity of a contention region (searched up to it)."""
        p = self.prof[iuc]
        pre, bps = p.preamble, p.bps
        gsym = (e - s) / TS_RATE * usr.SR
        data = iuc in DATA_IUCS
        prew = self._prew.get(iuc)
        if prew is None:
            self.stats["no_preamble"] += 1              # 16-QAM preamble (TDMA): not in the FPGA
            return None
        t0, lo, hi = self._ctick(s), 0.0, 0.0
        if iuc == mac.IUC_INIT_MAINT:
            lo, hi = self.im_slack, max(0.0, gsym - p.burst_symbols(34))
            if nx is not None:                          # never into the next interval
                hi = min(hi + self.im_slack, (nx[0] - s) / TS_RATE * usr.SR - pre.size)
        elif iuc == mac.IUC_STATION_MAINT:
            lo = hi = SEARCH_SM
        else:
            lo = hi = SEARCH_RANGED
            if last is not None and last > s:           # a region of several request opportunities
                hi += (last - s) / TS_RATE * usr.SR
        a = max(int(t0 - lo * self.sym_ticks), self.prev_end)
        npos = int((t0 + hi * self.sym_ticks - a) // 4)
        if npos < 8:
            self.stats["no_window"] += 1
            return None
        self.prev_end = a + 4 * npos
        if data:
            nsym = int(round(gsym)) - p.guard - pre.size
        elif iuc == mac.IUC_REQUEST:
            nsym = p.burst_symbols(6) - pre.size
        else:
            nsym = min(p.burst_symbols(68) - pre.size, max(int(gsym) - p.guard - pre.size, p.burst_symbols(34) - pre.size))
        nsym = max(1, min(nsym, 65000))
        tapw, lms = usr.UNIT_WORDS, False
        learnt = False
        if data and bps > 2 and sid != mac.SID_BROADCAST:
            q = self.eq.setdefault(sid, dict(w=None, words=usr.UNIT_WORDS, n=0))
            tapw, lms, learnt = q["words"], True, q["w"] is not None   # the FPGA starts from them and learns (LMS)
        rs = {}
        if p.fec_t:
            fill = int(round(gsym - p.guard - pre.size)) * bps // 8 if data else 0
            rs = dict(k=p.fec_k, ns=2 * p.fec_t, mode=2 if (seg and fill) else 1 if fill else 3, lcs=p.last_cw_short,
                      fill=fill)
        multi = iuc == mac.IUC_REQUEST and sid == mac.SID_BROADCAST
        ck = self.cookie = (self.cookie + 1) & 0xFFFF
        self.pend[ck] = Pending(start_ts=s, end_ts=e, iuc=iuc, sid=sid, seg=seg, gsym=gsym if data else None, prof=p,
                                tick0=t0, nsym=nsym, multi=multi)
        while len(self.pend) > 8192:
            self.pend.popitem(last=False)
            self.stats["no_answer"] += 1
        c = usr.command_fast(ck, bps, prew, a, min(npos, (1 << 20) - 1), nsym, p.seed if p.scrambler else 0,
                             self._rho_w, tapw, lms=lms, chan=self.chan, mu=13 if learnt else 12, multi=multi, **rs)
        if self.dump_dir and data and self._dump_on():
            # (diagnostic: the board sends the data burst's symbols back instead of decoding them)
            c = bytearray(c)
            c[2] |= 1 << 3                             # bit 19 of word 0: dump
            self._dump_meta[ck] = dict(iuc=iuc, sid=sid, bps=bps, nsym=nsym, seed=p.seed if p.scrambler else 0,
                                       gsym=gsym, lms=lms, **rs)
            c = bytes(c)
        return c

    # ------------------------------------------------------------ results
    def result(self, r):
        """A result of the FPGA for this channel -> an event to on_burst."""
        with self.lock:
            p = self.pend.get(r["cookie"])
            done = p is not None and not (p.multi and r["status"] == 0)    # (multi: kept until its end of window)
            if done:
                del self.pend[r["cookie"]]
            # commands older than this one that never got an answer (lost on the way)
            while p is not None and self.pend:
                ck, q = next(iter(self.pend.items()))
                if q.start_ts >= p.start_ts:
                    break
                self.pend.pop(ck)
                self.stats["no_answer"] += 1
        if p is None:
            self.stats["unknown"] += 1
            return
        t0 = time.perf_counter()
        self._result(r, p)
        c = self.timing.setdefault(f"{p.iuc}{'+' if r['status'] == 0 else '-'}", [0, 0.0])
        c[0] += 1
        c[1] += time.perf_counter() - t0
        if not done:
            return
        self.processed_ts = max(self.processed_ts, p.end_ts)
        if self.wall0 is not None:
            lag = max(0.0, (time.time() - (self.wall0() + p.end_ts / TS_RATE)) * 1e3)
            self.lag_max_ms = max(self.lag_max_ms, lag)
            self._lag_recent = (time.monotonic(), lag)

    def _result(self, r, p):
        meta = self._dump_meta.pop(r["cookie"], None) if self.dump_dir else None
        if meta is not None and r.get("sym") is not None:
            self._dumps += 1
            np.savez(os.path.join(self.dump_dir, f"burst{self._dumps:04d}.npz"), sym=r["sym"], P=r["P"],
                     level=r["level"], f0=r.get("f0", 0.0), tick=4 * r["pos"], agc=r.get("agc", 0.0),
                     slip=r.get("slip", 0.0), mer=r.get("mer", 0.0), freq=r.get("freq", 0.0),
                     taps=np.asarray(r.get("taps", [])), **meta)
            self.stats["dumped"] += 1
            return
        if r["cookie"] in self._sweep_ck:
            self._sweep_ck.discard(r["cookie"])
            return self._sweep_result(r, p)
        st = usr.STATUS[r["status"] & 3]
        if p.multi and st == "none":                       # end of a contention region
            self.stats["region_end"] += 1
            return
        self.stats[st] += 1
        if st == "none":                                   # nothing in a unicast grant: the modem did not answer
            if p.sid != mac.SID_BROADCAST:
                self.on_burst(BurstEvent(p.iuc, p.sid, p.start_ts))
            return
        if st != "found":
            # the window was not searched (command after its window, the board's engine behind):
            # nothing is known of it, nothing is said (as a window UpstreamRx could not process)
            return
        prof, L = p.prof, p.prof.preamble.size
        tick = 4 * r["pos"] - MF_TICKS - self.base        # device tick of the first preamble symbol
        b = us_phy.Burst(iuc=p.iuc, t=0.0, rho=float(r["P"] / (5.0 * L * L)),
                         power_db=float(10 * np.log10(max(r["level"], 1) / FULL ** 2)), freq=float(r["freq"]),
                         mer=float(r["mer128"] if prof.bps == 2 else r["mer"]))
        b.inverted, b.fast = False, True
        b.rs_fixed, b.bitrev = int(r.get("fixed", 0)), bool(r.get("lsb_first"))
        frame = r.get("frame")
        if frame is not None:
            b.frame = frame
            b.info = mac.parse_seg_header(frame) if r["kind"] == 1 else mac.parse_us_frame(frame)
            if r["kind"] == 1 and b.info is not None:
                b.info = dict(kind="SEG", total=len(frame), **b.info)
        else:
            b.error = f"FPGA : échec {r.get('fail')} au mot {r.get('badcw')}"
        # the taps the board learnt over the burst, for this modem's next grant: also from a burst whose
        # first codeword failed, when the equalized data came out clean (MER over the whole burst): the
        # FPGA starts from these taps, and from the unit equalizer its first data symbols are decided
        # before it converges (7020, 2026-11-30: codeword 0 of every 16/64-QAM burst lost, the others
        # good, so no burst ever decoded and the taps were never kept)
        good = frame is not None or r.get("mer", 0.0) >= {4: 16.0, 6: 21.0}.get(prof.bps, 99.0)
        if p.gsym and prof.bps > 2 and p.sid in self.eq and good and "taps" in r:
            q = self.eq[p.sid]
            w = np.asarray(r["taps"])
            # without the burst's own carrier phase (the main tap made real): each burst of a modem
            # starts at another phase, which the board takes from its preamble
            m = w[np.argmax(np.abs(w))]
            if abs(m) > 0:
                w = w * (np.conj(m) / abs(m))
            q["w"], q["n"] = w, q["n"] + 1                  # learnt by the FPGA, for this modem's next grant
            q["words"] = usr.taps_words(q["w"])
        elif p.gsym and prof.bps > 2 and p.sid in self.eq and frame is None and self.eq[p.sid]["w"] is not None:
            # a data burst lost with poor MER from the kept taps: back to the unit equalizer, as the
            # host receiver refits after a failure (taps kept from a long burst stayed wrong: every
            # later burst at 15-17 dB, the upload stopped, 2026-11-30)
            q = self.eq[p.sid]
            q["w"], q["words"] = None, usr.UNIT_WORDS
            self.stats["eq_reset"] += 1
        if p.iuc == mac.IUC_REQUEST and b.frame is None and b.rho < 0.6:
            self.stats["false_pre"] += 1                   # the tail of a data burst just before the request slots
            return
        self.stats["bursts"] += 1
        self.stats["decoded" if b.frame is not None else "undecoded"] += 1
        self.stats["fast"] += 1
        rx_ts = self.tb.ts(tick)
        self.on_burst(BurstEvent(p.iuc, p.sid, p.start_ts, b, rx_ts - p.start_ts, rx_ts))

    # ------------------------------------------------------------ RemoteUpstream's interface
    @property
    def lag_now_ms(self):
        """How late the board's results are (ms): the lateness of the last one, or, when none
        came for a while, how long the oldest unanswered command has been over."""
        t, lag = self._lag_recent
        if self.wall0 is None:
            return 0.0
        with self.lock:
            oldest = next(iter(self.pend.values()), None)
        if oldest is not None and time.monotonic() - t > 0.5:
            lag = max(lag, (time.time() - (self.wall0() + oldest.end_ts / TS_RATE)) * 1e3)
        return max(0.0, lag)

    ring = None
    _own_ring = False
    rx_tick0 = None
    written = 0
    pid = None

    def start(self):
        self.running = True
        self.board.start()

    def stop(self):
        self.running = False
        self.board.stop()

    def alive(self):
        return self.board.alive()

    def push(self, tick, x):
        pass

    def process(self):
        return 0

    def scan_raw(self):
        pass

    def noise_dbfs(self):
        return None


class NoUpstream:
    """No upstream at all (RemoteUpstream's interface): an edge PHY board that only transmits (a
    Fishball 7010, or --no-edgephy-us). The intervals are acknowledged as soon as they are over:
    the MAPs' Ack Time moves on, no modem is heard."""

    ring = None
    _own_ring = False
    rx_tick0 = None
    written = 0
    pid = None
    lag_max_ms = 0.0
    lag_now_ms = 0.0

    def __init__(self):
        self.stats = collections.Counter()
        self.timing = {}
        self.processed_ts = 0
        self.running = False

    def add_grants(self, grants):
        for s, e, _iuc, _sid in grants:
            self.processed_ts = max(self.processed_ts, e)

    def start(self):
        self.running = True

    def stop(self):
        self.running = False

    def alive(self):
        return self.running

    def push(self, tick, x):
        pass

    def process(self):
        return 0

    def scan_raw(self):
        pass

    def noise_dbfs(self):
        return None
