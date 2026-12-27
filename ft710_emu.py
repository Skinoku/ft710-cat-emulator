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
    ./ft710_emu.py -t                      # schermata fissa (TUI) invece del log
"""
import argparse
import atexit
import collections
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

try:
    import curses
except ImportError:      # serve solo per --tui
    curses = None

log = logging.getLogger("ft710")

MIN_POWER_W = 5      # l'FT-710 non accetta meno di 5 W (modifica se serve)
MAX_POWER_W = 100
TUNE_SECONDS = 3.0   # durata simulata dell'accordo
TUNE_POWER_W = 10    # potenza emessa durante l'accordo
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
        self.tuner = 0           # accordatore: 0 = off, 1 = on
        self.tune_until = 0.0    # istante di fine accordo
        self.tune_code = "2"     # codice P3 con cui e' stato avviato l'accordo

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

    def tuning(self):
        return time.monotonic() < self.tune_until

    def transmitting(self):
        return bool(self.tx) or self.keying() or self.tuning()

    def smeter_now(self):
        return 0 if self.transmitting() else self.smeter

    def pwr_raw_now(self):
        if not self.transmitting():
            return 0
        jitter = random.uniform(0.97, 1.0)
        watts = min(self.power, TUNE_POWER_W) if self.tuning() else self.power
        return min(255, self.watts_to_raw(watts * jitter))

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

    def tune_vfo(self, delta):
        """Sposta il VFO A di delta Hz (manopola); fuori banda non fa nulla."""
        f = self.freq_a + delta
        if self.d["fmin"] <= f <= self.d["fmax"]:
            self.freq_a = f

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
            return f"TX{2 if (self.transmitting() and not self.tx) else self.tx};"
        if a in ("0", "1"):
            self.tx = int(a)
            return None
        return "?;"

    def cmd_AC(self, a):
        # AC;      -> AC00n (n: 0 = off, 1 = on, 2/3 = accordo in corso)
        # AC000;   -> tuner off / stop accordo     AC001; -> tuner on
        # AC002; / AC003;  -> avvia l'accordo (Hamlib usa AC003 per l'FT-710)
        if a == "":
            return f"AC00{self.tune_code if self.tuning() else self.tuner};"
        if a in ("000", "001"):
            self.tuner = int(a[2])
            self.tune_until = 0.0
            return None
        if a in ("002", "003"):
            self.tuner = 1       # a fine accordo il tuner resta inserito
            self.tune_code = a[2]
            self.tune_until = time.monotonic() + TUNE_SECONDS
            log.info("Accordo antenna avviato (%.1f s)", TUNE_SECONDS)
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
                f"{'TX' if self.tx else 'TUNE' if self.tuning() else 'TX-CW' if self.keying() else 'RX'}  "
                f"notch={'on' if self.notch_on else 'off'}"
                f"{'  tuner=on' if self.tuner else ''}")


# --------------------------------------------------------------------------
# Interfaccia a schermo (curses)
# --------------------------------------------------------------------------
class LogBuffer(logging.Handler):
    """Conserva le ultime righe di log per mostrarle nella TUI."""

    def __init__(self, maxlen=500):
        super().__init__()
        self.lines = collections.deque(maxlen=maxlen)

    def emit(self, record):
        self.lines.append((record.levelno, self.format(record)))


class Tui:
    REFRESH = 0.1        # secondi tra due ridisegni
    BAR_WIDTH = 40
    MAX_DIGIT = 7        # cifra piu' alta selezionabile: 10^7 = 10 MHz

    def __init__(self, scr, rig, port, logbuf):
        self.scr, self.rig, self.port, self.logbuf = scr, rig, port, logbuf
        self.commands = self.errors = 0
        self.last = None             # (istante, comando, risposta)
        self.next_draw = 0.0
        self.digit = 3               # cifra del VFO A da variare: passo 10^digit Hz
        scr.nodelay(True)
        self.red = self.green = self.yellow = curses.A_BOLD
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        if curses.has_colors():
            curses.start_color()
            curses.use_default_colors()
            for i, col in enumerate((curses.COLOR_RED, curses.COLOR_GREEN,
                                     curses.COLOR_YELLOW), start=1):
                curses.init_pair(i, col, -1)
            self.red, self.green, self.yellow = (
                curses.color_pair(i) | curses.A_BOLD for i in (1, 2, 3))

    def command(self, cmd, reply):
        self.commands += 1
        self.errors += reply == "?;"
        self.last = (time.monotonic(), cmd, reply)

    def update(self):
        """Gestisce i tasti e ridisegna. Ritorna False se l'utente vuole uscire."""
        while (key := self.scr.getch()) != -1:
            if key in (ord("q"), ord("Q")):
                return False
            if key in (ord("v"), ord("V")):
                verbose = log.getEffectiveLevel() <= logging.DEBUG
                log.setLevel(logging.INFO if verbose else logging.DEBUG)
            elif key in (ord("c"), ord("C")):
                self.logbuf.lines.clear()
            elif key == curses.KEY_UP:
                self.rig.tune_vfo(10 ** self.digit)
            elif key == curses.KEY_DOWN:
                self.rig.tune_vfo(-10 ** self.digit)
            elif key == curses.KEY_LEFT:
                self.digit = min(self.digit + 1, self.MAX_DIGIT)
            elif key == curses.KEY_RIGHT:
                self.digit = max(self.digit - 1, 0)
            self.next_draw = 0.0
        now = time.monotonic()
        if now >= self.next_draw:
            self.next_draw = now + self.REFRESH
            self.draw(now)
        return True

    def put(self, y, x, text, attr=0):
        """addstr che taglia ai bordi e neutralizza i caratteri di controllo."""
        h, w = self.scr.getmaxyx()
        if y >= h or x >= w - 1:
            return
        text = "".join(c if c.isprintable() else "." for c in text)
        try:
            self.scr.addstr(y, x, text[:w - 1 - x], attr)
        except (curses.error, UnicodeEncodeError):
            pass

    def field(self, y, x, label, value, attr=None):
        self.put(y, x, label)
        self.put(y, x + 10, value, curses.A_BOLD if attr is None else attr)

    def bar(self, y, label, raw, color):
        n = round(self.BAR_WIDTH * raw / 255)
        self.put(y, 1, label)
        self.put(y, 11, "[")
        self.put(y, 12, " " * n, color | curses.A_REVERSE)
        self.put(y, 12 + n, "." * (self.BAR_WIDTH - n), curses.A_DIM)
        self.put(y, 12 + self.BAR_WIDTH, f"] {raw:3d}/255")

    def draw(self, now):
        rig, d = self.rig, self.rig.d
        self.scr.erase()
        h, w = self.scr.getmaxyx()

        self.put(0, 0, f" FT-710 CAT  {self.port}".ljust(w), curses.A_REVERSE)

        if rig.tx:
            state, attr = " TX ", self.red | curses.A_REVERSE
        elif rig.tuning():
            state, attr = " TUNE ", self.red | curses.A_REVERSE
        elif rig.keying():
            state, attr = " TX-CW ", self.red | curses.A_REVERSE
        else:
            state, attr = " RX ", self.green | curses.A_REVERSE
        freq = f"{rig.freq_a / 1e6:10.6f} MHz"
        self.field(2, 1, "VFO A", freq)
        col = 9 - self.digit - (self.digit >= 6)     # salta il punto decimale
        self.put(2, 11 + col, freq[col], curses.A_BOLD | curses.A_REVERSE)
        self.field(3, 1, "VFO B", f"{rig.freq_b / 1e6:10.6f} MHz")
        self.put(2, 38, state, attr)
        if rig.keying():
            self.put(3, 38, f"memoria {rig.cw_msg}, ancora {rig.cw_until - now:.1f} s",
                     self.yellow)

        self.field(5, 1, "Modo", d["modes"].get(rig.mode, rig.mode))
        self.field(5, 38, "Banda", d["bws"].get(rig.bw, rig.bw) + " Hz")
        self.field(6, 1, "Potenza", f"{rig.power} W")
        self.field(6, 38, "Notch", ("on" if rig.notch_on else "off")
                   + f"  {rig.notch_freq * 10} Hz")
        self.field(7, 1, "Keyer", f"{rig.kspeed} WPM")
        self.field(7, 38, "AI", "on" if rig.ai else "off")
        self.field(8, 1, "Tuner", "accordo..." if rig.tuning() else "on" if rig.tuner else "off")

        self.bar(10, "S-meter", rig.smeter_now(), self.green)
        self.bar(11, "Potenza", rig.pwr_raw_now(), self.red)

        y = 13
        for n, text in rig.kmem.items():
            if text:
                self.field(y, 1, f"CW mem {n}", text)
                y += 1
        if y > 13:
            y += 1

        self.field(y, 1, "Comandi", str(self.commands))
        self.field(y, 38, "Errori", str(self.errors),
                   self.red if self.errors else curses.A_BOLD)
        if self.last:
            t, cmd, reply = self.last
            self.field(y + 1, 1, "Ultimo", f"{cmd};  ->  {reply or '(nessuna risposta)'}"
                       f"  ({now - t:.0f} s fa)", self.red if reply == "?;" else curses.A_BOLD)

        y += 3
        verbose = log.getEffectiveLevel() <= logging.DEBUG
        self.put(y, 0, f"-- Log ({'tutti i comandi' if verbose else 'solo eventi'}) ".ljust(w, "-"),
                 curses.A_DIM)
        rows = h - y - 2
        if rows > 0:
            for i, (level, line) in enumerate(list(self.logbuf.lines)[-rows:], start=1):
                self.put(y + i, 1, line, self.yellow if level >= logging.WARNING else 0)
        self.put(h - 1, 0, " q esci  v log comandi si/no  c pulisci log  su/giu' sintonia  sin/des passo ".ljust(w),
                 curses.A_REVERSE)
        self.scr.refresh()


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
    ap.add_argument("-t", "--tui", action="store_true",
                    help="mostra lo stato della radio in una schermata fissa")
    args = ap.parse_args()
    if args.tui and not (sys.stdin.isatty() and sys.stdout.isatty()):
        ap.error("--tui richiede un terminale interattivo")
    if args.tui and curses is None:
        ap.error("--tui richiede il modulo curses, assente in questo Python")

    logbuf = LogBuffer() if args.tui else None
    logging.basicConfig(handlers=[logbuf] if logbuf else None,
                        level=logging.DEBUG if args.verbose else logging.INFO,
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
    if args.tui:
        port = args.link if args.link == pts else f"{args.link} -> {pts}"
        curses.wrapper(lambda scr: serve(rig, master, args.delay,
                                         Tui(scr, rig, port, logbuf)))
    else:
        log.info("Stato iniziale: %s", rig.status())
        serve(rig, master, args.delay)


def serve(rig, master, delay, ui=None):
    """Risponde ai comandi CAT; con ui aggiorna la schermata invece di loggare lo stato."""
    buf = b""
    last_status = rig.status()
    last_tick = time.monotonic()
    notify_freq = False      # notifica AI del VFO A ancora da inviare
    try:
        while True:
            r, _, _ = select.select([master, sys.stdin] if ui else [master], [], [], 0.1)
            now = time.monotonic()
            if now - last_tick > 0.2:
                rig.tick_smeter()
                last_tick = now
            if ui:
                freq = rig.freq_a
                if not ui.update():
                    break
                # con AI attivo la radio notifica da sola i cambi fatti dal pannello;
                # se la porta non e' scrivibile si riprova al giro dopo, per non bloccarsi
                notify_freq = bool(rig.ai) and (notify_freq or rig.freq_a != freq)
                if notify_freq and select.select([], [master], [], 0)[1]:
                    msg = rig.cmd_FA("")
                    os.write(master, msg.encode("ascii"))
                    notify_freq = False
                    log.debug("TX  %s (AI)", msg)
            if master not in r:
                st = rig.status()
                if st != last_status and not ui:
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
                    if delay:
                        time.sleep(delay / 1000.0)
                    os.write(master, reply.encode("ascii"))
                    log.debug("TX  %s", reply)
                if ui:
                    ui.command(cmd, reply)
                st = rig.status()
                if st != last_status and not ui:
                    log.info("%s", st)
                    last_status = st
    except KeyboardInterrupt:
        pass
    finally:
        log.info("Uscita.")


if __name__ == "__main__":
    main()
