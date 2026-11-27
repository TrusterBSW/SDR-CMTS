# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 BILLY Rémi - see LICENSE and COMMERCIAL.md
"""Edge PHY output (cmts/edgephy.py, --sdr edgephy) against a simulated board on localhost:
  - channel layout: the MAC's channels (primary first, "around") -> the board's 4 adjacent slots;
  - the radio process loop (edgephy_main) with the CMTS's own ring of TS blocks: every MAC block goes out
    as its groups n0 + seq x (block / 8) + j, each slot carrying its channel's 8 packets, before its
    air tick (T0 + n x G) and not more than the lead earlier;
  - the time base given to the MAC (base: the MAC's block 0 on group n0);
  - a restarted board core (new T0) stops the radio process (fatal) instead of drifting;
  - several boards: the channels split by board, a follower with its own sample rate and a
    drifting oscillator putting each group on the air with the primary's;
  - the whole CMTS on a downstream-only board (a Fishball 7010: upstream off, no command sent),
    then on a Fishball 7020 image "cmts" (/status: us.bursts.present; the upstream commands
    from the MAC process, cmts/edge_upstream.py), then on a 7020 + a 7010 with 6 channels at
    55.616 MS/s (10 DS), then the same board behind two addresses (refused)."""
import collections
import os
import socket
import struct
import sys
import threading
import time
import types

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cmts import edgephy as ep                        # noqa: E402
from cmts.radio import PacketRing                     # noqa: E402

ok_all = True


def check(name, ok, detail=""):
    global ok_all
    ok_all &= bool(ok)
    print(f"{'OK ' if ok else 'KO '} {name}" + (f" : {detail}" if detail else ""))


# ---------------------------------------------------------------- layout
f0, slots, mask = ep.ds_plan([306e6, 298e6, 314e6, 322e6])
check("4 DS autour de 306 : canal 0 à 298, emplacements 1/0/2/3, masque 0xf",
      (f0, slots, mask) == (298e6, [1, 0, 2, 3], 0xF), f"{f0} {slots} {mask:#x}")
check("1 DS : un emplacement", ep.ds_plan([306e6]) == (306e6, [0], 1))
for bad, why in (([298e6, 330e6], "hors des 4 canaux"), ([306e6, 310e6], "pas sur la grille de 8 MHz"),
                 ([1e6 * f for f in (290, 298, 306, 314, 322)], "5 canaux")):
    try:
        ep.ds_plan(bad)
        check(f"refusé : {why}", False)
    except ValueError:
        check(f"refusé : {why}", True)
check("groupe : 9792 éch. en 256-QAM, 13056 en 64-QAM", ep.group_samples(256) == 9792 and ep.group_samples(64) == 13056)

# ---------------------------------------------------------------- simulated board
PORTS = (41100, 41101, 41102)
FS = ep.FS


class Board:
    """Control replies on a tick running at FS from a random origin, records the data
    datagrams with the board tick at arrival; as a 7020 (bursts), answers every upstream command
    with "nothing found"."""

    def __init__(self, qam=256, mask=0xF, host="127.0.0.1", rate=FS, ppm=0.0):
        self.t_origin = time.perf_counter() - 3.7
        self.T0, self.epoch, self.qam, self.mask = 123457, 3, qam, mask
        self.rate, self.true_rate = rate, rate * (1 + ppm * 1e-6)      # (said, and that of its oscillator)
        self.G = ep.group_samples(qam, int(round(rate / ep.SYMRATE)))
        self.groups = {}                       # n -> (tick at arrival, mask, payload)
        self.peer = None
        self.stop = threading.Event()
        self.c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.c.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.c.bind((host, PORTS[1]))
        self.c.settimeout(0.1)
        self.d = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.d.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 << 20)
        self.d.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.d.bind((host, PORTS[0]))
        self.d.settimeout(0.1)
        self.u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.bursts = False                    # 7020 image: commands in, results out, no samples
        self.wedged = False                    # TX DMA stuck: its core encodes null groups only
        self.ephm, self.ephm_from = [], set()
        for f in (self._ctl, self._data):
            threading.Thread(target=f, daemon=True).start()

    def tick(self):
        return int((time.perf_counter() - self.t_origin) * self.true_rate)

    def host_of(self, tick):
        """Host time (perf_counter) at which this board's tick comes, on its own oscillator."""
        return self.t_origin + tick / self.true_rate

    def _ctl(self):
        while not self.stop.is_set():
            try:
                d, addr = self.c.recvfrom(65536)
            except socket.timeout:
                continue
            except OSError:
                return
            magic, nonce = struct.unpack("<IQ", d[:12])
            if magic == 0x4D485045 and self.bursts:      # "EPHM": every command answered "nothing found"
                self.ephm_from.add(addr)
                n, t = struct.unpack_from("<I", d, 4)[0], self.tick()
                rs = []
                for i in range(n):
                    w = struct.unpack_from("<24I", d, 8 + 96 * i)
                    self.ephm.append((t, w))
                    rs.append(struct.pack("<8Q", 0x31525355 | 1 << 32 | (w[0] >> 20 & 7) << 44 | (w[0] & 0xFFFF) << 48,
                                          0, 8, 0, 0, 0, 0, 0))
                r = b"".join(rs)                # (one result message after the other in one datagram)
                self.u.sendto(struct.pack("<6I", 0x42485045, len(self.ephm), len(self.ephm), 0, len(r), 0) + r,
                              (addr[0], PORTS[2]))
                continue
            if magic != ep.MAGIC_QUERY:
                continue
            self.peer = addr[0]
            t = self.tick()
            encoded = max(0, (t - self.T0) // self.G)       # (its core never stops: a group every G ticks)
            vals = [ep.MAGIC_REPLY, 1, nonce, t, self.T0, encoded, self.epoch, 1, int(round(self.rate)), self.G,
                    self.qam, self.mask, encoded if self.wedged else 0] + [0] * 11
            self.c.sendto(struct.pack(ep.REPLY_FMT, *vals), addr)

    def _data(self):
        while not self.stop.is_set():
            try:
                d = self.d.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                return
            magic, g, m = struct.unpack("<IQI", d[:16])
            if magic == ep.MAGIC_DATA:
                self.groups[g] = (self.tick(), m, d[16:])

    def close(self):
        self.stop.set()
        time.sleep(0.3)                         # (its threads out of recv: the ports free again)
        for s in (self.c, self.d, self.u):
            s.close()


board = Board()
NCH, BLOCK = 4, 64
MCR = FS
T_START = 0.2
p = dict(ep_host="127.0.0.1", ep_ports=PORTS, ep_http=0, ep_att=None, ep_freq0=f0, ep_slots=slots, ep_mask=mask,
         ep_us_freq=None, mcr=MCR, t_start=T_START, qams=[256] * NCH, invert=True, scale=0.3,
         pk_shape=(NCH, BLOCK, 5), ep_lead_s=0.015)
pk = PacketRing(NCH, BLOCK, 5)
msgs = []


class Q:
    def put(self, m):
        msgs.append(m)


stop_ev = types.SimpleNamespace(value=0)
logs = []
th = threading.Thread(target=ep.edgephy_main, args=(p, pk, Q(), stop_ev, logs.append), daemon=True)
th.start()
NBLK = 60                                   # ~114 ms of downstream


def block(seq):
    """channel i, packet j: bytes [0x47, seq, i, j, ...]"""
    b = np.zeros((NCH, BLOCK, 188), np.uint8)
    b[:, :, 0] = 0x47
    b[:, :, 1] = seq % 256
    b[:, :, 2] = np.arange(NCH)[:, None]
    b[:, :, 3] = np.arange(BLOCK)[None, :]
    return b


ev = threading.Event()
for s in range(NBLK):
    pk.put(list(block(s)), ev, s)
t_wait = time.monotonic() + 3
while time.monotonic() < t_wait and len(board.groups) < NBLK * BLOCK // 8:
    time.sleep(0.05)
time.sleep(0.2)
started = [m for m in msgs if m[0] == "started"]
fatal = [m for m in msgs if m[0] == "fatal"]
check("démarré, pas d'erreur", started and not fatal, str(fatal or logs[:3]))
gpb = BLOCK // 8
gs = sorted(board.groups)
n0 = gs[0] if gs else None
check(f"{NBLK} blocs -> {NBLK * gpb} groupes numérotés n0 + k, sans trou",
      gs == list(range(n0, n0 + NBLK * gpb)) if gs else False, f"{len(gs)} groupes")
G = board.G
air0 = board.T0 + n0 * G if gs else 0
ok_payload, ok_time, early = True, True, []
for n in gs:
    t_arr, m, pl = board.groups[n]
    k, j = divmod(n - n0, gpb)
    air = board.T0 + n * G
    early.append((air - t_arr) / FS * 1e3)
    ok_time &= t_arr < air
    rows = np.frombuffer(pl, np.uint8).reshape(4, 8, 188)    # slots 0..3
    for s in range(4):
        i = slots.index(s)                  # MAC channel carried by slot s
        r = rows[s]
        ok_payload &= m == mask and bool(np.all(r[:, 1] == k % 256) and np.all(r[:, 2] == i)
                                         and np.all(r[:, 3] == np.arange(j * 8, j * 8 + 8)))
check("chaque emplacement porte les 8 paquets de son canal (ordre MAC -> fréquences)", ok_payload)
check("chaque groupe arrive avant son heure d'antenne", ok_time,
      f"avance {min(early):.1f} à {max(early):.1f} ms" if early else "")
check("pas plus de ~l'avance (15 ms) + un bloc avant", early and max(early) < 15 + 2.5 + 3, f"{max(early) if early else 0:.1f} ms")
wall0 = started[0][1] if started else 0
check("bloc 0 à t_start (heure Unix annoncée)", started and abs(wall0 - time.time()) < 1.0)
check("base donnée à la MAC : tick carte du bloc 0 - tick appareil de l'échantillon 0",
      started and len(started[0]) > 2 and started[0][2] == air0 - round(T_START * MCR),
      str(started[0][2:] if started else ""))

# board core restarted -> fatal
board.T0 += 5
t_wait = time.monotonic() + 3
while time.monotonic() < t_wait and not any(m[0] == "fatal" for m in msgs):
    time.sleep(0.05)
check("cœur de la carte redémarré (nouveau T0) : arrêt (fatal)", any(m[0] == "fatal" for m in msgs))
stop_ev.value = 1
th.join(3)
check("processus radio terminé", not th.is_alive())
board.close()
pk.close()

# a board whose TX DMA is stuck (its daemon started again without a reboot): groups sent in
# time, its core encoding null groups only -> stopped with a plain message, not a silent coax
board = Board()
board.wedged = True
pk = PacketRing(NCH, BLOCK, 5)
msgs = []
stop_ev = types.SimpleNamespace(value=0)
th = threading.Thread(target=ep.edgephy_main, args=(p, pk, Q(), stop_ev, logs.append), daemon=True)
th.start()


def feed_until(ring, cond, seconds):
    e, k, t_end = threading.Event(), 0, time.monotonic() + seconds
    while time.monotonic() < t_end and not cond():
        if ring.put(list(block(k)), e, k, wait=False) is not None:
            k += 1
        else:
            time.sleep(0.001)


feed_until(pk, lambda: any(m[0] == "fatal" for m in msgs), 8)
fatal = [m[1] for m in msgs if m[0] == "fatal"]
check("DMA d'émission de la carte bloqué (que des groupes nuls) : arrêt avec un message clair",
      fatal and "DMA" in fatal[0] and "redémarr" in fatal[0], str(fatal)[:200])
stop_ev.value = 1
th.join(3)
board.close()
pk.close()

# ---------------------------------------------------------------- several boards
import sdr_cmts                                        # noqa: E402


def chans_of(freq, n, layout):
    a = types.SimpleNamespace(freq=freq, ds_channels=n, ds_layout=layout, ds_spacing=8e6)
    return sdr_cmts.ds_channels(a)


c8 = chans_of(306e6, 8, "around")
g8 = sdr_cmts.board_groups(c8, [4, 4])
check("8 DS autour de 306 sur 2 cartes de 4 : 282-306 (primaire) sur la première, 314-338 sur la seconde",
      [[c8[i][1] / 1e6 for i in g] for g in g8] == [[282, 290, 298, 306], [314, 322, 330, 338]], str(g8))
c10 = chans_of(306e6, 10, "up")
g10 = sdr_cmts.board_groups(c10, [4, 6])
check("10 DS à partir de 306 sur une carte de 4 et une de 6 : 4 + 6, contigus",
      [len(g) for g in g10] == [4, 6] and 0 in g10[0] and min(c10[i][1] for i in g10[1]) == 338e6, str(g10))
try:
    sdr_cmts.board_groups(chans_of(306e6, 10, "around"), [4, 6])
    check("10 DS « around » sur 4 + 6 : refusé (le primaire au milieu)", False)
except ValueError:
    check("10 DS « around » sur 4 + 6 : refusé (le primaire au milieu)", True)
loads = {(n, q): ep.ds_load(n, q) for n, q in ((4, 256), (5, 256), (6, 256), (6, 64))}
check("charge Ethernet d'une carte : 4 DS 256-QAM 21 300 trames/s, 5 → 25 600, 6 → 29 800, 6 DS 64-QAM 22 400 "
      "(mesures du 7010 : limite ~23 000)",
      [round(loads[k][1] / 100) for k in sorted(loads)] == [213, 256, 224, 298]
      and abs(loads[(6, 256)][2] - 308) < 1, str({k: (round(v[1]), round(v[2])) for k, v in loads.items()}))
check("ds_plan sur 6 emplacements", ep.ds_plan([338e6 + 8e6 * k for k in range(6)], 8e6, 6) == (338e6, list(range(6)), 0x3F))
check("follow_step : dans la tolérance / numéro sauté / groupe retiré / resynchronisation",
      ep.follow_step(100.3, 100) == (100, 0) and ep.follow_step(100.8, 100) == (101, 1)
      and ep.follow_step(99.2, 100) == (100, -1) and ep.follow_step(150.2, 100) == (150, 2)
      and ep.follow_step(7.6, None) == (8, 2))

# a primary board and a follower with another sample rate (55.616 MS/s: 8 per symbol) and an
# oscillator 100 ppm off (~0.8 ms in 8 s): the follower's groups on the air with the primary's
board = Board()
board2 = Board(host="127.0.0.2", rate=8 * ep.SYMRATE, ppm=100.0)
share = [0.0] * 6
NBLK2 = int(8.0 / (BLOCK * 204 * 8 / (ep.SYMRATE * 8)))   # ~8 s of blocks
pk1, pk2 = PacketRing(NCH, BLOCK, 5), PacketRing(NCH, BLOCK, 11)
msgs, msgs2, logs2 = [], [], []


class Q2:
    def put(self, m):
        msgs2.append(m)


stop_ev = types.SimpleNamespace(value=0)
p2 = dict(p, ep_host="127.0.0.2", follow=True, ep_tag="EDGEPHY2", pk_shape=(NCH, BLOCK, 11))
th1 = threading.Thread(target=ep.edgephy_main, args=(p, pk1, Q(), stop_ev, logs.append, share), daemon=True)
th2 = threading.Thread(target=ep.edgephy_main, args=(p2, pk2, Q2(), stop_ev, logs2.append, share), daemon=True)
th1.start()
th2.start()


def feed(ring):
    e = threading.Event()
    for k in range(NBLK2):
        if not ring.put(list(block(k)), e, k):
            return


f1 = threading.Thread(target=feed, args=(pk1,), daemon=True)
f1.start()
t_wait = time.monotonic() + 10
while time.monotonic() < t_wait and not any(m[0] == "started" for m in msgs2):
    time.sleep(0.01)
f2 = threading.Thread(target=feed, args=(pk2,), daemon=True)
f2.start()
f1.join(20)
f2.join(20)
time.sleep(0.3)
stop_ev.value = 1
th1.join(3)
th2.join(3)
check("deux cartes : la suiveuse démarre sur l'horaire de la principale", any(m[0] == "started" for m in msgs2)
      and not any(m[0] == "fatal" for m in msgs + msgs2), str([m for m in msgs2 if m[0] != "status"][:2]) + str(logs2[:3]))


def air_by_content(b):
    """(block, group in block) -> host time of its air, from the content (byte 1 = block mod 256, byte 3 = packet)."""
    out = {}
    for n, (_t, _m, pl) in b.groups.items():
        r = np.frombuffer(pl, np.uint8).reshape(-1, 8, 188)[0]
        out[(int(r[0, 1]), int(r[0, 3]) // 8, n)] = b.host_of(b.T0 + n * b.G)
    return out


a1, a2 = air_by_content(board), air_by_content(board2)
k1 = {(k, j): t for (k, j, n), t in a1.items()}
# the same content is sent again 256 blocks later (byte 1 = block mod 256): matched to the nearest air time
diffs = []
for (k, j, n), t in a2.items():
    if (k, j) in k1:
        cands = [tt for (kk, jj, _), tt in a1.items() if kk == k and jj == j and abs(tt - t) < 0.2]
        if cands:
            diffs.append(min((tt - t for tt in cands), key=abs))
ds_us = np.abs(np.array(diffs)) * 1e6 if diffs else np.array([1e9])
# (median within 300 us, 99 % within 1 ms: the fake boards and the clock fits are Python threads, a
# loaded host widens them, 491 us at most seen on a laptop on battery; the modem's resequencing
# window is 10 ms)
check("deux cartes : chaque groupe de la suiveuse à l'antenne avec le même groupe de la principale "
      "(médiane < 300 µs) malgré 100 ppm et une autre cadence",
      len(diffs) > 0.9 * len(board.groups) and np.median(ds_us) < 300 and np.percentile(ds_us, 99) < 1000,
      f"{len(diffs)} groupes comparés sur {len(board.groups)}, écart médian {np.median(ds_us):.0f} µs, "
      f"99 % < {np.percentile(ds_us, 99):.0f} µs, max {ds_us.max():.0f} µs")
nums = sorted(board2.groups)
skips = sum(1 for x, y in zip(nums, nums[1:]) if y - x == 2)
check("deux cartes : la dérive rattrapée par des numéros sautés (paquets nuls de son FPGA)",
      skips >= 2, f"{skips} numéros sautés en {len(nums)} groupes ({NBLK2} blocs)")
for b in (board, board2):
    b.close()
pk1.close()
pk2.close()

# ---------------------------------------------------------------- the whole CMTS on the simulated board
import http.server                                     # noqa: E402
import signal                                          # noqa: E402
import subprocess                                      # noqa: E402
import tempfile                                        # noqa: E402

HTTP = 48080
sets = []
status_json = [b"ok"]                                 # /status: not JSON = a board without upstream receiver
status_json2 = [b"ok"]                                # (the second board's, on 127.0.0.2)
sets2 = []


class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        second = self.server.server_address[0] == "127.0.0.2"
        (sets2 if second else sets).append(self.path)
        self.send_response(200)
        self.end_headers()
        st = (status_json2 if second else status_json)[0]
        self.wfile.write(st if self.path.startswith("/status") else b"ok")

    def log_message(self, *a):
        pass


srv = http.server.HTTPServer(("127.0.0.1", HTTP), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
board = Board()
env = dict(os.environ, SDR_CMTS_EDGEPHY_PORTS=",".join(map(str, PORTS + (HTTP,))))
HERE = os.path.dirname(os.path.abspath(__file__))


def run_cmts(seconds=10, hosts="127.0.0.1", extra=("--ds-channels", "4")):
    with tempfile.TemporaryDirectory() as d:
        pr = subprocess.Popen([sys.executable, os.path.join(HERE, "..", "sdr_cmts.py"), "--sdr", "edgephy",
                               "--edgephy-host", hosts, *extra, "--tap", "none",
                               "--status-http", "none", "--no-performance", "--no-irq-herd", "--rt-prio", "0",
                               "--color", "never", "--log", "none", "--cpus", "all"],
                              cwd=d, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        t_end = time.monotonic() + seconds
        while time.monotonic() < t_end and pr.poll() is None:
            time.sleep(0.1)
        if pr.poll() is None:
            pr.send_signal(signal.SIGINT)
        try:
            out, _ = pr.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            pr.kill()
            out, _ = pr.communicate()
    return pr, out


pr, out = run_cmts()
if "/dev/shm trop petit" in out:
    print("SKIP (/dev/shm trop petit)")
    sys.exit(0)
gs = sorted(board.groups)
cont = bool(gs) and gs == list(range(gs[0], gs[0] + len(gs)))
check("carte 7010 (descendant seul) : réglages envoyés (298 MHz, 256-QAM, masque 15, montant coupé, sans atténuation)",
      any("freq=298000000" in x and "qam=256" in x and "mask=15" in x and "us_enable=0" in x
          and "att=" not in x for x in sets), str(sets)[:200])
check("carte 7010 : descendant seul annoncé, aucune commande montante", "descendant seul" in out and not board.ephm)
check("CMTS complet : groupes continus pendant ~9 s", cont and len(gs) > 0.8 * 9 * ep.FS / board.G,
      f"{len(gs)} groupes ({len(gs) * board.G / ep.FS:.1f} s), continus {cont}")
check("CMTS complet : la carte reçoit SYNC/MAP (PID 0x1FFE) sur l'emplacement du primaire (306 = 1)",
      any(np.any(((r[:, 1].astype(int) & 0x1F) << 8 | r[:, 2]) == 0x1FFE)
          for r in (np.frombuffer(board.groups[n][2], np.uint8).reshape(4, 8, 188)[1] for n in gs[-200:])))
check("CMTS complet : ni erreur ni trace", "Traceback" not in out and "fatal" not in out.lower()
      and "edge PHY" in out and "[EDGEPHY] émission" in out, out[-600:] if "Traceback" in out else "")
check("CMTS complet : arrêt propre (Ctrl+C)", pr.returncode == 0, f"code {pr.returncode}")
board.close()

# ---------------------------------------------------------------- the whole CMTS, upstream demodulated by the board
# (Fishball 7020 image "cmts": /status says us.bursts.present; cmts/edge_upstream.py in the MAC process)
time.sleep(0.5)
sets.clear()
status_json[0] = b'{"us":{"present":1,"channels":1,"bursts":{"present":1,"commands":0}}}'
board = Board()
board.bursts = True
pr, out = run_cmts(8)
gs = sorted(board.groups)
cont = bool(gs) and gs == list(range(gs[0], gs[0] + len(gs)))
iucs = collections.Counter(w[0] >> 16 & 7 for _, w in board.ephm)           # (bits per symbol of each command)
check("carte 7020 : montant démodulé par la carte annoncé, réglage us_gate=3",
      "démodulée par la carte" in out and any("us_gate=3" in x for x in sets), str(sets)[:200])
check("carte 7020 : descendant inchangé (groupes continus)", cont and len(gs) > 0.8 * 7 * ep.FS / board.G,
      f"{len(gs)} groupes" + ("" if cont and len(gs) > 0.8 * 7 * ep.FS / board.G else "\n" + out[-3000:]))
ticks = [w[1] | w[2] << 32 for _, w in board.ephm]
ahead = [((w[1] | w[2] << 32) - t) / ep.FS * 1e3 for t, w in board.ephm[len(board.ephm) // 2:]]
check("carte 7020 : commandes EPHM des intervalles des MAP, dans l'ordre du temps, depuis le processus MAC",
      len(board.ephm) > 100 and ticks == sorted(ticks) and len(board.ephm_from) == 1,
      f"{len(board.ephm)} commandes, {dict(iucs)} (bits/symbole), sources {board.ephm_from}")
# (the time base: a wrong base would be seconds off; a loaded host sends some MAPs late, -10 ms seen)
check("carte 7020 : chaque fenêtre arrive à son heure sur l'horloge de la carte (base), < 100 ms d'avance",
      bool(ahead) and -50 < min(ahead) and max(ahead) < 100 and np.median(ahead) > 0, f"avance {min(ahead):.1f} à {max(ahead):.1f} ms" if ahead else "")
check("carte 7020 : ni erreur ni trace, arrêt propre", "Traceback" not in out and "fatal" not in out.lower()
      and pr.returncode == 0, out[-600:] if "Traceback" in out else f"code {pr.returncode}")
board.close()

# ---------------------------------------------------------------- the whole CMTS on two boards
# a 7020 (4 DS + the upstream) and a 7010 with 6 DS at 55.616 MS/s: 10 bonded channels from 306 MHz
time.sleep(0.5)
srv2 = http.server.HTTPServer(("127.0.0.2", HTTP), H)
threading.Thread(target=srv2.serve_forever, daemon=True).start()
sets.clear()
status_json[0] = b'{"ds":{"slots":4},"board":{"id":"00:05:f7:00:00:01"},"us":{"present":1,"bursts":{"present":1}}}'
status_json2[0] = b'{"ds":{"slots":6},"board":{"id":"00:05:f7:00:00:02"}}'
board = Board()
board.bursts = True
board2 = Board(host="127.0.0.2", rate=8 * ep.SYMRATE, mask=0x3F, ppm=20.0)
pr, out = run_cmts(9, "127.0.0.1,127.0.0.2", ("--ds-channels", "10", "--ds-layout", "up"))
gs1, gs2 = sorted(board.groups), sorted(board2.groups)
check("deux cartes, CMTS complet : 306-330 MHz sur la 7020 (avec le montant), 338-378 sur la 7010 (6 canaux, sans)",
      any("freq=306000000" in x and "mask=15" in x and "us_gate=3" in x for x in sets)
      and any("freq=338000000" in x and "mask=63" in x and "us_enable=0" in x for x in sets2),
      f"{[x for x in sets if 'set' in x]} {[x for x in sets2 if 'set' in x]}")
check("deux cartes, CMTS complet : les deux émettent en continu (la seconde à peine moins : démarrée après)",
      len(gs1) > 0.8 * 8 * ep.FS / board.G and len(gs2) > 0.8 * len(gs1)
      and gs1 == list(range(gs1[0], gs1[0] + len(gs1))) and all(y - x <= 2 for x, y in zip(gs2, gs2[1:])),
      f"{len(gs1)} / {len(gs2)} groupes")
check("deux cartes, CMTS complet : montant par la première carte seulement", board.ephm and not board2.ephm,
      f"{len(board.ephm)} / {len(board2.ephm)} commandes")
check("deux cartes, CMTS complet : ni erreur ni trace, arrêt propre", "Traceback" not in out and "fatal" not in out.lower()
      and "[EDGEPHY2] émission calée sur la carte principale" in out and pr.returncode == 0,
      out[-1500:] if "Traceback" in out or pr.returncode else "")
board.close()
board2.close()
# the same board behind two addresses: refused before anything starts
time.sleep(0.3)
status_json2[0] = status_json[0]
board, board2 = Board(), Board(host="127.0.0.2")
pr, out = run_cmts(5, "127.0.0.1,127.0.0.2", ("--ds-channels", "8"))
check("la même carte derrière deux adresses (même board.id) : refusé", pr.returncode not in (0, None)
      and "même carte" in out, out[-300:])
board.close()
board2.close()
# a board that says how many Ethernet frames it takes: 6 DS in 256-QAM beyond it, refused
time.sleep(0.3)
status_json2[0] = b'{"ds":{"slots":6,"max_frames_per_s":23000},"board":{"id":"00:05:f7:00:00:02"}}'
board, board2 = Board(), Board(host="127.0.0.2")
pr, out = run_cmts(5, "127.0.0.1,127.0.0.2", ("--ds-channels", "10", "--ds-layout", "up"))
check("carte qui annonce 23 000 trames/s, 6 DS en 256-QAM dessus (29 800) : refusé avant de démarrer",
      pr.returncode not in (0, None) and "trames" in out and "--qam 64" in out, out[-300:])
board.close()
board2.close()
srv2.shutdown()
srv.shutdown()
print("PASS" if ok_all else "FAIL")
sys.exit(0 if ok_all else 1)
