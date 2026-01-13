#!/usr/bin/env python3
import PCF8591
import time
import subprocess
import sys
from pathlib import Path
import termios
import tty
import select

# =========================
# CONFIG (Startwerte)
# =========================
SOUNDFONT = "/usr/share/sounds/sf2/FluidR3_GM.sf2"
AUDIO_DRIVER = "pulseaudio"   # alternative: "alsa"
GAIN = 0.5

# ADC
I2C_ADDR = 0x48
CH0 = 0x40

SCALES = {
    "chromatic":         list(range(12)),
    "major":             [0, 2, 4, 5, 7, 9, 11],
    "minor":             [0, 2, 3, 5, 7, 8, 10],
    "major_pentatonic":  [0, 2, 4, 7, 9],
    "minor_pentatonic":  [0, 3, 5, 7, 10],
}

# Start-Mode
SCALE_NAME = "minor_pentatonic"
BASE_NOTE = 48     # C3
OCTAVES = 2
DRONE = True
VELOCITY = 85

# Musikalisches Timing / Stabilität
BEAT_HZ = 3.0          # Notenwechsel maximal in diesem Raster
STABLE_TICKS = 2       # Pitch muss über N Ticks stabil sein
MIN_SEMITONE_JUMP = 1  # minimaler Sprung (in MIDI-Noten), sonst ignore

# Signal-Stabilisierung
SMOOTH = 24
DEADZONE = 3

# Instrument
PROGRAM = 73           # Flute
FS_CH = 0

# =========================
# Helpers
# =========================
def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x

def fs_send(fs, cmd: str):
    fs.stdin.write(cmd + "\n")
    fs.stdin.flush()

def start_fluidsynth():
    if not Path(SOUNDFONT).exists():
        print(f"❌ SoundFont fehlt: {SOUNDFONT}")
        print("Install: sudo apt install -y fluid-soundfont-gm")
        sys.exit(1)

    fs = subprocess.Popen(
        ["fluidsynth", "-a", AUDIO_DRIVER, SOUNDFONT],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    time.sleep(0.5)
    fs_send(fs, f"gain {GAIN}")
    fs_send(fs, f"prog {FS_CH} {PROGRAM}")
    return fs

def adc_to_scale_note(adc_0_255: int, scale_name: str, base_note: int, octaves: int) -> int:
    scale = SCALES[scale_name]
    steps_per_oct = len(scale)
    total_steps = steps_per_oct * octaves
    pos = (clamp(adc_0_255, 0, 255) / 255.0) * (total_steps - 1)
    idx = int(round(clamp(pos, 0, total_steps - 1)))
    octv = idx // steps_per_oct
    deg  = idx % steps_per_oct
    return base_note + 12 * octv + scale[deg]

# ---------- Non-blocking key input ----------
class RawKeyReader:
    def __init__(self):
        self.fd = sys.stdin.fileno()
        self.old = termios.tcgetattr(self.fd)

    def __enter__(self):
        tty.setcbreak(self.fd)  # raw-ish, but still allows Ctrl+C
        return self

    def __exit__(self, exc_type, exc, tb):
        termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)

    def read_key(self):
        # returns one char or None
        r, _, _ = select.select([sys.stdin], [], [], 0)
        if r:
            return sys.stdin.read(1)
        return None

def print_status():
    print(
        f"\rScale={SCALE_NAME:16s} | Drone={'ON ' if DRONE else 'OFF'} | "
        f"BeatHz={BEAT_HZ:4.1f} | Stable={STABLE_TICKS} | Oct={OCTAVES} | Prog={PROGRAM:3d}    ",
        end="",
        flush=True,
    )

def main():
    global SCALE_NAME, OCTAVES, DRONE, BEAT_HZ, PROGRAM

    if SCALE_NAME not in SCALES:
        raise SystemExit(f"Unknown SCALE_NAME='{SCALE_NAME}'")

    adc = PCF8591
    fs = start_fluidsynth()

    # Proof tone
    fs_send(fs, f"noteon {FS_CH} 60 90")
    time.sleep(0.12)
    fs_send(fs, f"noteoff {FS_CH} 60")

    print("\nHotkeys: 1 chrom | 2 major | 3 minor | 4 majPent | 5 minPent | d drone | [/] beat | -/+ oct | p/P program | q quit")
    print_status()

    buf = []
    last_stable_adc = None

    current_note = None
    candidate_note = None
    stable_count = 0

    next_tick = time.time()
    tick_dt = 1.0 / BEAT_HZ

    with RawKeyReader() as keys:
        try:
            while True:
                # --- keys ---
                k = keys.read_key()
                if k:
                    if k == "q":
                        break
                    elif k == "d":
                        DRONE = not DRONE
                    elif k == "1":
                        SCALE_NAME = "chromatic"
                    elif k == "2":
                        SCALE_NAME = "major"
                    elif k == "3":
                        SCALE_NAME = "minor"
                    elif k == "4":
                        SCALE_NAME = "major_pentatonic"
                    elif k == "5":
                        SCALE_NAME = "minor_pentatonic"
                    elif k == "[":
                        BEAT_HZ = max(0.5, BEAT_HZ - 0.5)
                    elif k == "]":
                        BEAT_HZ = min(12.0, BEAT_HZ + 0.5)
                    elif k == "-":
                        OCTAVES = max(1, OCTAVES - 1)
                    elif k == "+" or k == "=":
                        OCTAVES = min(5, OCTAVES + 1)
                    elif k == "p":
                        PROGRAM = (PROGRAM + 1) % 128
                        fs_send(fs, f"prog {FS_CH} {PROGRAM}")
                    elif k == "P":
                        PROGRAM = (PROGRAM - 1) % 128
                        fs_send(fs, f"prog {FS_CH} {PROGRAM}")

                    # Update tick_dt immediately when BEAT_HZ changes
                    tick_dt = 1.0 / BEAT_HZ
                    print_status()

                # --- ADC read ---
                v = adc.readADCvalue(I2C_ADDR, CH0)  # 0..255

                # smoothing
                buf.append(v)
                if len(buf) > SMOOTH:
                    buf.pop(0)
                v_s = int(sum(buf) / len(buf))

                # deadzone
                if last_stable_adc is None:
                    last_stable_adc = v_s
                if abs(v_s - last_stable_adc) >= DEADZONE:
                    last_stable_adc = v_s

                now = time.time()
                if now >= next_tick:
                    next_tick += tick_dt

                    new_note = adc_to_scale_note(last_stable_adc, SCALE_NAME, BASE_NOTE, OCTAVES)

                    # stability logic
                    if candidate_note == new_note:
                        stable_count += 1
                    else:
                        candidate_note = new_note
                        stable_count = 1

                    if stable_count >= STABLE_TICKS:
                        if current_note is None:
                            fs_send(fs, f"noteon {FS_CH} {candidate_note} {VELOCITY}")
                            current_note = candidate_note
                        else:
                            if abs(candidate_note - current_note) >= MIN_SEMITONE_JUMP:
                                # Drone: legato switch, Non-drone: retrigger still on beat
                                fs_send(fs, f"noteoff {FS_CH} {current_note}")
                                fs_send(fs, f"noteon {FS_CH} {candidate_note} {VELOCITY}")
                                current_note = candidate_note

                time.sleep(0.003)

        except KeyboardInterrupt:
            pass
        finally:
            try:
                if current_note is not None:
                    fs_send(fs, f"noteoff {FS_CH} {current_note}")
            except Exception:
                pass
            try:
                fs.terminate()
            except Exception:
                pass
            print("\n🛑 Stop")

if __name__ == "__main__":
    main()
