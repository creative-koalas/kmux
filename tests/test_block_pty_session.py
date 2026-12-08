from __future__ import annotations

import asyncio
import contextlib
import errno
import inspect
import os
import select
import signal
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from kmux.terminal.block_pty_session import (
    BlockPtySession,
    InvalidOperationError,
    _BlockMarker,
    _SessionStatus,
)
from kmux.terminal.pty_session import (
    PtySession,
    PtySessionClosedError,
    PtySessionStatus,
)
from kmux.terminal.utils import render_bytes
from kmux.terminal_server import (
    PtySessionItem,
    SessionLifecycle,
    TerminalServer,
    TerminalServerConfig,
)


class PartiallyStartedPtySession:
    status = PtySessionStatus.NOT_STARTED
    has_open_resources = True

    def __init__(self) -> None:
        self.stop_called = False

    async def stop(self) -> None:
        self.stop_called = True


class StartedPtySession:
    status = PtySessionStatus.RUNNING
    has_open_resources = True

    def __init__(self) -> None:
        self.stop_called = False
        self.writes: list[bytes] = []
        self.command_written = asyncio.Event()

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        self.stop_called = True

    async def write_bytes(self, data: bytes) -> None:
        self.writes.append(data)
        if len(self.writes) == 2:
            self.command_written.set()


class BlockPtySessionTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _m(session: BlockPtySession, marker: _BlockMarker) -> bytes:
        return session._marker_bytes[marker]

    async def test_start_waits_for_initial_edit_marker(self) -> None:
        session = BlockPtySession()
        pty_session = StartedPtySession()
        session._pty_session = pty_session
        start_task = asyncio.create_task(session.start())

        try:
            await asyncio.sleep(0)
            self.assertFalse(start_task.done())
            self.assertFalse(session.session_initialized)

            session._on_new_output(self._m(session, _BlockMarker.EDIT_START))
            await asyncio.wait_for(start_task, timeout=0.1)

            self.assertTrue(session.session_initialized)
            self.assertEqual(session._status, _SessionStatus.AWAITING_COMMAND)
        finally:
            if not start_task.done():
                start_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await start_task
            await session.stop()

    async def test_start_fails_when_pty_closes_before_initial_marker(self) -> None:
        session = BlockPtySession()
        pty_session = StartedPtySession()
        session._pty_session = pty_session
        start_task = asyncio.create_task(session.start())

        try:
            await asyncio.sleep(0)
            session._on_session_finished()

            with self.assertRaisesRegex(
                RuntimeError,
                "closed before marker initialization",
            ):
                await asyncio.wait_for(start_task, timeout=0.1)

            self.assertFalse(session.session_initialized)
        finally:
            if not start_task.done():
                start_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await start_task
            await session.stop()

    async def test_initial_output_callback_keeps_processing_until_marker(self) -> None:
        session = BlockPtySession()

        session._on_new_output(b"shell starting")
        session._on_new_output(self._m(session, _BlockMarker.EDIT_START))

        self.assertEqual(session._status, _SessionStatus.AWAITING_COMMAND)
        await session.stop()

    async def test_input_echo_does_not_signal_command_completion(self) -> None:
        session = BlockPtySession()
        session._on_new_output(self._m(session, _BlockMarker.EDIT_START))
        session._session_idle_event.clear()
        session._current_command_parts = ["echo still-being-entered"]
        session._last_write_time = time.monotonic() - 1

        session._on_new_output(b"echo still-being-entered")

        self.assertFalse(session._session_idle_event.is_set())
        await session.stop()

    async def test_submit_waits_for_complete_exec_marker_flow(self) -> None:
        session = BlockPtySession()
        pty_session = StartedPtySession()
        session._pty_session = pty_session
        session._on_new_output(self._m(session, _BlockMarker.EDIT_START))
        session._session_initialized = True
        submit_task = asyncio.create_task(
            session.submit_command("echo marker-flow", timeout_seconds=0.5)
        )

        try:
            await asyncio.wait_for(pty_session.command_written.wait(), timeout=0.1)

            session._on_new_output(b"echo marker-flow")
            self.assertFalse(submit_task.done())

            session._on_new_output(self._m(session, _BlockMarker.EDIT_END))
            session._on_new_output(
                self._m(session, _BlockMarker.EXEC_START) + b"marker-flow\r\n"
            )
            session._on_new_output(self._m(session, _BlockMarker.EXEC_END))
            self.assertFalse(submit_task.done())

            session._on_new_output(self._m(session, _BlockMarker.EDIT_START))
            result = await asyncio.wait_for(submit_task, timeout=0.1)

            self.assertEqual(result.result_type, "finished")
            self.assertEqual(result.output, "marker-flow")
        finally:
            if not submit_task.done():
                submit_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await submit_task
            await session.stop()

    async def test_snapshot_waits_for_markers_without_serializing_behind_submit(self) -> None:
        session = BlockPtySession()
        pty = StartedPtySession()
        session._pty_session = pty
        session._on_new_output(self._m(session, _BlockMarker.EDIT_START))
        submit = asyncio.create_task(session.submit_command("echo complete"))
        await asyncio.wait_for(pty.command_written.wait(), timeout=0.2)
        snapshot = asyncio.create_task(session.snapshot())
        try:
            session._on_new_output(b"echo complete" + self._m(session, _BlockMarker.EDIT_END))
            session._on_new_output(self._m(session, _BlockMarker.EXEC_START) + b"partial\r\n")
            early = await session.snapshot(wait_seconds=0.01)
            self.assertIn("partial", early)
            self.assertFalse(snapshot.done())
            self.assertFalse(submit.done())
            session._on_new_output(b"complete\r\n" + self._m(session, _BlockMarker.EXEC_END))
            self.assertFalse(snapshot.done())
            session._on_new_output(self._m(session, _BlockMarker.EDIT_START))
            result, output = await asyncio.wait_for(asyncio.gather(submit, snapshot), timeout=0.2)
            self.assertEqual(result.result_type, "finished")
            self.assertIn("complete", output)
            self.assertFalse(pty.stop_called)
        finally:
            for task in (submit, snapshot):
                if not task.done():
                    task.cancel()
            await asyncio.gather(submit, snapshot, return_exceptions=True)
            await session.stop()

    async def test_cancelled_snapshot_leaves_command_and_other_waiters_running(self) -> None:
        session = BlockPtySession()
        pty = StartedPtySession()
        session._pty_session = pty
        session._on_new_output(self._m(session, _BlockMarker.EDIT_START))
        await session.submit_command("echo once", timeout_seconds=0)
        session._on_new_output(
            b"echo once"
            + self._m(session, _BlockMarker.EDIT_END)
            + self._m(session, _BlockMarker.EXEC_START)
        )
        cancelled = asyncio.create_task(session.snapshot())
        remaining = asyncio.create_task(session.snapshot())
        await asyncio.sleep(0)
        cancelled.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await cancelled
        self.assertFalse(remaining.done())
        self.assertFalse(pty.stop_called)
        self.assertEqual(len(pty.writes), 2)
        session._on_new_output(
            b"once\r\n"
            + self._m(session, _BlockMarker.EXEC_END)
            + self._m(session, _BlockMarker.EDIT_START)
        )
        self.assertIn("once", await asyncio.wait_for(remaining, timeout=0.2))
        self.assertEqual(len(pty.writes), 2)
        await session.stop()

    async def test_snapshot_returns_on_need_for_input_or_reports_closed_session(self) -> None:
        session = BlockPtySession()
        session._on_new_output(
            self._m(session, _BlockMarker.EDIT_START) + self._m(session, _BlockMarker.EDIT_END)
        )
        waiting = asyncio.create_task(session.snapshot())
        await asyncio.sleep(0)
        session._on_new_output(self._m(session, _BlockMarker.EDIT_START))
        await asyncio.wait_for(waiting, timeout=0.2)
        self.assertEqual(session._status, _SessionStatus.INPUT_COMMAND)

        session._session_idle_event.clear()
        session._on_new_output(
            self._m(session, _BlockMarker.EDIT_END) + self._m(session, _BlockMarker.EXEC_START)
        )
        waiting = asyncio.create_task(session.snapshot())
        await asyncio.sleep(0)
        session._on_session_finished()
        with self.assertRaisesRegex(InvalidOperationError, "closed before command completion"):
            await asyncio.wait_for(waiting, timeout=0.2)
        await session.stop()

    async def test_stop_before_start_is_safe(self) -> None:
        session = BlockPtySession()

        await session.stop()

        self.assertFalse(session.session_initialized)

    async def test_stop_releases_partially_started_pty_resources(self) -> None:
        session = BlockPtySession()
        partial_pty_session = PartiallyStartedPtySession()
        session._pty_session = partial_pty_session

        await session.stop()

        self.assertTrue(partial_pty_session.stop_called)

    async def test_scrollback_is_bounded_and_handles_split_markers(self) -> None:
        max_bytes = 2048
        session = BlockPtySession(max_scrollback_bytes=max_bytes)
        pty = StartedPtySession()
        session._pty_session = pty

        # Feed initial prompt marker 1 byte at a time across chunk boundaries.
        for byte in self._m(session, _BlockMarker.EDIT_START):
            session._on_new_output(bytes([byte]))
        self.assertEqual(session._status, _SessionStatus.AWAITING_COMMAND)

        # Stream 10x the scrollback cap across several historical commands.
        for i in range(10):
            payload = (f"history-{i}-" + ("x" * 2048) + "\r\n").encode()
            session._on_new_output(
                self._m(session, _BlockMarker.EDIT_END)
                + self._m(session, _BlockMarker.EXEC_START)
                + payload
                + self._m(session, _BlockMarker.EXEC_END)
                + self._m(session, _BlockMarker.EDIT_START)
            )
            self.assertLessEqual(len(session._scrollback), max_bytes)

        # Submit a new command whose markers arrive split across arbitrary byte slices.
        submit = asyncio.create_task(session.submit_command("echo split-ok", timeout_seconds=1.0))
        await asyncio.wait_for(pty.command_written.wait(), timeout=0.2)

        wire = (
            b"echo split-ok"
            + self._m(session, _BlockMarker.EDIT_END)
            + self._m(session, _BlockMarker.EXEC_START)
            + b"split-ok\r\n"
            + self._m(session, _BlockMarker.EXEC_END)
            + self._m(session, _BlockMarker.EDIT_START)
        )
        for idx in range(0, len(wire), 7):
            session._on_new_output(wire[idx : idx + 7])

        result = await asyncio.wait_for(submit, timeout=0.2)
        self.assertEqual(result.result_type, "finished")
        self.assertEqual(result.output, "split-ok")
        self.assertLessEqual(len(session._scrollback), max_bytes)
        self.assertIn("split-ok", await session.snapshot(include_all=False, wait_seconds=0))
        self.assertNotIn("history-0-", await session.snapshot(include_all=True, wait_seconds=0))
        await session.stop()

    async def test_submit_renders_only_target_command_block(self) -> None:
        session = BlockPtySession()
        pty = StartedPtySession()
        session._pty_session = pty
        session._on_new_output(self._m(session, _BlockMarker.EDIT_START))

        for i in range(5):
            session._on_new_output(
                self._m(session, _BlockMarker.EDIT_END)
                + self._m(session, _BlockMarker.EXEC_START)
                + f"old-output-{i}\r\n".encode()
                + self._m(session, _BlockMarker.EXEC_END)
                + self._m(session, _BlockMarker.EDIT_START)
            )

        rendered_payloads: list[bytes] = []

        def spy_render(data: bytes, screen_width: int = 80, screen_height: int = 24) -> list[str]:
            rendered_payloads.append(data)
            return render_bytes(data, screen_width=screen_width, screen_height=screen_height)

        with patch("kmux.terminal.block_pty_session.render_bytes", side_effect=spy_render):
            submit = asyncio.create_task(session.submit_command("echo latest", timeout_seconds=1.0))
            await asyncio.wait_for(pty.command_written.wait(), timeout=0.2)
            session._on_new_output(
                b"echo latest"
                + self._m(session, _BlockMarker.EDIT_END)
                + self._m(session, _BlockMarker.EXEC_START)
                + b"latest-only\r\n"
                + self._m(session, _BlockMarker.EXEC_END)
                + self._m(session, _BlockMarker.EDIT_START)
            )
            result = await asyncio.wait_for(submit, timeout=0.2)

        self.assertEqual(result.result_type, "finished")
        self.assertEqual(result.output, "latest-only")
        self.assertEqual(rendered_payloads, [b"latest-only\r\n"])
        await session.stop()

    async def test_large_render_offloads_to_worker_thread(self) -> None:
        session = BlockPtySession()
        loop_thread = threading.get_ident()
        render_threads: list[int] = []

        def spy_render(data: bytes, screen_width: int = 80, screen_height: int = 24) -> list[str]:
            render_threads.append(threading.get_ident())
            return render_bytes(data, screen_width=screen_width, screen_height=screen_height)

        large_payload = (b"line-content-0123456789\r\n" * 600)  # > 8 KiB
        with patch("kmux.terminal.block_pty_session.render_bytes", side_effect=spy_render):
            rendered = await session._render_async(large_payload)

        self.assertIn("line-content-0123456789", rendered)
        self.assertEqual(len(render_threads), 1)
        self.assertNotEqual(render_threads[0], loop_thread)
        await session.stop()

    async def test_render_bytes_bounds_pyte_history(self) -> None:
        rows = render_bytes(b"row\r\n" * 2000, screen_width=80, screen_height=24, max_history_lines=100)
        self.assertLessEqual(len(rows), 124)

    async def test_multiline_incomplete_after_previous_completed_command(self) -> None:
        session = BlockPtySession()
        pty = StartedPtySession()
        session._pty_session = pty
        session._on_new_output(self._m(session, _BlockMarker.EDIT_START))

        # Complete an earlier command first.
        session._on_new_output(
            self._m(session, _BlockMarker.EDIT_END)
            + self._m(session, _BlockMarker.EXEC_START)
            + b"earlier\r\n"
            + self._m(session, _BlockMarker.EXEC_END)
            + self._m(session, _BlockMarker.EDIT_START)
        )

        # Now submit an incomplete first line -> must report command_incomplete, not earlier output.
        submit1 = asyncio.create_task(session.submit_command('echo "hello', timeout_seconds=1.0))
        await asyncio.wait_for(pty.command_written.wait(), timeout=0.2)
        session._on_new_output(
            self._m(session, _BlockMarker.EDIT_END) + self._m(session, _BlockMarker.EDIT_START)
        )
        res1 = await asyncio.wait_for(submit1, timeout=0.2)
        self.assertEqual(res1.result_type, "command_incomplete")
        self.assertIsNone(res1.output)

        # Complete the second line -> must return finished with combined buffer.
        pty.command_written.clear()
        pty.writes.clear()
        submit2 = asyncio.create_task(session.submit_command('world"', timeout_seconds=1.0))
        await asyncio.wait_for(pty.command_written.wait(), timeout=0.2)
        session._on_new_output(
            self._m(session, _BlockMarker.EDIT_END)
            + self._m(session, _BlockMarker.EXEC_START)
            + b"hello\r\nworld\r\n"
            + self._m(session, _BlockMarker.EXEC_END)
            + self._m(session, _BlockMarker.EDIT_START)
        )
        res2 = await asyncio.wait_for(submit2, timeout=0.2)
        self.assertEqual(res2.result_type, "finished")
        self.assertEqual(res2.command_buffer, 'echo "hello\nworld"')
        self.assertEqual(res2.output, "hello\nworld")
        await session.stop()

    async def test_enter_root_password_does_not_deadlock_while_submit_waits(self) -> None:
        session = BlockPtySession(root_password="s3cr3t")
        pty = StartedPtySession()
        session._pty_session = pty
        session._on_new_output(self._m(session, _BlockMarker.EDIT_START))
        session._session_initialized = True

        server = TerminalServer(
            config=TerminalServerConfig(general_tool_call_timeout_seconds=0.3),
        )
        server._session_items["t_sudo"] = PtySessionItem(
            session=session,
            lifecycle=SessionLifecycle.READY,
            state_version=1,
        )

        submit = asyncio.create_task(
            server.submit_command("t_sudo", "sudo id", timeout_seconds=5.0)
        )
        try:
            await asyncio.wait_for(pty.command_written.wait(), timeout=0.2)
            session._on_new_output(
                b"sudo id"
                + self._m(session, _BlockMarker.EDIT_END)
                + self._m(session, _BlockMarker.EXEC_START)
                + b"[sudo] password: "
            )

            # submit_command is holding _tool_lock while awaiting _wait_until_idle;
            # enter_root_password must complete immediately instead of deadlocking.
            await asyncio.wait_for(server.enter_root_password("t_sudo"), timeout=0.2)
            self.assertIn(b"s3cr3t\r", pty.writes)

            session._on_new_output(
                b"\r\nuid=0(root)\r\n"
                + self._m(session, _BlockMarker.EXEC_END)
                + self._m(session, _BlockMarker.EDIT_START)
            )
            transcript = await asyncio.wait_for(submit, timeout=0.2)
            self.assertIn("uid=0(root)", transcript)
        finally:
            if not submit.done():
                submit.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await submit
            await server.stop()

    async def test_enter_root_password_rejects_idle_or_unconfigured_session(self) -> None:
        session = BlockPtySession(root_password=None)
        session._on_new_output(self._m(session, _BlockMarker.EDIT_START))

        with self.assertRaises(InvalidOperationError):
            await session.enter_root_password()

        session._on_new_output(
            self._m(session, _BlockMarker.EDIT_END) + self._m(session, _BlockMarker.EXEC_START)
        )
        with self.assertRaises(ValueError):
            await session.enter_root_password()
        await session.stop()

    async def test_marker_salt_is_unique_per_session_and_not_hardcoded(self) -> None:
        legacy_salt = "1b3e62c774b44f78898be928a7aa6532"
        s1 = BlockPtySession()
        s2 = BlockPtySession()
        try:
            self.assertEqual(len(s1._marker_salt), 32)
            self.assertEqual(len(s2._marker_salt), 32)
            self.assertNotEqual(s1._marker_salt, s2._marker_salt)
            self.assertNotEqual(s1._marker_salt, legacy_salt)
            self.assertNotEqual(s2._marker_salt, legacy_salt)
            self.assertIn(s1._marker_salt, s1._pty_session._zshrc_patch)
            self.assertNotIn(legacy_salt, s1._pty_session._zshrc_patch)
        finally:
            await s1.stop()
            await s2.stop()

    async def test_spoofed_and_interleaved_markers_never_brick_session(self) -> None:
        session = BlockPtySession()
        pty = StartedPtySession()
        session._pty_session = pty
        session._on_new_output(self._m(session, _BlockMarker.EDIT_START))

        # Spoofed legacy-salt markers during an active command must be completely ignored.
        submit = asyncio.create_task(session.submit_command("cat untrusted", timeout_seconds=1.0))
        await asyncio.wait_for(pty.command_written.wait(), timeout=0.2)
        session._on_new_output(
            self._m(session, _BlockMarker.EDIT_END)
            + self._m(session, _BlockMarker.EXEC_START)
            + b"before\r\n"
            + b"\x1bPkmux;EXECEND;1b3e62c774b44f78898be928a7aa6532\x1b\\"
            + b"\x1bPkmux;EDITSTART;1b3e62c774b44f78898be928a7aa6532\x1b\\"
            + b"after\r\n"
        )
        await asyncio.sleep(0)
        self.assertFalse(submit.done())
        self.assertEqual(session._status, _SessionStatus.EXECUTING)

        session._on_new_output(
            self._m(session, _BlockMarker.EXEC_END) + self._m(session, _BlockMarker.EDIT_START)
        )
        res = await asyncio.wait_for(submit, timeout=0.2)
        self.assertEqual(res.result_type, "finished")
        self.assertIn("before", res.output)
        self.assertIn("after", res.output)

        # Even pathological sequences using the session's own salt must never raise AssertionError/RuntimeError.
        with self.assertLogs("kmux.terminal.block_pty_session", level="WARNING"):
            session._on_new_output(
                self._m(session, _BlockMarker.EDIT_START)  # nested EDITSTART
                + self._m(session, _BlockMarker.EXEC_END)  # EXECEND before EDITEND
                + self._m(session, _BlockMarker.EDIT_END)  # stray EDITEND
                + self._m(session, _BlockMarker.EXEC_START)  # EXECSTART without EDITSTART
                + b"corrupted\r\n"
                + self._m(session, _BlockMarker.EDIT_END)  # EDITEND during EXEC
                + self._m(session, _BlockMarker.EXEC_START)  # nested EXECSTART during EXEC
                + self._m(session, _BlockMarker.EDIT_START)  # EDITSTART during EXEC
                + self._m(session, _BlockMarker.EXEC_END)  # stray EXECEND
                + self._m(session, _BlockMarker.EDIT_START)  # clean prompt restored
            )

        # Session recovers cleanly and can run normal commands afterwards.
        pty.command_written.clear()
        pty.writes.clear()
        submit2 = asyncio.create_task(session.submit_command("echo recovered", timeout_seconds=1.0))
        await asyncio.wait_for(pty.command_written.wait(), timeout=0.2)
        session._on_new_output(
            self._m(session, _BlockMarker.EDIT_END)
            + self._m(session, _BlockMarker.EXEC_START)
            + b"recovered\r\n"
            + self._m(session, _BlockMarker.EXEC_END)
            + self._m(session, _BlockMarker.EDIT_START)
        )
        res2 = await asyncio.wait_for(submit2, timeout=0.2)
        self.assertEqual(res2.result_type, "finished")
        self.assertEqual(res2.output, "recovered")
        await session.stop()


class PtySessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_stop_releases_resources_from_partial_startup(self) -> None:
        on_closed = Mock()
        session = PtySession(on_session_closed_callback=on_closed)
        session._pid = 999_999
        session._master_fd = 42

        with (
            patch.object(session, "_remove_reader_and_writer") as remove_reader,
            patch("kmux.terminal.pty_session.os.close") as close_fd,
            patch("kmux.terminal.pty_session.psutil.pid_exists", return_value=False),
        ):
            await session.stop()
            await session._reap_child_task

        remove_reader.assert_called_once()
        close_fd.assert_called_once_with(42)
        on_closed.assert_called_once()
        self.assertEqual(session.status, PtySessionStatus.FINISHED)
        self.assertFalse(session.has_open_resources)

    async def test_stop_finishes_when_child_exits_before_kill(self) -> None:
        on_closed = Mock()
        session = PtySession(on_session_closed_callback=on_closed)
        session._started = True
        session._pid = 999_999
        session._master_fd = 42

        with (
            patch.object(session, "_remove_reader_and_writer"),
            patch("kmux.terminal.pty_session.os.close"),
            patch("kmux.terminal.pty_session.psutil.pid_exists", return_value=True),
            patch(
                "kmux.terminal.pty_session.os.kill",
                side_effect=ProcessLookupError,
            ),
        ):
            await session.stop()
            await session._reap_child_task

        on_closed.assert_called_once()
        self.assertEqual(session.status, PtySessionStatus.FINISHED)

    async def test_reaper_polls_waitpid_without_blocking_thread(self) -> None:
        session = PtySession()
        waitpid_results = [(0, 0), (999_999, 0)]

        with patch(
            "kmux.terminal.pty_session.os.waitpid",
            side_effect=waitpid_results,
        ) as waitpid:
            await session._reap_child(999_999)

        self.assertEqual(
            waitpid.call_args_list,
            [
                unittest.mock.call(999_999, os.WNOHANG),
                unittest.mock.call(999_999, os.WNOHANG),
            ],
        )
        self.assertNotIn("asyncio.to_thread", inspect.getsource(PtySession._reap_child))

    async def test_reaper_consumes_expected_os_errors(self) -> None:
        session = PtySession()

        for error in (ChildProcessError(), ProcessLookupError()):
            with patch("kmux.terminal.pty_session.os.waitpid", side_effect=error):
                await session._reap_child(999_999)

    async def test_child_exec_failure_calls_os_exit_127_without_unwinding(self) -> None:
        session = PtySession()

        class ChildExited(BaseException):
            def __init__(self, code: int) -> None:
                self.code = code

        dir_existed_at_exit: list[bool] = []

        def fake_exit(code: int) -> None:
            dir_existed_at_exit.append(
                session._tmp_zshrc_directory is not None
                and session._tmp_zshrc_directory.exists()
            )
            raise ChildExited(code)

        with (
            patch("kmux.terminal.pty_session.pty.fork", return_value=(0, -1)),
            patch("kmux.terminal.pty_session.os.execvpe", side_effect=FileNotFoundError("no zsh")),
            patch("kmux.terminal.pty_session.os._exit", side_effect=fake_exit) as os_exit,
            self.assertRaises(ChildExited) as caught,
        ):
            await session.start()

        self.assertEqual(caught.exception.code, 127)
        os_exit.assert_called_once_with(127)
        self.assertEqual(dir_existed_at_exit, [True])
        session._cleanup_zshrc_directory()

    async def test_zshrc_temp_dir_cleaned_deterministically_on_start_failure_and_stop(self) -> None:
        # 1) Pre-fork failure deletes temp directory immediately.
        failing = PtySession()
        created_dirs: list[Path] = []

        async def fail_configure(directory: Path) -> None:
            created_dirs.append(directory)
            raise OSError("disk full")

        with (
            patch.object(failing, "_configure_zshrc", side_effect=fail_configure),
            self.assertRaises(OSError),
        ):
            await failing.start()
        self.assertEqual(len(created_dirs), 1)
        self.assertFalse(created_dirs[0].exists())
        self.assertIsNone(failing._tmp_zshrc_directory)

        # 2) Normal stop deterministically removes the temp directory without pending cleanup tasks.
        session = PtySession()
        read_fd, write_fd = os.pipe()
        os.close(write_fd)
        with (
            patch("kmux.terminal.pty_session.pty.fork", return_value=(999_999, read_fd)),
            patch("kmux.terminal.pty_session.fcntl.ioctl"),
            patch("kmux.terminal.pty_session.psutil.Process", side_effect=psutil.NoSuchProcess(999_999)),
        ):
            await session.start()

        tmp_dir = session._tmp_zshrc_directory
        self.assertIsNotNone(tmp_dir)
        self.assertTrue(tmp_dir.exists())

        with patch("kmux.terminal.pty_session.psutil.pid_exists", return_value=False):
            await session.stop()
            await session._reap_child_task

        self.assertFalse(tmp_dir.exists())
        self.assertIsNone(session._tmp_zshrc_directory)

    async def test_stop_guards_fallback_kill_against_reused_pid_and_permission_error(self) -> None:
        # Reused PID (different create_time) must NOT be signalled.
        session = PtySession()
        session._started = True
        session._pid = 999_999
        session._pid_create_time = 1000.0
        session._master_fd = 42

        fake_proc = Mock()
        fake_proc.create_time.return_value = 2000.0

        with (
            patch.object(session, "_remove_reader_and_writer"),
            patch("kmux.terminal.pty_session.os.close"),
            patch("kmux.terminal.pty_session.psutil.pid_exists", return_value=True),
            patch("kmux.terminal.pty_session.psutil.Process", return_value=fake_proc),
            patch("kmux.terminal.pty_session.os.kill") as kill_mock,
        ):
            await session.stop()
            await session._reap_child_task

        kill_mock.assert_not_called()

        # PermissionError on fallback os.kill must be handled cleanly.
        session2 = PtySession()
        session2._started = True
        session2._pid = 999_998
        session2._pid_create_time = 1000.0
        session2._master_fd = 43

        matching_proc = Mock()
        matching_proc.create_time.return_value = 1000.0

        with (
            patch.object(session2, "_remove_reader_and_writer"),
            patch("kmux.terminal.pty_session.os.close"),
            patch("kmux.terminal.pty_session.psutil.pid_exists", return_value=True),
            patch("kmux.terminal.pty_session.psutil.Process", return_value=matching_proc),
            patch("kmux.terminal.pty_session.os.kill", side_effect=PermissionError),
        ):
            await session2.stop()
            await session2._reap_child_task

        self.assertEqual(session2.status, PtySessionStatus.FINISHED)

    async def test_eof_in_on_readable_triggers_child_exited_and_removes_reader(self) -> None:
        session = PtySession()
        session._master_fd = 42

        with (
            patch.object(session, "_remove_reader_and_writer") as remove_rw,
            patch("kmux.terminal.pty_session.os.read", side_effect=[b"hello", b""]),
        ):
            session._on_readable()

        self.assertTrue(session._child_exited_event.is_set())
        remove_rw.assert_called_once()
        self.assertEqual(session._rx_q.get_nowait(), b"hello")

    async def test_eio_in_on_readable_removes_reader_and_triggers_child_exited(self) -> None:
        session = PtySession()
        session._master_fd = 42

        with (
            patch.object(session, "_remove_reader_and_writer") as remove_rw,
            patch("kmux.terminal.pty_session.os.read", side_effect=OSError(errno.EIO, "Input/output error")),
        ):
            session._on_readable()

        self.assertTrue(session._child_exited_event.is_set())
        remove_rw.assert_called_once()


class PtySessionAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_stop_does_not_wait_for_child_reaping(self) -> None:
        session = PtySession()
        session._started = True
        session._pid = 999_999
        session._master_fd = 42
        with (
            patch.object(session, "_remove_reader_and_writer"),
            patch("kmux.terminal.pty_session.os.close"),
            patch("kmux.terminal.pty_session.psutil.pid_exists", return_value=False),
            patch("kmux.terminal.pty_session.os.waitpid", return_value=(0, 0)),
        ):
            await session.stop()

            self.assertTrue(session._reap_child_task)
            self.assertFalse(session._reap_child_task.done())
            session._reap_child_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await session._reap_child_task

    async def test_stop_cancels_child_exit_watcher(self) -> None:
        session = PtySession()
        session._started = True
        session._pid = 999_999
        session._master_fd = 42
        output_reader_task = asyncio.create_task(asyncio.Event().wait())
        child_exit_task = asyncio.create_task(asyncio.Event().wait())
        session._output_reader_task = output_reader_task
        session._close_on_child_exit_task = child_exit_task

        try:
            with (
                patch.object(session, "_remove_reader_and_writer"),
                patch("kmux.terminal.pty_session.os.close"),
                patch("kmux.terminal.pty_session.psutil.pid_exists", return_value=False),
            ):
                await session.stop()

            await asyncio.sleep(0)
            self.assertTrue(child_exit_task.cancelled())
        finally:
            output_reader_task.cancel()
            child_exit_task.cancel()
            await asyncio.gather(
                output_reader_task,
                child_exit_task,
                return_exceptions=True,
            )

    async def test_stop_reaps_real_child_and_closes_real_fd(self) -> None:
        read_fd, write_fd = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(read_fd)
            os.close(write_fd)
            os.pause()
            os._exit(0)

        session = PtySession()
        session._started = True
        session._pid = pid
        session._master_fd = read_fd
        os.close(write_fd)

        try:
            await session.stop()
            await asyncio.wait_for(session._reap_child_task, timeout=1.0)

            with self.assertRaises(OSError):
                os.fstat(read_fd)
            with self.assertRaises(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, 9)
            with contextlib.suppress(ChildProcessError):
                os.waitpid(pid, 0)
            with contextlib.suppress(OSError):
                os.close(read_fd)


def _is_running(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


async def _exited(pid: int, timeout: float = 1.0) -> bool:
    # A killed process can take a moment to be torn down (notably on macOS).
    deadline = time.monotonic() + timeout
    while _is_running(pid):
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.02)
    return True


def _kill_and_reap(pids: list[int]) -> None:
    for pid in pids:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        with contextlib.suppress(ChildProcessError):
            os.waitpid(pid, 0)


def _fork_terminal_session(
    kinds: list[str], *, new_session: bool = True
) -> tuple[int, list[int]]:
    """Forks a session leader standing in for zsh, with one process per kind.

    - ``job``: its own process group, like a shell job.
    - ``stubborn``: a job that ignores SIGHUP and SIGTERM.
    - ``escaped``: left the session with setsid().

    With ``new_session=False`` the forked process stays in our session.
    Returns the leader PID and the descendants' PIDs once each is set up.
    """
    read_fd, write_fd = os.pipe()
    leader = os.fork()
    if leader == 0:
        try:
            os.close(read_fd)
            if new_session:
                os.setsid()
            for kind in kinds:
                if os.fork() == 0:
                    if kind in {"job", "stubborn"}:
                        os.setpgid(0, 0)
                    if kind == "stubborn":
                        signal.signal(signal.SIGHUP, signal.SIG_IGN)
                        signal.signal(signal.SIGTERM, signal.SIG_IGN)
                    if kind == "escaped":
                        os.setsid()
                    os.write(write_fd, f"{os.getpid()}\n".encode())
                    while True:
                        time.sleep(60)
            os.close(write_fd)
            while True:
                time.sleep(60)
        finally:
            os._exit(0)

    os.close(write_fd)
    data = b""
    deadline = time.monotonic() + 5
    while data.count(b"\n") < len(kinds):
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([read_fd], [], [], remaining)[0]:
            raise AssertionError("forked session did not start")
        chunk = os.read(read_fd, 4096)
        if not chunk:
            raise AssertionError("forked session exited early")
        data += chunk
    os.close(read_fd)
    return leader, [int(pid) for pid in data.split()]


class PtySessionProcessTreeTests(unittest.IsolatedAsyncioTestCase):
    """Stop terminates the shell's whole POSIX session, and nothing else."""

    def _session_for(self, leader: int, grace: float = 0.3) -> PtySession:
        session = PtySession(termination_grace_seconds=grace)
        session._started = True
        session._pid = leader
        session._pid_create_time = psutil.Process(leader).create_time()
        # A pipe stands in for the PTY master; it has no foreground group.
        session._master_fd, self._master_write_fd = os.pipe()
        return session

    async def asyncSetUp(self) -> None:
        self.cleanup_pids: list[int] = []

    async def asyncTearDown(self) -> None:
        _kill_and_reap(self.cleanup_pids)
        with contextlib.suppress(OSError, AttributeError):
            os.close(self._master_write_fd)

    async def test_stop_terminates_every_process_group_in_the_session(self) -> None:
        leader, (job, sibling_job) = _fork_terminal_session(["job", "job"])
        self.cleanup_pids += [leader, job, sibling_job]
        on_closed = Mock()
        session = self._session_for(leader)
        session._on_session_closed_callback = on_closed

        await asyncio.wait_for(session.stop(), timeout=2)
        await asyncio.wait_for(session._reap_child_task, timeout=1)

        self.assertTrue(await _exited(job))
        self.assertTrue(await _exited(sibling_job))
        on_closed.assert_called_once()
        self.assertEqual(session.status, PtySessionStatus.FINISHED)
        self.assertFalse(session.has_open_resources)

    async def test_stop_kills_jobs_that_ignore_hangup_and_terminate(self) -> None:
        leader, (stubborn,) = _fork_terminal_session(["stubborn"])
        self.cleanup_pids += [leader, stubborn]
        session = self._session_for(leader, grace=0.3)

        started = time.monotonic()
        with self.assertLogs("kmux.terminal.pty_session", level="WARNING"):
            await asyncio.wait_for(session.stop(), timeout=2)

        self.assertGreaterEqual(time.monotonic() - started, 0.3)
        self.assertTrue(await _exited(stubborn))

    async def test_stop_leaves_processes_outside_the_session_running(self) -> None:
        # setsid() leaves the terminal session, so stop cannot reach it.
        leader, (job, escaped) = _fork_terminal_session(["job", "escaped"])
        outsider = _fork_terminal_session([], new_session=False)[0]
        self.cleanup_pids += [leader, job, escaped, outsider]
        session = self._session_for(leader)

        await asyncio.wait_for(session.stop(), timeout=2)

        self.assertTrue(await _exited(job))
        self.assertTrue(_is_running(escaped))
        self.assertTrue(_is_running(outsider))

    async def test_concurrent_stops_share_one_stop_that_survives_cancellation(self) -> None:
        leader, (stubborn,) = _fork_terminal_session(["stubborn"])
        self.cleanup_pids += [leader, stubborn]
        on_closed = Mock()
        session = self._session_for(leader, grace=0.3)
        session._on_session_closed_callback = on_closed

        with self.assertLogs("kmux.terminal.pty_session", level="WARNING"):
            first = asyncio.create_task(session.stop())
            cancelled = asyncio.create_task(session.stop())
            await asyncio.sleep(0.05)
            cancelled.cancel()
            await asyncio.wait_for(first, timeout=2)
            await asyncio.wait_for(session.stop(), timeout=0.1)

        with self.assertRaises(asyncio.CancelledError):
            await cancelled
        on_closed.assert_called_once()
        self.assertTrue(await _exited(stubborn))
        with self.assertRaises(PtySessionClosedError):
            await session.write_bytes(b"echo late\r")
