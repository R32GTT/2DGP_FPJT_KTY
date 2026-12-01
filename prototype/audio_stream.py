"""Bounded music decoder; disk reads never run on the game or audio control thread."""

from queue import Empty, Full, Queue
from threading import Event, Thread


class AsyncMusicDecoder:
    chunk_frames = 4096

    def __init__(self, path, *, queue_depth=16):
        self.path = path
        self.ready = Event()
        self.stopping = Event()
        self.error = None
        self.format = None
        self.sample_rate = None
        self._chunks = Queue(maxsize=queue_depth)
        self._remaining = b""
        self.thread = Thread(target=self._decode, name="music-decode", daemon=True)
        self.thread.start()

    @property
    def buffered_chunks(self):
        return self._chunks.qsize()

    def _decode(self):
        try:
            import soundfile as sf
            from openal_py import AudioFormat
            with sf.SoundFile(self.path) as file:
                if file.channels not in (1, 2) or file.frames == 0:
                    raise ValueError("music must contain mono or stereo samples")
                self.format = AudioFormat.MONO16 if file.channels == 1 else AudioFormat.STEREO16
                self.sample_rate = file.samplerate
                self.ready.set()
                while not self.stopping.is_set():
                    pcm = file.read(self.chunk_frames, dtype="int16", always_2d=True)
                    if not len(pcm):
                        file.seek(0)
                        continue
                    data = pcm.tobytes()
                    while not self.stopping.is_set():
                        try:
                            self._chunks.put(data, timeout=0.05)
                            break
                        except Full:
                            pass
        except Exception as error:
            self.error = error
            self.ready.set()

    def read_frames(self, frames):
        if self.error is not None:
            raise self.error
        if not self._remaining:
            try:
                self._remaining = self._chunks.get_nowait()
            except Empty:
                return None
        length = min(len(self._remaining), frames * self.format.bytes_per_frame)
        data, self._remaining = self._remaining[:length], self._remaining[length:]
        return data

    def close(self):
        self.stopping.set()
