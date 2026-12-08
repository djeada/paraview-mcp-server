"""ParaView MCP Server — External MCP server that bridges AI assistants to ParaView."""

import asyncio
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import time
import uuid
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import Context, FastMCP

from paraview_mcp_bridge import runtime
from paraview_mcp_server.headless import HeadlessJobManager, HeadlessPvpythonExecutor

logger = logging.getLogger(__name__)

# Overridable so a second server (a demo run, a test rig) can talk to its own
# bridge instead of whatever is on the default port.
PARAVIEW_HOST = os.environ.get("PARAVIEW_MCP_BRIDGE_HOST", "127.0.0.1")
PARAVIEW_PORT = int(os.environ.get("PARAVIEW_MCP_BRIDGE_PORT", "9876"))
# One reply is one line; asyncio's default limit of 64 KiB is less than a script's output.
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
# Commands that may be sent again when a reply is lost, because they change nothing.
REPEATABLE_COMMANDS = frozenset({"scene.get_info", "scene.list_sources", "scene.list_views", "source.get_properties"})
VALID_TRANSPORTS = ("bridge", "headless")
HEADLESS_JOB_MANAGER = HeadlessJobManager()
SESSION_PROCESS: subprocess.Popen[bytes] | None = None
# Never /tmp: a predictable name in a world-writable directory is a symlink
# target and collides between users on a shared host.
SESSION_LOG_PATH = runtime.session_log_path()


def _port_is_open(host: str, port: int, *, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _wait_for_open_port(host: str, port: int, *, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _port_is_open(host, port):
            return True
        time.sleep(0.2)
    return False


def _launcher_command(
    *,
    paraview: str | None,
    pvserver: str | None,
    pvpython: str | None,
    server_host: str,
    server_port: int,
    bridge_host: str,
    bridge_port: int,
) -> list[str]:
    command = [
        sys.executable,
        "-m",
        "paraview_mcp_server.launcher",
        "--server-host",
        server_host,
        "--server-port",
        str(server_port),
        "--bridge-host",
        bridge_host,
        "--bridge-port",
        str(bridge_port),
    ]
    if paraview:
        command.extend(["--paraview", paraview])
    if pvserver:
        command.extend(["--pvserver", pvserver])
    if pvpython:
        command.extend(["--pvpython", pvpython])
    return command


def _process_state(proc: subprocess.Popen[bytes] | None) -> dict[str, Any]:
    if proc is None:
        return {"managed": False, "running": False, "returncode": None}
    return {
        "managed": True,
        "running": proc.poll() is None,
        "pid": proc.pid,
        "returncode": proc.poll(),
    }


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except OSError:
        return False
    return True


def _stop_process_tree(proc: subprocess.Popen[bytes], *, grace: float = 5.0) -> None:
    """Stop the launcher and everything it started.

    The launcher leads its own process group, which also holds pvserver, the GUI,
    the bridge and the ``pvpython-real`` that pvpython forks. Signalling only the
    launcher would leave all of those running.
    """
    if os.name != "posix" or not isinstance(proc, subprocess.Popen):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=grace)
        return
    with suppress(OSError):
        os.killpg(proc.pid, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        proc.poll()  # reap the launcher, so that its zombie does not count
        if not _group_alive(proc.pid):
            break
        time.sleep(0.1)
    else:
        with suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    proc.wait(timeout=grace)


def _read_log_tail(log_path: Path, *, max_chars: int = 2000) -> str:
    """Return the end of the launcher log, for surfacing a failed start."""
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[-max_chars:]


def _start_process(command: list[str], log_path: Path) -> subprocess.Popen[bytes]:
    log_file = runtime.open_private_append(log_path)
    try:
        return subprocess.Popen(
            command,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    finally:
        log_file.close()


class ParaViewConnection:
    """Async TCP client that communicates with the ParaView bridge server."""

    def __init__(self, host: str = PARAVIEW_HOST, port: int = PARAVIEW_PORT):
        self.host = host
        self.port = port
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._lock = asyncio.Lock()
        self._sent = False

    async def connect(self):
        self._reader, self._writer = await asyncio.open_connection(self.host, self.port, limit=MAX_RESPONSE_BYTES)
        logger.info("Connected to ParaView bridge at %s:%s", self.host, self.port)

    async def _drop_connection(self):
        writer = self._writer
        self._reader = None
        self._writer = None
        if writer is not None:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    async def disconnect(self):
        await self._drop_connection()

    async def _send_command_once(self, command: str, params: dict | None = None) -> Any:
        request_id = str(uuid.uuid4())

        request: dict[str, Any] = {
            "id": request_id,
            "command": command,
            "params": params or {},
        }
        # The bridge publishes a token readable only by this user; sending it
        # proves we are the same local user rather than any process that
        # happened to find the port.
        token = runtime.read_token()
        if token:
            request["token"] = token

        async with self._lock:
            # A restarted bridge leaves a closed socket behind; replace it before sending.
            if self._reader is not None and self._reader.at_eof() is True:
                await self._drop_connection()
            # Connect inside the lock: two concurrent tool calls racing here
            # would otherwise each open a socket and leak one of them.
            if not self._writer:
                await self.connect()
            assert self._reader is not None
            assert self._writer is not None
            try:
                self._sent = True
                self._writer.write(json.dumps(request).encode() + b"\n")
                await self._writer.drain()

                line = await self._reader.readline()
                if not line:
                    raise ConnectionError("ParaView bridge connection closed")

                response = json.loads(line)
                if response.get("id") != request_id:
                    raise ConnectionError(
                        f"ParaView bridge sent mismatched response id {response.get('id')!r} for request {request_id!r}"
                    )
                if not response.get("success"):
                    raise RuntimeError(response.get("error", "Unknown error from ParaView bridge"))
                return response.get("result")
            except asyncio.CancelledError:
                await self._drop_connection()
                raise
            except (ConnectionError, OSError, ValueError) as e:
                # ValueError covers a reply that is not JSON or longer than the limit.
                await self._drop_connection()
                if isinstance(e, json.JSONDecodeError):
                    raise ConnectionError("Lost connection to ParaView bridge: invalid JSON response") from e
                raise ConnectionError(f"Lost connection to ParaView bridge: {e}") from e

    async def send_command(self, command: str, params: dict | None = None) -> Any:
        """Send a command to the ParaView bridge and return the result.

        A bridge-side process can be restarted while the MCP server keeps an old
        socket. Retry one time on transport failures so the next tool call can
        recover without forcing the MCP server process to restart. A command that
        changes the session is not sent twice: the bridge may have run it.
        """
        last_error: ConnectionError | OSError | None = None
        for attempt in range(2):
            self._sent = False
            try:
                return await self._send_command_once(command, params)
            except (ConnectionError, OSError) as exc:
                last_error = exc
                if self._sent and command not in REPEATABLE_COMMANDS:
                    raise ConnectionError(
                        f"{exc}. {command} may already have run; inspect the session before repeating it."
                    ) from exc
                if attempt == 0:
                    logger.info("Retrying ParaView bridge command after reconnect: %s", command)
                    continue
                if isinstance(exc, OSError):
                    raise ConnectionError(
                        f"Could not connect to ParaView bridge at {self.host}:{self.port}: {exc}"
                    ) from exc
                raise
        raise ConnectionError(f"Could not connect to ParaView bridge at {self.host}:{self.port}: {last_error}")


@asynccontextmanager
async def paraview_lifespan(server: FastMCP):
    """Manage the ParaView bridge connection lifecycle."""
    conn = ParaViewConnection()
    try:
        await conn.connect()
    except OSError:
        logger.warning("Could not connect to ParaView bridge on startup. Will retry on first tool call.")
    yield conn
    await conn.disconnect()


mcp = FastMCP(
    "ParaView MCP Server",
    lifespan=paraview_lifespan,
    log_level="INFO",
)


def _get_conn(ctx: Context) -> ParaViewConnection:
    return ctx.request_context.lifespan_context  # type: ignore[no-any-return]


# ======================================================================
# Session lifecycle tools
# ======================================================================


@mcp.tool(
    name="paraview_session_status",
    description=(
        "Report whether the ParaView MCP bridge is reachable and whether this MCP server owns "
        "a launched ParaView GUI session process."
    ),
)
async def session_status(
    ctx: Context,
    bridge_host: str = PARAVIEW_HOST,
    bridge_port: int = PARAVIEW_PORT,
) -> str:
    del ctx
    token = runtime.read_token()
    result = {
        "bridge": {
            "host": bridge_host,
            "port": bridge_port,
            "reachable": _port_is_open(bridge_host, bridge_port),
        },
        "auth": {
            "token_file": str(runtime.token_file_path()),
            "token_available": token is not None,
            "disabled": runtime.auth_disabled(),
        },
        "session_process": _process_state(SESSION_PROCESS),
        "log_path": str(SESSION_LOG_PATH),
    }
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_session_start",
    description=(
        "Start a local ParaView GUI session for MCP control. When no bridge is running, this starts "
        "pvserver, the ParaView GUI client, and the pvpython bridge through paraview-mcp-launch. "
        "If an unmanaged bridge is already reachable, it refuses to attach a GUI afterward because "
        "ParaView must connect the GUI before the pvpython bridge."
    ),
)
async def session_start(
    ctx: Context,
    paraview: str | None = None,
    pvserver: str | None = None,
    pvpython: str | None = None,
    server_host: str = "127.0.0.1",
    server_port: int = 11111,
    bridge_host: str = PARAVIEW_HOST,
    bridge_port: int = PARAVIEW_PORT,
    wait_seconds: float = 8.0,
) -> str:
    del ctx
    global SESSION_PROCESS

    current_state = _process_state(SESSION_PROCESS)
    if current_state["running"]:
        return json.dumps(
            {
                "started": False,
                "mode": "already_managed",
                "session_process": current_state,
                "bridge_reachable": _port_is_open(bridge_host, bridge_port),
                "log_path": str(SESSION_LOG_PATH),
            },
            indent=2,
        )

    bridge_already_running = _port_is_open(bridge_host, bridge_port)
    if bridge_already_running:
        return json.dumps(
            {
                "started": False,
                "mode": "existing_bridge_not_managed",
                "bridge_reachable": True,
                "reason": (
                    "A ParaView MCP bridge is already reachable, but this MCP server did not start it. "
                    "Start a clean GUI-backed session with paraview-mcp-launch so the GUI client connects "
                    "before the pvpython bridge."
                ),
                "log_path": str(SESSION_LOG_PATH),
            },
            indent=2,
        )

    command = _launcher_command(
        paraview=paraview,
        pvserver=pvserver,
        pvpython=pvpython,
        server_host=server_host,
        server_port=server_port,
        bridge_host=bridge_host,
        bridge_port=bridge_port,
    )
    SESSION_PROCESS = _start_process(command, SESSION_LOG_PATH)
    bridge_reachable = await asyncio.to_thread(_wait_for_open_port, bridge_host, bridge_port, timeout=wait_seconds)
    process_returncode = SESSION_PROCESS.poll()
    started = process_returncode is None

    payload: dict[str, Any] = {
        "started": started,
        "mode": "managed_session",
        "command": command,
        "bridge_reachable": bridge_reachable,
        "session_process": _process_state(SESSION_PROCESS),
        "log_path": str(SESSION_LOG_PATH),
    }
    if not started:
        # The launcher writes to a detached log file, so without this the
        # caller sees "started: false" and no reason at all.
        payload["log_tail"] = _read_log_tail(SESSION_LOG_PATH)
    return json.dumps(payload, indent=2)


@mcp.tool(
    name="paraview_session_stop",
    description=(
        "Stop the ParaView session process started by paraview_session_start. This only stops "
        "processes owned by the current MCP server process."
    ),
)
async def session_stop(ctx: Context) -> str:
    del ctx
    global SESSION_PROCESS

    proc = SESSION_PROCESS
    if proc is None:
        return json.dumps({"stopped": False, "reason": "no managed session process"}, indent=2)

    await asyncio.to_thread(_stop_process_tree, proc)

    result = {"stopped": True, "returncode": proc.returncode, "pid": proc.pid}
    SESSION_PROCESS = None
    return json.dumps(result, indent=2)


# ======================================================================
# Scene / session tools
# ======================================================================


@mcp.tool(
    name="paraview_scene_get_info",
    description="Get basic information about the current ParaView session, including source count and active view type.",
)
async def scene_get_info(ctx: Context) -> str:
    result = await _get_conn(ctx).send_command("scene.get_info")
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_scene_list_sources",
    description="List all sources currently loaded in the ParaView pipeline browser.",
)
async def scene_list_sources(ctx: Context) -> str:
    result = await _get_conn(ctx).send_command("scene.list_sources")
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_scene_list_views",
    description="List all open views/render windows in the current ParaView session.",
)
async def scene_list_views(ctx: Context) -> str:
    result = await _get_conn(ctx).send_command("scene.list_views")
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_source_get_properties",
    description=(
        "Get a named source's properties and its data: type, point and cell counts, bounds, "
        "point and cell arrays with their ranges, and time steps. Call it before choosing arrays or values."
    ),
)
async def source_get_properties(ctx: Context, name: str) -> str:
    result = await _get_conn(ctx).send_command("source.get_properties", {"name": name})
    return json.dumps(result, indent=2)


# ======================================================================
# Data loading tools
# ======================================================================


@mcp.tool(
    name="paraview_source_open_file",
    description="Open a supported dataset file (VTK, VTU, VTS, ExodusII, CSV, etc.) in ParaView.",
)
async def source_open_file(ctx: Context, filepath: str) -> str:
    result = await _get_conn(ctx).send_command("source.open_file", {"filepath": filepath})
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_source_delete",
    description="Delete a named source from the ParaView pipeline.",
)
async def source_delete(ctx: Context, name: str) -> str:
    result = await _get_conn(ctx).send_command("source.delete", {"name": name})
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_source_rename",
    description="Rename a source in the ParaView pipeline.",
)
async def source_rename(ctx: Context, name: str, new_name: str) -> str:
    result = await _get_conn(ctx).send_command("source.rename", {"name": name, "new_name": new_name})
    return json.dumps(result, indent=2)


# ======================================================================
# Filter tools — basic
# ======================================================================


@mcp.tool(
    name="paraview_filter_slice",
    description=(
        "Apply a Slice filter to a named source. "
        "Specify origin as [x, y, z] and normal as [nx, ny, nz]. "
        "Defaults: origin=[0,0,0], normal=[1,0,0]."
    ),
)
async def filter_slice(
    ctx: Context,
    input: str,
    origin: list[float] | None = None,
    normal: list[float] | None = None,
) -> str:
    params: dict[str, Any] = {"input": input}
    if origin is not None:
        params["origin"] = origin
    if normal is not None:
        params["normal"] = normal
    result = await _get_conn(ctx).send_command("filter.slice", params)
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_filter_clip",
    description=(
        "Apply a Clip filter to a named source. "
        "Specify origin as [x, y, z] and normal as [nx, ny, nz]. "
        "Defaults: origin=[0,0,0], normal=[1,0,0]."
    ),
)
async def filter_clip(
    ctx: Context,
    input: str,
    origin: list[float] | None = None,
    normal: list[float] | None = None,
) -> str:
    params: dict[str, Any] = {"input": input}
    if origin is not None:
        params["origin"] = origin
    if normal is not None:
        params["normal"] = normal
    result = await _get_conn(ctx).send_command("filter.clip", params)
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_filter_contour",
    description=(
        "Apply a Contour (isosurface) filter to a named source. "
        "Specify the scalar array name and one or more isovalues."
    ),
)
async def filter_contour(
    ctx: Context,
    input: str,
    array: str,
    values: list[float],
) -> str:
    result = await _get_conn(ctx).send_command("filter.contour", {"input": input, "array": array, "values": values})
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_filter_threshold",
    description=(
        "Apply a Threshold filter to a named source. Keep cells where the scalar array falls within [lower, upper]."
    ),
)
async def filter_threshold(
    ctx: Context,
    input: str,
    array: str,
    lower: float,
    upper: float,
) -> str:
    result = await _get_conn(ctx).send_command(
        "filter.threshold",
        {"input": input, "array": array, "lower": lower, "upper": upper},
    )
    return json.dumps(result, indent=2)


# ======================================================================
# Filter tools — advanced
# ======================================================================


@mcp.tool(
    name="paraview_filter_calculator",
    description=(
        "Apply a Calculator filter to a named source. "
        "Provide a mathematical expression (e.g. 'Pressure * 2') and an "
        "optional result array name (default: 'Result')."
    ),
)
async def filter_calculator(
    ctx: Context,
    input: str,
    expression: str,
    result_name: str = "Result",
    attribute_type: str = "Point Data",
) -> str:
    result = await _get_conn(ctx).send_command(
        "filter.calculator",
        {
            "input": input,
            "expression": expression,
            "result_name": result_name,
            "attribute_type": attribute_type,
        },
    )
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_filter_stream_tracer",
    description=(
        "Apply a Stream Tracer filter to a named vector source. Generates streamlines from seed points. "
        "Without max_length, ParaView picks one that suits the data's size."
    ),
)
async def filter_stream_tracer(
    ctx: Context,
    input: str,
    seed_type: str = "Point Cloud",
    integration_direction: str = "BOTH",
    num_points: int = 100,
    max_length: float | None = None,
) -> str:
    params: dict[str, Any] = {
        "input": input,
        "seed_type": seed_type,
        "integration_direction": integration_direction,
        "num_points": num_points,
    }
    if max_length is not None:
        params["max_length"] = max_length
    result = await _get_conn(ctx).send_command("filter.stream_tracer", params)
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_filter_glyph",
    description=("Apply a Glyph filter to a named source. Glyphs visualize vector data using arrows, spheres, etc."),
)
async def filter_glyph(
    ctx: Context,
    input: str,
    glyph_type: str = "Arrow",
    scale_array: str | None = None,
    scale_factor: float = 1.0,
) -> str:
    params: dict[str, Any] = {
        "input": input,
        "glyph_type": glyph_type,
        "scale_factor": scale_factor,
    }
    if scale_array is not None:
        params["scale_array"] = scale_array
    result = await _get_conn(ctx).send_command("filter.glyph", params)
    return json.dumps(result, indent=2)


# ======================================================================
# Display / coloring tools
# ======================================================================


@mcp.tool(
    name="paraview_display_show",
    description="Make a named source visible in the active ParaView render view.",
)
async def display_show(ctx: Context, name: str) -> str:
    result = await _get_conn(ctx).send_command("display.show", {"name": name})
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_display_hide",
    description="Hide a named source in the active ParaView render view.",
)
async def display_hide(ctx: Context, name: str) -> str:
    result = await _get_conn(ctx).send_command("display.hide", {"name": name})
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_display_color_by",
    description=(
        "Color a named source by a data array. "
        "Specify the array name and optionally the component index "
        "(-1 = magnitude, 0/1/2 = X/Y/Z). "
        "association can be 'POINTS' (default) or 'CELLS'."
    ),
)
async def display_color_by(
    ctx: Context,
    name: str,
    array: str,
    component: int = -1,
    association: str = "POINTS",
) -> str:
    result = await _get_conn(ctx).send_command(
        "display.color_by",
        {"name": name, "array": array, "component": component, "association": association},
    )
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_display_set_representation",
    description=(
        "Set the display representation for a named source. "
        "Supported types: Surface, Wireframe, Points, Surface With Edges, Volume."
    ),
)
async def display_set_representation(ctx: Context, name: str, representation: str) -> str:
    result = await _get_conn(ctx).send_command(
        "display.set_representation",
        {"name": name, "representation": representation},
    )
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_display_set_opacity",
    description="Set the opacity (0.0 = fully transparent, 1.0 = fully opaque) of a named source.",
)
async def display_set_opacity(ctx: Context, name: str, opacity: float) -> str:
    result = await _get_conn(ctx).send_command("display.set_opacity", {"name": name, "opacity": opacity})
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_display_rescale_transfer_function",
    description="Rescale the color transfer function of a named source to fit the current data range.",
)
async def display_rescale_transfer_function(ctx: Context, name: str) -> str:
    result = await _get_conn(ctx).send_command("display.rescale_transfer_function", {"name": name})
    return json.dumps(result, indent=2)


# ======================================================================
# View / camera tools
# ======================================================================


@mcp.tool(
    name="paraview_view_reset_camera",
    description="Reset the camera in the active ParaView render view to fit all visible sources.",
)
async def view_reset_camera(ctx: Context) -> str:
    result = await _get_conn(ctx).send_command("view.reset_camera")
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_view_set_camera",
    description=(
        "Set the camera position, focal point, and view-up vector. "
        "Each parameter is a [x, y, z] list. Optionally set parallel_scale for orthographic views."
    ),
)
async def view_set_camera(
    ctx: Context,
    position: list[float] | None = None,
    focal_point: list[float] | None = None,
    view_up: list[float] | None = None,
    parallel_scale: float | None = None,
) -> str:
    params: dict[str, Any] = {}
    if position is not None:
        params["position"] = position
    if focal_point is not None:
        params["focal_point"] = focal_point
    if view_up is not None:
        params["view_up"] = view_up
    if parallel_scale is not None:
        params["parallel_scale"] = parallel_scale
    result = await _get_conn(ctx).send_command("view.set_camera", params)
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_view_set_background",
    description=(
        "Set the background color of the active render view. "
        "Provide color as [r, g, b] with values 0-1. "
        "Optionally provide color2 for a gradient background."
    ),
)
async def view_set_background(
    ctx: Context,
    color: list[float],
    color2: list[float] | None = None,
) -> str:
    params: dict[str, Any] = {"color": color}
    if color2 is not None:
        params["color2"] = color2
    result = await _get_conn(ctx).send_command("view.set_background", params)
    return json.dumps(result, indent=2)


# ======================================================================
# Export tools
# ======================================================================


@mcp.tool(
    name="paraview_export_screenshot",
    description=(
        "Save a screenshot of the active ParaView render view to a file. "
        "Supports PNG and JPEG. Default resolution is 1920×1080."
    ),
)
async def export_screenshot(
    ctx: Context,
    filepath: str,
    width: int = 1920,
    height: int = 1080,
    transparent: bool = False,
) -> str:
    result = await _get_conn(ctx).send_command(
        "export.screenshot",
        {"filepath": filepath, "width": width, "height": height, "transparent": transparent},
    )
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_export_data",
    description=(
        "Export a named source's data to a file. "
        "The output format is determined by the file extension (e.g. .vtu, .csv, .vtk)."
    ),
)
async def export_data(ctx: Context, name: str, filepath: str) -> str:
    result = await _get_conn(ctx).send_command("export.data", {"name": name, "filepath": filepath})
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_export_animation",
    description=(
        "Export an animation of the current ParaView scene. "
        "The output format is determined by the file extension (e.g. .avi, .ogv, .png for frame series). "
        "Default resolution is 1920×1080, frame rate 15 fps."
    ),
)
async def export_animation(
    ctx: Context,
    filepath: str,
    width: int = 1920,
    height: int = 1080,
    frame_rate: int = 15,
    frame_start: int | None = None,
    frame_end: int | None = None,
) -> str:
    params: dict[str, Any] = {
        "filepath": filepath,
        "width": width,
        "height": height,
        "frame_rate": frame_rate,
    }
    if frame_start is not None:
        params["frame_start"] = frame_start
    if frame_end is not None:
        params["frame_end"] = frame_end
    result = await _get_conn(ctx).send_command("export.animation", params)
    return json.dumps(result, indent=2)


# ======================================================================
# Python execution tools
# ======================================================================


@mcp.tool(
    name="paraview_python_exec",
    description=(
        "Execute a Python script in the ParaView bridge context synchronously. "
        "Provide either 'code' (inline Python string) or 'script_path' (path to a .py file), not both. "
        "The script has access to 'paraview.simple' as 'pvs' and an 'args' dict "
        "with any supplied arguments. Set '__result__' to return a JSON-serializable value. "
        "Returns result, stdout, stderr, error, and execution duration. "
        "Use transport='bridge' for the live bridge session, or transport='headless' "
        "to run in a separate pvpython process."
    ),
)
async def python_exec(
    ctx: Context,
    code: str | None = None,
    script_path: str | None = None,
    args: dict | None = None,
    timeout_seconds: int | None = None,
    transport: str = "bridge",
) -> str:
    if transport not in VALID_TRANSPORTS:
        raise ValueError(f"transport must be one of {', '.join(VALID_TRANSPORTS)}, got {transport!r}")
    if transport == "headless":
        executor = HeadlessPvpythonExecutor()
        result = await executor.execute(
            code=code,
            script_path=script_path,
            args=args,
            timeout_seconds=timeout_seconds,
        )
    else:
        params: dict[str, Any] = {}
        if code is not None:
            params["code"] = code
        if script_path is not None:
            params["script_path"] = script_path
        if args is not None:
            params["args"] = args
        if timeout_seconds is not None:
            params["timeout_seconds"] = timeout_seconds
        result = await _get_conn(ctx).send_command("python.execute", params)
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_python_exec_async",
    description=(
        "Start a long-running Python script in ParaView asynchronously. "
        "Same parameters as paraview_python_exec. Returns a job_id immediately. "
        "Use paraview_job_status to poll for completion, and paraview_job_cancel to abort. "
        "Uses transport='headless' to run in a separate pvpython process."
    ),
)
async def python_exec_async(
    ctx: Context,
    code: str | None = None,
    script_path: str | None = None,
    args: dict | None = None,
    timeout_seconds: int | None = None,
) -> str:
    executor = HeadlessPvpythonExecutor()
    job_id = await HEADLESS_JOB_MANAGER.create_job(
        executor,
        code=code,
        script_path=script_path,
        args=args,
        timeout_seconds=timeout_seconds,
    )
    return json.dumps({"job_id": job_id}, indent=2)


@mcp.tool(
    name="paraview_job_status",
    description=(
        "Get the status of an async ParaView job. Returns job_id, status "
        "(queued/running/succeeded/failed/cancelled), timestamps, result, stdout, stderr, and error. "
        "Poll this after starting a job with paraview_python_exec_async."
    ),
)
async def job_status(ctx: Context, job_id: str) -> str:
    result = HEADLESS_JOB_MANAGER.get_status(job_id)
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_job_cancel",
    description=("Cancel a running or queued async ParaView job."),
)
async def job_cancel(ctx: Context, job_id: str) -> str:
    result = await HEADLESS_JOB_MANAGER.cancel(job_id)
    return json.dumps(result, indent=2)


@mcp.tool(
    name="paraview_job_list",
    description="List known async ParaView jobs with their IDs, statuses, and creation timestamps.",
)
async def job_list(ctx: Context) -> str:
    result = HEADLESS_JOB_MANAGER.list_jobs()
    return json.dumps(result, indent=2)


def main():
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
