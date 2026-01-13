import PCF8591
from time import sleep, time
import glob
import os

# ---------- ADC ----------
adc = PCF8591
i2cAddress = 0x48
CH0 = 0x40  # AIN0

# ---------- MIDI RAW DEVICE ----------
# nimmt automatisch das erste /dev/snd/midiC*D* (virmidi)
def find_midi_dev():
    devs = sorted(glob.glob("/dev/snd/midiC*D*"))
    if not devs:
        raise RuntimeError("Kein /dev/snd/midiC*D* gefunden. snd-virmidi geladen?")
    return devs[0]

MIDI_DEV = find_midi_dev()

# ---------- MIDI CONFIG ----------
MIDI_CH = 0          # 0..15
VELOCITY = 90
MIN_EVENT_INTERVAL = 0.05
NOTE_HOLD = 0.15

# musikalischer: minor pentatonic
SCALE = [0, 3, 5, 7, 10]
BASE_NOTE = 48   # C3
OCTAVES = 3

# einfache Glättung
SMOOTH = 12
buf = []

def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x

def adc_to_note(v):
    steps_per_oct = len(SCALE)
    total_steps = steps_per_oct * OCTAVES
    pos = (v / 255.0) * (total_steps - 1)
    idx = int(round(clamp(pos, 0, total_steps - 1)))
    octv = idx // steps_per_oct
    deg = idx % steps_per_oct
    return BASE_NOTE + 12 * octv + SCALE[deg]

def midi_note_on(ch, note, vel):
    return bytes([0x90 | (ch & 0x0F), note & 0x7F, vel & 0x7F])

def midi_note_off(ch, note):
    return bytes([0x80 | (ch & 0x0F), note & 0x7F, 0])

def main():
    print(f"[MIDI] using raw device: {MIDI_DEV}")
    # Raw MIDI device öffnen (binary)
    with open(MIDI_DEV, "wb", buffering=0) as m:
        last_send = 0.0
        current_note = None
        note_on_t = 0.0

        try:
            while True:
                v = adc.readADCvalue(i2cAddress, CH0)

                # smoothing (moving average)
                buf.append(v)
                if len(buf) > SMOOTH:
                    buf.pop(0)
                v_s = int(sum(buf) / len(buf))

                now = time()

                # rate limit + note changes
                if now - last_send >= MIN_EVENT_INTERVAL:
                    new_note = adc_to_note(v_s)

                    if current_note != new_note:
                        if current_note is not None:
                            m.write(midi_note_off(MIDI_CH, current_note))
                        m.write(midi_note_on(MIDI_CH, new_note, VELOCITY))
                        current_note = new_note
                        note_on_t = now
                        last_send = now

                # auto note off (gegen hängende Noten)
                if current_note is not None and (time() - note_on_t) >= NOTE_HOLD:
                    m.write(midi_note_off(MIDI_CH, current_note))
                    current_note = None

                sleep(0.01)

        except KeyboardInterrupt:
            pass
        finally:
            if current_note is not None:
                m.write(midi_note_off(MIDI_CH, current_note))
            print("\nStop.")

if __name__ == "__main__":
    main()
