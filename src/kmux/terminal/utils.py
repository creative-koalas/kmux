import logging

import pyte

logger = logging.getLogger(__name__)

DEFAULT_MAX_HISTORY_LINES = 10_000


def _line_to_text(line: pyte.screens.StaticDefaultDict[int, pyte.screens.Char]) -> str:
    # history stores lines as lists of Char; extract .data
    return "".join(line[key].data for key in sorted(line.keys()))


def render_bytes(
    data: bytes,
    screen_width: int = 80,
    screen_height: int = 24,
    max_history_lines: int = DEFAULT_MAX_HISTORY_LINES,
) -> list[str]:
    """Renders bytes as a terminal screen.

    :param data: The bytes to render.
    :param screen_width: The width of the terminal screen.
    :param screen_height: The height of the terminal screen.
    :param max_history_lines: Upper bound on pyte scrollback history rows.
    :return: The rendered screen. Each item is a row.
    """
    if not data:
        return [""] * screen_height

    newline_count = max(data.count(b"\n"), data.count(b"\r"))
    wrapped_estimate = len(data) // max(screen_width, 1) + 1
    estimated_lines = max(newline_count, wrapped_estimate, screen_height) + 100
    lines = min(estimated_lines, max(max_history_lines, screen_height))

    screen = pyte.HistoryScreen(columns=screen_width, lines=screen_height, history=lines)
    stream = pyte.Stream(screen)

    stream.feed(data.decode(errors="ignore"))

    top = [_line_to_text(line) for line in screen.history.top]
    current = list(screen.display)
    bottom = [_line_to_text(line) for line in screen.history.bottom]

    return top + current + bottom
