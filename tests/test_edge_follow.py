# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 BILLY Rémi - see LICENSE and COMMERCIAL.md
"""Edge PHY boards behind a B210 (sdr_cmts.py --sdr b210 --edgephy-host), and a follower radio
started again when it stops (sdr_cmts.py keep_followers):
  - the channels split: the B210 keeps the primary and as few channels as the boards allow;
  - keep_followers: a stopped follower replaced by a new process after 2 s, then 5 s..., back to
    the first delay once it has run long enough; the primary never touched;
  - a simulated B210 primary (cmts/sdrdev.py SimRadio, its clock 10 ppm off) and a simulated
    board following it (its own sample rate, 20 ppm off the other way): each of the board's
    blocks on the air with the B210's same block (cmts/radio.py ClockShare);
  - the whole CMTS on a simulated B210 and a simulated 7010 at 127.0.0.2: the board set up
    downstream only on the upper channels, then its core restarted (new T0, as after a reboot):
    its process stops, is started again 2 s later, sets the board up again, and its groups go
    on; the CMTS stays up and stops cleanly."""
import http.server
import json
import math
import multiprocessing as mp
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import sdr_cmts                                       # noqa: E402
from cmts import edgephy as ep                        # noqa: E402
from cmts.radio import PacketRing, RadioProcess       # noqa: E402

ok_all = True
HERE = os.path.dirname(os.path.abspath(__file__))


def check(name, ok, detail=""):
    global ok_all
    ok_all &= bool(ok)
    print(f"{'OK ' if ok else 'KO '} {name}" + (f" : {detail}" if detail else ""))


def main():
    # (in a function: the spawned radio process imports this module again, multiprocessing "spawn")
    # ---------------------------------------------------------------- channel split
    def chans_of(n, layout, freq=306e6):
        return sdr_cmts.ds_channels(types.SimpleNamespace(freq=freq, ds_channels=n, ds_layout=layout, ds_spacing=8e6))


    def split(n, layout, slots, usb):
        c = chans_of(n, layout)
        return [[c[i][1] / 1e6 for i in g] for g in sdr_cmts.board_groups(c, slots, usb=usb)]


    check("B210 + 7010, 6 DS à partir de 306 : 306-314 sur la B210 (primaire), 322-346 sur la carte",
          split(6, "up", [6, 4], 1) == [[306, 314], [322, 330, 338, 346]], str(split(6, "up", [6, 4], 1)))
    check("B210 + 7010, 8 DS autour de 306 : 282-306 sur la B210, 314-338 sur la carte",
          split(8, "around", [6, 4], 1) == [[282, 290, 298, 306], [314, 322, 330, 338]], str(split(8, "around", [6, 4], 1)))
    check("B210 + deux 7010, 10 DS autour : 2 canaux seulement sur la B210",
          [len(g) for g in split(10, "around", [6, 4, 4], 1)] == [2, 4, 4], str(split(10, "around", [6, 4, 4], 1)))
    check("cartes seules : inchangé (le plus égal)", split(8, "around", [4, 4], 0) == [[282, 290, 298, 306], [314, 322, 330, 338]])
    a = types.SimpleNamespace(sdr="b210", edgephy_host="10.5.1.97")
    check("--sdr b210 --edgephy-host : B210 suivie de cartes", sdr_cmts.mixed(a)
          and not sdr_cmts.mixed(types.SimpleNamespace(sdr="edgephy", edgephy_host="x"))
          and not sdr_cmts.mixed(types.SimpleNamespace(sdr="b210", edgephy_host="")))


    # ---------------------------------------------------------------- keep_followers
    class FakeRP:
        made = []

        def __init__(self, name):
            self.name, self.failed, self.up, self.stopped = name, None, False, False
            self.started = threading.Event()
            FakeRP.made.append(self)

        def alive(self):
            return self.up

        def start(self):
            self.up = True
            self.started.set()

        def stop(self):
            self.stopped, self.up = True, False

        def respawn(self):
            return FakeRP(self.name)


    prim, fol = FakeRP("radio"), FakeRP("radio2")
    prim.start()
    fol.start()
    rl = [prim, fol]
    logs = []
    stop = threading.Event()
    th = threading.Thread(target=sdr_cmts.keep_followers, args=(rl, stop, threading.Lock(), logs.append, (1, 2), 3),
                          daemon=True)
    th.start()
    time.sleep(1.5)
    fol.failed = "edge PHY 10.5.1.97 : le cœur a redémarré"          # (its process then ends)
    fol.up = False
    time.sleep(3.2)
    f2 = rl[1]
    check("suiveuse arrêtée : remplacée par un nouveau processus après le délai, l'ancien arrêté",
          f2 is not fol and f2.alive() and fol.stopped and any("relance dans 1 s" in x for x in logs), str(logs))
    f2.up = False                                          # (dies again: the next delay)
    time.sleep(1.5)
    check("deuxième arrêt : délai suivant (2 s)", rl[1] is f2 and any("relance dans 2 s (essai 2)" in x for x in logs), str(logs[-2:]))
    time.sleep(2.5)
    f3 = rl[1]
    time.sleep(4.2)
    check("relancée puis en marche : délai remis au premier", f3 is not f2 and f3.alive()
          and any("de nouveau en marche" in x for x in logs), str(logs[-2:]))
    check("la principale jamais touchée", rl[0] is prim and not prim.stopped)
    stop.set()
    th.join(3)

    # ---------------------------------------------------------------- B210 primary, board follower
    PORTS = (42100, 42101, 42102)
    FS = ep.FS


    class Board:
        """A board's control replies on its own tick (rate x (1 + ppm)), the data datagrams recorded
        with their content; reboot(): new T0 and epoch, as its core started again."""

        def __init__(self, host="127.0.0.2", rate=FS, ppm=0.0, mask=0xF):
            self.t_origin = time.perf_counter() - 2.3
            self.T0, self.epoch, self.mask = 98765, 1, mask
            self.rate, self.true_rate = rate, rate * (1 + ppm * 1e-6)
            self.G = ep.group_samples(256, int(round(rate / ep.SYMRATE)))
            self.groups = {}
            self.arrivals = []                     # (host time, epoch) of each datagram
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
            for f in (self._ctl, self._data):
                threading.Thread(target=f, daemon=True).start()

        def tick(self):
            return int((time.perf_counter() - self.t_origin) * self.true_rate)

        def host_of(self, tick):
            return self.t_origin + tick / self.true_rate

        def reboot(self):
            self.T0, self.epoch = self.tick() + 5000, self.epoch + 1

        def _ctl(self):
            while not self.stop.is_set():
                try:
                    d, addr = self.c.recvfrom(65536)
                except socket.timeout:
                    continue
                except OSError:
                    return
                magic, nonce = struct.unpack("<IQ", d[:12])
                if magic != ep.MAGIC_QUERY:
                    continue
                t = self.tick()
                vals = [ep.MAGIC_REPLY, 1, nonce, t, self.T0, max(0, (t - self.T0) // self.G), self.epoch, 1,
                        int(round(self.rate)), self.G, 256, self.mask, 0] + [0] * 11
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
                    self.groups[(self.epoch, g)] = (self.tick(), m, d[16:])
                    self.arrivals.append((time.perf_counter(), self.epoch))

        def close(self):
            self.stop.set()
            time.sleep(0.3)
            for s in (self.c, self.d):
                s.close()


    BLOCK, T_START = 64, 0.5
    SPS_B = 4
    FS_B = SPS_B * ep.SYMRATE                              # the B210 at 27.808 MS/s (2 channels)
    N_NOM = BLOCK * 204 * 8 // 8 * SPS_B                   # its samples per block, 256-QAM
    BLK_S = N_NOM / FS_B


    def block(seq, nch):
        """TS packets with the block number (byte 1) and packet number (byte 3) in them."""
        b = np.zeros((nch, BLOCK, 188), np.uint8)
        b[:, :, 0] = 0x47
        b[:, :, 1] = seq & 0xFF
        b[:, :, 3] = np.arange(BLOCK)
        return b


    ctx = mp.get_context("spawn")
    clock = ctx.Array("d", 6, lock=False)
    origin = ctx.Value("d", 0.0)
    txlog = tempfile.NamedTemporaryFile("w", suffix=".txlog", delete=False).name
    os.environ.update(SDR_CMTS_SDR_SIM="1", SDR_CMTS_SIM_PPM="-10", SDR_CMTS_SIM_TXLOG=txlog)
    pb = dict(args="", mcr=FS_B, fs_tx=FS_B, tx_center=310e6, tx_bw=20e6, gain=0, decim=4, rx_target=60e6,
              rx_lo_off=0.0, rx_bw=10e6, rx_gain=0, steps=[-2 * math.pi * 4e6 / FS_B, 2 * math.pi * 4e6 / FS_B],
              qams=[256, 256], sps=SPS_B, invert=True, scale=0.3, synth_threads=1, tx_queue=3, tx_frames=32,
              tx_untimed=False, t_start=T_START, blk_ms=BLK_S * 1e3, pk_shape=(2, BLOCK, 2), rx=False, follow=False,
              clock_source="internal", driver="uhd", tag="RADIO")
    rlogs = []
    prim = RadioProcess(pb, None, 2, BLOCK, 2, rlogs.append, origin=origin, name="radio", clock=clock)
    board = Board(rate=FS, ppm=20.0)
    f0, slots, mask = ep.ds_plan([322e6, 330e6, 338e6, 346e6])
    pf = dict(ep_host="127.0.0.2", ep_ports=PORTS, ep_http=0, ep_att=None, ep_freq0=f0, ep_slots=slots, ep_mask=mask,
              ep_us_freq=None, mcr=FS_B, t_start=T_START, qams=[256] * 4, invert=True, scale=0.3,
              pk_shape=(4, BLOCK, 11), ep_lead_s=0.015, follow=True, ep_tag="EDGEPHY2")
    pkf = PacketRing(4, BLOCK, 11)
    msgs_f, logs_f = [], []
    stop_f = types.SimpleNamespace(value=0)


    class QF:
        def put(self, m):
            msgs_f.append(m)


    NBLK = int(10.0 / BLK_S)
    prim.start()                                           # (the environment read now, by the spawned process)
    for k in ("SDR_CMTS_SDR_SIM", "SDR_CMTS_SIM_PPM", "SDR_CMTS_SIM_TXLOG"):
        os.environ.pop(k)                                  # (in the spawned process only)
    fol_th = None
    feed_stop = threading.Event()
    for seq in range(NBLK):
        if not prim.pk.put(list(block(seq, 2)), feed_stop, seq):
            break
        if prim.failed:
            print(f"radio simulée : {prim.failed}", *rlogs[-5:], sep="\n  ")
            break
        if fol_th is None and prim.started.is_set():   # (on the air: its schedule published within ~1 s)
            fol_th = threading.Thread(target=ep.edgephy_main, args=(pf, pkf, QF(), stop_f, logs_f.append, clock),
                                      daemon=True)
            fol_th.start()
        if any(m[0] == "started" for m in msgs_f):
            pkf.put(list(block(seq, 4)), feed_stop, seq, wait=False)
    time.sleep(0.5)
    stop_f.value = 1
    if fol_th is not None:
        fol_th.join(3)
    prim.stop()
    pkf.close()
    board.close()
    check("B210 simulée principale, carte suiveuse : démarrées, ni erreur", prim.started.is_set() and not prim.failed
          and any(m[0] == "started" for m in msgs_f) and not any(m[0] == "fatal" for m in msgs_f),
          f"{prim.failed} {[m for m in msgs_f if m[0] != 'status'][:2]} {logs_f[:2]}")
    # the B210's air time of each block (tick -> block number: no catch-up, so seq = samples / block)
    b210_air = {}
    with open(txlog) as f:
        for line in f:
            tick, host = line.split()
            n = (int(tick) - round(T_START * FS_B)) / N_NOM
            if abs(n - round(n)) < 1e-9:
                b210_air[int(round(n))] = float(host)
    os.unlink(txlog)
    diffs = []
    for (_e, n), (_t, _m, pl) in board.groups.items():
        r = np.frombuffer(pl, np.uint8).reshape(-1, 8, 188)[0]
        if int(r[0, 3]) != 0:
            continue                                       # (the first group of a block only)
        t_air = board.host_of(board.T0 + n * board.G)
        cands = [h for s, h in b210_air.items() if s & 0xFF == int(r[0, 1]) and abs(h - t_air) < 0.2]
        if cands:
            diffs.append(min((h - t_air for h in cands), key=abs))
    d_us = np.abs(np.array(diffs)) * 1e6 if diffs else np.array([1e9])
    nblk_f = sum(1 for (_e, n), (_t, _m, pl) in board.groups.items() if np.frombuffer(pl, np.uint8)[3] == 0)
    # (same bounds as tests/test_edgephy.py: Python threads and clock fits on a loaded host; the
    # modem's resequencing window is 10 ms)
    check("chaque bloc de la carte à l'antenne avec le même bloc de la B210 (médiane < 300 µs, 99 % < 1 ms), "
          "malgré 30 ppm entre elles et une autre cadence",
          len(diffs) > 0.8 * nblk_f > 0 and np.median(d_us) < 300 and np.percentile(d_us, 99) < 1000,
          f"{len(diffs)} blocs comparés sur {nblk_f}, écart médian {np.median(d_us):.0f} µs, "
          f"99 % < {np.percentile(d_us, 99):.0f} µs, max {d_us.max():.0f} µs")

    # ---------------------------------------------------------------- the whole CMTS: B210 + 7010, the 7010 rebooted
    HTTP = 48081
    sets = []


    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            sets.append((time.perf_counter(), self.path))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"ds": {"slots": 4}, "board": {"id": "00:05:f7:00:00:02"}}).encode()
                             if self.path.startswith("/status") else b"ok")

        def log_message(self, *a):
            pass


    srv = http.server.HTTPServer(("127.0.0.2", HTTP), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    board = Board(rate=FS, ppm=20.0)
    env = dict(os.environ, SDR_CMTS_SDR_SIM="1", SDR_CMTS_EDGEPHY_PORTS=",".join(map(str, PORTS + (HTTP,))))
    with tempfile.TemporaryDirectory() as d:
        pr = subprocess.Popen([sys.executable, os.path.join(HERE, "..", "sdr_cmts.py"), "--edgephy-host", "127.0.0.2",
                               "--ds-channels", "6", "--ds-layout", "up", "--tap", "none", "--status-http", "none",
                               "--no-performance", "--no-irq-herd", "--rt-prio", "0", "--color", "never", "--log", "none",
                               "--cpus", "all"],
                              cwd=d, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        t_end = time.monotonic() + 24
        t_reboot = None
        while time.monotonic() < t_end and pr.poll() is None:
            time.sleep(0.1)
            if t_reboot is None and len(board.arrivals) > 2000:
                time.sleep(2)
                board.reboot()                             # (its core started again: new T0)
                t_reboot = time.perf_counter()
        if pr.poll() is None:
            pr.send_signal(signal.SIGINT)
        try:
            out, _ = pr.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            pr.kill()
            out, _ = pr.communicate()
    if "/dev/shm trop petit" in out:
        print("SKIP (/dev/shm trop petit)")
        sys.exit(0)
    setp = [x for _, x in sets if x.startswith("/set")]
    check("B210 + 7010 : la carte réglée sur 322-346 MHz (4 canaux), descendant seul, sans atténuation",
          bool(setp) and "freq=322000000" in setp[0] and "mask=15" in setp[0] and "us_enable=0" in setp[0]
          and "att=" not in setp[0], str(setp)[:300])
    check("B210 + 7010 : la carte suit la B210 (émission calée sur la principale)",
          "[EDGEPHY2] émission calée sur la carte principale" in out and "[RADIO2] edge PHY 127.0.0.2 : 4 canaux" in out,
          out[-1500:] if "Traceback" in out else "")
    before = [t for t, e in board.arrivals if e == 1]
    set_t = [t for t, x in sets if x.startswith("/set")]
    t_set2 = set_t[1] if len(set_t) > 1 else None
    # the groups after the board was set up again: numbered on its new T0, before their air time
    # (the lead: 15 ms, + the block). A few up to 3 ms "late" were seen once on a busy laptop: the
    # simulated board stamps their arrival from a Python thread of this process, its own lag counts
    lead = [(board.T0 + g * board.G - tick) / FS * 1e3 for (e, g), (tick, _m, _p) in board.groups.items()
            if e == 2 and t_set2 is not None and board.t_origin + tick / board.true_rate > t_set2 + 1.0]
    check("carte relancée après le redémarrage de son cœur (nouveau T0) : réglée de nouveau, ses groupes reprennent "
          "sur le nouveau T0, chacun avant son heure",
          t_reboot is not None and "relance dans 2 s" in out and "radio2 : relancée" in out and t_set2 is not None
          and len(before) > 2000 and len(lead) > 4 / (board.G / FS) and sum(x < 0 for x in lead) < 0.005 * len(lead)
          and max(lead) < 100,
          f"{len(before)} groupes avant, {len(lead)} après la relance, avance {min(lead):.1f} à {max(lead):.1f} ms, "
          f"1 % < {np.percentile(lead, 1):.1f} ms, en retard {sum(x < 0 for x in lead)}"
          if lead else ("" if "relancée" in out else out[-2500:]))
    gap = (t_set2 - t_reboot) if t_set2 and t_reboot else 1e9
    check("relance de la suiveuse : ~1 s pour voir le nouveau T0 + 2 s d'attente (< 8 s)", 2 < gap < 8, f"{gap:.1f} s")
    check("CMTS : resté en marche, ni trace, arrêt propre", "Traceback" not in out and pr.returncode == 0
          and "processus radio arrêté (radio débranchée" not in out, out[-1500:] if pr.returncode else "")
    board.close()
    srv.shutdown()
    print("PASS" if ok_all else "FAIL")
    sys.exit(0 if ok_all else 1)


if __name__ == "__main__":
    main()
