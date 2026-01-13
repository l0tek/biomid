import PCF8591
import sounddevice as sd
import numpy as np
from time import sleep

# ---------- ADC SETUP ----------
adc = PCF8591
i2cAddress = 0x48
CH0 = 0x40  # wir nutzen nur CH0

# ---------- AUDIO SETUP ----------
SR = 48000          # Sample Rate
BLOCK = 256         # Samples pro Block
AMP = 0.15          # Lautstärke (vorsichtig!)
F_MIN = 80.0        # Hz
F_MAX = 1200.0      # Hz

phase = 0.0
current_freq = 220.0

def adc_to_freq(adc_value):
    # PCF8591: 0..255
    x = adc_value / 255.0
    return F_MIN + x * (F_MAX - F_MIN)

def audio_callback(outdata, frames, time_info, status):
    global phase, current_freq

    t = np.arange(frames) / SR
    omega = 2.0 * np.pi * current_freq
    signal = np.sin(omega * t + phase)

    phase = (phase + omega * frames / SR) % (2.0 * np.pi)
    outdata[:] = (AMP * signal).reshape(-1, 1)

# ---------- AUDIO STREAM ----------
with sd.OutputStream(
    channels=1,
    samplerate=SR,
    blocksize=BLOCK,
    dtype="float32",
    callback=audio_callback,
):
    print("Audio läuft – Ctrl+C zum Stoppen")

    while True:
        try:
            value = adc.readADCvalue(i2cAddress, CH0)
            voltage = adc.readADCvoltage(i2cAddress, CH0)

            current_freq = adc_to_freq(value)

            print(
                f"CH0-Value: {value:3d} | "
                f"Voltage: {voltage:.3f} V | "
                f"Freq: {current_freq:6.1f} Hz"
            )

            sleep(0.05)  # Steuer-Update (20 Hz)

        except KeyboardInterrupt:
            print("\nStop.")
            break
