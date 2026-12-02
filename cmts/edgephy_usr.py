# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 BILLY Rémi - see LICENSE and COMMERCIAL.md
"""Commands and results of the upstream burst receiver in the FPGA of the Fishball 7020 edge PHY
(image "cmts"): packing the commands, parsing the result messages, equalizer taps.

The format belongs to the board's firmware (edge-phy repository, us/7020/hls/us_rx.h and
us/7020/hls/us_rs.cpp; this file is its us/7020/cmts/usr.py; https://github.com/TrusterBSW/edge-phy): any change there is made there first, then here.

A command (24 u32, little-endian) per MAP interval: the QPSK preamble, the first ADC tick searched
and how many positions, the data symbols, the scrambler seed, the Reed-Solomon layout (k, 2t, mode:
1 = whole grant, 2 = MTC segment with a shortened last codeword, 3 = MAC frame of a contention or
maintenance burst), the equalizer taps to start from and whether the FPGA learns from there (LMS).
A "multi" command (word 4 bit 31, contention windows) gets one result per burst found in its window
(burst index 0, 1, 2...), then always an end-of-window message (status 1, the next index); a
command arrived after its window gets status 2 alone. Any other command gets one message.
A result message ("USR1", u64 words): the status (0 found, 1 nothing, 2 too late, 3 overload), the
burst's position in matched-filter samples, its level, carrier offset, MER, the MAC frame (or the
coded bytes when a codeword cannot be corrected) and the taps it learnt."""
import struct

import numpy as np

FS, SR = 10.428e6, 5.12e6                      # DDC output, the only symbol rate the FPGA demodulates
SPS = FS / SR
NTAP, CMD = 11, 24                             # equalizer taps, u32 words per command
MF_DELAY = 17                                  # samples (DDC output) of the matched filter
UNIT = np.zeros(NTAP, complex)
UNIT[NTAP // 2] = 1
Q = 1 << 14                                    # taps in Q14
MAGIC_RESULT = 0x31525355                      # "USR1"
STATUS = ("found", "none", "late", "overload")


def command(cookie, bps, pre, tick, npos, nsym, seed, rho=0.5, taps=None, dump=False, k=0, ns=0, mode=0, lcs=False,
            fill=0, lms=False, chan=0, mu=9, multi=False):
    """pre: QPSK preamble symbols; tick: ADC tick of the first position searched; npos: positions
    searched (one per DDC sample); nsym: data symbols; k, ns, mode, lcs, fill: the Reed-Solomon
    layout (ns = 2t parity bytes, lcs = shortened last codeword, fill = data bytes of the grant)."""
    L = len(pre)
    bi = sum(1 << i for i, p in enumerate(pre) if p.real > 0)
    bq = sum(1 << i for i, p in enumerate(pre) if p.imag > 0)
    t = np.round((UNIT if taps is None else taps) * Q)
    w = [cookie & 0xffff | bps << 16 | int(dump) << 19 | (chan & 7) << 20 | int(lms) << 23 | L << 24,
         tick & 0xffffffff, tick >> 32, npos, nsym | seed << 16 | int(multi) << 31,
         bi & 0xffffffff, bi >> 32, bq & 0xffffffff, bq >> 32, int(round(rho * 5 * 256))]
    w += [int(np.clip(v.real, -32768, 32767)) & 0xffff | (int(np.clip(v.imag, -32768, 32767)) & 0xffff) << 16
          for v in t]
    w += [k & 0xff | (ns & 63) << 8 | (mode & 3) << 14 | int(lcs) << 16, fill & 0xffff, mu & 15]
    return struct.pack("<24I", *(w + [0] * (CMD - len(w))))


def results(buf):
    """The result messages of a byte string, one dict each."""
    u = np.frombuffer(buf, "<u8")
    i = 0
    while i + 8 <= u.size:
        w = [int(v) for v in u[i:i + 8]]
        if w[0] & 0xffffffff != MAGIC_RESULT:
            raise ValueError(f"message montant sans en-tête USR1 ({w[0] & 0xffffffff:#x})")
        tot = w[2] & 0xffffff
        if tot <= 0:
            raise ValueError("message montant de longueur nulle")
        st = w[0] >> 32 & 15
        N = w[6] >> 32 & 0xffff
        bps = w[6] >> 48 & 0xff
        r = dict(status=st, E40=w[3] & (1 << 40) - 1, gap=w[0] >> 36 & 1, dump=w[0] >> 37 & 1, cookie=w[0] >> 48,
                 chan=w[0] >> 44 & 7, tick=w[1], P=w[2] >> 24, E=w[3], gain=w[6] & 0xffffffff,
                 level=w[7] & (1 << 48) - 1, nsym=N, bps=bps, index=w[6] >> 56)
        if st == 0:
            t, f0 = w[4] & 0xffffffff, w[4] >> 32
            r["pos"] = w[1] / 4 + t / 65536          # matched filter output samples
            r["f0"] = (f0 - (1 << 32) if f0 >> 31 else f0) / (1 << 32) * SR
            r["decoded"] = w[0] >> 38 & 1
            if r["decoded"]:                         # through us_rs: the frame (or the coded bytes)
                r["rs_ok"], r["kind"], r["lsb_first"] = w[0] >> 39 & 1, w[0] >> 40 & 3, w[0] >> 42 & 1
                plen = w[3] >> 40
                nd = (plen + 7) // 8
                r["fixed"] = w[7] >> 48
                pl = u[i + 8:i + 8 + nd].copy().view(np.uint8)[:plen].tobytes()
                if r["rs_ok"]:
                    r["frame"] = pl
                else:
                    r["bytes"] = np.frombuffer(pl, np.uint8)
                f = int(u[i + 8 + nd + 5 + NTAP]) if i + 8 + nd + 5 + NTAP < u.size else 0
                r["badcw"], r["ncw"], r["fail"] = f & 0xffff, f >> 16 & 0xffff, f >> 32 & 0xff
            else:
                nd = (N + 1) // 2 if r["dump"] else (N * bps + 63) // 64
                d = u[i + 8:i + 8 + nd]
                if r["dump"]:
                    v = d.copy().view("<i2").reshape(-1, 2)[:N]
                    r["sym"] = (v[:, 0] + 1j * v[:, 1]) / 4096
                else:
                    r["bytes"] = d.copy().view(np.uint8)[:N * bps // 8]
            e, c, g, tt, lon = (int(v) for v in u[i + 8 + nd:i + 13 + nd])
            tw = [int(v) for v in u[i + 8 + nd + 5:i + 8 + nd + 5 + NTAP]]

            def s16(v):
                return v - (1 << 16) if v >> 15 else v

            def s32(v):
                return v - (1 << 32) if v >> 31 else v
            r["taps"] = np.array([s16(v & 0xffff) + 1j * s16(v >> 16 & 0xffff) for v in tw]) / Q
            norm = {2: 2, 4: 10, 6: 42}[bps]
            r["mer"] = 10 * np.log10(norm * 4096 ** 2 * max(c & 0xfff, 1) / max(e, 1))
            r["mer128"] = 10 * np.log10(norm * 4096 ** 2 * max(min(c & 0xfff, 128), 1) / max(c >> 12 & (1 << 48) - 1, 1))
            r["freq"] = r["f0"] + s32(g & 0xffffffff) / (1 << 24) / max(N, 1) * SR
            r["agc"] = s32(g >> 32) / (1 << 24)
            r["slip"] = s32(tt & 0xffffffff) / (1 << 24) / SPS      # symbols
            r["last_on"] = lon & 0xffff              # data symbols up to the end of the burst's energy (x 16)
        yield r
        i += tot


# ---------------------------------------------------------------- the same commands, without numpy
# command() above is the firmware's reference; it costs ~100 us (numpy per tap), and the MAC
# sends one command per MAP interval from the thread that makes the TS blocks: the parts that do
# not change (preamble words per profile, tap words per modem) are made once, here.
_CMD = struct.Struct("<24I")


def preamble_words(pre):
    """(L, I signs, Q signs) of a QPSK preamble."""
    bi = sum(1 << i for i, p in enumerate(pre) if p.real > 0)
    bq = sum(1 << i for i, p in enumerate(pre) if p.imag > 0)
    return len(pre), bi, bq


def _q16(v):
    v = int(np.round(v))
    return min(32767, max(-32768, v)) & 0xffff


def taps_words(taps=None):
    """The 11 tap words of a command (None: the unit equalizer)."""
    t = UNIT if taps is None else taps
    return tuple(_q16(v.real * Q) | _q16(v.imag * Q) << 16 for v in np.asarray(t, complex))


UNIT_WORDS = taps_words(None)


def command_fast(cookie, bps, prew, tick, npos, nsym, seed, rho_w, tapw, k=0, ns=0, mode=0, lcs=False, fill=0,
                 lms=False, chan=0, mu=9, multi=False):
    """command() with prew = preamble_words(pre), rho_w = round(rho x 5 x 256), tapw = taps_words(taps)."""
    L, bi, bq = prew
    return _CMD.pack(cookie & 0xffff | bps << 16 | (chan & 7) << 20 | int(lms) << 23 | L << 24,
                     tick & 0xffffffff, tick >> 32, npos, nsym | seed << 16 | int(multi) << 31,
                     bi & 0xffffffff, bi >> 32, bq & 0xffffffff, bq >> 32, rho_w, *tapw,
                     k & 0xff | (ns & 63) << 8 | (mode & 3) << 14 | int(lcs) << 16, fill & 0xffff, mu & 15)
