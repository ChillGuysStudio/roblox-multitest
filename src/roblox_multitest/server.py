"""roblox-multitest: an MCP server for multiplayer tests in Roblox Studio.

Studio's own MCP server (StudioMCP, `%LOCALAPPDATA%\\Roblox\\mcp.bat`) starts one solo Play
session. This server adds what it lacks:

  * start a local SERVER with N test CLIENTS (StudioTestService:ExecuteMultiplayerTestAsync),
    add clients later (AddPlayers), make one leave (LeaveTest), end the test (EndTest);
  * address every Studio window of that test by a name ("edit", "server", "Player1", ...) and
    control it: run Luau, take a screenshot, send mouse / keyboard input, read its output, or
    call any other tool of Studio's MCP in it;
  * lay the test's OS windows out on the screen.

How: every Studio process (the editor, the test server, each test client) connects to Studio's
MCP by itself. This server runs a StudioMCP of its own as a child process, speaks MCP to it as
a client, and works out which connected Studio is which.

Run:  roblox-multitest               (stdio transport; see README.md for MCP client setup)
Env:  ROBLOX_MULTITEST_AFTER    what stop_test sets Studio's test mode dropdown to: test (default),
                               test_here, run, or keep
      ROBLOX_STUDIO_MCP        command line of Studio's MCP server, if it is not the default
                               (Windows: %LOCALAPPDATA%\\Roblox\\mcp.bat; macOS: StudioMCP in the app)
      ROBLOX_MULTITEST_FRONT   macOS: "1" also brings a window to the front before its screenshot

Windows is where this was built and tested. The macOS parts (the default path, and the window
handling through System Events) follow the documentation but have not been run on a Mac.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import sys
import time
from dataclasses import asdict, dataclass
from datetime import timedelta
from typing import Any

from mcp import ClientSession, McpError, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp import FastMCP

MAX_CLIENTS = 8  # StudioTestService's limit for one test session

# ------------------------------------------------------------------ Studio's MCP, as a client


def _backend_command() -> tuple[str, list[str]]:
    override = os.environ.get("ROBLOX_STUDIO_MCP")
    if override:
        parts = shlex.split(override, posix=sys.platform != "win32")
        return parts[0].strip('"'), [p.strip('"') for p in parts[1:]]
    if sys.platform == "win32":
        bat = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Roblox", "mcp.bat")
        if not os.path.exists(bat):
            raise RuntimeError(
                f"Studio's MCP server was not found at {bat}. Turn it on in Studio (Assistant > "
                "... > Manage MCP Servers > Enable Studio as MCP server), or set ROBLOX_STUDIO_MCP."
            )
        return "cmd.exe", ["/c", bat]
    if sys.platform == "darwin":
        # (https://create.roblox.com/docs/studio/mcp: the server is inside the Studio app)
        tried = [
            "/Applications/RobloxStudio.app/Contents/MacOS/StudioMCP",
            os.path.expanduser("~/Applications/RobloxStudio.app/Contents/MacOS/StudioMCP"),
        ]
        for path in tried:
            if os.path.exists(path):
                return path, []
        raise RuntimeError(
            "Studio's MCP server was not found at " + " or ".join(tried) + ". Install / update Roblox "
            "Studio, or set ROBLOX_STUDIO_MCP to the StudioMCP executable."
        )
    raise RuntimeError("Set ROBLOX_STUDIO_MCP to the command that starts Studio's MCP server.")


class Backend:
    """One long-lived MCP client session with Studio's MCP server (restarted if it dies)."""

    def __init__(self) -> None:
        self._session: ClientSession | None = None
        self._task: asyncio.Task | None = None
        self._stop: asyncio.Event | None = None
        self._lock = asyncio.Lock()
        self.tools: dict[str, dict] = {}

    async def _run(self, ready: asyncio.Future, stop: asyncio.Event) -> None:
        try:
            command, args = _backend_command()
            params = StdioServerParameters(command=command, args=args, env=dict(os.environ))
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    self.tools = {t.name: (t.inputSchema or {}) for t in listed.tools}
                    self._session = session
                    if not ready.done():
                        ready.set_result(True)
                    await stop.wait()
        except Exception as e:  # noqa: BLE001
            if not ready.done():
                ready.set_exception(e)
        finally:
            self._session = None

    async def _ensure(self) -> ClientSession:
        async with self._lock:
            if self._session is not None and self._task is not None and not self._task.done():
                return self._session
            await self._close()
            ready: asyncio.Future = asyncio.get_running_loop().create_future()
            self._stop = asyncio.Event()
            self._task = asyncio.create_task(self._run(ready, self._stop))
            await asyncio.wait_for(ready, timeout=30)
            assert self._session is not None
            return self._session

    async def _close(self) -> None:
        if self._stop is not None:
            self._stop.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5)
            except Exception:  # noqa: BLE001
                self._task.cancel()
        self._task, self._stop, self._session = None, None, None

    async def call(self, name: str, args: dict[str, Any], timeout: float = 120):
        """Call a tool of Studio's MCP. Returns the CallToolResult; raises on a tool error."""
        last: Exception | None = None
        for attempt in (1, 2):
            session = await self._ensure()
            try:
                result = await session.call_tool(name, args, read_timeout_seconds=timedelta(seconds=timeout))
            except McpError as e:
                if getattr(e.error, "code", None) == 408:  # timed out: it may still be running there
                    raise RuntimeError(f"{name} timed out after {timeout:.0f} s") from e
                last = e
            except Exception as e:  # noqa: BLE001  (the pipe broke: start Studio's MCP again, once)
                last = e
            else:
                if result.isError:
                    raise RuntimeError(text_of(result) or f"{name} failed")
                return result
            async with self._lock:
                await self._close()
        raise RuntimeError(f"Studio's MCP server did not answer {name}: {last}")


def text_of(result) -> str:
    return "\n".join(c.text for c in result.content if getattr(c, "type", "") == "text")


backend = Backend()

# ------------------------------------------------------------------ which Studio is which


@dataclass
class Window:
    window: str  # the name tools take: "edit", "server", "Player1", "solo-client", ...
    role: str  # edit | server | client | solo-server | solo-client | loading
    player: str  # the client's player name
    studio_id: str
    datamodel: str  # the DataModel tools act on in that Studio: Edit | Server | Client
    place: str  # the place's name (the editor's Studio only)


_STATE = {
    "mode": re.compile(r"Current Studio Mode:\s*(\w+)"),
    "available": re.compile(r"Available DataModels:\s*([\w, ]+)"),
    "focused": re.compile(r"Focused DataModel in the viewport:\s*(\w+)"),
}

_PROBE = """
local RunService = game:GetService("RunService")
if RunService:IsClient() then
	local lp = game:GetService("Players").LocalPlayer
	return "client|" .. (lp and lp.Name or "")
end
return "server|"
"""

_roles: dict[str, tuple[str, str]] = {}  # studio_id -> (role, player), for test processes


def _parse_state(text: str) -> tuple[str, list[str], str]:
    def one(key: str) -> str:
        m = _STATE[key].search(text or "")
        return m.group(1).strip() if m else ""

    return one("mode"), [a.strip() for a in one("available").split(",") if a.strip()], one("focused")


async def discover() -> list[Window]:
    studios = json.loads(text_of(await backend.call("list_roblox_studios", {}, timeout=30)))["studios"]
    live = {s["id"] for s in studios}
    for gone in [sid for sid in _roles if sid not in live]:
        del _roles[gone]

    found: list[Window] = []
    for s in studios:
        sid = s["id"]
        state = s.get("state")
        if state is None:
            try:
                state = text_of(await backend.call("get_studio_state", {"studio_id": sid}, timeout=20))
            except Exception:  # noqa: BLE001  (still starting up)
                found.append(Window("", "loading", "", sid, "", ""))
                continue
        mode, available, focused = _parse_state(state)
        place = s.get("name") or ""
        if s.get("name") is not None:  # a Studio with a place open: the editor
            if mode == "Edit" or not mode:
                found.append(Window("edit", "edit", "", sid, "Edit", place))
            else:  # its own solo Play / Run session
                if "Server" in available:
                    found.append(Window("solo-server", "solo-server", "", sid, "Server", place))
                if "Client" in available:
                    found.append(Window("solo-client", "solo-client", "", sid, "Client", place))
            continue
        # a process of a multiplayer test: the server, or one client
        if sid not in _roles:
            dm = focused if focused in ("Server", "Client") else "Server"
            try:
                answer = text_of(await backend.call("execute_luau", {"studio_id": sid, "datamodel_type": dm, "code": _PROBE}, timeout=20))
            except Exception:  # noqa: BLE001
                answer = ""
            kind, _, who = answer.strip().partition("|")
            if kind == "server":
                _roles[sid] = ("server", "")
            elif kind == "client" and who:
                _roles[sid] = ("client", who)
        role, who = _roles.get(sid, ("loading", ""))
        if role == "server":
            found.append(Window("server", "server", "", sid, "Server", ""))
        elif role == "client":
            found.append(Window(who, "client", who, sid, "Client", ""))
        else:
            found.append(Window("", "loading", "", sid, "", ""))

    order = {"edit": 0, "solo-server": 1, "solo-client": 2, "server": 3, "client": 4, "loading": 5}
    found.sort(key=lambda w: (order[w.role], [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", w.window)], w.studio_id))
    # names must be unique: a second "edit" / "server" / "Player1" gets its Studio's id added
    seen: dict[str, int] = {}
    for w in found:
        if not w.window:
            w.window = f"loading@{w.studio_id[:4]}"
        key = w.window.lower()
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 1:
            w.window = f"{w.window}@{w.studio_id[:4]}"
    return found


async def resolve(window: str, among: list[Window] | None = None) -> Window:
    windows = among if among is not None else await discover()
    want = window.strip().lower()
    for w in windows:
        if w.window.lower() == want or w.studio_id.lower() == want:
            return w
    starts = [w for w in windows if w.studio_id.lower().startswith(want) and len(want) >= 4]
    if len(starts) == 1:
        return starts[0]
    names = ", ".join(w.window for w in windows) or "(no Studio is connected)"
    raise RuntimeError(f'No window named "{window}". Windows now: {names}')


def lua_string(s: str) -> str:
    """A Lua string literal for any text (every byte as a decimal escape)."""
    return '"' + "".join(f"\\{b}" for b in s.encode("utf-8")) + '"'


async def luau(w: Window, code: str, timeout: float = 120, datamodel: str = "") -> str:
    try:
        result = await backend.call(
            "execute_luau",
            {"studio_id": w.studio_id, "datamodel_type": datamodel or w.datamodel, "code": code},
            timeout=timeout,
        )
    except RuntimeError as e:
        # Studio reports "<its own tool's stack>: AssistantCommand:<line>: <message>"
        _, marker, tail = str(e).rpartition("AssistantCommand:")
        if marker:
            raise RuntimeError(f"Luau error in {w.window}, line {tail.strip()}") from None
        raise
    return text_of(result)


_TEST_STATE = """
local t = _G.__multitest
if not t then
	return "null"
end
return game:GetService("HttpService"):JSONEncode(t)
"""


async def test_state(windows: list[Window]) -> dict | None:
    """What the editor's Studio knows of the test this server started (None: none started)."""
    for w in windows:
        if w.role == "edit":
            try:
                state = json.loads(await luau(w, _TEST_STATE, timeout=20))
            except Exception:  # noqa: BLE001
                state = None
            if state:
                return state
    return None


def table(windows: list[Window], state: dict | None = None, note: str = "") -> str:
    out: dict[str, Any] = {"windows": [asdict(w) for w in windows]}
    if state is not None:
        out["test"] = state
    if note:
        out["note"] = note
    return json.dumps(out, indent=2)


async def wait_for(check, timeout_s: float, every: float = 2.0):
    """Poll `check()` (returns a value, or None for 'not yet') until it answers or time is up."""
    deadline = time.monotonic() + timeout_s
    last = None
    while True:
        last = await check()
        if last is not None:
            return last
        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(every)


# ------------------------------------------------------------------ Studio's test mode dropdown
#
# A multiplayer test leaves the dropdown next to Studio's Play button on "Server & Clients", so the
# developer's next F5 starts a server and clients again. Studio has no API for that dropdown: it is
# set the way a person does it, with two clicks sent through Studio's MCP into the toolbar (the
# built-in "Ribbon" plugin GUI) and the menu it opens. No real mouse movement, no focus change.

_RIBBON = "rplg_sabuiltin_Ribbon.rbxm_Ribbon"
_RIBBON_MENU = "rplg_sabuiltin_Ribbon.rbxm_Menus/"
_DROPDOWN_AT = (55, 16)  # the dropdown, in the toolbar's own coordinates
_MENU_FIRST_Y, _MENU_ROW = 18, 23.3  # the menu's rows: Test, Test Here, Run, ...
_TEST_MODES = {"test": (0, "Test"), "test_here": (1, "Test Here"), "run": (2, "Run")}


async def _plugin_guis(w: Window) -> list[str]:
    listing = text_of(await backend.call("list_plugin_guis", {"studio_id": w.studio_id}, timeout=30))
    return [g.strip() for g in re.findall(r"plugin_gui_id:\s*(.+?)\s*\|", listing)]


async def _click_gui(w: Window, gui: str, x: float, y: float) -> None:
    await backend.call(
        "user_mouse_input",
        {
            "studio_id": w.studio_id,
            "datamodel_type": "Edit",
            "plugin_gui_id": gui,
            "actions": [
                {"action": "moveTo", "x": x, "y": y},
                {"action": "wait", "wait_time_ms": 150},
                {"action": "mouseButtonClick", "mouse_button": "left"},
                {"action": "wait", "wait_time_ms": 500},
            ],
        },
        timeout=60,
    )


async def _set_test_mode(editor: Window, mode: str) -> str:
    """Pick `mode` in the editor's test mode dropdown. Returns what happened, as a sentence."""
    if mode not in _TEST_MODES:
        raise RuntimeError('mode must be "test", "test_here" or "run"')
    row, label = _TEST_MODES[mode]
    try:
        guis = await _plugin_guis(editor)
        if _RIBBON not in guis:
            return "Studio's test mode dropdown was left as it is: the toolbar is not reachable through Studio's MCP."
        if any(g.startswith(_RIBBON_MENU) for g in guis):
            return "Studio's test mode dropdown was left as it is: a toolbar menu is open."
        await _click_gui(editor, _RIBBON, *_DROPDOWN_AT)
        menus = [g for g in await _plugin_guis(editor) if g.startswith(_RIBBON_MENU)]
        if len(menus) != 1:
            return "Studio's test mode dropdown was left as it is: its menu did not open (the toolbar's layout may have changed)."
        await _click_gui(editor, menus[0], 30, _MENU_FIRST_Y + _MENU_ROW * row)
        if any(g.startswith(_RIBBON_MENU) for g in await _plugin_guis(editor)):
            await _click_gui(editor, _RIBBON, *_DROPDOWN_AT)  # (still open: close it again)
            return "Studio's test mode dropdown may not have changed: its menu did not close after the click."
        return f'Studio\'s test mode dropdown is back on "{label}" (clicked for you; the dropdown cannot be read back).'
    except RuntimeError as e:
        return f"Studio's test mode dropdown was left as it is: {e}"


# ------------------------------------------------------------------ the tools

mcp = FastMCP(
    "roblox-multitest",
    instructions=(
        "Multiplayer tests in Roblox Studio: start_test launches a local server with test clients "
        "(each in its own Studio window), add_clients / remove_client change who is in, stop_test ends "
        "it and puts Studio's test mode dropdown back on Test. Every window has a name (list_windows: edit, server, Player1, Player2, ...) and can be "
        "controlled with run_luau, screenshot, mouse, keyboard, console, or any tool of Studio's own "
        "MCP through studio_tool. Roblox Studio must be open with the place, with its MCP server on."
    ),
)


@mcp.tool()
async def list_windows() -> str:
    """List every Studio window that can be controlled, and the state of the running test.

    Each entry: `window` (the name the other tools take), `role` (edit, server, client; solo-server /
    solo-client for a solo Play session; loading while a process starts), `player`, `studio_id`,
    `datamodel`, `place`. `test` is what start_test recorded: state running / ended, and the result.
    """
    windows = await discover()
    return table(windows, await test_state(windows))


@mcp.tool()
async def start_test(clients: int = 2, test_args: str = "", place: str = "", timeout_s: float = 150) -> str:
    """Start a multiplayer test: one local server and `clients` test clients (1-8), each in its own
    Studio window, from the place open in the editor. Waits until the server and all clients have
    joined, then returns the windows (server, Player1, Player2, ...).

    test_args: optional text the game's server scripts can read with StudioTestService:GetTestArgs()
    (an empty string when not given).
    place: part of the place's name, only needed when several Studios are open in Edit mode.
    The editor stays in Edit mode during the test; only one test can run per Studio.
    """
    if not 1 <= clients <= MAX_CLIENTS:
        raise RuntimeError(f"clients must be between 1 and {MAX_CLIENTS}")
    before = await discover()
    editors = [w for w in before if w.role == "edit" and place.lower() in w.place.lower()]
    if not editors:
        raise RuntimeError("No Studio in Edit mode" + (f' with a place matching "{place}"' if place else "") + ". Open the place, and stop any solo Play session first.")
    if len(editors) > 1:
        raise RuntimeError("Several Studios are in Edit mode; say which with `place`: " + ", ".join(w.place for w in editors))
    editor = editors[0]
    if any(w.role in ("server", "client", "loading") for w in before):
        raise RuntimeError("A multiplayer test is already running (see list_windows). Call stop_test first.")

    args = lua_string(test_args)  # (Studio refuses nil: "Argument 2 missing or nil")
    started = await luau(
        editor,
        f"""
local StudioTestService = game:GetService("StudioTestService")
local t = {{ state = "running", clients = {clients}, startedAt = os.time() }}
_G.__multitest = t
task.spawn(function()
	local ok, result = pcall(function()
		return StudioTestService:ExecuteMultiplayerTestAsync({clients}, {args})
	end)
	t.state = "ended"
	t.endedAt = os.time()
	if ok then
		t.result = if result == nil then nil else tostring(result)
	else
		t.error = tostring(result)
	end
end)
task.wait(1.5)
return game:GetService("HttpService"):JSONEncode(t)
""",
        timeout=60,
    )
    state = json.loads(started)
    if state.get("error"):
        raise RuntimeError("Studio refused to start the test: " + state["error"])

    old = {w.studio_id for w in before}

    async def joined():
        now = await discover()
        fresh = [w for w in now if w.studio_id not in old]
        if any(w.role == "server" for w in fresh) and sum(w.role == "client" for w in fresh) >= clients:
            return now
        return None

    windows = await wait_for(joined, timeout_s)
    if windows is None:
        windows = await discover()
        return table(windows, await test_state(windows), f"Not everyone joined within {timeout_s:.0f} s; the test is still starting or failed. Call list_windows again, or stop_test.")
    return table(windows, await test_state(windows))


@mcp.tool()
async def add_clients(count: int = 1, timeout_s: float = 120) -> str:
    """Add `count` more test clients to the running multiplayer test (StudioTestService:AddPlayers on
    the server). Waits until they have joined and returns the windows. At most 8 per call."""
    if not 1 <= count <= MAX_CLIENTS:
        raise RuntimeError(f"count must be between 1 and {MAX_CLIENTS}")
    before = await discover()
    server = next((w for w in before if w.role == "server"), None)
    if server is None:
        raise RuntimeError("No multiplayer test is running: there is no server window. Call start_test.")
    had = {w.studio_id for w in before if w.role == "client"}
    await luau(server, f'game:GetService("StudioTestService"):AddPlayers({count})\nreturn "ok"', timeout=60)

    async def joined():
        now = await discover()
        if sum(w.role == "client" and w.studio_id not in had for w in now) >= count:
            return now
        return None

    windows = await wait_for(joined, timeout_s)
    if windows is None:
        windows = await discover()
        return table(windows, None, f"The new clients had not all joined after {timeout_s:.0f} s. Call list_windows again.")
    return table(windows)


@mcp.tool()
async def remove_client(window: str) -> str:
    """Make one test client leave the multiplayer test (StudioTestService:LeaveTest): the player
    disconnects as if they quit, and that Studio window closes. `window`: e.g. "Player2"."""
    w = await resolve(window)
    if w.role != "client":
        raise RuntimeError(f"{w.window} is not a test client (role {w.role}).")
    answer = await luau(
        w,
        """
local StudioTestService = game:GetService("StudioTestService")
if not StudioTestService:CanLeaveTest() then
	return "cannot"
end
task.delay(0.3, function()
	StudioTestService:LeaveTest()
end)
return "leaving"
""",
        timeout=30,
    )
    if answer.strip() != "leaving":
        raise RuntimeError(f"{w.window} cannot leave the test right now.")

    async def gone():
        now = await discover()
        return now if all(x.studio_id != w.studio_id for x in now) else None

    windows = await wait_for(gone, 30, every=1.0)
    return table(windows if windows is not None else await discover(), None, f"{w.window} left the test.")


@mcp.tool()
async def stop_test(result: str = "", timeout_s: float = 60, then_mode: str = "") -> str:
    """End the running multiplayer test (StudioTestService:EndTest on the server): the server and
    every client window close and the editor is as before. `result` is recorded as the test's result.

    A multiplayer test leaves Studio's test mode dropdown (next to the Play button) on "Server &
    Clients". Afterwards this sets it back, so the developer's own F5 is a normal solo test again:
    then_mode = "test" (the default), "test_here" or "run"; "keep" leaves the dropdown alone. The
    default can be changed with the environment variable ROBLOX_MULTITEST_AFTER."""
    mode = (then_mode or os.environ.get("ROBLOX_MULTITEST_AFTER") or "test").strip().lower()
    if mode != "keep" and mode not in _TEST_MODES:
        raise RuntimeError('then_mode must be "test", "test_here", "run" or "keep"')
    windows = await discover()
    server = next((w for w in windows if w.role == "server"), None)
    if server is None:
        raise RuntimeError("No multiplayer test is running: there is no server window.")
    await luau(server, f'game:GetService("StudioTestService"):EndTest({lua_string(result)})\nreturn "ending"', timeout=30)

    async def closed():
        now = await discover()
        return now if not any(w.role in ("server", "client", "loading") for w in now) else None

    after = await wait_for(closed, timeout_s)
    if after is None:
        after = await discover()
        return table(after, await test_state(after), f"Some test windows were still open after {timeout_s:.0f} s; the test mode dropdown was not touched.")
    note = "The test has ended."
    editor = next((w for w in after if w.role == "edit"), None)
    if mode != "keep" and editor is not None:
        await asyncio.sleep(1.0)  # (the toolbar comes back to life a moment after the test)
        note += " " + await _set_test_mode(editor, mode)
    return table(after, await test_state(after), note)


@mcp.tool()
async def set_test_mode(mode: str = "test", place: str = "") -> str:
    """Set Studio's test mode dropdown (next to the Play button) in the editor's window: "test",
    "test_here" or "run". Use it when a multiplayer test ended some other way than stop_test and left
    the dropdown on "Server & Clients". start_test needs no preparation: it switches the dropdown to
    "Server & Clients" by itself. Only works while no test is running. place: part of the place's
    name, when several Studios are open."""
    windows = await discover()
    if any(w.role in ("server", "client", "loading", "solo-server", "solo-client") for w in windows):
        raise RuntimeError("A test is running: the dropdown can only be changed in Edit mode.")
    editors = [w for w in windows if w.role == "edit" and place.lower() in w.place.lower()]
    if len(editors) != 1:
        raise RuntimeError("Need exactly one Studio in Edit mode" + (f' matching "{place}"' if place else "") + f"; found {len(editors)}.")
    return await _set_test_mode(editors[0], mode.strip().lower())


@mcp.tool()
async def run_luau(window: str, code: str, timeout_s: float = 120, datamodel: str = "") -> str:
    """Run Luau in one window and return what the code returns (as text). The code runs with plugin
    rights in that window's DataModel: the server's for "server", that player's client for "Player1",
    the editor's for "edit". Use `return` for the answer; `_G` persists between calls in one window.
    datamodel: override (Edit / Server / Client), e.g. "Server" in a solo Play session's window."""
    w = await resolve(window)
    return await luau(w, code, timeout=timeout_s, datamodel=datamodel)


@mcp.tool()
async def screenshot(window: str, camera_position: list[float] | None = None, look_at_position: list[float] | None = None, fullscreen: bool = True):
    """Take a picture of one window's game view: what that player sees ("Player1"), or the editor's
    view ("edit"). Optionally from `camera_position` [x, y, z] looking at `look_at_position` [x, y, z].

    fullscreen (default true): a test client's window is first made to cover the screen (restored if
    it was minimized, without taking the keyboard focus), so the picture is large and never the empty
    view of a minimized window; it stays that size afterwards. A minimized editor is restored. (On
    macOS this needs the Accessibility permission; without it the picture is taken as the window is.) GUI
    positions change with the window's size: read them (run_luau) after the screenshot, not before.
    Studio cannot capture the server's view: for an overview use a client with a camera position."""
    w = await resolve(window)
    if w.role == "server":
        raise RuntimeError("Studio cannot capture the server's view. Take the screenshot in a client (e.g. Player1) with camera_position / look_at_position for an overview.")
    note = await _show_for_capture(w) if fullscreen else ""
    args: dict[str, Any] = {"studio_id": w.studio_id, "capture_id": f"{w.window}_{int(time.time())}"}
    if camera_position and look_at_position:
        args["camera_position"], args["look_at_position"] = camera_position, look_at_position
    content = list((await backend.call("screen_capture", args, timeout=60)).content)
    if note:
        from mcp.types import TextContent

        content.append(TextContent(type="text", text=note))
    return content


@mcp.tool()
async def mouse(window: str, actions: list[dict]):
    """Send mouse input to one window's game view, in order. Each action is an object:
    {"action": "moveTo", "x": 300, "y": 200} | {"action": "mouseButtonDown" | "mouseButtonUp" |
    "mouseButtonClick", "mouse_button": "left" | "right"} | {"action": "scrollUp" | "scrollDown"} |
    {"action": "wait", "wait_time_ms": 200}. x / y are viewport pixels: the same space as a GuiObject's
    AbsolutePosition (read it with run_luau). A later step reuses the last position."""
    w = await resolve(window)
    dm = "Edit" if w.datamodel == "Edit" else "Client"
    return list((await backend.call("user_mouse_input", {"studio_id": w.studio_id, "datamodel_type": dm, "actions": actions}, timeout=120)).content)


@mcp.tool()
async def keyboard(window: str, actions: list[dict]):
    """Send keyboard input to one window, in order. Each action is an object:
    {"action": "keyPress" | "keyDown" | "keyUp", "key_code": "W"} (Enum.KeyCode names: "Space", "One",
    "LeftShift", ...) | {"action": "textInput", "text_inputs": "hello"} | {"action": "wait",
    "wait_time_ms": 500}."""
    w = await resolve(window)
    dm = "Edit" if w.datamodel == "Edit" else "Client"
    return list((await backend.call("user_keyboard_input", {"studio_id": w.studio_id, "datamodel_type": dm, "actions": actions}, timeout=120)).content)


@mcp.tool()
async def console(window: str) -> str:
    """Read one window's Output log (prints, warnings, errors of that server / client / editor)."""
    w = await resolve(window)
    return text_of(await backend.call("get_console_output", {"studio_id": w.studio_id}, timeout=60))


@mcp.tool()
async def studio_tool(window: str, tool: str, arguments: dict | None = None, timeout_s: float = 120):
    """Call any other tool of Studio's own MCP server in one window (e.g. inspect_instance,
    search_game_tree, character_navigation, video_capture, start_stop_play). `studio_id` is filled in
    for the window, and `datamodel_type` too when the tool takes one and `arguments` has none.
    With tool = "" it lists the tools Studio's MCP offers and their arguments."""
    if not tool:
        await backend.call("list_roblox_studios", {}, timeout=30)  # (connects, so the list is known)
        return json.dumps({name: sorted((schema.get("properties") or {}).keys()) for name, schema in sorted(backend.tools.items())}, indent=2)
    w = await resolve(window)
    if tool not in backend.tools:
        raise RuntimeError(f'Studio\'s MCP has no tool "{tool}". Call studio_tool with tool = "" for the list.')
    props = (backend.tools[tool].get("properties") or {}).keys()
    args = dict(arguments or {})
    if "studio_id" in props:
        args["studio_id"] = w.studio_id
    if "datamodel_type" in props and "datamodel_type" not in args:
        args["datamodel_type"] = w.datamodel
    return list((await backend.call(tool, args, timeout=timeout_s)).content)


# ------------------------------------------------------------------ the OS windows
#
# Which OS window is which Studio process, and moving them about. One implementation per OS with
# the same methods; a window is a dict: id (what the OS calls it), pid, title, kind (edit / server
# / client, from the process's command line: `-task StartServer` / `-task StartClient`), player
# (a client's `-instanceId StudioPlayer_<n>` is Player<n + 1>), minimized.


def _describe(pid: int, line: str) -> dict:
    low = line.lower()
    kind = "server" if "startserver" in low else "client" if "startclient" in low else "edit"
    m = re.search(r"-instanceId\s+StudioPlayer_(\d+)", line)
    return {"pid": pid, "kind": kind, "player": f"Player{int(m.group(1)) + 1}" if (m and kind == "client") else ""}


def _near(a, b, slack: int = 2) -> bool:
    return all(abs(x - y) <= slack for x, y in zip(a, b))


class _WindowsDesktop:
    def windows(self) -> list[dict]:
        import subprocess

        import win32gui
        import win32process

        query = "Get-CimInstance Win32_Process -Filter \"Name='RobloxStudioBeta.exe'\" | Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"
        raw = subprocess.run(["powershell", "-NoProfile", "-Command", query], capture_output=True, text=True, timeout=30).stdout.strip()
        procs = json.loads(raw) if raw else []
        if isinstance(procs, dict):
            procs = [procs]
        lines = {p["ProcessId"]: (p.get("CommandLine") or "") for p in procs}
        out: list[dict] = []

        def visit(hwnd, _):
            if not win32gui.IsWindowVisible(hwnd) or not win32gui.GetWindowText(hwnd):
                return
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if pid not in lines or win32gui.GetParent(hwnd):
                return
            if not win32gui.GetClassName(hwnd).endswith("QWindowIcon"):
                return
            out.append({**_describe(pid, lines[pid]), "id": hwnd, "title": win32gui.GetWindowText(hwnd), "minimized": bool(win32gui.IsIconic(hwnd))})

        win32gui.EnumWindows(visit, None)
        return out

    def work_area(self, win: dict) -> tuple[int, int, int, int]:
        import win32api
        import win32con

        return tuple(win32api.GetMonitorInfo(win32api.MonitorFromWindow(win["id"], win32con.MONITOR_DEFAULTTOPRIMARY))["Work"])

    def minimize(self, win: dict) -> None:
        import win32con
        import win32gui

        win32gui.ShowWindow(win["id"], win32con.SW_SHOWMINNOACTIVE)

    def restore(self, win: dict) -> bool:
        import win32con
        import win32gui

        if not win32gui.IsIconic(win["id"]):
            return False
        win32gui.ShowWindow(win["id"], win32con.SW_SHOWNOACTIVATE)  # (back as it was, maximized included)
        return True

    def place(self, win: dict, x: int, y: int, w: int, h: int) -> tuple[int, int, int, int]:
        """Show the window at this rectangle, without activating it. Returns where it ended up."""
        import win32con
        import win32gui

        hwnd = win["id"]
        win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
        win32gui.SetWindowPos(hwnd, 0, x, y, w, h, win32con.SWP_NOACTIVATE | win32con.SWP_NOZORDER)
        return tuple(win32gui.GetWindowRect(hwnd))

    def cover(self, win: dict) -> bool:
        """Make the window cover its monitor's work area, without activating it. True if it changed."""
        import win32con
        import win32gui

        hwnd = win["id"]
        changed = self.restore(win)
        if win32gui.GetWindowPlacement(hwnd)[1] == win32con.SW_SHOWMAXIMIZED:  # (as large as it gets)
            return changed
        left, top, right, bottom = self.work_area(win)
        if tuple(win32gui.GetWindowRect(hwnd)) != (left, top, right, bottom):
            win32gui.SetWindowPos(hwnd, 0, left, top, right - left, bottom - top, win32con.SWP_NOACTIVATE | win32con.SWP_NOZORDER)
            changed = True
        return changed


_MAC_HANDLER = """
on mainWindow(thePid)
	tell application "System Events"
		set p to first application process whose unix id is thePid
		set best to missing value
		set bestArea to -1
		repeat with w in windows of p
			set s to size of w
			set a to (item 1 of s) * (item 2 of s)
			if a > bestArea then
				set bestArea to a
				set best to contents of w
			end if
		end repeat
		return best
	end tell
end mainWindow
"""


class _MacDesktop:
    """macOS: processes from `ps`, windows through System Events (the Accessibility API). The app
    that runs this server (Terminal, iTerm, the Claude app ...) must be allowed under System
    Settings > Privacy & Security > Accessibility. Written from the documentation: not run on a Mac."""

    def _osa(self, script: str, language: str = "AppleScript") -> str:
        import subprocess

        done = subprocess.run(["osascript", "-l", language, "-e", script], capture_output=True, text=True, timeout=30)
        if done.returncode != 0:
            err = done.stderr.strip()
            if any(code in err for code in ("-1719", "-25211", "-1743", "assistive", "not allowed")):
                raise RuntimeError(
                    "macOS did not let this server control windows. Allow the app that runs it (Terminal, iTerm, "
                    "Claude ...) under System Settings > Privacy & Security > Accessibility, and Automation > "
                    "System Events. (" + err + ")"
                )
            raise RuntimeError("osascript failed: " + err)
        return done.stdout.strip()

    def windows(self) -> list[dict]:
        import subprocess

        listing = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, timeout=30).stdout
        procs: dict[int, str] = {}
        for line in listing.splitlines():
            pid, _, command = line.strip().partition(" ")
            if pid.isdigit() and re.search(r"/Contents/MacOS/RobloxStudio(\s|$)", command):
                procs[int(pid)] = command
        if not procs:
            return []
        script = _MAC_HANDLER + """
set out to ""
repeat with thePid in {%s}
	try
		set w to my mainWindow(thePid as integer)
		if w is not missing value then
			tell application "System Events"
				set m to false
				try
					set m to value of attribute "AXMinimized" of w
				end try
				set out to out & (thePid as text) & "|" & (m as text) & "|" & (name of w) & linefeed
			end tell
		end if
	end try
end repeat
return out
""" % ", ".join(str(p) for p in procs)
        out: list[dict] = []
        for row in self._osa(script).splitlines():
            pid, _, rest = row.partition("|")
            minimized, _, title = rest.partition("|")
            if pid.strip().isdigit() and int(pid) in procs:
                out.append({**_describe(int(pid), procs[int(pid)]), "id": int(pid), "title": title, "minimized": minimized.strip() == "true"})
        return out

    def work_area(self, win: dict) -> tuple[int, int, int, int]:
        # the primary display without the menu bar and the Dock, in top-left coordinates
        script = (
            'ObjC.import("AppKit"); var s = $.NSScreen.screens.objectAtIndex(0); var f = s.frame, v = s.visibleFrame; '
            "JSON.stringify([v.origin.x, f.size.height - (v.origin.y + v.size.height), v.size.width, v.size.height])"
        )
        try:
            x, y, w, h = (int(round(n)) for n in json.loads(self._osa(script, "JavaScript")))
        except Exception:  # noqa: BLE001
            x, y, w, h = 0, 25, 1440, 875
        return x, y, x + w, y + h

    def _rect(self, win: dict) -> tuple[int, int, int, int]:
        raw = self._osa(_MAC_HANDLER + """
set w to my mainWindow(%d)
tell application "System Events"
	set p to position of w
	set s to size of w
	return ((item 1 of p) as text) & "," & ((item 2 of p) as text) & "," & ((item 1 of s) as text) & "," & ((item 2 of s) as text)
end tell
""" % win["pid"])
        x, y, w, h = (int(float(n)) for n in raw.split(","))
        return x, y, x + w, y + h

    def minimize(self, win: dict) -> None:
        self._osa(_MAC_HANDLER + 'tell application "System Events" to set value of attribute "AXMinimized" of (my mainWindow(%d)) to true' % win["pid"])

    def restore(self, win: dict) -> bool:
        if not win.get("minimized"):
            return False
        self._osa(_MAC_HANDLER + 'tell application "System Events" to set value of attribute "AXMinimized" of (my mainWindow(%d)) to false' % win["pid"])
        win["minimized"] = False
        return True

    def place(self, win: dict, x: int, y: int, w: int, h: int) -> tuple[int, int, int, int]:
        front = ""
        if os.environ.get("ROBLOX_MULTITEST_FRONT") == "1":
            front = "\n\tset frontmost of (first application process whose unix id is %d) to true" % win["pid"]
        self._osa(_MAC_HANDLER + """
set w to my mainWindow(%d)
tell application "System Events"
	try
		set value of attribute "AXMinimized" of w to false
	end try
	delay 0.3
	set position of w to {%d, %d}
	set size of w to {%d, %d}%s
end tell
""" % (win["pid"], x, y, w, h, front))
        win["minimized"] = False
        return self._rect(win)

    def cover(self, win: dict) -> bool:
        left, top, right, bottom = self.work_area(win)
        if not win.get("minimized") and _near(self._rect(win), (left, top, right, bottom), 12):
            return False
        self.place(win, left, top, right - left, bottom - top)
        return True


def _desktop():
    if sys.platform == "win32":
        return _WindowsDesktop()
    if sys.platform == "darwin":
        return _MacDesktop()
    return None


def _studio_os_windows() -> list[dict]:
    desk = _desktop()
    return desk.windows() if desk else []


async def _viewport(w: Window) -> tuple[int, int] | None:
    try:
        x, _, y = (await luau(w, 'local v = workspace.CurrentCamera.ViewportSize\nreturn string.format("%d,%d", v.X, v.Y)', timeout=15)).partition(",")
        return int(x), int(y)
    except Exception:  # noqa: BLE001
        return None


async def _settled(w: Window, min_width: float, timeout_s: float = 5.0) -> bool:
    """Wait until the window's game view has its new size (at least min_width wide, twice the same)."""
    deadline = time.monotonic() + timeout_s
    last = None
    while time.monotonic() < deadline:
        await asyncio.sleep(0.5)
        now = await _viewport(w)
        if now and now == last and now[0] >= min_width:
            return True
        last = now
    return False


async def _show_for_capture(w: Window) -> str:
    """Before a screenshot: a test client's window covers the screen; a minimized editor is restored.
    Returns a note on what was changed ('' if nothing)."""
    desk = _desktop()
    if desk is None or w.role not in ("client", "edit", "solo-client"):
        return ""
    try:
        wins = await asyncio.to_thread(_studio_os_windows)
        if w.role != "client":
            hidden = [x for x in wins if x["kind"] == "edit" and x["minimized"]]
            for x in hidden:
                await asyncio.to_thread(desk.restore, x)
            if hidden:
                await asyncio.sleep(1.5)
                return "The editor's window was minimized: restored it for the picture."
            return ""

        clients = [x for x in wins if x["kind"] == "client"]
        if not clients:
            return ""
        mine = [x for x in clients if x["player"] == w.player]
        chosen = mine or clients  # (which process is which player is read from its command line; unsure: all)
        was_minimized = chosen[0]["minimized"]
        changed = [x for x in chosen if await asyncio.to_thread(desk.cover, x)]
        if not changed:
            return ""
        left, _, right, _ = await asyncio.to_thread(desk.work_area, chosen[0])
        if not await _settled(w, (right - left) * 0.6) and mine:
            # the game view did not grow: that was not this player's window after all
            for x in clients:
                await asyncio.to_thread(desk.cover, x)
            await _settled(w, (right - left) * 0.6)
            return "Made every test client's window full-screen for the picture."
        return f"Made {w.window}'s window full-screen for the picture (it was {'minimized' if was_minimized else 'smaller'})."
    except RuntimeError as e:  # (macOS without the Accessibility permission: take the picture as it is)
        return f"The window was not arranged for the picture: {e}"


@mcp.tool()
async def arrange_windows(layout: str = "fullscreen", include_editor: bool = False) -> str:
    """Lay the multiplayer test's Studio windows out on the screen, without taking the keyboard
    focus (Windows; macOS through System Events, which needs the Accessibility permission).
    layout: "fullscreen" makes the server and every client cover the screen (stacked on each other:
    best for screenshots); "tile" puts them side by side in a grid; "minimize" hides them;
    "restore" shows minimized ones again. include_editor: also the editor's window.
    A window need not be in front to be controlled or captured, but a MINIMIZED window draws nothing
    (screenshot restores the one it captures). Each test window is a whole Studio, about 2 GB."""
    desk = _desktop()
    if desk is None:
        raise RuntimeError("arrange_windows works on Windows and macOS only.")

    def work() -> list[dict]:
        wins = desk.windows()
        chosen = [w for w in wins if w["kind"] != "edit" or include_editor]
        chosen.sort(key=lambda w: ({"edit": 0, "server": 1, "client": 2}[w["kind"]], w["player"], w["pid"]))
        if not chosen:
            return []
        if layout == "minimize":
            for w in chosen:
                desk.minimize(w)
        elif layout == "restore":
            for w in chosen:
                desk.restore(w)
        elif layout == "fullscreen":
            for w in chosen:
                desk.cover(w)
        elif layout == "tile":
            left, top, right, bottom = desk.work_area(chosen[0])
            n = len(chosen)
            cols = 1 if n == 1 else 2 if n <= 4 else 3
            rows = -(-n // cols)
            cw, ch = (right - left) // cols, (bottom - top) // rows
            for i, w in enumerate(chosen):
                x, y = left + (i % cols) * cw, top + (i // cols) * ch
                l, t, r, b = desk.place(w, x, y, cw, ch)
                # (Studio refuses to be smaller than its minimum size: such a window overlaps its
                # neighbours, but is kept inside the screen)
                nx, ny = min(x, max(left, right - (r - l))), min(y, max(top, bottom - (b - t)))
                if (nx, ny) != (l, t):
                    desk.place(w, nx, ny, r - l, b - t)
        else:
            raise RuntimeError('layout must be "fullscreen", "tile", "minimize" or "restore"')
        return chosen

    chosen = await asyncio.to_thread(work)
    if not chosen:
        return json.dumps({"arranged": [], "note": "No test windows are open."})
    return json.dumps({"layout": layout, "arranged": [{"kind": w["kind"], "player": w["player"], "pid": w["pid"], "title": w["title"]} for w in chosen]})


def main() -> None:
    """Entry point: serve MCP over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
