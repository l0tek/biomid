#!/usr/bin/env python3
"""
BioSynth multitrack:
PCF8591 -> Live FluidSynth + Multi-track MIDI recording

Tracks:
  - Lead (ch 0)
  - Bass (ch 1)
  - Pad  (ch 2)
  - Drums (ch 9)
  - Automation (meta/cc mirror, kept on separate MIDI track for clarity)

Hotkeys:
  t techno | m ambient
  1 chrom | 2 major | 3 minor | 4 majPent | 5 minPent
  [ ] BPM down/up
  - + Octaves down/up
  p/P Lead program +1/-1
  b/B Bass program +1/-1
  k/K Pad program +1/-1
  s swing on/off
  v bass on/off
  d drums on/off
  0 next pattern
  q quit (saves MIDI)

ADC:
  CH0 pitch
  CH1 density/velocity
  CH2 filter (CC74)
"""

import PCF8591
import time
import subprocess
import sys
from pathlib import Path
import termios, tty, select
import random

import mido
from mido import Message, MidiFile, MidiTrack, MetaMessage

# =========================
# Synth / Audio
# =========================
SOUNDFONT = "/usr/share/sounds/sf2/FluidR3_GM.sf2"
AUDIO_DRIVER = "pulseaudio"  # fallback: "alsa"
GAIN = 0.55

# MIDI channels (GM)
CH_LEAD = 0
CH_BASS = 1
CH_PAD  = 2
CH_DRUM = 9  # GM drums

# Programs (GM) - tweak live with hotkeys
PROG_LEAD = 81  # Lead 2 (sawtooth) often more techno than flute
PROG_BASS = 38  # Synth Bass 1
PROG_PAD  = 89  # Pad 2 (warm) / depends on soundfont

# =========================
# ADC
# =========================
I2C_ADDR = 0x48
ADC_PITCH = 0x40
ADC_DENS  = 0x41
ADC_FILT  = 0x42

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
OCTAVES = 2

# =========================
# Engine parameters
# =========================
MODE = "TECH"         # TECH/AMBIENT
SWING_ON = True
SWING_AMOUNT = 0.58
BPM = 124
SUBDIV = 4  # 16ths

# Signal conditioning
SMOOTH = 24
DEADZONE = 3

# CH1 mapping
VEL_MIN, VEL_MAX = 18, 118
DENSITY_MIN, DENSITY_MAX = 0.10, 0.98

# CH2 mapping -> CC74 filter
CC74_MIN, CC74_MAX = 0, 127
CC_MIN_STEP = 2
CC_MIN_INTERVAL = 0.03

# Tech patterns (16 steps)
PATTERNS = [
    [1,0,0,0, 1,0,1,0, 1,0,0,0, 1,0,1,0],
    [1,0,1,0, 0,1,0,1, 1,0,1,0, 0,1,0,1],
    [1,0,0,1, 0,1,0,0, 1,0,0,1, 0,1,0,0],
    [1,0,0,0, 0,0,1,0, 1,0,0,0, 0,1,0,0],
]
pattern_idx = 0

# Tech variation
ACCENT_EVERY = 4
OCTAVE_JUMP_PROB = 0.10
ORNAMENT_PROB = 0.15
ORNAMENT_LEN = 0.045

# Drums (GM notes)
DRUM_KICK = 36
DRUM_CLAP = 39  # or snare 38
DRUM_HATC = 42
DRUM_HATO = 46

DRUMS_ON = True
BASS_ON = True

# Ambient
AMBIENT_STEP_SEC = 0.25
AMBIENT_CHORD_SEC = 6.0

random.seed()

# =========================
# Helpers
# =========================
def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x

def avg(buf):
    return int(sum(buf) / len(buf)) if buf else 0

def map01(v):
    return clamp(v, 0, 255) / 255.0

def map_range(v, lo, hi):
    return lo + map01(v) * (hi - lo)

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
    # small set of "colors" that sound good with pads
    choices = [
        [root, root + 7, root + 12],
        [root, root + 5, root + 12],
        [root, root + 3, root + 10],
        [root, root + 7, root + 14],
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

# =========================
# FluidSynth control
# =========================
def fs_send(fs, cmd: str):
    fs.stdin.write(cmd + "\n")
    fs.stdin.flush()

def start_fluidsynth():
    if not Path(SOUNDFONT).exists():
        print(f"❌ SoundFont fehlt: {SOUNDFONT}")
        print("sudo apt install -y fluid-soundfont-gm")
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
    fs_send(fs, "reverb on")
    fs_send(fs, "chorus on")

    # Programs
    fs_send(fs, f"prog {CH_LEAD} {PROG_LEAD}")
    fs_send(fs, f"prog {CH_BASS} {PROG_BASS}")
    fs_send(fs, f"prog {CH_PAD}  {PROG_PAD}")

    return fs

# =========================
# Multi-track MIDI recorder
# =========================
class MultiMidi:
    def __init__(self, bpm: int, ticks_per_beat: int = 480):
        self.ticks_per_beat = ticks_per_beat
        self.bpm = bpm
        self.mid = MidiFile(ticks_per_beat=ticks_per_beat)

        # Tracks
        self.tr_meta = MidiTrack(); self.mid.tracks.append(self.tr_meta)
        self.tr_lead = MidiTrack(); self.mid.tracks.append(self.tr_lead)
        self.tr_bass = MidiTrack(); self.mid.tracks.append(self.tr_bass)
        self.tr_pad  = MidiTrack(); self.mid.tracks.append(self.tr_pad)
        self.tr_drm  = MidiTrack(); self.mid.tracks.append(self.tr_drm)
        self.tr_auto = MidiTrack(); self.mid.tracks.append(self.tr_auto)

        # names
        self.tr_meta.append(MetaMessage("track_name", name="META", time=0))
        self.tr_lead.append(MetaMessage("track_name", name="LEAD", time=0))
        self.tr_bass.append(MetaMessage("track_name", name="BASS", time=0))
        self.tr_pad.append(MetaMessage("track_name", name="PAD",  time=0))
        self.tr_drm.append(MetaMessage("track_name", name="DRUMS", time=0))
        self.tr_auto.append(MetaMessage("track_name", name="AUTO", time=0))

        # global meta
        self.tr_meta.append(MetaMessage("time_signature", numerator=4, denominator=4, time=0))
        self.tr_meta.append(MetaMessage("set_tempo", tempo=mido.bpm2tempo(bpm), time=0))

        # per-track time bases (independent running delta)
        now = time.monotonic()
        self._last = {
            "meta": now, "lead": now, "bass": now, "pad": now, "drm": now, "auto": now
        }

    def _dt_ticks(self, key: str) -> int:
        now = time.monotonic()
        dt = now - self._last[key]
        self._last[key] = now
        ticks_per_sec = self.ticks_per_beat * (self.bpm / 60.0)
        return int(round(dt * ticks_per_sec))

    def set_bpm(self, bpm: int):
        self.bpm = bpm
        self.tr_meta.append(MetaMessage("set_tempo", tempo=mido.bpm2tempo(bpm), time=self._dt_ticks("meta")))

    def program(self, track: str, channel: int, program: int):
        tr = self._track(track)
        tr.append(Message("program_change", channel=channel, program=program, time=self._dt_ticks(track)))

    def cc(self, track: str, channel: int, control: int, value: int):
        tr = self._track(track)
        tr.append(Message("control_change", channel=channel, control=control, value=value, time=self._dt_ticks(track)))

    def note_on(self, track: str, channel: int, note: int, vel: int):
        tr = self._track(track)
        tr.append(Message("note_on", channel=channel, note=note, velocity=vel, time=self._dt_ticks(track)))

    def note_off(self, track: str, channel: int, note: int):
        tr = self._track(track)
        tr.append(Message("note_off", channel=channel, note=note, velocity=0, time=self._dt_ticks(track)))

    def _track(self, name: str) -> MidiTrack:
        if name == "lead": return self.tr_lead
        if name == "bass": return self.tr_bass
        if name == "pad":  return self.tr_pad
        if name == "drm":  return self.tr_drm
        if name == "auto": return self.tr_auto
        if name == "meta": return self.tr_meta
        raise ValueError(name)

    def save(self, filename: str):
        self.mid.save(filename)

# =========================
# UI
# =========================
def status():
    return (f"\rMode={MODE:7s} | Scale={SCALE_NAME:16s} | BPM={BPM:3d} | Oct={OCTAVES} | "
            f"Swing={'ON ' if SWING_ON else 'OFF'} | Bass={'ON ' if BASS_ON else 'OFF'} | "
            f"Drm={'ON ' if DRUMS_ON else 'OFF'} | Pat={pattern_idx} | "
            f"Lead={PROG_LEAD:3d} Bass={PROG_BASS:3d} Pad={PROG_PAD:3d}   ")

# =========================
# Main
# =========================
def main():
    global MODE, SCALE_NAME, BPM, OCTAVES, SWING_ON, pattern_idx
    global PROG_LEAD, PROG_BASS, PROG_PAD, DRUMS_ON, BASS_ON

    adc = PCF8591
    fs = start_fluidsynth()

    mm = MultiMidi(BPM)
    mm.program("lead", CH_LEAD, PROG_LEAD)
    mm.program("bass", CH_BASS, PROG_BASS)
    mm.program("pad",  CH_PAD,  PROG_PAD)

    # proof tone
    fs_send(fs, f"noteon {CH_LEAD} 60 95")
    mm.note_on("lead", CH_LEAD, 60, 95)
    time.sleep(0.12)
    fs_send(fs, f"noteoff {CH_LEAD} 60")
    mm.note_off("lead", CH_LEAD, 60)

    print("\nHotkeys: t/m | 1..5 scale | [ ] bpm | - + oct | p/P lead prog | b/B bass prog | k/K pad prog | s swing | v bass | d drums | 0 pattern | q quit")
    print(status(), end="", flush=True)

    # smoothing buffers
    bufP, bufD, bufF = [], [], []
    last_stable_adc = None

    # sustained notes
    lead_on = None
    bass_on = None
    pad_notes = set()

    ambient_chord = []
    chord_until = 0.0

    # clocks
    step = 0
    next_time = time.time()
    last_ambient = 0.0

    # CC throttle
    last_cc74 = None
    last_cc_t = 0.0

    def all_notes_off():
        nonlocal lead_on, bass_on, pad_notes
        try:
            if lead_on is not None:
                fs_send(fs, f"noteoff {CH_LEAD} {lead_on}")
                mm.note_off("lead", CH_LEAD, lead_on)
                lead_on = None
            if bass_on is not None:
                fs_send(fs, f"noteoff {CH_BASS} {bass_on}")
                mm.note_off("bass", CH_BASS, bass_on)
                bass_on = None
            for n in list(pad_notes):
                fs_send(fs, f"noteoff {CH_PAD} {n}")
                mm.note_off("pad", CH_PAD, n)
            pad_notes.clear()
        except Exception:
            pass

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
                        all_notes_off()
                    elif k == "m":
                        MODE = "AMBIENT"
                        all_notes_off()
                    elif k == "s":
                        SWING_ON = not SWING_ON
                    elif k == "v":
                        BASS_ON = not BASS_ON
                        if not BASS_ON and bass_on is not None:
                            fs_send(fs, f"noteoff {CH_BASS} {bass_on}")
                            mm.note_off("bass", CH_BASS, bass_on)
                            bass_on = None
                    elif k == "d":
                        DRUMS_ON = not DRUMS_ON
                    elif k == "0":
                        pattern_idx = (pattern_idx + 1) % len(PATTERNS)

                    elif k == "1": SCALE_NAME = "chromatic"
                    elif k == "2": SCALE_NAME = "major"
                    elif k == "3": SCALE_NAME = "minor"
                    elif k == "4": SCALE_NAME = "major_pentatonic"
                    elif k == "5": SCALE_NAME = "minor_pentatonic"

                    elif k == "[":
                        BPM = max(50, BPM - 5)
                        mm.set_bpm(BPM)
                    elif k == "]":
                        BPM = min(220, BPM + 5)
                        mm.set_bpm(BPM)

                    elif k == "-":
                        OCTAVES = max(1, OCTAVES - 1)
                    elif k == "+" or k == "=":
                        OCTAVES = min(5, OCTAVES + 1)

                    elif k == "p":
                        PROG_LEAD = (PROG_LEAD + 1) % 128
                        fs_send(fs, f"prog {CH_LEAD} {PROG_LEAD}")
                        mm.program("lead", CH_LEAD, PROG_LEAD)
                    elif k == "P":
                        PROG_LEAD = (PROG_LEAD - 1) % 128
                        fs_send(fs, f"prog {CH_LEAD} {PROG_LEAD}")
                        mm.program("lead", CH_LEAD, PROG_LEAD)

                    elif k == "b":
                        PROG_BASS = (PROG_BASS + 1) % 128
                        fs_send(fs, f"prog {CH_BASS} {PROG_BASS}")
                        mm.program("bass", CH_BASS, PROG_BASS)
                    elif k == "B":
                        PROG_BASS = (PROG_BASS - 1) % 128
                        fs_send(fs, f"prog {CH_BASS} {PROG_BASS}")
                        mm.program("bass", CH_BASS, PROG_BASS)

                    elif k == "k":
                        PROG_PAD = (PROG_PAD + 1) % 128
                        fs_send(fs, f"prog {CH_PAD} {PROG_PAD}")
                        mm.program("pad", CH_PAD, PROG_PAD)
                    elif k == "K":
                        PROG_PAD = (PROG_PAD - 1) % 128
                        fs_send(fs, f"prog {CH_PAD} {PROG_PAD}")
                        mm.program("pad", CH_PAD, PROG_PAD)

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

                density = map_range(d, DENSITY_MIN, DENSITY_MAX)
                vel = int(round(map_range(d, VEL_MIN, VEL_MAX)))
                vel = clamp(vel, 1, 127)

                cc74 = int(round(map_range(f, CC74_MIN, CC74_MAX)))
                cc74 = clamp(cc74, 0, 127)

                # CC74 throttled + mirror to AUTO track
                now = time.time()
                if (last_cc74 is None or abs(cc74 - last_cc74) >= CC_MIN_STEP) and (now - last_cc_t) >= CC_MIN_INTERVAL:
                    for ch, tr in [(CH_LEAD, "auto"), (CH_PAD, "auto")] + ([(CH_BASS, "auto")] if BASS_ON else []):
                        fs_send(fs, f"cc {ch} 74 {cc74}")
                        mm.cc(tr, ch, 74, cc74)
                    last_cc74 = cc74
                    last_cc_t = now

                # ---- MODE ----
                if MODE == "AMBIENT":
                    if now - last_ambient < AMBIENT_STEP_SEC:
                        time.sleep(0.002)
                        continue
                    last_ambient = now

                    root = adc_to_note(last_stable_adc)

                    # refresh chord color
                    if now >= chord_until or not ambient_chord:
                        ambient_chord = pick_chord_color(root)
                        chord_until = now + AMBIENT_CHORD_SEC

                        # update pad chord (3 notes)
                        # turn off old pad notes
                        for n in list(pad_notes):
                            fs_send(fs, f"noteoff {CH_PAD} {n}")
                            mm.note_off("pad", CH_PAD, n)
                        pad_notes.clear()

                        # turn on new chord (sustained)
                        for n in ambient_chord:
                            pv = max(18, vel - 35)
                            fs_send(fs, f"noteon {CH_PAD} {n} {pv}")
                            mm.note_on("pad", CH_PAD, n, pv)
                            pad_notes.add(n)

                    # lead: slow single tone from chord
                    target_lead = random.choice(ambient_chord)
                    if lead_on != target_lead:
                        if lead_on is not None:
                            fs_send(fs, f"noteoff {CH_LEAD} {lead_on}")
                            mm.note_off("lead", CH_LEAD, lead_on)
                        fs_send(fs, f"noteon {CH_LEAD} {target_lead} {vel}")
                        mm.note_on("lead", CH_LEAD, target_lead, vel)
                        lead_on = target_lead

                    # bass drone: root - 12
                    if BASS_ON:
                        target_bass = clamp(root - 12, 24, 84)
                        if bass_on != target_bass:
                            if bass_on is not None:
                                fs_send(fs, f"noteoff {CH_BASS} {bass_on}")
                                mm.note_off("bass", CH_BASS, bass_on)
                            bv = max(20, vel - 40)
                            fs_send(fs, f"noteon {CH_BASS} {target_bass} {bv}")
                            mm.note_on("bass", CH_BASS, target_bass, bv)
                            bass_on = target_bass
                    else:
                        if bass_on is not None:
                            fs_send(fs, f"noteoff {CH_BASS} {bass_on}")
                            mm.note_off("bass", CH_BASS, bass_on)
                            bass_on = None

                    continue

                # TECH timing
                spb = 60.0 / BPM
                base_dt = spb / SUBDIV
                if SWING_ON:
                    dt = base_dt * (SWING_AMOUNT if (step % 2 == 1) else (2.0 - SWING_AMOUNT))
                else:
                    dt = base_dt

                if now < next_time:
                    time.sleep(0.001)
                    continue
                next_time = now + dt

                root = adc_to_note(last_stable_adc)
                bass_note = clamp(root - 24, 24, 72)
                lead_note = root

                if random.random() < OCTAVE_JUMP_PROB:
                    lead_note = clamp(lead_note + 12, 24, 96)

                pat = PATTERNS[pattern_idx]
                on_step = pat[step % 16] == 1

                # DRUMS: separate pattern (always provides groove)
                if DRUMS_ON:
                    # kick on 0,4,8,12
                    if step % 16 in (0, 4, 8, 12):
                        dv = 105
                        fs_send(fs, f"noteon {CH_DRUM} {DRUM_KICK} {dv}")
                        mm.note_on("drm", CH_DRUM, DRUM_KICK, dv)
                        fs_send(fs, f"noteoff {CH_DRUM} {DRUM_KICK}")
                        mm.note_off("drm", CH_DRUM, DRUM_KICK)

                    # clap on 4 and 12 (2 & 4)
                    if step % 16 in (4, 12):
                        dv = 92
                        fs_send(fs, f"noteon {CH_DRUM} {DRUM_CLAP} {dv}")
                        mm.note_on("drm", CH_DRUM, DRUM_CLAP, dv)
                        fs_send(fs, f"noteoff {CH_DRUM} {DRUM_CLAP}")
                        mm.note_off("drm", CH_DRUM, DRUM_CLAP)

                    # hats 8th/16th based on density
                    if random.random() < (0.35 + 0.55 * density):
                        hat = DRUM_HATC if (step % 2 == 0) else DRUM_HATO
                        dv = 50 + int(40 * density)
                        fs_send(fs, f"noteon {CH_DRUM} {hat} {dv}")
                        mm.note_on("drm", CH_DRUM, hat, dv)
                        fs_send(fs, f"noteoff {CH_DRUM} {hat}")
                        mm.note_off("drm", CH_DRUM, hat)

                # LEAD/BASS gated by pattern + density
                if on_step and (random.random() < density):
                    is_accent = (step % ACCENT_EVERY == 0)
                    v_play = clamp(vel + (22 if is_accent else 0), 1, 127)

                    fs_send(fs, f"noteon {CH_LEAD} {lead_note} {v_play}")
                    mm.note_on("lead", CH_LEAD, lead_note, v_play)

                    # ornament
                    if random.random() < ORNAMENT_PROB:
                        neigh = clamp(lead_note + random.choice([-1, 1, 2, -2]), 24, 96)
                        nv = max(15, v_play - 35)
                        fs_send(fs, f"noteon {CH_LEAD} {neigh} {nv}")
                        mm.note_on("lead", CH_LEAD, neigh, nv)
                        time.sleep(ORNAMENT_LEN)
                        fs_send(fs, f"noteoff {CH_LEAD} {neigh}")
                        mm.note_off("lead", CH_LEAD, neigh)

                    bass_played = False
                    if BASS_ON and (step % 2 == 0):
                        bv = max(25, v_play - 40)
                        fs_send(fs, f"noteon {CH_BASS} {bass_note} {bv}")
                        mm.note_on("bass", CH_BASS, bass_note, bv)
                        bass_played = True

                    gate_len = dt * (0.55 if is_accent else 0.45)
                    time.sleep(max(0.0, gate_len))

                    fs_send(fs, f"noteoff {CH_LEAD} {lead_note}")
                    mm.note_off("lead", CH_LEAD, lead_note)

                    if bass_played:
                        fs_send(fs, f"noteoff {CH_BASS} {bass_note}")
                        mm.note_off("bass", CH_BASS, bass_note)

                step += 1

    except KeyboardInterrupt:
        pass
    finally:
        # Cleanup synth notes
        try:
            all_notes = list(range(24, 97))
            for n in all_notes:
                fs_send(fs, f"noteoff {CH_LEAD} {n}")
                fs_send(fs, f"noteoff {CH_BASS} {n}")
                fs_send(fs, f"noteoff {CH_PAD}  {n}")
        except Exception:
            pass

        try:
            fs.terminate()
        except Exception:
            pass

        filename = f"biosynth_multitrack_{int(time.time())}.mid"
        try:
            mm.save(filename)
            print(f"\n💾 Mehrspur-MIDI gespeichert: {filename}")
        except Exception as e:
            print(f"\n❌ MIDI speichern fehlgeschlagen: {e}")

        print("🛑 Stop")

if __name__ == "__main__":
    main()
