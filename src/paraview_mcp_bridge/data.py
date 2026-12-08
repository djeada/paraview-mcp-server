"""What a pipeline object's data contains, and checks against it.

ParaView accepts the name of an array that does not exist and silently produces
nothing, so every handler that takes one asks here first. Standard library only:
this runs inside ParaView's own Python.
"""

from __future__ import annotations

import math
from typing import Any

ASSOCIATIONS = {"POINTS": "PointData", "CELLS": "CellData"}
_MAX_ARRAYS = 100
_MAX_TIMESTEPS = 20


def array_names(proxy: Any, association: str) -> list[str]:
    return [str(name) for name in getattr(proxy, ASSOCIATIONS[association]).keys()]  # noqa: SIM118


def describe_arrays(proxy: Any) -> str:
    return (
        f"Point arrays: {', '.join(array_names(proxy, 'POINTS')) or 'none'}; "
        f"cell arrays: {', '.join(array_names(proxy, 'CELLS')) or 'none'}"
    )


def require_array(proxy: Any, name: str, association: str | None = None) -> tuple[str, int]:
    """Return ``(association, component count)`` of an array, preferring point data."""
    proxy.UpdatePipeline()
    for candidate in [association] if association else list(ASSOCIATIONS):
        if name in array_names(proxy, candidate):
            return candidate, int(getattr(proxy, ASSOCIATIONS[candidate])[name].GetNumberOfComponents())
    where = f" in {association}" if association else ""
    raise ValueError(f"Array {name!r} not found{where}. {describe_arrays(proxy)}")


def vector_arrays(proxy: Any) -> list[str]:
    proxy.UpdatePipeline()
    return [
        name
        for association, attribute in ASSOCIATIONS.items()
        for name in array_names(proxy, association)
        if getattr(proxy, attribute)[name].GetNumberOfComponents() == 3
    ]


def _finite_range(low: float, high: float) -> list[float] | None:
    # An array without values reports an inverted or infinite range.
    if not (math.isfinite(low) and math.isfinite(high)) or low > high:
        return None
    return [low, high]


def size(proxy: Any) -> dict[str, Any]:
    """Point and cell counts and bounds after bringing the pipeline up to date."""
    proxy.UpdatePipeline()
    information = proxy.GetDataInformation()
    points = int(information.GetNumberOfPoints())
    bounds = [float(value) for value in information.GetBounds()]
    return {
        "points": points,
        "cells": int(information.GetNumberOfCells()),
        "bounds": bounds if points and all(math.isfinite(value) for value in bounds) else None,
    }


def _array_summary(proxy: Any, association: str) -> list[dict[str, Any]]:
    entries = []
    for name in array_names(proxy, association)[:_MAX_ARRAYS]:
        array = getattr(proxy, ASSOCIATIONS[association])[name]
        components = int(array.GetNumberOfComponents())
        # Component -1 is the magnitude, which only differs from the values for vectors.
        low, high = array.GetRange(0 if components == 1 else -1)
        entry: dict[str, Any] = {"name": name, "components": components}
        entry["range" if components == 1 else "magnitude_range"] = _finite_range(float(low), float(high))
        entries.append(entry)
    return entries


def summary(proxy: Any) -> dict[str, Any]:
    """Everything a caller needs to choose arrays, values and planes."""
    result = size(proxy)
    result["type"] = str(proxy.GetDataInformation().GetDataSetTypeAsString())
    result["point_arrays"] = _array_summary(proxy, "POINTS")
    result["cell_arrays"] = _array_summary(proxy, "CELLS")
    timesteps = getattr(proxy, "TimestepValues", None)
    if timesteps is not None:
        values = [float(timesteps)] if isinstance(timesteps, (int, float)) else [float(v) for v in timesteps]
        result["timestep_count"] = len(values)
        result["timesteps"] = values[:_MAX_TIMESTEPS]
    return result
