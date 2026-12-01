"""Audio asset registry. Paths are data, so replacing music needs no code edit."""

from dataclasses import dataclass
import json
from pathlib import Path


AUDIO_ROOT = Path(__file__).resolve().parent.parent / "assets" / "audio"
CATALOG_PATH = AUDIO_ROOT / "catalog.json"
MUSIC_SLOTS = ("menu", "exploration", "combat_1", "combat_2", "combat_3")
EXTENSIONS = frozenset({".wav", ".ogg", ".mp3", ".flac"})


@dataclass(frozen=True)
class SoundSpec:
    file: Path
    near_m: float = 2.0
    max_m: float = 30.0
    gain: float = 1.0
    priority: int = 5
    spatial: bool = True
    loop: bool = False


class AudioCatalog:
    def __init__(self, path=CATALOG_PATH):
        self.path = Path(path)
        self.root = self.path.parent.resolve()
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.sfx = {}
        self.available_sfx = set()
        for key, row in raw.get("sfx", {}).items():
            file = self.resolve(row["file"])
            near, maximum = float(row.get("near_m", 2)), float(row.get("max_m", 30))
            if not 0 <= near < maximum:
                raise ValueError(f"invalid audio range: {key}")
            self.sfx[key] = SoundSpec(file, near, maximum, float(row.get("gain", 1)),
                                      int(row.get("priority", 5)), bool(row.get("spatial", True)),
                                      bool(row.get("loop", False)))
            if file.is_file():
                self.available_sfx.add(key)
        self.themes = {
            name: {slot: self.resolve(track) for slot, track in rows.items() if slot in MUSIC_SLOTS}
            for name, rows in raw.get("themes", {}).items()
        }
        self.cues = raw.get("cues", {})
        self.music_files = tuple(sorted(path.resolve() for path in (self.root / "music").glob("*")
                                        if path.suffix.lower() in EXTENSIONS))

    def resolve(self, name):
        path = (self.root / name).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("audio path escapes catalog directory")
        return path

    def choice(self, theme, slot, overrides=None):
        override = (overrides or {}).get(slot)
        if override:
            try:
                path = self.resolve(override)
            except (TypeError, ValueError):
                path = None
            if path is not None and path.is_file():
                return path
        path = self.themes.get(theme, self.themes.get("default", {})).get(slot)
        return path if path is not None and path.is_file() else None

    def sfx_choice(self, *keys):
        return next((key for key in keys if key in self.available_sfx), None)

    def relative(self, path):
        return Path(path).resolve().relative_to(self.root).as_posix()
