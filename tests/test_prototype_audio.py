"""오디오 핸들 정리와 이벤트 묶음의 회귀 검증."""

from collections import deque
from contextlib import nullcontext
from ctypes import c_void_p
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from threading import Event
import unittest

from prototype.audio_runtime import AudioController, MAX_PENDING_SFX, _Runtime
from prototype.audio_catalog import SoundSpec
from prototype.fmod_native import FmodEngine, FmodError, FmodStream, FmodVoice


class _FailingEngine:
    def _check(self, name, *args):
        raise FmodError(f"{name} failed: FMOD_RESULT 3", 3)


class _StreamDLL:
    def FMOD_Sound_GetOpenState(self, sound, state, percent, a, b):
        state._obj.value = 0
        return 0


class _StreamEngine:
    def __init__(self):
        self.dll = _StreamDLL()
        self.calls = []
        self.released = False

    def _check(self, name, *args):
        self.calls.append(name)
        if name == "FMOD_Channel_Stop":
            raise FmodError("FMOD_Channel_Stop failed: FMOD_RESULT 3", 3)
        if name == "FMOD_Sound_Release":
            self.released = True


class _BrokenStream:
    def __init__(self):
        self.closed = False
        self.released = False

    def close(self):
        self.closed = True
        raise FmodError("stream close failed", 3)

    def release_when_ready(self):
        self.released = True
        raise FmodError("stream release failed", 3)


class _GoodStream:
    def __init__(self):
        self.closed = False
        self.released = False

    def close(self):
        self.closed = True

    def release_when_ready(self):
        self.released = True


class AudioCleanupTests(unittest.TestCase):
    def test_voice_stop_marks_closed_even_when_native_stop_fails(self):
        voice = FmodVoice(_FailingEngine(), c_void_p())
        voice.stop()
        self.assertTrue(voice._closed)
        voice.stop()  # 멱등이어야 한다.

    def test_stream_close_releases_sound_even_when_channel_stop_fails(self):
        engine = _StreamEngine()
        stream = FmodStream(engine, c_void_p(1))
        stream.channel = c_void_p(2)
        stream.close()
        self.assertTrue(stream._closed)
        self.assertTrue(stream._released)
        self.assertIn("FMOD_Sound_Release", engine.calls)

    def test_engine_close_continues_after_a_broken_stream_and_sound(self):
        engine = object.__new__(FmodEngine)
        engine.system = c_void_p(1)
        engine._streams = [_BrokenStream(), _GoodStream()]
        engine._voices = []
        engine._sounds = [c_void_p(1), c_void_p(2)]
        engine.dsps = []
        engine.groups = {}
        engine._com_main = False
        calls = []

        def check(name, *args):
            calls.append(name)
            if name == "FMOD_Sound_Release" and calls.count(name) == 1:
                raise FmodError("FMOD_Sound_Release failed: FMOD_RESULT 3", 3)

        engine._check = check
        engine.close()
        self.assertEqual(calls.count("FMOD_Sound_Release"), 2)
        self.assertIn("FMOD_System_Release", calls)
        self.assertFalse(engine.system.value)


class AudioBatchTests(unittest.TestCase):
    def test_observe_flushes_one_batch_per_frame(self):
        controller = AudioController.__new__(AudioController)
        controller.catalog = SimpleNamespace(sfx_choice=lambda *keys: "shot")
        controller.commands = Queue(maxsize=8)
        controller.stopping = Event()
        controller._pending_sfx = deque(maxlen=MAX_PENDING_SFX)
        controller._shots = deque()
        controller._pressure_at = 0.0
        controller.dropped_commands = 0
        controller.dropped_sfx = 0
        event = SimpleNamespace(kind="weapon_fired", source="player", position=(0.0, 0.0),
                                data={"weapon": "ar_a", "suppressed": False,
                                      "muzzle": (1.0, 2.0), "floor": 0})
        controller.observe(event)
        self.assertTrue(controller.commands.empty())
        controller._flush_sfx()
        command = controller.commands.get_nowait()
        self.assertEqual(command[0], "sfx_batch")
        self.assertEqual(len(command[1]), 1)
        self.assertEqual(command[1][0][1], "shot")


class _FakeVoice:
    def __init__(self):
        self.source = SimpleNamespace(rolloff_factor=0.0)
        self.stopped = False

    def stop(self):
        self.stopped = True


class _FakeVoiceEngine:
    def __init__(self):
        self.max_voices = 1
        self._voices = []

    @property
    def voices(self):
        return tuple(self._voices)

    def play(self, *args, **kwargs):
        voice = _FakeVoice()
        self._voices.append(voice)
        return voice

    def activate(self):
        return nullcontext()


class AudioVoiceTests(unittest.TestCase):
    def test_full_pool_replaces_oldest_same_priority_voice(self):
        runtime = object.__new__(_Runtime)
        runtime.catalog = SimpleNamespace(sfx={
            "shot": SoundSpec(Path("shot.wav"), gain=1.0, priority=9, spatial=False)})
        runtime.engine = _FakeVoiceEngine()
        runtime.samples = {"shot": object()}
        runtime.voice_priority = {}
        runtime.voice_order = {}
        runtime.voice_sequence = 0
        runtime.loops = {}
        runtime.sfx_volume = 1.0
        runtime.last_error = None
        first = runtime._play_sfx("shot", (0.0, 0.0), 0, immediate=True)
        second = runtime._play_sfx("shot", (0.0, 0.0), 0, immediate=True)
        self.assertTrue(first.stopped)
        self.assertEqual(runtime.voice_priority[second], 9)
        self.assertNotIn(first, runtime.voice_priority)


if __name__ == "__main__":
    unittest.main()
