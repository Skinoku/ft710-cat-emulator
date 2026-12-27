# ft710-cat-emulator

A small Python emulator of the **Yaesu FT-710** CAT interface, exposed over a virtual serial port.
Use it to test ham radio software (loggers, digital-mode programs, web apps using Web Serial, ...)
when you don't have a real radio at hand.

The emulator answers CAT commands the way the radio does, keeps an internal state
(frequency, mode, power, PTT, CW keyer, ...) and logs everything it receives and sends.

- Pure Python 3, no external dependencies
- Reads modes, bandwidths, frequency limits and power-meter table from an fldigi-style rig definition file (optional)
- Works with a pty, a USB gadget (`dummy_hcd`) or a `tty0tty` null-modem pair

## Quick start

```bash
python3 ft710_emu.py -x FT-710.xml -v
```

This creates a pseudo-terminal and a stable symlink, `/tmp/ttyFT710`. Point your software to that
port (baud rate and handshake lines are irrelevant on a pty).

Options:

| Option | Description |
|---|---|
| `-x, --xml FILE` | rig definition file (default `FT-710.xml`; built-in defaults are used if missing) |
| `-l, --link PATH` | symlink to the pty (default `/tmp/ttyFT710`) |
| `-p, --port DEV` | open an existing tty instead of creating a pty (e.g. `/dev/ttyGS0`, `/dev/tnt1`) |
| `-d, --delay MS` | simulated reply latency in milliseconds |
| `-v, --verbose` | log every command and reply |
| `-t, --tui` | show the radio state on a fixed full-screen display instead of scrolling log lines |

### Full-screen display

```bash
python3 ft710_emu.py -t
```

Shows VFOs, RX/TX state, mode, bandwidth, power, meters, CW memories, the last CAT command and
a short log, updated in place. Keys: `q` quit, `v` toggle logging of every command, `c` clear the log.

The arrow keys work as the VFO A tuning knob: left/right select the digit (highlighted) to change,
from 1 Hz to 10 MHz, up/down tune by that step. With auto-information on (`AI1;`) each change is
also sent to the application as `FAnnnnnnnnn;`.

## Virtual serial port options

### 1. pty (default)

Simplest option. Works with most native applications (Hamlib, fldigi, ...).

### 2. USB gadget (`dummy_hcd` + `g_serial`)

Needed by **Chrome / Web Serial**, which only lists ports registered by the kernel through udev
(pseudo-terminals are not listed). The kernel creates a real USB CDC-ACM device:

```bash
sudo modprobe dummy_hcd
sudo modprobe g_serial
python3 ft710_emu.py -p /dev/ttyGS0 -v
```

The emulator uses `/dev/ttyGS0`; the application (or the browser) uses `/dev/ttyACM0`.
On Ubuntu you may need the `linux-modules-extra-$(uname -r)` package.
If Chrome is installed as a snap/flatpak, device access may be restricted by the sandbox.

### 3. tty0tty

```bash
sudo modprobe tty0tty && sudo chmod 666 /dev/tnt*
python3 ft710_emu.py -p /dev/tnt1 -v   # application on /dev/tnt0
```

## Supported commands

As on the real radio, set commands are silent; read commands reply. Unknown commands or
out-of-range values get `?;`.

| Command | Description |
|---|---|
| `FA` / `FB` | VFO A / B frequency (read/set) |
| `MD0` | operating mode |
| `SH0` | IF bandwidth (both `SH0nn;` and the `SH00nn;` form used in the fldigi XML are accepted) |
| `TX` | PTT: `TX1;` on, `TX0;` off, `TX;` read (`TX2;` while the CW keyer is sending) |
| `AC` | antenna tuner: `AC000;` off/stop, `AC001;` on, `AC002;` or `AC003;` start tuning (3 s simulated carrier, then tuner on), `AC;` read. ATAS control is not supported |
| `PC` | RF power in watts (5-100) |
| `SM0` | S-meter (fluctuates in RX, 0 in TX) |
| `RM5` | power meter (follows `PC` while transmitting) |
| `BP00` / `BP01` | notch on/off and frequency |
| `KS` | keyer speed (4-60 WPM) |
| `KMn` | CW message memory `n` (1-5), read/write |
| `KY` | `KY0n;` plays memory `n` (duration computed from text and keyer speed), `KY00;` stops, `KY;` reads busy state |
| `IF`, `ID`, `PS`, `AI` | information, rig ID (`ID0800;`), power status, auto-information |

To add a command, write a method `cmd_XX(self, arg)` in the `Rig` class: it receives the argument
(the text between the two-letter command and `;`) and returns the reply string, `None` for no reply,
or `"?;"` for an error.

## Limitations

- Reply formats were written from the CAT manual as remembered, not verified against a real FT-710.
  Some details may differ, in particular: `KY;` read, `TX2;` during CW keying, `KMn;` padding,
  the `AC;` and `TX;` replies while tuning,
  the minimum power accepted by `PC`.
- CAT timeouts, baud rates and VFO split/memory operation are not simulated.
- No audio, no real RF behaviour: measurements are simulated.

## Rig definition file

`FT-710.xml` is the rig definition distributed with [fldigi](http://www.w1hkj.com/) and is not
included in this repository. Copy it from your fldigi installation if you want the emulator to
follow it; otherwise the built-in defaults (identical modes and bandwidths) are used.

## License

GNU General Public License v3.0
