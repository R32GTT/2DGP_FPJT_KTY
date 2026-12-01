"""Single-owner audio thread: game objects never enter native audio code."""

from collections import deque
import heapq
import math
from queue import Empty, Full, Queue
from threading import Event, Thread
from time import monotonic

from .audio_catalog import AudioCatalog, MUSIC_SLOTS


SOUND_SPEED_MPS = 343.0
MAX_COMMANDS = 2048
MAX_PENDING_SFX = 512
COMBAT_STATES = frozenset({"combat", "combat_guard", "retreat", "radio", "search"})


def spatial_mix(spec, source, listener, source_floor, listener_floor):
    """Hard range cutoff with a smooth tail; coordinates are metres, not pixels."""
    if spec.spatial and source_floor != listener_floor:
        return None
    if not spec.spatial:
        return spec.gain, 0.0, 0.0
    dx, dy = source[0] - listener[0], source[1] - listener[1]
    distance_sq = dx * dx + dy * dy
    if distance_sq >= spec.max_m * spec.max_m:
        return None
    distance = math.sqrt(distance_sq)
    fraction = max(0.0, min(1.0, (distance - spec.near_m) / (spec.max_m - spec.near_m)))
    fade = 1 - fraction * fraction * (3 - 2 * fraction)
    pan = max(-1.0, min(1.0, dx / max(spec.near_m, distance)))
    return spec.gain * fade, pan, distance


class AudioController:
    """Main-thread facade. Only immutable snapshots and events cross the queue."""

    def __init__(self, settings, catalog=None):
        self.catalog = catalog or AudioCatalog()
        self.settings = settings
        self.commands = Queue(maxsize=MAX_COMMANDS)
        self.stopping = Event()
        self.ready = Event()
        self.error = None
        self.native_engine = None
        self.backend = "fmod"
        self.worker = None
        self._simulation = None
        self._next_snapshot = 0.0
        self._shots = deque()
        self._pressure_at = 0.0
        self._pending_sfx = deque(maxlen=MAX_PENDING_SFX)
        self.dropped_commands = 0
        self.dropped_sfx = 0
        from .fmod_native import FmodEngine
        try:
            self.native_engine = FmodEngine(max_voices=128)
        except Exception as error:
            self.error = f"FMOD initialization failed: {type(error).__name__}: {error}"
            self.ready.set()
            return
        self.worker = Thread(target=self._run, name="audio-control", daemon=True)
        self.worker.start()
        self._send(("settings", settings.audio_theme, dict(settings.music_slots),
                    float(settings.music_volume), float(settings.sfx_volume), True))

    def _send(self, command):
        if self.stopping.is_set():
            return
        try:
            self.commands.put_nowait(command)
        except Full:
            # Audio overload must never stall simulation or input.
            self.dropped_commands += 1

    def _flush_sfx(self):
        if not self._pending_sfx:
            return
        pending = tuple(self._pending_sfx)
        self._pending_sfx.clear()
        self._send(("sfx_batch", pending))

    def bind(self, simulation):
        if self._simulation is not None and self._simulation.events.on_emit == self.observe:
            self._simulation.events.on_emit = None
        self._simulation = simulation
        self._shots.clear()
        self._pending_sfx.clear()
        self._pressure_at = 0.0
        self._send(("reset",))
        if simulation is not None:
            simulation.events.on_emit = self.observe
            self.snapshot(simulation, force=True)

    def observe(self, event):
        kind, data = event.kind, event.data
        key, position, delay = None, event.position, 0.0
        if kind == "weapon_fired":
            variant = f"shot_{data.get('weapon')}" + ("_suppressed" if data.get("suppressed") else "")
            key = self.catalog.sfx_choice(variant, "shot_suppressed" if data.get("suppressed") else "shot")
            position = data.get("muzzle", position)
            self._shots.append(monotonic())
        elif kind == "bullet_pass":
            key = "bullet_pass"
            delay = max(0.0, float(data.get("travel_s", 0)))
            self._pressure_at = monotonic()
        elif kind == "impact":
            variant = f"impact_{data.get('surface')}"
            key = self.catalog.sfx_choice(variant, "impact")
            delay = max(0.0, float(data.get("travel_s", 0)))
        elif kind == "damaged":
            key = "hurt"
            if event.source == "player":
                self._pressure_at = monotonic()
        elif kind == "footstep":
            surface = data.get("surface")
            key = self.catalog.sfx_choice(f"footstep_{surface}" if surface else None, "footstep")
        elif kind == "explosion_audio":
            key = "explosion"
        elif kind in {"door_changed", "door_opened"}:
            key = "door"
        elif kind == "reload_step_started":
            weapon, stage = data.get("weapon"), data.get("stage")
            key = self.catalog.sfx_choice(f"reload_{weapon}_{stage}", f"reload_{weapon}",
                                          f"reload_{stage}", "reload")
        if key is not None:
            if len(self._pending_sfx) >= MAX_PENDING_SFX:
                self.dropped_sfx += 1
            self._pending_sfx.append(("sfx", key, tuple(position), data.get("floor", 0), delay,
                                      event.source == "player" and kind == "weapon_fired"))

    def play_ui(self, key="ui"):
        self._send(("sfx", key, (0.0, 0.0), 0, 0.0, True))

    def set_scene(self, scene):
        self._send(("scene", scene))

    def set_paused(self, paused):
        self._send(("pause", bool(paused)))

    def apply_settings(self, *, immediate=True):
        s = self.settings
        self._send(("settings", s.audio_theme, dict(s.music_slots),
                    float(s.music_volume), float(s.sfx_volume), bool(immediate)))

    def snapshot(self, simulation, *, force=False):
        self._flush_sfx()
        now = monotonic()
        if not force and now < self._next_snapshot:
            return
        self._next_snapshot = now + 0.1
        player = simulation.player
        nearby = [actor for actor in simulation.guards
                  if actor.hp > 0 and actor.position.floor == player.position.floor
                  and (actor.xy[0] - player.xy[0]) ** 2 + (actor.xy[1] - player.xy[1]) ** 2 < 24 ** 2]
        engaged = sum(actor.state in COMBAT_STATES for actor in nearby)
        while self._shots and now - self._shots[0] > 8:
            self._shots.popleft()
        shots = len(self._shots)
        pressured = now - self._pressure_at < 5
        if not engaged and not shots and not pressured:
            tier = 0
        elif engaged >= 4 and (shots >= 4 or pressured):
            tier = 3
        elif engaged >= 2 or shots >= 3 or pressured:
            tier = 2
        else:
            tier = 1
        emitters = tuple(
            [("vehicle", truck.id, (truck.x, truck.y), 0)
             for truck in simulation.transports.display_trucks if not truck.stopped]
            + [("alarm", str(region), alarm.position, 0)
               for region, alarm in simulation.alarms.items()]
        )
        self._send(("world", tuple(player.xy), player.position.floor, tier, emitters))

    def close(self):
        if self._simulation is not None and self._simulation.events.on_emit == self.observe:
            self._simulation.events.on_emit = None
        self._simulation = None
        self._pending_sfx.clear()
        self.stopping.set()
        try:
            self.commands.put_nowait(("stop",))
        except Full:
            pass
        if self.worker is not None:
            self.worker.join(timeout=2)
        if self.native_engine is not None and (self.worker is None or not self.worker.is_alive()):
            try:
                self.native_engine.close()
            except Exception as error:
                if self.error is None:
                    self.error = f"FMOD close failed: {type(error).__name__}: {error}"

    def _run(self):
        try:
            with self.native_engine.worker_context():
                runtime = _Runtime(self.native_engine, self.catalog, self.commands, self.stopping)
                self.ready.set()
                runtime.run()
        except Exception as error:
            self.error = f"{type(error).__name__}: {error}"
            self.ready.set()


class _Runtime:
    def __init__(self, engine, catalog, commands, stopping):
        self.engine, self.catalog, self.commands, self.stopping = engine, catalog, commands, stopping
        self.samples = {}
        self.sample_errors = []
        for key in catalog.available_sfx:
            spec = catalog.sfx[key]
            try:
                self.samples[key] = engine.load(spec.file, mono=spec.spatial)
            except Exception as error:
                self.sample_errors.append(f"{key}: {type(error).__name__}: {error}")
        self.listener = (0.0, 0.0)
        self.floor = 0
        self.scene = "menu"
        self.tier = 0
        self.paused = False
        self.theme = "default"
        self.overrides = {}
        self.music_volume = self.sfx_volume = 1.0
        self.world_clock = 0.0
        self.scheduled = []
        self.sequence = 0
        self.music = []
        self.prefetched = None
        self.decoder_candidate = None
        self.music_request = None
        self.music_failed_path = None
        self.music_failed_until = 0.0
        self.last_music_switch = 0.0
        self.loops = {}
        self.voice_priority = {}
        self.voice_order = {}
        self.voice_sequence = 0
        self.emitters = {}
        self.muffle = 0.0
        self.last_tick = monotonic()
        self.last_error = None

    def run(self):
        try:
            while not self.stopping.is_set():
                now = monotonic()
                delta = min(0.1, now - self.last_tick)
                self.last_tick = now
                if not self.paused:
                    self.world_clock += delta
                try:
                    command = self.commands.get(timeout=0.01)
                except Empty:
                    command = None
                if command is not None:
                    self._safe_command(command, now)
                    for _ in range(255):
                        try:
                            command = self.commands.get_nowait()
                        except Empty:
                            break
                        self._safe_command(command, now)
                try:
                    self._tick(monotonic(), delta)
                except Exception as error:
                    self.last_error = f"{type(error).__name__}: {error}"
        finally:
            with self.engine.activate():
                for row in list(self.music):
                    try:
                        row["stream"].close()
                    except Exception:
                        pass
                self.music.clear()
                if self.prefetched is not None:
                    try:
                        self.prefetched[1].close()
                    except Exception:
                        pass
                if self.decoder_candidate is not None:
                    try:
                        self.decoder_candidate[1].close()
                    except Exception:
                        pass
                for voice in list(self.loops.values()):
                    try:
                        voice.stop()
                    except Exception:
                        pass
                self.loops.clear()

    def _safe_command(self, command, now):
        try:
            self._command(command, now)
        except Exception as error:
            self.last_error = f"{type(error).__name__}: {error}"

    def _command(self, command, now):
        kind = command[0]
        if kind == "stop":
            self.stopping.set()
        elif kind == "reset":
            self.scheduled.clear()
            for voice in list(self.loops.values()):
                voice.stop()
            self.loops.clear()
            self.voice_priority.clear()
            self.voice_order.clear()
            self.emitters.clear()
            for voice in self.engine.voices:
                voice.stop()
        elif kind == "scene":
            self.scene = command[1]
            if self.scene == "game":
                self.tier = 0
            self._request_music(now, force=True)
        elif kind == "pause":
            self.paused = command[1]
        elif kind == "settings":
            _, self.theme, self.overrides, self.music_volume, self.sfx_volume, force = command
            self._request_music(now, force=force)
        elif kind == "world":
            _, self.listener, self.floor, self.tier, emitters = command
            self.emitters = {(key, identifier): (position, floor)
                             for key, identifier, position, floor in emitters}
            if self.scene == "game":
                self._request_music(now)
        elif kind == "sfx":
            self._queue_sfx(*command[1:])
        elif kind == "sfx_batch":
            for item in command[1]:
                try:
                    self._queue_sfx(*item[1:])
                except Exception as error:
                    self.last_error = f"{type(error).__name__}: {error}"

    def _queue_sfx(self, key, position, floor, travel, immediate):
        spec = self.catalog.sfx.get(key)
        if spec is None or key not in self.samples:
            return
        if not spec.spatial:
            self._play_sfx(key, position, floor, immediate=True)
            return
        distance = 0.0 if immediate else math.dist(position, self.listener)
        if not immediate and (floor != self.floor or distance >= spec.max_m):
            return
        due = self.world_clock + (0.0 if immediate else travel + distance / SOUND_SPEED_MPS)
        self.sequence += 1
        heapq.heappush(self.scheduled, (due, self.sequence, key, position, floor, immediate))

    def _close_prefetched(self):
        if self.prefetched is not None:
            try:
                self.prefetched[1].close()
            except Exception:
                pass
            self.prefetched = None

    def _close_decoder_candidate(self):
        if self.decoder_candidate is not None:
            try:
                self.decoder_candidate[1].close()
            except Exception:
                pass
            self.decoder_candidate = None

    def _request_music(self, now, *, force=False):
        slot = "menu" if self.scene == "menu" else (
            "exploration" if self.tier == 0 else f"combat_{self.tier}")
        path = self.catalog.choice(self.theme, slot, self.overrides)
        if path is None:
            return
        if self.music_failed_path == path and now < self.music_failed_until:
            return
        current = self.music[-1] if self.music else None
        if current is not None and current["path"] == path:
            self.music_request = None
            self._close_prefetched()
            self._close_decoder_candidate()
            return
        if self.music_request is not None and self.music_request[0] == path and not force:
            return
        due = now
        if current is not None and not force:
            due = max(now, self.last_music_switch + 6.0)
            try:
                cue = self.catalog.cues.get(self.catalog.relative(current["path"]), {})
            except Exception:
                cue = {}
            bpm, bars = cue.get("bpm"), cue.get("bars", 4)
            if bpm and bars:
                period = 60.0 / float(bpm) * 4 * int(bars)
                phase = max(0.0, due - current["started"] - float(cue.get("offset_s", 0)))
                due = current["started"] + float(cue.get("offset_s", 0)) + math.ceil(phase / period) * period
            due = min(due, now + 8.0)
        self.music_request = (path, slot, due)
        if self.prefetched is None or self.prefetched[0] != path:
            self._close_prefetched()
            if self.decoder_candidate is None or self.decoder_candidate[0] != path:
                self._close_decoder_candidate()
                try:
                    self.decoder_candidate = (path, self.engine.prepare_stream(path))
                except Exception as error:
                    self.last_error = f"{type(error).__name__}: {error}"
                    self.music_request = None
                    self.music_failed_path = path
                    self.music_failed_until = now + 5.0

    def _start_music(self, path, slot, now):
        if self.prefetched is None or self.prefetched[0] != path:
            return False
        stream = self.prefetched[1]
        self.prefetched = None
        try:
            with self.engine.activate():
                stream.resume()
        except Exception as error:
            self.last_error = f"{type(error).__name__}: {error}"
            try:
                stream.close()
            except Exception:
                pass
            self.music_failed_path = path
            self.music_failed_until = now + 5.0
            return False
        for row in self.music:
            row["fade_out"] = now
        self.music.append({"path": path, "slot": slot, "stream": stream,
                           "started": now, "fade_out": None})
        self.last_music_switch = now
        return True

    def _tick(self, now, delta):
        if self.decoder_candidate is not None:
            path, decoder = self.decoder_candidate
            try:
                if decoder.ready:
                    self.prefetched = (path, decoder)
                    self.decoder_candidate = None
            except Exception as error:
                self.last_error = f"{type(error).__name__}: {error}"
                try:
                    decoder.close()
                except Exception:
                    pass
                self.decoder_candidate = None
                self.music_request = None
        target = 1.0 if self.paused else 0.0
        self.muffle += max(-delta / 0.22, min(delta / 0.22, target - self.muffle))
        try:
            self.engine.set_muffle(self.muffle)
        except Exception as error:
            self.last_error = f"{type(error).__name__}: {error}"
        if not self.paused:
            while self.scheduled and self.scheduled[0][0] <= self.world_clock:
                _, _, key, position, floor, immediate = heapq.heappop(self.scheduled)
                try:
                    self._play_sfx(key, position, floor, immediate=immediate)
                except Exception as error:
                    self.last_error = f"{type(error).__name__}: {error}"
        self._update_loops()
        if (self.music_request is not None and self.prefetched is not None
                and now >= self.music_request[2]):
            path, slot, _ = self.music_request
            self.music_request = None
            self._start_music(path, slot, now)
        with self.engine.activate():
            for row in list(self.music):
                stream = row["stream"]
                if row["fade_out"] is None:
                    fade = min(1.0, (now - row["started"]) / 1.5)
                else:
                    fade = max(0.0, 1.0 - (now - row["fade_out"]) / 1.5)
                stream.source.gain = self.music_volume * fade
                try:
                    stream.update()
                except Exception as error:
                    self.last_error = f"{type(error).__name__}: {error}"
                    try:
                        stream.close()
                    except Exception:
                        pass
                    self.music.remove(row)
                    continue
                if row["fade_out"] is not None and fade == 0.0:
                    try:
                        stream.close()
                    except Exception:
                        pass
                    self.music.remove(row)
        try:
            self.engine.update()
        except Exception as error:
            self.last_error = f"{type(error).__name__}: {error}"
        if int(now * 10) != int((now - delta) * 10):
            live = set(self.engine.voices)
            self.voice_priority = {voice: priority for voice, priority in self.voice_priority.items()
                                   if voice in live}
            self.voice_order = {voice: order for voice, order in self.voice_order.items()
                                if voice in live}

    def _forget_voice(self, voice):
        self.voice_priority.pop(voice, None)
        self.voice_order.pop(voice, None)
        for identifier, loop_voice in list(self.loops.items()):
            if loop_voice is voice:
                del self.loops[identifier]

    def _play_sfx(self, key, position, floor, *, immediate=False, looping=False):
        spec = self.catalog.sfx[key]
        mix = (spec.gain, 0.0, 0.0) if immediate else spatial_mix(spec, position, self.listener, floor, self.floor)
        if mix is None:
            return None
        gain, pan, _ = mix
        if gain <= 0.001:
            return None
        voices = self.engine.voices
        if len(voices) >= self.engine.max_voices:
            victim = min(voices, key=lambda voice: (self.voice_priority.get(voice, 0),
                                                    self.voice_order.get(voice, 0)))
            if self.voice_priority.get(victim, 0) > spec.priority:
                return None
            victim.stop()
            self._forget_voice(victim)
        try:
            options = {"gain": gain * self.sfx_volume,
                       "position": (pan * 1.5, 0, -1), "relative": True, "looping": looping}
            options["group"] = "ui" if key in {"ui", "inventory"} else "world"
            voice = self.engine.play(self.samples[key], **options)
        except Exception as error:
            self.last_error = f"{type(error).__name__}: {error}"
            return None
        with self.engine.activate():
            voice.source.rolloff_factor = 0.0
        self.voice_sequence += 1
        self.voice_priority[voice] = spec.priority
        self.voice_order[voice] = self.voice_sequence
        return voice

    def _update_loops(self):
        for identifier, voice in list(self.loops.items()):
            if identifier not in self.emitters:
                voice.stop()
                self._forget_voice(voice)
                self.loops.pop(identifier, None)
        for identifier, (position, floor) in list(self.emitters.items()):
            key = identifier[0]
            spec = self.catalog.sfx.get(key)
            if spec is None or key not in self.samples:
                continue
            mix = spatial_mix(spec, position, self.listener, floor, self.floor)
            voice = self.loops.get(identifier)
            if mix is None or mix[0] <= 0.005:
                if voice is not None:
                    voice.stop()
                    self._forget_voice(voice)
                    self.loops.pop(identifier, None)
                continue
            if voice is None:
                voice = self._play_sfx(key, position, floor, looping=True)
                if voice is None:
                    continue
                self.loops[identifier] = voice
            try:
                with self.engine.activate():
                    voice.source.gain = mix[0] * self.sfx_volume
                    voice.source.position = (mix[1] * 1.5, 0, -1)
            except Exception as error:
                self.last_error = f"{type(error).__name__}: {error}"
                voice.stop()
                self._forget_voice(voice)
                self.loops.pop(identifier, None)
