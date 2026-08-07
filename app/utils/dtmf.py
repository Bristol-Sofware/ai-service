"""
DTMF tone generator — 8 kHz mu-law output for Twilio Media Streams.

ITU-T Q.23 standard frequencies:
       1209 Hz  1336 Hz  1477 Hz
697 Hz   1        2        3
770 Hz   4        5        6
852 Hz   7        8        9
941 Hz   *        0        #
"""
import audioop

import numpy as np

DTMF_FREQS: dict[str, tuple[int, int]] = {
    "1": (697, 1209), "2": (697, 1336), "3": (697, 1477),
    "4": (770, 1209), "5": (770, 1336), "6": (770, 1477),
    "7": (852, 1209), "8": (852, 1336), "9": (852, 1477),
    "*": (941, 1209), "0": (941, 1336), "#": (941, 1477),
}

SAMPLE_RATE = 8000
TONE_MS = 150
GAP_MS = 50
AMPLITUDE = 0.65


def generate_mulaw(digits: str) -> bytes:
    """Generate mu-law DTMF tones for a digit string."""
    output = bytearray()
    for ch in digits:
        if ch not in DTMF_FREQS:
            continue
        f_row, f_col = DTMF_FREQS[ch]
        n_tone = int(SAMPLE_RATE * TONE_MS / 1000)
        n_gap = int(SAMPLE_RATE * GAP_MS / 1000)
        t = np.linspace(0, TONE_MS / 1000.0, n_tone, endpoint=False)
        wave = np.sin(2 * np.pi * f_row * t) + np.sin(2 * np.pi * f_col * t)
        peak = np.abs(wave).max()
        if peak > 0:
            wave = wave / peak * AMPLITUDE
        output += audioop.lin2ulaw((wave * 32767).astype(np.int16).tobytes(), 2)
        output += audioop.lin2ulaw(np.zeros(n_gap, dtype=np.int16).tobytes(), 2)
    return bytes(output)
