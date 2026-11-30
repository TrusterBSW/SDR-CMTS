# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 BILLY Rémi - see LICENSE and COMMERCIAL.md
"""--edgephy-host with a .local name (cmts/edgephy.py mdns_resolve / resolve_host): the Fishball
7020's DHCP address changes (10.5.1.144 -> .145 on 2026-11-29), its avahi name does not. A fake
responder on the loopback answers the legacy unicast query, with and without name compression."""
import os
import socket
import struct
import sys
import threading

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cmts import edgephy  # noqa: E402

ok_all = True


def check(name, ok, detail=""):
    global ok_all
    ok_all &= bool(ok)
    print(f"{'OK ' if ok else 'KO '} {name}" + (f" : {detail}" if detail else ""))


def responder(compress, other_first=False):
    srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    srv.bind(("127.0.0.1", 0))

    def run():
        d, a = srv.recvfrom(1500)
        name = d[12:d.index(b"\0", 12) + 1]
        rr = []
        if other_first:                                # an A record of another name first
            rr.append(b"\x05other\x05local\x00" + struct.pack(">HHIH", 1, 0x8001, 120, 4) + bytes([10, 0, 0, 9]))
        owner = b"\xc0\x0c" if compress else name     # (offset 12: the question's name)
        rr.append(owner + struct.pack(">HHIH", 1, 0x8001, 120, 4) + socket.inet_aton("10.5.1.145"))
        srv.sendto(d[:2] + struct.pack(">HHHHH", 0x8400, 1, len(rr), 0, 0) + d[12:] + b"".join(rr), a)

    threading.Thread(target=run, daemon=True).start()
    return srv.getsockname()


check("nom .local résolu par mDNS (réponse en monodiffusion)",
      edgephy.mdns_resolve("fishball7020.local", server=responder(False)) == "10.5.1.145")
check("réponse avec le nom compressé et un autre enregistrement A avant",
      edgephy.mdns_resolve("fishball7020.local", server=responder(True, True)) == "10.5.1.145")
srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
srv.bind(("127.0.0.1", 0))
check("pas de réponse : None", edgephy.mdns_resolve("x.local", timeout=0.1, tries=2, server=srv.getsockname()) is None)
check("une adresse IP passe telle quelle", edgephy.resolve_host("10.5.1.96", log=lambda s: None) == "10.5.1.96")
print("PASS" if ok_all else "FAIL")
sys.exit(0 if ok_all else 1)
