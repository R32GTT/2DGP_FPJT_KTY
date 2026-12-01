"""Small FMOD Core 2.04 C ABI bridge for a local or bundled Windows x64 DLL."""

from contextlib import contextmanager
from ctypes import POINTER, WinDLL, byref, c_char_p, c_float, c_int, c_uint, c_void_p
from pathlib import Path
import sys


DLL_PATH = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent)) / "fmod.dll"
FMOD_VERSION = 0x00020400
FMOD_2D = 0x00000008
FMOD_LOOP_OFF = 0x00000001
FMOD_LOOP_NORMAL = 0x00000002
FMOD_CREATESTREAM = 0x00000080
FMOD_CREATESAMPLE = 0x00000100
FMOD_NONBLOCKING = 0x00010000
FMOD_DSP_TYPE_MULTIBAND_EQ = 32
FMOD_EQ_LOWPASS_24DB = 2


class FmodError(RuntimeError):
    def __init__(self, message, result=None):
        super().__init__(message)
        self.result = result


class FmodEngine:
    native_streams = True

    def __init__(self, *, max_voices=128, dll_path=DLL_PATH):
        path = Path(dll_path)
        if not path.is_file():
            raise FileNotFoundError(f"FMOD DLL not found: {path}")
        self._ole32 = WinDLL("ole32")
        self._ole32.CoInitializeEx.argtypes = (c_void_p, c_uint)
        self._ole32.CoInitializeEx.restype = c_int
        self._ole32.CoUninitialize.argtypes = ()
        self._ole32.CoUninitialize.restype = None
        result = self._ole32.CoInitializeEx(None, 2)
        self._com_main = result in (0, 1)
        if result not in (0, 1, -2147417850):
            raise FmodError(f"CoInitializeEx failed: {result}")
        self.system = c_void_p()
        try:
            self.dll = WinDLL(str(path))
            self._bind_functions()
            self.max_voices = max_voices
            self._check("FMOD_System_Create", byref(self.system), FMOD_VERSION)
            self._check("FMOD_System_Init", self.system, max_voices, 0, None)
            self.groups = {}
            for name in ("world", "music", "ui"):
                group = c_void_p()
                self._check("FMOD_System_CreateChannelGroup", self.system, name.encode("ascii"), byref(group))
                self.groups[name] = group
            self.dsps = []
            for name in ("world", "music"):
                dsp = c_void_p()
                self._check("FMOD_System_CreateDSPByType", self.system, FMOD_DSP_TYPE_MULTIBAND_EQ,
                            byref(dsp))
                self._check("FMOD_DSP_SetParameterInt", dsp, 0, FMOD_EQ_LOWPASS_24DB)
                self._check("FMOD_DSP_SetParameterFloat", dsp, 1, c_float(22000))
                self._check("FMOD_ChannelGroup_AddDSP", self.groups[name], 0, dsp)
                self.dsps.append((name, dsp))
            self._voices = []
            self._sounds = []
            self._streams = []
            self._muffle = -1.0
        except Exception:
            if self.system:
                self._check("FMOD_System_Release", self.system)
            if self._com_main:
                self._ole32.CoUninitialize()
            raise

    def _bind_functions(self):
        pointer = c_void_p
        pointer_out = POINTER(c_void_p)
        signatures = {
            "FMOD_System_Create": (pointer_out, c_uint),
            "FMOD_System_Init": (pointer, c_int, c_uint, pointer),
            "FMOD_System_Update": (pointer,),
            "FMOD_System_Release": (pointer,),
            "FMOD_System_CreateSound": (pointer, c_char_p, c_uint, pointer, pointer_out),
            "FMOD_System_CreateStream": (pointer, c_char_p, c_uint, pointer, pointer_out),
            "FMOD_System_CreateChannelGroup": (pointer, c_char_p, pointer_out),
            "FMOD_System_CreateDSPByType": (pointer, c_int, pointer_out),
            "FMOD_System_PlaySound": (pointer, pointer, pointer, c_int, pointer_out),
            "FMOD_Sound_GetOpenState": (pointer, POINTER(c_int), POINTER(c_uint), POINTER(c_int), POINTER(c_int)),
            "FMOD_Sound_Release": (pointer,),
            "FMOD_Channel_SetVolume": (pointer, c_float),
            "FMOD_Channel_SetPan": (pointer, c_float),
            "FMOD_Channel_SetPaused": (pointer, c_int),
            "FMOD_Channel_SetMode": (pointer, c_uint),
            "FMOD_Channel_Stop": (pointer,),
            "FMOD_Channel_IsPlaying": (pointer, POINTER(c_int)),
            "FMOD_ChannelGroup_SetVolume": (pointer, c_float),
            "FMOD_ChannelGroup_AddDSP": (pointer, c_int, pointer),
            "FMOD_ChannelGroup_RemoveDSP": (pointer, pointer),
            "FMOD_ChannelGroup_Release": (pointer,),
            "FMOD_DSP_SetParameterInt": (pointer, c_int, c_int),
            "FMOD_DSP_SetParameterFloat": (pointer, c_int, c_float),
            "FMOD_DSP_Release": (pointer,),
        }
        for name, args in signatures.items():
            function = getattr(self.dll, name)
            function.restype = c_int
            function.argtypes = args

    def _check(self, name, *args):
        result = getattr(self.dll, name)(*args)
        if result:
            raise FmodError(f"{name} failed: FMOD_RESULT {result}", result)

    def load(self, path, *, mono=False):
        sound = c_void_p()
        self._check("FMOD_System_CreateSound", self.system, str(path).encode("utf-8"),
                    FMOD_2D | FMOD_CREATESAMPLE | FMOD_LOOP_OFF, None, byref(sound))
        self._sounds.append(sound)
        return sound

    def play(self, sound, *, gain=1.0, pitch=1.0, position=(0.0, 0.0, -1.0),
             looping=False, relative=True, group="world"):
        channel = c_void_p()
        self._check("FMOD_System_PlaySound", self.system, sound, self.groups[group], 1, byref(channel))
        voice = FmodVoice(self, channel)
        try:
            voice.gain = gain
            voice.position = position
            if looping:
                self._check("FMOD_Channel_SetMode", channel, FMOD_LOOP_NORMAL)
            self._check("FMOD_Channel_SetPaused", channel, 0)
        except Exception:
            voice.stop()
            raise
        self._voices.append(voice)
        return voice

    def prepare_stream(self, path):
        sound = c_void_p()
        self._check("FMOD_System_CreateStream", self.system, str(path).encode("utf-8"),
                    FMOD_2D | FMOD_CREATESTREAM | FMOD_NONBLOCKING | FMOD_LOOP_NORMAL,
                    None, byref(sound))
        stream = FmodStream(self, sound)
        self._streams.append(stream)
        return stream

    @property
    def voices(self):
        self._voices = [voice for voice in self._voices if not voice.closed]
        return tuple(self._voices)

    def update(self):
        self._check("FMOD_System_Update", self.system)
        for stream in self._streams:
            stream.release_when_ready()
        self._streams = [stream for stream in self._streams if not stream._released]

    def set_muffle(self, amount):
        if abs(amount - self._muffle) < 0.005:
            return
        self._muffle = amount
        cutoff = 22000 * (1 - amount) + 1100 * amount
        for name, dsp in self.dsps:
            self._check("FMOD_DSP_SetParameterFloat", dsp, 1, c_float(cutoff))
            self._check("FMOD_ChannelGroup_SetVolume", self.groups[name], c_float(1 - 0.35 * amount))

    @contextmanager
    def activate(self):
        yield self

    @contextmanager
    def worker_context(self):
        result = self._ole32.CoInitializeEx(None, 0)
        if result not in (0, 1, -2147417850):
            raise FmodError(f"worker CoInitializeEx failed: {result}")
        try:
            yield
        finally:
            if result in (0, 1):
                self._ole32.CoUninitialize()

    def close(self):
        if not self.system:
            return
        streams, self._streams = list(getattr(self, "_streams", [])), []
        for stream in streams:
            try:
                stream.close()
            except Exception:
                pass
            try:
                stream.release_when_ready()
            except Exception:
                pass
        voices, self._voices = list(getattr(self, "_voices", [])), []
        for voice in voices:
            try:
                voice.stop()
            except Exception:
                pass
        sounds, self._sounds = list(getattr(self, "_sounds", [])), []
        for sound in sounds:
            try:
                self._check("FMOD_Sound_Release", sound)
            except Exception:
                pass
        dsps, self.dsps = list(getattr(self, "dsps", [])), []
        for name, dsp in dsps:
            group = getattr(self, "groups", {}).get(name)
            if group is not None:
                try:
                    self._check("FMOD_ChannelGroup_RemoveDSP", group, dsp)
                except Exception:
                    pass
            try:
                self._check("FMOD_DSP_Release", dsp)
            except Exception:
                pass
        for group in list(getattr(self, "groups", {}).values()):
            try:
                self._check("FMOD_ChannelGroup_Release", group)
            except Exception:
                pass
        try:
            self._check("FMOD_System_Release", self.system)
        except Exception:
            pass
        finally:
            self.system = c_void_p()
        if self._com_main:
            try:
                self._ole32.CoUninitialize()
            except Exception:
                pass
            self._com_main = False

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


class FmodVoice:
    def __init__(self, engine, channel):
        self.engine = engine
        self.channel = channel
        self.source = self
        self._closed = False
        self._gain = 1.0
        self._position = (0.0, 0.0, -1.0)

    @property
    def closed(self):
        if self._closed:
            return True
        playing = c_int()
        result = self.engine.dll.FMOD_Channel_IsPlaying(self.channel, byref(playing))
        return result != 0 or playing.value == 0

    @property
    def gain(self):
        return self._gain

    @gain.setter
    def gain(self, value):
        self._gain = value
        self.engine._check("FMOD_Channel_SetVolume", self.channel, c_float(value))

    @property
    def position(self):
        return self._position

    @position.setter
    def position(self, value):
        self._position = value
        self.engine._check("FMOD_Channel_SetPan", self.channel,
                           c_float(max(-1.0, min(1.0, value[0] / 1.5))))

    @property
    def rolloff_factor(self):
        return 0.0

    @rolloff_factor.setter
    def rolloff_factor(self, _value):
        pass

    @property
    def direct_filter(self):
        return None

    @direct_filter.setter
    def direct_filter(self, _value):
        pass

    def stop(self):
        if self._closed:
            return
        self._closed = True
        try:
            self.engine._check("FMOD_Channel_Stop", self.channel)
        except Exception:
            # A stolen or already-finished channel must not kill the audio thread.
            pass


class FmodStream:
    def __init__(self, engine, sound):
        self.engine = engine
        self.sound = sound
        self.channel = None
        self.source = self
        self.gain = 0.0
        self._closed = False
        self._released = False

    @property
    def ready(self):
        state, percent = c_int(), c_uint()
        self.engine._check("FMOD_Sound_GetOpenState", self.sound, byref(state), byref(percent), None, None)
        if state.value == 2:
            raise FmodError("FMOD stream failed to open")
        return state.value == 0

    def resume(self):
        if self.channel is None:
            channel = c_void_p()
            self.engine._check("FMOD_System_PlaySound", self.engine.system, self.sound,
                               self.engine.groups["music"], 1, byref(channel))
            self.channel = channel
            self.engine._check("FMOD_Channel_SetVolume", channel, c_float(self.gain))
        self.engine._check("FMOD_Channel_SetPaused", self.channel, 0)

    def update(self):
        if self.channel is not None:
            self.engine._check("FMOD_Channel_SetVolume", self.channel, c_float(self.gain))

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self.channel is not None:
            try:
                self.engine._check("FMOD_Channel_Stop", self.channel)
            except Exception:
                # The channel may already have been stolen by FMOD.
                pass
        self.release_when_ready()

    def release_when_ready(self):
        if not self._closed or self._released:
            return
        state = c_int()
        try:
            result = self.engine.dll.FMOD_Sound_GetOpenState(self.sound, byref(state), None, None, None)
        except Exception:
            return
        if result == 0 and state.value not in (0, 2):
            return
        try:
            self.engine._check("FMOD_Sound_Release", self.sound)
        except Exception:
            return
        self._released = True
