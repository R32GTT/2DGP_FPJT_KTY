"""Keep Pico2D's SDL mixer off the real device; OpenAL owns game audio."""

import os


def open_canvas(pico, *args, **kwargs):
    previous = os.environ.get("SDL_AUDIODRIVER")
    os.environ["SDL_AUDIODRIVER"] = "dummy"
    try:
        pico.open_canvas(*args, **kwargs)
    finally:
        if previous is None:
            os.environ.pop("SDL_AUDIODRIVER", None)
        else:
            os.environ["SDL_AUDIODRIVER"] = previous
