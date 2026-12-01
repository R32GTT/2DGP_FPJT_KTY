"""Generate replaceable original demonstration audio for a fresh checkout."""

from pathlib import Path
import numpy as np
import soundfile as sf


ROOT = Path(__file__).resolve().parents[1] / "assets" / "audio"
RATE = 24000
RNG = np.random.default_rng(471)


def tone(duration, frequency, *, noise=0.25, decay=5, pulse=False):
    t = np.arange(int(RATE * duration), dtype=np.float32) / RATE
    wave = np.sin(2 * np.pi * (frequency * t + 0.08 * frequency * t * t))
    wave += noise * RNG.standard_normal(t.size).astype(np.float32)
    envelope = np.exp(-decay * t / max(duration, 0.01))
    if pulse:
        envelope *= (np.sin(2 * np.pi * 3 * t) > 0).astype(np.float32)
    return np.clip(0.4 * wave * envelope, -1, 1)


def music(bpm, roots, energy, bars=8):
    seconds = bars * 4 * 60 / bpm
    count = int(seconds * RATE)
    out = np.zeros(count, dtype=np.float32)
    beat = 60 / bpm
    for index in range(bars * 4):
        start = int(index * beat * RATE)
        length = min(int(beat * RATE), count - start)
        t = np.arange(length, dtype=np.float32) / RATE
        note = roots[(index // 4) % len(roots)] * (2 if index % 4 == 2 else 1)
        out[start:start + length] += energy * (0.24 * np.sin(2 * np.pi * note * t)
                              + 0.12 * np.sin(2 * np.pi * note * 2 * t)) * np.minimum(1, t * 20)
        if energy > 0.3:
            out[start:start + length] += 0.08 * energy * np.sin(2 * np.pi * 70 * t) * np.exp(-16 * t)
    # A small stereo width, with a matched loop boundary.
    fade = min(RATE // 15, count // 4)
    out[:fade] *= np.linspace(0, 1, fade)
    out[-fade:] *= np.linspace(1, 0, fade)
    return np.stack((out, np.roll(out, 13)), axis=1)


def main():
    (ROOT / "sfx").mkdir(parents=True, exist_ok=True)
    (ROOT / "music").mkdir(parents=True, exist_ok=True)
    specs = {
        "shot": (0.35, 105, 0.8, 9), "shot_suppressed": (0.23, 160, 0.5, 8),
        "bullet_pass": (0.22, 850, 0.3, 6), "impact": (0.18, 230, 0.8, 8),
        "hurt": (0.32, 140, 0.25, 4), "footstep": (0.12, 95, 0.8, 10),
        "explosion": (0.85, 55, 1.2, 4), "door": (0.28, 110, 0.6, 7),
        "inventory": (0.13, 630, 0.04, 7), "ui": (0.08, 760, 0.02, 7),
        "reload": (0.3, 350, 0.45, 8),
    }
    for name, (duration, frequency, noise, decay) in specs.items():
        sf.write(ROOT / "sfx" / f"{name}.wav", tone(duration, frequency, noise=noise, decay=decay), RATE)
    sf.write(ROOT / "sfx" / "vehicle.wav", tone(2, 95, noise=0.5, decay=0.01), RATE)
    sf.write(ROOT / "sfx" / "alarm.wav", tone(2, 540, noise=0.03, decay=0.01, pulse=True), RATE)
    tracks = {
        "menu": (96, (110, 130.81, 146.83, 98), 0.23),
        "exploration": (96, (110, 123.47, 130.81, 98), 0.18),
        "combat_1": (120, (110, 130.81, 146.83, 98), 0.34),
        "combat_2": (120, (110, 146.83, 164.81, 98), 0.48),
        "combat_3": (120, (110, 164.81, 196, 98), 0.62),
    }
    for name, args in tracks.items():
        sf.write(ROOT / "music" / f"{name}.ogg", music(*args), RATE, format="OGG", subtype="VORBIS")


if __name__ == "__main__":
    main()
