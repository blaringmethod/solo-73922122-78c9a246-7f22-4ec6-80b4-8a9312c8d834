"""Thread-safe domain engine for the two-keyboard MIDI drill.

The engine owns the *musical* truth (held physical keys, fixed pitch mapping and
reference counts).  A separate simulated source owns the *audible* truth.  An
outbound gate and connection generations make it possible to withhold commands
and fence commands that belong to a replaced connection.
"""

from __future__ import annotations

import itertools
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

MIN_MIDI_PITCH = 0
MAX_MIDI_PITCH = 127

_KEYBOARD_ALIASES = {
    "1": "kb1",
    "kb1": "kb1",
    "keyboard1": "kb1",
    "keyboard-1": "kb1",
    "key_1": "kb1",
    "left": "kb1",
    "a": "kb1",
    "2": "kb2",
    "kb2": "kb2",
    "keyboard2": "kb2",
    "keyboard-2": "kb2",
    "key_2": "kb2",
    "right": "kb2",
    "b": "kb2",
}

_NOTE_BASE = {"c": 0, "d": 2, "e": 4, "f": 5, "g": 7, "a": 9, "b": 11}


class EngineError(Exception):
    """An error that should be translated to an HTTP response."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


def canonical_keyboard(value: Any) -> str:
    if value is None:
        raise EngineError(422, "keyboard_required", "缺少 keyboard / keyboard_id（可为 1/2、left/right）")
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    key = str(value).strip().lower()
    canonical = _KEYBOARD_ALIASES.get(key)
    if canonical is None:
        raise EngineError(
            422,
            "unknown_keyboard",
            "只支持两把键盘：1/left/a 或 2/right/b",
            {"received": value},
        )
    return canonical


def parse_note(value: Any) -> int:
    """Parse a key/MIDI note number or note name such as C4 / F#3 / Db5.

    Numeric key numbers are not rejected here: the press mapping decides whether
    the resulting pitch is inside MIDI range and must be muted.  Malformed note
    values still raise a 422.
    """

    if value is None or isinstance(value, bool):
        raise EngineError(422, "note_required", "缺少 note/key（通常为 MIDI 音符 0-127）")

    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)

    text = str(value).strip()
    if not text:
        raise EngineError(422, "note_required", "缺少 note/key（通常为 MIDI 音符 0-127）")
    try:
        return int(text)
    except ValueError:
        parsed = _parse_note_name(text)
        if parsed is None:
            raise EngineError(
                422,
                "invalid_note",
                "note 必须是整数或类似 C4、F#3、Db5 的音名；映射后超出 0-127 会静音",
                {"received": value},
            )
        return parsed


def _parse_note_name(text: str) -> Optional[int]:
    import re

    match = re.fullmatch(r"([A-Ga-g])([#＃bB♯♭]?)(-?\d{1,2})", text.replace(" ", ""))
    if not match:
        return None
    letter, accidental, octave_text = match.groups()
    base = _NOTE_BASE[letter.lower()]
    accidental = accidental.replace("＃", "#").replace("♯", "#").replace("Ｂ", "b").replace("♭", "b")
    if accidental == "#":
        base += 1
    elif accidental == "b":
        base -= 1
    try:
        octave = int(octave_text)
    except ValueError:
        return None
    # Scientific pitch convention: C4 is MIDI 60.
    midi = 12 * (octave + 1) + base
    return midi if MIN_MIDI_PITCH <= midi <= MAX_MIDI_PITCH else None


def now_ts() -> float:
    return round(time.time(), 6)


class CountedList(list):
    """List used for audit history that counts how many *records* are read.

    Appends and ``len()`` are free.  Iterating or indexing counts one per
    record actually visited.  Reconnect reports the delta, which lets the demo
    prove that its work does not grow with history size.
    """

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.records_read = 0

    def __iter__(self):
        for item in super().__iter__():
            self.records_read += 1
            yield item

    def __getitem__(self, index):
        result = super().__getitem__(index)
        if isinstance(index, slice):
            self.records_read += len(result)
        else:
            self.records_read += 1
        return result


@dataclass
class HeldKey:
    uid: str
    keyboard_id: str
    note: int
    transpose_at_press: int
    pitch: Optional[int]
    muted: bool
    velocity: int
    pressed_at: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Command:
    seq: int
    type: str
    pitch: Optional[int]
    keyboard_id: Optional[str]
    note: Optional[int]
    velocity: Optional[int]
    connection_id: Optional[str]
    connection_no: Optional[int]
    status: str
    reason: str
    source_note: Optional[int] = None
    created_at: float = field(default_factory=now_ts)
    delivered_at: Optional[float] = None
    effective_seq: Optional[int] = None
    source_received_seq: Optional[int] = None
    detail: Optional[str] = None

    def visible_status(self, current_connection_no: Optional[int]) -> str:
        """Return the status as observed while ``current_connection_no`` is live.

        A command that failed immediately while disconnected is logically
        superseded once a newer source connection exists.  The transition is
        derived from the connection generation instead of rewriting past
        commands during reconnect, so reconnect work does not grow with the
        number of historical commands or connections.
        """

        if (
            self.status == "disconnected"
            and self.connection_no is not None
            and current_connection_no is not None
            and self.connection_no < current_connection_no
        ):
            return "superseded_reconnect"
        return self.status

    def to_dict(self, current_connection_no: Optional[int] = None) -> dict[str, Any]:
        data = asdict(self)
        visible = self.visible_status(current_connection_no)
        if visible != self.status:
            data["status"] = visible
            data["superseded_by_reconnect"] = visible == "superseded_reconnect"
        # Convenience aliases for clients expecting event-style fields.
        data["event"] = self.type
        data["command"] = self.type
        data["kind"] = self.type
        data["midi_note"] = self.pitch
        data["midi"] = self.pitch
        data["source_key"] = self.source_note
        data["effective"] = visible == "effective"
        return data


class SimulatedSynth:
    """A tiny in-process sound source.

    It intentionally records receive order and active pitches.  Replacing an
    instance is equivalent to reconnecting a source that starts muted.
    """

    def __init__(self, connection_id: str, connection_no: int) -> None:
        self.connection_id = connection_id
        self.connection_no = connection_no
        self.active_pitches: set[int] = set()
        self.received_seq: list[int] = []
        self.received_commands: list[int] = []
        self.started_at = now_ts()

    def apply(self, command: Command) -> None:
        if command.pitch is None:
            return
        if command.type == "note_on":
            self.active_pitches.add(command.pitch)
        elif command.type == "note_off":
            self.active_pitches.discard(command.pitch)
        self.received_seq.append(command.seq)
        self.received_commands.append(command.seq)

    def pitches(self) -> list[int]:
        return sorted(self.active_pitches)

    def to_dict(self) -> dict[str, Any]:
        return {
            "connection_id": self.connection_id,
            "connection_no": self.connection_no,
            "pitches": self.pitches(),
            "active_pitches": self.pitches(),
            "received_seq": list(self.received_seq),
            "received_command_seqs": list(self.received_commands),
            "started_at": self.started_at,
        }


class DrillEngine:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self._initialize_state()

    def _initialize_state(self) -> None:
        self._seq = itertools.count(1)
        self._effective_seq = itertools.count(1)
        self.transpose = {"kb1": 0, "kb2": 0}
        self.held: dict[str, HeldKey] = {}
        self.pitch_owners: dict[int, set[str]] = {}
        self.commands: list[Command] = CountedList()
        # Held commands indexed by connection generation, so a named release
        # does not scan the full command history.
        self.held_by_connection: dict[int, list[Command]] = {}
        # Performance commands (not snapshot restores) per connection, kept as
        # a running count so audit views need no history scan.
        self.performance_counts: dict[int, int] = {}
        self.events: list[dict[str, Any]] = []
        self.connections: list[dict[str, Any]] = CountedList()
        self.connection_no = 0
        self.current_connection_id: Optional[str] = None
        self._current_connection_record: Optional[dict[str, Any]] = None
        self.connected = False
        # Number of commands currently stored as "disconnected".  Newly failing
        # commands increment it; it is never reset, so it is exactly the count
        # of commands whose superseded_reconnect view is derived from the
        # connection generation.  This keeps reconnect O(1) in history size.
        self.pending_disconnected = 0
        # Monotonic version of the connection/gate state.  Command queries take
        # it once so a result never mixes a pre-reconnect and post-reconnect
        # view, even if a reconnect lands while the response is being built.
        self.connection_revision = 0
        self.synth: Optional[SimulatedSynth] = None
        self.gate_mode = "direct"  # direct | armed | holding
        self._open_connection(initial=True)
        self._event("reset", "演练状态已重置，并建立初始音源连接")

    def reset(self) -> dict[str, Any]:
        with self.lock:
            self._initialize_state()
            return self.state()

    # ------------------------------------------------------------------
    # Connection and audit helpers
    # ------------------------------------------------------------------
    def _event(self, kind: str, message: str, **fields: Any) -> dict[str, Any]:
        event = {
            "seq": len(self.events) + 1,
            "kind": kind,
            "message": message,
            "at": now_ts(),
            **fields,
        }
        self.events.append(event)
        return event

    def _connection_id(self, no: int) -> str:
        return f"conn-{no}"

    def _open_connection(self, initial: bool = False, restore: bool = True) -> list[Command]:
        self.connection_no += 1
        connection_id = self._connection_id(self.connection_no)
        self.current_connection_id = connection_id
        self.connected = True
        self.synth = SimulatedSynth(connection_id, self.connection_no)
        self._current_connection_record = {
            "connection_id": connection_id,
            "connection_no": self.connection_no,
            "connected": True,
            "initial": initial,
            "started_at": self.synth.started_at,
            "ended_at": None,
        }
        self.connections.append(self._current_connection_record)
        self._event(
            "source_connected",
            "音源已接入；新音源从静音开始" + ("，随后补回当前应响音高" if restore and not initial else ""),
            connection_id=connection_id,
            initial=initial,
        )

        snapshot: list[Command] = []
        if not initial and restore:
            # A fresh source is muted.  Restore exactly the pitches owned by
            # still-held physical keys at the instant of reconnection.
            for pitch in sorted(self.pitch_owners):
                command = self._new_command(
                    "note_on",
                    pitch=pitch,
                    keyboard_id=None,
                    note=None,
                    velocity=None,
                    reason="reconnect_snapshot",
                )
                command.detail = "接入时仍应响，由重连快照补回"
                self._deliver(command)
                snapshot.append(command)
        return snapshot

    def _close_current_connection_record(self) -> None:
        current = self._current_connection_record
        if current is not None and current["connected"]:
            current["connected"] = False
            current["ended_at"] = now_ts()

    def _drop_held(self, command: Command) -> None:
        bucket = self.held_by_connection.get(command.connection_no)
        if bucket and command in bucket:
            bucket.remove(command)
            if not bucket:
                del self.held_by_connection[command.connection_no]

    def _all_held(self) -> list[Command]:
        return [
            command
            for bucket in self.held_by_connection.values()
            for command in bucket
            if command.status == "held"
        ]

    def _new_command(
        self,
        command_type: str,
        *,
        pitch: Optional[int],
        keyboard_id: Optional[str],
        note: Optional[int],
        velocity: Optional[int],
        reason: str,
    ) -> Command:
        command = Command(
            seq=next(self._seq),
            type=command_type,
            pitch=pitch,
            keyboard_id=keyboard_id,
            # The MIDI instruction carries the mapped/audible pitch.  The
            # physical key before transposition is retained as source_note.
            note=pitch,
            source_note=note,
            velocity=velocity,
            connection_id=self.current_connection_id,
            connection_no=self.connection_no,
            status="created",
            reason=reason,
        )
        self.commands.append(command)
        if reason != "reconnect_snapshot" and command.connection_no is not None:
            self.performance_counts[command.connection_no] = (
                self.performance_counts.get(command.connection_no, 0) + 1
            )
        return command

    def _index_held(self, command: Command) -> None:
        if command.connection_no is None:
            return
        self.held_by_connection.setdefault(command.connection_no, []).append(command)

    def _mark_held(self, command: Command, detail: str) -> None:
        command.status = "held"
        command.detail = detail
        self._index_held(command)

    def _mark_disconnected(self, command: Command, detail: str) -> None:
        if command.status == "held":
            self._drop_held(command)
        if command.status != "disconnected":
            self.pending_disconnected += 1
        command.status = "disconnected"
        command.detail = detail

    def _deliver(self, command: Command) -> Command:
        if command.connection_no != self.connection_no:
            # The command was withheld from its own connection and the source
            # has already moved on.  While the newer source is connected it is
            # rejected as stale; while disconnected there is no source to fail
            # against, so it is marked disconnected and becomes superseded on
            # the next reconnect.
            if self.connected and self.synth is not None:
                self._drop_held(command)
                command.status = "rejected_stale"
                command.detail = "旧连接仍暂扣的指令已点名放行，但新音源已连接，不能生效"
            else:
                self._mark_disconnected(
                    command,
                    "音源未连接，指令未生效；重连后标记为 superseded_reconnect",
                )
            return command
        if not self.connected or self.synth is None:
            self._mark_disconnected(
                command,
                "音源未连接，指令未生效；重连后标记为 superseded_reconnect",
            )
            return command

        if command.status == "disconnected":
            # A command that failed while disconnected can never be delivered
            # later; keep it in the superseded history.
            return command

        self.synth.apply(command)
        self._drop_held(command)
        command.status = "effective"
        command.delivered_at = now_ts()
        command.effective_seq = next(self._effective_seq)
        command.source_received_seq = len(self.synth.received_seq)
        return command

    def _emit_performance_command(
        self,
        command_type: str,
        *,
        pitch: int,
        keyboard_id: str,
        note: int,
        velocity: int,
        reason: str,
    ) -> Command:
        command = self._new_command(
            command_type,
            pitch=pitch,
            keyboard_id=keyboard_id,
            note=note,
            velocity=velocity,
            reason=reason,
        )

        if self.gate_mode == "armed":
            # The first command after arming is captured, and the drill stays
            # in holding mode so further playing can be queued too.
            self.gate_mode = "holding"
            self._mark_held(command, "下一条指令已暂扣；后续指令继续排队，等待手动放行")
        elif self.gate_mode == "holding":
            self._mark_held(command, "已暂扣，等待手动放行")
        elif not self.connected:
            self._mark_disconnected(
                command,
                "音源已断开；重连会用快照决定应响音，不重放旧连接指令",
            )
        else:
            self._deliver(command)
        return command

    # ------------------------------------------------------------------
    # Keyboard operations
    # ------------------------------------------------------------------
    def list_keyboards(self) -> list[dict[str, Any]]:
        with self.lock:
            return [self._keyboard_state("kb1"), self._keyboard_state("kb2")]

    def _keyboard_state(self, kb: str) -> dict[str, Any]:
        held = [h.to_dict() for h in self.held.values() if h.keyboard_id == kb]
        held.sort(key=lambda h: h["note"])
        return {
            "keyboard_id": kb,
            "name": "键盘1（left/a/1）" if kb == "kb1" else "键盘2（right/b/2）",
            "transpose": self.transpose[kb],
            "held_count": len(held),
            "held_keys": held,
        }

    def get_keyboard(self, keyboard: Any) -> dict[str, Any]:
        with self.lock:
            kb = canonical_keyboard(keyboard)
            return self._keyboard_state(kb)

    def set_transpose(self, keyboard: Any, semitones: Any) -> dict[str, Any]:
        with self.lock:
            kb = canonical_keyboard(keyboard)
            if semitones is None:
                raise EngineError(422, "transpose_required", "缺少 transpose/semitones 移调半音数")
            try:
                value = int(semitones)
            except (TypeError, ValueError):
                raise EngineError(422, "invalid_transpose", "移调值必须是整数半音数", {"received": semitones})
            if not -128 <= value <= 127:
                raise EngineError(422, "invalid_transpose", "移调值需在 -128 到 127 半音之间", {"received": value})

            old = self.transpose[kb]
            self.transpose[kb] = value
            unchanged_held = [h.to_dict() for h in self.held.values() if h.keyboard_id == kb]
            self._event(
                "transpose",
                f"{kb} 移调从 {old} 改为 {value}；已按住的音保留按下时音高",
                keyboard_id=kb,
                old_transpose=old,
                transpose=value,
                held_keys=unchanged_held,
            )
            return {
                "ok": True,
                "keyboard_id": kb,
                "old_transpose": old,
                "transpose": value,
                "held_keys_keep_press_pitch": unchanged_held,
            }

    def press_key(
        self,
        keyboard: Any,
        note_value: Any,
        velocity: int = 100,
        transpose: Any = None,
    ) -> dict[str, Any]:
        with self.lock:
            kb = canonical_keyboard(keyboard)
            note = parse_note(note_value)
            if transpose is not None:
                self.set_transpose(kb, transpose)

            uid = f"{kb}:{note}"
            existing = self.held.get(uid)
            if existing is not None:
                return {
                    "ok": True,
                    "duplicate": True,
                    "keyboard_id": kb,
                    "note": note,
                    "pitch": existing.pitch,
                    "mapped_pitch": existing.pitch,
                    "in_midi_range": not existing.muted,
                    "muted": existing.muted,
                    "note_on_created": False,
                    "voice_started": False,
                    "command": None,
                    "message": "该键已按住；重复按下按幂等处理，不增加引用计数",
                }

            shift = self.transpose[kb]
            pitch = note + shift
            in_range = MIN_MIDI_PITCH <= pitch <= MAX_MIDI_PITCH
            held = HeldKey(
                uid=uid,
                keyboard_id=kb,
                note=note,
                transpose_at_press=shift,
                pitch=pitch if in_range else None,
                muted=not in_range,
                velocity=velocity,
                pressed_at=now_ts(),
            )
            self.held[uid] = held

            command: Optional[Command] = None
            note_on_created = False
            owner_count = 0
            if in_range:
                owners = self.pitch_owners.setdefault(pitch, set())
                owners.add(uid)
                owner_count = len(owners)
                if owner_count == 1:
                    note_on_created = True
                    command = self._emit_performance_command(
                        "note_on",
                        pitch=pitch,
                        keyboard_id=kb,
                        note=note,
                        velocity=velocity,
                        reason="press",
                    )
            else:
                self._event(
                    "muted_press",
                    f"{kb} 键 {note} 移调 {shift} 后为 {pitch}，超出 MIDI 范围，静音",
                    keyboard_id=kb,
                    note=note,
                    mapped_pitch=pitch,
                )

            source_pitches = self.synth.pitches() if self.connected and self.synth else []
            return {
                "ok": True,
                "duplicate": False,
                "keyboard_id": kb,
                "note": note,
                "transpose_at_press": shift,
                "mapped_pitch": pitch,
                "pitch": pitch if in_range else None,
                "in_midi_range": in_range,
                "muted": not in_range,
                "owner_count": owner_count,
                "note_on_created": note_on_created,
                "voice_started": note_on_created and command is not None and command.status == "effective",
                "source_audible_now": in_range and pitch in source_pitches,
                "command": command.to_dict(self.connection_no) if command else None,
                "held_key": held.to_dict(),
            }

    def release_key(self, keyboard: Any, note_value: Any) -> dict[str, Any]:
        with self.lock:
            kb = canonical_keyboard(keyboard)
            note = parse_note(note_value)
            uid = f"{kb}:{note}"
            held = self.held.pop(uid, None)
            if held is None:
                return {
                    "ok": True,
                    "ignored": True,
                    "keyboard_id": kb,
                    "note": note,
                    "note_off_created": False,
                    "voice_stopped": False,
                    "command": None,
                    "message": "该键当前未按住；松键按幂等忽略",
                }

            command: Optional[Command] = None
            note_off_created = False
            remaining_owners = 0
            if not held.muted and held.pitch is not None:
                owners = self.pitch_owners.get(held.pitch, set())
                owners.discard(uid)
                remaining_owners = len(owners)
                if not owners:
                    self.pitch_owners.pop(held.pitch, None)
                    note_off_created = True
                    command = self._emit_performance_command(
                        "note_off",
                        pitch=held.pitch,
                        keyboard_id=kb,
                        note=note,
                        velocity=0,
                        reason="release",
                    )

            source_pitches = self.synth.pitches() if self.connected and self.synth else []
            return {
                "ok": True,
                "ignored": False,
                "keyboard_id": kb,
                "note": note,
                "pitch": held.pitch,
                "mapped_pitch": held.pitch,
                "muted": held.muted,
                "remaining_owner_count": remaining_owners,
                "note_off_created": note_off_created,
                "voice_stopped": note_off_created
                and command is not None
                and command.status == "effective"
                and held.pitch not in source_pitches,
                "source_audible_now": held.pitch in source_pitches if held.pitch is not None else False,
                "command": command.to_dict(self.connection_no) if command else None,
            }

    # ------------------------------------------------------------------
    # Gate and connection operations
    # ------------------------------------------------------------------
    def arm_next(self) -> dict[str, Any]:
        with self.lock:
            self.gate_mode = "armed"
            self._event("gate_arm_next", "已武装：下一条音源指令发出后暂扣")
            return self.gate_state()

    def hold(self) -> dict[str, Any]:
        with self.lock:
            self.gate_mode = "holding"
            self._event("gate_hold", "闸门关闭：后续音源指令全部暂扣")
            return self.gate_state()

    def gate_state(self) -> dict[str, Any]:
        held_by_connection = self.held_by_connection
        held_commands = self._all_held()
        held_commands.sort(key=lambda c: c.seq)
        held = [c.to_dict(self.connection_no) for c in held_commands]

        return {
            "mode": self.gate_mode,
            "holding": self.gate_mode != "direct",
            "armed_for_next": self.gate_mode == "armed",
            "actively_holding": self.gate_mode == "holding",
            "pending_count": len(held_commands),
            "held_count": len(held_commands),
            "pending_commands": held,
            "held_commands": held,
            "held_by_connection": {
                str(no): sum(c.status == "held" for c in bucket)
                for no, bucket in held_by_connection.items()
            },
            "old_connection_held_count": sum(
                sum(c.status == "held" for c in bucket)
                for no, bucket in held_by_connection.items()
                if no != self.connection_no
            ),
            "performance_by_connection": {
                str(no): count for no, count in sorted(self.performance_counts.items())
            },
        }

    def release_gate(
        self,
        connection_id: Optional[str] = None,
        keep_holding: Optional[bool] = None,
        limit: Optional[int] = None,
    ) -> dict[str, Any]:
        with self.lock:
            requested_no: Optional[int] = None
            if connection_id is not None:
                text = str(connection_id).strip().lower()
                if text.startswith("conn-"):
                    try:
                        requested_no = int(text.split("-", 1)[1])
                    except ValueError:
                        requested_no = None
                elif text.isdigit():
                    requested_no = int(text)
                if requested_no is None:
                    raise EngineError(422, "invalid_connection_id", "connection_id 应为 conn-1 形式")

            release_limit: Optional[int] = None
            if limit is not None:
                try:
                    release_limit = int(limit)
                    if release_limit <= 0:
                        raise ValueError
                except (TypeError, ValueError):
                    raise EngineError(422, "invalid_limit", "limit 必须是正整数")

            candidates: list[Command] = []
            for connection_no, bucket in self.held_by_connection.items():
                if requested_no is not None and connection_no != requested_no:
                    continue
                candidates.extend(c for c in bucket if c.status == "held")
            # Commands are appended in emission order, so this is original order.
            candidates.sort(key=lambda c: c.seq)
            selected = candidates if release_limit is None else candidates[:release_limit]

            delivered: list[dict[str, Any]] = []
            rejected: list[dict[str, Any]] = []
            deferred: list[Command] = []

            for command in selected:
                if command.connection_no != self.connection_no:
                    # Old-generation command that was carried across a
                    # reconnect while still held.  Releasing it by name against
                    # the new source is a stale rejection; while no source is
                    # attached it simply waits for the next reconnect.
                    if self.connected:
                        self._drop_held(command)
                        command.status = "rejected_stale"
                        command.detail = "旧连接仍暂扣的指令已点名放行，但新音源已连接，不能生效"
                        rejected.append(command.to_dict(self.connection_no))
                    else:
                        deferred.append(command)
                    continue

                if not self.connected:
                    # Still-valid command while the source is down: nothing can
                    # be delivered, and the next reconnect decides via snapshot.
                    # It stays queued (and keeps its "held" status) so a named
                    # release after reconnecting can still show the fence.
                    deferred.append(command)
                    continue

                self._deliver(command)
                if command.status == "effective":
                    delivered.append(command.to_dict(self.connection_no))
                else:
                    rejected.append(command.to_dict(self.connection_no))

            if deferred:
                self._event(
                    "gate_release_deferred",
                    f"{len(deferred)} 条指令暂缓放行：音源未连接，待重连快照统一处理",
                    deferred_seqs=[c.seq for c in deferred],
                )

            if keep_holding is False:
                self.gate_mode = "direct"
            elif connection_id is None and release_limit is None:
                # Main manual release of the whole queue opens the gate.  An
                # explicit connection filter or batch limit is treated as a
                # surgical/step operation and preserves the gate mode.
                self.gate_mode = "direct"

            self._event(
                "gate_release",
                f"放行 {len(delivered)} 条，拒绝旧连接 {len(rejected)} 条",
                delivered_seqs=[c["seq"] for c in delivered],
                rejected_seqs=[c["seq"] for c in rejected],
                connection_id=connection_id,
                limit=release_limit,
            )
            return {
                "ok": True,
                "released_count": len(delivered) + len(rejected),
                "delivered_count": len(delivered),
                "rejected_count": len(rejected),
                "limit": release_limit,
                "delivered": delivered,
                "rejected": rejected,
                "original_order_seqs": [c.seq for c in selected],
                "queued_order_seqs": [c.seq for c in candidates],
                "delivered_order_seqs": [c["seq"] for c in delivered],
                "source_received_seq": self.synth.received_seq if self.synth else [],
                "gate": self.gate_state(),
            }

    def disconnect(self) -> dict[str, Any]:
        with self.lock:
            if self.connected:
                self._close_current_connection_record()
                self.connected = False
                self._event("source_disconnect", "音源已断开；弹奏状态和暂扣指令保留")
            self.connection_revision += 1
            return self.source_state()

    def reconnect(self, restore: bool = True) -> dict[str, Any]:
        with self.lock:
            commands_before = self.commands.records_read
            connections_before = self.connections.records_read
            old_id = self.current_connection_id
            if self.connected:
                self._close_current_connection_record()
            self.connected = False
            snapshot = self._open_connection(initial=False, restore=restore)
            # Commands that failed immediately while disconnected are superseded
            # by the snapshot.  Their stored status stays "disconnected"; the
            # superseded_reconnect view is derived from the connection
            # generation, so reconnect cost is independent of history size.
            # A gate-held command that spans the reconnect also keeps "held" so
            # an explicit release can demonstrate the stale fence, but it can
            # never become effective.
            superseded_count = self.pending_disconnected
            # These are now superseded by the new generation; only commands
            # that fail from now on count toward the next reconnect.
            self.pending_disconnected = 0
            self.connection_revision += 1
            return {
                "ok": True,
                "old_connection_id": old_id,
                "connection_id": self.current_connection_id,
                "connection_revision": self.connection_revision,
                "snapshot_note_on": [c.to_dict(self.connection_no) for c in snapshot],
                "superseded_count": superseded_count,
                "restore": restore,
                "restored_pitches": [c.pitch for c in snapshot],
                "reconnect_work": {
                    "commands": len(self.commands),
                    "connections": len(self.connections),
                    "commands_scanned": self.commands.records_read - commands_before,
                    "connections_scanned": self.connections.records_read - connections_before,
                    "pitches_restored": len(snapshot),
                },
                "source": self.source_state(),
            }

    # ------------------------------------------------------------------
    # Queries and full state
    # ------------------------------------------------------------------
    def source_state(self) -> dict[str, Any]:
        with self.lock:
            pitches = self.synth.pitches() if self.synth else []
            current = self._current_connection_record
            return {
                "connected": self.connected,
                "connection_id": self.current_connection_id,
                "connection_no": self.connection_no,
                "current_connection": current,
                "pitches": pitches,
                "sounding_pitches": pitches,
                "active_pitches": pitches,
                "source": self.synth.to_dict() if self.synth else None,
            }

    def pitches(self) -> dict[str, Any]:
        with self.lock:
            state = self.source_state()
            state["ok"] = True
            # A bare list is also useful to some clients under /pitches.
            state["data"] = list(state["pitches"])
            return state

    def list_commands(
        self,
        *,
        effective_only: bool = True,
        connection_id: Optional[str] = None,
        current_connection: bool = False,
    ) -> dict[str, Any]:
        with self.lock:
            # Take the whole view under one lock acquisition and one connection
            # revision.  The returned statuses are all computed for the same
            # connection generation, so a query that overlaps a reconnect sees
            # either the complete before-state or the complete after-state.
            revision = self.connection_revision
            connection_no = self.connection_no
            current_connection_id = self.current_connection_id
            source_connected = self.connected
            commands = list(self.commands)
            if effective_only:
                commands = [c for c in commands if c.status == "effective"]
            if current_connection:
                commands = [c for c in commands if c.connection_id == current_connection_id]
            elif connection_id is not None:
                commands = [c for c in commands if c.connection_id == connection_id]

            if effective_only:
                commands.sort(key=lambda c: (c.effective_seq or 10**12, c.seq))
            else:
                commands.sort(key=lambda c: c.seq)

            items = [c.to_dict(connection_no) for c in commands]
            superseded_count = sum(
                1
                for item in items
                if item["status"] == "superseded_reconnect"
            )
            return {
                "ok": True,
                "count": len(items),
                "commands": items,
                "items": items,
                "effective_count_all_connections": sum(
                    1 for c in self.commands if c.status == "effective"
                ),
                "current_connection_id": current_connection_id,
                "current_connection_no": connection_no,
                "connection_revision": revision,
                "snapshot_status": {
                    "connection_no": connection_no,
                    "connection_id": current_connection_id,
                    "superseded_reconnect_count": superseded_count,
                    "source_connected": source_connected,
                },
            }

    def list_events(self) -> dict[str, Any]:
        with self.lock:
            return {"ok": True, "count": len(self.events), "events": list(self.events)}

    def state(self) -> dict[str, Any]:
        with self.lock:
            held = [h.to_dict() for h in sorted(self.held.values(), key=lambda h: h.uid)]
            desired = sorted(pitch for pitch, owners in self.pitch_owners.items() if owners)
            return {
                "ok": True,
                "keyboards": self.list_keyboards(),
                "transpose": dict(self.transpose),
                "held_keys": held,
                "desired_pitches": desired,
                "logical_pitches": desired,
                "pitch_owner_count": {str(p): len(uids) for p, uids in sorted(self.pitch_owners.items())},
                "gate": self.gate_state(),
                "source": self.source_state(),
                "counts": {
                    "commands_total": len(self.commands),
                    "effective_commands": sum(c.status == "effective" for c in self.commands),
                    "held_commands": len(self._all_held()),
                    "rejected_stale_commands": sum(c.status == "rejected_stale" for c in self.commands),
                    "superseded_reconnect_commands": sum(
                        c.visible_status(self.connection_no) == "superseded_reconnect"
                        for c in self.commands
                    ),
                },
                "connection_revision": self.connection_revision,
            }


engine = DrillEngine()
