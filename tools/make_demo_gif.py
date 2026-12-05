"""Render docs/demo.gif from a real session against the memory server.

Starts two real server processes on one temporary database (as two MCP
clients would), runs a short script through the raw client, and draws
every request and the server's actual reply as an animated terminal. The
text in the GIF is captured output, not a mock-up.

Usage: python tools/make_demo_gif.py [output.gif]
Needs Pillow and a monospace TTF font (DejaVu Sans Mono by default).
"""

import json
import os
import re
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "client"))
from raw_client import RawMCPClient  # noqa: E402

FONT_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/Library/Fonts/Menlo.ttc",
    "C:/Windows/Fonts/consola.ttf",
]
WIDTH, LINE, PAD, FONT_SIZE = 1000, 21, 18, 14
MAX_LINES = 20
COLORS = {
    "bg": (24, 26, 33), "title": (139, 148, 158), "desktop": (121, 192, 255), "cursor": (210, 168, 255),
    "cmd": (230, 237, 243), "ok": (126, 231, 135), "err": (255, 123, 114), "note": (255, 214, 102),
    "dim": (139, 148, 158),
}


def text_of(result: dict) -> str:
    return result["content"][0]["text"].replace("Error executing tool memory_set: ", "")


def short(text: str) -> str:
    """Keep lines readable: trim timestamps to the time of day."""
    return re.sub(r"\d{4}-\d{2}-\d{2}T(\d{2}:\d{2}:\d{2})\.\d{3}Z", r"\1", text)


def capture() -> list[tuple[str, str, str]]:
    """Run the demo and return (who, request, reply-or-event) steps."""
    steps = []
    with tempfile.TemporaryDirectory() as temp:
        db = str(Path(temp) / "memory.db")
        env = {"MCP_EMBEDDINGS": "off", "MCP_WATCH_INTERVAL": "0.1", "PYTHONPATH": str(ROOT / "src")}
        command = [sys.executable, "-m", "mcp_memory_bridge", db]
        desktop = RawMCPClient(command, env={**env, "MCP_CLIENT_ID": "claude-desktop"})
        cursor = RawMCPClient(command, env={**env, "MCP_CLIENT_ID": "cursor"})
        desktop.initialize()
        cursor.initialize()
        clients = {"claude-desktop": desktop, "cursor": cursor}

        def call(who, tool, args):
            shown = ", ".join(f"{k}={v!r}" for k, v in args.items())
            steps.append((who, f"{tool}({shown})", short(text_of(clients[who].call_tool(tool, args)))))

        uri = "memory://fact/team%3A%3Aproject%2Fdb"
        call("claude-desktop", "memory_set", {"key": "project/db", "value": "postgres", "namespace": "team"})
        desktop.subscribe(uri)
        steps.append(("claude-desktop", f"resources/subscribe({uri!r})", "subscribed"))
        call("cursor", "memory_get", {"key": "project/db", "namespace": "team"})
        version = int(re.search(r"version: (\d+)", steps[-1][2]).group(1))
        call("cursor", "memory_set", {"key": "project/db", "value": "sqlite", "namespace": "team",
                                      "expected_version": version})
        note = desktop.wait_for_notification("notifications/resources/updated", timeout=5)
        steps.append(("claude-desktop", "", f"<- notifications/resources/updated {note['params']['uri']}"))
        call("claude-desktop", "memory_set", {"key": "project/db", "value": "mysql", "namespace": "team",
                                              "expected_version": version})
        call("claude-desktop", "memory_set", {"key": "task/42", "value": json.dumps({"status": "open"}),
                                              "json_value": True, "ttl_seconds": 3600})
        call("cursor", "memory_query", {"path": "$.status", "equals": '"open"'})
        call("cursor", "memory_history", {"key": "project/db", "namespace": "team"})
        desktop.close()
        cursor.close()
    return steps


def render(steps, output: Path) -> None:
    font_path = next((p for p in FONT_PATHS if os.path.exists(p)), None)
    if font_path is None:
        sys.exit("no monospace font found; edit FONT_PATHS")
    font = ImageFont.truetype(font_path, FONT_SIZE)
    height = PAD * 2 + LINE * (MAX_LINES + 2)
    lines: list[tuple[str, str, str]] = []   # (color of prefix, prefix, rest)
    frames, durations = [], []

    def frame(duration):
        image = Image.new("RGB", (WIDTH, height), COLORS["bg"])
        draw = ImageDraw.Draw(image)
        draw.text((PAD, PAD), "mcp-memory-bridge: two MCP clients, one SQLite file (real server output)",
                  font=font, fill=COLORS["title"])
        for row, (color, prefix, rest) in enumerate(lines[-MAX_LINES:]):
            y = PAD + LINE * (row + 2)
            draw.text((PAD, y), prefix, font=font, fill=COLORS[color])
            offset = draw.textlength(prefix, font=font)
            rest_color = ("err" if rest.startswith(("CAS failed",)) else "note" if rest.startswith("<-")
                          else "cmd" if color in ("desktop", "cursor") else "ok")
            draw.text((PAD + offset, y), rest, font=font, fill=COLORS[rest_color])
        frames.append(image.convert("P", palette=Image.Palette.ADAPTIVE, colors=32))
        durations.append(duration)

    frame(600)
    for who, request, reply in steps:
        color = "desktop" if who == "claude-desktop" else "cursor"
        prefix = f"[{who}] "
        if request:
            lines.append((color, prefix, ""))
            for end in range(0, len(request) + 1, 8):
                lines[-1] = (color, prefix, request[:end])
                frame(35)
            lines[-1] = (color, prefix, request)
            frame(250)
        for reply_line in reply.splitlines():
            lines.append(("dim", "    " if request else prefix, reply_line))
        frame(1400)
    frame(3500)
    frames[0].save(output, save_all=True, append_images=frames[1:], duration=durations, loop=0, optimize=True)


def main() -> None:
    output = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "docs" / "demo.gif"
    steps = capture()
    render(steps, output)
    print(f"wrote {output} ({output.stat().st_size // 1024} KB, {len(steps)} steps)")


if __name__ == "__main__":
    main()
