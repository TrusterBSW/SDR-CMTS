# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 BILLY Rémi - see LICENSE and COMMERCIAL.md
"""CMTS ranging (MULPIv3.0 7.1.3 and 10.2.3.7): RNG-REQ -> RNG-RSP, temporary SIDs and
Station Maintenance polling.

    broadcast Initial Maintenance:  RNG-REQ (SID 0)  -> RNG-RSP (temporary SID, continue)
    Station Maintenance (our SID):  RNG-REQ (SID)    -> RNG-RSP (continue ... success)
    then a Station Maintenance opportunity every --sm-period (T4 = 30 s on the modem side)

Thread use: on_burst() runs in the upstream worker thread, schedule() in the downstream
encoder thread (it is the MAP scheduler hook of DownstreamMux).
"""
import collections
import os
import struct
import threading
import time

from . import cmcfg, modeminfo, registration
from . import docsis_mac as mac
from .upstream import TS_RATE

REQ_ADD = os.environ.get("SDR_CMTS_REQ_ADD") == "1"   # (diagnostic, see _request)
CH_FLAP_WINDOW, CH_HOLD_FIRST, CH_HOLD_MAX = 120.0, 30.0, 600.0   # s: a bonded channel lost twice in 2 min
SM_MINISLOTS = 12          # Station Maintenance grant (RNG-REQ burst = 9 mini-slots at 1.28 Msym/s)
SPLIT_MIN_BYTES = 4000     # MTC: a request up to this size is granted on one channel only
REQ_MULT = 4               # bytes per request unit of a flow without TLV 24.26 (MULPIv3.0 C.2.2.8.12)
SEG_HDR = 8
MAX_MISSES = 16


class Modem:
    def __init__(self, addr, sid):
        self.mac, self.sid = addr, sid
        self.state = "ranging"          # ranging -> ranged -> registering -> online
        self.reg = None                 # (REG-REQ body, REG-RSP frame) of the last registration
        self.flows = []
        self.next_sm = None             # 10.24 MHz counts; None = no poll scheduled
        self.poll_deadline = None       # a poll is outstanding until its answer is handled
        self.misses = 0
        self.n_req = 0
        self.last = {}
        self.success_at = None
        # Multiple Transmit Channel mode (DOCSIS 3.0 upstream bonding)
        self.mtc = False                # segment headers / queue-depth requests in use
        self.links = {}                 # UCID -> Link: its further upstream channels
        self.reasm = None               # docsis_mac.Reassembler of its upstream flow
        self.pr_qdb = None              # transmit power it reports (RNG-REQ SSAP), 1/4 dBmV
        self.drw_qdb = None             # Dynamic Range Window given to it (RNG-RSP, then TCC)


class Link:
    """A modem's further upstream channel (TCC "add", unicast ranging on its ranging SID, which
    is also the SID of its upstream flow there)."""

    def __init__(self, ucid, sid):
        self.ucid, self.sid = ucid, sid
        self.state = "ranging"          # ranging -> ranged (-> lost)
        self.next_sm = None
        self.poll_deadline = None
        self.misses = 0
        self.n_req = 0
        self.last = {}


def fmt_mac(b):
    return ":".join(f"{x:02x}" for x in b)


class CmtsCore:
    def __init__(self, mux, us_chan_id=1, target_db=-20.0, sm_period=1.0, sm_retry=0.03,
                 respond=True, tol_counts=1.5, tol_db=1.5, tol_hz=300.0, log=print,
                 secret="docsis-lab", strict_mic=False, on_data=None, grant_ahead_s=0.1, grant_ahead_hold=False,
                 grant_ahead_every=1, grant_ahead_scale=1.0):
        self.mux = mux
        self.us_chan_id = us_chan_id
        self.target = target_db
        self.sm_period = int(sm_period * TS_RATE)
        self.sm_retry = int(sm_retry * TS_RATE)
        self.respond = respond
        self.tol = (tol_counts, tol_db, tol_hz)
        self.log = log
        self.lock = threading.Lock()
        self.modems = {}      # MAC -> Modem
        self.by_sid = {}
        self.next_sid = 1
        self.events = collections.deque(maxlen=20000)   # (wall time, kind, dict): tests, summaries
        self.n_rsp = 0        # RNG-RSP sent
        self.req_log_t = 0.0
        self.req_unlogged = 0
        self.pending = {}     # SID -> mini-slots requested, granted in the next MAP
        # SID -> bytes of a Multiple Transmit Channel request beyond its first grant (at most 255
        # mini-slots): granted in the following MAPs, until the flow's next request replaces it
        self.pending_more = {}
        self.secret, self.strict_mic = secret, strict_mic
        self.on_data = on_data            # on_data(ethernet frame, fcs_ok, sid): bridge hook
        self.next_sfid = 1
        self.grants = 0
        # Grants in advance: a SID that is sending also gets, in every MAP, a grant the size of
        # its last request, until grant_ahead_s after its last request or data burst. (Sized on
        # the largest recent request, the grants and the windows to search grew needlessly.)
        # Without it, each frame waits for its own request -> MAP round trip (~55 ms on this
        # bench: 18 frames/s). A piggyback request of 0 or an empty grant does NOT stop them:
        # the Sagem 3686 puts a 0 piggyback in nearly every frame (~100/s), its queue being empty
        # only until the next TCP ACKs arrive; stopping there cut a fast.com upload to 1.2 Mbit/s
        # (2026-10-09). The window simply runs out once the SID stops sending. Timed on the
        # DOCSIS clock (MAP start times), so it is the same in simulation and on the bench. 0 = off.
        self.grant_ahead_s = grant_ahead_s
        # False: the former rule, the grants in advance stop on a 0 request or an empty grant
        # (light on the upstream receiver; the upload stays ~1.2 Mbit/s). True: the rule above.
        self.grant_ahead_hold = grant_ahead_hold
        # one grant in advance every `every` MAPs, `scale` times the last request (max 255
        # mini-slots): as much air time, `every` times fewer bursts to demodulate. The upstream
        # receiver could not keep up with ~490 bursts/s (2026-10-09).
        self.grant_ahead_every = max(1, int(grant_ahead_every))
        self.grant_ahead_scale = grant_ahead_scale
        # diagnostic: SDR_CMTS_AHEAD_ALL=1 gives an MTC flow its grants in advance on every channel
        # at once instead of in turn
        self.ahead_all = bool(os.environ.get("SDR_CMTS_AHEAD_ALL"))
        # diagnostic (SDR_CMTS_TIMING): per upstream channel, MTC grants and what came back
        self.mtc_stat = collections.defaultdict(collections.Counter)
        # back-pressure (2026-10-11): rx_lag_ms(ucid) -> how far behind its RX stream that
        # channel's receiver is (set by sdr_cmts.py). Granting more air time than the receiver
        # decodes only piles up delay: 6 DS + 2 US under upload, both upstream processes short
        # of CPU, 0.5-2.4 s behind. Beyond lag_ahead_ms the channel gets no grant in advance,
        # beyond lag_data_ms no data grant at all (the requests wait, polls go on); 0 = off.
        self.rx_lag_ms = None
        self.lag_ahead_ms, self.lag_data_ms = 80.0, 150.0
        self.n_held = collections.Counter()     # MAPs without grants in advance / data grants, per channel
        self._maps = 0
        self.active = {}      # SID -> (DOCSIS time the advance grants stop, mini-slots)
        self.n = dict(req=0, ahead=0, empty=0, concat=0, pending=0)   # grants asked, given in advance, unused
        self.bonding = None   # [(DCID, frequency)] when several downstream channels are bonded
        self.next_dsid = 0x1001
        self.bonded = {}      # modem MAC -> DSID of its bonded unicast traffic, once online
        self.bonded_channels = {}   # modem MAC -> DCIDs it acquired (REG-ACK partial service)
        self.ch_hold = {}           # (modem MAC, DCID) -> recent losses, held out until (CM-STATUS flapping)
        self.ch_back = {}           # (modem MAC, DCID) -> when a held-out channel goes back into the bonding
        # several upstream channels (set by sdr_cmts.py): [(UCID, frequency)], the first one is
        # where modems range; a DOCSIS 3.0 modem is then put in Multiple Transmit Channel mode
        self.us_chans = None
        self.sid_ch = {}      # SID -> UCID, for the SIDs that are not on the first channel
        self.mtc_sids = set() # SIDs whose data grants carry segments (segment header ON)
        self.ms_syms = 128    # symbols per mini-slot (set by sdr_cmts.py)
        self.phi_db = 54.0    # Phi of a 2-channel transmit channel set, 64-QAM (PHYv3.0 table 6-8)
        self.seg_lock = threading.Lock()   # segment reassembly: bursts of two channel threads
        self._maps_ch = collections.Counter()
        self._prof = None
        self._tcc_try = 0
        # Multi-channel registration per MULPIv3.0, as a real CMTS (ARRIS) does it (receive-only
        # capture of 2026-10-12, sdr_cmts --mtc-std, the default):
        # 47.3 criteria all 0, Dynamic Range Window in the TCC (UCID 0, action 2 "change") and
        # never in the RNG-RSPs (TLV 14), TLV 52, TCC references from 0, initialization technique 3
        self.mtc_std = False
        # Multiple Transmit Channel mode, as MULPIv3.0 7.2.1.4 / Annex III have it (sdr_cmts
        # --mtc-owed): a queue-depth request only carries the bytes the CM had not requested yet,
        # so the CMTS owes the SUM of the requests not yet granted (primary SID -> bytes); every
        # grant to the modem (requested or in advance) pays some of it back, each MAP of each of
        # its channels takes up to a full grant, and while bytes are still owed every MAP carries
        # a Data Grant Pending (the CM then neither re-requests them nor times out).
        self.mtc_owed = False
        self.owed = {}
        self._bytes_n = {}
        self._seg_logged = 0

    # ------------------------------------------------------------ MAP hook (downstream thread)
    def channel_scheduler(self, ucid):
        """MAP scheduler of a further upstream channel (DownstreamMux.add_upstream)."""
        return lambda start_ms, free_ms: self.schedule(start_ms, free_ms, ucid)

    def mark_grants(self, grants):
        """MAP intervals for the upstream receiver: the data grants of a Multiple Transmit
        Channel mode flow flagged (IUC | mac.IUC_SEG), so that they are decoded as segments
        (the IUC may already carry mac.IUC_AHEAD)."""
        if not self.mtc_sids:
            return grants
        data = mac.data_iucs()
        return [(s, e, iuc | mac.IUC_SEG if (iuc & mac.IUC_MASK) in data and sid in self.mtc_sids else iuc, sid)
                for s, e, iuc, sid in grants]

    def _polls(self, ch):
        """What gets Station Maintenance polls on channel `ch`: the modems on the first one,
        their links on the others."""
        if ch == 1:
            return list(self.modems.values())
        # a lost channel keeps its polls (one per sm_period): the modem must answer them to come back
        # there (MULPIv3.0 8.4); it gets no data grants meanwhile
        return [m.links[ch] for m in self.modems.values() if ch in m.links and m.links[ch].state != "off"]

    def schedule(self, start_ms, free_ms, ch=1):
        if self.ch_back:
            self._ch_comeback()
        start_ts = start_ms * self.mux.ms_counts
        out = []
        with self.lock:
            for m in self._polls(ch):
                due = m.next_sm is not None and m.next_sm <= start_ts
                stuck = m.poll_deadline is not None and start_ts > m.poll_deadline
                if (due or stuck) and len(out) * SM_MINISLOTS + SM_MINISLOTS <= free_ms:
                    out.append((m.sid, mac.IUC_STATION_MAINT, SM_MINISLOTS))
                    # one poll in flight: the next one is planned once this one is answered
                    # (RNG-RSP sent) or reported empty, never earlier, so that a correction
                    # is never measured twice before the modem has applied it
                    m.next_sm = None
                    m.poll_deadline = start_ts + int(TS_RATE)
            used = sum(n for _, _, n in out)
            iuc_s, iuc_l = mac.data_iucs()
            short = mac.BURST_PROFILES[iuc_s]["max_burst"]
            granted = set()
            lag = self.rx_lag_ms(ch) if self.rx_lag_ms else 0.0
            hold_data = bool(self.lag_data_ms) and lag > self.lag_data_ms
            hold_ahead = bool(self.lag_ahead_ms) and lag > self.lag_ahead_ms
            if hold_data:
                self.n_held[f"data{ch}"] += 1
            elif hold_ahead:
                self.n_held[f"ahead{ch}"] += 1
            for sid, n in list(self.pending.items()):
                if hold_data or self.sid_ch.get(sid, 1) != ch or used + n > free_ms:
                    continue
                out.append((sid, iuc_s if n <= short else iuc_l, n))
                if self.mtc_sids:
                    self.mtc_stat[ch]["req_grants"] += 1
                    self.mtc_stat[ch]["req_ms"] += n
                used += n
                more = self.pending_more.pop(sid, 0)
                if more > 0:                            # the rest of a big request: next MAP
                    self.pending[sid] = self._minislots(more)
                    if more > self._bytes_255():
                        self.pending_more[sid] = more - self._bytes_255()
                    continue
                del self.pending[sid]
                granted.add(sid)
                self.grants += 1
                self.n["req"] += 1
            if self.mtc_owed:
                for msid, owe in list(self.owed.items()):
                    m = self.by_sid.get(msid)
                    sid = self._sid_on(m, ch) if m else None
                    if m is None:
                        del self.owed[msid]
                        continue
                    if sid is None:
                        continue
                    if owe > 0 and not hold_data and free_ms - used >= 8:
                        n = min(self._minislots(owe), free_ms - used)
                        out.append((sid, iuc_s if n <= short else iuc_l, n))
                        used += n
                        granted.add(sid)
                        self.owed[msid] = max(0, owe - self._bytes_in(n))
                        self.mtc_stat[ch]["req_grants"] += 1
                        self.mtc_stat[ch]["req_ms"] += n
                        self.n["req"] += 1
                    if self.owed.get(msid, 0) > 0:
                        out.append((sid, iuc_l, 0))     # Data Grant Pending
                        self.n["pending"] += 1
            self._maps_ch[ch] += 1
            give = self._maps_ch[ch] % self.grant_ahead_every == 0
            # an MTC flow's grants in advance go to its channels in turn (one per `every` MAPs),
            # not to all of them at once: the modem pads every grant it gets, data or not, and
            # each padding burst still costs the receiver a preamble search
            nch = len(self.us_chans) if self.us_chans else 1
            turn = (self._maps_ch[ch] // self.grant_ahead_every) % nch == (ch - 1) % nch
            for sid, (until, n) in list(self.active.items()):
                if self.sid_ch.get(sid, 1) != ch:
                    continue
                if start_ts > until or sid not in self.by_sid:
                    del self.active[sid]
                    continue
                n = min(255, max(n, int(round(n * self.grant_ahead_scale))))
                if (give and not hold_ahead and (turn or self.ahead_all or sid not in self.mtc_sids)
                        and sid not in granted and used + n <= free_ms):
                    # flagged for the upstream receiver (stripped from the MAP): only such a grant
                    # can come back as padding, so only it gets the padding look first
                    out.append((sid, (iuc_s if n <= short else iuc_l) | mac.IUC_AHEAD, n))
                    if self.mtc_owed and sid in self.mtc_sids:
                        msid = self.by_sid[sid].sid
                        if msid in self.owed:
                            self.owed[msid] = max(0, self.owed[msid] - self._bytes_in(n))
                    self.mtc_stat[ch]["ahead_grants"] += 1
                    self.mtc_stat[ch]["ahead_ms"] += n
                    used += n
                    self.n["ahead"] += 1
        return out

    # ------------------------------------------------------------ bursts (upstream thread)
    def on_burst(self, ev):
        b = ev.burst
        if b is None:                                   # nothing in a unicast grant
            if ev.iuc == mac.IUC_STATION_MAINT:
                self._miss(ev.sid)
            elif ev.iuc in (mac.IUC_SHORT_DATA, mac.IUC_LONG_DATA, mac.IUC_ADV_SHORT, mac.IUC_ADV_LONG):
                self.n["empty"] += 1                  # hold: the window runs out by itself
                if not self.grant_ahead_hold:
                    with self.lock:
                        self.active.pop(ev.sid, None)
            return
        info = b.info or {}
        where = {mac.IUC_INIT_MAINT: "IM", mac.IUC_STATION_MAINT: "SM", mac.IUC_REQUEST: "REQ"}.get(ev.iuc, ev.iuc)
        ch = getattr(ev, "us_ch", 1)
        if ch != 1:
            where = f"{where}@US{ch}"
        if b.frame is None:
            self.log(f"[US{ch if ch != 1 else ''}] rafale {where} non décodée ({b.error}): {b.power_db:.1f} dBFS, MER {b.mer:.1f} dB, "
                     f"{ev.err_counts / TS_RATE * 1e6:+.2f} µs, {b.freq:+.0f} Hz, corr {b.rho:.2f}"
                     + (f"\n     début du 1er bloc RS : {b.head}" if b.head else ""))
            if ev.iuc == mac.IUC_STATION_MAINT:
                self._miss(ev.sid)
            return
        padding = info.get("kind") == "SEG" and not info["pfi"] and b.frame[mac.SEG_HDR_LEN] == mac.STUFF
        if ev.iuc in mac.data_iucs() and self.grant_ahead_s and self.grant_ahead_hold and not padding:
            # still sending: keep the grants coming (not for a segment of padding only: in
            # Multiple Transmit Channel mode the modem answers every grant, data or not)
            self._extend_ahead(ev.sid)
        if padding:
            self.n["empty"] += 1
            if self.mtc_owed:
                m = self.by_sid.get(ev.sid)
                if m is not None:
                    with self.lock:
                        self.owed.pop(m.sid, None)
        if info.get("kind") == "SEG":                   # Multiple Transmit Channel mode
            self._segment(ev, b, info, where)
            return
        if info.get("fc") == mac.FC_CONCAT:             # several frames in one burst
            subs = mac.split_concat(b.frame, info)
            self.n["concat"] += 1
            if len(subs) != info.get("parm", len(subs)):
                self.log(f"[US] !! concaténation SID {ev.sid:#06x}: {len(subs)} trame(s) lisible(s) sur {info.get('parm')}")
            for frame, sub in subs:
                self._dispatch(ev, b, frame, sub, where)
            return
        self._dispatch(ev, b, b.frame, info, where)

    def _dispatch(self, ev, b, frame, info, where):
        """One MAC frame (alone in its burst, or out of a concatenation)."""
        kind = info.get("kind")
        mtype = info.get("mtype")
        if kind == "MGMT" and mtype in (mac.RNG_REQ, mac.INIT_RNG_REQ, mac.B_INIT_RNG_REQ) \
                and info.get("crc_ok"):
            if getattr(ev, "us_ch", 1) != 1:
                self._ranging_link(ev, b, info, where)
            else:
                self._ranging(ev, b, info, where)
        elif kind == "REQ" and "qbytes" in info:      # queue-depth based (bytes / 4)
            self._request_bytes(info["sid"], info["qbytes"] * REQ_MULT, b)
        elif kind == "REQ":
            self._request(info["sid"], info["minislots"], b)
        elif kind == "DATA":
            pig = mac.piggyback_request(info)
            if pig:
                self._request(*pig, b, piggyback=True)
            eth, ok = mac.pdu_ethernet(frame, info)
            if self.on_data:
                self.on_data(eth, ok, ev.sid)
        elif kind == "MGMT" and mtype in (mac.REG_REQ, mac.REG_ACK, mac.REG_REQ_MP) and info.get("crc_ok"):
            self._registration(info, b)
        elif kind == "MGMT" and mtype == mac.CM_STATUS and info.get("crc_ok"):
            self._cm_status(info)
        else:
            self.log(f"[US] trame {where} reçue: {info}")

    def _extend_ahead(self, sid):
        """A data burst from `sid`: its grants in advance go on for grant_ahead_s from now."""
        with self.lock:
            if sid in self.active:
                self.active[sid] = (self.mux.now_ts + int(self.grant_ahead_s * TS_RATE), self.active[sid][1])

    def _request(self, sid, minislots, b, piggyback=False):
        """Bandwidth request (REQ frame or piggyback): granted in the next MAP."""
        self.events.append((time.time(), "REQ", dict(sid=sid, minislots=minislots)))
        with self.lock:
            known = sid in self.by_sid
            if known and minislots:
                if REQ_ADD and sid in self.pending:
                    # (diagnostic: a request before the previous one was granted adds to it; with
                    # the edge PHY's longer request -> grant loop, a replaced request was lost)
                    tot = self.pending[sid] + minislots
                    self.pending[sid] = min(255, tot)
                    if tot > 255:
                        self.pending_more[sid] = self.pending_more.get(sid, 0) + self._bytes_in(tot - 255)
                else:
                    self.pending[sid] = minislots
                if self.grant_ahead_s:
                    self.active[sid] = (self.mux.now_ts + int(self.grant_ahead_s * TS_RATE), minislots)
            elif known and not self.grant_ahead_hold:   # 0: nothing more queued (former rule)
                self.active.pop(sid, None)
            # hold: a 0 (piggyback) only means nothing more right now; the grants go on
        now = time.time()
        if now - self.req_log_t > 1:
            more = f" (+{self.req_unlogged} autres en 1 s)" if self.req_unlogged else ""
            self.req_log_t, self.req_unlogged = now, 0
            what = "grant au MAP suivant" if known else "SID inconnu, ignorée"
            self.log(f"[US] REQ{' piggyback' if piggyback else ''} SID {sid:#06x}: {minislots} mini-slots "
                     f"({b.power_db:.1f} dBFS) -> {what}{more}")
        else:
            self.req_unlogged += 1

    # ------------------------------------------------------------ Multiple Transmit Channel mode
    def _segment(self, ev, b, hdr, where):
        """A segment of an upstream flow: back into MAC frames (Reassembler), then each frame
        handled as if it had come alone. The segment header's request is a piggyback request."""
        with self.lock:
            m = self.by_sid.get(ev.sid)
        if m is None or m.reasm is None:
            self.log(f"[US] segment de SID {ev.sid:#06x} sans flux en mode MTC : ignoré")
            return
        if self._seg_logged < 12:               # diagnostic: the first segments of the run
            self._seg_logged += 1
            self.log(f"[US{getattr(ev, 'us_ch', 1)}] segment SID {ev.sid:#06x} : {hdr}, {len(b.frame)} octets, "
                     f"début {b.frame[8:24].hex(' ')}")
        st = self.mtc_stat[getattr(ev, "us_ch", 1)]
        body = b.frame[SEG_HDR:]
        data = len(body.rstrip(bytes([mac.STUFF])))
        st["segs"] += 1
        st["data_bytes"] += data
        st["pad_bytes"] += len(body) - data
        st["pad_segs"] += data == 0
        if hdr["req"]:
            self._request_bytes(ev.sid, hdr["req"] * REQ_MULT, b, piggyback=True)
        with self.seg_lock:                     # two channels' threads: one at a time, in order
            frames = m.reasm.add(getattr(ev, "us_ch", 1), hdr, b.frame[SEG_HDR:], time.monotonic())
            for f in frames:
                info = mac.parse_us_frame(f)
                if info:
                    self._dispatch(ev, b, f, info, where)

    def _minislots(self, nbytes):
        """Mini-slots of a data grant carrying `nbytes` of a segment-header-ON flow (the
        segment header, FEC, preamble and guard added), long data profile, at most 255."""
        if self._prof is None:
            from .us_phy import profiles
            self._prof = profiles()
        p = self._prof[mac.data_iucs()[1]]
        syms = p.burst_symbols(nbytes + SEG_HDR) + p.guard
        return max(1, min(255, -(-syms // self.ms_syms)))

    def _bytes_in(self, n):
        """Most bytes an n mini-slot segment grant carries (long data profile)."""
        if n not in self._bytes_n:
            self._minislots(1)                          # loads the burst profiles
            p = self._prof[mac.data_iucs()[1]]
            lo, hi = 0, 1 << 16
            while lo < hi:                              # largest nbytes still within n mini-slots
                mid = (lo + hi + 1) // 2
                if -(-(p.burst_symbols(mid + SEG_HDR) + p.guard) // self.ms_syms) <= n:
                    lo = mid
                else:
                    hi = mid - 1
            self._bytes_n[n] = lo
        return self._bytes_n[n]

    def _sid_on(self, m, ch):
        """The modem's SID on upstream channel `ch` (its primary SID on the first channel), or
        None while that channel is not ranged."""
        if not self.us_chans or ch == self.us_chans[0][0]:
            return m.sid
        k = m.links.get(ch)
        return k.sid if k is not None and k.state == "ranged" else None

    def _bytes_255(self):
        """Most bytes a 255 mini-slot segment grant carries (long data profile)."""
        if getattr(self, "_b255", None) is None:
            lo, hi = 0, 1 << 16
            while lo < hi:                              # largest nbytes still within 255 mini-slots
                mid = (lo + hi + 1) // 2
                p = self._prof[mac.data_iucs()[1]] if self._prof else None
                if p is None:
                    self._minislots(1)
                    p = self._prof[mac.data_iucs()[1]]
                syms = p.burst_symbols(mid + SEG_HDR) + p.guard
                if -(-syms // self.ms_syms) <= 255:
                    lo = mid
                else:
                    hi = mid - 1
            self._b255 = lo
        return self._b255

    def _request_bytes(self, sid, nbytes, b, piggyback=False):
        """Queue-depth request (bytes) of a flow in Multiple Transmit Channel mode: shared out
        between the flow's ranged channels, each part granted to the flow's SID there."""
        self.events.append((time.time(), "REQ", dict(sid=sid, nbytes=nbytes)))
        with self.lock:
            m = self.by_sid.get(sid)
            if m is None or not nbytes:
                return                          # 0: nothing more queued; grants in advance go on
            self.mtc_stat[0]["reqs"] += 1
            self.mtc_stat[0]["req_bytes"] += nbytes
            self.mtc_stat[0]["req_max"] = max(self.mtc_stat[0]["req_max"], nbytes)
            sids = [m.sid] + [k.sid for k in m.links.values() if k.state == "ranged"]
            if self.mtc_owed:
                self.owed[m.sid] = min(self.owed.get(m.sid, 0) + nbytes, 4 << 20)
                if self.grant_ahead_s:
                    n = self._minislots(nbytes)
                    for s_ in sids:
                        self.active[s_] = (self.mux.now_ts + int(self.grant_ahead_s * TS_RATE), n)
                return
            # a small request (TCP ACKs...) on ONE channel, in turn: split, it made two bursts
            # where one does, and each burst costs the upstream processes about the same whatever
            # its size (2026-10-10: ~350 bursts/s against ~230 with one channel, processing
            # 250-1000 ms behind, grants dropped)
            if nbytes <= SPLIT_MIN_BYTES and len(sids) > 1:
                m.rr = (getattr(m, "rr", 0) + 1) % len(sids)
                grant_sids = [sids[m.rr]]
            else:
                grant_sids = sids
            share = -(-nbytes // len(grant_sids))
            n = self._minislots(share)
            # a share beyond one grant (255 mini-slots, ~13.8 KB at 64-QAM 5.12 Msym/s) is kept and
            # granted in the next MAPs: it was dropped, and each channel got one full grant per
            # request round trip (~45 ms): ~22 Mbit/s up whatever the number of channels, requests
            # of up to 256 KB (2026-10-11)
            more = share - self._bytes_255() if share > self._bytes_255() else 0
            for s_ in grant_sids:
                self.pending[s_] = n
                if more:
                    self.pending_more[s_] = more
                else:
                    self.pending_more.pop(s_, None)
            if self.grant_ahead_s:
                for s_ in sids:
                    self.active[s_] = (self.mux.now_ts + int(self.grant_ahead_s * TS_RATE), n)
        now = time.time()
        if now - self.req_log_t > 1:
            more = f" (+{self.req_unlogged} autres en 1 s)" if self.req_unlogged else ""
            self.req_log_t, self.req_unlogged = now, 0
            self.log(f"[US] REQ{' piggyback' if piggyback else ''} SID {sid:#06x}: {nbytes} octets -> "
                     f"{len(sids)} canal(aux) × {n} mini-slots ({b.power_db:.1f} dBFS){more}")
        else:
            self.req_unlogged += 1

    def _mtc_setup(self, m, tlvs, new_sid):
        """REG-REQ-MP of a modem that can transmit on several channels: its SIDs on the further
        channels (also their ranging SIDs), the TCC and the SID cluster of its upstream flow.
        Returns (clusters {UCID: SID}, TCC TLV bytes) or (None, b"")."""
        if not self.us_chans or len(self.us_chans) < 2:
            return None, b""
        caps = dict(cmcfg.parse(dict(tlvs).get(5, b"")))
        ntx = caps.get(24, b"\x00")[0] if caps.get(24) else 0
        if not ntx:
            self.log(f"[REG] {fmt_mac(m.mac)} : pas de mode multi-canal montant (capacité 5.24 absente), 1 canal")
            return None, b""
        adds = []
        for ucid, _f in self.us_chans[1:ntx]:
            k = m.links.get(ucid)
            if k is None:
                k = m.links[ucid] = Link(ucid, new_sid())
                with self.lock:
                    self.sid_ch[k.sid] = ucid
            k.state, k.next_sm, k.poll_deadline, k.misses = "ranging", None, None, 0
            u = next(x for x in self.mux.extra_us if x["us_id"] == ucid)
            _t, ucd = mac.ucd_body(u["us_id"], u["ccc"], u["ms_ticks"], u["ds_id"], u["freq"], u["mult"])
            adds.append((ucid, ucd, k.sid))
        # Dynamic Range Window: the one its RNG-RSPs already carry (same value -> "no action")
        pr = None if m.pr_qdb is None else m.pr_qdb / 4
        if m.drw_qdb is None:
            m.drw_qdb = self._drw(m)
        drw_db = m.drw_qdb / 4
        clusters = {self.us_chans[0][0]: m.sid}
        clusters.update({k.ucid: k.sid for k in m.links.values()})
        with self.lock:
            m.mtc = True
            m.reasm = mac.Reassembler(channels=list(clusters))
            self.mtc_sids.update(clusters.values())
        self.log(f"[REG] {fmt_mac(m.mac)} : mode multi-canal montant ({ntx} émetteurs) -> canaux "
                 + ", ".join(f"{u}:SID {s_:#06x}" for u, s_ in sorted(clusters.items()))
                 + f" ; puissance déclarée {'?' if pr is None else f'{pr:.2f} dBmV'}, "
                   f"fenêtre de dynamique {drw_db:.2f} dB sous Phi ({self.phi_db:.0f} dBmV)")
        # no Dynamic Range Window TCC: with it (UCID 0, action "no action" or after the same value in
        # the RNG-RSPs) the Sagem 3686 answered REG-ACK 209 reject-bad-tcc every time; without it,
        # it ranged on channel 2 and came online at once (2026-10-10). The RNG-RSPs carry the DRW.
        kw = dict(drw_action=None)
        if self.mtc_std:
            kw = dict(drw_action=2, technique=3, first_ref=0)
        var = os.environ.get("SDR_CMTS_TCC_VARIANTS")     # diagnostic: a TCC variant per REG-REQ-MP
        if var:
            vs = var.split(",")
            v = vs[self._tcc_try % len(vs)]
            self._tcc_try += 1
            kw = dict(keep_first="n" not in v, drw_action=None if "d" in v else (2 if "c" in v else 0),
                      technique=None if "t0" in v else (1 if "t1" in v else (4 if "t4" in v else (3 if "t3" in v else 2))))
            m.tcc_variant = v
            self.log(f"[REG] variante TCC « {v} » : {kw}")
        return clusters, registration.tcc_encodings(self.us_chans[0][0], adds, m.drw_qdb, **kw)

    def _pr_cap(self, m):
        """Highest transmit power (dBmV) the CMTS may command a modem that will be, or is, in
        Multiple Transmit Channel mode: Phi - Pload_min_set (PHYv3.0 6.2.18, "CMTS commands
        adjusting Pr_n MUST be consistent with" Pr_n <= Phi_n - Pload_min_set; 0 until the window
        is set at registration). None with one upstream channel."""
        if not self.us_chans or len(self.us_chans) < 2:
            return None
        return self.phi_db - (m.drw_qdb or 0) / 4

    def _power_step(self, dp, ssap, cap_db):
        """Power correction (1/4 dB, RNG-RSP) for a burst dp dB below the target, from a modem
        reporting its transmit power ssap (1/4 dBmV, or None): not above cap_db. A modem left at
        54.25 dBmV by single-channel ranging, above the 54 dBmV Phi of its 2-channel set, could
        not keep that power in any Dynamic Range Window and the Sagem 3686 rejected its
        registration (REG-ACK 210 reject-dynamic-range-window-violation, 2026-11-11); in Multiple
        Transmit Channel mode it ignored a +12.25 dB step past Phi and the CMTS asked it again
        for ever (never success, its bursts 12 dB under the target). Returns (step, power OK):
        OK within the tolerance, or at the cap when more is wanted."""
        if ssap is None or cap_db is None:
            return max(-128, min(127, round(4 * dp))), abs(dp) <= self.tol[1]
        room = cap_db - ssap / 4                       # dB the modem may still go up (< 0: over)
        step = min(dp, room)
        pq = max(-128, min(127, round(4 * step)))
        at_cap = dp > room and room <= 0.25
        return pq, (abs(dp) <= self.tol[1] or at_cap) and room >= 0

    def _drw(self, m):
        """Pload_min_set (1/4 dB below Phi) putting the modem's reported power in the middle of
        the 12 dB Dynamic Range Window (PHYv3.0 6.2.18: Pload_min_set <= Phi - Pr <= it + 12)."""
        if m.pr_qdb is None:
            return 0
        return max(0, min(255, round(4 * (self.phi_db - m.pr_qdb / 4 - 6))))

    def _ranging_link(self, ev, b, info, where):
        """RNG-REQ on a further upstream channel (unicast ranging of a TCC "add", then periodic
        Station Maintenance): same corrections as on the first channel, RNG-RSP for that channel."""
        ucid = getattr(ev, "us_ch", 1)
        req_sid = info.get("sid", 0)
        with self.lock:
            m = self.by_sid.get(req_sid) or self.by_sid.get(ev.sid)
            k = m.links.get(ucid) if m else None
            if k is None or ev.sid != k.sid:
                self.log(f"[US{ucid}] RNG-REQ de {fmt_mac(info['sa'])} SID {req_sid:#06x} en {where} : inattendu, ignoré")
                return
            k.misses = 0
            k.n_req += 1
            ta = round(ev.err_counts)
            dp = self.target - b.power_db
            pq, p_ok = self._power_step(dp, info.get("ssap"), self._pr_cap(m))
            fq = max(-32768, min(32767, round(b.freq if b.inverted else -b.freq)))
            ok = abs(ev.err_counts) <= self.tol[0] and p_ok and abs(b.freq) <= self.tol[2]
            status = mac.RNG_SUCCESS if ok else mac.RNG_CONTINUE
            newly = ok and k.state in ("ranging", "lost")
            back = newly and k.state == "lost"
            if newly:
                k.state = "ranged"
            k.last = dict(err_us=ev.err_counts / TS_RATE * 1e6, power=b.power_db, freq=b.freq, mer=b.mer)
            if "ssap" in info:
                k.last["pr_dbmv"] = info["ssap"] / 4
            rx_ts = ev.rx_ts
        sname = "success" if ok else "continue"
        self.log(f"[US{ucid}] RNG-REQ {fmt_mac(m.mac)} {where} SID {req_sid:#06x}: arrivée "
                 f"{ev.err_counts / TS_RATE * 1e6:+8.3f} µs, {b.power_db:6.1f} dBFS, {b.freq:+6.0f} Hz, "
                 f"MER {b.mer:4.1f} dB" + (f", Pr {info['ssap'] / 4:.2f} dBmV" if "ssap" in info else "")
                 + f" -> RNG-RSP {sname} TA {ta:+d} P {pq / 4:+.2f} dB F {fq:+d} Hz")
        if not self.respond:
            return
        frame = mac.rng_rsp_msg(self.mux.sa, m.mac, k.sid, ucid, ta, pq, fq, status)

        def sent(air_ts, k=k, ok=ok):
            with self.lock:
                k.next_sm = air_ts + (self.sm_period if ok else self.sm_retry)
                k.poll_deadline = None
            self.n_rsp += 1
        self.mux.ucast.append((frame, sent))
        if newly:
            self.log(f"[CMTS] {fmt_mac(m.mac)} canal montant {ucid} SID {k.sid:#06x}: "
                     + ("de retour (success), à nouveau utilisé" if back else "RANGING TERMINÉ (success)"))

    def _registration(self, info, b):
        sid, body = info["sid"], info["body"]
        with self.lock:
            m = self.by_sid.get(sid)
        if m is None:
            self.log(f"[REG] !! {('REG-REQ', 'REG-ACK')[info['mtype'] == mac.REG_ACK]} de SID {sid:#06x} inconnu")
            return
        if info["mtype"] == mac.REG_ACK:
            resp = body[2] if len(body) > 2 else None
            lost = []
            try:
                for e in registration.parse_tcc_errors(cmcfg.parse(body[3:])):
                    self.log(f"[REG] !! {fmt_mac(m.mac)} REG-ACK {e}")
            except ValueError:
                pass
            if resp == 30:                              # partial service: registered, fewer channels
                for t, v in cmcfg.parse(body[3:]):
                    if t == 49:
                        lost += [x for s_, sv in cmcfg.parse(v) if s_ == 6 for x in sv]
                self.log(f"[REG] !! {fmt_mac(m.mac)} REG-ACK : service partiel, canaux descendants non acquis : "
                         f"{lost or '?'}")
                if self.bonding and getattr(m, "dsid", None):
                    kept = [c for c, _ in self.bonding if c not in lost]
                    m.channels_ok = kept                 # the bridge only uses these
                    # the DSID is kept even with the primary alone: the modem goes on trying the
                    # others (MULPIv3.0 8.4) and reports them with CM-STATUS, then they are used
                resp = 0
            if resp == 0:
                if m.state != "online":
                    m.state, m.online_at = "online", time.time()
                    self.log(f"[REG] {fmt_mac(m.mac)} SID {sid:#06x}: REG-ACK ok -> MODEM EN LIGNE")
                    if getattr(m, "dsid", None):
                        self.bonded[m.mac] = m.dsid
                        ok = getattr(m, "channels_ok", None) or [c for c, _ in self.bonding]
                        self.bonded_channels[m.mac] = ok
                        self.log(f"[REG] {fmt_mac(m.mac)} : trafic unicast agrégé sur "
                                 f"{len(ok)} canaux ({', '.join(map(str, ok))}), DSID {m.dsid:#x}")
            else:
                self.log(f"[REG] !! {fmt_mac(m.mac)} REG-ACK réponse {resp} ({body.hex()})"
                         + (f" [variante TCC « {m.tcc_variant} »]" if getattr(m, "tcc_variant", None) else "") + ": " + "; ".join(
                    cmcfg.describe(cmcfg.parse(body[3:]), indent="")))
            return
        mp = info["mtype"] == mac.REG_REQ_MP          # DOCSIS 3.0 (MDD present): SID, fragments, TLVs
        name = "REG-REQ-MP" if mp else "REG-REQ"
        if mp:
            nfrag, fseq = body[2], body[3]
            m.frags = getattr(m, "frags", {})
            m.frags[fseq] = body[4:]
            if len(m.frags) < nfrag:
                return                                  # wait for the other fragments
            raw_tlvs = b"".join(m.frags[k] for k in sorted(m.frags))
            m.frags = {}
            body = body[:4] + raw_tlvs                  # same key for the retransmission check
        else:
            raw_tlvs = body[2:]
        try:
            tlvs = cmcfg.parse(raw_tlvs)
        except ValueError as e:
            self.log(f"[REG] !! {name} de {fmt_mac(m.mac)} illisible: {e}")
            return
        if m.reg and m.reg[0] == body:                  # retransmission: same answer
            for f in (m.reg[1] if isinstance(m.reg[1], list) else [m.reg[1]]):
                self.mux.ucast.append((f, None))
            self.log(f"[REG] {fmt_mac(m.mac)} {name} répété -> même réponse")
            return
        self.log(f"[REG] {fmt_mac(m.mac)} SID {sid:#06x}: {name} ({len(body)} octets, {b.power_db:.1f} dBFS)")
        try:
            m.announced = modeminfo.from_regreq(tlvs, mp)          # for the status page
        except Exception as e:                                     # noqa: BLE001 - never blocks registration
            self.log(f"[REG] !! capacités de {fmt_mac(m.mac)} illisibles : {e}")
        for line in cmcfg.describe(tlvs):
            self.log(line)
        got = dict(tlvs).get(cmcfg.CMTS_MIC)
        mic_ok = got is not None and cmcfg.cmts_mic(tlvs, self.secret) == got
        response = 0
        if not mic_ok:
            self.log(f"[REG] !! CMTS MIC {'absent' if got is None else 'faux'} (secret « {self.secret} » "
                     f"différent de celui du fichier de config ?)"
                     + (" -> refus" if self.strict_mic else " -> accepté quand même (--strict-mic pour refuser)"))
            if self.strict_mic:
                response = 1

        def new_sfid():
            self.next_sfid += 1
            return self.next_sfid - 1

        def new_sid():
            with self.lock:
                s = self.next_sid
                self.next_sid = self.next_sid % 0x1FFF + 1
                self.by_sid[s] = m
            return s

        bonded = bool(mp and self.bonding)
        clusters, tcc = self._mtc_setup(m, tlvs, new_sid) if (mp and response == 0) else (None, b"")
        rsp_tlvs, flows = registration.build_response(tlvs, m.sid, new_sfid, new_sid,
                                                      version=3 if mp else getattr(self, "docsis_version", 1),
                                                      bonded=bonded, clusters=clusters,
                                                      criteria=self.mtc_std) if response == 0 else (b"", [])
        rsp_tlvs += tcc
        if clusters and self.mtc_std:
            rsp_tlvs += registration.init_channel_timeout(60)
        if bonded and response == 0:
            rcc, rcp_id = registration.receive_channel_config(tlvs, self.bonding)
            if len(self.bonding) > 8 or not rcp_id:      # what the modem can receive, to choose a profile
                for line in registration.describe_rcps(tlvs):
                    self.log(f"[REG] RCP {line}")
            rsp_tlvs += rcc
            if rcp_id:
                m.dsid = getattr(m, "dsid", None) or self.next_dsid
                self.next_dsid += 1
                rsp_tlvs += registration.dsid_encoding(m.dsid, [cid for cid, _ in self.bonding])
            self.log(f"[REG] RCC : profil {rcp_id.hex() if rcp_id else 'aucun adapté'}, canaux "
                     + ", ".join(f"{cid}@{f / 1e6:.0f} MHz" for cid, f in self.bonding))
        if mp:                                          # one frame, or fragments when too long
            frames = mac.reg_rsp_mp_msgs(self.mux.sa, m.mac, sid, response, rsp_tlvs)
        else:
            frames = [mac.reg_rsp_msg(self.mux.sa, m.mac, sid, response, rsp_tlvs)]
        frame = frames if len(frames) > 1 else frames[0]
        m.reg, m.flows = (body, frame), flows
        if response == 0:
            m.state = "registering"
        if clusters:
            def sent(air_ts, m=m):              # the modem now ranges on its new channels
                with self.lock:
                    for k in m.links.values():
                        if k.state == "ranging":
                            k.next_sm = air_ts + int(0.02 * TS_RATE)
            for f in frames[:-1]:
                self.mux.ucast.append((f, None))
            self.mux.ucast.append((frames[-1], sent))
        else:
            for f in frames:
                self.mux.ucast.append((f, None))
        self.log(f"[REG] {'REG-RSP-MP' if mp else 'REG-RSP'}{f' ({len(frames)} fragments)' if len(frames) > 1 else ''} "
                 f"{registration.RESPONSE.get(response, response)} -> {fmt_mac(m.mac)}: "
                 + ", ".join(f"flux {d} réf {r} SFID {f}" + (f" SID {s:#06x}" if s else "") for d, r, f, s in flows))

    def _cm_status(self, info):
        """CM-STATUS (MULPIv3.0 6.4.34): acknowledged; a downstream channel lost / recovered is taken
        out of / put back into the channels the bridge uses for this modem's bonded traffic."""
        body = info.get("body", b"")
        if len(body) < 3:
            return
        tid, event = struct.unpack(">HB", body[:3])
        with self.lock:
            m = self.modems.get(info["sa"])
        self.mux.ucast.append((mac.cm_status_ack_msg(self.mux.sa, info["sa"], tid, event), None))
        if m is None:
            return
        ds, us, text = [], [], ""
        try:
            for t, v in cmcfg.parse(body[3:]):
                if t != 1:
                    continue
                for st, sv in cmcfg.parse(v):
                    if st == 4 and sv:
                        ds.append(sv[0])
                    elif st == 5 and sv:
                        us.append(sv[0])
                    elif st == 2:
                        text = sv.decode("latin-1", "replace")
        except ValueError:
            pass
        seen = getattr(m, "status_seen", {})
        m.status_seen = seen
        repeat = seen.get(event) == tid
        seen[event] = tid
        self.events.append((time.time(), "CM-STATUS", dict(event=event, tid=tid, ds=ds, us=us)))
        if repeat:
            return
        what = mac.CM_STATUS_EVENTS.get(event, f"événement {event}")
        chans = (f" canaux descendants {ds}" if ds else "") + (f" canaux montants {us}" if us else "")
        self.log(f"[CM-STATUS] {fmt_mac(m.mac)} #{tid} : {what}{chans}" + (f" ({text})" if text else ""))
        if not ds or not self.bonding or m.mac not in self.bonded:
            return
        all_ds = [c for c, _ in self.bonding]
        now = time.monotonic()
        held = []
        with self.lock:
            cur = list(self.bonded_channels.get(m.mac, all_ds))
            if event in (2, 1):                   # lost: no more bonded traffic there
                cur = [c for c in cur if c not in ds or c == all_ds[0]]
                for c in ds:
                    # a channel lost again and again (at the edge of the modem's reception: every
                    # bonded flow stalls each time it goes back to it) is held out for a while
                    # before its next comeback: 30 s, doubling up to 10 min (2026-11-30, 8 DS on
                    # two edge PHY boards: 298 MHz lost every 10-20 s, TCP down from 320 to 2 Mbit/s)
                    h = self.ch_hold.setdefault((m.mac, c), dict(losses=[], until=0.0, k=0))
                    h["losses"] = [t for t in h["losses"] if now - t < CH_FLAP_WINDOW] + [now]
                    if len(h["losses"]) >= 2:
                        h["until"] = now + min(CH_HOLD_MAX, CH_HOLD_FIRST * 2 ** h["k"])
                        h["k"] += 1
            elif event in (5, 4):                 # (re)acquired: used again
                for c in ds:
                    h = self.ch_hold.get((m.mac, c))
                    if c in all_ds and h and h["until"] > now:
                        held.append(c)
                        self.ch_back[(m.mac, c)] = h["until"]
                cur = sorted(set(cur) | {c for c in ds if c in all_ds and c not in held})
            else:
                return
            self.bonded_channels[m.mac] = cur
        self.log(f"[CM-STATUS] {fmt_mac(m.mac)} : trafic agrégé maintenant sur {len(cur)} canaux "
                 f"({', '.join(map(str, cur))})"
                 + (f" ; canal {', '.join(map(str, held))} tenu à l'écart (décroche sans cesse), repris dans "
                    f"{max(self.ch_hold[(m.mac, c)]['until'] for c in held) - now:.0f} s" if held else ""))

    def _ch_comeback(self):
        """Channels held out after repeated losses, back in their modem's bonding once the hold is over
        (called with each MAP)."""
        now = time.monotonic()
        if not self.ch_back or min(self.ch_back.values()) > now:
            return
        done = []
        with self.lock:
            for (mac_, c), until in list(self.ch_back.items()):
                if until <= now:
                    del self.ch_back[(mac_, c)]
                    if mac_ in self.bonded_channels:
                        self.bonded_channels[mac_] = sorted(set(self.bonded_channels[mac_]) | {c})
                        done.append((mac_, c))
        for mac_, c in done:
            self.log(f"[CM-STATUS] {fmt_mac(mac_)} : canal {c} repris après sa mise à l'écart "
                     f"(trafic agrégé sur {len(self.bonded_channels[mac_])} canaux)")

    def _miss(self, sid):
        with self.lock:
            m = self.by_sid.get(sid)
            if not m:
                return
            ucid = self.sid_ch.get(sid)
            if ucid is not None and ucid in m.links:   # a further upstream channel
                k = m.links[ucid]
                k.misses += 1
                k.poll_deadline = None
                k.next_sm = self.mux.now_ts + (self.sm_period if k.state == "lost" else self.sm_retry)
                # a channel being added: the modem may take seconds before ranging there (with 3
                # channels to add, 16 polls = 0.5 s was too short: REG-ACK "T4 timeout" for each,
                # 2026-10-10); polls go on for ~20 s. A ranged channel: as on the first one.
                limit = MAX_MISSES if k.state == "ranged" else int(20 / max(self.sm_retry / TS_RATE, 1e-3))
                if k.misses >= limit and k.state != "lost":
                    # set aside, not given up: on 2026-10-10 a 128 ms downstream gap made the modem
                    # miss 16 polls (0.5 s) on channel 2, which was then never polled again: the
                    # speedtest that followed ran on one upstream channel
                    k.state = "lost"
                    for s_ in (k.sid,):
                        self.pending.pop(s_, None)
                        self.pending_more.pop(s_, None)
                        self.active.pop(s_, None)
                    self.log(f"[CMTS] {fmt_mac(m.mac)} canal montant {ucid} SID {sid:#06x}: {k.misses} Station "
                             f"Maintenance sans réponse, canal mis de côté (polls toutes les "
                             f"{self.sm_period / TS_RATE:.0f} s jusqu'à son retour)")
                return
            m.misses += 1
            m.poll_deadline = None
            m.next_sm = self.mux.now_ts + self.sm_retry
            if m.misses >= MAX_MISSES:
                self.log(f"[CMTS] {fmt_mac(m.mac)} SID {sid:#06x}: {MAX_MISSES} Station Maintenance sans "
                         f"réponse, modem oublié")
                for s in [s for s, x in self.by_sid.items() if x is m]:
                    del self.by_sid[s]
                    self.pending.pop(s, None)
                    self.pending_more.pop(s, None)
                del self.modems[m.mac]

    def _ranging(self, ev, b, info, where):
        addr = info["sa"]
        req_sid = info.get("sid", 0)
        if ev.iuc == mac.IUC_INIT_MAINT and req_sid and req_sid in self.by_sid:
            # a Station Maintenance answer measured against the IM interval: its timing error
            # is meaningless (a +2000 us "correction" lost the modem on 2026-10-09)
            self.log(f"[US] !! RNG-REQ de {fmt_mac(addr)} SID {req_sid:#06x} trouvée dans une fenêtre IM: "
                     f"réponse de Station Maintenance mal attribuée, ignorée")
            return
        initial = ev.iuc == mac.IUC_INIT_MAINT or req_sid == 0
        with self.lock:
            m = self.modems.get(addr)
            if m is None:
                if not initial:
                    self.log(f"[US] RNG-REQ de {fmt_mac(addr)} en {where} mais modem inconnu: ignoré")
                    return
                m = Modem(addr, self.next_sid)
                self.next_sid = self.next_sid % 0x1FFF + 1
                self.modems[addr], self.by_sid[m.sid] = m, m
            elif not initial and ev.sid != m.sid:
                self.log(f"[US] RNG-REQ de {fmt_mac(addr)} dans le SM du SID {ev.sid:#x}: ignoré")
                return
            if initial:                                 # (re)initialisation: forget the registration
                m.state, m.reg, m.flows = "ranging", None, []
                self.bonded.pop(m.mac, None)
                if m.mtc:                               # back to one channel, no segments
                    self.mtc_sids.discard(m.sid)
                    for k in m.links.values():
                        k.state = "off"                 # until the next registration
                        self.mtc_sids.discard(k.sid)
                        self.pending.pop(k.sid, None)
                        self.pending_more.pop(k.sid, None)
                        self.active.pop(k.sid, None)
                    m.mtc, m.reasm = False, None
            m.misses = 0
            m.n_req += 1
            # measurements -> adjustments
            ta = round(ev.err_counts)                              # >0: the CM must transmit earlier
            dp = self.target - b.power_db
            pq, p_ok = self._power_step(dp, info.get("ssap"), self._pr_cap(m))
            fq = round(b.freq if b.inverted else -b.freq)
            fq = max(-32768, min(32767, fq))
            ok = (not initial and abs(ev.err_counts) <= self.tol[0] and p_ok
                  and abs(b.freq) <= self.tol[2])
            status = mac.RNG_SUCCESS if ok else mac.RNG_CONTINUE
            newly = ok and m.state == "ranging"
            if newly:
                m.state, m.success_at = "ranged", time.time()
            m.last = dict(err_us=ev.err_counts / TS_RATE * 1e6, power=b.power_db, freq=b.freq, mer=b.mer)
            if self.us_chans and len(self.us_chans) > 1 and "ssap" in info:
                m.pr_qdb = info["ssap"]                    # transmit power reporting (MDD TLV 12)
                m.last["pr_dbmv"] = m.pr_qdb / 4
                if m.drw_qdb is None and not initial:      # set once, before registration
                    m.drw_qdb = self._drw(m)
            rx_ts = ev.rx_ts
        line = (f"[US] RNG-REQ {fmt_mac(addr)} {where} SID {info.get('sid', 0):#06x} -> {m.sid:#06x}: "
                f"arrivée {ev.err_counts / TS_RATE * 1e6:+8.3f} µs, {b.power_db:6.1f} dBFS, "
                f"{b.freq:+6.0f} Hz, MER {b.mer:4.1f} dB"
                + (f", RS corr {b.rs_fixed}" if b.rs_fixed else "") + (", octets LSB-first" if b.bitrev else "")
                + (", spectre inversé" if b.inverted else "")
                + ("  !! SATURATION ADC: baisse --us-gain" if b.peak > 0.95 else ""))
        self.events.append((time.time(), "RNG-REQ", dict(sid=m.sid, initial=initial, **m.last)))
        if not self.respond:
            self.log(line + "  (écoute seule, pas de RNG-RSP)")
            return
        frame = mac.rng_rsp_msg(self.mux.sa, addr, m.sid, self.us_chan_id, ta, pq, fq, status,
                                drw_qdb=None if self.mtc_std else m.drw_qdb)
        sname = "success" if status == mac.RNG_SUCCESS else "continue"

        def sent(air_ts, m=m, ok=ok, rx_ts=rx_ts):
            delay_ms = (air_ts - rx_ts) / TS_RATE * 1e3
            with self.lock:
                m.next_sm = air_ts + (self.sm_period if ok else self.sm_retry)
                m.poll_deadline = None
            self.events.append((time.time(), "RNG-RSP", dict(sid=m.sid, status=sname, delay_ms=delay_ms)))
            self.n_rsp += 1
            self.log(f"     RNG-RSP {sname:8s} TA {ta:+d} ({ta / TS_RATE * 1e6:+.2f} µs) P {pq / 4:+.2f} dB "
                     f"F {fq:+d} Hz, à l'antenne {delay_ms:.0f} ms après la rafale"
                     + ("  !! > 200 ms (T3 du modem)" if delay_ms > 200 else ""))
        self.log(line)
        self.mux.ucast.append((frame, sent))
        if newly:
            self.log(f"[CMTS] {fmt_mac(addr)} SID {m.sid:#06x}: RANGING TERMINÉ (success)")

    def acquiring(self):
        """True when no modem is known or one is not online yet (Initial Maintenance needed)."""
        with self.lock:
            return not self.modems or any(m.state != "online" for m in self.modems.values())

    def summary(self):
        with self.lock:
            return [dict(mac=fmt_mac(m.mac), sid=m.sid, state=m.state, n_req=m.n_req, **m.last,
                         links={u: (k.sid, k.state) for u, k in m.links.items()} if m.mtc else {},
                         reasm=dict(m.reasm.stats) if m.reasm else None,
                         announced=getattr(m, "announced", None), devices=dict(getattr(m, "devices", {})))
                    for m in self.modems.values()]
