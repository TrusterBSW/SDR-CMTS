# sdr-cmts SDR : downstream EuroDOCSIS (étape 2) et ranging upstream (étape 3)

> **Étape 3 (upstream) :** voir la section [Étape 3](#étape-3--upstream-et-ranging-sdr_cmtspy) plus bas.
> `ds_tx.py` reste l'émetteur downstream seul ; `sdr_cmts.py` fait downstream + upstream sur le même B210.

Ce programme émet un downstream EuroDOCSIS (ITU-T J.83 Annex A, 64 ou 256-QAM, 6,952 Msym/s)
avec un USRP B210. Le flux transporte les messages MAC nécessaires pour qu'un vrai modem :

1. verrouille le downstream (QAM, FEC, MPEG) ;
2. se synchronise sur les messages **SYNC** (toutes les 10 ms) ;
3. lise l'**UCD**, qui annonce un canal upstream à 40 MHz, 1,28 Msym/s, QPSK ;
4. reçoive des **MAP** (toutes les 2 ms) qui contiennent une fenêtre *Initial Maintenance*
   toutes les 10 ms, puis **émette ses RNG-REQ** sur l'upstream.

Il n'y a pas encore de récepteur upstream. Le modem va donc tenter le ranging en boucle, en
augmentant sa puissance à chaque essai, puis recommencer son scan. C'est le comportement
attendu à cette étape.

## Fichiers

| Fichier | Rôle |
|---|---|
| `ds_tx.py` | Programme principal : émission B210, `--bench` ou `--out fichier.cfile` |
| `cmts/j83a.py` | Couche physique J.83A : randomisation, RS(204,188), entrelaceur I=12, mapping QAM différentiel, filtre RRC α=0,15 |
| `cmts/fastdsp.c` | Filtre polyphase en C, compilé automatiquement au premier lancement |
| `cmts/docsis_mac.py` | Messages SYNC, UCD et MAP, HCS/CRC, mise en paquets MPEG-TS (PID 0x1FFE) |
| `cmts/downstream.py` | Ordonnanceur et base de temps : l'horodatage 10,24 MHz est dérivé du compteur de symboles |
| `cmts/ts_demux.py` | TS → trames MAC DOCSIS → pcap Wireshark (servira aussi à la phase 1, l'écoute du réseau d'origine du modem) |
| `tests/` | Comparaison avec GNU Radio gr-dtv et test de bouclage complet |
| `sdr_cmts.py` | **Étape 3** : downstream + réception upstream + ranging sur un seul B210 ; `--sim` sans matériel |
| `cmts/us_phy.py` | Couche physique montante TDMA : RS, embrouilleur x^15+x^14+1, QPSK, RRC α=0,25 ; démodulateur de rafales |
| `cmts/upstream.py` | Base de temps commune TX/RX et découpage des intervalles des MAP dans le flux RX |
| `cmts/ranging.py` | RNG-REQ → RNG-RSP, SID temporaires, Station Maintenance |
| `cmts/sim_modem.py` | Modem simulé (machine d'état CM) pour tester toute la boucle sans matériel |

## Validations déjà faites (sans matériel)

- `tests/test_phy_vs_grdtv.py` : randomiseur, RS et entrelaceur sont **identiques bit à bit**
  à ceux de GNU Radio gr-dtv.
- `tests/test_loopback.py 64|256` : modulation, puis démodulation indépendante. Le décodage
  différentiel reprend littéralement l'équation booléenne de l'EN 300 429 ; le désentrelacement,
  le décodage RS et le désembrouillage sont ceux de gr-dtv. Résultat : 100 % des paquets TS
  sont identiques à l'émission, et toutes les trames sont lues par tshark avec un HCS valide.
- Les horodatages SYNC suivent l'horloge symbole à ±1 coup de 10,24 MHz près.
- Les MAP sont contigus (pas de 80 minislots) et arrivent au moins 2 ms avant leur début.
- Le mapping des constellations a été relevé sur les figures 7 et 8 de l'EN 300 429 V1.2.1.

**Pas encore testé : l'émission réelle avec le B210**, qui n'était pas branché pendant le
développement.

## Montage

```
B210 [TX/RX] ── coupleur A ──┬── modem
                              └── 8 dB ── coupleur B ──┬── B210 n°2 (lab_monitor.py)
                                                       └── HackRF / RTL-SDR (observer l'upstream à 40 MHz)
```

- **Banc fermé uniquement.** Jamais de liaison avec la prise du réseau d'origine.
- Niveau visé à l'entrée du modem : environ 0 dBmV (plage acceptée : −15 à +15 dBmV).
- Pour régler : commence avec `--gain 50` à travers un coupleur 1 vers 2 (niveau au modem ≈ gain − 50 dBmV), puis lis la puissance reçue
  sur `http://192.168.100.1`.

## Utilisation

```bash
python3 ds_tx.py --bench                      # vérifier que le PC tient le temps réel (> 1.2x conseillé)
python3 ds_tx.py --freq 474e6 --gain 50       # émettre
python3 ds_tx.py --freq 474e6 --qam 256       # en 256-QAM
python3 ds_tx.py --freq 474e6 --us-freq 60e6  # upstream annoncé à 60 MHz (pratique pour le B210 plus tard)
```

**Astuce :** le modem mémorise sa dernière fréquence downstream. Émettre sur l'ancienne
fréquence du réseau d'origine, relevée sur la page d'état du modem avant de le débrancher, évite un scan
complet qui peut durer plusieurs minutes. Sinon, utilise une fréquence de la grille européenne
de 8 MHz, par exemple 474 MHz, 306 MHz ou 330 MHz.

## Ce que tu dois observer

1. Voyant downstream du modem : il passe de clignotant à fixe.
2. Page `192.168.100.1` : downstream *Locked*, puissance et SNR (au-delà de 30 dB en 64-QAM,
   c'est bon).
3. Voyant upstream qui clignote, et **bursts visibles vers 40 MHz** sur le HackRF ou un RTL-SDR
   (gqrx, SDR++), environ toutes les 10 ms, de plus en plus forts.
4. Dans les logs du modem : des timeouts *T3* / *No Ranging Response*. C'est normal, il n'y a pas
   encore de RNG-RSP.

## Si ça ne verrouille pas

| Symptôme | Piste |
|---|---|
| Aucun verrouillage | Niveau trop fort ou trop faible : varie `--gain` de 10 dB en 10 dB. Vérifie la fréquence. Essaie `--qam 256`. |
| Verrouillage QAM sans SYNC (*T1 timeout*) | Note le message exact du journal du modem et rapporte-le. |
| Un `U` s'affiche dans la console | Underrun USB ou CPU : vérifie `--bench`, ferme les autres programmes, utilise un port USB 3. |

## Limites connues

- **Pas de MDD :** un modem DOCSIS 3.0 devrait se rabattre en mode 2.0.
- **Bouclage du compteur :** le timestamp 32 bits boucle toutes les 419 s. Le comportement des
  minislots à ce moment-là n'a pas encore été vérifié avec un vrai modem.
- **Upstream** : le ranging est fait par `sdr_cmts.py` (étape 3). Les grants de données, DHCP,
  TFTP et l'enregistrement restent à faire.

## Phase 1 : écoute du downstream du réseau d'origine (réception seule)

`origin_capture.py` démodule une capture IQ d'un canal EuroDOCSIS et ne garde **que les messages de
gestion diffusés à tous les modems** (SYNC, UCD, MAP, MDD). Les trames de données et les messages
unicast adressés à un modem sont jetés. Les captures IQ brutes contiennent tout le canal : supprime-les
une fois analysées.

```bash
# B210 sur RX2 : forcer master_clock_rate pour avoir EXACTEMENT 20 MS/s (sinon UHD prend 20,48 MS/s)
uhd_rx_cfile -a "type=b200,master_clock_rate=40e6" -A RX2 --spec A:A -f 282e6 -r 20e6 -g 38 -N 20000000 -s ch.sc16
./origin_capture.py ch.sc16 --fmt sc16 --pcap mgmt.pcap
python3 tests/analyze_mgmt.py mgmt.pcap 2      # statistiques SYNC/MAP (2 = taille de minislot en ticks)
python3 tests/sync_jitter.py ch.sc16 sc16 20e6  # précision des horodatages SYNC
```

### Ce qui a été observé sur le réseau d'origine (06/10/2026)

| Élément | Réseau d'origine | Mon émetteur |
|---|---|---|
| Plan de fréquences | DOCSIS de 282 à 530 MHz (6,952 Msym/s, 256-QAM, Annex A) ; TV DVB-C à 6,875 Msym/s sur 130–274 et 538–698 MHz | 6,952 Msym/s, 64 ou 256-QAM |
| Canaux primaires (d'après le MDD) | 282 et 314 MHz ; 290/298/306 ne sont pas primaires (pas de SYNC/MAP) | un seul canal primaire |
| **Orientation du spectre** | **inversée** par rapport à ma lecture de l'EN 300 429, confirmé par le B210 et le HackRF | **inversée par défaut** (`--no-invert` pour revenir) |
| PID utilisés | 0x1FFE (DOCSIS) et 0x1FFF (paquets nuls) uniquement | identique |
| SYNC | toutes les 10,0 ms, horodatage à l'octet 31 du paquet TS, gigue d'environ 100 ns crête à crête | identique |
| MAP | contigus, 256 minislots de 2 ticks (3,2 ms), envoyés au moins 2,3 ms à l'avance | contigus, 80 minislots de 4 ticks (2 ms), au moins 2,25 ms à l'avance |
| Initial Maintenance | 65 minislots environ toutes les 475 ms | 48 minislots toutes les 10 ms (plus fréquent, pratique en labo) |
| Backoffs ranging / data | 2–7 / 2–8 | 3–6 / 2–8 |
| UCD | type 29 (ATDMA) ; canaux montants à 34,8 / 41,2 / 47,6 / 54,0 / 60,4 MHz, 5,12 Msym/s, donc **sub-split 5–65 MHz** | type 2 (TDMA), 40 MHz, 1,28 Msym/s |
| MDD | présent (DOCSIS 3.0) | absent pour l'instant |

Le HackRF suffit à décoder les canaux du réseau d'origine (MER d'environ 25 dB), mais le B210 est bien meilleur (MER d'environ 34 dB).

### Mesures du 06/10/2026, entre 18 h et 18 h 30 (réception seule, comptages agrégés)

```bash
python3 count_modems.py --count 40         # modems en ligne (SID unicast vus dans les MAP)
python3 network_load.py --passes 3          # charge descendante des 32 canaux (~2,2 s par canal)
python3 upstream_analysis.py --count 10     # canaux montants : UCD + utilisation d'après les MAP
```

| Mesure | Résultat |
|---|---|
| SID unicast actifs dans le domaine MAC | 59 (stable dès la 1re seconde) ; 8 vus en maintenance périodique en 15 min |
| Descendant | 32 × 256-QAM = 1 605 Mbit/s ; données 3,7 Mbit/s en moyenne (0,2 %) ; signalisation 26 Mbit/s |
| Montant | 4 segments × 5 canaux (34,8 / 41,2 / 47,6 / 54,0 / 60,4 MHz), 5,12 Msym/s, 16-QAM : 102 Mbit/s bruts par segment ; utilisation d'environ 0,1 % |

## Étape 3 : upstream et ranging (`sdr_cmts.py`)

### Choix du matériel : le même B210 pour les deux sens

Le B210 fait le downstream sur **TX/RX** et reçoit l'upstream sur **RX2** (voie A). Les synthétiseurs
TX et RX de l'AD9361 sont indépendants : émettre à 306 MHz et recevoir à 60 MHz en même temps ne pose pas de problème.

La raison décisive est l'**horloge commune**. Un CMTS doit savoir à quel instant exact chaque
mini-slot arrive chez lui, et mesurer l'avance ou le retard du modem à mieux qu'une fraction de
symbole près (l'unité du *Timing Adjust* vaut 97,7 ns). Avec un seul B210, TX et RX partagent le même
compteur : chaque horodatage DOCSIS correspond à un échantillon RX exact, sans dérive. Avec un
second SDR, il faudrait une référence 10 MHz + PPS commune, ou bien suivre la dérive en démodulant le
downstream (± 20 ppm sur un HackRF, soit 20 µs de dérive par seconde).

| Option | Verdict |
|---|---|
| **Même B210** (TX/RX + RX2) | ✅ retenu : même horloge, horodatage matériel, 12 bits, USB 3 suffisant (13,9 + 3,5 MS/s) |
| 2e B210 | possible avec 10 MHz + PPS communs ; il reste plus utile en moniteur (`lab_monitor.py`) |
| HackRF | 8 bits, ±20 ppm, pas d'horodatage aligné avec le B210 : bien comme **observateur**, pas comme récepteur CMTS |
| RTL-SDR | 8 bits, 2,4 MS/s, horodatage USB imprécis : non |

Seule contrainte : UHD n'accorde pas l'AD9361 sous **50 MHz**. L'upstream est donc annoncé à
**60 MHz** par défaut, une fréquence que le réseau d'origine utilise déjà (60,4 MHz) et que ton modem sait donc émettre.
Le LO RX est réglé 3 MHz au-dessus, à 63 MHz, pour que la rafale ne tombe pas sur la fuite du LO au centre.
Le FPGA ramène ensuite le signal à 0 Hz. On garde ainsi l'horloge maître validée de 27,8 MHz.
Toute fréquence entre 53 et 64 MHz convient. Le canal montant EuroDOCSIS s'arrête à 65 MHz.
`--us-freq 40e6` reste possible : le LO passe alors à 52 MHz avec un décalage de 12 MHz, et l'horloge
monte automatiquement à 55,6 MHz.

### Montage

Matériel : un atténuateur 8 dB et deux coupleurs 1 vers 2 (un troisième en option).

```
B210 TX/RX ── coupleur A [entrée] ──┬── sortie 1 ── modem
                                     └── sortie 2 ── 8 dB ── coupleur B [entrée] ──┬── B210 RX2
                                                                                    └── HackRF (observation à 60 MHz, amp. OFF)
```

- **Downstream :** un seul passage dans un coupleur entre le B210 et le modem, comme le montage validé (`--gain 49`).
- **Upstream :** la rafale du modem passe d'une sortie du coupleur A à l'autre, donc par son **isolation**
  (15 à 25 dB, non mesurée), puis par le 8 dB et le coupleur B (3,5 dB). Au total, environ 27 à 37 dB.
- **Pire cas** (modem à sa puissance max, environ +9 dBm) : environ −17 dBm au plus sur RX2, plutôt −22 à −27 dBm.
  Les limites Ettus sont −15 dBm conseillé et 0 dBm au maximum. Un 3e coupleur en cascade devant RX2 ajoute 3,5 dB de marge.
- **Ne mets pas le modem sur l'entrée du coupleur A :** la rafale n'y perdrait que 15 dB, soit −6 dBm sur RX2.
- **Laisse tous les ports occupés** (ou bouchon 75 Ω) : un port en l'air dégrade l'isolation.
- **Ordre :** lance `sdr_cmts.py`, puis allume le modem. Pour arrêter, éteins le modem d'abord, puis Ctrl-C.
- Le 2e B210 (`lab_monitor.py`) peut remplacer le HackRF sur le coupleur B.

### Ce que fait le programme

1. Il émet le même downstream que `ds_tx.py` (SYNC, UCD, MAP). L'UCD annonce un nouveau préambule à
   faible autocorrélation, dont chaque IUC utilise un segment distinct. L'ancien motif `cc…0d…` était périodique
   et rendait l'instant d'arrivée ambigu de quelques symboles.
2. Il découpe le flux RX selon les MAP qu'il a lui-même émises. Un seuil d'énergie évite de démoduler
   le bruit ; les fenêtres retenues sont démodulées : corrélation du préambule (temps, phase, fréquence, puissance),
   QPSK, désembrouillage, RS, puis HCS/CRC.
3. **RNG-REQ en Initial Maintenance** → RNG-RSP (SID temporaire, *continue*, corrections de temps,
   de puissance et de fréquence).
4. **Station Maintenance** pour ce SID → RNG-REQ → RNG-RSP *success* dès que l'erreur reste sous
   0,15 µs, 1,5 dB et 300 Hz, puis une interrogation par seconde (le T4 du modem vaut 30 s). Une seule interrogation
   est en vol à la fois, pour ne jamais corriger deux fois avant que le modem ait appliqué la correction.
5. Les **REQ** (demandes de bande) sont décodées et affichées. On n'accorde pas encore de grant de données :
   c'est l'étape 4 (DHCP, TFTP, ToD, REG-REQ/RSP).

La latence entre une rafale et sa RNG-RSP à l'antenne est affichée ; elle doit rester sous 200 ms
(T3 du modem). Avec les réglages par défaut (`--tx-queue 6 --tx-frames 128`, environ 41 ms de chaîne descendante),
elle vaut environ 55 ms. Chaque bloc TX porte son heure d'émission : après un underflow, le B210 reprend à l'heure
prévue (un trou) au lieu de décaler tout le downstream, ce qui fausserait la référence de temps du récepteur.
Les blocs arrivés trop tard sont jetés et comptés en `L`. `--tx-untimed` rétablit l'ancien comportement.

### Utilisation

```bash
python3 tests/test_upstream_phy.py          # couche physique seule (bruit, fréquence, timing)
python3 tests/test_ranging_sim.py           # boucle complète avec modem simulé, 6 scénarios
python3 sdr_cmts.py --sim 3                # idem, avec le journal détaillé

python3 sdr_cmts.py --freq 306e6 --gain 49 --us-gain 10 --no-rsp --save-bursts captures/bursts   # écoute seule
python3 sdr_cmts.py --freq 306e6 --gain 49 --us-gain <réglé en T15>                            # ranging
```

Réglages utiles : `--us-gain` (gain RX, 30 par défaut), `--us-target` (puissance visée en dBFS, −20),
`--us-freq`, `--sm-period`, `--tx-queue` (tampon downstream, 6 blocs par défaut depuis le 2026-10-09).

**Priorité temps réel.** `sdr_cmts.py` passe tout le processus en `SCHED_RR 50` (`--rt-prio`, 0 pour désactiver),
pour que l'activité du PC ne retarde plus l'alimentation du B210. Il faut l'autoriser une fois, puis se reconnecter :
```bash
sudo mkdir -p /etc/security/limits.d        # absent par défaut sur Arch
printf '@usrp - rtprio 99\n@usrp - nice -20\n' | sudo tee /etc/security/limits.d/99-usrp.conf
ulimit -r     # après reconnexion : 99
```
Sans cette autorisation, le programme le signale au démarrage et tourne en priorité normale.
Sous KDE, le terminal est lancé par `systemd --user`, qui survit à une reconnexion : si `ulimit -r` reste à 0,
redémarre le PC, ou tape `sudo prlimit --pid $$ --rtprio=99:99 --nice=40:40` dans le shell avant de lancer le programme.
Après `prlimit`, `ulimit -r` affiche encore 0 sous zsh (il garde sa propre copie des limites) : c'est sans effet,
les programmes lancés ont bien 99. La seule vérification qui compte est la ligne verte `priorité temps réel SCHED_RR 50`.

**CPU.** Le B210 est sur le contrôleur USB 00:14.0, dont l'interruption est traitée par le CPU 0. Avec la priorité temps réel, un thread
du programme posé sur ce cœur affame le traitement USB (ksoftirqd tourne en priorité normale) et l'émission se bloque
jusqu'à plusieurs centaines de ms. `--cpus auto` (défaut) garde donc tout le processus hors du cœur qui reçoit les interruptions
USB et hors de son jumeau hyperthread (CPU 0 et 4 ici) ; `--cpus all` désactive cet isolement, `--cpus 1-3,5-7` le force.
`--performance` passe tous les CPU dans le gouverneur `performance` le temps du lancement (via sudo), puis restaure
le gouverneur et la préférence d'énergie d'origine à l'arrêt. Sans cette option, le programme signale un gouverneur autre que `performance`.

**Défauts du banc.** `python3 sdr_cmts.py` sans option équivaut à `--freq 306e6 --gain 49 --us-gain 20 --performance
--cpus auto --tx-frames 256`. Chaque lancement sur le matériel écrit `captures/cmts_<date>_<heure>.log` (la console sans
couleurs) : plus besoin de `tee` (`--log none` pour s'en passer). Le pcap reste à la demande : `--pcap` seul écrit
`captures/cmts_<date>_<heure>.pcap`, `--pcap FICHIER` choisit le nom. `--no-performance` garde le gouverneur actuel.

**Réserve d'émission.** `--tx-queue` (6 blocs, 15 ms ; 12 avant le passage en C) couvre seulement l'encodeur et la mise en forme. Contre un retard du thread
qui appelle `send()`, la seule réserve est ce qu'UHD a déjà passé à l'USB : `--tx-frames` (128 par défaut, 2040 échantillons
chacune, soit 18,8 ms ; 256 avant le passage en C ; cela ajoute autant de latence). Latence descendante ~41 ms (75 avant). La ligne d'état affiche `marge TX min` : l'avance minimale, sur les 5 s
écoulées, avec laquelle un bloc a été remis à UHD avant son heure d'antenne. Sous 0, des paquets sont jetés. UHD compte un `L`
par paquet USB en retard (0,147 ms), pas par bloc.

**Blocages de l'émission.** Un chien de garde (`cmts/stallwatch.py`) remplace les `U`/`L` en vrac d'UHD par une ligne datée par blocage :
durée, `t=` (même échelle que les lignes `[US]`), U/L perdus, puis le temps CPU de chaque thread pendant le blocage
et où chacun se trouvait (pile Python, état noyau R/S/D). « Chien de garde à l'heure » avec le thread principal dans
`send()` : attente du pilote USB. « Chien de garde bloqué / en retard » : un thread tenait le GIL, celui qui a consommé
du CPU pendant le blocage. Des U/L sans blocage du programme sont signalés à part (retard côté USB).

**Pcap.** `--pcap FICHIER` enregistre chaque trame montante décodée (RNG-REQ, REQ…) et chaque RNG-RSP envoyée,
horodatées sur la base de temps DOCSIS : l'écart entre une rafale et sa réponse dans Wireshark est celui du câble.
Le fichier est écrit au fil de l'eau, Wireshark peut l'ouvrir pendant l'essai (filtre `docsis_mgmt`, ou `docsis` pour voir aussi les REQ).
Les rafales déjà enregistrées avec `--save-bursts` se convertissent avec
`python3 tools/bursts2pcap.py captures/bursts -o captures/bursts.pcap`.

**Verbosité.** La console n'affiche que l'essentiel par défaut ; le journal `captures/cmts_*.log` reçoit toujours **tout** :

| Option | En plus à l'écran |
|---|---|
| (aucune) | démarrage, ligne d'état toutes les 5 s, toute ligne `!!`, vie du modem (ranging terminé, oublié, enregistrement, en ligne), DHCP/TFTP/ToD, blocages TX/RX |
| `-v` | échanges RNG-REQ/RNG-RSP, demandes de bande, rafales non décodées, détails sous une ligne (TLV du REG-REQ, instantané du chien de garde, fichier de config), messages `[INFO]` d'UHD |
| `-vv` | chaque trame qui traverse le pont |
| `-vvv` | scan d'énergie brute `[US-BRUT]`, bruit réseau du pont (IPv6, mDNS, IGMP) |

**Couleurs.** La console est colorée d'après le contenu des lignes : rouge pour les problèmes (`!!`, compteurs
`U`/`L`/`O` non nuls, rafales non décodées), cyan pour les `RNG-REQ`, jaune pour `RNG-RSP continue`, vert pour
`success` et `RANGING TERMINÉ`, magenta pour les `REQ`, gris pour `[US-BRUT]`, et l'heure en bleu sur la ligne d'état.
`--color auto` (défaut) ne colore que dans un terminal. `--color always` garde les couleurs à travers `tee`
(relire avec `less -R`), et `--color never` les supprime.

### Points à confirmer sur le vrai modem

- **Ordre des bits** : la spec envoie le MSB de chaque symbole RS en premier, mais elle note aussi que la
  convention MAC est LSB en premier. Le récepteur essaie les deux ; il affiche `octets LSB-first` si c'est le second cas.
- **Sens du spectre montant** : le récepteur essaie aussi le spectre conjugué et affiche `spectre inversé` si c'est le cas.
- Les rafales non décodées sont affichées avec leur puissance, MER et corrélation. Avec `--save-bursts`,
  l'IQ est enregistré pour une analyse hors ligne.

## Étape 4 : bande montante, provisionnement et enregistrement

`sdr_cmts.py` se comporte maintenant en CMTS « ponté » : il accorde la bande demandée par le modem, fait passer ses trames
Ethernet vers une interface Linux `cmts0`, et gère l'enregistrement DOCSIS. Les serveurs de provisionnement (DHCP, TFTP,
heure) sont à part, comme dans une tête de réseau classique.

```
modem ──DOCSIS──> sdr_cmts.py ──pont L2──> cmts0 (10.10.0.1) <── provision.py (DHCP, TFTP, ToD)
                  │ grants, REG-REQ/RSP/ACK                     <── ou tes propres serveurs (dnsmasq, ISC…)
```

### Deux façons de lancer
```bash
python3 sdr_cmts.py --all-in-one     # tout en un : lance aussi provision.py (sudo) sur cmts0
python3 sdr_cmts.py                  # CMTS seul : à toi de servir DHCP/TFTP/ToD sur cmts0
```
`cmts0` est créée au premier lancement (sudo : `ip tuntap add … user <toi>`, lien activé, ignorée par NetworkManager) et dure
jusqu'au redémarrage. `--tap none` désactive le pont. Avec tes propres serveurs, donne une adresse à `cmts0`
(`sudo ip addr add 10.10.0.1/24 dev cmts0`) ou relie-la à un pont Linux vers un vrai réseau isolé. Il faut au minimum :
DHCP avec options 1, 2, 3, 4 (serveur d'heure), `siaddr` + nom du fichier (66/67) ; TFTP du fichier de config ; heure RFC 868
(UDP 37, facultatif mais attendu).

### `provision.py`
```bash
sudo python3 provision.py                          # sur cmts0 : DHCP 10.10.0.10-99, TFTP « cm.cfg » généré, ToD
sudo python3 provision.py --config mon.cfg         # sert ton propre fichier de configuration
python3 provision.py --make-config cm.cfg          # écrit seulement le fichier généré (sans root)
python3 provision.py --show-config mon.cfg         # affiche un fichier de config et vérifie ses MIC
```
Le fichier généré (100 octets) : accès réseau, 4 CPE max, pas de chiffrement (BPI), un flux montant « best effort » à 1 Mbit/s
et un flux descendant à 20 Mbit/s, CM MIC et CMTS MIC. `--ds-rate`, `--us-rate`, `--max-cpe` le règlent ; `--prov-args`
de `sdr_cmts.py` les transmet (`--prov-args "--config mon.cfg"`).

### Secret partagé (CMTS MIC)
Le CMTS vérifie le CMTS MIC de chaque REG-REQ avec `--shared-secret` (par défaut `docsis-lab`, le même que `provision.py`).
Un MIC faux est signalé en rouge mais accepté, sauf avec `--strict-mic`. Avec un fichier fait par un autre outil, mets le même
secret des deux côtés.

### Ce que fait le CMTS
- **Bande montante** : chaque REQ (ou requête « piggyback » dans un en-tête étendu) reçoit un grant au MAP suivant :
  IUC 5 (données courtes) jusqu'à 12 mini-slots, IUC 6 au-delà. Un MAP s'allonge (jusqu'à 320 mini-slots) pour qu'un grant
  de 255 mini-slots tienne avec l'IM.
- **Ack Time des MAP** : il vaut maintenant le dernier mini-slot montant réellement traité. Avant, il annonçait un traitement
  qui n'avait pas encore eu lieu : le modem prenait sa REQ sans réponse pour une collision et la renvoyait aussitôt (les séries
  de 17 REQ en ~115 ms des essais T17).
- **Pont** : trames du modem → `cmts0` (FCS Ethernet vérifié), trames de `cmts0` → Packet PDU descendants. Chaque trame est
  résumée dans le journal (`[PONT] ↑ DHCP DISCOVER …`, `↓ TFTP DATA …`), 20 lignes/s au plus.
- **Enregistrement** : REG-REQ → vérification du CMTS MIC, un SFID par flux de service, le SID du ranging pour le premier flux
  montant, réponse aux capacités du modem (version plafonnée à DOCSIS 1.1 ; concaténation, fragmentation, PHS, DCC et multicanal
  refusés) → REG-RSP ; REG-ACK → `MODEM EN LIGNE`. Un REG-REQ répété reçoit la même REG-RSP.
- Non géré : REG-REQ-MP (DOCSIS 3.0 multi-fragments ; sans MDD sur le downstream, un modem 3.0 utilise le REG-REQ classique),
  BPI+, fragmentation et concaténation montantes.

### Tests sans radio
```bash
python3 tests/test_registration.py     # rafale de données IUC 6 décodée, REG-REQ/RSP/ACK, MAP allongé, Ack Time
python3 tests/test_provision_tap.py    # provision.py via cmts0 (sudo) : DHCP, ARP, ToD, TFTP + MIC
```

## Accélération C du récepteur montant (2026-10-09)

`cmts/usdsp.c` (compilé automatiquement au premier lancement en `cmts/_usdsp.so`, chargé par `cmts/cdsp.py`)
contient les calculs par symbole et par octet du récepteur de rafales :

| Fonction | Rôle | Prévu pour |
|---|---|---|
| `fir_cr` | filtre adapté | toute largeur de canal |
| `interp_symbols` | prélèvement des symboles à l'instant exact (sinus cardinal fenêtré, 16 coefficients, 1024 phases) | tout rapport échantillons/symbole (0,16 à 5,12 Msym/s) |
| `dd_track` | suivi de phase décisionnel du 2ᵉ ordre | toute constellation : QPSK aujourd'hui, 8 à 64-QAM (ATDMA) demain |
| `rs_decode`, `rs_encode` | Reed-Solomon GF(256) | T = 0 à 16 (ATDMA), toute longueur |

Les fonctions sont sans état : plusieurs canaux montants pourront être décodés en parallèle. `ctypes` relâche le GIL
pendant chaque appel : décoder une rafale ne retarde plus l'émission descendante. Si aucun compilateur C n'est
disponible, des versions Python (plus lentes) prennent le relais.

Rafale de 1500 octets : **2 à 3 ms au lieu de ~69 ms**, et le GIL n'est plus tenu plus de 1,5 ms (contre 46 ms avant,
plus que la réserve d'émission). La MER mesurée sur les vraies rafales du Sagem gagne ~7 dB (36 dB au lieu de 29) :
l'ancienne méthode prenait l'échantillon le plus proche sur une grille ×8 sans le décalage fractionnaire.
`python3 tests/test_cdsp.py` compare le C aux références Python (600 blocs RS avec 0 à T+2 erreurs, interpolation,
suivi de phase QPSK et 64-QAM) et mesure les vitesses.

## Accélération C de l'émetteur descendant (2026-10-09)

`cmts/dsdsp.c` (compilé en `cmts/_dsdsp.so`, chargé par `cmts/cdsp.py`) :

| Fonction | Rôle | Prévu pour |
|---|---|---|
| `j83a_encode` | codeur J.83A complet : brassage, RS(204,188), entrelaceur I=12, symboles, codage différentiel, QAM | 64 et 256-QAM ; l'état (entrelaceur, rotation) appartient à l'appelant : un codeur par canal |
| `mix_add` | place un canal à son décalage de fréquence et l'ajoute aux autres, phase continue d'un bloc à l'autre | agrégation de plusieurs canaux descendants |

Le codeur C est **identique au bit près** au codeur numpy (gardé en référence : `J83AEncoder.encode_py`, et en
secours sans compilateur), vérifié sur 12 appels enchaînés en 64 et 256-QAM et sur un flux DOCSIS réel
(`tests/test_dsdsp.py`) ; la comparaison avec GNU Radio (`tests/test_phy_vs_grdtv.py`) et les boucles émission →
réception (`tests/test_loopback.py 64|256`) passent toujours.

Chaîne descendante complète (MAC + codage + mise en forme), `ds_tx.py --bench` : **4,5× le temps réel au lieu de 2,5×**
(0,22 cœur par canal au lieu de 0,41). Codage seul : 0,07 cœur au lieu de 0,44 ; mélange d'un canal à 27,8 MS/s :
0,04 cœur au lieu de 0,12. Le poste principal restant est la mise en forme (`fastdsp.c`, déjà en C).

## Débit montant : concaténation et grants en avance (2026-10-09)

**Constat (essai T23, page web derrière le modem) :** le débit montant plafonnait à **18 trames/s** avec
`--tx-frames 128 --tx-queue 6` et à **10 trames/s** avec 256/12, quelle que soit la taille des trames. Chaque trame attendait
son propre aller-retour « demande → MAP » (~55 ms, ou ~85 ms avec les grandes réserves), et les pings faisaient la queue
derrière le trafic TCP. Un vrai CMTS a un aller-retour de 2 à 4 ms ; ici le SDR et l'USB en imposent ~55.

**Correctifs :**
- **Concaténation** acceptée dans la REG-RSP (le Sagem l'annonce) : le modem met plusieurs trames dans une rafale
  (en-tête FC 0xF8 : FC_TYPE 11, FC_PARM 11100 ; une première version utilisait 0xDC à tort et jetait ces rafales, soit 2/3 du trafic montant de l'essai T25). Le CMTS découpe la rafale et traite chaque trame (données, gestion, requête). Le fichier de config
  généré lève la limite par défaut de 1522 octets (TLV 24.14 = 0).
- **Grants en avance** (`--grant-ahead-ms`, 100 par défaut, 0 = désactivé) : après chaque demande d'un SID, le CMTS lui
  accorde la même taille à chaque MAP, sans attendre la demande suivante. Arrêt dès une demande de 0 mini-slot, dès
  qu'un de ces grants revient vide (file du modem vide), ou à la fin de la fenêtre (horloge DOCSIS). Coût : environ un
  aller-retour de grants inutilisés à la fin de chaque salve.
- Plafonds de débit du fichier de config généré au-dessus de la capacité physique : 5 Mbit/s montant (1 avant, qui
  bridait le modem), 50 Mbit/s descendant.
- La ligne d'état affiche `grants N demandés + M en avance (K vides), concat C`.
- Le journal reçoit toutes les trames du pont ; seule la console est limitée à 20 lignes/s.

Limite physique attendue : 1,28 Msym/s QPSK = 2,56 Mbit/s bruts, ~2,2 Mbit/s utiles après FEC, soit ~180 trames de 1500 octets
par seconde (contre 18 trames/s avant).

## Modulations supérieures (nuit du 2026-10-09)

Nouveaux réglages par défaut, validés sur le Sagem 3686 :

| | Avant | Maintenant | Débit brut |
|---|---|---|---|
| Downstream | 64-QAM, gain 49 | **256-QAM, gain 45** | 38 → **51 Mbit/s** (40,8 Mbit/s acheminés sans perte, 45,9 avec la file à 2 ms) |
| Upstream | QPSK, 1,28 Msym/s (1,6 MHz) | **16-QAM, 2,56 Msym/s (3,2 MHz)** | 2,56 → **10,24 Mbit/s** |

Retour aux anciens réglages : `--qam 64 --gain 49 --us-rate 8 --us-mod qpsk`.

**Mesures du modem (page web, 03:03, en 64-QAM gain 49) :** SNR descendant 48,6 dB pour 16,4 dBmV reçus (un peu au-dessus
de la plage −15/+15 dBmV : d'où le gain 45, ~12 dBmV), émission montante 42,8 dBmV.

**16-QAM montante (DOCSIS 1.x TDMA) :** seules les rafales de données (IUC 5/6) passent en 16-QAM ; REQ, IM et SM restent en
QPSK. Le préambule d'une rafale 16-QAM est lui-même en 16-QAM (la longueur de préambule de l'UCD est alors un multiple de
4 bits) : sans la bonne correspondance bits ↔ points, la rafale est introuvable. La correspondance a été retrouvée sur les
rafales du modem par `tools/find_qam16_map.py` (essai de ~10 000 correspondances plausibles, celle qui fait passer le RS) :
étiquette I1 Q1 I0 Q0, I1/Q1 = signe (1 = positif), I0/Q0 = amplitude (1 = point extérieur). Les rotations et symétries
de la constellation donnent des correspondances équivalentes ; l'outil garde celle qui décode sans inversion du spectre.

**Corrigé au passage :**
- la concaténation utilisait l'en-tête FC 0xDC au lieu de 0xF8 : les rafales concaténées étaient jetées (2/3 du trafic
  montant de l'essai fast.com, d'où les pings perdus) ;
- la file descendante : la gestion (RNG-RSP, REG-RSP) passe avant les données (une RNG-RSP était partie 491 ms après la
  rafale, au-delà du T3 de 200 ms) ; les données attendant plus de `--ds-queue-ms` (100) sont jetées ; plusieurs petites
  trames partagent les paquets MPEG ;
- une rafale de données n'est plus plafonnée à 2048 octets (le modem concatène jusqu'à 36 trames, 3030 octets) ;
- le CMTS MIC excluait mal les TLV que le modem ne recopie pas (57, et les TLV SNMP 53 à 55).

`provision.py --snmp-community NAME` ajoute un accès SNMP en lecture (TLV 53), mais le firmware de l'opérateur ne répond pas à SNMP
côté câble.

## Multicanal : agrégation de deux canaux descendants (DOCSIS 3.0, nuit du 2026-10-09)

```bash
python3 sdr_cmts.py --all-in-one --ds-channels 2      # 306 + 314 MHz, gain 48 automatiquement
```

**Mesuré sur le Sagem 3686 :** enregistrement DOCSIS 3.0 avec deux canaux, données réparties sur les deux, **91,8 Mbit/s
descendants acheminés sans perte** (U 0 L 0, file à 9 ms au plus, ping 16/16 pendant la charge), soit près du double d'un
canal 256-QAM. Avec toutes les trames forcées sur le canal 2 (`SDR_CMTS_BOND_CH=2`, diagnostic), le modem répond à 20 pings
sur 20 : il reçoit et resséquence bien le second canal.

**Ce que fait le CMTS :**
- `--docsis30` (implicite avec `--ds-channels 2`) : un **MDD** (MAC Domain Descriptor, type 33, version 4) par seconde sur
  chaque canal : liste des canaux descendants (format repris du MDD du réseau d'origine capturé le 06/10), canal montant, IPv4
  seul, pas de chiffrement précoce, rapport détaillé des profils de réception demandé. Le modem passe alors en mode 3.0 :
  il envoie un **REG-REQ-MP** (type 44) au lieu du REG-REQ ; le CMTS répond par une **REG-RSP-MP** (type 45).
- **RCC** (TLV 49) construite à partir du profil de réception que le modem détaille (CLAB-8M-002 : un module, deux canaux,
  le premier primaire) ; **DSID** (TLV 50) de resséquencement sur les canaux 1 et 2.
- **Émission :** deux canaux mis en forme à 4 échantillons/symbole, décalés de ±4 MHz (`mix_add` en C), additionnés ;
  B210 à 27,808 MS/s centré sur 310 MHz (même horloge maître). Le canal secondaire porte MDD, données et paquets nuls ;
  SYNC, UCD et MAP restent sur le primaire.
- **Données :** après le REG-ACK, chaque trame unicast reçoit un en-tête étendu DS (type 8 : DSID + numéro de séquence) et
  part sur le canal le moins chargé ; le broadcast reste sur le primaire. Ligne d'état : `pont ↑… ↓… (N/M par canal, …)`.
- **REG-ACK « Partial Service » (30)** : le modem n'a pas acquis un canal (il le liste) ; il est compté en ligne, sans
  agrégation s'il ne reste que le primaire. Arrivé 1 fois sur 5 essais : relancer suffit.

**Limites connues :** deux canaux seulement (trois et plus demandent une horloge de 41,7 MHz et de revoir la réception
montante) ; l'agrégation montante n'est pas faite ; le bruit montant mesuré monte de ~10 dB en mode deux canaux (MER des
rafales ~29 dB au lieu de 33, sans gêne pour la 16-QAM), probablement un couplage émission → réception dans le B210 ;
chaque canal est l'image I/Q de l'autre autour du centre d'émission (réjection du B210 ~35–40 dB).

**Piège rencontré :** un générateur de charge qui attend en boucle active, non épinglé, peut tomber sur le CPU 0 (interruptions
USB du B210) et provoquer des pertes « côté USB ». Avec des pauses, plus aucune perte jusqu'à 92 Mbit/s.

## Upstream ATDMA (DOCSIS 2.0) : 64-QAM à 5,12 Msym/s (nuit du 2026-10-09)

```bash
python3 sdr_cmts.py --all-in-one --us-mode atdma --us-mod 64qam --us-rate 32
# configuration maximale testée (2 canaux descendants + ATDMA), débits du cm.cfg relevés :
python3 sdr_cmts.py --all-in-one --ds-channels 2 --us-mode atdma --us-mod 64qam --us-rate 32 \
    --prov-args "--ds-rate 100000000 --us-rate 20000000"
```

| Montant | Débit brut | MER brute / égalisée (Sagem 3686) | Résultat sous charge |
|---|---|---|---|
| TDMA 16-QAM 2,56 Msym/s (défaut) | 10,24 Mbit/s | ~29 / 32 dB | validé (T27) |
| ATDMA 16-QAM 5,12 Msym/s | 20,48 Mbit/s | 25,4 / — dB | en ligne, toutes rafales décodées (T30) |
| ATDMA 64-QAM 2,56 Msym/s | 15,36 Mbit/s | 33,3 / — dB | 12 575/12 579 rafales décodées |
| **ATDMA 64-QAM 5,12 Msym/s** | **30,72 Mbit/s** | 25 / 33–36 dB | **15 670/15 674 décodées, U 0 L 0 (T31)** |

**Ce que fait le CMTS en `--us-mode atdma` :** UCD de type 29 (DOCSIS 2.0, TLV 7 S-CDMA désactivé) ; les données passent
dans les IUC 9 (*advanced short*) et 10 (*advanced long*) avec préambule QPSK de 104 symboles, RS T=6/k=78 et T=8/k=224,
dernier mot de code raccourci. REQ, IM et SM restent en QPSK. Le préambule étant QPSK, la détection ne dépend pas de la
correspondance bits ↔ points des données. **La table 64-QAM supposée (Gray par axe, comme la 16-QAM) est confirmée par le
modem réel** : toutes ses rafales décodent (RS + HCS).

**Égaliseur de réception (`us_phy.equalize`)** : à 5,12 Msym/s la MER brute (~24,5 dB) n'est pas limitée par le bruit
mais par l'interférence entre symboles (filtres du modem et du B210, coax, coupleurs) : un égaliseur linéaire de 11
coefficients, ajusté par moindres carrés sur les premières décisions de chaque rafale, la remonte à 32–36 dB. Les
longues concaténations 64-QAM, qui échouaient en fin de rafale, décodent. Appliqué à toutes les rafales QAM (aussi en
16-QAM TDMA : 29 → 32,5 dB), conservé seulement s'il améliore l'erreur ; ~1 ms par rafale longue.
*Évolution possible : la pré-égalisation DOCSIS 2.0 (coefficients renvoyés au modem dans la RNG-RSP), qui corrigerait
le canal à la source pour tous les modems.*

**Corrigé au passage :**
- **Recherche au début du grant** : à 5,12 Msym/s un mini-slot fait 128 symboles ; l'intervalle de garde entre deux
  rafales (147 échantillons) est plus court qu'un bloc de mesure d'énergie (174) : la queue de la rafale précédente et la
  nouvelle forment une seule grappe, et le préambule était cherché là où commençait la queue (32 rafales perdues en
  3 minutes). Les intervalles unicast cherchent désormais aussi au début du grant.
- **Faux préambules en zone de requêtes** : la fin d'une rafale 64-QAM juste avant les créneaux REQ donnait une
  corrélation 0,35–0,48 (vraies rafales : 0,96 et plus), comptée en « rafale REQ non décodée » (~3/s). Ignorée sous 0,6.
- **Blocages TX périodiques avec `--pcap`** : toutes les ~31 s, 50 à 190 ms de downstream perdus (U/L) sous charge. Le
  pcap grossit de ~4 Mo/s à 30 Mbit/s ; le noyau en réécrit ~120 Mo d'un coup toutes les 30 s (`vm.dirty_expire_centisecs`)
  et les `write()` faits depuis le thread d'encodage descendant bloquaient derrière. `cmts/pcap.py` écrit désormais depuis
  son propre thread (file en mémoire, `fdatasync` chaque seconde) : 0 blocage avec un pcap de 960 Mo.
- Les fenêtres « nopre » (énergie sans préambule) ne sont plus sauvées quand l'énergie est hors du grant (rafale voisine,
  grant en avance inutilisé) ; les rafales KO gardent la taille de leur grant (`grant_syms`) pour l'analyse hors ligne.

**Mesurer sans se tromper :** une charge UDP envoyée *au modem* (10.10.0.10, port fermé) lui fait renvoyer un ICMP
« port unreachable » par datagramme ; au-delà de ~1000/s sa limite ICMP globale (noyau Linux) mange ses réponses ping
(jusqu'à 25 % de pertes, RTT ~230 ms). Ce n'est pas le CMTS : la même charge envoyée à l'eRouter (10.10.0.11, qui ne
répond pas) laisse le ping à 0 % de perte et 100 ms, même à 80 Mbit/s agrégés. Utile en revanche pour charger le montant
(~600–1300 petites trames/s).

**Débits du cm.cfg :** `provision.py` génère par défaut 50 Mbit/s descendant / 5 Mbit/s montant. Le montant est limité
**par le modem lui-même** : sans `--prov-args "--us-rate …"`, un test d'envoi plafonne à 5 Mbit/s quel que soit le mode.
Le descendant n'est pas limité par ce CMTS.

**Limites connues :** en mode deux canaux descendants, le bruit montant monte de −64 à −48,5 dBFS (MER brute 23,8 dB,
l'égaliseur compense) ; le débit montant réel n'a pas été mesuré faute de source de trafic montant sur le banc (à faire
avec un test d'envoi depuis le PC derrière la box). Diagnostic CPU : `SDR_CMTS_PROFILE=fichier` profile le thread de
réception montante (pstats réécrit toutes les 20 s).

## Débit maximal : 93 Mbit/s descendant, 22 Mbit/s montant (nuit du 9 au 10/10/2026)

```bash
python3 sdr_cmts.py --all-in-one --us-process --grant-ahead-hold --grant-ahead-every 3 --grant-ahead-scale 4 \
    --ds-channels 2 --gain 50 --us-mode atdma --us-mod 64qam --us-rate 32 --us-target -14 \
    --prov-args "--ds-rate 200000000 --us-rate 200000000 --us-burst 64000"
```

Mesuré avec un serveur speedtest sur le PC du CMTS (sans le wifi du trajet) : **93 Mbit/s / 22 Mbit/s**, soit les
plafonds physiques (2 canaux 256-QAM ; 1 canal ATDMA 64-QAM 5,12 Msym/s ≈ 25 Mbit/s utiles). Envoi parti de 1,1 Mbit/s.

| Cause | Correction | Option / fichier |
|---|---|---|
| Max Traffic Burst du cm.cfg à 3044 o : le modem ne demande jamais plus (~33 mini-slots par demande) | rafale montante configurable | `provision.py --us-burst` |
| Grants en avance coupés par les piggyback de 0 (le Sagem en met ~100/s) | maintenus 100 ms après la dernière activité, un MAP sur N, N fois plus gros | `--grant-ahead-hold/-every/-scale` |
| Traitement montant saturé (retard jusqu'à 1 s) | étape symboles → octets et RS en C, égaliseur mémorisé, fenêtres vides sans recherche ; processus séparé, fenêtres par anneau en mémoire partagée | `cmts/usdsp.c`, `--us-process`, `cmts/usproc.py` |
| Horloge symbole du Sagem à −4,3 ppm : longues rafales illisibles en fin | écart mesuré sur la première longue rafale ratée, mémorisé et compensé par modem | `us_phy.estimate_drift` |
| Interruptions du pavé tactile sur nos cœurs (pertes TX quand le PC est utilisé) | toutes les interruptions hors USB déplacées sur le CPU 4 | `--irq-herd` (défaut) |
| MER brute 21 dB avec un bruit montant à −49 dBFS | cible de puissance relevée | `--us-target -14` |
| Diagnostic « énergie brute » : FFT de 32 768 points par rafale | calculé seulement pour les lignes journalisées | `upstream._raw_event` |

**Écartés :** raccourcir la chaîne d'émission (`--tx-queue 4 --tx-frames 64`, `--block 32`) : pertes TX et modem perdu
sous charge. Le cycle demande → grant (~60 ms, contre 5-8 ms sur le réseau d'origine d'après les captures) est la limite structurelle
d'un SDR qui prépare le signal 36 ms à l'avance.

**Diagnostics ajoutés :** ligne d'état `retard max` (traitement montant), `RX écart max`, `SDR_CMTS_TIMING=1` (temps
par type de fenêtre), `kill -USR1` sur le processus montant (piles dans `/tmp/usproc_<pid>.stack`).

## Agrégation montante DOCSIS 3.0 : 2 canaux montants (nuit du 9 au 10/10/2026)

```bash
python3 sdr_cmts.py --all-in-one --us-channels 2          # + --ds-channels 3 possible
```

**Résultat :** le Sagem F@st 3686 passe en mode multi-canal montant (MTC). Il range sur le second canal, répond REG-ACK
ok et reste en ligne avec 2 canaux ATDMA 64-QAM 5,12 Msym/s (60 et 53 MHz), en plus de 2 ou 3 canaux descendants. Ses
données arrivent en segments sur les deux canaux et sont réassemblées sans perte (ping 20/20 à travers ce chemin). Le
débit montant agrégé n'a pas pu être mesuré : aucun client derrière le modem cette nuit, et SNMP/HTTP sont fermés côté
câble.

**Réception :** un seul flux RX du B210 à 27,808 MS/s, centré entre les canaux (LO à 56,5 MHz, dans l'écart de 0,6 MHz
entre les deux canaux de 6,4 MHz) :
- un anneau partagé (`cmts/usproc.py`, `SampleRing`) ;
- un processus par canal : DDC en C (`usdsp.c` `ddc_decim`, `cdsp.Ddc` : décalage, FIR 63 coefficients, décimation par
  2), puis le récepteur habituel ;
- le retard du FIR (31 échantillons) est retranché de l'origine des temps : même instant d'arrivée qu'en direct
  (+0,12 comptes contre +0,13 dans `tests/test_usproc.py`) ;
- coût : ~0,2 cœur de DDC par canal, ~40 % d'un cœur par processus au repos.

**Enregistrement (REG-RSP-MP) :**
- capacité 5.24 renvoyée (le MTC n'était jusqu'ici jamais activé : 5.24 = 0) ; 5.37 = 0 (MAP et UCD sur le primaire) ;
- TCC (TLV 46) :
  - « no action » sur le canal 1 ;
  - « add » du canal 2 : SID de ranging, technique 2 (ranging unicast), paramètres de ranging relatifs au canal 1 ;
  - l'UCD du canal 2 (306 octets) découpé en fragments 46.5 sur plusieurs TLV 46, avec la référence TCC en tête de
    chaque fragment ;
- cluster de SID (TLV 47) du flux montant, à la place du SID 24.3 ;
- MDD : liste d'ambiguïté (TLV 8 = canal 1) et rapport de puissance (TLV 12) ; les RNG-RSP portent la fenêtre de
  dynamique (TLV 14).

**Données (MTC) :**
- chaque grant de données d'un flux MTC est décodé en entier comme un segment (en-tête de 8 octets avec HCS, `IUC_SEG`
  sur l'IUC transmis au récepteur) ;
- les segments sont remis dans l'ordre par numéro de séquence, quel que soit le canal (`docsis_mac.Reassembler`) ;
- la fin de segment est du bourrage 0xFF ; un trou est abandonné dès que chaque canal l'a dépassé ;
- les requêtes sont en octets (FC 0xC8, ×4) ou dans l'en-tête de segment, et accordées sur chaque canal rangé.

| Problème | Cause / correction |
|---|---|
| Processus montants à 100 % de CPU | au démarrage, chaque processus saute le retard accumulé : fenêtres lues dans des zéros, bruit mesuré à 0, recherche de préambule partout → plancher de bruit jamais pris sur des zéros |
| REG-ACK 209 (reject-bad-tcc) avec le canal 2 à 67 MHz | au-delà de 65 MHz, haut de la bande montante EuroDOCSIS → `--us-spacing -7e6` (canal 2 à 53 MHz) |
| REG-ACK 209 toujours | le TCC de fenêtre de dynamique (46.9, canal 0), en « no action » comme après le TLV 14 des RNG-RSP. Trouvé en faisant varier le TCC à chaque tentative du modem (`SDR_CMTS_TCC_VARIANTS`) : sans lui, en ligne du premier coup |
| Grants en avance sans fin | le modem remplit chaque grant d'un segment de bourrage (PFI 0, 0xFF) ; ces segments ne prolongent plus les grants |

**Observations :**
- le modem déclare 52,5 dBmV (Phi = 54 dBmV à 2 canaux). `--us-gain 30` le fait descendre à 42,75 dBmV mais coûte 2,5 dB
  de MER ;
- diaphonie de ~−27 dB entre les deux canaux (image IQ autour du LO) ;
- MER des RNG-REQ : 22,4 dB sur le canal 1 contre 29 dB sur le canal 2.

**3 canaux descendants + 2 montants :** en ligne, mais le modem laisse souvent le canal descendant 2 (le central),
parfois le 3 ; 1 essai sur 4 avec les trois.
- Le canal central est posé sur l'oscillateur local TX : fuite mesurée au HackRF à ~−31 dBc (48 dB au-dessus de la DSP
  locale).
- La calibration ajoutée (`--tx-dc-cal`, le RX du B210 accordé un instant sur le TX, constante complexe compensatrice)
  baisse cette fuite de 2 à 24 dB, sans effet sur l'acquisition du canal 2 : désactivée par défaut.

**4 canaux descendants et plus :** toujours bloqué. Le modem ne se cale qu'avec une horloge maître de 27,808 MHz, qui ne
contient que 3 canaux de 8 MHz. Voie possible : un second B210 sur la même référence 10 MHz / PPS.

**Suite de la nuit (03:00-03:35) :**
- **Gain TX et 3 canaux descendants.**
  - 1re série : 1 sur 4 à `--gain 52` (le gain automatique), 2 sur 4 à 47, 3 sur 4 à 44 ; l'intermodulation semblait
    en cause (le battement 306 + 322 − 314 tombe sur le canal 2).
  - Contre-épreuve à 44 : 0 sur 4. Au total, 6 lancements sur 19 avec les 3 canaux, sans lien net avec le gain.
  - Cause toujours inconnue ; le HackRF, trop peu dynamique ici (canaux à ~10 dB de son plancher), ne tranche pas.
  - La règle de gain automatique n'est pas changée.
- **REG-ACK perdu.** Il était coupé entre un segment du canal 1 et un segment du canal 2 livré plus de 100 ms plus tard
  par son processus. Le délai d'abandon d'un trou passe de 0,1 à 1 s.
- **4 canaux montants** (`--us-channels 4 --us-rate 16 --us-spacing -3.6e6 --us-target -20`, 2,56 Msym/s, 60 / 56,4 /
  52,8 / 49,2 MHz, LO à 54,6 MHz) :
  - le REG-RSP-MP fait 1 412 octets (3 UCD dans les TCC) ; la fragmentation du REG-RSP-MP est ajoutée pour les cas plus
    longs ;
  - 1er essai : REG-ACK avec l'erreur TCC 55 (T4 timeout) sur les canaux 2 à 4, parce que le CMTS arrêtait les
    invitations au ranging après 16 essais (0,5 s) ; elles durent maintenant ~20 s ;
  - ensuite : en ligne, les 4 canaux rangés, ping 30/30 (91 ms), 2 640 segments sans perte ;
  - `--us-target -20` fait passer le modem de 52,5 à 46,5 dBmV : sous la Phi de 51 dBmV à 3-4 canaux, et de la marge
    pour l'ADC quand les 4 rafales se superposent ; MER 27,9 dB.
- **3 DS + 4 US.** Avec 2 cœurs pour le montant, l'émission n'a plus qu'un cœur : 3 millions de paquets TX en retard.
  Avec `SDR_CMTS_US_CORES=1` (les 4 processus montants sur un cœur) : en ligne avec les 3 DS et les 4 US une fois ;
  montant à ~150 ms de retard, ping 40/40 à 258 ms. C'est la limite de ce portable.

## Écoute d'un vrai CMTS, puis agrégation montante utile (12/10/2026)

**Pourquoi.** L'agrégation montante marchait (modem en ligne, segments réassemblés) mais n'apportait aucun débit :
22-24 Mbit/s avec 1 ou 2 canaux. Pour savoir ce que fait un CMTS du commerce, le Sagem a été branché sur une prise
d'opérateur (ligne décommissionnée), et son enregistrement écouté en réception seule. Le CMTS du labo était arrêté et
le port TX/RX du B210 débranché ; le B210 écoutait sur RX2, sur la 2e sortie d'un coupleur.

**Capture.**
- Le HackRF plafonnait à ~25 dB de MER sur le 256-QAM : le RS ne passait presque jamais. Le B210 atteint 36 dB
  (282 MHz, 16 Méch/s, gain 40, sans atténuateur ; les rafales du modem arrivent à ~−21 dBm, loin de sa limite).
- `origin_listen.py` décode 182 s de capture en 11 min, découpées en segments de ~10 s sur les 6 cœurs du Proxmox.
- Le décodage a rendu le DHCP, le fichier de configuration TFTP (complet, CM MIC correct) et le REG-RSP-MP.
- Le CMTS est un ARRIS (OUI 00:01:5c), réglé aux valeurs d'usine du guide E6000 : MAP de 3,2 ms, backoff 2-7/2-8,
  maintenance toutes les 24 s, préambules de 640 et 104 bits ; pré-égalisation activée.

**Ce que fait ce CMTS (et pas le nôtre).**
- La TCC porte la fenêtre de dynamique : action « change », UCID 0, valeur 6 (¼ dB). Elle n'est jamais envoyée dans
  les RNG-RSP. La norme rend cette TCC obligatoire en mode multi-canal, alors que nous l'avions retirée à cause du 209.
- Le TLV 47 est donné pour chaque flux montant, avec le même SID sur les 5 canaux et les critères 47.3 envoyés à 0.
- Le TLV 52 vaut 60.
- Le MAP part ~2,5 ms avant ses allocations, avec un ack time d'environ maintenant − 2,3 ms : la boucle
  requête → grant dure 5-8 ms, contre ~45-55 ms chez nous.
- Les modems agrégés voisins reçoivent des grants de 139 mini-slots au plus, deux par canal et par MAP, sur tous
  leurs canaux à la fois.

**Changements et mesures** (6 DS + 2 US, iperf3) :
- `--mtc-std` (enregistrement de ce CMTS) : **le Sagem accepte la TCC de fenêtre de dynamique**. Débit inchangé.
- `--mtc-owed` :
  - en mode multi-canal, une requête ne porte que les octets nouveaux (MULPI, annexe III), alors que notre CMTS
    remplaçait la requête précédente ;
  - désormais les requêtes se cumulent, sont accordées sur chaque canal à chaque MAP, avec un grant pending tant
    qu'il reste dû ;
  - montant 22,6 → 27,7 Mbit/s (4 flux).
- **Le « recul » du descendant venait de la mesure.** Avec 4 flux TCP et ~75 ms de latence, les canaux ne sont
  remplis qu'à 70-80 % ; avec 8-16 flux, on retrouve 266-284 Mbit/s. On mesure désormais avec 4, 8 et 16 flux.
- `--ds-aqm 30` (CoDel) : un effondrement à 165 Mbit/s avec 16 flux avait été vu une fois, quand la limite de
  100 ms a jeté des centaines de trames d'un coup. Avec CoDel, le débit est inchangé et le ping pendant un
  téléchargement passe de 88 à 55 ms.
- **Récepteur montant.**
  - Le profil montrait les processus montants à 64 % en C ; la colle Python faisait ~36 %, et le CPU total était
    à 94 %.
  - `usdsp.c seg_fast` décode une rafale de segment en un appel : filtre, préambule, symboles, égaliseur (recalculé
    en C si besoin), débrouillage, RS.
  - Il donne le même résultat que le Python (`tests/test_seg_fast.py`) et traite 70-78 % des rafales.
  - Montant : **44-47 Mbit/s avec 8 flux**.

**Défauts** depuis : `--mtc-std`, `--mtc-owed`, `--ds-aqm 30`.

**Reste.**
- Le CPU est encore à ~87 % en envoi.
- Le suivi de phase de l'égaliseur prend 37 ns par symbole ; un suivi par blocs le réduirait.
- Le RS pourrait passer en SIMD.
- Il manque un essai long de stabilité.

## Deux B210 sans horloge commune (nuit du 14 au 15/10/2026)

**Pourquoi.** Un B210 porte au plus 6 canaux descendants. Pour en avoir plus, chaque radio émet un bloc de canaux
adjacents (branche `multi-b210`, `--ds-radios 2`). Il faut deux contrôleurs USB : le Proxmox n'en a qu'un, d'où le
Threadripper 2950X (10.5.1.3). Il n'y a pas encore de 10 MHz commun entre les deux B210.

**Le 2950X.**
- Debian 12 / PVE 8, Python 3.11 et UHD 4.3 : deux constructions réservées à Python 3.12+ corrigées (f-strings
  imbriquées, `SharedMemory(track=False)` → `usproc.attach_shm`).
- Mémoire sur un seul canal (2 × 8 Go en 2133 sur `P0 CHANNEL A`), nœud NUMA 1 sans mémoire, hyperthreads −25 % sur la
  synthèse AVX2 : 6 DS par radio ne suivent pas, 3 oui. L'overclock du CPU a planté sous AVX : retiré.

**Câblage.** Les TX/RX des deux B210 sur un coupleur 2→1, les RX2 sur un autre précédé du −8 dB, les deux sur les
sorties d'un 1→3 dont l'**entrée** va au modem. Tout sur les sorties, le signal ne passait que par l'isolation entre
sorties : canaux faibles qui décrochaient.

**Un démarrage sur deux sans modem.** Le modem accrochait le primaire mais ses RNG-REQ restaient sans réponse : un
canal montant ne décodait plus rien. Son seuil de bruit avait été pris sur les zéros que le DDC laisse quand le
processus montant démarre en retard et saute le début du flux (−270 dBFS) ; avec un tel seuil tous les blocs
paraissent occupés, et le seuil, mis à jour seulement sur les fenêtres calmes, ne remontait jamais.
Correction (`cmts/upstream.py`, `cmts/usproc.py`) : aucune fenêtre lue dans la zone sautée (`valid_from`), pas de
seuil sous −130 dBFS, et un seuil repris s'il reste 30 dB sous 20 fenêtres de contention d'affilée.
Résultat : 5 démarrages sur 5 en ligne en ~70 s.

**La dérive des horloges** (`tools/clock_drift.py`).
- Ekard −6,97 ppm, JN76WAJ −4,49 ppm contre l'horloge de l'hôte ; **+2,5 ppm l'un contre l'autre, 8,9 ms par
  heure**. Le modem remet les paquets agrégés dans l'ordre dans une fenêtre de 10 ms : sans correction, l'agrégation
  casserait au bout d'environ une heure.
- Juste après `set_time_now`, un B210 a encore rendu une fois son ancienne heure (0,72 s au lieu de 0,20) : une
  lecture aberrante qui faussait toute la droite.

**Le recalage de la suiveuse** (`cmts/radio.py`).
- Chaque radio ajuste une droite de l'heure de son appareil contre `time.perf_counter()`, la même horloge pour tous
  les processus (`ClockFit`, lectures aberrantes écartées). La principale publie la sienne en mémoire partagée.
- Pour chaque bloc, la suiveuse calcule l'heure de sa propre horloge à laquelle la principale émet le même bloc. Si
  son horaire s'en écarte de plus de ¾ de groupe, elle insère 8 paquets MPEG nuls dans le bloc, ou retire le groupe
  de 8 qui en contient le plus.
- 8 paquets = un cycle d'embrouillage J.83-A, et 8 × 204 octets tombent juste sur l'entrelaceur : le flux reste
  un flux J.83-A valide, sans saut de phase ni de rythme symbole. Seul son contenu se déplace de ~235 µs.
- Essai de 86 min (2 + 2 DS, émission horodatée) : **186-189 Mbit/s en descendant de bout en bout**, montant 46-50,
  ping 68-73 ms, aucun oubli. La suiveuse a mesuré elle-même +2,35-2,50 ppm et inséré 53 groupes, **12,44 ms**
  cumulés : au-delà de la fenêtre du modem.
- Fausse piste en cours de nuit : « l'émission horodatée éteint la suiveuse ». L'essai qui l'avait fait croire
  tournait sans suiveuse : le B210 était encore occupé par un script de test.

**Décrochages au début d'un téléchargement.**
- Reproduits à coup sûr : 4 min de calme, puis iperf3 en descendant (`tools/burst_test.sh`) → les deux radios
  bloquées 40-100 ms ensemble, underflow, le modem perd un canal de la suiveuse ~10 s.
- Réfuté par la mesure, une piste après l'autre : priorité des fils libusb, équilibrage NUMA du noyau, ramasse-miettes
  de la MAC, iperf3 sur le jumeau du CPU des interruptions USB, lecture de l'heure de l'appareil.
- Instrumentation de chaque étape du chemin d'émission (lignes `!! encodeur`, `!! envoi`, `[MAC] !!`) et du temps
  d'attente de CPU par fil (`schedstat`) : les deux encodeurs attendaient **le même bloc** 18-25 ms de la MAC ; son
  fil `tap` tournait 37 ms d'affilée, sans attendre de CPU.
- **Cause** : au démarrage d'un téléchargement, toute la fenêtre TCP de l'émetteur arrive d'un coup dans le TAP ;
  chaque lecture revient aussitôt et le fil `tap` traite des centaines de trames en Python sans jamais dormir. Le fil
  qui construit les blocs TS, qui relâche le GIL à chaque appel C et à chaque sémaphore, ne le récupère qu'aux
  bascules forcées. En régime établi, les trames arrivent cadencées par les ACK et les lectures attendent : rien.
- **Correction** : trois mesures contre cette même cause, aucune ne suffisant seule (1-2 blocages par rafale à chaque
  essai d'une seule) : bascule du GIL toutes les 0,5 ms dans la MAC, pause du fil `tap` toutes les 32 trames lues sans
  attente, et pause du fil `tap` tant que l'encodeur n'a pas fini de bloc depuis deux durées de bloc. Ensemble :
  **7 rafales sur 8 sans blocage**, contre 2 blocages à chaque rafale avant.

**Reste.**
- La correction de fond : sortir le pont TAP du processus MAC, ou construire les blocs TS sans le GIL.
- De rares retards USB de 14-20 ms sur JN76WAJ (contrôleur du chipset X399), un underflow et une perte de verrou
  isolés : à essayer sur le contrôleur 43:00.3.
- 3 + 3 DS, puis 12 DS avec plus de mémoire ; le 10 MHz commun (`--clock-source external`), avec lequel le recalage
  n'aura plus rien à corriger.

## Un bladeRF 2.0 micro à la place d'un B210 (15/10/2026)

**Pourquoi.** Que d'autres que les possesseurs d'un B210 puissent essayer le CMTS. Le bladeRF 2.0 micro a la même puce
RF (AD9361). Pilote écrit sans carte dans la nuit (`cmts/sdrdev.py`, libbladeRF appelée directement, sans SoapySDR),
puis essayé sur la carte.

**Résultat.** 3 DS + 1 US à 61,8 MHz : modem en ligne, 138 Mbit/s en descendant (les 3 canaux pleins), 24,5 en
montant, ping ~144 ms, MER montant 22 dB.

**Ce qu'il a fallu comprendre.**
- Le bladeRF ne reçoit qu'à partir de 70 MHz : l'oscillateur de réception y est placé et le DDC ramène le canal
  montant (61,8 MHz, sous la limite EuroDOCSIS de 65 MHz).
- Émission et réception ont toujours le même débit sur cette carte : un tick par échantillon, pas de décimation par
  le FPGA. En 16 bits, l'USB tient 27,8 MS/s dans les deux sens (3 DS), pas 34,8 ni au-delà.
- Le FPGA 0.16 de la carte est trop récent pour la libbladeRF 2.4.1 de Debian 12 : métadonnées mal lues, réception
  fausse. Avec le FPGA 0.14 de la même version, tout marche ; le pilote refuse maintenant le mélange.
- libbladeRF 2.4.1 ignore un gain réglé avant l'activation du module ; la réception doit lire des tampons contigus
  en demandant l'horodatage suivant ; les compteurs TX et RX sont la même horloge.
- Le gain de réception à 20 dB faisait arriver le modem trop fort même à sa puissance minimale : ranging jamais
  terminé. À 14 dB, il converge.

**Fausse piste.** Un B210 témoin, qui comparait chaque canal à la médiane de la bande, ne pouvait pas voir un signal
large bande : il a fait croire que le bladeRF n'émettait rien et que son gain n'agissait pas. Une porteuse émise par
`bladeRF-cli`, puis une mesure de puissance absolue, ont montré que tout fonctionnait.

**Suite.** Échantillons 8 bits (libbladeRF ≥ 2.5) pour 55,6 MS/s dans les deux sens, soit 2 US et 4 à 6 DS ;
tampon d'émission plus court ; un pilote par radio pour mélanger B210 et bladeRF.

## Prêt pour GitHub : pont hors du chemin critique, paquet Debian, service, page d'état (15/10/2026 soir)

**Pont TAP.** La cause des blocages au début d'un téléchargement (T69) était le fil `tap` de la MAC, qui
traitait en Python des centaines de trames d'affilée et privait du GIL le fil qui construit les blocs TS. Les
trois rustines de la nuit (bascule du GIL à 0,5 ms, pauses du fil `tap`) sont retirées. Le pont lit maintenant
les trames par lots en C (`tap_read_batch` : `poll` puis lectures non bloquantes, toutes les trames en attente
en un appel), les range telles quelles (`bridge.TapFeed`), et c'est le fil des blocs TS qui en fait des PDU,
un budget d'octets avant chaque bloc. L'heure d'arrivée de chaque trame est gardée pour CoDel et la limite de
100 ms de la file.

**Ramasse-miettes.** La série de rafales qui a suivi a encore montré un blocage : une collecte complète du
ramasse-miettes dans la MAC, 22 ms à parcourir 45 554 objets sans en libérer un seul. Ces objets vivent jusqu'à
la fin (tables, canaux, modems). Ils sont maintenant figés au démarrage (`gc.freeze()`), puis de nouveau après
toute collecte complète lente. Série suivante : 4 rafales, aucun blocage, aucune pause.

**Exploitation.**
- Fichiers de banc en TOML (`--config`) : les clés sont les options, `[provisioning]` porte celles de
  `provision.py`, la ligne de commande l'emporte, une clé mal écrite est refusée.
- Page d'état (`--status-http`, `cmts/webstatus.py`) : un instantané publié par la boucle d'état toutes les
  5 s, servi par un fil HTTP qui ne touche jamais au CMTS.
- Paquet Debian (`packaging/build-deb.sh`) : noyaux C compilés à l'installation pour le CPU, service systemd
  livré ni activé ni démarré (on vérifie le câblage d'abord).
- `tests/run.py` et GitHub Actions ; guide `docs/INSTALL.md`.

**Ce que le service a appris.** UHD refuse de démarrer sans `$HOME`. Et `systemctl stop` envoyait SIGINT à
tous les processus : la radio s'interrompait dans UHD et la MAC l'attendait jusqu'au SIGKILL. Les processus
radio et montants ignorent maintenant SIGINT : la MAC les arrête dans l'ordre, ce qui corrige aussi Ctrl+C dans
un terminal (qui signale tout le groupe de processus). L'unité passe en `KillMode=mixed`.

**Fausse alerte au démarrage à deux B210.** À chaque démarrage, la MAC remplissait l'anneau de la suiveuse
pendant que celle-ci ouvrait son B210 (~0,8 s), d'où « !! 435 blocs jetés ». La suiveuse jetait ces blocs de
toute façon. Elle n'en reçoit plus avant d'être à l'antenne.

## Speedtest par Internet : les interruptions réseau sur un cœur du CMTS (16/10/2026)

Les iperf contre 10.10.0.1 ne passent pas par la carte réseau de l'hôte. Un speedtest par Internet, si : NAT,
interruptions de la carte, traitement de réception du noyau (softirq NET_RX), qui passe avant tout fil temps réel.
Sur le 9500, tout ce travail tombait sur un cœur du CMTS : blocage d'émission de 72 ms et 3 canaux perdus.
`--irq-herd` envoyait les interruptions vers le jumeau hyperthread du cœur USB, et l'i5-9500 n'en a pas : rien
n'était déplacé, avec un message trompeur. Sans hyperthreading, elles vont maintenant sur le cœur USB lui-même,
que `--cpus auto` laisse déjà libre : plus aucun incident pendant les speedtests.

## SDR débranché et réglages de l'hôte (16/10/2026 soir)

**Ce qui s'est passé.** Le B210 du 9500 débranché sous le service : UHD avorte dans le processus radio, la MAC le
voit, entre dans sa séquence d'arrêt… et n'en sort plus. Le `systemctl stop` suivant est ignoré (SIGINT n'est pris
qu'une fois, l'arrêt était déjà en cours), systemd tue tout au bout de 30 s, et rien n'est rétabli sur l'hôte.

**La cause**, trouvée sans matériel avec une radio simulée (`SDR_CMTS_SDR_SIM`, débranchement simulé par
`SDR_CMTS_SIM_UNPLUG_S`) et `kill -USR1` sur la MAC : le signal d'arrêt de la radio était un
`multiprocessing.Event`. Son `set()` attend que chaque processus en attente accuse son réveil ; la radio, morte en
attente, ne l'accuse jamais. C'est maintenant un octet en mémoire partagée, lu toutes les 100 ms par la radio.

**Ensuite.** Une radio perdue arrête le CMTS avec le code 3, et le service le relance toutes les 15 s jusqu'au
retour du SDR. Ce que le CMTS change sur l'hôte (gouverneur, préférence d'énergie, affinité des interruptions) est
noté dans /run avant tout changement et remis aux valeurs par défaut du noyau à l'arrêt, par
`ExecStopPost=sdr-cmts --restore-host` après tout arrêt (même tué), et au lancement suivant. Avant, une exécution
tuée laissait `performance`, que la suivante prenait pour l'original.

**Le 9500 en `performance`** : ce n'est pas le CMTS, c'est le noyau Proxmox (`CONFIG_CPU_FREQ_DEFAULT_GOV_PERFORMANCE`).
Au repos il consomme ~10 W et ses cœurs dorment ~95 % du temps (C6-C10) : `performance` ne fixe que la fréquence
pendant le travail, il n'empêche pas la veille.

## Le projet s'appelle sdr-cmts (16/10/2026)

Nom retenu pour la publication : **sdr-cmts** (paquet, commande, service, `/etc/sdr-cmts`, page `man`, variables
`SDR_CMTS_*` ; le programme est `sdr_cmts.py`). Pas de « DOCSIS » dans le nom : c'est une marque de CableLabs, citée
dans les README avec la mention d'usage. Le projet est **EuroDOCSIS uniquement** (J.83 annexe A, canaux de 8 MHz) :
l'annexe B du DOCSIS nord-américain n'a jamais été écrite. Les deux PVE sont passés de `mini-cmts` à `sdr-cmts`
(banc et journaux du service repris). Évolutions souhaitées notées dans la feuille de route des README : SDR CM,
ZeroMQ entre le CMTS et le SDR CM, CMTS réparti sur plusieurs PC.

## Publication et première CI (16/10/2026)

Le projet est sur https://github.com/TrusterBSW/SDR-CMTS (historique complet). La première CI a échoué sans qu'on
puisse lire ses journaux (droits d'administrateur requis). Rejouée dans un conteneur Ubuntu 24.04, elle a montré un
vrai défaut : la radio mourait d'un SIGBUS en écrivant l'anneau montant, plus grand que le `/dev/shm` de 64 Mo de
Docker. Un tmpfs n'échoue pas à la création d'un segment trop grand, seulement à la première écriture au-delà de la
place. Les mémoires partagées sont maintenant réservées dès leur création : le manque de place est dit au démarrage.
Les tests en échec sur GitHub laissent la fin de leur sortie en annotation, lisible par tous.
Les annotations ont ensuite montré la vraie cause sur GitHub : `test_tapfeed.py` bloqué, parce que ses 300 trames
attendaient dans une paire de sockets `SOCK_DGRAM`, que le noyau limite à `net.unix.max_dgram_qlen` datagrammes en
attente (512 chez nous, moins chez GitHub), et toute socket à la taille de ses tampons, plafonnée par `net.core.wmem_max` (208 Ko par défaut). Le test met maintenant en attente ce que le noyau accepte, sans bloquer, et vérifie la limite de lot avec un tableau plus petit.

## GPU intégré et FPGA du B210 : ce qu'on gagnerait (01/11/2026)

**Mesure** (`tools/gpu_bench.py`, i5-9500, UHD Graphics 630, OpenCL par `ctypes`, blocs de 64 paquets TS × 6 canaux
256-QAM à 8 échantillons par symbole) : en AVX2, un bloc de 1,88 ms coûte 0,49 cœur d'encodage J.83, 0,74 de synthèse,
0,06 de mise à l'échelle (la synthèse vaut 0,12 cœur par canal, pas 0,06 comme le disait un commentaire du 10/10).
Le même calcul sur le GPU, exact à 143 dB près : un premier noyau naïf était plus lent que le temps réel ; un fil par
symbole qui calcule ses 8 échantillons (les symboles lus une fois) donne 0,62 ms de calcul par bloc (33 % du temps
d'antenne, pointe 1,03 ms), et il reste 0,32 cœur sur le processeur pour préparer et copier les données. Gain ~0,5
cœur, ~0,7 avec des tampons sans copie : 10 à 15 % d'un 6 + 2, car la MAC et la démodulation montante restent.

**FPGA du B210 (estimation)** : le format USB 12 bits réduit le trafic d'un quart ; les DDC du FPGA sur deux voies RX
plafonnent l'horloge maître à 30,72 MHz ; une image « edge QAM » (J.83 et synthèse dans le FPGA) serait le vrai saut
(−1,3 cœur, USB d'émission ÷ 10), mais un projet à part entière.

**La MAC en Python (même jour, `tools/mac_load.sh`)** : radio simulée en 6 DS + 2 US, flux UDP réel dans `cmts0` vers un
faux équipement. La MAC coûte 0,15 cœur au repos, 0,33 à 48 Mbit/s (4 300 trames/s), 0,42 à 150 Mbit/s (13 400 trames/s) :
~20 µs par trame descendante. Le profil py-spy montre que le lourd est déjà en C (`tap_read_batch`, `ts_pack`) ; il reste en
Python l'aiguillage et la mise en file de chaque trame. Sans modem, tout part sur le canal principal et le chemin montant
n'est pas exercé. Piste retenue : le chemin des données en C (pas toute la MAC), ~0,4 à 0,6 cœur et plus de GIL tenu par
trame ; à mesurer d'abord avec le modem.

## Version 0.1.0 : un paquet pour Debian 12, 13 et Ubuntu 24.04 (10/11/2026)

Un utilisateur a construit le paquet sur une machine sans NumPy : `gen_man.py` chargeait le programme pour lire ses
options, et `build-deb.sh`, qui passait par un tube, a quand même livré un `.deb` à la page `man` vide. La page est
maintenant gardée dans le dépôt (`man/sdr-cmts.1`, un test vérifie qu'elle suit les options) : la construction ne
demande plus que `dpkg-deb`. Sur le modèle du projet DVB-Tx : le paquet est construit dans un Debian 12 nu, installé et
lancé (radio simulée) dans un conteneur neuf de Debian 12, Debian 13 et Ubuntu 24.04, vérifié par `lintian`, puis
publié dans `releases/` (avec `LATEST` et `SHA256SUMS`, que lit `install.sh`) et sur la page Releases de GitHub à
chaque étiquette. Le README a pris la forme de celui de DVB-Tx ; le tableau des options est passé dans `docs/OPTIONS.md`.

## Le Xeon E5 et le 6 DS : un fil de synthèse par canal (10/11/2026)

Sur la machine « CMTS » de l'utilisateur (Xeon E5-2630 v4, 10 cœurs / 20 fils, 2,4 GHz tous cœurs chargés), 4 DS
tournaient mais 6 DS ne suivaient pas. Mesure d'un bloc de 6 canaux : 3,53 cœurs (codage J.83 1,28, synthèse 2,08,
mise à l'échelle 0,17) contre 1,29 sur l'i5-9500 : Broadwell ralentit sous AVX2 et tourne bien moins vite. Avec la
règle d'alors (un fil pour 2 canaux à partir de 4 canaux, soit 3 fils en 6 DS), chaque fil demandait ~1,2 cœur :
l'émission prenait du retard pour de bon. La règle tient maintenant compte de la machine : un fil par canal quand
elle a au moins canaux (de tous les B210) + 4 cœurs physiques (l'envoi et la réception USB, la MAC, le montant),
sinon un pour 2 canaux comme avant. Le 9500 (6 cœurs) garde ses 3 fils validés ; le Xeon passe à 6.
`--synth-threads` (`synth_threads` dans le TOML) reste un minimum ; au-delà du nombre de canaux il ne change rien.
Erreur de ma part ce jour-là : deux essais 6 DS sur radio simulée lancés à côté du service en marche l'ont fait
décrocher ; plus d'essai lourd sur une machine où tourne un CMTS sans l'avoir libérée.

## Le chemin des trames descendantes en C (10/11/2026)

Demandé depuis un moment : la MAC passait ~11 µs de Python par trame descendante (TapFeed.pump →
BondedForwarder.send → data_pdu_dsid → file → _data_batch avec CoDel → ts_pack), GIL tenu tout du long.
`cmts/dsdsp.c` (`dp_*`, enveloppe `cdsp.DataPlane`, option `--ds-dataplane`, active par défaut) fait maintenant
tout le trajet : table adresse → DSID et canaux (recopiée par le répartiteur quand elle change), même règle de
rotation entre canaux, PDU avec DS-EHDR, HCS et FCS (CRC32 par tranches de 8 octets), une file par canal
(anneau de 1 Mo, 16 384 trames, refus compté quand elle est pleine), limite d'âge et CoDel recopiés ligne à
ligne, puis tous les lots qui tiennent jusqu'au prochain SYNC / MAP (MDD sur les secondaires) ou la fin du
bloc mis en paquets TS en un appel. `tests/test_dataplane.py` : les mêmes paquets TS à l'octet près que le
chemin Python sur les 6 canaux (deux modems agrégés, CPE appris, modem non agrégé, diffusion, adresses
inconnues), les mêmes trames jetées par CoDel, l'anneau qui boucle sans mélanger les trames.

Mesures (`tools/ds_path_bench.py`, portable i5-11300H, 6 canaux agrégés) : trames de 1514 octets
10,9 → 2,9 µs par trame, 0,26 → 0,07 cœur à 290 Mbit/s ; trames de 100 octets 6,4 → 0,3 µs, 2 cœurs (le
Python ne suivait pas) → 0,10. Premier jet plus cher au repos (0,26 contre 0,15 cœur sur le 9500,
`tools/mac_load.sh`) : un appel ctypes à 13 arguments à chaque série de paquets nuls, même file vide ; le
nombre de trames en file est maintenant lu par Python dans un tableau tenu par le C, sans appel : 0,16
contre 0,15. Sur `mac_load.sh` (radio simulée, sans modem agrégé : seul le primaire transporte, ~4 300
trames/s) les deux chemins coûtent pareil (0,47 / 0,49 cœur à 280 Mbit/s offerts) ; le gain est sur le
chemin agrégé, à confirmer avec le modem. Le montant reste en Python : ~4 000 trames/s à 50 Mbit/s, quelques
µs chacune (~0,04 cœur), ses démodulateurs étant déjà en C. Au passage : `install.sh` garde un
`sdr-cmts.toml` modifié (`--force-confold`) ; sans terminal, dpkg s'arrêtait sur sa question.

## Pas de DNS derrière les modems (10/11/2026)

Un second modem commercial (Sagem EMTA62-2, eMTA) et un décodeur derrière lui, en NAT sur le Xeon : rien ne
sortait vers Internet, l'eRouter n'envoyait même aucune requête DNS. La capture de cmts0 l'explique : le
serveur DHCP de `provision.py` ne donnait `--dns` qu'aux clients qu'il ne prenait pas pour un modem, et sans
`--cm-class-only` (désactivé par défaut) il prenait tout le monde pour un modem. eRouters et décodeur
recevaient `cm.cfg` et aucun serveur de noms, quoi que dise `dns = "1.1.1.1"` dans `sdr-cmts.toml`. Désormais
seuls les clients qui s'annoncent `docsis…` ou `pktc…` (option 60, obligatoire pour un modem) reçoivent le
fichier de configuration ; les autres reçoivent `--dns`. `--config-to-all` rend l'ancien comportement,
`--cm-class-only` reste accepté. Test : `tests/test_provision_dhcp.py`.

## 6 DS + 2 US sur le Xeon : la synthèse, puis l'USB, puis un repliement (11/11/2026, nuit)

Premier essai 6 DS + 2 US sur le Xeon E5-2630 v4 avec un fil de synthèse par canal : l'émission prenait ~170 ms de
retard toutes les 5 s. py-spy : le fil appelant de `TxChain` à 100 % : il synthétisait son canal, puis additionnait
seul les 5 autres accumulateurs et mettait tout le bloc à l'échelle ; les accumulateurs étaient en plus alloués
et remis à zéro à chaque bloc (~18 % d'un fil), la somme était scalaire et la table de cos/sin recalculée à chaque
appel. Désormais deux phases par bloc : chaque fil écrit son premier canal (sans remise à zéro), additionne les
suivants, puis fait une tranche de la somme de tous les accumulateurs, mise à l'échelle et écrêtée en une passe
vectorisée (`sum_scale_clip`) ; table de cos/sin gardée par fil. Mêmes échantillons à l'octet près que l'ancienne
chaîne ; synthèse de 6 canaux 2,95 → 1,44 cœur, fil appelant 1,5 → 0,44 ms par bloc (portable).

Sur le Xeon l'émission ne dérive plus, mais à 334 Mo/s d'USB (6 DS + 2 US), le contrôleur xHCI du chipset C610 bloque
l'émission 200 à 300 ms de temps en temps, hors Python : le 3686 perd des canaux secondaires à chaque fois, le TCP
s'effondre (1 Mbit/s en montant). L'utilisateur a choisi 5 DS + 1 US « pour sécuriser ». Là, ranging réussi mais
plus aucune rafale de données décodée : MER 17-18 dB au lieu de 21. La 5ᵉ harmonique de l'OL de réception (64,2 MHz,
5 × 64,2 = 321 MHz) repliait les canaux descendants 314 et 322 MHz sur le montant de 60 MHz, à travers l'isolation
du coupleur. OL passé sous le canal (55,8 MHz) : MER 21,1 dB, modem en ligne sur 5 canaux. Le choix est maintenant
automatique (`lo_folds`, `rx_lo_offset`). Reste : en 5 + 1, 3,4 % de pertes UDP descendantes à 50 Mbit/s et 8,8 % à
150 Mbit/s (retards d'émission sous charge), TCP 57 / 7 Mbit/s à travers le routeur du 3686.

Signalé par la session du modem SDR, mesuré à son B210 : en 5 DS, le centre d'émission (la moyenne des canaux) tombait au
milieu du primaire, 306 MHz, et la fuite de l'OL TX du B210 y faisait une raie à ~−28 dBc du canal (MER de son modem
plafonné à 21,5 dB, plus de synchro MPEG). `tx_center_for` décale maintenant le centre d'un demi-canal quand il tombe
dans un canal et que les échantillons tiennent encore tous les canaux : 310 MHz en 5 DS (55,6 MS/s) ; rien ne change en
2, 4 ou 6 DS (déjà entre deux canaux), ni en 3 DS à 27,8 MS/s ou avec un seul canal. Test : `tests/test_tx_center.py`.

D'où viennent les pertes descendantes qui restent (11/11, 00:41, OL TX à 310 MHz) : UDP à 50 Mbit/s, 0,003 % ; à 150 Mbit/s,
9,9 %. Pendant l'essai à 150 Mbit/s le CMTS a tout émis : les ~107 000 datagrammes vus sur cmts0, aucune trame jetée ni à
l'entrée (file TAP) ni dans les files descendantes (CoDel compris), 5 canaux remplis à ~58 % à parts égales. Mais l'envoi
USB s'est bloqué deux fois 70-100 ms (hors Python, défauts de page +400 à +990), ~5 ms de signal jetés pour se recaler
(0,06 %) ; à chaque fois le 3686 perd le verrouillage d'un canal secondaire (CM-STATUS 3 puis 2) et le retrouve : ce qui
part sur ce canal entre-temps est perdu, la remise en ordre DSID jette le reste. À 50 Mbit/s, aucun blocage. Suspects des
blocages sous charge : les interruptions de la carte réseau (tg3, IRQ 65-69) toutes sur le CPU 5, l'autre hyperthread du
CPU 15 qui sert le xHCI du B210 (c'est `irq_target` qui les y met : juste sans SMT, à vérifier avec), et la capture
tcpdump de cmts0 alors en marche (une écriture par paquet). À tester : sans tcpdump, puis interruptions réseau sur un
autre cœur.

4 DS sur le Xeon (11/11, 00:55-01:25). La session du modem SDR mesurait 21 dB de MER sur 306 et 314 MHz (à ±4 MHz de l'OL
TX) contre 29-31 sur les autres, en 5 DS comme en 4 DS : ce n'était donc pas le débit d'échantillons. La synthèse est
propre hors ligne (39 dB numériques par canal, somme, écrêtage et quantification sc16 compris, rien d'écrêté) et le
Sagem 3686 voit les 4 canaux à 38-39 dB de SNR, 3 dBmV à 0,5 dB près : le défaut est dans le récepteur de mesure (son
MER saute entre ~22 et ~31 dB selon la fréquence d'où son synthétiseur RX arrive au réglage), il ne vient pas du CMTS.
En 4 DS + 1 US (~195 Mo/s d'USB au lieu de ~278), plus aucun blocage d'émission sous charge : UDP descendant sans perte
jusqu'à 180 Mbit/s (9,9 % à 150 Mbit/s en 5 DS), plafond ~190 Mbit/s, TCP 182 / 15,5 Mbit/s, mesuré depuis le PVE
10.5.1.23 derrière le modem. Sur ce Xeon (xHCI du C610), 4 DS est la configuration fiable ; la capture tcpdump de cmts0
tournait pendant ces essais, elle n'est donc pas la cause des blocages en 5 DS.

Montant faible sur le Xeon (11/11, 01:25-02:20). Avec 1 US, 21 Mbit/s en UDP et 15-17 en TCP, comme les ~20-24 d'octobre
avec un seul canal ; le plein débit (48-52 Mbit/s) a toujours été obtenu avec 2 US, dont les requêtes cumulatives
(`--mtc-owed`) ne jouent qu'en agrégation. En 4 DS + 2 US (même USB qu'en 4 + 1 : les deux canaux tiennent dans la
réception à 17,38 MS/s), 33,5 Mbit/s seulement : py-spy montre le fil principal de chaque processus montant occupé à 97 %,
dont 72 % dans `seg_fast` (décodage C d'un segment : filtre adapté, synchro, égaliseur, Reed-Solomon), et le retard de
décodage monte à 120-190 ms, au-delà de `--us-lag-limit` : le CMTS retient alors des grants. Les cœurs du Xeon
(2,4 GHz) décodent ~17 Mbit/s de segments par canal là où le 9500 en faisait ~26. Les deux processus montants
partageaient en plus un même masque de 2 cœurs (4 hyperthreads) et tombaient souvent sur le même cœur ; les séparer à la
main ne rapporte que 6 %.

Correctif : `UpstreamRx` décode les grants de données unicast dans des fils (`--us-decode-threads`, 3 en auto quand
l'hôte a les cœurs), chacun avec son démodulateur (BurstDemod garde un état pendant un appel) et le cache d'égaliseur
et de dérive partagé ; le C libère le GIL. Les événements, la déduplication entre fenêtres voisines, les statistiques
et `processed_ts` restent dans le fil principal, dans l'ordre des fenêtres (`_handle` cherche et décode, `_emit` rend).
Les fenêtres de contention et de maintenance restent dans le fil principal. Chaque processus montant a ses propres 2
cœurs. Résultat : 51,5 Mbit/s montants à 8 flux en 4 + 2 (retard ≤ 31 ms), 22,1 en 4 + 1.

Ce qui reste en 4 + 2 : l'UDP descendant perd 1 à 3 % à 150 Mbit/s par des blocages d'envoi USB de 30 à 90 ms (côté
pilote). Tout ce qui n'est pas épinglé (serveur iperf3, tcpdump, pont cmts0 et interruptions réseau en softirq) tombe
sur le cœur 5/15, laissé libre pour les interruptions du xHCI : iperf3 tournait sur le CPU 15 même, et l'épingler ailleurs
divise les pertes par trois. Piste : tenir ce cœur vraiment à l'écart (interruptions de la carte réseau et tâches du
système ailleurs).

Puissance montante au-dessus de Phi (11/11, 12:25-12:45). Au redémarrage du Xeon (gain TX 48 pour un essai du modem SDR),
le Sagem 3686 a refusé chaque enregistrement par un REG-ACK 210 (reject-dynamic-range-window-violation), six fois de
suite : le ranging sur un seul canal le menait à la cible de −20 dBFS à 54,25-54,50 dBmV, au-dessus du Phi de son jeu de
2 canaux (54 dBmV, 64-QAM, PHYv3.0 tableau 6-8), et aucune fenêtre de dynamique ne pouvait le contenir (0 ≤ Pload_min_set
≤ Phi − Pr). La nuit, il s'était enregistré à quelques quarts de dB près. Une fois en mode multi-canal, le même défaut
laissait ses rafales 12 dB sous la cible : le CMTS lui demandait +12,25 dB au-delà de Phi à chaque Station Maintenance, il
ne les appliquait pas, et le canal 2 restait « ranged » sans jamais de success. La norme est claire : « CMTS commands
adjusting Pr_n MUST be consistent with » Pr_n ≤ Phi_n − Pload_min_set (6.2.18). Correctif : dès qu'il y a plusieurs canaux
montants, la correction de puissance s'arrête à Phi − Pload_min_set d'après la puissance que le modem déclare dans ses
RNG-REQ (MDD TLV 12), et le ranging réussit au plafond même un peu sous la cible ; avec un seul canal montant, ou un modem
qui ne déclare rien, rien ne change (`tests/test_power_cap.py`).

Edge PHY (11/11, après-midi). La session « dvbtx-fpga » fait de sa carte (Fishball, clone Pluto+, xc7z010 + AD9363) la
couche physique du CMTS : le J.83-A de sdr-cmts dans le FPGA sur 4 canaux contigus (41,712 MS/s, 6 éch./symbole,
validé en csim contre `cmts/j83a.py` : 0 symbole différent), et un canal montant isolé de son ADC (NCO, FIR, /4 :
10,428 MS/s). `--sdr edgephy` (`cmts/edgephy.py`) remplace le B210 dans le processus radio : les blocs de paquets TS de
la MAC partent en groupes d'embrouillage J.83-A numérotés (UDP 1100, « EPH1 »), le groupe n part à l'antenne au tick
T0 + n x G de la carte, exactement (un groupe absent devient 8 paquets nuls) ; le bloc 0 de la MAC est le groupe n0
choisi t_start en avance, d'où tick appareil = tick carte − base, et les horodatages DOCSIS sortent des numéros de
groupe comme du compteur d'échantillons du B210, sans que la latence du réseau y entre. Les groupes partent 15 ms
avant leur heure (le démon de la carte en range 512 par numéro, ~120 ms). Le montant revient en datagrammes « EUS1 »
(UDP 1102, échantillon k = tick + 4 k) dans le SampleRing, aux mêmes ticks : une seule horloge pour les deux sens, plus
de droite d'horloge entre radios. Contrôle « EPHQ » chaque seconde : calage du tick contre l'horloge de l'hôte, et un
cœur redémarré (nouveau T0) arrête le processus radio, que le service relance. La carte démarre à 89,75 dB
d'atténuation et le CMTS ne la baisse que sur `--edgephy-att`. Testé contre une carte simulée (`tests/test_edgephy.py` :
numéros, contenu par emplacement, avance, rampe montante retrouvée aux bons ticks, datagramme perdu, cœur redémarré,
puis le CMTS entier 9 s) ; pas encore sur la carte.
Premier essai sur la carte (13:04, émission coupée à 89,75 dB, descendant seul depuis le portable) : 187 040 groupes en
45 s, aucun en retard côté démon ni FPGA, aucun sous-débit DAC, arrivés 7 à 30 ms avant leur heure. Le portable
atteignait la carte par le Wi-Fi (même sous-réseau) : `--edgephy-iface` attache les sockets au lien filaire. La voie
montante de la carte est coupée pour l'instant (sa DMA RX se bloque avec le flux continu) : `--no-edgephy-us`.

Le modem SDR en ligne (11/11, 13:00-13:30). La session « modem-docsis-6f » fait un modem câble sur un B210
(10.5.1.25). Son récepteur perdait le 306 à ~22 dB de MER dès que son propre émetteur dépassait le gain 80 : le chemin
montant entre son TX et le RX du CMTS demandait 91,5 dB pour arriver à la cible de −20 dBFS, et à ce niveau la fuite
de son TX vers son RX (plancher +10 à 17 dB sur 282-338 MHz, raie à 5 × OL TX) lui faisait perdre SYNC et MAP : un
ranging, une SM parfaite, puis plus rien. Ce n'était pas au CMTS de baisser sa cible, mais son gain de réception
montante (us_gain du banc, 30) était trop bas pour ce coax : le Sagem lui-même y émettait à 54 dBmV, son maximum.
À 42 dB : le Sagem à 40,5 dBmV, MER US 31,8 (bruit −61 → −59 dBFS, soit ~10 dB de rapport signal/bruit gagnés),
et le modem SDR en ligne à 13:19:55 (ranging, DHCP, REG DOCSIS 2.0, SM à −20,0 dBFS, MER 30-31). Son essai de
transfert : ping 19/20, UDP descendant 30 Mbit/s 0,07 % de pertes, 50 Mbit/s 6,7 % (la capacité du seul primaire :
modem DOCSIS 2.0, sans agrégation), montant limité de son côté (chaque rafale au gain 76 lui coûte ~10 mots de code
en descendant ; trois réinitialisations de MAC). Côté CMTS, aucune erreur : toutes les rafales décodées. Gain RX
porté ensuite à 50 (Sagem à 32,5 dBmV, MER 29,9, bruit −51,7) pour que le modem SDR émette ~8 dB plus bas. Au gain
TX 48 (essai de 12:25), le 306 restait à ~22 dB chez lui quel que soit son OL : le gain TX reste à 53. Au gain RX 50, le modem SDR à P 68,5 : plus de
perte de mots de code due à ses rafales, plus de réinitialisation, TCP descendant 37-40 Mbit/s (2,8 au gain 42) ;
son montant reste limité par sa propre MAC en Python (rafales préparées trop tard).

Squelch montant de l'edge PHY (11/11, 14:00). Avec 4 DS, la carte ne peut pas envoyer en plus le montant brut en
continu (168 Mbit/s : ses deux cœurs saturent). Par défaut (US_GATE=2), elle n'envoie que les blocs de 195 µs au-dessus
de son bruit, avec le bloc d'avant et celui d'après. Des zéros dans les trous laisseraient le récepteur montant sans
plancher de bruit : il n'en prend jamais sur des échantillons nuls, et la première fenêtre vue, une rafale, deviendrait
son plancher. Les trous sont donc remplis de bruit au niveau des blocs qui précèdent les rafales (NoiseFill). En mode
continu, un datagramme perdu reste à zéro. `tests/test_edgephy.py` : rafales à leurs ticks, trous à ±1,5 dB du bruit réel.

Séquence d'embrouillage montante (11/11, 14:15). La session du modem SDR, partie du même code, a trouvé que `_prbs`
recalculait bit à bit en Python les séquences sorties de son cache de 8 entrées (65 536 bits ~40 ms, les 262 144 du
chemin C ~170 ms). Côté CMTS, avec plusieurs profils de rafale et canaux, la même éviction pouvait survenir. Elle est
maintenant calculée une fois par graine (une période du registre, ≤ 32 767 bits) puis répétée ; identique au calcul bit
à bit (`tests/test_upstream_phy.py`).
Essai DS + US sur la carte (14:23, sans émission, squelch 6 dB) : descendant identique au premier essai (0 groupe en retard,
0 sous-débit), montant muet (rien sur le RX de la carte) donc aucun datagramme. Le premier passage a montré que, sans
datagramme, l'anneau montant n'avançait jamais : les fenêtres du récepteur s'empilaient (20 000 en 40 s). L'anneau
avance maintenant seul, 30 ms derrière l'horloge de la carte (marge élargie si ses datagrammes arrivent plus tard),
rempli de bruit au plancher qu'elle mesure (`/status` us.squelch.floor_dbfs, −42,6 dBFS) ; un datagramme arrivé derrière
est coupé et compté. Au second passage : bruit vu par le récepteur −42,9 dBFS, file stable à ~40, retard ≤ 6 ms.

### 11/11 fin d'après-midi : avance de MAP avec le montant du modem SDR en C

La session modem a passé le chemin critique montant du modem SDR en C (MAP lue, décision, codage, dépôt dans
l'anneau TX : 103 µs jusqu'au premier morceau, contre 0,9 ms médians en Python rien que pour la MAP). Même série que
T89, sur le CMTS du Xeon figé à chaque palier (un seul redémarrage par palier, `SDR_CMTS_MAP_LEAD_MS`) : à 4 ms,
0 / 0,08 % de pertes UDP et 4,6 Mbit/s en TCP montant ; à 3 ms (valeur des CMTS commerciaux), 0 / 0,15 / 0,14 % et
6,9 Mbit/s ; à 2 ms, 14 % à 5 Mbit/s, la limite étant l'avance du flux TX du modem plus la latence descendante. Le
Sagem tient aussi à 2 ms. Défaut du CMTS laissé à 4 ms (T90). Vers 16:45, le modem SDR a vu le 306 MHz tomber à
21 dB de MER sans changement côté CMTS ni carte edge PHY (repassée en image 4g à 16:38) : son récepteur B210 accroche
parfois ainsi, contourné en décalant son OL RX de −8 MHz.

## Le montant démodulé par l'edge PHY 7020 (27/11/2026)

La session « Pluto-7020 » a fait du Fishball 7020 (xc7z020 + AD9363, image « cmts » de `bascule.sh`) un edge PHY
complet : le descendant inchangé (même cœur J.83-A, mêmes EPH1 / EPHQ / `/set`), et le montant démodulé dans le FPGA
jusqu'aux trames MAC (DDC, recherche du préambule, filtre adapté, égaliseur 11 prises appris par LMS, boucles de
porteuse, d'horloge et de gain, désembrouillage, Reed-Solomon avec découpage en segments MTC, contrôle HCS, ordre des
bits). Aucun échantillon montant sur le réseau : la MAC envoie une commande par intervalle de MAP (« EPHM », 96
octets, port de contrôle) et reçoit pour chacune la trame, son instant, son niveau, son décalage, sa MER et les
coefficients appris (« EPHB » / « USR1 », port montant), qu'elle rend au grant suivant de ce modem. Le module de la
session (`cmts/edge_upstream.py`, `cmts/edgephy_usr.py`, même interface que `RemoteUpstream`) est repris ici et
raccordé : `sdr_cmts.py` lit `/status` de la carte au démarrage, et `us.bursts.present` choisit ce récepteur au lieu de
l'anneau d'échantillons ; le processus radio ne fait plus que le descendant et l'horloge (il donne `base` dans son
message « started » et l'heure de la carte, recalée chaque seconde, dans son état).

Sémantique gardée : un grant unicast sans rafale (statut 1) donne l'événement vide habituel (le modem n'a pas
répondu) ; une fenêtre que la carte n'a pas pu chercher (statut 2, commande arrivée trop tard ; 3, moteur en retard)
ne donne rien, comme une fenêtre que `UpstreamRx` n'a pas traitée. Le FPGA ne fait que 5,12 Msym/s et les préambules
QPSK (ATDMA), ne réessaie pas l'autre profil de données (`alt_iuc`), et une seule rafale par fenêtre hors contention.

Le CMTS entier contre une fausse carte UDP a montré deux défauts que le rejeu seul ne voyait pas. Une MAP calme est
toute en contention : une commande par opportunité de requête (1 mini-slot à 5,12 Msym/s) faisait de l'ordre de
80 000 commandes/s, au-delà de la file de la carte (4096), et leur codage en numpy (~110 µs chacune) se faisait dans
le fil qui produit les blocs TS : 15 ms par bloc de 1,9 ms, le descendant s'arrêtait. Codage sans numpy (préambule
et prises mis en mots une fois : 1,4 µs, identique à l'octet) et, côté FPGA, un mode « multi » ajouté par la session
7020 dans la journée : une région de requêtes entière en une commande, chaque rafale trouvée rendue, puis un message
de fin de fenêtre. Une MAP calme coûte maintenant 0,08 ms ; ~600 commandes/s ; fenêtres arrivées 26 à 35 ms avant
leur heure sur l'horloge de la carte.

Défaut trouvé chez nous par la session 7020 : `rs_find_last` (dernier mot raccourci d'un segment, de longueur
inconnue) gardait la plus longue longueur décodable. Avec des erreurs dans ce mot, le vrai mot c(x) suivi de e
octets de bruit est c(x)·x^e plus e erreurs, lui-même un mot du code : la longueur trop longue de e octets se
décodait dès que e plus les vraies erreurs restaient sous t, le bruit gardé comme données (0 bonne longueur sur 1000
tirages). C'est maintenant la longueur qui demande le moins de corrections, la plus longue à égalité, comme le FPGA
(1000/1000, `tests/test_cdsp.py`), aussi dans le secours Python.

Rejeu sans la carte (`tests/test_edge_upstream.py`, données de la simulation C des cœurs dans `tests/data/edgephy_us`) :
commandes identiques à l'octet aux deux étapes (coefficients inconnus, puis appris), 12 trames du Sagem 3686 identiques
à celles de `BurstDemod` (6 ATDMA 64-QAM, 6 ranging dont 3 à −30 dB), 3 requêtes d'une fenêtre multi ; le CMTS entier
contre une fausse carte 7020 (`tests/test_edgephy.py`). Rien n'a encore tourné sur la carte (T91). Niveau des rafales :
référencé au plein ADC, cible −20 dBFS comme le 7010 (`configs/edgephy-7020.toml`).

Le montant brut du Fishball 7010 retiré (27/11/2026). Décision de l'utilisateur : les échantillons montants du 7010
(« EUS1 », 8 bits à 10,428 MS/s, squelch, trous remplis de bruit) ne pouvaient pas être traités correctement à côté
de 4 DS (ses deux cœurs ARM saturent en flux continu, le squelch n'envoie que l'énergie qu'il voit). Le montant d'un
edge PHY passe maintenant uniquement par le récepteur du FPGA du 7020 ; une carte sans lui (le 7010, ou
`--no-edgephy-us`) est en descendant seul, son montant coupé (`us_enable=0`), sans récepteur côté MAC (les intervalles
acquittés dès qu'ils sont passés). Le 7010 reste utile comme capacité descendante bon marché, à côté d'un 7020 : c'est
la suite (plusieurs cartes dans un CMTS). L'ancien chemin : étiquette `edgephy-7010-us`.

Plusieurs cartes edge PHY dans un CMTS (27/11/2026). Demande de l'utilisateur : un 7020 (4 DS + le montant) et des
7010 qui ajoutent des canaux descendants pour pas cher. `--edgephy-host a,b,...` : la première carte est la
principale (canal primaire, SYNC/MAP, montant, ranging), les autres en descendant seul, leurs canaux agrégés (non
primaires dans la MDD). Les canaux sont répartis en blocs contigus selon ce que le `/status` de chaque carte dit
pouvoir émettre (`ds.slots`, ajouté par la session 7020 ; 4 sinon, 6 pour un futur 7010 à 6 canaux), le découpage
le plus équilibré qui garde le primaire sur la première ; deux adresses de la même carte (`board.id`, la MAC de
son eth0) sont refusées. Un processus radio par carte, chacune avec son propre tick, son T0 et sa cadence (lue dans
EPHR : un 7010 à 55,616 MS/s, 8 échantillons par symbole, a G = 13 056 en 256-QAM) : la principale publie en
mémoire partagée sa droite d'horloge et le tick de son bloc 0 (ClockShare, recalée chaque seconde), et chaque
suiveuse numérote ses groupes pour que son bloc k parte quand la principale passe le sien. À 3/4 de groupe
d'écart (~180 µs) elle saute un numéro (son FPGA émet 8 paquets nuls à sa place) ou retire du bloc le groupe qui a
le plus de paquets nuls, comme les B210 suiveuses ; un bloc perdu (anneau plein) la resynchronise. En simulation,
une suiveuse à 55,616 MS/s et 100 ppm d'écart : 34 072 groupes, 60 µs d'écart médian, 213 µs au plus, 3 numéros
sautés en 8 s ; le CMTS entier sur un 7020 et un 7010 à 6 canaux (10 DS, 306-378 MHz) : les deux cartes en continu,
le montant par la première seulement (`tests/test_edgephy.py`, `configs/edgephy-multi.toml`). Pas encore sur les
cartes (T92).

Deux limites des cartes vues par la session du 7010 (27/11/2026). Son ARM tient 6 DS en 64-QAM (231 Mbit/s), pas 5
en 256-QAM (257 Mbit/s, 9,5 % de groupes en retard) ni 6 (308 Mbit/s, démon tombé) : la limite est vers 23 000 trames
Ethernet/s. Recalculé côté CMTS, c'est exactement le nombre de fragments IP : un datagramme par groupe de 16 + 1504 ×
canaux octets, en fragments de 1480, soit 21 300 trames/s pour 4 DS en 256-QAM, 25 560 pour 5, 29 820 pour 6, 22 360
pour 6 DS en 64-QAM. `edgephy.ds_load` l'affiche par carte au démarrage, et une carte qui annonce sa limite dans
`/status` (`ds.max_frames_per_s`, demandé aux deux sessions des cartes) est refusée au-delà : un démon qui tombe laisse
la carte muette jusqu'à son redémarrage. C'est le second défaut : un démon relancé sans redémarrage de la carte ne
reprend jamais le flux (son DMA d'émission se bloque dès les premières données). Le CMTS le voit dans les compteurs
de contrôle (groupes envoyés à temps, mais 90 % ou plus de groupes nuls encodés pendant 3 s) et s'arrête en disant de
redémarrer la carte, au lieu d'émettre dans le vide.

Cartes edge PHY derrière une B210, et relance des suiveuses (27/11/2026). Demande de l'utilisateur : une B210
principale et un 7010 (ou un 7020 montant coupé) en suiveuse pour plus de DS, et une suiveuse qui revient seule.
Les deux chemins de suiveuses faisaient déjà la même chose chacun dans son format ; ils n'en ont plus qu'un
(`cmts/radio.py` ClockShare) : la principale publie sa droite d'horloge contre celle de l'hôte, l'instant de son
bloc 0 et la durée d'un bloc, dans ses unités (ticks pour une carte, secondes de l'appareil pour une B210), et toute
suiveuse ne lit que l'heure de l'hôte où la principale émet le bloc k. Une B210 principale publie d'abord une droite
à la cadence nominale, dès sa première lecture d'heure (quelques ppm : des microsecondes avant que sa droite ait ses
10 points), pour qu'une carte puisse la suivre tout de suite. `--sdr b210 --edgephy-host ...` met les cartes
derrière les B210 : la B210 garde le canal primaire, SYNC/MAP et son montant ; les canaux sont répartis en laissant le
moins possible aux B210 (chacun coûte au PC une part de cœur et de l'USB, celui d'une carte presque rien), une carte
n'en prenant pas plus que son `ds.max_frames_per_s` ne le permet à la modulation choisie (pour les cartes seules
aussi : le refus dit alors pourquoi). En simulation, B210 à −10 ppm et carte à +20 ppm : 58 µs d'écart médian,
165 µs au plus (`tests/test_edge_follow.py`, `configs/b210-edgephy.toml`). Une suiveuse qui s'arrête (cœur de la
carte redémarré avec un nouveau T0, 10 s sans réponse de contrôle, DMA bloqué, B210 débranchée) n'est plus perdue
jusqu'au prochain démarrage du CMTS : la MAC la relance après 2 s, puis 5, 10, 20, 30 et toutes les 60 s, avec un
nouvel anneau de blocs ; elle règle de nouveau la carte (même atténuation) et se recale sur la principale. La
principale, elle, porte le temps DOCSIS : sa perte arrête toujours le CMTS (relancé par systemd). Correction signalée
par les sessions des cartes : 10.5.1.96 est le 7010 ; le 7020 est en 10.5.1.144 (`configs/edgephy-7020.toml`,
`configs/edgephy-multi.toml`), démarré sur sa microSD d'essai mais son image « cmts » à reconstruire (la remise à
zéro de la file de commandes montantes, reliée à rien, figeait le bus au démarrage de `cmts_tx`). Rien encore sur
les cartes réelles (T93, T94).

### 28/11 nuit : premier essai du 7020 sur coax avec un vrai modem (T91, en cours)

À la cave, coax fermé : TX1/RX1 du 7020 (10.5.1.144) et du 7010, le Sagem F@st 3686 et un tuner DVB-C ; les essais
sont conduits par la session des cartes, le CMTS tourne sur le 9500 (`/root/edge_run.sh`, qui force l'atténuation et
arrête le CMTS à 79 °C, sous l'atténuation demandée ou cœur arrêté). État du modem lu en SNMP (`docsIfCmStatusValue`,
puissance et SNR du descendant) depuis l'espace réseau « modem » du mini PC 10.5.1.23.

Descendant (7020 seul, 4 DS 256-QAM 298-322 MHz, image au cœur DS corrigé) : aucun groupe en retard ni
sous-alimentation, marge d'émission 14,5 ms, Zynq 70-72 °C. Atténuation descendue de 50 à 30 dB par pas de 5 :

| Atténuation | Modem | Niveau | SNR |
|---|---|---|---|
| 50 dB | non synchronisé | bruit | — |
| 45 dB | une tentative | −7 à −20 dBmV | 27,8 dB |
| 40 dB | couche physique sur 314 / 322 MHz (secondaires), perdue | −16,5 dBmV | 29-33 dB |
| 35 dB | UCD reçu sur le primaire 306 MHz | −12,3 dBmV | 31,5 dB |
| 30 dB (retenu) | UCD reçu, stable sur 306 MHz | −7,3 dBmV | 35,0 dB |

Montant : rien. Le modem ne dépasse pas « UCD reçu » : son ranging n'a pas de réponse. La carte acceptait les
commandes EPHM puis sa file se remplissait (8188 mots = 341 commandes de 24 mots) sans qu'aucune ne soit traitée :
0 message, aucun bloc d'échantillons reçu. Capture des commandes (tcpdump) : 601 commandes/s, chacune 33-36 ms avant
le tick de la carte, au plus 23 en attente si la carte les consomme à l'heure. Le tick des commandes est donc bon
et la file assez grande ; il n'arrive aucun échantillon montant au FPGA (cause côté carte, image avec compteur
d'échantillons en préparation). Un second essai s'est arrêté au bout de 11 s : le mode éco de la carte a endormi
l'AD9363 au moment du `/set` (tick figé : 20 réponses de contrôle au même tick), son démon est sorti.

Suite de la nuit. Deux blocages du montant du 7020 corrigés par la session de la carte (`us_ring` attendait une
deuxième voie absente, puis `us_fetch` se figeait à la première rafale trouvée) : avec l'image c6c82835, la chaîne
montante du FPGA tourne de bout en bout (35 258 commandes en 60 s, aucune rejetée, 44 705 messages rendus). Mais le
signal du modem n'arrive pas au récepteur : le modem monte jusqu'à 58 dBmV sans réponse, le niveau reçu sur RX1 du
7020 reste figé et les « trouvées » ne sont que du bruit (fenêtres de requête seulement, fréquence dispersée sur
±160 kHz, Reed-Solomon toujours faux). RX1 sans doute pas relié au coax du modem : à vérifier sur place.

T92 (7020 principal + 7010 suiveur, 8 DS 256-QAM 282-338 MHz, 30 dB chacun, 600 s) : sur chaque carte 0 groupe en
retard, 0 sous-débit, marge d'émission 13,0-14,5 ms, ~2,54 millions de groupes, 206 Mbit/s par carte ; la suiveuse
à −26 puis −85 µs de la principale (un groupe ajouté, un retiré au démarrage) ; Zynq 76,8 °C (7020) et 65,3 °C
(7010). Vus par le modem en recherche (non enregistré, un canal à la fois) : 282 / 290 / 306 MHz du 7020 et
314 / 330 / 338 MHz du 7010 entre −3,7 et −8,6 dBmV, SNR 33-39 dB, le même niveau sur les deux cartes à atténuation
égale.

Fin de nuit (T91e-g, image du 7020 avec une sonde de puissance de l'ADC) : pendant les rampes de ranging du modem
(24 à 57 dBmV, 8 s toutes les 16 s, relevées à la seconde en SNMP), ni RX1 (−48 à −43 dBFS, crête ≤ 94 sur 2047)
ni RX2 (AGC 51-54 dB, RSSI 79-81 dB) ne bougent : le montant du modem n'arrive à aucune entrée du 7020. Câblage du
coax à vérifier sur place (répartiteur, diplexeur) avant de refaire le T91 (même commande, 30 dB).

### 29/11 soir : le câblage du montant est bon, le défaut est dans le temps ou la détection (T91, en cours)

Le 7020 est maintenant en 10.5.1.145 (DHCP : .144 est allé à un téléphone ; `--edgephy-host 10.5.1.145` en ligne de
commande pour ces essais, les fichiers de banc gardent .144). Le Sagem, redémarré à 20:46, verrouille le descendant
du 7020 à 30 dB (306 MHz, −7 dBmV, SNR 36 dB), reçoit l'UCD (montant à 60 MHz, lu dans sa table) et fait son ranging en
boucle de 24 à 58 dBmV : son journal SNMP montre des cycles « No Ranging Response received - T3 time-out » avec le MAC
de notre CMTS. Ses RNG-REQ partent donc, mais le FPGA ne trouve aucune rafale valide dans les fenêtres IM ; ses
« trouvées » sont toutes au niveau du bruit (−65 à −81 dBFS, MER 2-3 dB).

La conclusion de la nuit (« le montant n'arrive à aucune entrée ») ne tenait pas : la sonde de l'ADC est un instantané
par seconde et peut rater des RNG-REQ courts. Mesures du chemin, au RSSI de l'AD9363 lu par iio (cmts_tx remet
l'oscillateur RX et le gain en moins d'une seconde : lecture dans les 0,3 s), gain 40 dB, bruit 95,0 dB :

| Mesure | RSSI de RX1 |
|---|---|
| RX à 310 MHz, descendant normal (298-322 MHz) | 79,25 dB |
| idem, câble de RX1 débranché | 95,0-95,75 dB (bruit) |
| RX à 72 MHz, descendant décalé sur 60-84 MHz (TX à 72 MHz, < 1 s) | 84,75-86,75 dB |
| RX à 72 MHz, TX à 400 MHz | 95,0 dB |

Le descendant arrive à RX1 par le coax (il disparaît câble débranché), à 60 MHz comme à 300 MHz (6 dB de moins) :
coupleurs (« 5-100 » et « 5-2400 », ceux des bancs B210), atténuateur de 8 dB et entrée du Pluto passent. Le DDC
écoute le bon côté : canal à 60 MHz −43 dBFS avec le TX à 64 MHz (un canal QAM sur 60 MHz), −56,6 avec le TX à 80 MHz
(un canal sur 84 MHz, le miroir), bruit −62. Il reste le temps (les RNG-REQ hors des fenêtres IM commandées) ou la
détection du FPGA ; des fenêtres IM ouvertes 10 ms plus tôt (`--im-slack-us 10000`, 120 s) n'ont rien trouvé.

Premier essai arrêté au bout de 6 s : le DMA d'émission de la carte s'est bloqué 4 s après le `/set` (« feed
stalled », puis « TX DMA: no block back for 3 s: recreating the TX buffer ») ; le CMTS l'a pris pour une radio
débranchée. Le message d'arrêt donne maintenant la cause que le processus radio a remontée.

Capture brute sur le 7010 (même coax, RX1 à 72 MHz, 30,72 Méch/s, gain 20 dB, 1 s pendant le ranging ; son image v6
« timestamps » insère 2 mots de compteur 64 bits toutes les 2882 échantillons, à retirer) : les rafales du Sagem sont
là, 45-50 µs, −27 à −33 dBFS (−1 dBFS en haut de rampe), 57,6-62,7 MHz, une toutes les 200 à 600 ms. Le
démodulateur du PC (`BurstDemod`, profil IUC 3) les décode : rho 0,97, MER 14 dB, porteuse +320 Hz, INIT-RNG-REQ
(type 30) du 24:7f:20:9e:3a:10 vers notre CMTS. Sur le 7020, des MAP de diagnostic presque entièrement en maintenance
initiale (`SDR_CMTS_IM_LEN=240 SDR_CMTS_IM_EVERY=1` : 240 mini-slots d'IM par MAP, 97 % du temps cherché, 161 fenêtres
par seconde) ne trouvent rien (806 « none » sur 806 toutes les 5 s) : ce n'est pas le temps, c'est la détection du
FPGA (us_front) qui rate une vraie rafale du Sagem. Les deux rafales (int16, 30,72 Méch/s) sont dans
`captures/sagem-init-rng-req-2026-11-29/` pour la simulation des cœurs, côté carte.

La session du 7020 a rejoué dans sa csim une commande IM réelle (capturée par tcpdump, T91p), à l'octet, avec une de
ces rafales dans sa fenêtre : trouvée et décodée (rs_ok 1, MER 13 dB). La commande est donc bonne. Sur la carte, avec
le préambule IM cherché sur ses 32 premiers symboles (`SDR_CMTS_EDGE_IM_PRE=32`, diagnostic), 95 % des fenêtres IM
deviennent « found », mais toutes au niveau du bruit (P médiane 2685, max 3835, contre 6723 pour la vraie rafale en
csim ; niveau médian 10 dB) : us_front ne voit jamais les rafales du modem. La sonde `chan_dbfs` mesure le flux même
qui entre dans us_front (une seule voie dans cmts1) : le canal QAM vu à −43 dBFS venait du TX du 7020 lui-même, par le
coax ; le niveau des rafales du modem sur le RX1 du 7020 n'a jamais été mesuré (sonde instantanée de 6 µs). Le 7010
les reçoit, le 7020 non. Câblage décrit par l'utilisateur : modem → S13 (1/3) → S3 (1/2) → 8 dB → S_RX (1/2) → RX1
du 7010 et RX1 du 7020 ; les deux TX1 par S_TX (1/2) sur l'autre sortie de S3. Le chemin du montant est symétrique :
le RX1 du 7020 reçoit le modem au niveau du 7010 (−30 dBFS au gain 20). Le défaut est donc dans le 7020, entre l'ADC
et us_front (réglages RF relus identiques : port A, gain manuel 20 dB, oscillateur 72 MHz, bande 36 MHz) ; une sonde
à maximum tenu à l'entrée d'us_front est en préparation pour le dire.

30/11 après-midi, essai brut (T91t) : l'ancienne image cmts du 7020 (afe71d7a, montant en échantillons bruts, avec un
cmts_tx qui ne touche pas à us_cmd, `EDGEPHY_NO_USCMD=1`, son reset y étant resté ouvert), `US_GATE=0`, `US_LEVEL=+20`,
sdr-cmts en descendant seul (1 canal) pour que le modem fasse son ranging, flux brut activé par `/set` et enregistré
par tcpdump (15 s, 52 139 blocs EUS1, 60 % des échantillons, la carte en perdant). Le PC y décode 5 INIT-RNG-REQ du
Sagem (rho 0,96-0,99, MER 13-23 dB, −9 à +1 dBFS en 8 bits) : le RX1, l'ADC et le DDC du 7020 reçoivent bien le modem.
Le défaut est dans la chaîne de détection de l'image cmts1 sur la carte (entre le tap et us_front, ou l'étiquetage
des échantillons), que la csim ne reproduit pas. Le 7020 est revenu en cmts1 (sha256 vérifiés).

Trouvé (T91u) : un balayage de diagnostic (`SDR_CMTS_EDGE_SWEEP_MS=100`, fenêtres IM de 100 ms bout à bout à la
place de celles des MAP) fait trouver et décoder par la carte 66 INIT-RNG-REQ en 75 s (P 22 000-28 000, MER 23 dB),
tous à −134,7 µs du début de l'IM : le Sagem non ajusté arrive 135 µs en avance sur le 7020, une constante. La
logique et le RTL de la carte étaient bons ; c'étaient mes fenêtres. L'IM est en tête de MAP, juste après la région de
contention qui termine la MAP précédente ; la fenêtre « multi » de celle-ci allait jusqu'au début de l'IM et, les
fenêtres du FPGA ne se recouvrant jamais (`prev_end`), celle de l'IM commençait à son début, sans l'avance permise par
`--im-slack-us` (1 ms) : chaque INIT-RNG-REQ tombait dans la recherche REQ d'avant (autre préambule). Corrigé dans
`cmts/edge_upstream.py` : la région de contention qui termine une MAP part avec la MAP suivante et, si celle-ci commence
par une IM, elle est raccourcie de im_slack comme à l'intérieur d'une MAP (test dans `tests/test_edge_upstream.py`).
Rien à changer côté carte.

Le Sagem s'ajuste alors (« RANGING TERMINÉ (success) », puis +0,00 µs, −20 dBFS, MER 23,4 dB), prend son adresse
(10.10.0.10), s'enregistre en DOCSIS 3.0 sur 3 des 4 descendants (le 3e, 314 MHz, non acquis) et son routeur prend
10.10.0.11. Mais le ping à travers lui perd 85 à 100 % : la carte trouve les rafales de données (préambule de 52
symboles, P 15 000-18 000) sans en décoder aucune (« fail 5 » au premier mot de code), en 64-QAM (MER 20-30 dB) comme
en 16-QAM (MER 11-15 dB), alors que REQ, IM et SM (QPSK) se décodent. À voir côté carte : la démodulation des données
(LMS, taps de départ, phase, ordre des bits). Captures `t91w-us.pcap` et `t91x-us16.pcap`.

Rafales de données réparées (côté sdr-cmts) : la carte renvoie, en diagnostic (`SDR_CMTS_EDGE_DUMP_DIR`, bit 19 du
mot 0), les symboles égalisés d'une rafale au lieu de la décoder ; le PC en décode 11 sur 11 sans une correction
(MER 23-24 dB sur les 100 premiers symboles, 33 dB ensuite). Le premier mot de code tombait parce que la carte
partait de l'égaliseur unité (taps jamais gardées, aucune rafale n'étant décodée), puis, une fois les taps gardées,
de taps qui portaient la phase de porteuse de la rafale précédente (tap centrale à ±25°). `cmts/edge_upstream.py`
garde maintenant les taps apprises sur une rafale propre (MER ≥ 21 dB en 64-QAM) même si son premier mot a échoué,
leur retire la phase (tap principale réelle) et repart de l'égaliseur unité après une rafale ratée à MER faible.
Ping 30/30 (69 ms), rafales longues à MER 35-38 dB, descendant TCP 184 Mbit/s sur 3 canaux. Montant encore faible :
TCP 0,4-0,6 Mbit/s, UDP à 5 Mbit/s 18-22 % de pertes, sans rafale ratée au décodage ; beaucoup de grants
« none » (dont les grants en avance non remplis) ; une MAP 8 ms en avance au lieu de 4 n'y change rien. À suivre :
une capture brute (7010) pendant l'envoi dira si le modem émet dans ces grants. Le descendant non acquis a changé :
canal 3 (314 MHz) avant, canal 4 (322 MHz) à 14:46.

Suite de l'envoi montant (le 7010 en capture brute, RX1 sur le même répartiteur) : pendant un envoi UDP à 5 Mbit/s,
le modem émet 53 % du temps (188 rafales/s, 0,3 à 6,4 ms, grants collés) et la carte les trouve toutes : 911 rafales
IUC 10 trouvées en 5 s, et les 74 « none » sont exactement les grants en avance laissés vides. Toutes les trames
concaténées reçues sont intactes (1472 sur 1472, FCS bons) ; le pont montant passe ce qu'iperf reçoit. Les pertes
(17-23 %) sont donc dans la file du modem, qui manque de grants pour ses vraies demandes : sans grants en avance
(`--grant-ahead-ms 0`), 66-74 % de pertes et ~8 grants demandés par seconde ; il envoie peu de requêtes (≈ 1,4 REQ/s
décodées, 28 requêtes piggyback sur 312 trames). `--grant-ahead-scale 1-2 --grant-ahead-every 1` : UDP 4,1 Mbit/s
reçus sur 5, TCP 0,5 Mbit/s. À creuser : la boucle requête → grant avec les 15 ms d'avance du descendant de l'edge PHY
(et l'Ack Time des MAP qui suit les résultats de la carte).

Descendants non acquis (demande de l'utilisateur) : le REG-ACK annonce souvent un service partiel (code 30), un canal
non encore acquis (le 2, le 3 ou le 4 selon les fois, même à 25 dB, même après une recalibration de quadrature TX),
mais le modem le récupère quelques secondes plus tard et le signale par CM-STATUS (« verrouillage QAM/FEC retrouvé »,
« MDD retrouvé ») : sdr-cmts le remet dans l'agrégation, les 4 canaux servent à chaque fois (9 cas sur 9 dans les
journaux du 30/11). Le modem conclut simplement son enregistrement avant d'avoir accroché le dernier canal (MULPI 8.4). Une fois en ligne, le Sagem ne répond plus en SNMP (192.168.100.1, ni par 10.10.0.10)
et sa page web demande un mot de passe : sa table des descendants n'est lisible qu'avant l'enregistrement.

Montant, suite : les pertes ne dépendent pas de la charge (UDP 15 % dès 2 Mbit/s ; ping de 500-1400 octets 5 %, de 56
octets 0 %), et ni les grants en avance, ni une MAP 8 ms en avance, ni des requêtes cumulées (diagnostic
`SDR_CMTS_REQ_ADD`), ni une plus grande file du modem n'y changent rien. Elles viennent d'environ 30 % des rafales IUC 10
que la carte trouve mais rate au premier mot de code (« échec 5 au mot 0 », MER de 15 à 36 dB). Les mêmes rafales,
renvoyées en symboles (`SDR_CMTS_EDGE_DUMP_DIR`, activé une fois le modem enregistré par le fichier `<dir>/on`), se
décodent sur le PC à 206 sur 207, même avec un gain pris sur les 16 premiers symboles : le défaut est dans le passage
symboles → octets de la carte (niveau de décision, slicer, entrée de us_rs), à corriger dans us_engine côté carte (conclusion revue ci-dessous).

Cause réelle (analyse de la session 7020 sur une capture complète, fragments IP compris : le filtre « udp port » d'une
première capture perdait les fragments suivants des gros EPHB, et avec eux tous les échecs) : les rafales en échec
sont mal démodulées de bout en bout, et tout dépend des taps de départ envoyées dans la commande. Taux d'échec selon
l'énergie de leurs taps latérales : 1 % sous −18 dB (l'unité comprise), 38 % de −18 à −16 dB, 99-100 % au-delà. Le LMS
de la carte (pas fixe, erreur signée) fait dériver les taps latérales sur des rafales de 9 000 à 32 000 symboles, et
des taps apprises par une rafale mal démarrée, que je gardais (« MER ≥ 21 dB »), abîmaient la suivante. Corrigé dans
`cmts/edge_upstream.py` : taps gardées seulement d'une rafale décodée en entier, tap principale au milieu, taps
latérales ≤ −20 dB ensemble ; égaliseur unité après tout échec (test dans `tests/test_edge_upstream.py`). Montant :
UDP 5 Mbit/s 0,46 % de pertes, 10 Mbit/s 9,8 reçus (1,2 %), TCP 6,7 Mbit/s, ping de 1400 octets sans perte.

T91, 10 min de charge (18:06-18:16, TCP dans les deux sens en même temps) : descendant 10,8 Mbit/s, montant 5,9 Mbit/s,
modem en ligne de bout en bout, Zynq du 7020 au plus à 77 °C, 384 rafales de données ratées en 10 min.

T92 avec le modem (18:18, 7020 sur 282-306 MHz et 7010 sur 314-338 MHz, 30 dB chacun, démon du 7010 corrigé pour la
relance) : RCC à 8 canaux, la suiveuse calée à −2 µs, 0 retard ; le modem s'enregistre puis récupère ses canaux par
CM-STATUS jusqu'à 8 sur 8, mais deux canaux décrochent toutes les 10-20 s (« MDD perdu (canal secondaire) » puis
« retrouvé ») : 298 MHz sur le 7020 et 322 MHz sur le 7010, chacun à ±4 MHz de l'oscillateur de sa carte (294 et 326
MHz). Le descendant TCP s'effondre (1,3 Mbit/s en 4 flux) et un ping sur six se perd. Arrêt par la protection à 79,1 °C
du 7020 au bout de 3 min (il sortait des 10 min de charge). À reprendre après refroidissement : recalibration tx_quad
sur les deux cartes au démarrage, puis 25 dB ou 7 canaux.

Suite T92 (ventilateur ajouté sur les cartes : 7020 à ~40 °C au lieu de 72 °C au repos) : le canal faible de chaque
carte est celui à ±4 MHz de son oscillateur, du côté de l'autre carte (298 MHz sur le 7020, 322 MHz sur le 7010). À
30 dB il est au seuil (MDD perdues, TCP effondré), à 35 dB il n'est plus acquis ; tx_quad n'y change rien, l'autre
carte coupée non plus de façon nette. Avec le 7020 à 35 dB et le 7010 à 30 dB : 7 canaux agrégés, 10 min de TCP
descendant (4 flux) à 318-324 Mbit/s, ping de 1000 octets 0,1 % de pertes, cartes à 39 et 33,5 °C, aucun retard.
Pour les 8 canaux : éviter ±4 MHz de l'oscillateur de chaque carte (option de décalage à ajouter côté carte).
Ce n'est pas la puissance totale à l'entrée du modem : à 32/32 et 33/33 dB, le canal 298 décroche encore et le TCP
descendant s'effondre (2-4 Mbit/s). sdr-cmts tient maintenant à l'écart un canal agrégé perdu deux fois en 2 min
(30 s, puis le double à chaque nouvelle perte, 10 min au plus ; test dans `tests/test_cm_status.py`), mais à 30/30 dB
le TCP reste bas : 298 perd des paquets même quand le modem le garde. Les pertes de ping de 12-16 % des essais courts
venaient des premières secondes après l'enregistrement (canaux en cours d'acquisition) : 30 s plus tard, à 35/30 dB,
0 % de 56 à 1472 octets.

Cause trouvée (essais à canaux coupés, `SDR_CMTS_EP_MASK`, diagnostic) : le 7020 seul à 35 dB acquiert 298 MHz, avec
ou sans son miroir 290 MHz ; à 30/30, 298 tient dès que le 7010 coupe son canal 338 MHz, et 322 dès que le 7020 coupe
282 MHz. Chaque carte replie ses canaux à ±41,712 MHz (sa cadence) : 338 − 41,7 = 296,3 MHz tombe sur 298, 282 + 41,7 =
323,7 MHz sur 322. Nouvelle option `--ds-gap F:G` (les canaux au-dessus de F décalés de G) : avec `306e6:48e6`, le 7020
sur 282-306 MHz et le 7010 sur 362-386 MHz, les replis de chacun tombent hors des canaux de l'autre (`configs/edgephy-multi.toml`).
T92 à 8 canaux, 30/30 dB, 10 min de TCP descendant en 4 flux (21:27-21:37) : 343-364 Mbit/s chaque minute,
aucune MDD perdue, 8 canaux agrégés de bout en bout, ping de 1000 octets 0,05 % de pertes (1 sur 2000), cartes à 39 et
34 °C (ventilateur), aucun retard.

Mesure des débits (question de l'utilisateur) : iperf3 de bout en bout, client dans l'espace réseau « modem » du mini PC
10.5.1.23 (192.168.0.19, derrière le routeur NAT du Sagem, dont l'adresse WAN est 10.10.0.11), serveur `iperf3 -s -B
10.10.0.1` sur cmts0 du 9500 ; descendant en `-R`, 4 flux TCP : tout passe par le coax et le modem (record précédent :
279 Mbit/s le 12/10, B210, 6 canaux).

Montant au-delà de 10 Mbit/s : non mesuré. Le mini PC 10.5.1.23, redémarré vers 22:15, a perdu le lien Ethernet avec le
Sagem (« carrier off » 92 s après son démarrage) et le 7020 avait aussi redémarré (cmts_tx relancé à la main). Le modem
s'enregistrait mais il n'y avait plus de client derrière lui. Ce que l'on sait : fichier de config généré (Max Sustained
Rate montant 1 Gbit/s, Max Traffic Burst 64 000 octets, file de 128 Ko, Max Concatenated Burst non fixé ; le modem
concatène jusqu'à 22 Ko), grants de 255 mini-slots au plus (6,4 ms), une requête piggyback lue par rafale ; UDP à
10 Mbit/s passé à 98,8 %, TCP 6,7 Mbit/s (aller-retour de ~70 ms et pertes restantes). À faire au prochain créneau :
UDP 15, 20, 25, 30 Mbit/s et le facteur limitant. Fin des essais le 30/11 à 22:46, cartes à 89,75 dB, cave coupée.

Le descendant est à sa limite physique : nominal TCP (J.83-A 256-QAM, 6,952 Msym/s, 51,25 Mbit/s de TS par canal,
94,7 % de TCP utile par trame) 188 / 283 / 330 / 378 Mbit/s pour 4 / 6 / 7 / 8 canaux, mesuré 184 / 279 / 320 / 343-370.

Débit montant, analyse sur papier (demande de l'utilisateur, sans essai). Nominal du canal : 5,12 Msym/s en 64-QAM,
30,72 Mbit/s bruts ; Reed-Solomon de l'IUC 10 (k 224, T 8 : 224/240) 93,3 % ; préambule de 52 symboles et garde de 8
pour une rafale de 255 mini-slots (32 640 symboles) : 0,2 % ; trame de 1472 octets UDP dans 1529 octets DOCSIS (en-tête
MAC 6, requête piggyback 5, Ethernet 14, IP + UDP 28, FCS 4) : 96,3 % ; région de contention de 8 mini-slots par MAP :
10 % d'une MAP de 2 ms (80 mini-slots), 2,5 % d'une MAP allongée à 320 ; maintenance initiale (48 mini-slots toutes les
25 MAP une fois le modem en ligne) et station (12 mini-slots par seconde) négligeables. UDP utile attendu : 25 à
27 Mbit/s. Mesuré : 9,82 reçus sur 10 offerts (le plafond n'a pas encore été cherché).
TCP : 6,7 Mbit/s seul, 5,9 en charge bidirectionnelle avec 4244 retransmissions en 10 min (1,4 % des segments). Sur un
aller-retour de ~70 ms, la loi de Mathis (Reno) donne 6,4 Mbit/s pour 0,1 % de pertes, 2,9 pour 0,5 % : le TCP montant
est limité par les pertes, pas par la capacité. Classement des limites :
1. Les rafales de données encore ratées par la carte (29 sur toutes les mesures courtes, 384 en 10 min de charge, soit
   0,6 par seconde) : chacune porte plusieurs trames concaténées (jusqu'à 22 Ko, une quinzaine de trames), d'où un
   taux de pertes de trames bien supérieur au taux de rafales ratées. Elles viennent des rafales longues (9 000 à 32 000
   symboles), où le LMS à pas fixe de la carte dérive (session 7020).
2. L'aller-retour de ~70 ms (descendant de l'edge PHY émis 15 ms en avance, boucle requête → grant d'une MAP de plus,
   file de la carte) : il multiplie l'effet de chaque perte sur TCP ; il ne limite pas l'UDP.
3. La boucle requête → grant elle-même : avec les grants en avance et ~370 requêtes piggyback par seconde, le modem
   reçoit plus de grants qu'il n'en remplit (une partie revient vide) ; ce n'est pas elle qui plafonne aujourd'hui.
4. Ne limitent pas : le fichier de config (Max Sustained Rate 1 Gbit/s, Max Traffic Burst 64 000 octets, file de
   128 Ko), la taille des grants (255 mini-slots ≈ 24 Ko), le processeur de la MAC du 9500 et de cmts_tx (retard des
   résultats 5 à 19 ms, aucune commande refusée), le routeur du Sagem et le mini PC.
Essais à faire en premier : (1) UDP montant à 15, 20, 25 et 30 Mbit/s, avec le compte des rafales ratées et de leur
longueur ; (2) le même TCP en limitant la taille des rafales (Max Concatenated Burst TLV 24.14 dans le fichier de config,
ou des grants plus petits) : moins de trames perdues par rafale ratée, moins de dérive du LMS ; (3) iperf3 TCP à 4 flux
et `ss -ti` côté serveur pour séparer les pertes de la fenêtre.

### 2026-12-02 : montant à pleine charge (T95) et pertes du descendant (T96), essais de la session 7020

Les rafales longues ratées ne venaient pas du LMS mais de la carte : `us_fetch` lisait l'anneau d'échantillons en DDR
avec une adresse masquée, dont HLS a fait une seule rafale AXI ; une rafale qui passait le bout de l'anneau était lue
au-delà, dans de la DDR non écrite (entrée du moteur à −4,8 dBFS, MER de 32 à −10 dB d'un coup ; 5 ratées sur 195,
toutes à la même position modulo l'anneau). Corrigé dans Pluto-7020 (1d25cad, image `cmts1wrap`). Avant : UDP 24,2 Mbit/s
au plus avec 1,4 à 2 % de pertes, TCP 7,6. Après : 0 rafale ratée, UDP sans perte jusqu'à 20 Mbit/s, 24,8 reçus à 25.
Plafonner la concaténation du modem (TLV 24.14 à 3, 6, 12 ko) dégrade tout (5,7 à 15 Mbit/s en UDP) : abandonné.

Le montant enfin rapide a fait apparaître un gel du descendant au bout de 1 à 2 min (la carte n'émet plus que des
groupes nuls, le modem est oublié, sdr-cmts s'arrête). Cause mesurée sur la carte (T96) : chaque groupe (6 032 octets)
arrive en 5 fragments IP ; les blocs de 8 groupes envoyés d'une traite (40 trames en ~0,4 ms à 1 Gbit/s) débordent la
FIFO de réception du GEM du 7020 (555 débordements en 15 s) ; les datagrammes incomplets restent 30 s en réassemblage, la
mémoire atteint ipfrag_high_thresh (4 Mo) et le noyau jette alors tous les fragments (ReasmFails 0 → 78 136).
Deux correctifs :
- carte (Pluto-7020, S99cmts) : ipfrag_time 1 s, ipfrag_high_thresh 64 Mo : une perte ne coûte plus qu'un groupe nul ;
- sdr-cmts (edgephy.py) : groupes d'un bloc espacés de 0,5 durée de groupe (`SDR_CMTS_EDGE_PACE`, 0 = d'une traite
  comme avant ; pas d'espacement pour un bloc à moins de 4 ms de marge).
Résultats (TCP montant 3 min, 7020 seul) : sans rien, gel ; correctif carte seul : 24,6 Mbit/s tenus, mais ~35 groupes
perdus par seconde (0,8 % du descendant) ; les deux : 24,8 Mbit/s, ~0,45 débordement par seconde (÷ 75), marge TX 14,7 ms.
Charge dans les deux sens 150 s (espacement 0,9) : 160 Mbit/s descendant et 14,5 montant en même temps, 0,12 débordement
par seconde. Deux RNG-RSP émis à plus de 200 ms (T3 du modem) dans cet essai : l'un au démarrage, l'autre avec les
files descendantes pleines à 80 % (message de gestion derrière les données) ; à surveiller.
Le 7020 s'appelle `fishball7020` (fw_setenv) : `fishball7020.local` essayé, avec une adresse DHCP qui avait changé.

### 2026-12-02 au soir : le descendant seul n'a pas perdu de débit, et les deux sens à la fois (T97)

Descendant seul, TCP 4 flux, 60 s, 4 canaux agrégés : 187 Mbit/s sans espacement, 186 avec (0,5) ; aucun
débordement de la réception Ethernet du 7020 dans les deux cas : l'espacement ne coûte rien au descendant.
Les deux sens à la fois : en UDP, 190 Mbit/s descendants (file descendante pleine) et 19,9 montants passent sans
perte notable ; la capacité y est. En TCP descendant, le montant tombe à 12-15 Mbit/s et le descendant à 131-161 :
le montant plafonne à ~156 rafales/s (le canal rempli de grants de 255 mini-slots, 6,4 ms chacun), mais les rafales
ne portent plus que ~10 trames au lieu de 16 ; ce n'est ni la place des ACK (~250 trames/s, regroupées par le PC),
ni les MAP (le multiplexeur ne met jamais de données quand une MAP est due), ni le processus MAC (56 % d'un cœur).
Essayés sans gain : `--grant-ahead-every 1 --grant-ahead-scale 8` (montant 16,9, descendant 133-139), file montante
du modem à 32 Ko (131 + 12,3). Piste ouverte, peu prioritaire (l'utilisateur fait rarement les deux à la fois).
Les dépôts edge PHY des cartes sont regroupés dans edge-phy (https://github.com/TrusterBSW/edge-phy) :
firmware, images microSD, limites matérielles.

### 2026-12-03 : deux canaux montants sur l'edge PHY (T98 : logiciel prêt, matériel non)

sdr-cmts sait piloter deux canaux montants démodulés par la même carte edge PHY (`--sdr edgephy --us-channels 2`) :
un `EdgeUpstream` par canal sur le même `EdgeBoard` (numéro de canal dans les commandes EPHM et les résultats), le
second avec son UCD et son flux de MAP (`mux.add_upstream`, ordonnanceur par canal, comme `build_us_bonding`), la
seconde fréquence envoyée à la carte (`/set?us_freq1=`, 0 avec un seul canal). Au démarrage : canaux entre 53 et
65 MHz, et refus si la carte n'en démodule pas autant (`us.channels` de son `/status`). Test : `test_edge_upstream.py`
(chaque commande porte le canal de son récepteur, chaque résultat revient au bon). Sans effet avec un canal.
Côté carte, l'image du 7020 à deux canaux ne rentre pas dans le FPGA (51 173 LUT, 96 %, essai du 2026-12-03) :
l'utilisateur garde 4 DS + 1 US. Ce code attend une image qui en aurait la place.
