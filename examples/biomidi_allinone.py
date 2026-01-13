#!/usr/bin/env python3
import PCF8591
import time
import subprocess
import sys
from pathlib import Path

# =========================
# CONFIG
# =========================
SOUNDFONT = "/usr/share/sounds/sf2/FluidR3_GM.sf2"
AUDIO_DRIVER = "pulseaudio"   # alternative: "alsa"
GAIN = 0.5                    # 0.0 .. 5.0 (vorsichtig)

# ADC
I2C_ADDR = 0x48
CH0 = 0x40

# musikalisches Mapping
SCALE = [0, 3, 5, 7, 10]   # minor pentatonic
BASE_NOTE = 48             # C3
OCTAVES = 3

# Spielverhalten
VELOCITY = 90              # 1..127
EVENT_RATE = 0.05          # Sekunden zwischen Note-Updates
NOTE_HOLD = 0.20           # Sekunden bis NoteOff (gegen Hänger)
SMOOTH = 12                # Moving Average Fenster
DEADZONE = 2               # minimales ADC-Delta (0..255)

# Optional: Instrument wählen (GM Program 0..127). 0=Piano
PROGRAM = 0                # setz z.B. 40=Violin, 24=Guitar, 73=Flute

# =========================
# helpers
# =========================
def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x

def adc_to_note(v_0_255: int) -> int:
    steps_per_oct = len(SCALE)
    total_steps = steps_per_oct * OCTAVES
    pos = (v_0_255 / 255.0) * (total_steps - 1)
    idx = int(round(clamp(pos, 0, total_steps - 1)))
    octv = idx // steps_per_oct
    deg = idx % steps_per_oct
    return BASE_NOTE + 12 * octv + SCALE[deg]

def fs_send(fs, cmd: str):
    # FluidSynth shell command + newline
    fs.stdin.write(cmd + "\n")
    fs.stdin.flush()

def start_fluidsynth():
    if not Path(SOUNDFONT).exists():
        print(f"❌ SoundFont fehlt: {SOUNDFONT}")
        print("Install: sudo apt install -y fluid-soundfont-gm")
        sys.exit(1)

    # WICHTIG: KEIN "-i" (wir brauchen die Shell!)
    # "-m alsa_seq" ist egal, weil wir keine MIDI-Ports benutzen.
    cmd = ["fluidsynth", "-a", AUDIO_DRIVER, SOUNDFONT]

    fs = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    # kurz warten, dann initialisieren
    time.sleep(0.5)
    fs_send(fs, f"gain {GAIN}")
    fs_send(fs, f"prog 0 {PROGRAM}")   # channel 0, program
    return fs

# =========================
# main
# =========================
def main():
    adc = PCF8591

    fs = start_fluidsynth()
    print("✅ FluidSynth läuft (direkt gesteuert).")
    print("🎶 BioSynth läuft – Ctrl+C zum Beenden")

    buf = []
    last_stable = None

    current_note = None
    note_on_t = 0.0
    last_event = 0.0

    try:
        while True:
            v = adc.readADCvalue(I2C_ADDR, CH0)  # 0..255

            # smoothing
            buf.append(v)
            if len(buf) > SMOOTH:
                buf.pop(0)
            v_s = int(sum(buf) / len(buf))

            # deadzone against jitter
            if last_stable is None:
                last_stable = v_s
            if abs(v_s - last_stable) >= DEADZONE:
                last_stable = v_s

            now = time.time()

            # note update rate limit
            if now - last_event >= EVENT_RATE:
                new_note = adc_to_note(last_stable)

                if new_note != current_note:
                    if current_note is not None:
                        fs_send(fs, f"noteoff 0 {current_note}")
                    fs_send(fs, f"noteon 0 {new_note} {VELOCITY}")
                    current_note = new_note
                    note_on_t = now

                last_event = now

            # auto note-off (avoid stuck notes)
            if current_note is not None and (now - note_on_t) >= NOTE_HOLD:
                fs_send(fs, f"noteoff 0 {current_note}")
                current_note = None

            time.sleep(0.01)

    except KeyboardInterrupt:
        pass
    finally:
        try:
            if current_note is not None:
                fs_send(fs, f"noteoff 0 {current_note}")
        except Exception:
            pass
        try:
            fs.terminate()
        except Exception:
            pass
        print("\n🛑 Stop")

if __name__ == "__main__":
    main()
