# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 BILLY Rémi - see LICENSE and COMMERCIAL.md
"""The upstream demodulated by the edge PHY board (cmts/edge_upstream.py, Fishball 7020 image
"cmts"), without the board:
  - replay of tests/data/edgephy_us (made by the board's firmware, model/test_edge.py): the MAP
    intervals give the same commands ("EPHM"), to the byte, as the ones its FPGA cores were
    simulated with, the second step with the equalizer taps learnt in the first; their results
    ("USR1", cut into "EPHB" datagrams, some fragmented and out of order) give the 12 frames of
    the Sagem 3686 that BurstDemod decodes from the same bursts;
  - a contention region is one "multi" command; the board's answer to one (3 requests, then the
    end of the window) gives the 3 frames, the command kept until its end;
  - statuses: nothing in a unicast grant -> an empty event (the modem did not answer); a window
    the board could not search (late, overload) -> no event at all;
  - grants before the board's time base is known are not sent;
  - the same through real UDP sockets on localhost, with the lateness of the results measured."""
import json
import os
import socket
import struct
import sys
import threading
import time

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cmts import docsis_mac as mac                    # noqa: E402
from cmts import edge_upstream as eu                  # noqa: E402
from cmts import edgephy_usr as usr                   # noqa: E402

D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "edgephy_us")
ok_all = True


def check(name, ok, detail=""):
    global ok_all
    ok_all &= bool(ok)
    print(f"{'OK ' if ok else 'KO '} {name}" + (f" : {detail}" if detail else ""))


meta = json.load(open(os.path.join(D, "expected.json")))
mac.configure_upstream("atdma", 6)


class Tb:
    tpc = meta["timebase"]["ts_to_tick"]
    off = meta["timebase"]["tick_offset"]

    def tick(self, ts):
        return self.off + ts * self.tpc

    def ts(self, t):
        return (t - self.off) / self.tpc


class Sock:
    def __init__(self):
        self.out = []

    def settimeout(self, t):
        pass

    def sendto(self, d, a):
        self.out.append(d)

    def close(self):
        pass


def ephm_file(k):
    b, i, out = open(os.path.join(D, f"ephm_step{k}.bin"), "rb").read(), 0, []
    while i < len(b):
        n = struct.unpack_from("<I", b, i)[0]
        out.append(b[i + 4:i + 4 + n])
        i += 4 + n
    return out


def messages(k):
    """The USR1 messages of step k, one bytes each."""
    buf, i, out = open(os.path.join(D, f"usr1_step{k}.u64"), "rb").read(), 0, []
    while i < len(buf):
        n = (struct.unpack_from("<Q", buf, i + 16)[0] & 0xFFFFFF) * 8
        out.append(buf[i:i + n])
        i += n
    return out


def ephb(msgs, seq0=0, frag=8192, shuffle=False):
    """Datagrams of the board for these messages (fragments of <= frag bytes)."""
    out, seq = [], seq0
    for m_no, m in enumerate(msgs):
        parts = [(off, m[off:off + frag]) for off in range(0, len(m), frag)]
        if shuffle and len(parts) > 1:
            parts = parts[::-1]
        for off, pl in parts:
            out.append(struct.pack("<6I", eu.MAGIC_BURST, seq, m_no + seq0, off, len(m), 0) + pl)
            seq += 1
    return out


# ---------------------------------------------------------------- replay
sock = Sock()
board = eu.EdgeBoard("x", sock=sock)
ev = []
up = eu.EdgeUpstream(board, Tb(), meta["ms_counts"], ev.append, chan=0, im_slack_us=meta["im_slack_us"])
steps = {s["step"]: [tuple(g) for g in s["grants"]["0"]] for s in meta["steps"]}
up.add_grants(steps[0])
check("avant l'horloge de la carte : rien n'est envoyé", not sock.out and up.stats["before_start"] == 1)
up.set_clock(meta["base"])
up.running = True                                     # (start() would also start the receiving thread)
for k in (0, 1):
    sock.out.clear()
    up.add_grants(steps[k])
    want = ephm_file(k)
    if k == 0:
        check(f"étape {k} : commandes EPHM identiques à l'octet à celles de la simulation des cœurs",
              sock.out == want, f"{len(sock.out)} datagrammes / {len(want)}, "
              f"{sum(map(len, sock.out))} / {sum(map(len, want))} octets")
    else:
        # the taps learnt in step 0 go out without that burst's carrier phase (main tap made real,
        # 2026-11-30); the cores were simulated with them as learnt: same commands but for that rotation
        got_w = np.frombuffer(b"".join(c[8:] for c in sock.out), "<u4").reshape(-1, usr.CMD)
        ref_w = np.frombuffer(b"".join(c[8:] for c in want), "<u4").reshape(-1, usr.CMD)
        same = got_w.shape == ref_w.shape and np.array_equal(np.delete(got_w, range(10, 21), 1),
                                                              np.delete(ref_w, range(10, 21), 1))
        rot_ok = same
        for g_, r_ in zip(got_w, ref_w) if same else ():
            if np.array_equal(g_[10:21], r_[10:21]):
                continue
            t = np.array([((v & 0xffff) ^ 0x8000) - 0x8000 + 1j * (((v >> 16) ^ 0x8000) - 0x8000) for v in r_[10:21].astype(np.int64)]) / usr.Q
            m = t[np.argmax(np.abs(t))]
            rot_ok &= tuple(int(v) for v in g_[10:21]) == usr.taps_words(t * np.conj(m) / abs(m))
        check(f"étape {k} : commandes EPHM identiques à celles de la simulation des cœurs, taps apprises sans leur phase",
              same and rot_ok, f"{len(sock.out)} datagrammes / {len(want)}, mots hors taps identiques {same}, taps {rot_ok}")
    n_msg = 0
    for d in ephb(messages(k), seq0=100 * k, frag=1400 if k else 8192, shuffle=bool(k)):
        m = board.datagram(d)
        if m is not None:
            board.message(m)
            n_msg += 1
    check(f"étape {k} : messages reconstitués" + (" (fragments de 1400 octets à l'envers)" if k else ""),
          n_msg == len(messages(k)), f"{n_msg}/{len(messages(k))}")
    if k == 0:
        check("coefficients appris par la carte gardés pour le modem (SID 5)",
              5 in up.eq and up.eq[5]["w"] is not None and up.eq[5]["n"] == 1)
exp = meta["expected"]["0"]
same = [e.burst is not None and e.burst.frame == bytes.fromhex(x["frame"]) and e.iuc == x["iuc"] and e.sid == x["sid"]
        and e.start_ts == x["start_ts"] for e, x in zip(ev, exp)]
check("12 trames du Sagem identiques à celles de BurstDemod (6 ATDMA 64-QAM, 6 ranging dont 3 à -30 dB)",
      len(ev) == len(exp) == 12 and all(same), f"{sum(same)}/{len(exp)} ; {len(ev)} événements")
errs = [e.err_counts for e in ev if e.burst is not None]
check("instant des rafales : à moins d'un symbole du début de leur grant",
      bool(errs) and max(abs(x) for x in errs) < 10.24e6 / 5.12e6, f"max {max(abs(x) for x in errs):.2f} comptes")
mers = [e.burst.mer for e in ev if e.burst is not None and e.iuc == mac.IUC_ADV_LONG]
check("MER des rafales 64-QAM >= 35 dB", bool(mers) and min(mers) >= 35, f"{min(mers):.1f}-{max(mers):.1f} dB")
check("compteurs : 12 rafales décodées, aucune commande sans réponse",
      up.stats["decoded"] == 12 and up.stats["bursts"] == 12 and not up.stats["no_answer"] and not up.stats["unknown"],
      str(dict(up.stats)))
check("MAP Ack : jusqu'à la fin du dernier intervalle", up.processed_ts == steps[1][-1][1], str(up.processed_ts))


# ---------------------------------------------------------------- statuses
def result_msg(cookie, status, chan=0):
    """A result without a burst: 8 words (header only)."""
    w = [0] * 8
    w[0] = usr.MAGIC_RESULT | status << 32 | (chan & 7) << 44 | cookie << 48
    w[2] = 8                                          # total, in u64 words
    return struct.pack("<8Q", *w)


ev.clear()
sock.out.clear()
t = steps[1][-1][1] + 10000
g = [(t, t + 2048, mac.IUC_STATION_MAINT, 7), (t + 4096, t + 6144, mac.IUC_STATION_MAINT, 8),
     (t + 8192, t + 10240, mac.IUC_STATION_MAINT, 9), (t + 12288, t + 14336, mac.IUC_INIT_MAINT, mac.SID_BROADCAST)]
c0 = up.cookie
up.add_grants(g)
for i, st in enumerate((1, 2, 3, 1)):
    board.message(result_msg(c0 + 1 + i, st))
check("rien dans un grant unicast -> un événement vide ; trop tard / surcharge -> aucun ; rien en IM -> aucun",
      [(e.sid, e.burst) for e in ev] == [(7, None)], str([(e.sid, e.burst) for e in ev]))
check("compteurs par statut", up.stats["none"] == 2 and up.stats["late"] == 1 and up.stats["overload"] == 1,
      str(dict(up.stats)))
ws = np.frombuffer(b"".join(c[8:] for c in sock.out), np.uint32).reshape(-1, usr.CMD)
starts = ws[:, 1].astype(np.int64) + (ws[:, 2].astype(np.int64) << 32)
ends = starts + 4 * ws[:, 3].astype(np.int64)
check("fenêtres de recherche dans l'ordre, sans recouvrement", np.all(starts[1:] >= ends[:-1]),
      f"{starts.tolist()} / {ends.tolist()}")
board.message(result_msg(4321, 0 + 1))
check("résultat d'une commande inconnue : compté, sans événement", up.stats["unknown"] == 1 and len(ev) == 1)

# ---------------------------------------------------------------- contention, cost
sock.out.clear()
t = steps[1][-1][1] + 40000
n_cmd = up.stats["commands"]
up.add_grants([(t, t + 100 * meta["ms_counts"], mac.IUC_REQUEST, mac.SID_BROADCAST)])
check("contention en fin de MAP : gardée pour la MAP suivante", not sock.out and up._held is not None)
up.add_grants([])                                     # (the next MAP)
ws = np.frombuffer(b"".join(c[8:] for c in sock.out), np.uint32).reshape(-1, usr.CMD)
starts = ws[:, 1].astype(np.int64) + (ws[:, 2].astype(np.int64) << 32)
ends = starts + 4 * ws[:, 3].astype(np.int64)
last_opp = Tb().tick(t + 99 * meta["ms_counts"]) + meta["base"] + eu.MF_TICKS
w4 = ws[:, 4] if ws.shape[0] else ws
check("100 opportunités de requête : une seule commande « multi », cherchée jusqu'à la dernière opportunité",
      ws.shape[0] == 1 and up.stats["commands"] - n_cmd == 1 and bool(w4[0] >> 31 & 1)
      and ends[-1] >= last_opp + 15 * usr.SPS * 4, f"{ws.shape[0]} commandes")
# the FPGA's answer to a multi command (its core simulation): 3 requests, then the end of the window
mm = json.load(open(os.path.join(D, "multi", "expected.json")))
cmd_ref = np.fromfile(os.path.join(D, "multi", "cmd.u32"), "<u4")
ev.clear()
up.cookie = mm["cookie"] - 1
ack0 = up.processed_ts
t = steps[1][-1][1] + 60000
up.add_grants([(t, t + 100 * meta["ms_counts"], mac.IUC_REQUEST, mac.SID_BROADCAST)])
up.add_grants([])
rs_ = [r for r in usr.results(open(os.path.join(D, "multi", "usr1.u64"), "rb").read())]
for r in rs_[:-1]:
    up.result(r)
mid = (len(ev), mm["cookie"] in up.pend, up.processed_ts)
up.result(rs_[-1])
check("multi : bit 31 du mot 4 dans la commande de la carte, index des rafales 0..3 dans ses résultats",
      bool(cmd_ref[4] >> 31 & 1) and [r["index"] for r in rs_] == [0, 1, 2, 3] and [r["status"] for r in rs_] == [0, 0, 0, 1])
check("multi : 3 requêtes (SID 11, 12, 13), trames identiques ; commande gardée jusqu'à la fin de fenêtre",
      [e.burst.frame.hex() for e in ev] == mm["frames"] and mid[:2] == (3, True) and mid[2] == ack0
      and mm["cookie"] not in up.pend and up.processed_ts == t + 100 * meta["ms_counts"],
      f"{[e.burst.frame.hex() for e in ev]}, en attente avant la fin {mid[1]}")
check("multi : sujets des requêtes lus par la MAC", [e.burst.info.get("sid") for e in ev] == [11, 12, 13],
      str([e.burst.info for e in ev][:1]))
# a MAP ending in contention, the next one starting with an IM: the region is cut short and the IM's
# window starts im_slack before it (a modem not yet ranged early: 135 us on the 7020, 2026-11-30)
sock.out.clear()
t = steps[1][-1][1] + 90000
ms = meta["ms_counts"]
up.add_grants([(t, t + 80 * ms, mac.IUC_REQUEST, mac.SID_BROADCAST)])
up.add_grants([(t + 80 * ms, t + 128 * ms, mac.IUC_INIT_MAINT, mac.SID_BROADCAST),
               (t + 128 * ms, t + 160 * ms, mac.IUC_REQUEST, mac.SID_BROADCAST)])
ws = np.frombuffer(b"".join(c[8:] for c in sock.out), np.uint32).reshape(-1, usr.CMD)
starts = ws[:, 1].astype(np.int64) + (ws[:, 2].astype(np.int64) << 32)
ends = starts + 4 * ws[:, 3].astype(np.int64)
im0 = Tb().tick(t + 80 * ms) + meta["base"] + eu.MF_TICKS
slack = meta["im_slack_us"] * 1e-6 * 41.712e6
check("IM en tête de MAP après une contention : la contention s'arrête avant, l'IM cherchée dès im_slack plus tôt",
      ws.shape[0] == 2 and ends[0] <= starts[1] and starts[1] <= im0 - 0.9 * slack,
      f"{ws.shape[0]} commandes, IM à {(starts[1] - im0) / 41.712:+.0f} µs de son début" if ws.shape[0] == 2 else "")
up.add_grants([])
rng = np.random.default_rng(1)
diff = 0
for i in range(500):
    L = int(rng.integers(8, 65))
    pre = (rng.choice([-1, 1], L) + 1j * rng.choice([-1, 1], L)) / np.sqrt(2)
    taps = None if i % 3 == 0 else (rng.normal(0, 0.6, 11) + 1j * rng.normal(0, 0.6, 11)) * (3 if i % 7 == 0 else 1)
    kw = dict(k=int(rng.integers(0, 255)), ns=int(rng.integers(0, 17)), mode=int(rng.integers(0, 4)), lcs=bool(i % 2),
              fill=int(rng.integers(0, 65535)), lms=bool(i % 5), chan=int(rng.integers(0, 8)), mu=int(rng.integers(0, 16)),
              multi=i % 4 == 0)
    c = (int(rng.integers(0, 65536)), int(rng.choice([2, 4, 6])))
    pos = (int(rng.integers(0, 1 << 40)), int(rng.integers(0, 1 << 20)), int(rng.integers(1, 65000)),
           int(rng.integers(0, 1 << 15)))
    rho = float(rng.uniform(0.2, 0.9))
    diff += usr.command(*c, pre, *pos, rho=rho, taps=taps, **kw) != usr.command_fast(
        *c, usr.preamble_words(pre), *pos, int(round(rho * 5 * 256)), usr.taps_words(taps), **kw)
check("commandes codées sans numpy identiques à la référence (500 tirages, prises saturées comprises)", diff == 0,
      f"{diff} différentes")
t = steps[1][-1][1] + 100000
t0 = time.perf_counter()
for i in range(200):                                  # an idle MAP of 2 ms: IM + contention
    m0 = t + i * 20480
    up.add_grants([(m0, m0 + 4096, mac.IUC_INIT_MAINT, mac.SID_BROADCAST),
                   (m0 + 4096, m0 + 20480, mac.IUC_REQUEST, mac.SID_BROADCAST)])
per_map = (time.perf_counter() - t0) / 200 * 1e3
check("une MAP calme de 2 ms (IM + contention) coûte < 0,5 ms au fil des blocs TS", per_map < 0.5,
      f"{per_map:.3f} ms")

# ---------------------------------------------------------------- real sockets
PORTS = (42101, 42102)                                # board control, CMTS upstream


class FakeBoard:
    """Receives EPHM on its control port, answers with the recorded results of each step."""

    def __init__(self):
        self.s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.s.bind(("127.0.0.1", PORTS[0]))
        self.s.settimeout(0.1)
        self.got, self.stop = [], threading.Event()
        self.replies = [messages(0), messages(1)]
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        seq = 0
        while not self.stop.is_set():
            try:
                d, _ = self.s.recvfrom(65536)
            except socket.timeout:
                continue
            self.got.append(d)
            if len(self.got) == 1 or len(self.got) == 1 + len(ephm_file(1)):
                for dg in ephb(self.replies.pop(0), seq0=seq, frag=8192):
                    self.s.sendto(dg, ("127.0.0.1", PORTS[1]))
                    seq += 1


fb = FakeBoard()
ev2 = []
board2 = eu.EdgeBoard("127.0.0.1", PORTS[0], PORTS[1])
up2 = eu.EdgeUpstream(board2, Tb(), meta["ms_counts"], ev2.append, im_slack_us=meta["im_slack_us"])
t_wall0 = time.time() - steps[1][-1][1] / 10.24e6 - 0.002      # last interval ended 2 ms ago
up2.set_clock(meta["base"], lambda: t_wall0)
up2.start()
up2.add_grants(steps[0])
t_end = time.monotonic() + 3
while time.monotonic() < t_end and len(ev2) < 1:
    time.sleep(0.01)
up2.add_grants(steps[1])
while time.monotonic() < t_end and len(ev2) < 12:
    time.sleep(0.01)
check("UDP : commandes reçues par la carte, 12 trames identiques revenues par le fil de réception",
      len(ev2) == 12 and all(e.burst.frame == bytes.fromhex(x["frame"]) for e, x in zip(ev2, exp)),
      f"{len(ev2)} événements, {len(fb.got)} datagrammes EPHM")
check("UDP : retard des résultats mesuré sur l'horloge de la carte", 0 < up2.lag_max_ms < 1000 and up2.alive(),
      f"{up2.lag_max_ms:.1f} ms")
up2.stop()
fb.stop.set()
check("arrêt du fil de réception", not up2.alive())
# ---------------------------------------------------------------- the taps kept for a modem's next grant
# (7020, 2026-11-30: taps learnt by a burst that started badly, or drifted over a long one, spoiled
# the next burst; only those of a burst decoded whole and still clean are kept, unit after a failure)
ev_t = []
up3 = eu.EdgeUpstream(eu.EdgeBoard("x", sock=Sock()), Tb(), meta["ms_counts"], ev_t.append, chan=1)
up3.set_clock(meta["base"]); up3.running = True
prof = up3.prof[mac.IUC_ADV_LONG]
up3.eq[5] = dict(w=None, words=usr.UNIT_WORDS, n=0)
pend = eu.Pending(start_ts=0, end_ts=1000, iuc=mac.IUC_ADV_LONG, sid=5, seg=False, gsym=2000.0, prof=prof,
                  tick0=0, nsym=1900, multi=False)


def res_t(taps, frame):
    r = dict(status=0, cookie=1, pos=1000.0, P=20000, level=1 << 20, freq=0.0, mer=30.0, mer128=28.0,
             taps=np.asarray(taps, complex), kind=2, frame=frame)
    if frame is None:
        r.update(fail=5, badcw=0)
    return r


clean = np.zeros(11, complex); clean[5] = 0.9 * np.exp(0.7j); clean[4] = 0.03; clean[6] = -0.02j
noisy = clean.copy(); noisy[3] = 0.25; noisy[7] = 0.2j                     # side taps at about -10 dB
off = clean.copy(); off[3] = 1.2                                          # the strongest tap not the middle one
up3._result(res_t(clean, b"\x00" * 64), pend)
w1 = up3.eq[5]["w"]
check("taps d'une rafale décodée, propres : gardées, tap centrale ramenée au réel",
      w1 is not None and abs(np.angle(w1[5])) < 1e-6 and up3.eq[5]["words"] != usr.UNIT_WORDS)
up3._result(res_t(noisy, b"\x00" * 64), pend)
up3._result(res_t(off, b"\x00" * 64), pend)
check("taps décodées mais trop chargées (−10 dB) ou décentrées : pas gardées, les précédentes restent",
      up3.eq[5]["w"] is w1 and up3.stats["eq_not_kept"] == 2)
up3._result(res_t(clean, None), pend)
check("rafale ratée : retour à l'égaliseur unité", up3.eq[5]["w"] is None and up3.eq[5]["words"] == usr.UNIT_WORDS
      and up3.stats["eq_reset"] == 1)
up3._result(res_t(clean, None), pend)
check("rafale ratée depuis l'unité : rien gardé", up3.eq[5]["w"] is None and up3.stats["eq_not_kept"] == 3)

# ---------------------------------------------------------------- two upstream channels on one board (2026-12-03)
# (the image with two us_front: sdr_cmts.py makes one EdgeUpstream per channel on the same EdgeBoard)
sock4 = Sock()
board4 = eu.EdgeBoard("x", sock=sock4)
ev_c = {0: [], 1: []}
ups = [eu.EdgeUpstream(board4, Tb(), meta["ms_counts"], ev_c[c].append, chan=c, im_slack_us=meta["im_slack_us"])
       for c in (0, 1)]
for u in ups:
    u.set_clock(meta["base"])
    u.running = True
check("deux canaux sur une carte : chacun enregistré sous son numéro", board4.chans == {0: ups[0], 1: ups[1]})
t = steps[1][-1][1] + 100000
sent = {}
for c, sid in ((0, 7), (1, 8)):
    sock4.out.clear()
    ups[c].add_grants([(t, t + 2048, mac.IUC_STATION_MAINT, sid)])
    words = np.frombuffer(b"".join(d[8:] for d in sock4.out), "<u4").reshape(-1, usr.CMD)
    sent[c] = [int(w[0]) for w in words]
check("canal de chaque commande : celui de son récepteur (bits 22:20 du mot 0)",
      all(len(sent[c]) == 1 and (sent[c][0] >> 20) & 7 == c for c in (0, 1)),
      str({c: [hex(w) for w in sent[c]] for c in (0, 1)}))
for c in (1, 0):
    board4.message(result_msg(sent[c][0] & 0xffff, 1, chan=c))       # "none": nothing in the grant
check("résultat de chaque canal rendu à son récepteur seulement",
      [(e.iuc, e.sid) for e in ev_c[0]] == [(mac.IUC_STATION_MAINT, 7)]
      and [(e.iuc, e.sid) for e in ev_c[1]] == [(mac.IUC_STATION_MAINT, 8)],
      f"canal 0 {[(e.iuc, e.sid) for e in ev_c[0]]}, canal 1 {[(e.iuc, e.sid) for e in ev_c[1]]}")

print("PASS" if ok_all else "FAIL")
sys.exit(0 if ok_all else 1)
