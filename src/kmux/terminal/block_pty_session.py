import asyncio
import logging
import re
import secrets
import shlex
import tempfile
import time
from collections import deque
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from .pty_session import PtySession, PtySessionStatus
from .utils import render_bytes

logger = logging.getLogger(__name__)

DEFAULT_MAX_SCROLLBACK_BYTES = 2 * 1024 * 1024  # 2 MiB per terminal session
_RENDER_OFFLOAD_THRESHOLD_BYTES = 8192


# === Markers injected by zsh hooks ===
class _BlockMarker(Enum):
    EDIT_START = b"EDITSTART"
    EDIT_END = b"EDITEND"
    EXEC_START = b"EXECSTART"
    EXEC_END = b"EXECEND"

    def encode(self, salt: str) -> bytes:
        return b"\x1bPkmux;" + self.value + b";" + salt.encode("ascii") + b"\x1b\\"


_MARKER_BY_TAG: dict[bytes, _BlockMarker] = {marker.value: marker for marker in _BlockMarker}

EDIT_START_BRACKET_CODE = b"\x1b[200~"
EDIT_END_BRACKET_CODE = b"\x1b[201~"

_ZSH_BLOCK_MARKER_REGISTRATION_TEMPLATE = r"""
# --- kmux block markers ---

# Per-session random salt (hex only; non-exported so child processes do not inherit it)
typeset -gr KMUX_BLOCK_MARKER_SALT=__KMUX_MARKER_SALT__

# DCS wrappers
typeset -g KMUX_DCS_START=$'\x1bP'   # ESC P
typeset -g KMUX_DCS_END=$'\x1b\\'    # ESC \ (String Terminator)

# Track exec state
typeset -gi KMUX_EXEC_OPEN=0

kmux_preexec() {
  unset WORKSPACE_EXECUTION_CONTEXT
  if [[ -s "$KMUX_EXECUTION_CONTEXT_FILE" ]]; then
    IFS= read -r WORKSPACE_EXECUTION_CONTEXT < "$KMUX_EXECUTION_CONTEXT_FILE"
    export WORKSPACE_EXECUTION_CONTEXT
    : > "$KMUX_EXECUTION_CONTEXT_FILE"
  fi
  if (( ! KMUX_EXEC_OPEN )); then
    print -n -- "${KMUX_DCS_START}kmux;EXECSTART;${KMUX_BLOCK_MARKER_SALT}${KMUX_DCS_END}"
    KMUX_EXEC_OPEN=1
  fi
}

kmux_precmd() {
  unset WORKSPACE_EXECUTION_CONTEXT
  if (( KMUX_EXEC_OPEN )); then
    print -n -- "${KMUX_DCS_START}kmux;EXECEND;${KMUX_BLOCK_MARKER_SALT}${KMUX_DCS_END}"
    KMUX_EXEC_OPEN=0
  fi
}

kmux_line_init() {
  print -n -- "${KMUX_DCS_START}kmux;EDITSTART;${KMUX_BLOCK_MARKER_SALT}${KMUX_DCS_END}"
}

kmux_line_finish() {
  print -n -- "${KMUX_DCS_START}kmux;EDITEND;${KMUX_BLOCK_MARKER_SALT}${KMUX_DCS_END}"
}

# Register hooks
typeset -ga preexec_functions precmd_functions
(( ${preexec_functions[(Ie)kmux_preexec]} )) || preexec_functions+=(kmux_preexec)
(( ${precmd_functions[(Ie)kmux_precmd]}   )) || precmd_functions+=(kmux_precmd)

# add-zle-hook-widget refuses to work before the module is loaded.
zmodload zsh/zle
autoload -Uz add-zle-hook-widget
add-zle-hook-widget zle-line-init kmux_line_init
add-zle-hook-widget zle-line-finish kmux_line_finish
"""


def _zsh_block_marker_registration_commands(salt: str) -> str:
    return _ZSH_BLOCK_MARKER_REGISTRATION_TEMPLATE.replace("__KMUX_MARKER_SALT__", salt)


class _SessionStatus(Enum):
    EXECUTING = "executing"
    """A command is currently being executed; last marker is EXECSTART."""
    AWAITING_COMMAND = "awaiting_command"
    """Awaiting new command; last two markers are EXECEND and EDITSTART."""
    INPUT_COMMAND = "input_command"
    """Currently inputting command; last two markers are EDITEND and EDITSTART."""
    TRANSIENT_ZSH_PROCESSING = "parsing_command"
    """Transient state, Zsh is currently processing; last marker is EDITEND or EXECEND"""

    _NO_MARKERS = "_no_markers"
    """No block markers found in the output buffer; likely that the session has not received any output yet."""

    @property
    def status_string(self) -> str:
        if self == _SessionStatus.EXECUTING:
            return "executing command"
        elif self == _SessionStatus.AWAITING_COMMAND:
            return "awaiting new command"
        elif self == _SessionStatus.INPUT_COMMAND:
            return "awaiting additional input for current incomplete (likely multi-line) command"
        elif self == _SessionStatus.TRANSIENT_ZSH_PROCESSING:
            return "waiting for Zsh bookkeeping work to complete (should finish automatically shortly)"
        else:
            raise RuntimeError(f"Error: Invalid session status: {self}")


class InvalidOperationError(Exception):
    """Raised when an invalid operation is performed."""

    def __init__(self, message: str):
        super().__init__(message)


class CommandSubmissionResult(BaseModel):
    result_type: Literal["finished", "timeout", "command_incomplete"]
    """
    The type of the command submission result.

    - finished: Command finished executing and exited.
    - timeout: Command did not exit within the specified timeout.
    - command_incomplete: Submitted command is incomplete (likely multi-line);
    more input is required before command buffer can be parsed.
    """
    output: str | None
    """The command output (applies only to `finished` and `timeout` result)"""
    command_buffer: str | None
    """The current incomplete command buffer (applies only to `finished`, `timeout` and `command_incomplete` result)"""
    duration_seconds: float | None = None
    """The time it took to execute the command (applies only to `finished` result)"""
    timeout_seconds: float | None = None
    """The timeout duration (applies only to `timeout` result)"""


class _ParseState(Enum):
    WAIT_EDIT_START = "wait_edit_start"
    WAIT_EDIT_END = "wait_edit_end"
    WAIT_EXEC_START_OR_NEXT_EDIT = "wait_exec_start_or_next_edit"
    WAIT_EXEC_END = "wait_exec_end"


class _BoundedByteBuffer:
    """Append-only byte window retaining at most `max_bytes` of the latest stream bytes."""

    _CHUNK_TARGET = 65536

    def __init__(self, max_bytes: int) -> None:
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        self._max_bytes = max_bytes
        self._chunk_cap = min(self._CHUNK_TARGET, max_bytes)
        self._chunks: deque[bytearray] = deque()
        self._total_bytes = 0
        self._start_offset = 0
        self._end_offset = 0

    @property
    def start_offset(self) -> int:
        return self._start_offset

    @property
    def end_offset(self) -> int:
        return self._end_offset

    def __len__(self) -> int:
        return self._total_bytes

    def append(self, data: bytes) -> None:
        n = len(data)
        if n == 0:
            return

        self._end_offset += n
        if n >= self._max_bytes:
            kept = data[-self._max_bytes :]
            self._chunks.clear()
            self._chunks.append(bytearray(kept))
            self._total_bytes = len(kept)
            self._start_offset = self._end_offset - self._total_bytes
            return

        if self._chunks and len(self._chunks[-1]) + n <= self._chunk_cap:
            self._chunks[-1].extend(data)
        else:
            self._chunks.append(bytearray(data))
        self._total_bytes += n

        overflow = self._total_bytes - self._max_bytes
        if overflow > 0:
            self._start_offset += overflow
            self._total_bytes -= overflow
            while overflow > 0:
                head = self._chunks[0]
                if len(head) <= overflow:
                    overflow -= len(head)
                    self._chunks.popleft()
                else:
                    del head[:overflow]
                    overflow = 0

    def slice_range(self, abs_start: int, abs_end: int | None = None) -> bytes:
        end = self._end_offset if abs_end is None else min(abs_end, self._end_offset)
        start = max(abs_start, self._start_offset)
        if start >= end or not self._chunks:
            return b""

        rel_start = start - self._start_offset
        rel_end = end - self._start_offset
        parts: list[bytes] = []
        pos = 0
        for chunk in self._chunks:
            chunk_len = len(chunk)
            chunk_end = pos + chunk_len
            if chunk_end <= rel_start:
                pos = chunk_end
                continue
            if pos >= rel_end:
                break
            lo = max(0, rel_start - pos)
            hi = min(chunk_len, rel_end - pos)
            parts.append(bytes(chunk[lo:hi]))
            pos = chunk_end
        return b"".join(parts)


class BlockPtySession:
    """
    A pty session with strict block recognition support.
    Blocks are delimited as:
      EDITSTART ... EDITEND   (user input phase)
      EXECSTART ... EXECEND   (execution phase)
    """

    def __init__(
        self,
        root_password: str | None = None,
        on_session_finished_callback: Callable[[], Coroutine[None, None, None]] | None = None,
        screen_width: int = 80,
        screen_height: int = 24,
        max_scrollback_bytes: int = DEFAULT_MAX_SCROLLBACK_BYTES,
    ):
        """Creates a BlockPtySession object.
        Note that this method does not start the pty session;
        it only allocates a Python object.

        :param root_password: The root password to use for the pty session.
        :param on_session_finished_callback: The callback to call when the session is finished.
        This callback is called exactly once after the session is finished
        (either normally or explictly closed by calling the `stop` method)
        and the resources are released.
        :param max_scrollback_bytes: Maximum raw PTY bytes retained in scrollback.
        """
        self._marker_salt: str = secrets.token_hex(16)
        self._marker_bytes: dict[_BlockMarker, bytes] = {
            marker: marker.encode(self._marker_salt) for marker in _BlockMarker
        }
        self._max_marker_len: int = max(len(raw) for raw in self._marker_bytes.values())
        self._marker_pattern: re.Pattern[bytes] = re.compile(
            b"\x1bPkmux;(EDITSTART|EDITEND|EXECSTART|EXECEND);"
            + re.escape(self._marker_salt.encode("ascii"))
            + b"\x1b\\\\"
        )

        self._execution_context_dir = tempfile.TemporaryDirectory(prefix="kmux-context-")
        self._execution_context_file = Path(self._execution_context_dir.name) / "proof"
        self._execution_context_file.touch(mode=0o600)
        self._pty_session = PtySession(
            zshrc_patch=(
                "typeset -gr KMUX_EXECUTION_CONTEXT_FILE="
                + shlex.quote(str(self._execution_context_file))
                # Interactive zsh otherwise passes `# comment` to the command as arguments.
                + "\nsetopt interactivecomments\n"
                + _zsh_block_marker_registration_commands(self._marker_salt)
            ),
            on_new_output_callback=self._on_new_output,
            on_session_closed_callback=self._on_session_finished,
            screen_width=screen_width,
            screen_height=screen_height,
        )

        self._screen_width = screen_width
        self._screen_height = screen_height

        # Bounded scrollback & O(chunk) incremental marker/block state.
        self._scrollback = _BoundedByteBuffer(max_scrollback_bytes)
        self._stream_offset: int = 0
        self._marker_tail: bytes = b""
        self._prev_marker: _BlockMarker | None = None
        self._last_marker: _BlockMarker | None = None
        self._status: _SessionStatus = _SessionStatus._NO_MARKERS

        self._parse_state: _ParseState = _ParseState.WAIT_EDIT_START
        self._active_exec_start: int | None = None
        self._last_completed_exec_range: tuple[int, int] | None = None
        self._completed_block_count: int = 0
        self._prev_exec_end_offset: int = 0
        self._last_exec_end_offset: int = 0

        self._root_password = root_password
        self._tool_lock = asyncio.Lock()
        self._session_idle_event = asyncio.Event()
        self._session_ready_event = asyncio.Event()
        self._session_finished_event = asyncio.Event()
        self._on_session_finished_callback = on_session_finished_callback
        self._watch_session_finished_task: asyncio.Task

        self._session_initialized = False

        # Tracks multi-line command parts during bracketed-paste input.
        self._current_command_parts: list[str] | None = None

        # Track recent command writes for send_keys/get_current_running_command.
        self._last_write_time: float | None = None
        self._COMMAND_RUNNING_WINDOW_S: float = 10.0

    @property
    def session_status(self) -> PtySessionStatus:
        return self._pty_session.status

    @property
    def session_initialized(self) -> bool:
        """Whether the session is initialized (i.e., `.zshrc` sourced successfully) and ready to go."""
        return self._session_initialized

    async def start(self):
        # FIXME: This does not account for the case where `start` is called by multiple callers simultaneously;
        # Need to add another flag
        if self._session_initialized:
            raise RuntimeError("Session already initialized!")

        self._watch_session_finished_task = asyncio.create_task(self._watch_session_finished_loop())
        await self._pty_session.start()

        marker_ready_task = asyncio.create_task(self._session_ready_event.wait())
        session_finished_task = asyncio.create_task(self._session_finished_event.wait())
        startup_wait_tasks = (marker_ready_task, session_finished_task)
        try:
            await asyncio.wait(startup_wait_tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in startup_wait_tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*startup_wait_tasks, return_exceptions=True)

        if (
            not self._session_ready_event.is_set()
            or self._pty_session.status != PtySessionStatus.RUNNING
        ):
            raise RuntimeError(
                "Zsh session closed before marker initialization completed."
            )

        self._session_initialized = True

    async def stop(self):
        self._execution_context_dir.cleanup()
        if (
            self._pty_session.status == PtySessionStatus.NOT_STARTED
            and not self._pty_session.has_open_resources
        ):
            watch_session_finished_task = getattr(self, "_watch_session_finished_task", None)
            if watch_session_finished_task is not None:
                watch_session_finished_task.cancel()
            return

        await self._pty_session.stop()

    async def enter_root_password(self):
        if self._status != _SessionStatus.EXECUTING:
            raise InvalidOperationError(
                "This method is available only when a command is running, presumably awaiting password input!"
            )
        if self._root_password is None:
            raise ValueError("Root privilege not enabled on this zsh session!")
        await self._pty_session.write_bytes(self._root_password.encode() + b"\r")

    def _command_running(self) -> bool:
        # In ECI sandbox environments, zsh hooks may not inject EXEC markers,
        # so we fall back to checking if a command was written recently.
        return self._status == _SessionStatus.EXECUTING or (
            self._current_command_parts is not None
            and self._last_write_time is not None
            and time.monotonic() - self._last_write_time < self._COMMAND_RUNNING_WINDOW_S
        )

    async def send_keys(self, keys: str):
        if not self._command_running():
            raise InvalidOperationError("This method is available only when a command is running!")
        await self._pty_session.write_bytes(keys.encode())

    async def submit_command(
        self,
        command: str,
        timeout_seconds: float = 330.0,
        *,
        execution_context: str | None = None,
    ) -> CommandSubmissionResult:
        if execution_context is not None and (
            not isinstance(execution_context, str)
            or len(execution_context) > 16384
            or "\n" in execution_context
            or "\r" in execution_context
        ):
            raise ValueError("execution context is invalid")
        async with self._tool_lock:
            session_status = self._status
            if session_status not in {_SessionStatus.AWAITING_COMMAND, _SessionStatus.INPUT_COMMAND}:
                raise InvalidOperationError(
                    "This method is available only when the zsh session is awaiting command input; "
                    f"right now the session is {session_status.status_string}."
                )

            if session_status == _SessionStatus.AWAITING_COMMAND:
                # Consumed by preexec before the submitted command starts. Keep
                # the first context while a multiline command is incomplete.
                self._execution_context_file.write_text((execution_context or "") + "\n")
                if self._current_command_parts is not None:
                    logger.warning(
                        "Resetting stale command parts while session is AWAITING_COMMAND."
                    )
                self._current_command_parts = [command]
            elif session_status == _SessionStatus.INPUT_COMMAND:
                if not self._current_command_parts:
                    logger.warning(
                        "Initializing missing command parts while session is INPUT_COMMAND."
                    )
                    self._current_command_parts = [command]
                else:
                    self._current_command_parts.append(command)

            combined_command_buffer = "\n".join(self._current_command_parts)
            start_completed_count = self._completed_block_count

            self._session_idle_event.clear()
            await self._pty_session.write_bytes(b"\x08" * 1000)  # clear junk
            start_time = datetime.now(UTC)
            await self._pty_session.write_bytes(
                EDIT_START_BRACKET_CODE + command.encode() + EDIT_END_BRACKET_CODE + b"\r"
            )
            self._last_write_time = time.monotonic()

            self._current_command = command

            def _cleanup_if_idle() -> None:
                if self._status == _SessionStatus.AWAITING_COMMAND:
                    self._current_command_parts = None

            try:
                await self._wait_until_idle(timeout_seconds)
                end_time = datetime.now(UTC)
                duration = (end_time - start_time).total_seconds()

                raw_output = self._target_output_bytes(start_completed_count)
                _cleanup_if_idle()

                if raw_output is None:
                    return CommandSubmissionResult(
                        result_type="command_incomplete",
                        output=None,
                        command_buffer=combined_command_buffer,
                        duration_seconds=duration,
                        timeout_seconds=None,
                    )

                rendered_output = await self._render_async(raw_output)
                return CommandSubmissionResult(
                    result_type="finished",
                    output=rendered_output,
                    command_buffer=combined_command_buffer,
                    duration_seconds=duration,
                    timeout_seconds=None,
                )
            except TimeoutError:
                raw_output = self._target_output_bytes(start_completed_count)
                _cleanup_if_idle()

                rendered_output = (
                    await self._render_async(raw_output) if raw_output is not None else None
                )
                return CommandSubmissionResult(
                    result_type="timeout",
                    output=rendered_output,
                    command_buffer=combined_command_buffer,
                    duration_seconds=None,
                    timeout_seconds=timeout_seconds,
                )

    def _target_output_bytes(self, start_completed_count: int) -> bytes | None:
        if self._parse_state == _ParseState.WAIT_EXEC_END and self._active_exec_start is not None:
            return self._scrollback.slice_range(self._active_exec_start, self._stream_offset)
        if (
            self._completed_block_count > start_completed_count
            and self._last_completed_exec_range is not None
        ):
            return self._scrollback.slice_range(*self._last_completed_exec_range)
        return None

    async def _wait_until_idle(self, timeout_seconds: float) -> None:
        """Observe shell markers or PTY closure without taking ownership of the command."""
        if self._session_idle_event.is_set():
            return
        idle = asyncio.create_task(self._session_idle_event.wait())
        finished = asyncio.create_task(self._session_finished_event.wait())
        try:
            done, _ = await asyncio.wait(
                (idle, finished), timeout=timeout_seconds, return_when=asyncio.FIRST_COMPLETED
            )
            if not done:
                raise TimeoutError
            if not self._session_idle_event.is_set():
                raise InvalidOperationError("Terminal closed before command completion was observed.")
        finally:
            for waiter in (idle, finished):
                if not waiter.done():
                    waiter.cancel()
            await asyncio.gather(idle, finished, return_exceptions=True)

    async def snapshot(self, include_all: bool = False, wait_seconds: float = 330.0) -> str:
        """
        Returns a snapshot of the current state of the pty session.

        By default, it only returns the output including and after the last command;
        if include_all is True, it returns the retained terminal output starting from scrollback start.
        """
        if wait_seconds > 0:
            try:
                await self._wait_until_idle(wait_seconds)
            except TimeoutError:
                pass

        if include_all:
            raw = self._scrollback.slice_range(self._scrollback.start_offset)
            return await self._render_async(raw)

        session_status = self._status
        if session_status in {
            _SessionStatus.EXECUTING,
            _SessionStatus.INPUT_COMMAND,
            _SessionStatus.TRANSIENT_ZSH_PROCESSING,
        }:
            raw = self._scrollback.slice_range(self._last_exec_end_offset)
            return await self._render_async(raw)
        elif session_status == _SessionStatus.AWAITING_COMMAND:
            raw = self._scrollback.slice_range(self._prev_exec_end_offset)
            return await self._render_async(raw)
        elif session_status == _SessionStatus._NO_MARKERS:
            raw = self._scrollback.slice_range(self._scrollback.start_offset)
            return await self._render_async(raw)
        else:
            raise NotImplementedError(
                f"Error: Invalid command status for `snapshot`: {session_status}"
            )

    def get_current_running_command(self) -> str | None:
        """
        Returns the currently running command.

        :return: The currently running command, or None if no command is running.
        """
        if self._current_command_parts and self._command_running():
            return "\n".join(self._current_command_parts)
        return None

    async def _watch_session_finished_loop(self):
        await self._session_finished_event.wait()

        if self._on_session_finished_callback is not None:
            await self._on_session_finished_callback()

    def _render(self, data: bytes) -> str:
        """Renders bytes into human-readable terminal screen.

        :param data: The bytes to render.
        :return: The rendered screen.
        """
        stripped = self._marker_pattern.sub(b"", data)
        if not stripped:
            return ""

        content = "\n".join(
            s.rstrip()
            for s in render_bytes(
                stripped,
                screen_width=self._screen_width,
                screen_height=self._screen_height,
            )
        )
        return content.rstrip()

    async def _render_async(self, data: bytes) -> str:
        if not data:
            return ""
        if len(data) >= _RENDER_OFFLOAD_THRESHOLD_BYTES:
            return await asyncio.to_thread(self._render, data)
        return self._render(data)

    def _is_idle(self) -> bool:
        return self._status in {
            _SessionStatus.AWAITING_COMMAND,
            _SessionStatus.INPUT_COMMAND,
        }

    @staticmethod
    def _compute_status(
        prev_marker: _BlockMarker | None,
        last_marker: _BlockMarker | None,
    ) -> _SessionStatus:
        if last_marker is None:
            return _SessionStatus._NO_MARKERS
        if last_marker == _BlockMarker.EXEC_START:
            return _SessionStatus.EXECUTING
        if last_marker == _BlockMarker.EDIT_START:
            if prev_marker == _BlockMarker.EDIT_END:
                return _SessionStatus.INPUT_COMMAND
            if prev_marker not in (None, _BlockMarker.EXEC_END):
                logger.warning(
                    "Unexpected marker transition (%s -> EDIT_START); recovering as AWAITING_COMMAND.",
                    prev_marker.name,
                )
            return _SessionStatus.AWAITING_COMMAND
        # EDIT_END or EXEC_END
        return _SessionStatus.TRANSIENT_ZSH_PROCESSING

    def _advance_parse_state(
        self, marker: _BlockMarker, abs_start: int, abs_end: int
    ) -> None:
        if marker == _BlockMarker.EXEC_END:
            self._prev_exec_end_offset = self._last_exec_end_offset
            self._last_exec_end_offset = abs_end

        state = self._parse_state

        if state == _ParseState.WAIT_EDIT_START:
            if marker == _BlockMarker.EDIT_START:
                self._parse_state = _ParseState.WAIT_EDIT_END
            elif marker == _BlockMarker.EXEC_START:
                logger.warning("Unexpected EXECSTART before EDITSTART; recovering parser state.")
                self._active_exec_start = abs_end
                self._parse_state = _ParseState.WAIT_EXEC_END
            else:
                logger.warning("Unexpected %s while waiting for EDITSTART; ignoring.", marker.name)

        elif state == _ParseState.WAIT_EDIT_END:
            if marker == _BlockMarker.EDIT_END:
                self._parse_state = _ParseState.WAIT_EXEC_START_OR_NEXT_EDIT
            elif marker == _BlockMarker.EDIT_START:
                logger.warning("Unexpected nested EDITSTART before EDITEND; resetting edit state.")
            elif marker == _BlockMarker.EXEC_START:
                logger.warning("Unexpected EXECSTART before EDITEND; starting execution capture.")
                self._active_exec_start = abs_end
                self._parse_state = _ParseState.WAIT_EXEC_END
            elif marker == _BlockMarker.EXEC_END:
                logger.warning("Unexpected EXECEND before EDITEND; resetting parser state.")
                self._parse_state = _ParseState.WAIT_EDIT_START

        elif state == _ParseState.WAIT_EXEC_START_OR_NEXT_EDIT:
            if marker == _BlockMarker.EDIT_START:
                self._parse_state = _ParseState.WAIT_EDIT_END
            elif marker == _BlockMarker.EXEC_START:
                self._active_exec_start = abs_end
                self._parse_state = _ParseState.WAIT_EXEC_END
            elif marker == _BlockMarker.EDIT_END:
                logger.warning("Unexpected duplicate EDITEND; ignoring.")
            elif marker == _BlockMarker.EXEC_END:
                logger.warning("Unexpected EXECEND without EXECSTART; resetting parser state.")
                self._parse_state = _ParseState.WAIT_EDIT_START

        elif state == _ParseState.WAIT_EXEC_END:
            if marker == _BlockMarker.EXEC_END:
                if self._active_exec_start is not None:
                    self._last_completed_exec_range = (self._active_exec_start, abs_start)
                    self._completed_block_count += 1
                self._active_exec_start = None
                self._parse_state = _ParseState.WAIT_EDIT_START
            elif marker == _BlockMarker.EDIT_START:
                logger.warning("Unexpected EDITSTART before EXECEND; finalizing execution block.")
                if self._active_exec_start is not None:
                    self._last_completed_exec_range = (self._active_exec_start, abs_start)
                    self._completed_block_count += 1
                self._active_exec_start = None
                self._parse_state = _ParseState.WAIT_EDIT_END
            elif marker in {_BlockMarker.EDIT_END, _BlockMarker.EXEC_START}:
                logger.warning("Unexpected %s before EXECEND; ignoring.", marker.name)

    def _on_new_output(self, data: bytes):
        if not data:
            return

        was_idle = self._is_idle()
        chunk_start = self._stream_offset
        tail = self._marker_tail
        scan_buf = tail + data if tail else data
        scan_base = chunk_start - len(tail)

        last_match_end = 0
        became_non_idle = False

        for match in self._marker_pattern.finditer(scan_buf):
            marker = _MARKER_BY_TAG[match.group(1)]
            abs_start = scan_base + match.start()
            abs_end = scan_base + match.end()
            last_match_end = match.end()

            self._prev_marker, self._last_marker = self._last_marker, marker
            self._status = self._compute_status(self._prev_marker, self._last_marker)
            if not self._is_idle():
                became_non_idle = True
            self._advance_parse_state(marker, abs_start, abs_end)

        tail_start = max(last_match_end, len(scan_buf) - (self._max_marker_len - 1))
        self._marker_tail = scan_buf[tail_start:]
        self._stream_offset += len(data)
        self._scrollback.append(data)

        is_idle_now = self._is_idle()
        if is_idle_now:
            self._session_ready_event.set()

        # Wake idle waiters on non-idle -> idle transitions, or when a fast
        # command transitions through non-idle states and back to idle inside
        # a single PTY read.
        if is_idle_now and (not was_idle or became_non_idle):
            if self._status == _SessionStatus.AWAITING_COMMAND:
                self._current_command_parts = None
            self._session_idle_event.set()

    def _on_session_finished(self):
        self._execution_context_dir.cleanup()
        self._session_finished_event.set()
