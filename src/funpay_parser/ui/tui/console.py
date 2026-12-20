"""Rich console theme, banner, Windows UTF-8 setup, and cancellable async prompts."""

from __future__ import annotations

import asyncio
import sys
import threading
from collections.abc import Sequence
from typing import TextIO, TypeVar

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, InvalidResponse, Prompt, PromptBase
from rich.theme import Theme

FP_BLUE = "#2375B7"
FP_WHITE = "#FFFFFF"

funpay_theme = Theme(
    {
        "prompt.choices": f"bold {FP_BLUE}",
        "prompt.default": f"bold {FP_WHITE}",
    }
)
console = Console(
    highlight=False,
    theme=funpay_theme,
    color_system="truecolor",
    legacy_windows=False,
)

_T = TypeVar("_T")


def configure_windows_console() -> None:
    """Configure UTF-8 stdio streams and Windows VT ANSI mode cleanly."""
    if sys.platform != "win32":
        return
    try:
        for stream_obj in (sys.stdout, sys.stderr):
            reconf = getattr(stream_obj, "reconfigure", None)
            if callable(reconf):
                reconf(encoding="utf-8")
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
        kernel32.GetStdHandle.restype = wintypes.HANDLE
        kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetConsoleMode.restype = wintypes.BOOL
        kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.SetConsoleMode.restype = wintypes.BOOL
        invalid_handle = wintypes.HANDLE(-1).value
        for std_id in (-11, -12):
            handle = kernel32.GetStdHandle(wintypes.DWORD(std_id & 0xFFFFFFFF))
            if handle and handle != invalid_handle:
                mode = wintypes.DWORD()
                if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                    kernel32.SetConsoleMode(handle, wintypes.DWORD(mode.value | 0x0004))
    except (OSError, AttributeError, ValueError):
        pass


def _resolve_stream_fd(in_stream: TextIO) -> int:
    try:
        return in_stream.fileno()
    except (AttributeError, OSError, ValueError):
        return -1


def _resolve_future_line(fut: asyncio.Future[str], line: str) -> None:
    if fut.done():
        return
    if line == "":
        fut.set_exception(EOFError())
    else:
        fut.set_result(line.rstrip("\r\n"))


def _resolve_future_error(fut: asyncio.Future[str], exc: BaseException) -> None:
    if not fut.done():
        fut.set_exception(exc)


def _schedule_on_loop(loop: asyncio.AbstractEventLoop, fn: object, *args: object) -> None:
    try:
        if not loop.is_closed():
            loop.call_soon_threadsafe(fn, *args)  # type: ignore[arg-type]
    except RuntimeError:
        pass


async def _try_unix_reader_input(
    loop: asyncio.AbstractEventLoop,
    in_stream: TextIO,
) -> tuple[bool, str]:
    fd = _resolve_stream_fd(in_stream)
    if fd < 0:
        return False, ""

    fut: asyncio.Future[str] = loop.create_future()

    def _on_readable() -> None:
        if fut.done():
            return
        try:
            line = in_stream.readline()
        except BaseException as exc:
            fut.set_exception(exc)
            return
        _resolve_future_line(fut, line)

    try:
        loop.add_reader(fd, _on_readable)
    except (NotImplementedError, OSError, ValueError):
        return False, ""

    try:
        return True, await fut
    finally:
        try:
            loop.remove_reader(fd)
        except (NotImplementedError, OSError, ValueError):
            pass


async def _threaded_readline_input(
    loop: asyncio.AbstractEventLoop,
    in_stream: TextIO,
) -> str:
    fut_fallback: asyncio.Future[str] = loop.create_future()

    def _read_line_worker() -> None:
        try:
            line = in_stream.readline()
        except BaseException as exc:
            _schedule_on_loop(loop, _resolve_future_error, fut_fallback, exc)
            return
        _schedule_on_loop(loop, _resolve_future_line, fut_fallback, line)

    threading.Thread(target=_read_line_worker, daemon=True, name="tui-async-input").start()
    return await fut_fallback


async def async_input(prompt_text: str = "", *, stream: TextIO | None = None) -> str:
    """Read a line without blocking event loop cancellation or asyncio.run shutdown."""
    if prompt_text:
        sys.stdout.write(prompt_text)
        sys.stdout.flush()

    in_stream = sys.stdin if stream is None else stream
    loop = asyncio.get_running_loop()

    if sys.platform != "win32":
        handled, value = await _try_unix_reader_input(loop, in_stream)
        if handled:
            return value

    return await _threaded_readline_input(loop, in_stream)


async def _drive_rich_prompt(
    prompt_obj: PromptBase[_T],
    *,
    default: object,
    has_default: bool,
    stream: TextIO | None,
    target_console: Console,
) -> _T:
    while True:
        prompt_obj.pre_prompt()
        rendered_prompt = prompt_obj.make_prompt(default if has_default else ...)
        target_console.print(rendered_prompt, end="")
        value = await async_input("", stream=stream)
        if value == "" and has_default:
            return default  # type: ignore[return-value]
        try:
            return prompt_obj.process_response(value)
        except InvalidResponse as error:
            prompt_obj.on_validate_error(value, error)


async def async_prompt(
    prompt_text: str,
    *,
    choices: Sequence[str] | None = None,
    default: str | None = None,
    show_default: bool = True,
    show_choices: bool = True,
    stream: TextIO | None = None,
    target_console: Console | None = None,
) -> str:
    """Cancellable Rich Prompt wrapper for asyncio loops."""
    active_console = console if target_console is None else target_console
    prompt_obj = Prompt(
        prompt_text,
        console=active_console,
        choices=list(choices) if choices is not None else None,
        show_default=show_default,
        show_choices=show_choices,
    )
    has_default = default is not None
    return await _drive_rich_prompt(
        prompt_obj,
        default=default,
        has_default=has_default,
        stream=stream,
        target_console=active_console,
    )


async def async_confirm(
    prompt_text: str,
    *,
    default: bool | None = None,
    show_default: bool = True,
    stream: TextIO | None = None,
    target_console: Console | None = None,
) -> bool:
    """Cancellable Rich Confirm wrapper for asyncio loops."""
    active_console = console if target_console is None else target_console
    prompt_obj = Confirm(
        prompt_text,
        console=active_console,
        show_default=show_default,
    )
    has_default = default is not None
    return await _drive_rich_prompt(
        prompt_obj,
        default=default,
        has_default=has_default,
        stream=stream,
        target_console=active_console,
    )


def show_banner(*, target_console: Console | None = None, clear_screen: bool = True) -> None:
    """Render the aligned FUNPAY ASCII banner."""
    active_console = console if target_console is None else target_console
    if clear_screen:
        print("\033[2J\033[H", end="", flush=True)
    f_u = [
        "  ███████╗ ██╗   ██╗",
        "  ██╔════╝ ██║   ██║",
        "  █████╗   ██║   ██║",
        "  ██╔══╝   ██║   ██║",
        "  ██║      ╚██████╔╝",
        "  ╚═╝       ╚═════╝ ",
    ]
    arr = [
        "    ▄█▄    ",
        "  ▄█████▄  ",
        "▄█████████▄",
        "  ▀██████  ",
        "    ▀████  ",
        "  ▄   ▀██  ",
        "  ██▄   ▀  ",
        "  ████▄    ",
        "  ██████▄  ",
        "▀█████████▀",
        "  ▀█████▀  ",
        "    ▀█▀    ",
    ]
    p_a_y = [
        "██████╗   █████╗  ██╗   ██╗",
        "██╔══██╗ ██╔══██╗ ╚██╗ ██╔╝",
        "██████╔╝ ███████║  ╚████╔╝ ",
        "██╔═══╝  ██╔══██║   ╚██╔╝  ",
        "██║      ██║  ██║    ██║   ",
        "╚═╝      ╚═╝  ╚═╝    ╚═╝   ",
    ]
    indent = " " * 23
    lines = [
        f"{indent}[bold {FP_BLUE}]{arr[0]}[/bold {FP_BLUE}]",
        f"{indent}[bold {FP_BLUE}]{arr[1]}[/bold {FP_BLUE}]",
        f"{indent}[bold {FP_BLUE}]{arr[2]}[/bold {FP_BLUE}]",
    ]
    for i in range(6):
        lines.append(
            f"[bold {FP_WHITE}]{f_u[i]}[/bold {FP_WHITE}]   "
            f"[bold {FP_BLUE}]{arr[i + 3]}[/bold {FP_BLUE}]   "
            f"[bold {FP_BLUE}]{p_a_y[i]}[/bold {FP_BLUE}]"
        )
    lines.extend(
        [
            f"{indent}[bold {FP_BLUE}]{arr[9]}[/bold {FP_BLUE}]",
            f"{indent}[bold {FP_BLUE}]{arr[10]}[/bold {FP_BLUE}]",
            f"{indent}[bold {FP_BLUE}]{arr[11]}[/bold {FP_BLUE}]",
            f"    [bold {FP_WHITE}]SQLITE-FIRST MARKET SCRAPER & ANALYTICS[/bold {FP_WHITE}] [{FP_BLUE}](v1.0.0)[/{FP_BLUE}]",
        ]
    )
    active_console.print(Panel("\n".join(lines), border_style=FP_BLUE, expand=False))


__all__ = [
    "FP_BLUE",
    "FP_WHITE",
    "async_confirm",
    "async_input",
    "async_prompt",
    "configure_windows_console",
    "console",
    "funpay_theme",
    "show_banner",
]
