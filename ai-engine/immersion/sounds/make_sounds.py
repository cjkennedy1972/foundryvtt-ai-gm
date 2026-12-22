"""Generates the ambience loops in this folder (original synthesis, no samples, so no licence to carry).

Run from anywhere with numpy and ffmpeg installed: python make_sounds.py
Every layer is periodic over the loop length, so the files repeat without a click.
"""
import subprocess
from pathlib import Path

import numpy as np

RATE, SECONDS = 48000, 30
N = RATE * SECONDS
T = np.arange(N) / RATE
rng = np.random.default_rng(7)


def noise(low, high, slope=1.0):
    """Periodic noise between two frequencies, falling off as 1/f^slope."""
    f = np.fft.rfftfreq(N, 1 / RATE)
    f[0] = 1
    band = 1 / (1 + (low / f) ** 4) / (1 + (f / high) ** 4)
    x = np.fft.irfft(band * f ** -slope * np.exp(2j * np.pi * rng.random(f.size)), N)
    return x / x.std()


def swell(cycles, depth):
    """Slow periodic loudness changes: 1 at the loudest, 1 - depth at the quietest."""
    x = sum(np.sin(2 * np.pi * (c * T / SECONDS + rng.random())) for c in cycles)
    return 1 - depth * (x.max() - x) / (x.max() - x.min())


def wind():
    gust = swell((1, 2, 3, 5), 0.75)
    return noise(80, 500) * gust + 0.25 * noise(500, 1100, 0.5) * gust ** 3


def drone():
    # Whole numbers of cycles per loop keep each tone periodic.
    tones = sum(np.sin(2 * np.pi * round(hz * SECONDS) * T / SECONDS) * swell((1, 2, 3), 0.8) * level
                for hz, level in ((55, 1.0), (55.3, 0.8), (82.4, 0.5), (110.2, 0.25)))
    return 0.6 * tones + noise(40, 220) * swell((1, 3), 0.5)


def drips():
    out = 0.12 * noise(60, 400)
    for start in rng.integers(0, N, 16):
        hz, t = rng.uniform(900, 2200), np.arange(RATE // 4) / RATE
        plink = np.sin(2 * np.pi * hz * t * (1 + 1.2 * t)) * np.exp(-t * 38) * np.minimum(t * 800, 1)
        for echo in range(6):
            at = (start + int(echo * RATE * 0.19) + np.arange(t.size)) % N
            out[at] += plink * 1.6 * rng.uniform(0.7, 1) * 0.5 ** echo
    return out


def waves():
    phase = (4 * T / SECONDS + rng.random()) % 1            # four waves per loop
    surge = np.where(phase < 0.35, (phase / 0.35) ** 2, ((1 - phase) / 0.65) ** 2)
    return 0.5 * noise(50, 300) * (0.4 + 0.6 * surge) + noise(300, 5000, 0.6) * (0.08 + 0.9 * surge)


for name, make in {"wind": wind, "deep-drone": drone, "cave-drips": drips, "waves": waves}.items():
    left = make()
    # The right channel is the same sound shifted half a loop for noise, so it is wide but still periodic.
    right = left if name == "cave-drips" else 0.6 * left + 0.4 * np.roll(left, N // 2)
    stereo = np.stack([left, right], 1)
    # Start at the quietest instant, so the codec has nothing to clip off where the loop joins.
    quiet = np.convolve(np.abs(stereo).sum(1), np.ones(64), "same")
    stereo = np.roll(stereo, -int(quiet.argmin()), 0)
    stereo *= min(0.1 / stereo.std(), 0.7 / np.abs(stereo).max())
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "f32le", "-ar", str(RATE), "-ac", "2", "-i", "-",
         "-c:a", "libopus", "-b:a", "56k", str(Path(__file__).with_name(f"{name}.ogg"))],
        input=stereo.astype("<f4").tobytes(), check=True)
