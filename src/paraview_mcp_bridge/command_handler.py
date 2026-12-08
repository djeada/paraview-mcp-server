"""Command registry for the ParaView bridge.

Each handler method receives a *params* dict and returns a JSON-serializable dict.
The handlers assume they run inside a pvpython session where ``paraview.simple``
is available.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from paraview_mcp_bridge import data
from paraview_mcp_bridge.execution import find_render_api_calls
from paraview_mcp_bridge.models import (
    DisplayColorByParams,
    DisplaySetOpacityParams,
    DisplaySetRepresentationParams,
    ExportAnimationParams,
    ExportDataParams,
    ExportScreenshotParams,
    FilterCalculatorParams,
    FilterClipParams,
    FilterContourParams,
    FilterGlyphParams,
    FilterSliceParams,
    FilterStreamTracerParams,
    FilterThresholdParams,
    PythonExecuteParams,
    SourceNameParams,
    SourceOpenFileParams,
    SourceRenameParams,
    ViewSetBackgroundParams,
    ViewSetCameraParams,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from paraview_mcp_bridge.models import BridgeParams

logger = logging.getLogger(__name__)

_DETACHED_WINDOW_OPT_IN_ENV = "PARAVIEW_MCP_ALLOW_DETACHED_RENDER_WINDOW"
_LEGACY_VIEW_CREATE_OPT_IN_ENV = "PARAVIEW_MCP_ALLOW_VIEW_CREATE"
_GUI_BRIDGE_ENV = "PARAVIEW_MCP_GUI_BRIDGE"
DEFAULT_STREAM_TRACER_SEED_TYPE = "Point Cloud"
_PYTHON_RENDER_TOKENS = (
    "GetActiveViewOrCreate",
    "CreateRenderView",
    "GetRenderViews",
    "GetViews",
    "GetDisplayProperties",
    "Show",
    "Hide",
    "Render",
    "StillRender",
    "ResetCamera",
    "SaveScreenshot",
    "SaveAnimation",
    "ColorBy",
    "UpdateScalarBars",
)

_VALIDATORS: dict[str, type[BridgeParams]] = {
    "source.get_properties": SourceNameParams,
    "source.open_file": SourceOpenFileParams,
    "source.delete": SourceNameParams,
    "source.rename": SourceRenameParams,
    "display.show": SourceNameParams,
    "display.hide": SourceNameParams,
    "display.color_by": DisplayColorByParams,
    "display.set_representation": DisplaySetRepresentationParams,
    "display.set_opacity": DisplaySetOpacityParams,
    "display.rescale_transfer_function": SourceNameParams,
    "view.set_camera": ViewSetCameraParams,
    "view.set_background": ViewSetBackgroundParams,
    "export.screenshot": ExportScreenshotParams,
    "export.data": ExportDataParams,
    "export.animation": ExportAnimationParams,
    "filter.slice": FilterSliceParams,
    "filter.clip": FilterClipParams,
    "filter.contour": FilterContourParams,
    "filter.threshold": FilterThresholdParams,
    "filter.calculator": FilterCalculatorParams,
    "filter.stream_tracer": FilterStreamTracerParams,
    "filter.glyph": FilterGlyphParams,
    "python.execute": PythonExecuteParams,
}


class CommandHandler:
    """Registry that maps bridge command names to handler functions."""

    def __init__(self):
        self._handlers: dict[str, Callable[[dict], Any]] = {}
        self._register()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def handle(self, command: str, params: dict) -> Any:
        handler = self._handlers.get(command)
        if not handler:
            raise ValueError(f"Unknown command: {command!r}")
        validator = _VALIDATORS.get(command)
        if validator is not None:
            params = validator.model_validate(params).model_dump(exclude_none=True)
        return handler(params)

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------

    def _register(self):
        # Scene / session
        self._handlers["scene.get_info"] = self._scene_get_info
        self._handlers["scene.list_sources"] = self._scene_list_sources
        self._handlers["scene.list_views"] = self._scene_list_views
        self._handlers["source.get_properties"] = self._source_get_properties

        # Data loading
        self._handlers["source.open_file"] = self._source_open_file
        self._handlers["source.delete"] = self._source_delete
        self._handlers["source.rename"] = self._source_rename

        # Display
        self._handlers["display.show"] = self._display_show
        self._handlers["display.hide"] = self._display_hide
        self._handlers["display.color_by"] = self._display_color_by
        self._handlers["display.set_representation"] = self._display_set_representation
        self._handlers["display.set_opacity"] = self._display_set_opacity
        self._handlers["display.rescale_transfer_function"] = self._display_rescale_transfer_function

        # View / camera
        self._handlers["view.reset_camera"] = self._view_reset_camera
        self._handlers["view.set_camera"] = self._view_set_camera
        self._handlers["view.set_background"] = self._view_set_background

        # Export
        self._handlers["export.screenshot"] = self._export_screenshot
        self._handlers["export.data"] = self._export_data
        self._handlers["export.animation"] = self._export_animation

        # Filters — basic
        self._handlers["filter.slice"] = self._filter_slice
        self._handlers["filter.clip"] = self._filter_clip
        self._handlers["filter.contour"] = self._filter_contour
        self._handlers["filter.threshold"] = self._filter_threshold

        # Filters — advanced
        self._handlers["filter.calculator"] = self._filter_calculator
        self._handlers["filter.stream_tracer"] = self._filter_stream_tracer
        self._handlers["filter.glyph"] = self._filter_glyph

        # Python execution
        self._handlers["python.execute"] = self._python_execute

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _import_pv():
        """Import paraview.simple — deferred so the module can be imported without ParaView."""
        import paraview.simple as pvs  # noqa: PLC0415

        return pvs

    def _find_source(self, name: str):
        pvs = self._import_pv()
        for (src_name, _id), proxy in pvs.GetSources().items():
            if src_name == name:
                return proxy
        raise ValueError(f"Source {name!r} not found in the pipeline")

    def _get_source_name(self, proxy: Any) -> str:
        name = self._safe_source_name(proxy)
        if name is None:
            raise ValueError("Source proxy is not registered in the pipeline")
        return name

    def _safe_source_name(self, proxy: Any) -> str | None:
        """Registered name of *proxy*, or None if it cannot be determined.

        Used when reporting the object a filter just created: the filter itself
        succeeded, so failing the whole call because the name lookup came up
        empty would be worse than returning a null name.
        """
        pvs = self._import_pv()
        try:
            sources = pvs.GetSources().items()
        except Exception:
            return None
        for (src_name, _id), candidate in sources:
            if candidate is proxy or candidate == proxy:
                return str(src_name)
        return None

    @staticmethod
    def _proxy_has_property(proxy: Any, name: str) -> bool:
        list_properties = getattr(proxy, "ListProperties", None)
        if not callable(list_properties):
            return hasattr(proxy, name)
        try:
            return name in list_properties()
        except Exception:
            return hasattr(proxy, name)

    @staticmethod
    def _is_render_view(view: Any) -> bool:
        if view is None:
            return False
        get_xml_name = getattr(view, "GetXMLName", None)
        if callable(get_xml_name):
            try:
                return bool(get_xml_name() == "RenderView")
            except Exception:
                pass
        return type(view).__name__ == "RenderView"

    @staticmethod
    def _render_control_allowed() -> bool:
        return (
            os.environ.get(_GUI_BRIDGE_ENV) == "1"
            or os.environ.get(_DETACHED_WINDOW_OPT_IN_ENV) == "1"
            or os.environ.get(_LEGACY_VIEW_CREATE_OPT_IN_ENV) == "1"
        )

    @staticmethod
    def _render_control_error() -> RuntimeError:
        return RuntimeError(
            "Render-view control is disabled from the separate pvpython bridge because it can open "
            "a detached ParaView/VTK render window. Start the in-GUI bridge for GUI rendering, or set "
            f"{_DETACHED_WINDOW_OPT_IN_ENV}=1 to explicitly allow detached render windows."
        )

    def _find_render_view(self, pvs: Any) -> Any | None:
        """Return an existing render view without creating a detached VTK window."""
        get_active_view = getattr(pvs, "GetActiveView", None)
        if callable(get_active_view):
            view = get_active_view()
            if self._is_render_view(view):
                return view

        get_render_views = getattr(pvs, "GetRenderViews", None)
        if callable(get_render_views):
            for view in get_render_views():
                if self._is_render_view(view):
                    return view

        get_views = getattr(pvs, "GetViews", None)
        if callable(get_views):
            for view in get_views():
                if self._is_render_view(view):
                    return view
        return None

    def find_existing_render_view(self, pvs: Any) -> Any | None:
        """Public wrapper around :meth:`_find_render_view` for script helpers."""
        return self._find_render_view(pvs)

    def _get_render_view(self, pvs: Any, *, required: bool = True) -> Any | None:
        if not self._render_control_allowed():
            if required:
                raise self._render_control_error()
            return None

        view = self._find_render_view(pvs)
        if view is not None:
            return view

        if self._render_control_allowed():
            return pvs.GetActiveViewOrCreate("RenderView")

        if required:
            raise RuntimeError("No existing RenderView is available to the ParaView MCP bridge.")
        return None

    def _require_render_view(self, pvs: Any) -> Any:
        view = self._get_render_view(pvs)
        if view is None:
            raise RuntimeError("No RenderView is available")
        return view

    def _show_if_render_view(self, pvs: Any, proxy: Any) -> bool:
        view = self._get_render_view(pvs, required=False)
        if view is None:
            return False
        pvs.Show(proxy, view)
        return True

    @staticmethod
    def _input_proxies(proxy: Any) -> list[Any]:
        if not CommandHandler._proxy_has_property(proxy, "Input"):
            return []
        value = getattr(proxy, "Input", None)
        values = value if isinstance(value, (list, tuple)) else [value]
        # A connection to a particular output port wraps the producing proxy.
        return [getattr(item, "Proxy", item) if hasattr(item, "Port") else item for item in values if item is not None]

    def _input_names(self, proxy: Any) -> list[str]:
        names = (self._safe_source_name(item) for item in self._input_proxies(proxy))
        return [name for name in names if name is not None]

    def _create_filter(self, pvs: Any, build: Callable[[], Any]) -> Any:
        """Run *build*, removing whatever it added to the pipeline if it fails."""
        before = set(pvs.GetSources())
        try:
            return build()
        except Exception:
            for key, proxy in list(pvs.GetSources().items()):
                if key not in before:
                    pvs.Delete(proxy)
            raise

    def _filter_result(self, pvs: Any, filt: Any, details: dict) -> dict:
        result = {"name": self._safe_source_name(filt), **details}
        result["shown"] = self._show_if_render_view(pvs, filt)
        result["data"] = data.size(filt)
        if result["data"]["points"] == 0:
            result["warning"] = (
                "The filter produced no data. Compare its values with the array ranges and bounds "
                "that source.get_properties reports for the input."
            )
        return result

    @staticmethod
    def _server_files_are_local(pvs: Any) -> bool:
        """Whether files written by the data server can be checked from this process."""
        connection = getattr(getattr(pvs, "servermanager", None), "ActiveConnection", None)
        is_remote = getattr(connection, "IsRemote", None)
        if not callable(is_remote) or is_remote() is not True:
            return True
        return any(host in str(connection) for host in ("localhost", "127.0.0.1"))

    @staticmethod
    def _require_parent(filepath: str) -> None:
        parent = Path(filepath).expanduser().parent
        if not parent.is_dir():
            raise ValueError(f"Cannot write {filepath}: folder {parent} does not exist")

    @staticmethod
    def _require_written(filepath: str, reported: Any, hint: str) -> None:
        # ParaView logs write failures instead of raising them.
        if reported is False or not Path(filepath).expanduser().is_file():
            raise RuntimeError(f"ParaView did not write {filepath}. {hint}")

    # ------------------------------------------------------------------
    # Scene / session handlers
    # ------------------------------------------------------------------

    def _scene_get_info(self, params: dict) -> dict:
        pvs = self._import_pv()
        view = self._get_render_view(pvs, required=False)
        sources = pvs.GetSources()
        return {
            "source_count": len(sources),
            "active_view_type": type(view).__name__ if view is not None else None,
            "render_view_available": view is not None,
        }

    def _scene_list_sources(self, params: dict) -> dict:
        pvs = self._import_pv()
        sources = []
        for (name, _id), proxy in pvs.GetSources().items():
            sources.append(
                {
                    "name": name,
                    "id": str(_id),
                    "proxy_class": type(proxy).__name__,
                    "inputs": self._input_names(proxy),
                }
            )
        return {"sources": sources}

    def _scene_list_views(self, params: dict) -> dict:
        pvs = self._import_pv()
        views = []
        for view in pvs.GetViews():
            views.append(
                {
                    "type": type(view).__name__,
                    "id": str(view.GetGlobalID()),
                }
            )
        return {"views": views}

    def _source_get_properties(self, params: dict) -> dict:
        src = self._find_source(params["name"])
        props = {}
        for prop_name in src.ListProperties():
            try:
                value = getattr(src, prop_name)
                # Only keep simple JSON-serialisable values.
                if isinstance(value, (int, float, str, bool, list, type(None))):
                    props[prop_name] = value
            except Exception:
                pass
        return {"name": params["name"], "properties": props, "data": data.summary(src)}

    # ------------------------------------------------------------------
    # Data loading handlers
    # ------------------------------------------------------------------

    def _source_open_file(self, params: dict) -> dict:
        pvs = self._import_pv()
        filepath = params["filepath"]
        src = pvs.OpenDataFile(filepath)
        if src is None:
            raise RuntimeError(f"ParaView could not open file: {filepath!r}")
        view = self._get_render_view(pvs, required=False)
        shown = False
        if view is not None:
            pvs.Show(src, view)
            pvs.ResetCamera(view)
            shown = True
        name = self._get_source_name(src)
        label = src.GetXMLLabel() if hasattr(src, "GetXMLLabel") else type(src).__name__
        return {
            "name": name,
            "label": label,
            "filepath": filepath,
            "proxy_class": type(src).__name__,
            "shown": shown,
            "data": data.summary(src),
        }

    def _source_delete(self, params: dict) -> dict:
        pvs = self._import_pv()
        src = self._find_source(params["name"])
        consumers = sorted(
            name
            for (name, _id), proxy in pvs.GetSources().items()
            if any(item is src or item == src for item in self._input_proxies(proxy))
        )
        if consumers:
            raise ValueError(f"{params['name']!r} feeds {', '.join(consumers)}; delete those first")
        pvs.Delete(src)
        return {"deleted": params["name"]}

    def _source_rename(self, params: dict) -> dict:
        pvs = self._import_pv()
        src = self._find_source(params["name"])
        taken = {name for name, _id in pvs.GetSources()} - {params["name"]}
        if params["new_name"] in taken:
            raise ValueError(f"A source named {params['new_name']!r} already exists")
        pvs.RenameSource(params["new_name"], src)
        return {"old_name": params["name"], "new_name": params["new_name"]}

    # ------------------------------------------------------------------
    # Display handlers
    # ------------------------------------------------------------------

    def _display_show(self, params: dict) -> dict:
        pvs = self._import_pv()
        src = self._find_source(params["name"])
        view = self._require_render_view(pvs)
        pvs.Show(src, view)
        return {"shown": params["name"]}

    def _display_hide(self, params: dict) -> dict:
        pvs = self._import_pv()
        src = self._find_source(params["name"])
        view = self._require_render_view(pvs)
        pvs.Hide(src, view)
        return {"hidden": params["name"]}

    def _display_color_by(self, params: dict) -> dict:
        pvs = self._import_pv()
        src = self._find_source(params["name"])
        view = self._require_render_view(pvs)
        display = pvs.GetDisplayProperties(src, view)
        array = params["array"]
        component = int(params.get("component", -1))
        association = params.get("association", "POINTS")
        _, components = data.require_array(src, array, association)
        # ParaView crashes on its next render if the colour map points past the array.
        if component >= components:
            raise ValueError(f"component {component} is out of range: {array!r} has {components} component(s)")
        pvs.ColorBy(display, (association, array))
        lut = pvs.GetColorTransferFunction(array)
        if component < 0:
            lut.VectorMode = "Magnitude"
        else:
            lut.VectorMode = "Component"
            lut.VectorComponent = component
        pvs.UpdateScalarBars(view)
        return {
            "name": params["name"],
            "array": array,
            "association": association,
            "component": component,
        }

    def _display_set_representation(self, params: dict) -> dict:
        pvs = self._import_pv()
        src = self._find_source(params["name"])
        view = self._require_render_view(pvs)
        display = pvs.GetDisplayProperties(src, view)
        available = [str(item) for item in display.GetProperty("Representation").GetAvailable()]
        if available and params["representation"] not in available:
            raise ValueError(f"Unknown representation {params['representation']!r}. Available: {', '.join(available)}")
        display.Representation = params["representation"]
        return {"name": params["name"], "representation": params["representation"]}

    def _display_set_opacity(self, params: dict) -> dict:
        pvs = self._import_pv()
        src = self._find_source(params["name"])
        view = self._require_render_view(pvs)
        display = pvs.GetDisplayProperties(src, view)
        opacity = float(params["opacity"])
        display.Opacity = opacity
        return {"name": params["name"], "opacity": opacity}

    def _display_rescale_transfer_function(self, params: dict) -> dict:
        pvs = self._import_pv()
        src = self._find_source(params["name"])
        view = self._require_render_view(pvs)
        display = pvs.GetDisplayProperties(src, view)
        display.RescaleTransferFunctionToDataRange(False)
        pvs.UpdateScalarBars(view)
        return {"name": params["name"], "rescaled": True}

    # ------------------------------------------------------------------
    # View / camera handlers
    # ------------------------------------------------------------------

    def _view_reset_camera(self, params: dict) -> dict:
        pvs = self._import_pv()
        view = self._require_render_view(pvs)
        pvs.ResetCamera(view)
        return {"reset": True}

    def _view_set_camera(self, params: dict) -> dict:
        pvs = self._import_pv()
        view = self._require_render_view(pvs)
        camera = view.GetActiveCamera()
        if "position" in params:
            camera.SetPosition(*params["position"])
        if "focal_point" in params:
            camera.SetFocalPoint(*params["focal_point"])
        if "view_up" in params:
            camera.SetViewUp(*params["view_up"])
        if "parallel_scale" in params:
            camera.SetParallelScale(params["parallel_scale"])
        if os.environ.get(_GUI_BRIDGE_ENV) != "1":
            view.StillRender()
        pos = list(camera.GetPosition())
        fp = list(camera.GetFocalPoint())
        up = list(camera.GetViewUp())
        parallel_scale = float(camera.GetParallelScale())
        return {
            "position": pos,
            "focal_point": fp,
            "view_up": up,
            "parallel_scale": parallel_scale,
        }

    def _view_set_background(self, params: dict) -> dict:
        pvs = self._import_pv()
        view = self._require_render_view(pvs)
        color = params["color"]
        # ParaView >= 5.10 renders the *colour palette* background by default
        # and ignores the view's own Background property. Without opting out,
        # this tool reports success and changes nothing on screen.
        if self._proxy_has_property(view, "UseColorPaletteForBackground"):
            view.UseColorPaletteForBackground = 0
        view.Background = color
        result = {"color": color, "gradient": "color2" in params}
        if "color2" in params:
            view.Background2 = params["color2"]
            if self._proxy_has_property(view, "BackgroundColorMode"):
                view.BackgroundColorMode = "Gradient"
            else:
                view.UseGradientBackground = True
            result["color2"] = params["color2"]
        else:
            if self._proxy_has_property(view, "BackgroundColorMode"):
                view.BackgroundColorMode = "Single Color"
            else:
                view.UseGradientBackground = False
        return result

    # ------------------------------------------------------------------
    # Export handlers
    # ------------------------------------------------------------------

    def _export_screenshot(self, params: dict) -> dict:
        pvs = self._import_pv()
        filepath = params["filepath"]
        width = int(params.get("width", 1920))
        height = int(params.get("height", 1080))
        transparent = bool(params.get("transparent", False))
        view = self._require_render_view(pvs)
        self._require_parent(filepath)
        reported = pvs.SaveScreenshot(
            filepath, view, ImageResolution=[width, height], TransparentBackground=int(transparent)
        )
        self._require_written(filepath, reported, "Use a .png, .jpg, .bmp, .tif or .ppm file name.")
        return {
            "filepath": filepath,
            "resolution": [width, height],
            "transparent": transparent,
        }

    def _export_data(self, params: dict) -> dict:
        pvs = self._import_pv()
        src = self._find_source(params["name"])
        filepath = params["filepath"]
        local = self._server_files_are_local(pvs)
        if local:
            self._require_parent(filepath)
        hint = "Check that the extension has a writer for this data type, such as .vtu, .vtp, .vtm or .csv."
        try:
            pvs.SaveData(filepath, proxy=src)
        except AttributeError as exc:
            # What ParaView raises when it finds no writer.
            raise RuntimeError(f"ParaView cannot write {filepath}. {hint}") from exc
        if local:
            self._require_written(filepath, None, hint)
        return {"name": params["name"], "filepath": filepath}

    def _export_animation(self, params: dict) -> dict:
        pvs = self._import_pv()
        filepath = params["filepath"]
        width = int(params.get("width", 1920))
        height = int(params.get("height", 1080))
        frame_rate = int(params.get("frame_rate", 15))
        frame_start = params.get("frame_start")
        frame_end = params.get("frame_end")
        view = self._require_render_view(pvs)
        save_kwargs: dict[str, Any] = {
            "ImageResolution": [width, height],
            "FrameRate": frame_rate,
        }
        if frame_start is not None and frame_end is not None:
            save_kwargs["FrameWindow"] = [int(frame_start), int(frame_end)]
        self._require_parent(filepath)
        if pvs.SaveAnimation(filepath, view, **save_kwargs) is False:
            raise RuntimeError(f"ParaView did not write {filepath}. Use .avi, .ogv, or .png for a frame series.")
        result = {
            "filepath": filepath,
            "resolution": [width, height],
            "frame_rate": frame_rate,
        }
        if frame_start is not None and frame_end is not None:
            result["frame_start"] = int(frame_start)
            result["frame_end"] = int(frame_end)
        return result

    # ------------------------------------------------------------------
    # Filter handlers — basic
    # ------------------------------------------------------------------

    def _filter_slice(self, params: dict) -> dict:
        return self._plane_filter(params, "Slice")

    def _filter_clip(self, params: dict) -> dict:
        return self._plane_filter(params, "Clip")

    def _plane_filter(self, params: dict, kind: str) -> dict:
        pvs = self._import_pv()
        src = self._find_source(params["input"])
        origin = params.get("origin", [0.0, 0.0, 0.0])
        normal = params.get("normal", [1.0, 0.0, 0.0])

        def build() -> Any:
            filt = getattr(pvs, kind)(Input=src)
            plane = getattr(filt, f"{kind}Type")
            plane.Origin = origin
            plane.Normal = normal
            return filt

        filt = self._create_filter(pvs, build)
        return self._filter_result(
            pvs, filt, {"input": params["input"], "filter": kind, "origin": origin, "normal": normal}
        )

    def _filter_contour(self, params: dict) -> dict:
        pvs = self._import_pv()
        src = self._find_source(params["input"])
        array = params["array"]
        values = list(params["values"])
        association, _ = data.require_array(src, array)

        def build() -> Any:
            filt = pvs.Contour(Input=src)
            filt.ContourBy = [association, array]
            filt.Isosurfaces = values
            return filt

        filt = self._create_filter(pvs, build)
        return self._filter_result(
            pvs,
            filt,
            {
                "input": params["input"],
                "filter": "Contour",
                "array": array,
                "association": association,
                "values": values,
            },
        )

    def _filter_threshold(self, params: dict) -> dict:
        pvs = self._import_pv()
        src = self._find_source(params["input"])
        array = params["array"]
        lower = float(params["lower"])
        upper = float(params["upper"])
        association, _ = data.require_array(src, array)

        def build() -> Any:
            filt = pvs.Threshold(Input=src)
            filt.Scalars = [association, array]
            if self._proxy_has_property(filt, "ThresholdRange"):
                filt.ThresholdRange = [lower, upper]
            else:
                filt.LowerThreshold = lower
                filt.UpperThreshold = upper
                if self._proxy_has_property(filt, "ThresholdMethod"):
                    filt.ThresholdMethod = "Between"
            return filt

        filt = self._create_filter(pvs, build)
        return self._filter_result(
            pvs,
            filt,
            {
                "input": params["input"],
                "filter": "Threshold",
                "array": array,
                "association": association,
                "lower": lower,
                "upper": upper,
            },
        )

    # ------------------------------------------------------------------
    # Filter handlers — advanced
    # ------------------------------------------------------------------

    def _filter_calculator(self, params: dict) -> dict:
        pvs = self._import_pv()
        src = self._find_source(params["input"])
        expression = params["expression"]
        result_name = params.get("result_name", "Result")
        attribute_type = params.get("attribute_type", "Point Data")
        association = "CELLS" if attribute_type == "Cell Data" else "POINTS"
        src.UpdatePipeline()
        existing = data.array_names(src, association)
        # A failed expression adds no array, which an input array of the same name would hide.
        probe_name = "mcp_expression_check" if result_name in existing else result_name

        def build() -> Any:
            filt = pvs.Calculator(Input=src)
            filt.Function = expression
            filt.AttributeType = attribute_type
            filt.ResultArrayName = probe_name
            filt.UpdatePipeline()
            if data.size(filt)["points"] and probe_name not in data.array_names(filt, association):
                raise ValueError(
                    f"ParaView could not evaluate {expression!r}. Use the input's {attribute_type.lower()} arrays "
                    f"({', '.join(existing) or 'none'}) or coords, coordsX, coordsY, coordsZ."
                )
            filt.ResultArrayName = result_name
            return filt

        filt = self._create_filter(pvs, build)
        return self._filter_result(
            pvs,
            filt,
            {"input": params["input"], "filter": "Calculator", "expression": expression, "result_name": result_name},
        )

    def _filter_stream_tracer(self, params: dict) -> dict:
        pvs = self._import_pv()
        src = self._find_source(params["input"])
        seed_type = params.get("seed_type", DEFAULT_STREAM_TRACER_SEED_TYPE)
        integration_direction = params.get("integration_direction", "BOTH")
        num_points = int(params.get("num_points", 100))
        max_length = params.get("max_length")
        if not data.vector_arrays(src):
            raise ValueError(
                f"{params['input']!r} has no 3-component vector array to trace; make one with filter.calculator. "
                f"{data.describe_arrays(src)}"
            )

        def build() -> Any:
            filt = pvs.StreamTracer(Input=src, SeedType=seed_type)
            filt.IntegrationDirection = integration_direction
            # Without a value ParaView picks a length that suits the data's size.
            if max_length is not None:
                filt.MaximumStreamlineLength = float(max_length)
            if hasattr(filt, "SeedType") and hasattr(filt.SeedType, "NumberOfPoints"):
                filt.SeedType.NumberOfPoints = num_points
            return filt

        filt = self._create_filter(pvs, build)
        return self._filter_result(
            pvs,
            filt,
            {
                "input": params["input"],
                "filter": "StreamTracer",
                "seed_type": seed_type,
                "integration_direction": integration_direction,
                "num_points": num_points,
                "max_length": float(filt.MaximumStreamlineLength),
            },
        )

    def _filter_glyph(self, params: dict) -> dict:
        pvs = self._import_pv()
        src = self._find_source(params["input"])
        glyph_type = params.get("glyph_type", "Arrow")
        scale_array = params.get("scale_array")
        scale_factor = float(params.get("scale_factor", 1.0))
        association = data.require_array(src, scale_array)[0] if scale_array else None

        def build() -> Any:
            filt = pvs.Glyph(Input=src, GlyphType=glyph_type)
            filt.ScaleFactor = scale_factor
            if scale_array:
                filt.ScaleArray = [association, scale_array]
            return filt

        filt = self._create_filter(pvs, build)
        return self._filter_result(
            pvs,
            filt,
            {"input": params["input"], "filter": "Glyph", "glyph_type": glyph_type, "scale_factor": scale_factor},
        )

    # ------------------------------------------------------------------
    # Python execution handler
    # ------------------------------------------------------------------

    def _python_execute(self, params: dict) -> dict:
        from paraview_mcp_bridge.execution import execute_code  # noqa: PLC0415

        code = params.get("code")
        script_path = params.get("script_path")
        if not code and not script_path:
            raise ValueError("Missing required parameter 'code' or 'script_path'")
        if not self._render_control_allowed():
            self._validate_python_exec_does_not_control_rendering(code=code, script_path=script_path)
        args = params.get("args", {})
        timeout = params.get("timeout_seconds")
        return execute_code(
            code=code,
            args=args,
            script_path=script_path,
            timeout_seconds=timeout,
        )

    def _validate_python_exec_does_not_control_rendering(self, *, code: str | None, script_path: str | None) -> None:
        source = code
        if source is None and script_path is not None:
            try:
                source = Path(script_path).read_text(encoding="utf-8")
            except OSError:
                return
        if not source:
            return
        blocked = find_render_api_calls(source, _PYTHON_RENDER_TOKENS)
        if blocked:
            raise RuntimeError(
                "python.execute in the separate pvpython bridge may not call render/view/display APIs "
                f"because they can open detached windows. Blocked API(s): {', '.join(blocked)}. "
                "Use mcp.show(...) / mcp.find_render_view(), which no-op when no view exists, start "
                f"the in-GUI bridge, or set {_DETACHED_WINDOW_OPT_IN_ENV}=1 to explicitly allow "
                "detached render windows."
            )
