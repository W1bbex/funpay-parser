import asyncio

from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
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


async def async_input(prompt_text: str = "") -> str:
    """Non-blocking input wrapper for asyncio event loop."""
    return await asyncio.to_thread(input, prompt_text)


async def async_prompt(prompt_text: str, **kwargs) -> str:
    """Non-blocking Rich Prompt.ask wrapper for asyncio event loop."""
    return await asyncio.to_thread(lambda: Prompt.ask(prompt_text, **kwargs))


async def async_confirm(prompt_text: str, **kwargs) -> bool:
    """Non-blocking Rich Confirm.ask wrapper for asyncio event loop."""
    return await asyncio.to_thread(lambda: Confirm.ask(prompt_text, **kwargs))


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
