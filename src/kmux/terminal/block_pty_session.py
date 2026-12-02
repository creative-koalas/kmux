import asyncio
from enum import Enum
from typing import Literal, Callable, Coroutine
from datetime import datetime, UTC
import logging
import time
import tempfile
import shlex
from pathlib import Path

from pydantic import BaseModel

from .pty_session import PtySession, PtySessionStatus
from .utils import render_bytes


logger = logging.getLogger()


# === Markers injected by zsh hooks ===
class _BlockMarker(Enum):
    EDIT_START = b'\x1bPkmux;EDITSTART;1b3e62c774b44f78898be928a7aa6532\x1b\\'
    EDIT_END   = b'\x1bPkmux;EDITEND;1b3e62c774b44f78898be928a7aa6532\x1b\\'
    EXEC_START = b'\x1bPkmux;EXECSTART;1b3e62c774b44f78898be928a7aa6532\x1b\\'
    EXEC_END   = b'\x1bPkmux;EXECEND;1b3e62c774b44f78898be928a7aa6532\x1b\\'


EDIT_START_BRACKET_CODE = b'\x1b[200~'
EDIT_END_BRACKET_CODE = b'\x1b[201~'

ZSH_BLOCK_MARKER_REGISTRATION_COMMANDS = r"""
# --- kmux block markers ---

# Hardcoded UUID (hex only)
typeset -g KMUX_BLOCK_MARKER_SALT=1b3e62c774b44f78898be928a7aa6532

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

autoload -Uz add-zle-hook-widget
add-zle-hook-widget zle-line-init kmux_line_init
add-zle-hook-widget zle-line-finish kmux_line_finish
"""


class _SessionStatus(Enum):
    EXECUTING = 'executing'
    """A command is currently being executed; last marker is EXECSTART."""
    AWAITING_COMMAND = 'awaiting_command'
    """Awaiting new command; last two markers are EXECEND and EDITSTART."""
    INPUT_COMMAND = 'input_command'
    """Currently inputting command; last two markers are EDITEND and EDITSTART."""
    TRANSIENT_ZSH_PROCESSING = 'parsing_command'
    """Transient state, Zsh is currently processing; last marker is EDITEND or EXECEND"""
    
    _NO_MARKERS = '_no_markers'
    """No block markers found in the output buffer; likely that the session has not received any output yet."""
    
    @property
    def status_string(self) -> str:
        if self == _SessionStatus.EXECUTING:
            return 'executing command'
        elif self == _SessionStatus.AWAITING_COMMAND:
            return 'awaiting new command'
        elif self == _SessionStatus.INPUT_COMMAND:
            return 'awaiting additional input for current incomplete (likely multi-line) command'
        elif self == _SessionStatus.TRANSIENT_ZSH_PROCESSING:
            return 'waiting for Zsh bookkeeping work to complete (should finish automatically shortly)'
        else:
            raise RuntimeError(f'Error: Invalid session status: {self}')


def _extract_markers(cumulative_output: bytes) -> list[_BlockMarker]:
    """
    Extracts the markers from the cumulative buffer and returns them in order.

    :param cumulative_output: The cumulative output from the pty session.
    :return: The markers in order.
    """

    matches = set()

    for marker in _BlockMarker:
        start = 0
        
        while (index := cumulative_output.find(marker.value, start)) != -1:
            matches.add((index, marker))
            start = index + len(marker.value)
    
    matches = [x[1] for x in sorted(matches, key=lambda x: x[0])]

    return matches

class InvalidOperationError(Exception):
    """Raised when an invalid operation is performed."""

    def __init__(self, message: str):
        super().__init__(message)


class CommandSubmissionResult(BaseModel):
    result_type: Literal['finished', 'timeout', 'command_incomplete']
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


class _CommandBlock(BaseModel):
    command_parts: list[bytes]
    output: str | None

    @property
    def combined_command(self) -> bytes:
        return b''.join(self.command_parts)


class _ParseState(Enum):
    WAIT_EDIT_START = 'wait_edit_start'
    WAIT_EDIT_END = 'wait_edit_end'
    WAIT_EXEC_START_OR_NEXT_EDIT = 'wait_exec_start_or_next_edit'
    WAIT_EXEC_END = 'wait_exec_end'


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
    ):
        """Creates a BlockPtySession object.
        Note that this method does not start the pty session;
        it only allocates a Python object.

        :param root_password: The root password to use for the pty session.
        :param on_session_finished_callback: The callback to call when the session is finished.
        This callback is called exactly once after the session is finished
        (either normally or explictly closed by calling the `stop` method)
        and the resources are released.
        """
        
        self._execution_context_dir = tempfile.TemporaryDirectory(prefix="kmux-context-")
        self._execution_context_file = Path(self._execution_context_dir.name) / "proof"
        self._execution_context_file.touch(mode=0o600)
        self._pty_session = PtySession(
            zshrc_patch=(
                "typeset -gr KMUX_EXECUTION_CONTEXT_FILE="
                + shlex.quote(str(self._execution_context_file)) + "\n"
                + ZSH_BLOCK_MARKER_REGISTRATION_COMMANDS
            ),
            on_new_output_callback=self._on_new_output,
            on_session_closed_callback=self._on_session_finished,
            screen_width=screen_width,
            screen_height=screen_height,
        )
        
        self._screen_width = screen_width
        self._screen_height = screen_height

        self._cumulative_output: bytes = b''
        self._root_password = root_password
        self._tool_lock = asyncio.Lock()
        self._session_idle_event = asyncio.Event()
        self._session_ready_event = asyncio.Event()
        self._session_finished_event = asyncio.Event()
        self._on_session_finished_callback = on_session_finished_callback
        self._watch_session_finished_task: asyncio.Task

        self._session_initialized = False

        # FIXME: Remove this — tracks multi-line command parts during bracketed-paste input
        self._current_command_parts: list[str] | None = None

        # Track recent command writes for send_keys/get_current_running_command.
        self._last_write_time: float | None = None
        self._COMMAND_RUNNING_WINDOW_S: float = 10.0

    @property
    def session_status(self) -> PtySessionStatus:
        return self._pty_session.status
    
    @property
    def session_initialized(self) -> bool:
        """Whether the session is initialized (i.e., `.zshrc` sourced successfully) and ready to go.
        """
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

        if not self._session_ready_event.is_set() \
            or self._pty_session.status != PtySessionStatus.RUNNING:
            raise RuntimeError(
                "Zsh session closed before marker initialization completed."
            )

        self._session_initialized = True
    
    async def stop(self):
        self._execution_context_dir.cleanup()
        if self._pty_session.status == PtySessionStatus.NOT_STARTED \
            and not self._pty_session.has_open_resources:
            watch_session_finished_task = getattr(self, '_watch_session_finished_task', None)
            if watch_session_finished_task is not None:
                watch_session_finished_task.cancel()
            return

        await self._pty_session.stop()

    async def enter_root_password(self):
        async with self._tool_lock:
            if self._get_session_status(self._cumulative_output) != _SessionStatus.EXECUTING:
                raise InvalidOperationError("This method is available only when a command is running, presumably awaiting password input!")
            if self._root_password is None:
                raise ValueError("Root privilege not enabled on this zsh session!")
            await self._pty_session.write_bytes(self._root_password.encode() + b'\r')

    async def send_keys(self, keys: str):
            cmd_running = (
                self._get_session_status(self._cumulative_output) == _SessionStatus.EXECUTING
                or (self._current_command_parts is not None
                    and self._last_write_time is not None
                    and time.monotonic() - self._last_write_time < self._COMMAND_RUNNING_WINDOW_S)
            )
            if not cmd_running:
                raise InvalidOperationError("This method is available only when a command is running!")
            await self._pty_session.write_bytes(keys.encode())

    async def submit_command(
        self, command: str, timeout_seconds: float = 330.0,
        *, execution_context: str | None = None,
    ) -> CommandSubmissionResult:
        if execution_context is not None and (
            not isinstance(execution_context, str) or len(execution_context) > 16384
            or "\n" in execution_context or "\r" in execution_context
        ):
            raise ValueError("execution context is invalid")
        async with self._tool_lock:
            session_status = self._get_session_status(self._cumulative_output)
            if session_status not in { _SessionStatus.AWAITING_COMMAND, _SessionStatus.INPUT_COMMAND }:
                raise InvalidOperationError(
                    "This method is available only when the zsh session is awaiting command input; "
                    f"right now the session is {session_status.status_string}."
                )
                
            if session_status == _SessionStatus.AWAITING_COMMAND:
                # Consumed by preexec before the submitted command starts. Keep
                # the first context while a multiline command is incomplete.
                self._execution_context_file.write_text((execution_context or "") + "\n")
                assert self._current_command_parts is None, "Potential bug: session state is AWAITING_COMMAND but `current_command_parts` is not None"
                self._current_command_parts = [command]
            elif session_status == _SessionStatus.INPUT_COMMAND:
                assert len(self._current_command_parts) > 0, "Potential bug: session state is INPUT_COMMAND but `current_command_parts` is empty"
                self._current_command_parts.append(command)
            
            combined_command_buffer = '\n'.join(self._current_command_parts)

            self._session_idle_event.clear()
            # TODO: Remove this clear junk line?
            await self._pty_session.write_bytes(b'\x08' * 1000)  # clear junk
            start_time = datetime.now(UTC)
            await self._pty_session.write_bytes(EDIT_START_BRACKET_CODE + command.encode() + EDIT_END_BRACKET_CODE + b'\r')
            self._last_write_time = time.monotonic()

            self._current_command = command

            def _last_block_or_none() -> _CommandBlock | None:
                blocks = self._parse_output(self._cumulative_output)
                return blocks[-1] if blocks else None

            def _cleanup_if_idle() -> None:
                if self._get_session_status(self._cumulative_output) == _SessionStatus.AWAITING_COMMAND:
                    self._current_command_parts = None

            try:
                await self._wait_until_idle(timeout_seconds)
                end_time = datetime.now(UTC)
                duration = (end_time - start_time).total_seconds()

                last_block = _last_block_or_none()

                if last_block is None or last_block.output is None:
                    _cleanup_if_idle()
                    return CommandSubmissionResult(
                        result_type='command_incomplete',
                        output=last_block.output if last_block is not None else None,
                        command_buffer=combined_command_buffer,
                        duration_seconds=duration,
                        timeout_seconds=None
                    )
                else:
                    _cleanup_if_idle()
                    return CommandSubmissionResult(
                        result_type='finished',
                        output=last_block.output,
                        command_buffer=combined_command_buffer,
                        duration_seconds=duration,
                        timeout_seconds=None
                    )
            except asyncio.TimeoutError:
                last_block = _last_block_or_none()
                _cleanup_if_idle()

                return CommandSubmissionResult(
                    result_type='timeout',
                    output=last_block.output if last_block is not None else None,
                    command_buffer=combined_command_buffer,
                    duration_seconds=None,
                    timeout_seconds=timeout_seconds
                )
    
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
        if include_all is True, it returns the all terminal output starting from terminal startup.
        """
        
        if wait_seconds > 0:
            try:
                await self._wait_until_idle(wait_seconds)
            except TimeoutError:
                pass

        cumulative_output = self._cumulative_output
        if include_all:
            return self._render(cumulative_output)
        
        session_status = self._get_session_status(cumulative_output)
        
        # TODO: Did we handle all the possible cases gracefully?
        if session_status in {
            _SessionStatus.EXECUTING, _SessionStatus.INPUT_COMMAND,
            _SessionStatus.TRANSIENT_ZSH_PROCESSING,
        }:
            # Render everything after the last EXEC_END marker
            # There's a command currently executing
            last_exec_end_index = cumulative_output.rfind(_BlockMarker.EXEC_END.value)
            return self._render(
                cumulative_output[
                    last_exec_end_index + len(_BlockMarker.EXEC_END.value) if last_exec_end_index != -1 else 0:
                ]
            )
        elif session_status == _SessionStatus.AWAITING_COMMAND:
            # Render everything after the second-to-last EXEC_END marker
            last_exec_end_index = cumulative_output.rfind(_BlockMarker.EXEC_END.value)
            if last_exec_end_index == -1:
                last_exec_end_index = len(cumulative_output)
            render_start = cumulative_output.rfind(_BlockMarker.EXEC_END.value, 0, last_exec_end_index)
            if render_start == -1:
                render_start = 0
            else:
                render_start += len(_BlockMarker.EXEC_END.value)
            
            return self._render(cumulative_output[render_start:])
        else:
            raise NotImplementedError(f'Error: Invalid command status for `snapshot`: {session_status}')
    
    def get_current_running_command(self) -> str | None:
        """
        Returns the currently running command.

        :return: The currently running command, or None if no command is running.
        """

        # In ECI sandbox environments, zsh hooks may not inject EXEC markers,
        # so we fall back to checking if a command was written recently.
        if self._current_command_parts is not None and len(self._current_command_parts) > 0:
            if self._last_write_time is not None:
                elapsed = time.monotonic() - self._last_write_time
                if elapsed < self._COMMAND_RUNNING_WINDOW_S:
                    return '\n'.join(self._current_command_parts)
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

        # TODO: Potential performance issue:
        # Right now we're instantiating a new pyte.HistoryScreen each time we call this method.
        
        data = data \
            .replace(_BlockMarker.EDIT_START.value, b'') \
            .replace(_BlockMarker.EDIT_END.value, b'') \
            .replace(_BlockMarker.EXEC_START.value, b'') \
            .replace(_BlockMarker.EXEC_END.value, b'')
        
        content = '\n'.join(s.rstrip() for s in render_bytes(data, screen_width=self._screen_width, screen_height=self._screen_height))

        # FIXME: This would remove the deliberately added leading and trailing blank lines and spaces in the original bytes as well
        return content.rstrip()
    def _on_new_output(self, data: bytes):
        old_cumulative_output = self._cumulative_output
        self._cumulative_output += data

        was_idle = self._is_session_idle(old_cumulative_output)
        is_idle_now = self._is_session_idle(self._cumulative_output)

        if is_idle_now:
            self._session_ready_event.set()

        # Wake terminal idle waiters when terminal becomes idle
        if not was_idle and is_idle_now:
            # Normal transition: command completed across multiple output chunks
            if self._get_session_status(self._cumulative_output) == _SessionStatus.AWAITING_COMMAND:
                self._current_command_parts = None
            self._session_idle_event.set()
        elif was_idle and is_idle_now:
            # Session was idle before and is idle after this chunk.
            # This happens when a fast command (e.g. printf) produces
            # all its output — including EXEC markers and the next prompt —
            # within a single PTY read.
            new_markers = _extract_markers(data)
            if any(
                m in (_BlockMarker.EXEC_START, _BlockMarker.EXEC_END)
                for m in new_markers
            ):
                if self._get_session_status(self._cumulative_output) == _SessionStatus.AWAITING_COMMAND:
                    self._current_command_parts = None
                self._session_idle_event.set()

    @staticmethod
    def _is_session_idle(cumulative_output: bytes) -> bool:
        return BlockPtySession._get_session_status(cumulative_output) in {
            _SessionStatus.AWAITING_COMMAND,
            _SessionStatus.INPUT_COMMAND,
        }

    @staticmethod
    def _get_session_status(cumulative_output: bytes) -> _SessionStatus:
        markers = _extract_markers(cumulative_output)
        
        if len(markers) >= 2:
            last_markers = (markers[-2], markers[-1])
        elif len(markers) >= 1:
            last_markers = (None, markers[-1])
        else:
            last_markers = (None, None)
        
        if last_markers == (None, None):
            return _SessionStatus._NO_MARKERS
        
        if last_markers[-1] == _BlockMarker.EXEC_START:
            return _SessionStatus.EXECUTING
        elif last_markers == (_BlockMarker.EXEC_END, _BlockMarker.EDIT_START) \
            or last_markers == (None, _BlockMarker.EDIT_START):
            return _SessionStatus.AWAITING_COMMAND
        elif last_markers == (_BlockMarker.EDIT_END, _BlockMarker.EDIT_START):
            return _SessionStatus.INPUT_COMMAND
        elif last_markers[-1] in { _BlockMarker.EDIT_END, _BlockMarker.EXEC_END }:
            return _SessionStatus.TRANSIENT_ZSH_PROCESSING
        else:
            error_message = f'Potential bug: unexpected state, last two markers are {last_markers}'
            logger.error(error_message)
            
            raise RuntimeError(error_message)

    def _parse_output(self, output: bytes) -> list[_CommandBlock]:
        blocks: list[_CommandBlock] = []
        cursor = 0
        state = _ParseState.WAIT_EDIT_START
        command_parts: list[bytes] = []
        iteration = 0

        while cursor < len(output):
            iteration += 1

            if state == _ParseState.WAIT_EDIT_START:
                edit_start = output.find(_BlockMarker.EDIT_START.value, cursor)
                if edit_start == -1:
                    break

                cursor = edit_start + len(_BlockMarker.EDIT_START.value)
                state = _ParseState.WAIT_EDIT_END

            elif state == _ParseState.WAIT_EDIT_END:
                edit_end = output.find(_BlockMarker.EDIT_END.value, cursor)
                if edit_end == -1:
                    break

                next_edit_start = output.find(_BlockMarker.EDIT_START.value, cursor)
                next_exec_start = output.find(_BlockMarker.EXEC_START.value, cursor)
                next_exec_end = output.find(_BlockMarker.EXEC_END.value, cursor)
                assert next_edit_start == -1 or next_edit_start >= edit_end, "Detected nested EDITSTART before EDITEND"
                assert next_exec_start == -1 or next_exec_start >= edit_end, "Detected EXECSTART before EDITEND"
                assert next_exec_end == -1 or next_exec_end >= edit_end, "Detected EXECEND before EDITEND"

                command_parts.append(output[cursor:edit_end])
                cursor = edit_end + len(_BlockMarker.EDIT_END.value)
                state = _ParseState.WAIT_EXEC_START_OR_NEXT_EDIT

            elif state == _ParseState.WAIT_EXEC_START_OR_NEXT_EDIT:
                assert len(command_parts) > 0, "There must be command input before seeking EXECSTART"
                exec_start = output.find(_BlockMarker.EXEC_START.value, cursor)
                next_edit_start = output.find(_BlockMarker.EDIT_START.value, cursor)

                if exec_start == -1 and next_edit_start == -1:
                    # Need more data to determine outcome.
                    break

                elif next_edit_start != -1 and (exec_start == -1 or next_edit_start < exec_start):
                    # Next marker is EDIT_START; this is a multi-part command
                    cursor = next_edit_start
                    state = _ParseState.WAIT_EDIT_START
                elif exec_start != -1 and (next_edit_start == -1 or exec_start < next_edit_start):
                    # Next marker is EXEC_START
                    cursor = exec_start + len(_BlockMarker.EXEC_START.value)
                    state = _ParseState.WAIT_EXEC_END
                else:
                    raise RuntimeError(f'Invalid state transition: exec_start={exec_start}, next_edit_start={next_edit_start}')

            elif state == _ParseState.WAIT_EXEC_END:
                assert len(command_parts) > 0, "There must be command input before capturing EXEC output"
                exec_end = output.find(_BlockMarker.EXEC_END.value, cursor)
                if exec_end == -1:
                    break

                next_edit_start = output.find(_BlockMarker.EDIT_START.value, cursor)
                next_edit_end = output.find(_BlockMarker.EDIT_END.value, cursor)
                next_exec_start = output.find(_BlockMarker.EXEC_START.value, cursor)
                assert next_edit_start == -1 or next_edit_start >= exec_end, "Detected EDITSTART before EXECEND"
                assert next_edit_end == -1 or next_edit_end >= exec_end, "Detected EDITEND before EXECEND"
                assert next_exec_start == -1 or next_exec_start >= exec_end, "Detected nested EXECSTART before EXECEND"

                command_output = output[cursor:exec_end]
                blocks.append(
                    _CommandBlock(
                        command_parts=command_parts,
                        output=self._render(command_output),
                    )
                )
                
                # This marks the end of this command-output pair; clear command parts
                command_parts = []
                cursor = exec_end + len(_BlockMarker.EXEC_END.value)
                state = _ParseState.WAIT_EDIT_START

            else:
                raise RuntimeError(f"Unknown parse state: {state}")
        
        if state == _ParseState.WAIT_EDIT_END:
            # Waiting for edit end; currently entering command (includes carrying on from a previous incomplete command)
            if len(command_parts) > 0:
                # Currently awaiting additional input from an incomplete command;
                # Add that command as a block
                blocks.append(
                    _CommandBlock(
                        command_parts=command_parts,
                        output=None
                    )
                )
        elif state == _ParseState.WAIT_EXEC_END:
            # Waiting for completion of a currently running command;
            # Add that command as a block
            blocks.append(
                _CommandBlock(
                    command_parts=command_parts,
                    output=self._render(output[cursor:])
                )
            )

        return blocks

    def _on_session_finished(self):
        self._session_finished_event.set()
