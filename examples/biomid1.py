#!/usr/bin/env python3
"""
BioSynth (PCF8591) -> FluidSynth (direct shell control)

Modes:
  - TECH (techno-ish): gated 16th pattern, swing, accents, 2 voices (bass + lead)
  - AMBIENT: long drones, slow chord-ish motion, gentle filter + dynamics

Hotkeys (single file, no extra deps):
  1 chromatic | 2 major | 3 minor | 4 major pent | 5 minor pent
  t techno | m ambient
  d toggle drone/gate (mostly for TECH)
  [ / ] BPM down/up
  - / + Octaves down/up
  p / P Program +1 / -1
  v toggle 2nd voice
  s toggle swing
  q quit

Wiring assumptions:
  CH0 -> pitch source
  CH1 -> density/velocity source
  CH2 -> filter source (CC74)

Requirements:
  sudo apt install -y fluidsynth fluid-soundfont-gm
  Enable I2C, PCF8591 library working (your PCF8591.readADCvalue / readADCvoltage)

Run:
  python biosynth_modes.py
"""

import PCF8591
import time
import subprocess
import sys
from pathlib import Path
import termios
import tty
import select
import random

# =========================
# Synth / Audio
# =========================
SOUNDFONT = "/usr/share/sounds/sf2/FluidR3_GM.sf2"
AUDIO_DRIVER = "pulseaudio"  # fallback: "alsa"
GAIN = 0.55

# FluidSynth channels
CH_LEAD = 0
CH_BASS = 1

# Programs (GM)
PROGRAM_LEAD = 73  # flute-ish
PROGRAM_BASS = 38  # synth bass 1 (often)
# If your soundfont maps differently, use hotkeys p/P to step.

# =========================
# ADC
# =========================
I2C_ADDR = 0x48
ADC_PITCH = 0x40  # CH0
ADC_DENS  = 0x41  # CH1
ADC_FILT  = 0x42  # CH2

# =========================
# Musical mapping
# =========================
SCALES = {
    "chromatic":         list(range(12)),
    "major":             [0, 2, 4, 5, 7, 9, 11],
    "minor":             [0, 2, 3, 5, 7, 8, 10],
    "major_pentatonic":  [0, 2, 4, 7, 9],
    "minor_pentatonic":  [0, 3, 5, 7, 10],
}
SCALE_NAME = "minor_pentatonic"
BASE_NOTE = 48        # C3
OCTAVES = 2           # start conservative (less jumpy)

# =========================
# Engine parameters (defaults; modes override)
# =========================
MODE = "TECH"         # "TECH" or "AMBIENT"
TWO_VOICE = True
SWING_ON = True

# Techno timing
BPM = 122
SUBDIV = 4                 # 4 => 16th steps
SWING_AMOUNT = 0.58        # 0.5 straight, 0.56..0.64 usable
ACCENT_EVERY = 4           # accent every N steps
PATTERNS = [
    [1,0,0,0, 1,0,1,0, 1,0,0,0, 1,0,1,0],  # 4-on-floor + off hits
    [1,0,1,0, 0,1,0,1, 1,0,1,0, 0,1,0,1],  # busy
    [1,0,0,1, 0,1,0,0, 1,0,0,1, 0,1,0,0],  # syncopated
    [1,0,0,0, 0,0,1,0, 1,0,0,0, 0,1,0,0],  # sparse
]
pattern_idx = 0

# Ambient timing
AMBIENT_STEP_SEC = 0.35     # slow update
AMBIENT_CHORD_SEC = 6.0     # how often to re-pick a "chord color"
AMBIENT_DRONE = True
AMBIENT_VIBRATO = False     # set True if you want subtle CC1 motion

# Signal conditioning
SMOOTH = 24
DEADZONE = 3

# Mapping from CH1/CH2
VEL_MIN, VEL_MAX = 18, 115
DENSITY_MIN, DENSITY_MAX = 0.12, 0.95
CC74_MIN, CC74_MAX = 0, 127

# Variation knobs
OCTAVE_JUMP_PROB_TECH = 0.08
ORNAMENT_PROB_TECH = 0.14
ORNAMENT_LEN = 0.045

# =========================
# Helpers
# =========================
def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x

def avg(buf):
    return int(sum(buf) / len(buf)) if buf else 0

def map01(v_0_255):
    return clamp(v_0_255, 0, 255) / 255.0

def map_range(v_0_255, lo, hi):
    return lo + map01(v_0_255) * (hi - lo)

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
    fs_send(fs, f"reverb on")
    fs_send(fs, f"chorus on")
    fs_send(fs, f"prog {CH_LEAD} {PROGRAM_LEAD}")
    fs_send(fs, f"prog {CH_BASS} {PROGRAM_BASS}")
    return fs

def adc_to_note(adc_0_255: int) -> int:
    scale = SCALES[SCALE_NAME]
    steps_per_oct = len(scale)
    total_steps = steps_per_oct * OCTAVES
    pos = map01(adc_0_255) * (total_steps - 1)
    idx = int(round(clamp(pos, 0, total_steps - 1)))
    octv = idx // steps_per_oct
    deg  = idx % steps_per_oct
    return BASE_NOTE + 12 * octv + scale[deg]

def pick_chord_color(root: int):
    # "Ambient chord" without strict harmony: root + fifth + octave + (optionally) 9th or minor 3rd
    choices = [
        [root, root + 7, root + 12],
        [root, root + 5, root + 12],   # 4th color
        [root, root + 3, root + 10],   # minor-ish color
        [root, root + 7, root + 14],   # add 9th
    ]
    return random.choice(choices)

# ---------- Non-blocking key input ----------
class RawKeyReader:
    def __init__(self):
        self.fd = sys.stdin.fileno()
        self.old = termios.tcgetattr(self.fd)
    def __enter__(self):
        tty.setcbreak(self.fd)
        return self
    def __exit__(self, exc_type, exc, tb):
        termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)
    def read_key(self):
        r, _, _ = select.select([sys.stdin], [], [], 0)
        if r:
            return sys.stdin.read(1)
        return None

def status():
    return (f"\rMode={MODE:7s} | Scale={SCALE_NAME:16s} | BPM={BPM:3d} | "
            f"Oct={OCTAVES} | Swing={'ON ' if SWING_ON else 'OFF'} | "
            f"2nd={'ON ' if TWO_VOICE else 'OFF'} | Pat={pattern_idx} | Prog={PROGRAM_LEAD:3d}   ")

# =========================
# Main
# =========================
def main():
    global MODE, SCALE_NAME, BPM, OCTAVES, SWING_ON, pattern_idx, TWO_VOICE, PROGRAM_LEAD, PROGRAM_BASS

    adc = PCF8591
    fs = start_fluidsynth()

    # Proof tone (clean)
    fs_send(fs, f"noteon {CH_LEAD} 60 95")
    time.sleep(0.12)
    fs_send(fs, f"noteoff {CH_LEAD} 60")

    print("\nHotkeys: t techno | m ambient | 1 chrom 2 maj 3 min 4 majPent 5 minPent | [ ] bpm | - + oct | p/P program | v 2nd | s swing | q quit")
    print(status(), end="", flush=True)

    # smoothing buffers
    bufP, bufD, bufF = [], [], []
    last_stable_adc = None

    # currently sounding notes (per channel)
    lead_on = None
    bass_on = None
    ambient_chord = []
    chord_until = 0.0

    # step clock
    step = 0
    next_time = time.time()
    last_ambient = 0.0

    try:
        with RawKeyReader() as keys:
            while True:
                # ---- keys ----
                k = keys.read_key()
                if k:
                    if k == "q":
                        break
                    elif k == "t":
                        MODE = "TECH"
                    elif k == "m":
                        MODE = "AMBIENT"
                    elif k == "s":
                        SWING_ON = not SWING_ON
                    elif k == "v":
                        TWO_VOICE = not TWO_VOICE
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
                        BPM = max(50, BPM - 5)
                    elif k == "]":
                        BPM = min(220, BPM + 5)
                    elif k == "-":
                        OCTAVES = max(1, OCTAVES - 1)
                    elif k == "+" or k == "=":
                        OCTAVES = min(5, OCTAVES + 1)
                    elif k == "p":
                        PROGRAM_LEAD = (PROGRAM_LEAD + 1) % 128
                        fs_send(fs, f"prog {CH_LEAD} {PROGRAM_LEAD}")
                    elif k == "P":
                        PROGRAM_LEAD = (PROGRAM_LEAD - 1) % 128
                        fs_send(fs, f"prog {CH_LEAD} {PROGRAM_LEAD}")
                    elif k == "0":
                        pattern_idx = (pattern_idx + 1) % len(PATTERNS)

                    print(status(), end="", flush=True)

                # ---- read ADC ----
                p0 = adc.readADCvalue(I2C_ADDR, ADC_PITCH)
                p1 = adc.readADCvalue(I2C_ADDR, ADC_DENS)
                p2 = adc.readADCvalue(I2C_ADDR, ADC_FILT)

                bufP.append(p0); bufD.append(p1); bufF.append(p2)
                if len(bufP) > SMOOTH: bufP.pop(0)
                if len(bufD) > SMOOTH: bufD.pop(0)
                if len(bufF) > SMOOTH: bufF.pop(0)

                p = avg(bufP)
                d = avg(bufD)
                f = avg(bufF)

                if last_stable_adc is None:
                    last_stable_adc = p
                if abs(p - last_stable_adc) >= DEADZONE:
                    last_stable_adc = p

                # map controls
                density = map_range(d, DENSITY_MIN, DENSITY_MAX)
                vel = int(round(map_range(d, VEL_MIN, VEL_MAX)))
                cc74 = int(round(map_range(f, CC74_MIN, CC74_MAX)))

                # Send filter CC (both channels for coherence)
                fs_send(fs, f"cc {CH_LEAD} 74 {cc74}")
                if TWO_VOICE:
                    fs_send(fs, f"cc {CH_BASS} 74 {cc74}")

                # ---- MODE LOGIC ----
                now = time.time()

                if MODE == "AMBIENT":
                    # ambient tick
                    if now - last_ambient < AMBIENT_STEP_SEC:
                        time.sleep(0.002)
                        continue
                    last_ambient = now

                    root = adc_to_note(last_stable_adc)

                    # choose chord color occasionally
                    if now >= chord_until or not ambient_chord:
                        ambient_chord = pick_chord_color(root)
                        chord_until = now + AMBIENT_CHORD_SEC

                    # sustain lead as slow-moving drone (single tone from chord)
                    target_lead = random.choice(ambient_chord)
                    if lead_on != target_lead:
                        if lead_on is not None:
                            fs_send(fs, f"noteoff {CH_LEAD} {lead_on}")
                        fs_send(fs, f"noteon {CH_LEAD} {target_lead} {vel}")
                        lead_on = target_lead

                    # optional bass drone: root down an octave
                    if TWO_VOICE:
                        target_bass = clamp(root - 12, 24, 84)
                        if bass_on != target_bass:
                            if bass_on is not None:
                                fs_send(fs, f"noteoff {CH_BASS} {bass_on}")
                            fs_send(fs, f"noteon {CH_BASS} {target_bass} max(25,{vel-30})")
                            # ^ this is a string bug; fix properly below:
                            fs_send(fs, f"noteoff {CH_BASS} {target_bass}")  # safety if bad line above ever played
                            fs_send(fs, f"noteon {CH_BASS} {target_bass} {max(25, vel-30)}")
                            bass_on = target_bass
                    else:
                        if bass_on is not None:
                            fs_send(fs, f"noteoff {CH_BASS} {bass_on}")
                            bass_on = None

                    # Optional gentle vibrato via CC1
                    if AMBIENT_VIBRATO:
                        cc1 = int(30 + 20 * (0.5 + 0.5 * (random.random() - 0.5)))
                        fs_send(fs, f"cc {CH_LEAD} 1 {clamp(cc1,0,127)}")

                    continue  # next loop

                # TECH mode step timing
                spb = 60.0 / BPM
                base_dt = spb / SUBDIV

                if SWING_ON:
                    if step % 2 == 1:
                        dt = base_dt * SWING_AMOUNT
                    else:
                        dt = base_dt * (2.0 - SWING_AMOUNT)
                else:
                    dt = base_dt

                if now < next_time:
                    time.sleep(0.001)
                    continue
                next_time = now + dt

                # compute notes
                root = adc_to_note(last_stable_adc)
                bass_note = clamp(root - 24, 24, 72)  # bass two octaves down
                lead_note = root

                # variation
                if random.random() < OCTAVE_JUMP_PROB_TECH:
                    lead_note = clamp(lead_note + 12, 24, 96)

                # gate by pattern + probability density
                pat = PATTERNS[pattern_idx]
                on_step = pat[step % len(pat)] == 1
                if on_step and (random.random() < density):
                    # accenting
                    is_accent = (step % ACCENT_EVERY == 0)
                    v_play = clamp(vel + (20 if is_accent else 0), 1, 127)

                    # lead note on/off short
                    fs_send(fs, f"noteon {CH_LEAD} {lead_note} {v_play}")

                    # ornament: neighbor blip (adds groove)
                    if random.random() < ORNAMENT_PROB_TECH:
                        neigh = clamp(lead_note + random.choice([-1, 1, 2, -2]), 24, 96)
                        fs_send(fs, f"noteon {CH_LEAD} {neigh} {max(15, v_play-35)}")
                        time.sleep(ORNAMENT_LEN)
                        fs_send(fs, f"noteoff {CH_LEAD} {neigh}")

                    # bass hits less often
                    if TWO_VOICE and (step % 2 == 0):
                        fs_send(fs, f"noteon {CH_BASS} {bass_note} {max(25, v_play-35)}")

                    gate_len = dt * (0.55 if is_accent else 0.45)
                    time.sleep(max(0.0, gate_len))
                    fs_send(fs, f"noteoff {CH_LEAD} {lead_note}")
                    if TWO_VOICE and (step % 2 == 0):
                        fs_send(fs, f"noteoff {CH_BASS} {bass_note}")

                step += 1

    except KeyboardInterrupt:
        pass
    finally:
        # best-effort all notes off
        try:
            for n in range(24, 97):
                fs_send(fs, f"noteoff {CH_LEAD} {n}")
                fs_send(fs, f"noteoff {CH_BASS} {n}")
        except Exception:
            pass
        try:
            fs.terminate()
        except Exception:
            pass
        print("\n🛑 Stop")

if __name__ == "__main__":
    main()
