from __future__ import annotations

import asyncio
import sys
import threading
from typing import Any, TextIO

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, InvalidResponse, Prompt
from rich.theme import Theme


FP_BLUE = "#2375B7"
FP_WHITE = "#FFFFFF"

funpay_theme = Theme({
    "prompt.choices": f"bold {FP_BLUE}",
    "prompt.default": f"bold {FP_WHITE}",
})
console = Console(
    highlight=False,
    theme=funpay_theme,
    color_system="truecolor",
    legacy_windows=False
)


async def async_input(prompt_text: str = "", *, stream: TextIO | None = None) -> str:
    """Cancellable input wrapper that never stalls asyncio.run() executor shutdown on Ctrl+C."""
    if prompt_text:
        sys.stdout.write(prompt_text)
        sys.stdout.flush()

    in_stream = sys.stdin if stream is None else stream
    loop = asyncio.get_running_loop()

    if sys.platform != "win32":
        try:
            fd = in_stream.fileno()
        except (AttributeError, OSError, ValueError):
            fd = -1

        if fd >= 0:
            fut: asyncio.Future[str] = loop.create_future()

            def _on_readable() -> None:
                if fut.done():
                    return
                try:
                    line = in_stream.readline()
                except BaseException as exc:
                    fut.set_exception(exc)
                    return
                if line == "":
                    fut.set_exception(EOFError())
                else:
                    fut.set_result(line.rstrip("\r\n"))

            try:
                loop.add_reader(fd, _on_readable)
            except (NotImplementedError, OSError, ValueError):
                pass
            else:
                try:
                    return await fut
                finally:
                    try:
                        loop.remove_reader(fd)
                    except (NotImplementedError, OSError, ValueError):
                        pass

    fut_fallback: asyncio.Future[str] = loop.create_future()

    def _read_line_worker() -> None:
        try:
            line = in_stream.readline()
        except BaseException as exc:
            def _fail(e: BaseException = exc) -> None:
                if not fut_fallback.done():
                    fut_fallback.set_exception(e)

            try:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(_fail)
            except RuntimeError:
                pass
            return

        def _complete() -> None:
            if fut_fallback.done():
                return
            if line == "":
                fut_fallback.set_exception(EOFError())
            else:
                fut_fallback.set_result(line.rstrip("\r\n"))

        try:
            if not loop.is_closed():
                loop.call_soon_threadsafe(_complete)
        except RuntimeError:
            pass

    threading.Thread(target=_read_line_worker, daemon=True, name="tui-async-input").start()
    return await fut_fallback


async def _async_rich_prompt(
    prompt_cls: type[Prompt] | type[Confirm],
    prompt_text: str,
    **kwargs: Any,
) -> Any:
    default = kwargs.pop("default", ...)
    stream = kwargs.pop("stream", None)
    target_console = kwargs.pop("console", None) or console
    prompt_obj: Any = prompt_cls(prompt_text, console=target_console, **kwargs)
    while True:
        prompt_obj.pre_prompt()
        target_console.print(prompt_obj.make_prompt(default), end="")
        value = await async_input("", stream=stream)
        if value == "" and default is not ...:
            return default
        try:
            return prompt_obj.process_response(value)
        except InvalidResponse as error:
            prompt_obj.on_validate_error(value, error)


async def async_prompt(prompt_text: str, **kwargs: Any) -> str:
    """Cancellable Rich Prompt.ask wrapper for asyncio event loop."""
    return str(await _async_rich_prompt(Prompt, prompt_text, **kwargs))


async def async_confirm(prompt_text: str, **kwargs: Any) -> bool:
    """Cancellable Rich Confirm.ask wrapper for asyncio event loop."""
    return bool(await _async_rich_prompt(Confirm, prompt_text, **kwargs))


def show_banner():
    print("\033[2J\033[H", end="", flush=True)
    f_u = [
        "  ███████╗ ██╗   ██╗",
        "  ██╔════╝ ██║   ██║",
        "  █████╗   ██║   ██║",
        "  ██╔══╝   ██║   ██║",
        "  ██║      ╚██████╔╝",
        "  ╚═╝       ╚═════╝ "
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
        "    ▀█▀    "
    ]
    p_a_y = [
        "██████╗   █████╗  ██╗   ██╗",
        "██╔══██╗ ██╔══██╗ ╚██╗ ██╔╝",
        "██████╔╝ ███████║  ╚████╔╝ ",
        "██╔═══╝  ██╔══██║   ╚██╔╝  ",
        "██║      ██║  ██║    ██║   ",
        "╚═╝      ╚═╝  ╚═╝    ╚═╝   "
    ]
    indent = " " * 23
    lines = [
        f"{indent}[bold {FP_BLUE}]{arr[0]}[/bold {FP_BLUE}]",
        f"{indent}[bold {FP_BLUE}]{arr[1]}[/bold {FP_BLUE}]",
        f"{indent}[bold {FP_BLUE}]{arr[2]}[/bold {FP_BLUE}]"
    ]
    for i in range(6):
        lines.append(
            f"[bold {FP_WHITE}]{f_u[i]}[/bold {FP_WHITE}]   "
            f"[bold {FP_BLUE}]{arr[i+3]}[/bold {FP_BLUE}]   "
            f"[bold {FP_BLUE}]{p_a_y[i]}[/bold {FP_BLUE}]"
        )
    lines.extend([
        f"{indent}[bold {FP_BLUE}]{arr[9]}[/bold {FP_BLUE}]",
        f"{indent}[bold {FP_BLUE}]{arr[10]}[/bold {FP_BLUE}]",
        f"{indent}[bold {FP_BLUE}]{arr[11]}[/bold {FP_BLUE}]",
        f"    [bold {FP_WHITE}]ANALYTICS & FULL MARKET SCRAPER PIPELINE[/bold {FP_WHITE}] [{FP_BLUE}](v0.2.0)[/{FP_BLUE}]"
    ])
    banner_text = "\n".join(lines)
    console.print(Panel(banner_text, border_style=FP_BLUE, expand=False))
