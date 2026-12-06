#!/usr/bin/env python3
"""
Emulatore CAT di un ricetrasmettitore Yaesu FT-710 su tty virtuale (pty).

Crea una pseudo-tty e un symlink stabile (default /tmp/ttyFT710) a cui puntare
il software da testare, come se fosse una porta seriale con la radio.

Modi, bande passanti, limiti di frequenza e tabella del wattmetro vengono letti
dal file XML (formato fldigi). Se il file manca si usano i default interni.

Uso:
    ./ft710_emu.py                         # usa FT-710.xml nella dir corrente
    ./ft710_emu.py -x FT-710.xml -l /tmp/ttyFT710 -v
    ./ft710_emu.py -p /dev/ttyGS0          # usa una tty reale (gadget USB / tty0tty)
"""
import argparse
import atexit
import logging
import os
import pty
import random
import re
import select
import signal
import sys
import time
import tty

log = logging.getLogger("ft710")

MIN_POWER_W = 5      # l'FT-710 non accetta meno di 5 W (modifica se serve)
MAX_POWER_W = 100
RIG_ID = "0800"      # risposta a "ID;"


MORSE = {
    "A": ".-", "B": "-...", "C": "-.-.", "D": "-..", "E": ".", "F": "..-.", "G": "--.",
    "H": "....", "I": "..", "J": ".---", "K": "-.-", "L": ".-..", "M": "--", "N": "-.",
    "O": "---", "P": ".--.", "Q": "--.-", "R": ".-.", "S": "...", "T": "-", "U": "..-",
    "V": "...-", "W": ".--", "X": "-..-", "Y": "-.--", "Z": "--..",
    "0": "-----", "1": ".----", "2": "..---", "3": "...--", "4": "....-", "5": ".....",
    "6": "-....", "7": "--...", "8": "---..", "9": "----.", "/": "-..-.", "?": "..--..",
    ".": ".-.-.-", ",": "--..--", "=": "-...-", "+": ".-.-.",
}


def cw_duration(text, wpm):
    """Durata in secondi della trasmissione del testo in CW (timing PARIS)."""
    unit = 1.2 / max(wpm, 1)
    units = 0
    for word in text.upper().split(" "):
        for ch in word:
            code = MORSE.get(ch)
            if code:
                units += sum(1 if e == "." else 3 for e in code) + (len(code) - 1) + 3
        units += 4  # spazio tra parole (7 totali con i 3 gia' contati)
    return units * unit


# --------------------------------------------------------------------------
# Lettura del file XML (non e' XML valido al 100%: usiamo regex)
# --------------------------------------------------------------------------
def load_rigdef(path):
    d = {
        "modes": {"01": "LSB", "02": "USB", "03": "CW-U", "04": "FM", "05": "AM",
                  "06": "RTTY-L", "07": "CW-L", "08": "DATA-L", "09": "RTTY-U",
                  "0A": "DATA-FM", "0B": "FM-N", "0C": "DATA-U", "0D": "AM-N",
                  "0E": "PSK", "0F": "DATA-FM-N"},
        "bws": {f"{i:02d}": str(v) for i, v in enumerate(
            [50, 100, 150, 200, 250, 300, 350, 400, 450, 500, 600, 800, 1200,
             1400, 1700, 2000, 2400, 3000, 3200, 3500, 4000], start=1)},
        "fmin": 30000, "fmax": 75000000,
        "pmeter": [(35, 5.0), (94, 25.0), (147, 50.0), (176, 75.0), (205, 100.0)],
    }
    if not path or not os.path.exists(path):
        log.warning("File XML non trovato (%s): uso i default interni", path)
        return d
    txt = open(path, encoding="utf-8", errors="replace").read()
    txt = re.sub(r"<!--.*?-->", "", txt, flags=re.S)

    def block(tag):
        m = re.search(rf"<{tag}>(.*?)</{tag}>", txt, re.S)
        return m.group(1) if m else ""

    pair = r"<SYMBOL>(.*?)</SYMBOL>\s*<STRING>(.*?)</STRING>"
    # re.findall restituisce (SYMBOL, STRING): ricostruiamo code -> nome
    modes = {code.strip(): sym.strip()
             for sym, code in re.findall(pair, block("MODES"), re.S)}
    if modes:
        d["modes"] = modes
    bws = {code.strip(): sym.strip()
           for sym, code in re.findall(pair, block("BANDWIDTHS"), re.S)}
    if bws:
        d["bws"] = bws
    pm = re.findall(r"([\d.]+)\s*,\s*([\d.]+)", block("PMETER"))
    if pm:
        d["pmeter"] = [(float(a), float(b)) for a, b in pm]
    mx, mn = re.search(r"<MAX>(\d+)</MAX>", txt), re.search(r"<MIN>(\d+)</MIN>", txt)
    if mx and mn:
        d["fmax"], d["fmin"] = int(mx.group(1)), int(mn.group(1))
    b = re.search(r"<BAUDRATE>(\d+)</BAUDRATE>", txt)
    d["baud"] = int(b.group(1)) if b else 38400
    log.info("XML caricato: %d modi, %d bande passanti, freq %d-%d Hz",
             len(d["modes"]), len(d["bws"]), d["fmin"], d["fmax"])
    return d


# --------------------------------------------------------------------------
# Stato e logica della radio
# --------------------------------------------------------------------------
class Rig:
    def __init__(self, rigdef):
        self.d = rigdef
        self.freq_a = 14250000
        self.freq_b = 7100000
        self.mode = "02" if "02" in rigdef["modes"] else next(iter(rigdef["modes"]))
        self.bw = "17" if "17" in rigdef["bws"] else next(iter(rigdef["bws"]))
        self.tx = 0              # 0 = RX, 1 = TX da CAT
        self.power = 100         # watt
        self.notch_on = 0
        self.notch_freq = 100    # x10 Hz
        self.smeter = 40         # 0..255
        self.ai = 0
        self.ps = 1
        self.kspeed = 20         # WPM keyer
        self.kmem = {n: "" for n in range(1, 6)}   # memorie messaggi CW 1..5
        self.cw_until = 0.0      # istante di fine trasmissione CW da keyer
        self.cw_msg = 0

    # -- misure simulate ----------------------------------------------------
    def tick_smeter(self):
        self.smeter = max(0, min(255, self.smeter + random.randint(-12, 12)))

    def watts_to_raw(self, w):
        pts = [(0.0, 0.0)] + [(raw, watt) for raw, watt in self.d["pmeter"]]
        for (r0, w0), (r1, w1) in zip(pts, pts[1:]):
            if w <= w1:
                return int(r0 + (r1 - r0) * (w - w0) / (w1 - w0)) if w1 > w0 else int(r1)
        return int(pts[-1][0])

    def keying(self):
        return time.monotonic() < self.cw_until

    def transmitting(self):
        return bool(self.tx) or self.keying()

    def smeter_now(self):
        return 0 if self.transmitting() else self.smeter

    def pwr_raw_now(self):
        if not self.transmitting():
            return 0
        jitter = random.uniform(0.97, 1.0)
        return min(255, self.watts_to_raw(self.power * jitter))

    # -- helper -------------------------------------------------------------
    def _freq(self, arg, attr):
        if arg == "":
            return f"{'FA' if attr == 'freq_a' else 'FB'}{getattr(self, attr):09d};"
        if len(arg) == 9 and arg.isdigit():
            f = int(arg)
            if self.d["fmin"] <= f <= self.d["fmax"]:
                setattr(self, attr, f)
                return None
        return "?;"

    # -- dispatcher ---------------------------------------------------------
    def handle(self, cmd):
        """cmd senza ';'. Ritorna la stringa di risposta (con ';') o None."""
        name, arg = cmd[:2], cmd[2:]
        fn = getattr(self, "cmd_" + name, None)
        if fn is None or not name.isalpha():
            log.warning("Comando non supportato: %s;", cmd)
            return "?;"
        return fn(arg)

    def cmd_FA(self, a): return self._freq(a, "freq_a")
    def cmd_FB(self, a): return self._freq(a, "freq_b")
    def cmd_ID(self, a): return f"ID{RIG_ID};" if a == "" else "?;"

    def cmd_PS(self, a):
        if a == "":
            return f"PS{self.ps};"
        return None if a in ("0", "1") else "?;"

    def cmd_AI(self, a):
        if a == "":
            return f"AI{self.ai};"
        if a in ("0", "1"):
            self.ai = int(a)
            return None
        return "?;"

    def cmd_MD(self, a):
        if a == "0":
            return f"MD{self.mode};"
        if len(a) == 2 and a[0] == "0" and a.upper() in self.d["modes"]:
            self.mode = a.upper()
            return None
        return "?;"

    def cmd_SH(self, a):
        # query: SH0;  set: SH0nn;  (il file XML usa SH00nn: accettiamo entrambi)
        if a == "0":
            return f"SH0{self.bw};"
        if len(a) in (3, 4) and a.isdigit() and a[-2:] in self.d["bws"]:
            self.bw = a[-2:]
            return None
        return "?;"

    def cmd_TX(self, a):
        if a == "":
            return f"TX{2 if (self.keying() and not self.tx) else self.tx};"
        if a in ("0", "1"):
            self.tx = int(a)
            return None
        return "?;"

    def cmd_SM(self, a):
        return f"SM0{self.smeter_now():03d};" if a == "0" else "?;"

    def cmd_RM(self, a):
        if a == "5":
            return f"RM5{self.pwr_raw_now():03d}000;"
        if a in list("12346789"):
            return f"RM{a}000000;"
        return "?;"

    def cmd_BP(self, a):
        if a == "00":
            return f"BP00{self.notch_on:03d};"
        if a == "01":
            return f"BP01{self.notch_freq:03d};"
        if len(a) == 5 and a.isdigit():
            val = int(a[2:])
            if a[:2] == "00" and val in (0, 1):
                self.notch_on = val
                return None
            if a[:2] == "01" and 1 <= val <= 320:
                self.notch_freq = val
                return None
        return "?;"

    def cmd_PC(self, a):
        if a == "":
            return f"PC{self.power:03d};"
        if len(a) == 3 and a.isdigit() and MIN_POWER_W <= int(a) <= MAX_POWER_W:
            self.power = int(a)
            return None
        return "?;"

    def cmd_KS(self, a):
        if a == "":
            return f"KS{self.kspeed:03d};"
        if len(a) == 3 and a.isdigit() and 4 <= int(a) <= 60:
            self.kspeed = int(a)
            return None
        return "?;"

    def cmd_KM(self, a):
        # KMn;  -> legge la memoria n      KMn<testo>;  -> scrive la memoria n
        if not a or a[0] not in "12345":
            return "?;"
        n = int(a[0])
        if len(a) == 1:
            return f"KM{n}{self.kmem[n]};"
        self.kmem[n] = a[1:51]
        log.info("Memoria CW %d = %r", n, self.kmem[n])
        return None

    def cmd_KY(self, a):
        # KY;      -> KY0 = buffer libero, KY1 = sta trasmettendo
        # KY0n;    -> riproduce la memoria messaggio n (1-5);  KY00; -> stop
        if a == "":
            return f"KY{1 if self.keying() else 0};"
        if len(a) == 2 and a[0] == "0" and a[1] in "012345":
            n = int(a[1])
            if n == 0:
                self.cw_until = 0.0
                return None
            txt = self.kmem[n]
            self.cw_msg = n
            self.cw_until = time.monotonic() + cw_duration(txt, self.kspeed)
            log.info("CW: invio memoria %d %r a %d WPM (%.1f s)", n, txt,
                     self.kspeed, self.cw_until - time.monotonic())
            return None
        return "?;"

    def cmd_IF(self, a):
        if a != "":
            return "?;"
        # IF + mem(3) + freq(9) + clar(5) + RXclar + TXclar + mode + VFO/mem
        #    + CTCSS + 00 + shift + ;
        return (f"IF000{self.freq_a:09d}+0000" "00" f"{self.mode[-1]}" "0" "0" "00" "0;")

    def status(self):
        return (f"A={self.freq_a/1e6:.6f} MHz  B={self.freq_b/1e6:.6f} MHz  "
                f"mode={self.d['modes'].get(self.mode, self.mode)}  "
                f"bw={self.d['bws'].get(self.bw, self.bw)}  P={self.power} W  "
                f"{'TX-CW' if self.keying() and not self.tx else 'TX' if self.tx else 'RX'}  notch={'on' if self.notch_on else 'off'}")


# --------------------------------------------------------------------------
# Loop principale sulla pty
# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Emulatore CAT Yaesu FT-710 su pty")
    ap.add_argument("-x", "--xml", default="FT-710.xml", help="file rig definition")
    ap.add_argument("-l", "--link", default="/tmp/ttyFT710",
                    help="symlink alla pty da usare nel software (default %(default)s)")
    ap.add_argument("-p", "--port", default=None,
                    help="invece di creare una pty, apre una tty esistente "
                         "(es. /dev/ttyGS0 gadget USB, o un lato di tty0tty /dev/tnt1)")
    ap.add_argument("-d", "--delay", type=float, default=0.0,
                    help="ritardo simulato della risposta, in ms")
    ap.add_argument("-v", "--verbose", action="store_true", help="logga ogni comando")
    args = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s.%(msecs)03d %(message)s", datefmt="%H:%M:%S")
    rig = Rig(load_rigdef(args.xml))

    if args.port:
        master = os.open(args.port, os.O_RDWR | os.O_NOCTTY)
        tty.setraw(master)
        pts = args.link = args.port
    else:
        master, slave = pty.openpty()
        tty.setraw(slave)  # niente echo / line discipline, come una seriale vera
        # teniamo aperto lo slave: il master non da' EIO se il client si disconnette
        pts = os.ttyname(slave)
        if os.path.lexists(args.link):
            os.remove(args.link)
        os.symlink(pts, args.link)
        atexit.register(lambda: os.path.lexists(args.link) and os.remove(args.link))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    log.info("FT-710 emulato pronto. Porta: %s -> %s  (baud nominale %s, 8N1)",
             args.link, pts, rig.d.get("baud", 38400))
    log.info("Stato iniziale: %s", rig.status())

    buf = b""
    last_status = rig.status()
    last_tick = time.monotonic()
    try:
        while True:
            r, _, _ = select.select([master], [], [], 0.1)
            now = time.monotonic()
            if now - last_tick > 0.2:
                rig.tick_smeter()
                last_tick = now
            if not r:
                st = rig.status()
                if st != last_status:
                    log.info("%s", st)
                    last_status = st
                continue
            try:
                data = os.read(master, 1024)
            except OSError:
                time.sleep(0.1)
                continue
            buf += data
            while b";" in buf:
                raw, buf = buf.split(b";", 1)
                cmd = raw.decode("ascii", "replace").strip("\r\n \x00")
                if not cmd:
                    continue
                reply = rig.handle(cmd)
                log.debug("RX  %s;", cmd)
                if reply is not None:
                    if args.delay:
                        time.sleep(args.delay / 1000.0)
                    os.write(master, reply.encode("ascii"))
                    log.debug("TX  %s", reply)
                st = rig.status()
                if st != last_status:
                    log.info("%s", st)
                    last_status = st
    except KeyboardInterrupt:
        pass
    finally:
        log.info("Uscita.")


if __name__ == "__main__":
    main()
