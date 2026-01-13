#!/usr/bin/env python3
"""
PCF8591 (Explorer700 AIN0) -> DIREKT AUDIO (Sine) auf dem Raspberry Pi

- Liest AIN0 über I2C (PCF8591 @ 0x48)
- Mappt 0..255 auf Frequenz (z.B. 80..1200 Hz)
- Gibt Sound direkt über ALSA/PipeWire aus (kein MIDI, kein rtmidi)

Install (Raspberry Pi OS/Debian/Ubuntu):
  sudo apt update
  sudo apt install -y python3-smbus i2c-tools libportaudio2
  pip install numpy sounddevice

I2C aktivieren:
  sudo raspi-config  # Interface Options -> I2C -> Enable
Check:
  i2cdetect -y 1     # sollte 48 anzeigen
Run:
  python3 pcf8591_audio.py
"""

import time
import signal
import threading
from collections import deque

import numpy as np
import sounddevice as sd

try:
    import smbus
except ImportError:
    raise SystemExit("Fehlt: python3-smbus. Install: sudo apt install python3-smbus")

# ---------------- CONFIG ----------------
I2C_BUS = 1
PCF8591_ADDR = 0x48
AIN_CHANNEL = 0            # AIN0

ADC_HZ = 120               # wie oft ADC gelesen wird
SMOOTH_WINDOW = 16         # Moving average
DEADZONE = 2               # Ignoriere Mini-Jitter (0..255)

SR = 48000                 # Sample Rate
BLOCK = 256                # Audio block size

F_MIN = 80.0               # Hz
F_MAX = 1200.0             # Hz
AMP = 0.12                 # Lautstärke (0..1) -> klein starten!

# Optional: einfache "Tonleiter"-Quantisierung (macht es musikalischer)
USE_SCALE = True
SCALE = [0, 3, 5, 7, 10]   # minor pentatonic in Halbtönen
BASE_NOTE = 48             # C3
OCTAVES = 3

# ---------------- PCF8591 ----------------
def pcf8591_read(bus: smbus.SMBus, addr: int, channel: int) -> int:
    # Single-ended: control = 0x40 | channel
    control = 0x40 | (channel & 0x03)
    bus.write_byte(addr, control)
    _ = bus.read_byte(addr)        # dummy
    val = bus.read_byte(addr)      # real
    return int(val)                # 0..255

# ---------------- Mapping ----------------
def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x

def adc_to_freq_linear(adc: int) -> float:
    x = adc / 255.0
    return F_MIN + x * (F_MAX - F_MIN)

def adc_to_note_quantized(adc: int) -> float:
    # Map 0..255 -> scale steps
    steps_per_oct = len(SCALE)
    total_steps = steps_per_oct * OCTAVES
    pos = (adc / 255.0) * (total_steps - 1)
    idx = int(round(clamp(pos, 0, total_steps - 1)))
    octv = idx // steps_per_oct
    deg = idx % steps_per_oct
    midi_note = BASE_NOTE + 12 * octv + SCALE[deg]
    # MIDI note -> frequency
    return 440.0 * (2.0 ** ((midi_note - 69) / 12.0))

# ---------------- Shared state ----------------
target_freq = 220.0
running = True

def adc_thread():
    global target_freq, running
    bus = smbus.SMBus(I2C_BUS)
    buf = deque(maxlen=SMOOTH_WINDOW)
    last_stable = None

    dt = 1.0 / ADC_HZ
    while running:
        t0 = time.time()
        raw = pcf8591_read(bus, PCF8591_ADDR, AIN_CHANNEL)
        buf.append(raw)
        avg = int(sum(buf) / len(buf))

        if last_stable is None:
            last_stable = avg
        if abs(avg - last_stable) >= DEADZONE:
            last_stable = avg

        # Update frequency
        if USE_SCALE:
            target_freq = adc_to_note_quantized(last_stable)
        else:
            target_freq = adc_to_freq_linear(last_stable)

        # keep rate
        sleep = dt - (time.time() - t0)
        if sleep > 0:
            time.sleep(sleep)

    try:
        bus.close()
    except Exception:
        pass

# ---------------- Audio callback ----------------
phase = 0.0
current_freq = 220.0

def audio_callback(outdata, frames, time_info, status):
    global phase, current_freq, target_freq
    if status:
        pass

    # weiches Slew-Limit (verhindert Knacksen)
    # current_freq folgt target_freq langsam
    alpha = 0.02  # kleiner = glatter
    current_freq = (1 - alpha) * current_freq + alpha * target_freq

    t = (np.arange(frames) / SR).astype(np.float32)
    # Phase-Accumulator: 2*pi*f * t + phase
    omega = 2.0 * np.pi * current_freq
    y = np.sin(omega * t + phase).astype(np.float32)

    # Phase fortschreiben (mod 2pi)
    phase = float((omega * (frames / SR) + phase) % (2.0 * np.pi))

    outdata[:] = (AMP * y).reshape(-1, 1)

def stop(*_):
    global running
    running = False

def main():
    global running
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    # ADC worker
    th = threading.Thread(target=adc_thread, daemon=True)
    th.start()

    print("Audio läuft. Ctrl+C zum Stoppen.")
    print("Hinweis: Lautstärke AMP ist absichtlich klein. Erhöhe vorsichtig.")
    print("I2C: i2cdetect -y 1 sollte 48 zeigen.")

    # Audio stream
    with sd.OutputStream(
        channels=1,
        samplerate=SR,
        blocksize=BLOCK,
        dtype="float32",
        callback=audio_callback,
    ):
        while running:
            time.sleep(0.2)

    print("Stop.")
    running = False

if __name__ == "__main__":
    main()
