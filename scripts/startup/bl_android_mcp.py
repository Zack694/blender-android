# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""
Embedded Full-Access Model Context Protocol (MCP) Server for Blender (Android & Desktop).

Automatically starts a lightweight, zero-dependency HTTP/SSE Streamable MCP server
inside Blender and dispatches all operations safely on Blender's main thread via
``bpy.app.timers``.

Gives an MCP client complete, unrestricted control over:
- Arbitrary Python execution (bpy, bmesh, mathutils, gpu, os, sys, add-ons)
- Any Blender operator with full context overrides
- Reading, writing, and inspecting any RNA value/property anywhere in Blender
- Full GUI / Workspace / Editor / Viewport / Shading / Active Tool / Mode control
- Live viewport screenshot & render image capture (returned as MCP PNG ImageContent)
- Modeling, BMesh, Modifiers, Materials, Shader/Geometry/Compositor Node Trees,
  World lighting, Animation/Keyframes/Drivers, Armatures/Rigging/Constraints,
  Physics, Sculpting, Grease Pencil, Rendering, File I/O, Add-ons, Undo/Redo
- Android Vulkan / Mesa Turnip diagnostics & runtime tuning

Default endpoint:
  Streamable HTTP MCP : http://127.0.0.1:8765/mcp
  Legacy SSE MCP      : http://127.0.0.1:8765/sse  (messages -> /messages)
  Health / Status     : http://127.0.0.1:8765/health

Configure via environment variables or ``/sdcard/Download/Blender/mcp_config.json``:
  BLENDER_MCP_HOST (default: 127.0.0.1; set 0.0.0.0 for LAN access)
  BLENDER_MCP_PORT (default: 8765)
  BLENDER_MCP_AUTOSTART (default: 1)
"""

from __future__ import annotations

import base64
import contextlib
import http.server
import inspect
import io
import json
import math
import os
import queue
import socketserver
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import uuid
from typing import Any

__all__ = (
    "register",
    "unregister",
    "start_server",
    "stop_server",
    "get_server_status",
)

SERVER_NAME = "blender-android-mcp"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_PROTOCOLS = ("2025-03-26", "2024-11-05")

ANDROID_BLENDER_DIR = "/sdcard/Download/Blender"
ANDROID_CONFIG_PATH = os.path.join(ANDROID_BLENDER_DIR, "mcp_config.json")


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def _load_config() -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": 8765,
        "autostart": True,
        "token": "",
    }
    for path in (
        ANDROID_CONFIG_PATH,
        os.path.expanduser("~/.blender_mcp_config.json"),
    ):
        try:
            if os.path.isfile(path):
                with open(path, "r", encoding="utf-8") as fp:
                    data = json.load(fp)
                if isinstance(data, dict):
                    cfg.update(data)
                break
        except Exception:
            pass

    if os.environ.get("BLENDER_MCP_HOST"):
        cfg["host"] = os.environ["BLENDER_MCP_HOST"]
    if os.environ.get("BLENDER_MCP_PORT"):
        try:
            cfg["port"] = int(os.environ["BLENDER_MCP_PORT"])
        except ValueError:
            pass
    if os.environ.get("BLENDER_MCP_AUTOSTART") is not None:
        cfg["autostart"] = os.environ["BLENDER_MCP_AUTOSTART"].strip().lower() not in (
            "0", "false", "no", "off",
        )
    if os.environ.get("BLENDER_MCP_TOKEN"):
        cfg["token"] = os.environ["BLENDER_MCP_TOKEN"]
    return cfg


def _save_config(cfg: dict[str, Any]) -> str:
    target = ANDROID_CONFIG_PATH if os.path.isdir("/sdcard/Download") else os.path.expanduser(
        "~/.blender_mcp_config.json"
    )
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w", encoding="utf-8") as fp:
        json.dump(cfg, fp, indent=2)
    return target


# ---------------------------------------------------------------------------
# Serialization & Path Helpers
# ---------------------------------------------------------------------------

def _to_jsonable(value: Any, max_depth: int = 4, max_items: int = 200) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return str(value)
        return value
    if max_depth <= 0:
        return repr(value)
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, dict):
        out = {}
        for i, (k, v) in enumerate(value.items()):
            if i >= max_items:
                out["__truncated__"] = f"{len(value) - max_items} more items"
                break
            out[str(k)] = _to_jsonable(v, max_depth - 1, max_items)
        return out
    if isinstance(value, (set, frozenset)):
        return [_to_jsonable(v, max_depth - 1, max_items) for v in sorted(value, key=str)]
    # Blender mathutils Vector / Euler / Quaternion / Color / Matrix
    cls_name = type(value).__name__
    if cls_name == "Matrix":
        return [[float(x) for x in row] for row in value]
    if cls_name in ("Vector", "Euler", "Quaternion", "Color"):
        return [float(x) for x in value]
    # Blender ID datablocks & RNA structs
    if hasattr(value, "bl_rna") and hasattr(value, "name") and not isinstance(value, (list, tuple)):
        res = {"__rna_type__": value.bl_rna.identifier, "name": getattr(value, "name", None)}
        if hasattr(value, "type"):
            try:
                res["type"] = str(value.type)
            except Exception:
                pass
        return res
    if isinstance(value, (list, tuple)) or (
        hasattr(value, "__len__") and hasattr(value, "__iter__") and not isinstance(value, (str, bytes))
    ):
        try:
            items = []
            for i, item in enumerate(value):
                if i >= max_items:
                    items.append(f"... ({len(value) - max_items} more)")
                    break
                items.append(_to_jsonable(item, max_depth - 1, max_items))
            return items
        except Exception:
            return repr(value)
    return repr(value)


def _split_path_tokens(path: str) -> list[tuple[str, Any]]:
    """Parse dotted + bracketed paths like `data.objects["Cube"].modifiers[0].levels`."""
    tokens: list[tuple[str, Any]] = []
    i = 0
    n = len(path)
    while i < n:
        if path[i] == ".":
            i += 1
            continue
        if path[i] == "[":
            end = path.find("]", i + 1)
            if end == -1:
                raise ValueError(f"Unclosed '[' in path: {path}")
            raw = path[i + 1:end].strip()
            if (raw.startswith('"') and raw.endswith('"')) or (
                raw.startswith("'") and raw.endswith("'")
            ):
                tokens.append(("item", raw[1:-1]))
            else:
                try:
                    tokens.append(("item", int(raw)))
                except ValueError:
                    tokens.append(("item", raw))
            i = end + 1
        else:
            start = i
            while i < n and path[i] not in ".[":
                i += 1
            attr = path[start:i].strip()
            if attr:
                tokens.append(("attr", attr))
    return tokens


def _resolve_root_and_tokens(path: str) -> tuple[Any, list[tuple[str, Any]]]:
    import bpy

    clean = path.strip()
    if clean.startswith("bpy."):
        clean = clean[4:]
    tokens = _split_path_tokens(clean)
    if not tokens:
        return bpy, []

    first_kind, first_key = tokens[0]
    if first_kind == "attr":
        if first_key == "context":
            return bpy.context, tokens[1:]
        if first_key == "data":
            return bpy.data, tokens[1:]
        if first_key == "ops":
            return bpy.ops, tokens[1:]
        if first_key == "types":
            return bpy.types, tokens[1:]
        if first_key == "app":
            return bpy.app, tokens[1:]
        if first_key == "preferences":
            return bpy.context.preferences, tokens[1:]
        if first_key in (
            "scene", "view_layer", "window", "screen", "workspace",
            "area", "region", "space_data", "tool_settings", "window_manager",
            "active_object", "object", "selected_objects", "collection",
        ):
            return getattr(bpy.context, first_key), tokens[1:]
        if hasattr(bpy.data, first_key):
            return getattr(bpy.data, first_key), tokens[1:]
        if hasattr(bpy.context, first_key):
            return getattr(bpy.context, first_key), tokens[1:]
        if hasattr(bpy, first_key):
            return getattr(bpy, first_key), tokens[1:]
    raise ValueError(f"Cannot resolve root of path: {path}")


def _resolve_path(path: str) -> Any:
    obj, tokens = _resolve_root_and_tokens(path)
    for kind, key in tokens:
        if kind == "attr":
            obj = getattr(obj, key)
        else:
            obj = obj[key]
    return obj


def _coerce_value(raw_val: Any, existing: Any = None) -> Any:
    import bpy

    # Datablock reference syntax: "@objects:Cube", "@materials:Gold", "@images:Tex"
    if isinstance(raw_val, str) and raw_val.startswith("@") and ":" in raw_val:
        col_alias, name = raw_val[1:].split(":", 1)
        aliases = {
            "obj": "objects", "object": "objects", "objects": "objects",
            "mat": "materials", "material": "materials", "materials": "materials",
            "mesh": "meshes", "meshes": "meshes",
            "img": "images", "image": "images", "images": "images",
            "col": "collections", "collection": "collections", "collections": "collections",
            "cam": "cameras", "camera": "cameras", "cameras": "cameras",
            "light": "lights", "lights": "lights",
            "world": "worlds", "worlds": "worlds",
            "scene": "scenes", "scenes": "scenes",
            "node_group": "node_groups", "node_groups": "node_groups",
            "action": "actions", "actions": "actions",
            "brush": "brushes", "brushes": "brushes",
            "armature": "armatures", "armatures": "armatures",
            "curve": "curves", "curves": "curves",
            "text": "texts", "texts": "texts",
            "workspace": "workspaces", "workspaces": "workspaces",
        }
        collection_name = aliases.get(col_alias, col_alias)
        collection = getattr(bpy.data, collection_name, None)
        if collection is None:
            raise ValueError(f"Unknown bpy.data collection: {col_alias}")
        if name == "None" or name == "":
            return None
        return collection[name]

    if existing is not None:
        if isinstance(existing, bool):
            return bool(raw_val)
        if isinstance(existing, set) and isinstance(raw_val, list):
            return set(raw_val)
        cls_name = type(existing).__name__
        if cls_name in ("Vector", "Euler", "Quaternion", "Color") and isinstance(raw_val, list):
            return tuple(float(x) for x in raw_val)
    return raw_val


def _set_path_value(path: str, value: Any) -> Any:
    obj, tokens = _resolve_root_and_tokens(path)
    if not tokens:
        raise ValueError(f"Path must point to an attribute or item: {path}")
    for kind, key in tokens[:-1]:
        obj = getattr(obj, key) if kind == "attr" else obj[key]
    last_kind, last_key = tokens[-1]
    existing = None
    try:
        existing = getattr(obj, last_key) if last_kind == "attr" else obj[last_key]
    except Exception:
        pass
    coerced = _coerce_value(value, existing)
    if last_kind == "attr":
        setattr(obj, last_key, coerced)
        return getattr(obj, last_key)
    else:
        obj[last_key] = coerced
        return obj[last_key]


def _tag_redraw_all() -> None:
    import bpy

    wm = getattr(bpy.context, "window_manager", None)
    if wm is None:
        return
    for window in wm.windows:
        if window.screen:
            for area in window.screen.areas:
                area.tag_redraw()


def _find_area_and_region(
    area_type: str = "VIEW_3D",
    region_type: str = "WINDOW",
    window_index: int = 0,
    area_index: int | None = None,
):
    import bpy

    wm = bpy.context.window_manager
    if not wm.windows:
        return None, None, None, None
    window = wm.windows[min(window_index, len(wm.windows) - 1)]
    screen = window.screen
    if area_index is not None and 0 <= area_index < len(screen.areas):
        area = screen.areas[area_index]
        region = next((r for r in area.regions if r.type == region_type), None)
        if region is None and area.regions:
            region = area.regions[0]
        return window, screen, area, region
    for area in screen.areas:
        if area.type == area_type:
            region = next((r for r in area.regions if r.type == region_type), None)
            if region is None and area.regions:
                region = area.regions[0]
            return window, screen, area, region
    if screen.areas:
        area = screen.areas[0]
        region = area.regions[0] if area.regions else None
        return window, screen, area, region
    return window, screen, None, None


def _build_temp_override(override_spec: dict[str, Any] | None) -> dict[str, Any]:
    import bpy

    if not override_spec:
        return {}
    ov: dict[str, Any] = {}
    win_idx = int(override_spec.get("window_index", 0))
    area_type = override_spec.get("area_type")
    region_type = override_spec.get("region_type", "WINDOW")
    area_index = override_spec.get("area_index")

    if area_type or area_index is not None:
        win, scr, area, region = _find_area_and_region(
            area_type=area_type or "VIEW_3D",
            region_type=region_type,
            window_index=win_idx,
            area_index=area_index,
        )
        if win:
            ov["window"] = win
        if scr:
            ov["screen"] = scr
        if area:
            ov["area"] = area
        if region:
            ov["region"] = region
    elif bpy.context.window_manager.windows:
        win = bpy.context.window_manager.windows[min(win_idx, len(bpy.context.window_manager.windows) - 1)]
        ov["window"] = win
        ov["screen"] = win.screen

    if "scene" in override_spec:
        ov["scene"] = bpy.data.scenes[override_spec["scene"]]
    if "active_object" in override_spec:
        obj = bpy.data.objects[override_spec["active_object"]]
        ov["active_object"] = obj
        ov["object"] = obj
    if "edit_object" in override_spec:
        ov["edit_object"] = bpy.data.objects[override_spec["edit_object"]]
    if "selected_objects" in override_spec:
        objs = [bpy.data.objects[n] for n in override_spec["selected_objects"]]
        ov["selected_objects"] = objs
        ov["selected_editable_objects"] = objs
    return ov


# ---------------------------------------------------------------------------
# Tool Implementations (always executed on Blender's main thread!)
# ---------------------------------------------------------------------------

_PERSISTENT_NAMESPACE: dict[str, Any] = {}


def _tool_exec_python(args: dict[str, Any]) -> dict[str, Any]:
    import bpy
    import bmesh
    import mathutils

    code = args["code"]
    persist = bool(args.get("persist", True))
    reset_ns = bool(args.get("reset_namespace", False))
    if reset_ns:
        _PERSISTENT_NAMESPACE.clear()

    base_globals = {
        "__builtins__": __builtins__,
        "bpy": bpy,
        "bmesh": bmesh,
        "mathutils": mathutils,
        "math": math,
        "os": os,
        "sys": sys,
        "json": json,
    }
    ns = _PERSISTENT_NAMESPACE if persist else {}
    ns.update(base_globals)
    ns.pop("result", None)

    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
        exec(compile(code, "<blender_mcp>", "exec"), ns, ns)

    _tag_redraw_all()
    out: dict[str, Any] = {
        "ok": True,
        "stdout": stdout_buf.getvalue(),
        "stderr": stderr_buf.getvalue(),
    }
    if "result" in ns:
        out["result"] = _to_jsonable(ns["result"])
    return out


def _tool_eval(args: dict[str, Any]) -> dict[str, Any]:
    import bpy
    import bmesh
    import mathutils

    ns = dict(_PERSISTENT_NAMESPACE)
    ns.update({
        "bpy": bpy,
        "bmesh": bmesh,
        "mathutils": mathutils,
        "math": math,
        "os": os,
        "sys": sys,
    })
    val = eval(args["expression"], ns, ns)
    return {"value": _to_jsonable(val, max_depth=int(args.get("max_depth", 4)))}


def _tool_call_operator(args: dict[str, Any]) -> dict[str, Any]:
    import bpy

    op_id = args["operator"].strip()
    if op_id.startswith("bpy.ops."):
        op_id = op_id[8:]
    if "." not in op_id:
        raise ValueError(f"Operator must be 'category.name', got: {op_id}")
    cat_name, fn_name = op_id.split(".", 1)
    cat = getattr(bpy.ops, cat_name)
    op = getattr(cat, fn_name)

    params = {}
    for k, v in (args.get("params") or {}).items():
        params[k] = _coerce_value(v)

    exec_ctx = args.get("execution_context", "EXEC_DEFAULT")
    undo = args.get("undo")
    override_spec = args.get("context_override")

    if override_spec is None:
        override_spec = {"area_type": "VIEW_3D", "region_type": "WINDOW"}

    ov = _build_temp_override(override_spec)
    with bpy.context.temp_override(**ov):
        if undo is not None:
            ret = op(exec_ctx, bool(undo), **params)
        else:
            ret = op(exec_ctx, **params)

    _tag_redraw_all()
    return {"operator": op_id, "return_value": sorted(str(x) for x in ret)}


def _tool_search_api(args: dict[str, Any]) -> dict[str, Any]:
    import bpy

    query = args.get("query", "").lower().strip()
    scope = args.get("scope", "operators")
    limit = int(args.get("limit", 60))
    matches: list[dict[str, Any]] = []

    if scope in ("operators", "all"):
        for cat_name in sorted(dir(bpy.ops)):
            if cat_name.startswith("_"):
                continue
            cat = getattr(bpy.ops, cat_name, None)
            if cat is None:
                continue
            for op_name in sorted(dir(cat)):
                if op_name.startswith("_"):
                    continue
                full = f"{cat_name}.{op_name}"
                if query and query not in full.lower():
                    continue
                info: dict[str, Any] = {"kind": "operator", "id": full}
                try:
                    rna = getattr(cat, op_name).get_rna_type()
                    info["name"] = rna.name
                    info["description"] = rna.description
                    info["params"] = [
                        {
                            "id": p.identifier,
                            "type": p.type,
                            "default": _to_jsonable(getattr(p, "default", None), 1),
                        }
                        for p in rna.properties
                        if p.identifier != "rna_type"
                    ][:25]
                except Exception:
                    pass
                matches.append(info)
                if len(matches) >= limit:
                    return {"count": len(matches), "truncated": True, "matches": matches}

    if scope in ("types", "all"):
        for type_name in sorted(dir(bpy.types)):
            if type_name.startswith("_"):
                continue
            if query and query not in type_name.lower():
                continue
            t = getattr(bpy.types, type_name, None)
            info = {"kind": "type", "id": type_name}
            if hasattr(t, "bl_rna"):
                info["name"] = t.bl_rna.name
                info["description"] = t.bl_rna.description
            matches.append(info)
            if len(matches) >= limit:
                return {"count": len(matches), "truncated": True, "matches": matches}

    if scope in ("data", "all"):
        for attr in sorted(dir(bpy.data)):
            if attr.startswith("_"):
                continue
            if query and query not in attr.lower():
                continue
            val = getattr(bpy.data, attr, None)
            count = len(val) if hasattr(val, "__len__") else None
            matches.append({"kind": "data", "id": f"data.{attr}", "count": count})
            if len(matches) >= limit:
                return {"count": len(matches), "truncated": True, "matches": matches}

    return {"count": len(matches), "truncated": False, "matches": matches}


def _tool_get_value(args: dict[str, Any]) -> dict[str, Any]:
    paths = args.get("paths")
    max_depth = int(args.get("max_depth", 4))
    if paths:
        out = {}
        for p in paths:
            out[p] = _to_jsonable(_resolve_path(p), max_depth=max_depth)
        return {"values": out}
    path = args["path"]
    return {"path": path, "value": _to_jsonable(_resolve_path(path), max_depth=max_depth)}


def _tool_set_value(args: dict[str, Any]) -> dict[str, Any]:
    import bpy

    values = args.get("values")
    results: dict[str, Any] = {}
    if isinstance(values, dict):
        for p, v in values.items():
            results[p] = _to_jsonable(_set_path_value(p, v))
    else:
        p = args["path"]
        results[p] = _to_jsonable(_set_path_value(p, args["value"]))
    try:
        bpy.context.view_layer.update()
    except Exception:
        pass
    _tag_redraw_all()
    return {"updated": results}


def _tool_inspect_rna(args: dict[str, Any]) -> dict[str, Any]:
    path = args["path"]
    obj = _resolve_path(path)
    filter_q = args.get("filter", "").lower().strip()
    limit = int(args.get("limit", 120))

    if not hasattr(obj, "bl_rna"):
        attrs = [a for a in dir(obj) if not a.startswith("_") and (not filter_q or filter_q in a.lower())]
        return {"path": path, "python_type": type(obj).__name__, "attributes": attrs[:limit]}

    props = []
    for p in obj.bl_rna.properties:
        if p.identifier == "rna_type":
            continue
        if filter_q and filter_q not in p.identifier.lower() and filter_q not in p.name.lower():
            continue
        entry: dict[str, Any] = {
            "id": p.identifier,
            "name": p.name,
            "type": p.type,
            "readonly": bool(p.is_readonly),
        }
        try:
            entry["value"] = _to_jsonable(getattr(obj, p.identifier), max_depth=2)
        except Exception:
            entry["value"] = "<unreadable>"
        if p.type == "ENUM":
            entry["enum_items"] = [it.identifier for it in p.enum_items][:40]
        elif p.type in ("INT", "FLOAT"):
            entry["min"] = getattr(p, "soft_min", getattr(p, "hard_min", None))
            entry["max"] = getattr(p, "soft_max", getattr(p, "hard_max", None))
            if getattr(p, "array_length", 0) > 0:
                entry["array_length"] = p.array_length
        if p.description:
            entry["description"] = p.description
        props.append(entry)
        if len(props) >= limit:
            break

    return {
        "path": path,
        "rna_type": obj.bl_rna.identifier,
        "name": obj.bl_rna.name,
        "properties_count": len(props),
        "properties": props,
    }


def _tool_get_ui_state(args: dict[str, Any]) -> dict[str, Any]:
    import bpy

    wm = bpy.context.window_manager
    windows_info = []
    for wi, win in enumerate(wm.windows):
        scr = win.screen
        areas_info = []
        for ai, area in enumerate(scr.areas):
            space = area.spaces.active
            space_info: dict[str, Any] = {"type": space.type if space else None}
            if area.type == "VIEW_3D" and space:
                rv3d = space.region_3d
                space_info.update({
                    "shading_type": space.shading.type,
                    "shading_light": space.shading.light,
                    "show_overlays": space.overlay.show_overlays,
                    "show_gizmo": space.show_gizmo,
                    "show_region_ui": space.show_region_ui,
                    "show_region_toolbar": space.show_region_toolbar,
                    "show_region_header": space.show_region_header,
                    "lens": space.lens,
                    "view_perspective": rv3d.view_perspective if rv3d else None,
                    "view_location": _to_jsonable(rv3d.view_location) if rv3d else None,
                    "view_distance": rv3d.view_distance if rv3d else None,
                    "view_rotation": _to_jsonable(rv3d.view_rotation) if rv3d else None,
                })
            elif area.type == "NODE_EDITOR" and space:
                space_info.update({
                    "tree_type": space.tree_type,
                    "node_tree": space.node_tree.name if space.node_tree else None,
                })
            areas_info.append({
                "index": ai,
                "type": area.type,
                "ui_type": area.ui_type,
                "x": area.x,
                "y": area.y,
                "width": area.width,
                "height": area.height,
                "regions": [
                    {"type": r.type, "x": r.x, "y": r.y, "width": r.width, "height": r.height}
                    for r in area.regions
                ],
                "space": space_info,
            })
        windows_info.append({
            "index": wi,
            "width": win.width,
            "height": win.height,
            "workspace": win.workspace.name if win.workspace else None,
            "screen": scr.name if scr else None,
            "scene": win.scene.name if win.scene else None,
            "areas": areas_info,
        })

    active_tool = None
    try:
        active_tool = bpy.context.workspace.tools.from_space_view3d_mode(
            bpy.context.mode, create=False
        ).idname
    except Exception:
        pass

    return {
        "mode": bpy.context.mode,
        "active_tool": active_tool,
        "workspaces": [ws.name for ws in bpy.data.workspaces],
        "ui_scale": bpy.context.preferences.view.ui_scale,
        "windows": windows_info,
    }


def _tool_control_ui(args: dict[str, Any]) -> dict[str, Any]:
    import bpy

    actions_done = []
    win_idx = int(args.get("window_index", 0))
    wm = bpy.context.window_manager
    win = wm.windows[min(win_idx, len(wm.windows) - 1)] if wm.windows else None

    if "workspace" in args and win is not None:
        ws_name = args["workspace"]
        if ws_name in bpy.data.workspaces:
            win.workspace = bpy.data.workspaces[ws_name]
            actions_done.append(f"workspace={ws_name}")
        else:
            raise ValueError(f"Workspace '{ws_name}' not found. Available: {[w.name for w in bpy.data.workspaces]}")

    if "mode" in args:
        target_mode = args["mode"]
        if "active_object" in args:
            obj = bpy.data.objects[args["active_object"]]
            bpy.context.view_layer.objects.active = obj
            obj.select_set(True)
        ov = _build_temp_override({"area_type": "VIEW_3D", "window_index": win_idx})
        with bpy.context.temp_override(**ov):
            bpy.ops.object.mode_set(mode=target_mode)
        actions_done.append(f"mode={target_mode}")

    if "active_tool" in args:
        ov = _build_temp_override({"area_type": "VIEW_3D", "window_index": win_idx})
        with bpy.context.temp_override(**ov):
            bpy.ops.wm.tool_set_by_id(name=args["active_tool"])
        actions_done.append(f"active_tool={args['active_tool']}")

    if "set_area_type" in args and win is not None:
        spec = args["set_area_type"]
        idx = int(spec.get("area_index", 0))
        area = win.screen.areas[idx]
        if "ui_type" in spec:
            area.ui_type = spec["ui_type"]
        elif "type" in spec:
            area.type = spec["type"]
        actions_done.append(f"area[{idx}]={area.ui_type}")

    if "split_area" in args and win is not None:
        spec = args["split_area"]
        idx = int(spec.get("area_index", 0))
        area = win.screen.areas[idx]
        region = area.regions[0]
        with bpy.context.temp_override(window=win, screen=win.screen, area=area, region=region):
            bpy.ops.screen.area_split(
                direction=spec.get("direction", "VERTICAL"),
                factor=float(spec.get("factor", 0.5)),
            )
        actions_done.append(f"split_area[{idx}]")

    if "toggle_fullscreen" in args and args["toggle_fullscreen"] and win is not None:
        area_type = args.get("area_type", "VIEW_3D")
        w, s, a, r = _find_area_and_region(area_type=area_type, window_index=win_idx)
        if a:
            with bpy.context.temp_override(window=w, screen=s, area=a, region=r):
                bpy.ops.screen.screen_full_area(use_hide_panels=bool(args.get("hide_panels", False)))
            actions_done.append("toggle_fullscreen")

    if "ui_scale" in args:
        bpy.context.preferences.view.ui_scale = float(args["ui_scale"])
        actions_done.append(f"ui_scale={args['ui_scale']}")

    # Toggle 3D viewport UI panels
    _, _, v3d_area, _ = _find_area_and_region(area_type="VIEW_3D", window_index=win_idx)
    if v3d_area and v3d_area.type == "VIEW_3D":
        sp = v3d_area.spaces.active
        for flag in (
            "show_region_ui",
            "show_region_toolbar",
            "show_region_header",
            "show_region_tool_header",
            "show_region_asset_shelf",
            "show_gizmo",
        ):
            if flag in args and hasattr(sp, flag):
                setattr(sp, flag, bool(args[flag]))
                actions_done.append(f"{flag}={bool(args[flag])}")

    _tag_redraw_all()
    return {"actions": actions_done}


def _tool_control_viewport(args: dict[str, Any]) -> dict[str, Any]:
    import bpy
    from mathutils import Euler, Vector

    win_idx = int(args.get("window_index", 0))
    win, scr, area, region = _find_area_and_region(
        area_type="VIEW_3D", region_type="WINDOW", window_index=win_idx
    )
    if area is None or area.type != "VIEW_3D":
        raise RuntimeError("No VIEW_3D area found")

    space = area.spaces.active
    rv3d = space.region_3d

    if "shading_type" in args:
        space.shading.type = args["shading_type"]
    if "shading_light" in args:
        space.shading.light = args["shading_light"]
    if "shading_color_type" in args:
        space.shading.color_type = args["shading_color_type"]
    if "studio_light" in args:
        space.shading.studio_light = args["studio_light"]
    if "show_xray" in args:
        space.shading.show_xray = bool(args["show_xray"])
    if "show_shadows" in args:
        space.shading.show_shadows = bool(args["show_shadows"])
    if "show_cavity" in args:
        space.shading.show_cavity = bool(args["show_cavity"])
    if "show_overlays" in args:
        space.overlay.show_overlays = bool(args["show_overlays"])
    if "show_floor" in args:
        space.overlay.show_floor = bool(args["show_floor"])
    if "show_wireframes" in args:
        space.overlay.show_wireframes = bool(args["show_wireframes"])
    if "lens" in args:
        space.lens = float(args["lens"])
    if "clip_start" in args:
        space.clip_start = float(args["clip_start"])
    if "clip_end" in args:
        space.clip_end = float(args["clip_end"])

    if "view_perspective" in args:
        rv3d.view_perspective = args["view_perspective"]
    if "view_location" in args:
        rv3d.view_location = Vector(args["view_location"])
    if "view_distance" in args:
        rv3d.view_distance = float(args["view_distance"])
    if "view_rotation_euler" in args:
        rv3d.view_rotation = Euler(args["view_rotation_euler"], "XYZ").to_quaternion()
    if "camera_location" in args and "look_at" in args:
        cam_pos = Vector(args["camera_location"])
        target = Vector(args["look_at"])
        direction = target - cam_pos
        rv3d.view_location = target
        rv3d.view_distance = max(direction.length, 0.01)
        rv3d.view_rotation = direction.to_track_quat("-Z", "Y")
        rv3d.view_perspective = args.get("view_perspective", "PERSP")

    if "view_preset" in args:
        with bpy.context.temp_override(window=win, screen=scr, area=area, region=region):
            preset = args["view_preset"].upper()
            if preset == "CAMERA":
                rv3d.view_perspective = "CAMERA"
            else:
                bpy.ops.view3d.view_axis(type=preset)

    if args.get("frame_all"):
        with bpy.context.temp_override(window=win, screen=scr, area=area, region=region):
            bpy.ops.view3d.view_all()
    elif args.get("frame_selected"):
        with bpy.context.temp_override(window=win, screen=scr, area=area, region=region):
            bpy.ops.view3d.view_selected()

    rv3d.update()
    _tag_redraw_all()
    return {
        "shading_type": space.shading.type,
        "view_perspective": rv3d.view_perspective,
        "view_location": _to_jsonable(rv3d.view_location),
        "view_distance": rv3d.view_distance,
        "view_rotation": _to_jsonable(rv3d.view_rotation),
    }


def _tool_capture_viewport(args: dict[str, Any]) -> dict[str, Any]:
    import bpy

    mode = args.get("mode", "viewport")  # "viewport" | "window"
    max_width = int(args.get("max_width", 1024))
    save_path = args.get("output_path")
    tmp_path = save_path or os.path.join(tempfile.gettempdir(), f"blender_mcp_cap_{uuid.uuid4().hex[:8]}.png")

    scene = bpy.context.scene
    old_filepath = scene.render.filepath
    old_fmt = scene.render.image_settings.file_format
    old_res_x = scene.render.resolution_x
    old_res_y = scene.render.resolution_y
    old_pct = scene.render.resolution_percentage

    win, scr, area, region = _find_area_and_region(area_type="VIEW_3D", region_type="WINDOW")
    try:
        if mode == "window":
            with bpy.context.temp_override(window=win, screen=scr):
                bpy.ops.screen.screenshot(filepath=tmp_path)
        else:
            scene.render.filepath = tmp_path
            scene.render.image_settings.file_format = "PNG"
            if area and area.width > 0 and area.height > 0:
                scale = min(1.0, max_width / float(area.width))
                scene.render.resolution_x = max(64, int(area.width * scale))
                scene.render.resolution_y = max(64, int(area.height * scale))
                scene.render.resolution_percentage = 100
            with bpy.context.temp_override(window=win, screen=scr, area=area, region=region):
                bpy.ops.render.opengl(write_still=True)
    finally:
        scene.render.filepath = old_filepath
        scene.render.image_settings.file_format = old_fmt
        scene.render.resolution_x = old_res_x
        scene.render.resolution_y = old_res_y
        scene.render.resolution_percentage = old_pct

    with open(tmp_path, "rb") as fp:
        raw = fp.read()
    if not save_path:
        try:
            os.remove(tmp_path)
        except OSError:
            pass

    b64 = base64.b64encode(raw).decode("ascii")
    return {
        "__mcp_image__": True,
        "mimeType": "image/png",
        "data": b64,
        "meta": {"mode": mode, "bytes": len(raw), "path": save_path or "(temp)"},
    }


def _tool_send_ui_message(args: dict[str, Any]) -> dict[str, Any]:
    import bpy

    text = args.get("text", "")
    if bpy.context.workspace:
        bpy.context.workspace.status_text_set(text if text else None)
    _tag_redraw_all()
    return {"ok": True, "text": text}


def _tool_get_scene_info(args: dict[str, Any]) -> dict[str, Any]:
    import bpy

    scene = bpy.context.scene
    include_mesh_stats = bool(args.get("include_mesh_stats", True))
    objs = []
    for obj in scene.objects:
        entry: dict[str, Any] = {
            "name": obj.name,
            "type": obj.type,
            "location": [round(x, 4) for x in obj.location],
            "rotation_euler": [round(x, 4) for x in obj.rotation_euler],
            "scale": [round(x, 4) for x in obj.scale],
            "dimensions": [round(x, 4) for x in obj.dimensions],
            "parent": obj.parent.name if obj.parent else None,
            "visible": obj.visible_get(),
            "hide_render": obj.hide_render,
            "materials": [m.name if m else None for m in obj.data.materials]
            if hasattr(obj.data, "materials")
            else [],
            "modifiers": [{"name": m.name, "type": m.type} for m in obj.modifiers],
        }
        if include_mesh_stats and obj.type == "MESH" and obj.data:
            entry["vertices"] = len(obj.data.vertices)
            entry["edges"] = len(obj.data.edges)
            entry["polygons"] = len(obj.data.polygons)
        objs.append(entry)

    return {
        "blender_version": bpy.app.version_string,
        "filepath": bpy.data.filepath,
        "scene": scene.name,
        "mode": bpy.context.mode,
        "active_object": bpy.context.active_object.name if bpy.context.active_object else None,
        "selected_objects": [o.name for o in bpy.context.selected_objects],
        "camera": scene.camera.name if scene.camera else None,
        "world": scene.world.name if scene.world else None,
        "render": {
            "engine": scene.render.engine,
            "resolution_x": scene.render.resolution_x,
            "resolution_y": scene.render.resolution_y,
            "resolution_percentage": scene.render.resolution_percentage,
            "fps": scene.render.fps,
            "frame_start": scene.frame_start,
            "frame_end": scene.frame_end,
            "frame_current": scene.frame_current,
        },
        "collections": [
            {"name": c.name, "objects": [o.name for o in c.objects]}
            for c in bpy.data.collections
        ],
        "materials": [m.name for m in bpy.data.materials],
        "objects": objs,
    }


def _tool_create_object(args: dict[str, Any]) -> dict[str, Any]:
    import bpy
    from mathutils import Euler, Vector

    kind = args["type"].upper()
    name = args.get("name")
    location = tuple(args.get("location", [0.0, 0.0, 0.0]))
    rotation = tuple(args.get("rotation", [0.0, 0.0, 0.0]))
    scale = tuple(args.get("scale", [1.0, 1.0, 1.0]))
    params = args.get("params") or {}

    ov = _build_temp_override({"area_type": "VIEW_3D", "region_type": "WINDOW"})
    obj = None

    with bpy.context.temp_override(**ov):
        if bpy.context.mode != "OBJECT":
            try:
                bpy.ops.object.mode_set(mode="OBJECT")
            except Exception:
                pass
        if kind == "CUBE":
            bpy.ops.mesh.primitive_cube_add(size=float(params.get("size", 2.0)), location=location, rotation=rotation)
        elif kind in ("SPHERE", "UV_SPHERE"):
            bpy.ops.mesh.primitive_uv_sphere_add(
                segments=int(params.get("segments", 32)),
                ring_count=int(params.get("ring_count", 16)),
                radius=float(params.get("radius", 1.0)),
                location=location,
                rotation=rotation,
            )
        elif kind == "ICO_SPHERE":
            bpy.ops.mesh.primitive_ico_sphere_add(
                subdivisions=int(params.get("subdivisions", 2)),
                radius=float(params.get("radius", 1.0)),
                location=location,
                rotation=rotation,
            )
        elif kind == "CYLINDER":
            bpy.ops.mesh.primitive_cylinder_add(
                vertices=int(params.get("vertices", 32)),
                radius=float(params.get("radius", 1.0)),
                depth=float(params.get("depth", 2.0)),
                location=location,
                rotation=rotation,
            )
        elif kind == "CONE":
            bpy.ops.mesh.primitive_cone_add(
                vertices=int(params.get("vertices", 32)),
                radius1=float(params.get("radius1", 1.0)),
                radius2=float(params.get("radius2", 0.0)),
                depth=float(params.get("depth", 2.0)),
                location=location,
                rotation=rotation,
            )
        elif kind == "TORUS":
            bpy.ops.mesh.primitive_torus_add(
                major_segments=int(params.get("major_segments", 48)),
                minor_segments=int(params.get("minor_segments", 12)),
                major_radius=float(params.get("major_radius", 1.0)),
                minor_radius=float(params.get("minor_radius", 0.25)),
                location=location,
                rotation=rotation,
            )
        elif kind == "PLANE":
            bpy.ops.mesh.primitive_plane_add(size=float(params.get("size", 2.0)), location=location, rotation=rotation)
        elif kind == "GRID":
            bpy.ops.mesh.primitive_grid_add(
                x_subdivisions=int(params.get("x_subdivisions", 10)),
                y_subdivisions=int(params.get("y_subdivisions", 10)),
                size=float(params.get("size", 2.0)),
                location=location,
                rotation=rotation,
            )
        elif kind == "MONKEY":
            bpy.ops.mesh.primitive_monkey_add(size=float(params.get("size", 2.0)), location=location, rotation=rotation)
        elif kind == "CIRCLE":
            bpy.ops.mesh.primitive_circle_add(
                vertices=int(params.get("vertices", 32)),
                radius=float(params.get("radius", 1.0)),
                location=location,
                rotation=rotation,
            )
        elif kind == "EMPTY":
            bpy.ops.object.empty_add(type=params.get("display_type", "PLAIN_AXES"), location=location, rotation=rotation)
        elif kind == "CAMERA":
            cam_data = bpy.data.cameras.new(name or "Camera")
            if "lens" in params:
                cam_data.lens = float(params["lens"])
            obj = bpy.data.objects.new(name or "Camera", cam_data)
            bpy.context.collection.objects.link(obj)
            obj.location = Vector(location)
            obj.rotation_euler = Euler(rotation)
            if params.get("set_active"):
                bpy.context.scene.camera = obj
        elif kind == "LIGHT":
            light_type = params.get("light_type", "POINT").upper()
            light_data = bpy.data.lights.new(name or "Light", type=light_type)
            if "energy" in params:
                light_data.energy = float(params["energy"])
            if "color" in params:
                light_data.color = tuple(float(c) for c in params["color"][:3])
            if "size" in params and hasattr(light_data, "size"):
                light_data.size = float(params["size"])
            if "shadow_soft_size" in params and hasattr(light_data, "shadow_soft_size"):
                light_data.shadow_soft_size = float(params["shadow_soft_size"])
            obj = bpy.data.objects.new(name or "Light", light_data)
            bpy.context.collection.objects.link(obj)
            obj.location = Vector(location)
            obj.rotation_euler = Euler(rotation)
        elif kind == "TEXT":
            font_curve = bpy.data.curves.new(name or "Text", type="FONT")
            font_curve.body = str(params.get("body", "Text"))
            if "extrude" in params:
                font_curve.extrude = float(params["extrude"])
            if "bevel_depth" in params:
                font_curve.bevel_depth = float(params["bevel_depth"])
            if "align_x" in params:
                font_curve.align_x = params["align_x"]
            obj = bpy.data.objects.new(name or "Text", font_curve)
            bpy.context.collection.objects.link(obj)
            obj.location = Vector(location)
            obj.rotation_euler = Euler(rotation)
        elif kind == "CURVE":
            bpy.ops.curve.primitive_bezier_curve_add(location=location, rotation=rotation)
        elif kind == "ARMATURE":
            arm = bpy.data.armatures.new(name or "Armature")
            obj = bpy.data.objects.new(name or "Armature", arm)
            bpy.context.collection.objects.link(obj)
            obj.location = Vector(location)
            obj.rotation_euler = Euler(rotation)
        elif kind in ("GPENCIL", "GREASEPENCIL"):
            gp = bpy.data.grease_pencils.new(name or "GreasePencil")
            obj = bpy.data.objects.new(name or "GreasePencil", gp)
            bpy.context.collection.objects.link(obj)
            obj.location = Vector(location)
            obj.rotation_euler = Euler(rotation)
        elif kind == "METABALL":
            mb = bpy.data.metaballs.new(name or "Metaball")
            el = mb.elements.new()
            el.radius = float(params.get("radius", 1.0))
            obj = bpy.data.objects.new(name or "Metaball", mb)
            bpy.context.collection.objects.link(obj)
            obj.location = Vector(location)
            obj.rotation_euler = Euler(rotation)
        else:
            raise ValueError(f"Unsupported object type: {kind}")

        if obj is None:
            obj = bpy.context.active_object

    if name:
        obj.name = name
    obj.scale = Vector(scale)

    if "parent" in args and args["parent"]:
        obj.parent = bpy.data.objects[args["parent"]]
    if "collection" in args and args["collection"]:
        col_name = args["collection"]
        col = bpy.data.collections.get(col_name) or bpy.data.collections.new(col_name)
        if col.name not in bpy.context.scene.collection.children:
            try:
                bpy.context.scene.collection.children.link(col)
            except RuntimeError:
                pass
        for existing_col in list(obj.users_collection):
            existing_col.objects.unlink(obj)
        col.objects.link(obj)
    if args.get("smooth") and obj.type == "MESH":
        obj.data.polygons.foreach_set("use_smooth", [True] * len(obj.data.polygons))
        obj.data.update()

    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    _tag_redraw_all()
    return {
        "name": obj.name,
        "type": obj.type,
        "location": _to_jsonable(obj.location),
        "rotation_euler": _to_jsonable(obj.rotation_euler),
        "scale": _to_jsonable(obj.scale),
    }


def _tool_modify_object(args: dict[str, Any]) -> dict[str, Any]:
    import bpy
    from mathutils import Euler, Vector

    obj_name = args["name"]
    obj = bpy.data.objects[obj_name]
    action = args.get("action", "update").lower()

    if action == "delete":
        bpy.data.objects.remove(obj, do_unlink=True)
        _tag_redraw_all()
        return {"deleted": obj_name}

    if action == "duplicate":
        new_obj = obj.copy()
        if not args.get("linked", False) and obj.data is not None:
            new_obj.data = obj.data.copy()
        if args.get("new_name"):
            new_obj.name = args["new_name"]
        for col in obj.users_collection:
            col.objects.link(new_obj)
        if "location" in args:
            new_obj.location = Vector(args["location"])
        if "rotation" in args:
            new_obj.rotation_euler = Euler(args["rotation"])
        if "scale" in args:
            new_obj.scale = Vector(args["scale"])
        bpy.context.view_layer.objects.active = new_obj
        _tag_redraw_all()
        return {"duplicated_from": obj_name, "name": new_obj.name}

    if "new_name" in args:
        obj.name = args["new_name"]
    if "location" in args:
        obj.location = Vector(args["location"])
    if "rotation" in args:
        obj.rotation_euler = Euler(args["rotation"])
    if "scale" in args:
        obj.scale = Vector(args["scale"])
    if "dimensions" in args:
        obj.dimensions = Vector(args["dimensions"])
    if "parent" in args:
        obj.parent = bpy.data.objects[args["parent"]] if args["parent"] else None
    if "hide_viewport" in args:
        obj.hide_set(bool(args["hide_viewport"]))
    if "hide_render" in args:
        obj.hide_render = bool(args["hide_render"])
    if "smooth" in args and obj.type == "MESH":
        obj.data.polygons.foreach_set("use_smooth", [bool(args["smooth"])] * len(obj.data.polygons))
        obj.data.update()
    if args.get("select"):
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)
    if args.get("apply_transforms"):
        ov = _build_temp_override({"area_type": "VIEW_3D", "active_object": obj.name, "selected_objects": [obj.name]})
        with bpy.context.temp_override(**ov):
            bpy.ops.object.transform_apply(
                location=bool(args.get("apply_location", False)),
                rotation=bool(args.get("apply_rotation", True)),
                scale=bool(args.get("apply_scale", True)),
            )
    if "origin" in args:
        ov = _build_temp_override({"area_type": "VIEW_3D", "active_object": obj.name, "selected_objects": [obj.name]})
        with bpy.context.temp_override(**ov):
            bpy.ops.object.origin_set(type=args["origin"])

    bpy.context.view_layer.update()
    _tag_redraw_all()
    return {
        "name": obj.name,
        "location": _to_jsonable(obj.location),
        "rotation_euler": _to_jsonable(obj.rotation_euler),
        "scale": _to_jsonable(obj.scale),
        "dimensions": _to_jsonable(obj.dimensions),
    }


def _tool_manage_collections(args: dict[str, Any]) -> dict[str, Any]:
    import bpy

    action = args["action"].lower()
    name = args["name"]
    if action == "create":
        col = bpy.data.collections.get(name) or bpy.data.collections.new(name)
        parent_name = args.get("parent")
        parent = bpy.data.collections[parent_name] if parent_name else bpy.context.scene.collection
        if col.name not in parent.children:
            parent.children.link(col)
        _tag_redraw_all()
        return {"created": col.name}
    col = bpy.data.collections[name]
    if action == "delete":
        bpy.data.collections.remove(col)
        _tag_redraw_all()
        return {"deleted": name}
    if action == "link_object":
        obj = bpy.data.objects[args["object"]]
        if obj.name not in col.objects:
            col.objects.link(obj)
    elif action == "unlink_object":
        obj = bpy.data.objects[args["object"]]
        if obj.name in col.objects:
            col.objects.unlink(obj)
    elif action == "rename":
        col.name = args["new_name"]
    elif action == "visibility":
        if "hide_viewport" in args:
            col.hide_viewport = bool(args["hide_viewport"])
        if "hide_render" in args:
            col.hide_render = bool(args["hide_render"])
    _tag_redraw_all()
    return {"collection": col.name, "objects": [o.name for o in col.objects]}


def _tool_create_mesh_data(args: dict[str, Any]) -> dict[str, Any]:
    import bpy
    from mathutils import Euler, Vector

    name = args.get("name", "CustomMesh")
    vertices = [tuple(float(c) for c in v) for v in args["vertices"]]
    edges = [tuple(int(i) for i in e) for e in args.get("edges", [])]
    faces = [tuple(int(i) for i in f) for f in args.get("faces", [])]

    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(vertices, edges, faces)
    mesh.validate(verbose=False)

    if args.get("smooth"):
        mesh.polygons.foreach_set("use_smooth", [True] * len(mesh.polygons))

    if "uvs" in args and args["uvs"]:
        uv_layer = mesh.uv_layers.new(name="UVMap")
        uvs = args["uvs"]
        for li, loop in enumerate(mesh.loops):
            if li < len(uvs):
                uv_layer.data[li].uv = (float(uvs[li][0]), float(uvs[li][1]))
            elif loop.vertex_index < len(uvs):
                uv_layer.data[li].uv = (float(uvs[loop.vertex_index][0]), float(uvs[loop.vertex_index][1]))

    mesh.update()
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.collection.objects.link(obj)
    if "location" in args:
        obj.location = Vector(args["location"])
    if "rotation" in args:
        obj.rotation_euler = Euler(args["rotation"])
    if "scale" in args:
        obj.scale = Vector(args["scale"])
    if "material" in args and args["material"] in bpy.data.materials:
        obj.data.materials.append(bpy.data.materials[args["material"]])

    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    _tag_redraw_all()
    return {
        "name": obj.name,
        "vertices": len(mesh.vertices),
        "edges": len(mesh.edges),
        "polygons": len(mesh.polygons),
    }


def _tool_edit_mesh(args: dict[str, Any]) -> dict[str, Any]:
    import bpy
    import bmesh
    from mathutils import Matrix, Vector

    obj = bpy.data.objects[args["name"]]
    if obj.type != "MESH":
        raise ValueError(f"Object '{obj.name}' is not a MESH")
    operation = args["operation"].lower()
    params = args.get("params") or {}

    if bpy.context.mode != "OBJECT":
        try:
            bpy.ops.object.mode_set(mode="OBJECT")
        except Exception:
            pass

    if operation == "stats":
        me = obj.data
        return {
            "name": obj.name,
            "vertices": len(me.vertices),
            "edges": len(me.edges),
            "polygons": len(me.polygons),
            "uv_layers": [u.name for u in me.uv_layers],
            "color_attributes": [c.name for c in me.color_attributes],
        }

    if operation == "uv_unwrap":
        method = params.get("method", "smart_project").lower()
        ov = _build_temp_override({"area_type": "VIEW_3D", "active_object": obj.name, "selected_objects": [obj.name]})
        with bpy.context.temp_override(**ov):
            bpy.context.view_layer.objects.active = obj
            obj.select_set(True)
            bpy.ops.object.mode_set(mode="EDIT")
            bpy.ops.mesh.select_all(action="SELECT")
            if method == "smart_project":
                bpy.ops.uv.smart_project(
                    angle_limit=float(params.get("angle_limit", math.radians(66.0))),
                    island_margin=float(params.get("island_margin", 0.02)),
                )
            elif method == "cube":
                bpy.ops.uv.cube_project()
            elif method == "cylinder":
                bpy.ops.uv.cylinder_project()
            elif method == "sphere":
                bpy.ops.uv.sphere_project()
            else:
                bpy.ops.uv.unwrap()
            bpy.ops.object.mode_set(mode="OBJECT")
        _tag_redraw_all()
        return {"name": obj.name, "operation": "uv_unwrap", "method": method}

    bm = bmesh.new()
    bm.from_mesh(obj.data)
    bm.verts.ensure_lookup_table()
    bm.edges.ensure_lookup_table()
    bm.faces.ensure_lookup_table()

    # Optional element selection filter
    face_indices = params.get("face_indices")
    edge_indices = params.get("edge_indices")
    vert_indices = params.get("vert_indices")

    sel_faces = [bm.faces[i] for i in face_indices] if face_indices is not None else list(bm.faces)
    sel_edges = [bm.edges[i] for i in edge_indices] if edge_indices is not None else list(bm.edges)
    sel_verts = [bm.verts[i] for i in vert_indices] if vert_indices is not None else list(bm.verts)

    if operation == "subdivide":
        bmesh.ops.subdivide_edges(
            bm,
            edges=sel_edges,
            cuts=int(params.get("cuts", 1)),
            smooth=float(params.get("smooth", 0.0)),
            use_grid_fill=bool(params.get("use_grid_fill", True)),
        )
    elif operation == "bevel":
        geom = sel_edges if params.get("affect", "EDGES").upper() == "EDGES" else sel_verts
        bmesh.ops.bevel(
            bm,
            geom=geom,
            offset=float(params.get("offset", 0.1)),
            segments=int(params.get("segments", 2)),
            affect=params.get("affect", "EDGES").upper(),
            clamp_overlap=bool(params.get("clamp_overlap", True)),
        )
    elif operation == "extrude_faces":
        res = bmesh.ops.extrude_face_region(bm, geom=sel_faces)
        verts_ex = [g for g in res["geom"] if isinstance(g, bmesh.types.BMVert)]
        if "translate" in params:
            bmesh.ops.translate(bm, verts=verts_ex, vec=Vector(params["translate"]))
        elif "along_normal" in params:
            dist = float(params["along_normal"])
            for v in verts_ex:
                v.co += v.normal * dist
    elif operation == "inset":
        bmesh.ops.inset_individual(
            bm,
            faces=sel_faces,
            thickness=float(params.get("thickness", 0.1)),
            depth=float(params.get("depth", 0.0)),
        )
    elif operation == "triangulate":
        bmesh.ops.triangulate(bm, faces=sel_faces)
    elif operation == "poke":
        bmesh.ops.poke(bm, faces=sel_faces, offset=float(params.get("offset", 0.0)))
    elif operation == "merge_by_distance":
        bmesh.ops.remove_doubles(bm, verts=sel_verts, dist=float(params.get("distance", 0.0001)))
    elif operation == "recalc_normals":
        bmesh.ops.recalc_face_normals(bm, faces=sel_faces)
    elif operation == "smooth":
        bmesh.ops.smooth_vert(
            bm,
            verts=sel_verts,
            factor=float(params.get("factor", 0.5)),
            use_axis_x=True,
            use_axis_y=True,
            use_axis_z=True,
        )
    elif operation == "transform_verts":
        mat = Matrix.Translation(Vector(params.get("translate", [0, 0, 0])))
        if "scale" in params:
            s = params["scale"]
            mat = mat @ Matrix.Diagonal((s[0], s[1], s[2], 1.0))
        bmesh.ops.transform(bm, matrix=mat, verts=sel_verts)
    elif operation == "solidify":
        bmesh.ops.solidify(bm, geom=sel_faces, thickness=float(params.get("thickness", 0.1)))
    elif operation == "bisect":
        bmesh.ops.bisect_plane(
            bm,
            geom=list(bm.verts) + list(bm.edges) + list(bm.faces),
            plane_co=Vector(params.get("plane_co", [0, 0, 0])),
            plane_no=Vector(params.get("plane_no", [0, 0, 1])),
            clear_inner=bool(params.get("clear_inner", False)),
            clear_outer=bool(params.get("clear_outer", False)),
        )
    else:
        bm.free()
        raise ValueError(f"Unsupported edit_mesh operation: {operation}")

    bm.to_mesh(obj.data)
    bm.free()
    obj.data.update()
    _tag_redraw_all()
    return {
        "name": obj.name,
        "operation": operation,
        "vertices": len(obj.data.vertices),
        "edges": len(obj.data.edges),
        "polygons": len(obj.data.polygons),
    }


def _tool_manage_modifiers(args: dict[str, Any]) -> dict[str, Any]:
    import bpy

    obj = bpy.data.objects[args["object"]]
    action = args["action"].lower()

    if action == "list":
        return {"object": obj.name, "modifiers": [{"name": m.name, "type": m.type} for m in obj.modifiers]}
    if action == "add":
        mod = obj.modifiers.new(name=args.get("name", args["type"]), type=args["type"].upper())
        for k, v in (args.get("properties") or {}).items():
            setattr(mod, k, _coerce_value(v, getattr(mod, k, None)))
        _tag_redraw_all()
        return {"object": obj.name, "added": mod.name, "type": mod.type}
    mod = obj.modifiers[args["name"]]
    if action == "update":
        for k, v in (args.get("properties") or {}).items():
            setattr(mod, k, _coerce_value(v, getattr(mod, k, None)))
    elif action == "remove":
        obj.modifiers.remove(mod)
    elif action == "apply":
        ov = _build_temp_override({"area_type": "VIEW_3D", "active_object": obj.name, "selected_objects": [obj.name]})
        with bpy.context.temp_override(**ov):
            bpy.context.view_layer.objects.active = obj
            bpy.ops.object.modifier_apply(modifier=mod.name)
    elif action == "move":
        ov = _build_temp_override({"area_type": "VIEW_3D", "active_object": obj.name})
        with bpy.context.temp_override(**ov):
            bpy.ops.object.modifier_move_to_index(modifier=mod.name, index=int(args["index"]))
    _tag_redraw_all()
    return {"object": obj.name, "modifiers": [{"name": m.name, "type": m.type} for m in obj.modifiers]}


def _tool_create_material(args: dict[str, Any]) -> dict[str, Any]:
    import bpy

    name = args["name"]
    mat = bpy.data.materials.get(name) or bpy.data.materials.new(name=name)
    mat.use_nodes = True
    nt = mat.node_tree
    bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None)
    if bsdf is None:
        nt.nodes.clear()
        bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
        out = nt.nodes.new("ShaderNodeOutputMaterial")
        nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])

    # Map convenient friendly keys + exact Principled BSDF socket names
    aliases = {
        "base_color": "Base Color",
        "metallic": "Metallic",
        "roughness": "Roughness",
        "ior": "IOR",
        "alpha": "Alpha",
        "emission_color": "Emission Color",
        "emission_strength": "Emission Strength",
        "transmission": "Transmission Weight",
        "coat": "Coat Weight",
        "coat_roughness": "Coat Roughness",
        "subsurface": "Subsurface Weight",
        "specular": "Specular IOR Level",
        "sheen": "Sheen Weight",
    }
    props = args.get("properties") or {}
    for k, v in props.items():
        sock_name = aliases.get(k, k)
        if sock_name in bsdf.inputs:
            sock = bsdf.inputs[sock_name]
            if isinstance(v, list):
                if len(v) == 3 and len(sock.default_value) == 4:
                    v = [v[0], v[1], v[2], 1.0]
                sock.default_value = tuple(float(x) for x in v)
            else:
                sock.default_value = float(v)

    if "image_texture" in args and args["image_texture"]:
        img = bpy.data.images.load(args["image_texture"], check_existing=True)
        tex = nt.nodes.new("ShaderNodeTexImage")
        tex.image = img
        tex.location = (-350, 300)
        nt.links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])

    for obj_name in args.get("assign_to", []):
        obj = bpy.data.objects[obj_name]
        if hasattr(obj.data, "materials"):
            if len(obj.data.materials) == 0:
                obj.data.materials.append(mat)
            else:
                slot = int(args.get("slot_index", 0))
                if slot < len(obj.data.materials):
                    obj.data.materials[slot] = mat
                else:
                    obj.data.materials.append(mat)

    _tag_redraw_all()
    return {"material": mat.name, "nodes": [n.name for n in nt.nodes]}


def _get_node_tree(spec: dict[str, Any]):
    import bpy

    target = spec["target"].lower()  # "material" | "world" | "compositor" | "geometry" | "node_group"
    name = spec.get("name")
    if target == "material":
        mat = bpy.data.materials.get(name) or bpy.data.materials.new(name=name)
        mat.use_nodes = True
        return mat.node_tree
    if target == "world":
        world = bpy.data.worlds.get(name) if name else bpy.context.scene.world
        if world is None:
            world = bpy.data.worlds.new(name or "World")
            bpy.context.scene.world = world
        world.use_nodes = True
        return world.node_tree
    if target == "compositor":
        scene = bpy.data.scenes[name] if name else bpy.context.scene
        if hasattr(scene, "compositing_node_group") and scene.compositing_node_group is not None:
            return scene.compositing_node_group
        if hasattr(scene, "use_nodes"):
            scene.use_nodes = True
        if getattr(scene, "node_tree", None) is not None:
            return scene.node_tree
        ng = bpy.data.node_groups.new(name or "Compositor", "CompositorNodeTree")
        if hasattr(scene, "compositing_node_group"):
            scene.compositing_node_group = ng
        return ng
    if target == "geometry":
        ng = bpy.data.node_groups.get(name) or bpy.data.node_groups.new(name or "GeometryNodes", "GeometryNodeTree")
        if "object" in spec:
            obj = bpy.data.objects[spec["object"]]
            mod = next((m for m in obj.modifiers if m.type == "NODES" and m.node_group == ng), None)
            if mod is None:
                mod = obj.modifiers.new(name=ng.name, type="NODES")
                mod.node_group = ng
        return ng
    if target == "node_group":
        tree_type = spec.get("tree_type", "GeometryNodeTree")
        return bpy.data.node_groups.get(name) or bpy.data.node_groups.new(name, tree_type)
    raise ValueError(f"Unsupported node tree target: {target}")


def _resolve_socket(sockets, key):
    if isinstance(key, int):
        return sockets[key]
    if key in sockets:
        return sockets[key]
    for s in sockets:
        if s.identifier == key or s.name == key:
            return s
    raise KeyError(f"Socket '{key}' not found in {[s.name for s in sockets]}")


def _tool_edit_node_tree(args: dict[str, Any]) -> dict[str, Any]:
    nt = _get_node_tree(args)

    if args.get("inspect_only"):
        return {
            "name": nt.name,
            "type": nt.bl_idname,
            "nodes": [
                {
                    "name": n.name,
                    "label": n.label,
                    "bl_idname": n.bl_idname,
                    "location": [round(n.location.x, 1), round(n.location.y, 1)],
                    "inputs": [
                        {
                            "name": s.name,
                            "type": s.type,
                            "default": _to_jsonable(getattr(s, "default_value", None), 1),
                            "linked": s.is_linked,
                        }
                        for s in n.inputs
                    ],
                    "outputs": [{"name": s.name, "type": s.type, "linked": s.is_linked} for s in n.outputs],
                }
                for n in nt.nodes
            ],
            "links": [
                {
                    "from_node": l.from_node.name,
                    "from_socket": l.from_socket.name,
                    "to_node": l.to_node.name,
                    "to_socket": l.to_socket.name,
                }
                for l in nt.links
            ],
        }

    if args.get("clear"):
        nt.nodes.clear()

    # Interface sockets (Geometry Nodes / Node Groups)
    for sock_spec in args.get("interface_sockets", []):
        if hasattr(nt, "interface"):
            nt.interface.new_socket(
                name=sock_spec["name"],
                in_out=sock_spec.get("in_out", "INPUT").upper(),
                socket_type=sock_spec["socket_type"],
            )

    for node_spec in args.get("add_nodes", []):
        node = nt.nodes.new(type=node_spec["bl_idname"])
        if "name" in node_spec:
            node.name = node_spec["name"]
        if "label" in node_spec:
            node.label = node_spec["label"]
        if "location" in node_spec:
            node.location = (float(node_spec["location"][0]), float(node_spec["location"][1]))
        for k, v in (node_spec.get("properties") or {}).items():
            setattr(node, k, _coerce_value(v, getattr(node, k, None)))
        for sk, sv in (node_spec.get("inputs") or {}).items():
            sock = _resolve_socket(node.inputs, sk)
            sock.default_value = _coerce_value(sv, getattr(sock, "default_value", None))

    for upd in args.get("update_nodes", []):
        node = nt.nodes[upd["name"]]
        if "location" in upd:
            node.location = (float(upd["location"][0]), float(upd["location"][1]))
        for k, v in (upd.get("properties") or {}).items():
            setattr(node, k, _coerce_value(v, getattr(node, k, None)))
        for sk, sv in (upd.get("inputs") or {}).items():
            sock = _resolve_socket(node.inputs, sk)
            sock.default_value = _coerce_value(sv, getattr(sock, "default_value", None))

    for rm_name in args.get("remove_nodes", []):
        if rm_name in nt.nodes:
            nt.nodes.remove(nt.nodes[rm_name])

    for link_spec in args.get("add_links", []):
        from_node = nt.nodes[link_spec["from_node"]]
        to_node = nt.nodes[link_spec["to_node"]]
        from_sock = _resolve_socket(from_node.outputs, link_spec["from_socket"])
        to_sock = _resolve_socket(to_node.inputs, link_spec["to_socket"])
        nt.links.new(from_sock, to_sock)

    for rm_link in args.get("remove_links", []):
        for l in list(nt.links):
            if (
                l.from_node.name == rm_link.get("from_node")
                and l.to_node.name == rm_link.get("to_node")
                and (not rm_link.get("to_socket") or l.to_socket.name == rm_link["to_socket"])
            ):
                nt.links.remove(l)

    _tag_redraw_all()
    return {"node_tree": nt.name, "node_count": len(nt.nodes), "link_count": len(nt.links)}


def _tool_setup_world(args: dict[str, Any]) -> dict[str, Any]:
    import bpy

    world = bpy.context.scene.world
    if world is None:
        world = bpy.data.worlds.new("World")
        bpy.context.scene.world = world
    world.use_nodes = True
    nt = world.node_tree
    nt.nodes.clear()

    out = nt.nodes.new("ShaderNodeOutputWorld")
    out.location = (300, 0)
    bg = nt.nodes.new("ShaderNodeBackground")
    bg.location = (0, 0)
    bg.inputs["Strength"].default_value = float(args.get("strength", 1.0))
    nt.links.new(bg.outputs["Background"], out.inputs["Surface"])

    mode = args.get("mode", "color").lower()
    if mode == "color":
        col = args.get("color", [0.05, 0.05, 0.05, 1.0])
        if len(col) == 3:
            col = [col[0], col[1], col[2], 1.0]
        bg.inputs["Color"].default_value = tuple(float(x) for x in col)
    elif mode == "sky":
        sky = nt.nodes.new("ShaderNodeTexSky")
        sky.location = (-300, 0)
        sky.sky_type = args.get("sky_type", "NISHITA")
        for k in ("sun_elevation", "sun_rotation", "sun_intensity", "air_density", "dust_density", "ozone_density"):
            if k in args and hasattr(sky, k):
                setattr(sky, k, float(args[k]))
        nt.links.new(sky.outputs["Color"], bg.inputs["Color"])
    elif mode == "hdri":
        env = nt.nodes.new("ShaderNodeTexEnvironment")
        env.location = (-300, 0)
        env.image = bpy.data.images.load(args["hdri_path"], check_existing=True)
        if "rotation_z" in args:
            tc = nt.nodes.new("ShaderNodeTexCoord")
            mp = nt.nodes.new("ShaderNodeMapping")
            tc.location = (-750, 0)
            mp.location = (-550, 0)
            mp.inputs["Rotation"].default_value[2] = float(args["rotation_z"])
            nt.links.new(tc.outputs["Generated"], mp.inputs["Vector"])
            nt.links.new(mp.outputs["Vector"], env.inputs["Vector"])
        nt.links.new(env.outputs["Color"], bg.inputs["Color"])

    _tag_redraw_all()
    return {"world": world.name, "mode": mode}


def _tool_animate(args: dict[str, Any]) -> dict[str, Any]:
    import bpy

    scene = bpy.context.scene
    if "frame_start" in args:
        scene.frame_start = int(args["frame_start"])
    if "frame_end" in args:
        scene.frame_end = int(args["frame_end"])
    if "fps" in args:
        scene.render.fps = int(args["fps"])
    if "frame_current" in args:
        scene.frame_set(int(args["frame_current"]))

    inserted = []
    for kf in args.get("keyframes", []):
        target_path = kf["target"]  # e.g. 'data.objects["Cube"]'
        data_path = kf["data_path"]  # e.g. 'location'
        frame = int(kf["frame"])
        target_obj = _resolve_path(target_path)
        if "value" in kf:
            val = _coerce_value(kf["value"], getattr(target_obj, data_path, None))
            setattr(target_obj, data_path, val)
        index = int(kf.get("index", -1))
        target_obj.keyframe_insert(data_path=data_path, frame=frame, index=index)
        inserted.append({"target": target_path, "data_path": data_path, "frame": frame})

        interp = kf.get("interpolation")
        if interp and getattr(target_obj, "animation_data", None) and target_obj.animation_data.action:
            action = target_obj.animation_data.action
            fcurves = getattr(action, "fcurves", None)
            if fcurves is None and hasattr(action, "layers"):
                # Blender 5.x layered action API
                fcurves = []
                for layer in action.layers:
                    for strip in layer.strips:
                        for cbag in getattr(strip, "channelbags", []):
                            fcurves.extend(cbag.fcurves)
            for fc in fcurves or []:
                if fc.data_path == data_path:
                    for kp in fc.keyframe_points:
                        if int(round(kp.co.x)) == frame:
                            kp.interpolation = interp.upper()

    if "play" in args:
        ov = _build_temp_override({"area_type": "VIEW_3D"})
        with bpy.context.temp_override(**ov):
            is_playing = bpy.context.screen.is_animation_playing
            if bool(args["play"]) != is_playing:
                bpy.ops.screen.animation_play()

    _tag_redraw_all()
    return {
        "frame_current": scene.frame_current,
        "frame_start": scene.frame_start,
        "frame_end": scene.frame_end,
        "fps": scene.render.fps,
        "keyframes_inserted": len(inserted),
    }


def _tool_rig_and_constrain(args: dict[str, Any]) -> dict[str, Any]:
    import bpy
    from mathutils import Euler, Vector

    action = args["action"].lower()
    if action == "create_armature":
        name = args.get("name", "Armature")
        arm_data = bpy.data.armatures.new(name)
        arm_obj = bpy.data.objects.new(name, arm_data)
        bpy.context.collection.objects.link(arm_obj)
        if "location" in args:
            arm_obj.location = Vector(args["location"])
        bpy.context.view_layer.objects.active = arm_obj
        arm_obj.select_set(True)

        ov = _build_temp_override({"area_type": "VIEW_3D", "active_object": arm_obj.name, "selected_objects": [arm_obj.name]})
        with bpy.context.temp_override(**ov):
            bpy.ops.object.mode_set(mode="EDIT")
            created = {}
            for b in args.get("bones", []):
                eb = arm_data.edit_bones.new(b["name"])
                eb.head = Vector(b["head"])
                eb.tail = Vector(b["tail"])
                if "roll" in b:
                    eb.roll = float(b["roll"])
                created[b["name"]] = eb
            for b in args.get("bones", []):
                if b.get("parent") and b["parent"] in created:
                    created[b["name"]].parent = created[b["parent"]]
                    created[b["name"]].use_connect = bool(b.get("connected", False))
            bpy.ops.object.mode_set(mode="OBJECT")
        _tag_redraw_all()
        return {"armature": arm_obj.name, "bones": [b.name for b in arm_data.bones]}

    if action == "pose_bone":
        arm_obj = bpy.data.objects[args["armature"]]
        pb = arm_obj.pose.bones[args["bone"]]
        if "location" in args:
            pb.location = Vector(args["location"])
        if "rotation_euler" in args:
            pb.rotation_mode = "XYZ"
            pb.rotation_euler = Euler(args["rotation_euler"])
        if "scale" in args:
            pb.scale = Vector(args["scale"])
        _tag_redraw_all()
        return {"armature": arm_obj.name, "bone": pb.name}

    if action == "add_constraint":
        obj = bpy.data.objects[args["object"]]
        owner = obj.pose.bones[args["bone"]] if args.get("bone") else obj
        con = owner.constraints.new(type=args["constraint_type"].upper())
        if "name" in args:
            con.name = args["name"]
        for k, v in (args.get("properties") or {}).items():
            setattr(con, k, _coerce_value(v, getattr(con, k, None)))
        _tag_redraw_all()
        return {"object": obj.name, "constraint": con.name, "type": con.type}

    if action == "bind_auto_weights":
        mesh_obj = bpy.data.objects[args["mesh"]]
        arm_obj = bpy.data.objects[args["armature"]]
        ov = _build_temp_override({
            "area_type": "VIEW_3D",
            "active_object": arm_obj.name,
            "selected_objects": [mesh_obj.name, arm_obj.name],
        })
        with bpy.context.temp_override(**ov):
            bpy.ops.object.select_all(action="DESELECT")
            mesh_obj.select_set(True)
            arm_obj.select_set(True)
            bpy.context.view_layer.objects.active = arm_obj
            bpy.ops.object.parent_set(type="ARMATURE_AUTO")
        _tag_redraw_all()
        return {"bound": mesh_obj.name, "armature": arm_obj.name}

    raise ValueError(f"Unsupported rig_and_constrain action: {action}")


def _tool_setup_physics(args: dict[str, Any]) -> dict[str, Any]:
    import bpy

    obj = bpy.data.objects[args["object"]]
    phys_type = args["physics_type"].upper()
    props = args.get("properties") or {}
    ov = _build_temp_override({"area_type": "VIEW_3D", "active_object": obj.name, "selected_objects": [obj.name]})

    with bpy.context.temp_override(**ov):
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)
        if phys_type == "RIGID_BODY":
            rb_type = props.pop("type", "ACTIVE").upper()
            bpy.ops.rigidbody.object_add(type=rb_type)
            for k, v in props.items():
                setattr(obj.rigid_body, k, _coerce_value(v, getattr(obj.rigid_body, k, None)))
        elif phys_type in ("CLOTH", "SOFT_BODY", "COLLISION", "FLUID"):
            mod = obj.modifiers.new(name=phys_type.title(), type=phys_type)
            settings = getattr(mod, "settings", None) or getattr(mod, "domain_settings", None) or mod
            for k, v in props.items():
                target = settings if hasattr(settings, k) else mod
                setattr(target, k, _coerce_value(v, getattr(target, k, None)))
        else:
            raise ValueError(f"Unsupported physics_type: {phys_type}")

    _tag_redraw_all()
    return {"object": obj.name, "physics_type": phys_type}


def _tool_sculpt_stroke(args: dict[str, Any]) -> dict[str, Any]:
    import bpy

    obj = bpy.data.objects[args["object"]]
    ov = _build_temp_override({"area_type": "VIEW_3D", "region_type": "WINDOW", "active_object": obj.name, "selected_objects": [obj.name]})

    with bpy.context.temp_override(**ov):
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)
        bpy.ops.object.mode_set(mode="SCULPT")

        if args.get("voxel_size"):
            obj.data.remesh_voxel_size = float(args["voxel_size"])
            bpy.ops.object.voxel_remesh()

        if args.get("strokes"):
            stroke_elems = []
            for idx, pt in enumerate(args["strokes"]):
                stroke_elems.append({
                    "name": f"pt_{idx}",
                    "location": tuple(float(c) for c in pt["location"]),
                    "mouse": tuple(float(c) for c in pt.get("mouse", [0.0, 0.0])),
                    "mouse_event": tuple(float(c) for c in pt.get("mouse", [0.0, 0.0])),
                    "pressure": float(pt.get("pressure", 1.0)),
                    "size": float(pt.get("size", 50.0)),
                    "is_start": idx == 0,
                    "time": float(pt.get("time", idx * 0.02)),
                })
            bpy.ops.sculpt.brush_stroke(
                stroke=stroke_elems,
                mode=args.get("stroke_mode", "NORMAL"),
            )

        if args.get("return_to_object_mode", False):
            bpy.ops.object.mode_set(mode="OBJECT")

    _tag_redraw_all()
    return {"object": obj.name, "vertices": len(obj.data.vertices)}


def _tool_grease_pencil(args: dict[str, Any]) -> dict[str, Any]:
    import bpy

    name = args.get("name", "GreasePencil")
    obj = bpy.data.objects.get(name)
    if obj is None:
        gp = bpy.data.grease_pencils.new(name)
        obj = bpy.data.objects.new(name, gp)
        bpy.context.collection.objects.link(obj)
    gp = obj.data
    layer_name = args.get("layer", "Lines")
    layer = gp.layers.get(layer_name) or gp.layers.new(layer_name, set_active=True)
    frame_num = int(args.get("frame", bpy.context.scene.frame_current))
    frame = next((f for f in layer.frames if f.frame_number == frame_num), None)
    if frame is None:
        frame = layer.frames.new(frame_num)

    drawing = frame.drawing
    strokes_spec = args.get("strokes", [])
    if strokes_spec:
        sizes = [len(s["points"]) for s in strokes_spec]
        start_idx = len(drawing.strokes)
        drawing.add_strokes(sizes)
        for i, s_spec in enumerate(strokes_spec):
            stroke = drawing.strokes[start_idx + i]
            stroke.cyclic = bool(s_spec.get("cyclic", False))
            for pi, pt in enumerate(s_spec["points"]):
                p = stroke.points[pi]
                p.position = tuple(float(c) for c in pt[:3])
                if len(pt) > 3:
                    p.radius = float(pt[3])
                elif "radius" in s_spec:
                    p.radius = float(s_spec["radius"])

    _tag_redraw_all()
    return {"object": obj.name, "layer": layer.name, "frame": frame_num, "total_strokes": len(drawing.strokes)}


def _tool_render(args: dict[str, Any]) -> dict[str, Any]:
    import bpy

    scene = bpy.context.scene
    if "engine" in args:
        scene.render.engine = args["engine"]
    if "resolution_x" in args:
        scene.render.resolution_x = int(args["resolution_x"])
    if "resolution_y" in args:
        scene.render.resolution_y = int(args["resolution_y"])
    if "resolution_percentage" in args:
        scene.render.resolution_percentage = int(args["resolution_percentage"])
    if "transparent" in args:
        scene.render.film_transparent = bool(args["transparent"])
    if "samples" in args:
        if scene.render.engine == "CYCLES":
            scene.cycles.samples = int(args["samples"])
        elif hasattr(scene, "eevee"):
            scene.eevee.taa_render_samples = int(args["samples"])
    if "use_denoising" in args and scene.render.engine == "CYCLES":
        scene.cycles.use_denoising = bool(args["use_denoising"])
    if "view_transform" in args:
        scene.view_settings.view_transform = args["view_transform"]
    if "exposure" in args:
        scene.view_settings.exposure = float(args["exposure"])

    if args.get("configure_only"):
        _tag_redraw_all()
        return {"configured": True, "engine": scene.render.engine}

    out_path = args.get("output_path")
    if not out_path:
        base_dir = ANDROID_BLENDER_DIR if os.path.isdir("/sdcard/Download") else tempfile.gettempdir()
        os.makedirs(base_dir, exist_ok=True)
        out_path = os.path.join(base_dir, f"mcp_render_{uuid.uuid4().hex[:8]}.png")

    scene.render.filepath = out_path
    scene.render.image_settings.file_format = args.get("file_format", "PNG")
    animation = bool(args.get("animation", False))

    t0 = time.monotonic()
    bpy.ops.render.render(write_still=not animation, animation=animation)
    elapsed = round(time.monotonic() - t0, 3)

    if args.get("return_image", True) and not animation and os.path.isfile(out_path):
        with open(out_path, "rb") as fp:
            raw = fp.read()
        return {
            "__mcp_image__": True,
            "mimeType": "image/png",
            "data": base64.b64encode(raw).decode("ascii"),
            "meta": {"output_path": out_path, "elapsed_sec": elapsed, "bytes": len(raw)},
        }
    return {"output_path": out_path, "elapsed_sec": elapsed, "animation": animation}


def _tool_file_ops(args: dict[str, Any]) -> dict[str, Any]:
    import bpy

    action = args["action"].lower()
    path = args.get("path", "")
    params = args.get("params") or {}

    if action == "new":
        bpy.ops.wm.read_homefile(use_empty=bool(params.get("use_empty", False)))
        return {"action": "new"}
    if action == "open":
        bpy.ops.wm.open_mainfile(filepath=path)
        return {"action": "open", "filepath": bpy.data.filepath}
    if action == "save":
        if path:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            bpy.ops.wm.save_as_mainfile(filepath=path)
        else:
            bpy.ops.wm.save_mainfile()
        return {"action": "save", "filepath": bpy.data.filepath}
    if action == "pack_all":
        bpy.ops.file.pack_all()
        return {"action": "pack_all"}
    if action == "import":
        fmt = args.get("format", os.path.splitext(path)[1].lstrip(".")).lower()
        if fmt in ("glb", "gltf"):
            bpy.ops.import_scene.gltf(filepath=path, **params)
        elif fmt == "obj":
            bpy.ops.wm.obj_import(filepath=path, **params)
        elif fmt == "stl":
            bpy.ops.wm.stl_import(filepath=path, **params)
        elif fmt == "ply":
            bpy.ops.wm.ply_import(filepath=path, **params)
        elif fmt in ("usd", "usda", "usdc", "usdz"):
            bpy.ops.wm.usd_import(filepath=path, **params)
        elif fmt == "fbx":
            bpy.ops.import_scene.fbx(filepath=path, **params)
        elif fmt == "abc":
            bpy.ops.wm.alembic_import(filepath=path, **params)
        elif fmt == "svg":
            bpy.ops.import_curve.svg(filepath=path, **params)
        else:
            raise ValueError(f"Unsupported import format: {fmt}")
        _tag_redraw_all()
        return {"action": "import", "format": fmt, "path": path}
    if action == "export":
        fmt = args.get("format", os.path.splitext(path)[1].lstrip(".")).lower()
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        if fmt in ("glb", "gltf"):
            bpy.ops.export_scene.gltf(filepath=path, **params)
        elif fmt == "obj":
            bpy.ops.wm.obj_export(filepath=path, **params)
        elif fmt == "stl":
            bpy.ops.wm.stl_export(filepath=path, **params)
        elif fmt == "ply":
            bpy.ops.wm.ply_export(filepath=path, **params)
        elif fmt in ("usd", "usda", "usdc", "usdz"):
            bpy.ops.wm.usd_export(filepath=path, **params)
        elif fmt == "fbx":
            bpy.ops.export_scene.fbx(filepath=path, **params)
        elif fmt == "abc":
            bpy.ops.wm.alembic_export(filepath=path, **params)
        else:
            raise ValueError(f"Unsupported export format: {fmt}")
        return {"action": "export", "format": fmt, "path": path}
    raise ValueError(f"Unsupported file_ops action: {action}")


def _tool_manage_addons(args: dict[str, Any]) -> dict[str, Any]:
    import bpy
    import addon_utils

    action = args.get("action", "list").lower()
    if action == "list":
        enabled = set(bpy.context.preferences.addons.keys())
        mods = []
        for m in addon_utils.modules():
            mods.append({
                "module": m.__name__,
                "name": m.bl_info.get("name", m.__name__),
                "enabled": m.__name__ in enabled,
            })
        return {"enabled_count": len(enabled), "addons": mods}
    mod_name = args["module"]
    if action == "enable":
        addon_utils.enable(mod_name, default_set=True, persistent=True)
    elif action == "disable":
        addon_utils.disable(mod_name, default_set=True)
    elif action == "install":
        bpy.ops.preferences.addon_install(filepath=args["filepath"], overwrite=True)
    return {"action": action, "module": mod_name}


def _tool_undo_redo(args: dict[str, Any]) -> dict[str, Any]:
    import bpy

    action = args["action"].lower()
    if action == "push":
        bpy.ops.ed.undo_push(message=args.get("message", "MCP Action"))
    elif action == "undo":
        bpy.ops.ed.undo()
    elif action == "redo":
        bpy.ops.ed.redo()
    else:
        raise ValueError(f"Unsupported undo_redo action: {action}")
    _tag_redraw_all()
    return {"action": action}


def _tool_android_diagnostics(args: dict[str, Any]) -> dict[str, Any]:
    import bpy

    if "set_tu_debug" in args:
        os.makedirs(ANDROID_BLENDER_DIR, exist_ok=True)
        val = str(args["set_tu_debug"]).strip()
        with open(os.path.join(ANDROID_BLENDER_DIR, "tu_debug.txt"), "w", encoding="utf-8") as fp:
            fp.write(val + "\n")
    if "set_turnip_enabled" in args:
        os.makedirs(ANDROID_BLENDER_DIR, exist_ok=True)
        with open(os.path.join(ANDROID_BLENDER_DIR, "turnip.txt"), "w", encoding="utf-8") as fp:
            fp.write("1\n" if args["set_turnip_enabled"] else "0\n")

    gpu_info: dict[str, Any] = {}
    try:
        import gpu
        gpu_info = {
            "backend": gpu.platform.backend_type_get(),
            "vendor": gpu.platform.vendor_get(),
            "renderer": gpu.platform.renderer_get(),
            "version": gpu.platform.version_get(),
            "device_type": gpu.platform.device_type_get(),
        }
    except Exception as e:
        gpu_info = {"error": str(e)}

    kgsl_model = None
    try:
        with open("/sys/class/kgsl/kgsl-3d0/gpu_model", "r", encoding="utf-8") as fp:
            kgsl_model = fp.read().strip()
    except OSError:
        pass

    log_tail = ""
    log_path = os.path.join(ANDROID_BLENDER_DIR, "blender-log.txt")
    if os.path.isfile(log_path):
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as fp:
                lines = fp.readlines()
            log_tail = "".join(lines[-int(args.get("log_lines", 60)):])
        except OSError:
            pass

    return {
        "android_api": sys.getandroidapilevel() if hasattr(sys, "getandroidapilevel") else None,
        "blender_version": bpy.app.version_string,
        "gpu": gpu_info,
        "kgsl_gpu_model": kgsl_model,
        "TU_DEBUG_env": os.environ.get("TU_DEBUG"),
        "mcp_server": get_server_status(),
        "blender_log_tail": log_tail,
    }


# ---------------------------------------------------------------------------
# Tool Registry & MCP Schemas
# ---------------------------------------------------------------------------

def _schema(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    s: dict[str, Any] = {"type": "object", "properties": props}
    if required:
        s["required"] = required
    return s


TOOLS: list[tuple[str, str, dict[str, Any], Any]] = [
    (
        "blender_exec_python",
        "UNLIMITED ACCESS: Execute arbitrary Python code directly inside Blender's main thread "
        "(full bpy, bmesh, mathutils, gpu, os, sys, add-ons). Assign `result = ...` to return structured data.",
        _schema({
            "code": {"type": "string", "description": "Python code to execute"},
            "persist": {"type": "boolean", "description": "Persist variables across calls (default true)"},
            "reset_namespace": {"type": "boolean", "description": "Clear persistent namespace before running"},
        }, ["code"]),
        _tool_exec_python,
    ),
    (
        "blender_eval",
        "Evaluate any Python expression in Blender's main thread and return its JSON value.",
        _schema({
            "expression": {"type": "string", "description": "Python expression"},
            "max_depth": {"type": "integer", "description": "Max JSON nesting depth (default 4)"},
        }, ["expression"]),
        _tool_eval,
    ),
    (
        "blender_call_operator",
        "Invoke ANY Blender operator `bpy.ops.<category>.<name>(**params)` with full context override support.",
        _schema({
            "operator": {"type": "string", "description": "Operator ID, e.g. 'mesh.primitive_cube_add' or 'render.render'"},
            "params": {"type": "object", "description": "Keyword arguments for the operator"},
            "execution_context": {"type": "string", "description": "e.g. EXEC_DEFAULT, INVOKE_DEFAULT"},
            "undo": {"type": "boolean", "description": "Push undo step"},
            "context_override": {
                "type": "object",
                "description": "Keys: area_type, region_type, window_index, area_index, scene, active_object, edit_object, selected_objects",
            },
        }, ["operator"]),
        _tool_call_operator,
    ),
    (
        "blender_search_api",
        "Search Blender's live operators, RNA types, or bpy.data collections to discover exact names and parameters.",
        _schema({
            "query": {"type": "string", "description": "Case-insensitive substring filter"},
            "scope": {"type": "string", "enum": ["operators", "types", "data", "all"]},
            "limit": {"type": "integer", "description": "Max matches (default 60)"},
        }),
        _tool_search_api,
    ),
    (
        "blender_get_value",
        "Read ANY value(s) anywhere in Blender by dotted/indexed RNA path (e.g. `scene.render.engine`, `data.objects[\"Cube\"].location`).",
        _schema({
            "path": {"type": "string", "description": "Single RNA path to read"},
            "paths": {"type": "array", "items": {"type": "string"}, "description": "Batch of RNA paths to read"},
            "max_depth": {"type": "integer"},
        }),
        _tool_get_value,
    ),
    (
        "blender_set_value",
        "Set ANY value(s) anywhere in Blender by RNA path. Supports datablock refs like `@obj:Cube`, `@mat:Gold`.",
        _schema({
            "path": {"type": "string", "description": "Single RNA path to write"},
            "value": {"description": "New value"},
            "values": {"type": "object", "description": "Batch dict of {path: value} assignments"},
        }),
        _tool_set_value,
    ),
    (
        "blender_inspect_rna",
        "Inspect all RNA properties, values, types, min/max ranges, and enum options on any Blender object/path.",
        _schema({
            "path": {"type": "string", "description": "RNA path to inspect, e.g. `scene.eevee` or `data.objects[\"Cube\"]`"},
            "filter": {"type": "string", "description": "Optional property name filter"},
            "limit": {"type": "integer"},
        }, ["path"]),
        _tool_inspect_rna,
    ),
    (
        "blender_get_ui_state",
        "Inspect Blender's full GUI state: windows, workspaces, screens, editors/areas, regions, active tool, mode, viewport settings, UI scale.",
        _schema({}),
        _tool_get_ui_state,
    ),
    (
        "blender_control_ui",
        "Control Blender's GUI: switch workspace, mode, active tool, change/split editors, toggle panels/sidebar/toolbar/fullscreen, change UI scale.",
        _schema({
            "window_index": {"type": "integer"},
            "workspace": {"type": "string"},
            "mode": {"type": "string"},
            "active_object": {"type": "string"},
            "active_tool": {"type": "string"},
            "set_area_type": {"type": "object", "description": "{area_index, type or ui_type}"},
            "split_area": {"type": "object", "description": "{area_index, direction: VERTICAL|HORIZONTAL, factor}"},
            "toggle_fullscreen": {"type": "boolean"},
            "hide_panels": {"type": "boolean"},
            "area_type": {"type": "string"},
            "ui_scale": {"type": "number"},
            "show_region_ui": {"type": "boolean"},
            "show_region_toolbar": {"type": "boolean"},
            "show_region_header": {"type": "boolean"},
            "show_region_tool_header": {"type": "boolean"},
            "show_region_asset_shelf": {"type": "boolean"},
            "show_gizmo": {"type": "boolean"},
        }),
        _tool_control_ui,
    ),
    (
        "blender_control_viewport",
        "Control the 3D viewport camera/orbit/distance/preset, shading mode (WIREFRAME/SOLID/MATERIAL/RENDERED), lighting, overlays, and framing.",
        _schema({
            "window_index": {"type": "integer"},
            "shading_type": {"type": "string", "enum": ["WIREFRAME", "SOLID", "MATERIAL", "RENDERED"]},
            "shading_light": {"type": "string", "enum": ["STUDIO", "MATCAP", "FLAT"]},
            "shading_color_type": {"type": "string"},
            "studio_light": {"type": "string"},
            "show_xray": {"type": "boolean"},
            "show_shadows": {"type": "boolean"},
            "show_cavity": {"type": "boolean"},
            "show_overlays": {"type": "boolean"},
            "show_floor": {"type": "boolean"},
            "show_wireframes": {"type": "boolean"},
            "lens": {"type": "number"},
            "clip_start": {"type": "number"},
            "clip_end": {"type": "number"},
            "view_perspective": {"type": "string", "enum": ["PERSP", "ORTHO", "CAMERA"]},
            "view_location": {"type": "array", "items": {"type": "number"}},
            "view_distance": {"type": "number"},
            "view_rotation_euler": {"type": "array", "items": {"type": "number"}},
            "camera_location": {"type": "array", "items": {"type": "number"}},
            "look_at": {"type": "array", "items": {"type": "number"}},
            "view_preset": {"type": "string", "enum": ["FRONT", "BACK", "LEFT", "RIGHT", "TOP", "BOTTOM", "CAMERA"]},
            "frame_all": {"type": "boolean"},
            "frame_selected": {"type": "boolean"},
        }),
        _tool_control_viewport,
    ),
    (
        "blender_capture_viewport",
        "Capture a live PNG screenshot of the 3D viewport or full Blender window and return it as an image.",
        _schema({
            "mode": {"type": "string", "enum": ["viewport", "window"]},
            "max_width": {"type": "integer", "description": "Max image width in px (default 1024)"},
            "output_path": {"type": "string", "description": "Optional path to keep PNG on disk"},
        }),
        _tool_capture_viewport,
    ),
    (
        "blender_send_ui_message",
        "Display a status message in Blender's UI status bar and trigger a full UI redraw.",
        _schema({"text": {"type": "string"}}),
        _tool_send_ui_message,
    ),
    (
        "blender_get_scene_info",
        "Get a complete snapshot of the active scene, objects, transforms, polycounts, materials, modifiers, collections, and render settings.",
        _schema({"include_mesh_stats": {"type": "boolean"}}),
        _tool_get_scene_info,
    ),
    (
        "blender_create_object",
        "Create any 3D object (CUBE, UV_SPHERE, ICO_SPHERE, CYLINDER, CONE, TORUS, PLANE, GRID, MONKEY, CIRCLE, EMPTY, CAMERA, LIGHT, TEXT, CURVE, ARMATURE, GPENCIL, METABALL).",
        _schema({
            "type": {"type": "string"},
            "name": {"type": "string"},
            "location": {"type": "array", "items": {"type": "number"}},
            "rotation": {"type": "array", "items": {"type": "number"}},
            "scale": {"type": "array", "items": {"type": "number"}},
            "parent": {"type": "string"},
            "collection": {"type": "string"},
            "smooth": {"type": "boolean"},
            "params": {"type": "object"},
        }, ["type"]),
        _tool_create_object,
    ),
    (
        "blender_modify_object",
        "Transform, rename, duplicate, delete, parent, shade smooth/flat, set origin, apply transforms, or toggle visibility of an object.",
        _schema({
            "name": {"type": "string"},
            "action": {"type": "string", "enum": ["update", "duplicate", "delete"]},
            "new_name": {"type": "string"},
            "linked": {"type": "boolean"},
            "location": {"type": "array", "items": {"type": "number"}},
            "rotation": {"type": "array", "items": {"type": "number"}},
            "scale": {"type": "array", "items": {"type": "number"}},
            "dimensions": {"type": "array", "items": {"type": "number"}},
            "parent": {"type": ["string", "null"]},
            "hide_viewport": {"type": "boolean"},
            "hide_render": {"type": "boolean"},
            "smooth": {"type": "boolean"},
            "select": {"type": "boolean"},
            "apply_transforms": {"type": "boolean"},
            "apply_location": {"type": "boolean"},
            "apply_rotation": {"type": "boolean"},
            "apply_scale": {"type": "boolean"},
            "origin": {"type": "string"},
        }, ["name"]),
        _tool_modify_object,
    ),
    (
        "blender_manage_collections",
        "Create, rename, delete, set visibility, or link/unlink objects in collections.",
        _schema({
            "action": {"type": "string", "enum": ["create", "delete", "link_object", "unlink_object", "rename", "visibility"]},
            "name": {"type": "string"},
            "parent": {"type": "string"},
            "object": {"type": "string"},
            "new_name": {"type": "string"},
            "hide_viewport": {"type": "boolean"},
            "hide_render": {"type": "boolean"},
        }, ["action", "name"]),
        _tool_manage_collections,
    ),
    (
        "blender_create_mesh_data",
        "Construct a custom 3D mesh directly from raw vertices, edges, faces, and optional UVs.",
        _schema({
            "name": {"type": "string"},
            "vertices": {"type": "array", "items": {"type": "array", "items": {"type": "number"}}},
            "edges": {"type": "array", "items": {"type": "array", "items": {"type": "integer"}}},
            "faces": {"type": "array", "items": {"type": "array", "items": {"type": "integer"}}},
            "uvs": {"type": "array", "items": {"type": "array", "items": {"type": "number"}}},
            "location": {"type": "array", "items": {"type": "number"}},
            "rotation": {"type": "array", "items": {"type": "number"}},
            "scale": {"type": "array", "items": {"type": "number"}},
            "smooth": {"type": "boolean"},
            "material": {"type": "string"},
        }, ["vertices"]),
        _tool_create_mesh_data,
    ),
    (
        "blender_edit_mesh",
        "Perform BMesh/mesh editing operations: stats, subdivide, bevel, extrude_faces, inset, triangulate, poke, merge_by_distance, recalc_normals, smooth, transform_verts, solidify, bisect, uv_unwrap.",
        _schema({
            "name": {"type": "string"},
            "operation": {"type": "string"},
            "params": {"type": "object"},
        }, ["name", "operation"]),
        _tool_edit_mesh,
    ),
    (
        "blender_manage_modifiers",
        "List, add, update, move, apply, or remove ANY modifier on an object.",
        _schema({
            "object": {"type": "string"},
            "action": {"type": "string", "enum": ["list", "add", "update", "remove", "apply", "move"]},
            "name": {"type": "string"},
            "type": {"type": "string"},
            "index": {"type": "integer"},
            "properties": {"type": "object"},
        }, ["object", "action"]),
        _tool_manage_modifiers,
    ),
    (
        "blender_create_material",
        "Create or update a PBR Principled BSDF material (with optional image texture) and assign it to objects.",
        _schema({
            "name": {"type": "string"},
            "properties": {"type": "object", "description": "e.g. base_color, metallic, roughness, emission_color, emission_strength, transmission, alpha, ior, coat"},
            "image_texture": {"type": "string"},
            "assign_to": {"type": "array", "items": {"type": "string"}},
            "slot_index": {"type": "integer"},
        }, ["name"]),
        _tool_create_material,
    ),
    (
        "blender_edit_node_tree",
        "Inspect or build/edit ANY node graph: Material Shaders, World Shaders, Geometry Nodes, Compositor, or Node Groups.",
        _schema({
            "target": {"type": "string", "enum": ["material", "world", "compositor", "geometry", "node_group"]},
            "name": {"type": "string"},
            "object": {"type": "string", "description": "For target='geometry', attach Geometry Nodes modifier to this object"},
            "tree_type": {"type": "string"},
            "inspect_only": {"type": "boolean"},
            "clear": {"type": "boolean"},
            "interface_sockets": {"type": "array", "items": {"type": "object"}},
            "add_nodes": {"type": "array", "items": {"type": "object"}},
            "update_nodes": {"type": "array", "items": {"type": "object"}},
            "remove_nodes": {"type": "array", "items": {"type": "string"}},
            "add_links": {"type": "array", "items": {"type": "object"}},
            "remove_links": {"type": "array", "items": {"type": "object"}},
        }, ["target"]),
        _tool_edit_node_tree,
    ),
    (
        "blender_setup_world",
        "Configure World environment lighting: solid color, physical Sky texture (Nishita/Preetham), or HDRI image.",
        _schema({
            "mode": {"type": "string", "enum": ["color", "sky", "hdri"]},
            "color": {"type": "array", "items": {"type": "number"}},
            "strength": {"type": "number"},
            "sky_type": {"type": "string"},
            "sun_elevation": {"type": "number"},
            "sun_rotation": {"type": "number"},
            "sun_intensity": {"type": "number"},
            "hdri_path": {"type": "string"},
            "rotation_z": {"type": "number"},
        }),
        _tool_setup_world,
    ),
    (
        "blender_animate",
        "Control timeline (frame, range, FPS, play/pause) and insert keyframes with interpolation on any property.",
        _schema({
            "frame_start": {"type": "integer"},
            "frame_end": {"type": "integer"},
            "frame_current": {"type": "integer"},
            "fps": {"type": "integer"},
            "play": {"type": "boolean"},
            "keyframes": {"type": "array", "items": {"type": "object", "description": "{target, data_path, frame, value, index, interpolation}"}},
        }),
        _tool_animate,
    ),
    (
        "blender_rig_and_constrain",
        "Create armatures/bones, pose bones, bind meshes with automatic weights, or add object/bone constraints.",
        _schema({
            "action": {"type": "string", "enum": ["create_armature", "pose_bone", "add_constraint", "bind_auto_weights"]},
            "name": {"type": "string"},
            "location": {"type": "array", "items": {"type": "number"}},
            "bones": {"type": "array", "items": {"type": "object"}},
            "armature": {"type": "string"},
            "mesh": {"type": "string"},
            "object": {"type": "string"},
            "bone": {"type": "string"},
            "rotation_euler": {"type": "array", "items": {"type": "number"}},
            "scale": {"type": "array", "items": {"type": "number"}},
            "constraint_type": {"type": "string"},
            "properties": {"type": "object"},
        }, ["action"]),
        _tool_rig_and_constrain,
    ),
    (
        "blender_setup_physics",
        "Add and configure Rigid Body, Cloth, Soft Body, Collision, or Fluid physics on an object.",
        _schema({
            "object": {"type": "string"},
            "physics_type": {"type": "string", "enum": ["RIGID_BODY", "CLOTH", "SOFT_BODY", "COLLISION", "FLUID"]},
            "properties": {"type": "object"},
        }, ["object", "physics_type"]),
        _tool_setup_physics,
    ),
    (
        "blender_sculpt_stroke",
        "Switch to Sculpt mode, optionally voxel-remesh, and execute brush strokes programmatically.",
        _schema({
            "object": {"type": "string"},
            "voxel_size": {"type": "number"},
            "strokes": {"type": "array", "items": {"type": "object"}},
            "stroke_mode": {"type": "string"},
            "return_to_object_mode": {"type": "boolean"},
        }, ["object"]),
        _tool_sculpt_stroke,
    ),
    (
        "blender_grease_pencil",
        "Create/edit Grease Pencil objects, layers, frames, and 3D strokes.",
        _schema({
            "name": {"type": "string"},
            "layer": {"type": "string"},
            "frame": {"type": "integer"},
            "strokes": {"type": "array", "items": {"type": "object"}},
        }),
        _tool_grease_pencil,
    ),
    (
        "blender_render",
        "Configure render engine (BLENDER_EEVEE, CYCLES, BLENDER_WORKBENCH), samples, resolution, color management, render still/animation, and return PNG image.",
        _schema({
            "engine": {"type": "string"},
            "resolution_x": {"type": "integer"},
            "resolution_y": {"type": "integer"},
            "resolution_percentage": {"type": "integer"},
            "samples": {"type": "integer"},
            "use_denoising": {"type": "boolean"},
            "transparent": {"type": "boolean"},
            "view_transform": {"type": "string"},
            "exposure": {"type": "number"},
            "output_path": {"type": "string"},
            "file_format": {"type": "string"},
            "animation": {"type": "boolean"},
            "configure_only": {"type": "boolean"},
            "return_image": {"type": "boolean"},
        }),
        _tool_render,
    ),
    (
        "blender_file_ops",
        "File management: new, open, save, pack_all, import/export (GLB/GLTF/OBJ/STL/PLY/USD/FBX/ABC/SVG).",
        _schema({
            "action": {"type": "string", "enum": ["new", "open", "save", "pack_all", "import", "export"]},
            "path": {"type": "string"},
            "format": {"type": "string"},
            "params": {"type": "object"},
        }, ["action"]),
        _tool_file_ops,
    ),
    (
        "blender_manage_addons",
        "List, enable, disable, or install Blender add-ons.",
        _schema({
            "action": {"type": "string", "enum": ["list", "enable", "disable", "install"]},
            "module": {"type": "string"},
            "filepath": {"type": "string"},
        }),
        _tool_manage_addons,
    ),
    (
        "blender_undo_redo",
        "Push an undo checkpoint, undo, or redo.",
        _schema({
            "action": {"type": "string", "enum": ["push", "undo", "redo"]},
            "message": {"type": "string"},
        }, ["action"]),
        _tool_undo_redo,
    ),
    (
        "blender_android_diagnostics",
        "Inspect Android GPU/Vulkan/Turnip runtime info, logs, and configure Turnip TU_DEBUG or driver toggle for next launch.",
        _schema({
            "log_lines": {"type": "integer"},
            "set_tu_debug": {"type": "string", "description": "Write /sdcard/Download/Blender/tu_debug.txt (e.g. 'auto', 'gmem', 'sysmem', 'nolrz')"},
            "set_turnip_enabled": {"type": "boolean", "description": "Write /sdcard/Download/Blender/turnip.txt (true/false)"},
        }),
        _tool_android_diagnostics,
    ),
]

TOOL_MAP = {name: fn for name, _, _, fn in TOOLS}

RESOURCES = [
    {
        "uri": "blender://scene/summary",
        "name": "Active Scene Summary",
        "description": "Live JSON snapshot of objects, materials, collections, and render settings",
        "mimeType": "application/json",
    },
    {
        "uri": "blender://ui/state",
        "name": "Blender GUI State",
        "description": "Live windows, workspaces, editors, active tool, mode, and viewport state",
        "mimeType": "application/json",
    },
    {
        "uri": "blender://gpu/diagnostics",
        "name": "Android Vulkan / Turnip Diagnostics",
        "description": "Live GPU driver, Vulkan backend, KGSL model, TU_DEBUG, and log tail",
        "mimeType": "application/json",
    },
]


# ---------------------------------------------------------------------------
# Main-Thread Execution Pump
# ---------------------------------------------------------------------------

class _MainThreadTask:
    __slots__ = ("fn", "args", "event", "result", "error")

    def __init__(self, fn, args: dict[str, Any]):
        self.fn = fn
        self.args = args
        self.event = threading.Event()
        self.result: Any = None
        self.error: str | None = None


_TASK_QUEUE: queue.Queue[_MainThreadTask] = queue.Queue()
_STATS = {"requests": 0, "errors": 0, "started_at": 0.0}
_SERVER: _MCPHTTPServer | None = None
_SERVER_THREAD: threading.Thread | None = None
_ACTIVE_CONFIG: dict[str, Any] = {}
_SSE_CLIENTS: dict[str, queue.Queue[str]] = {}
_SSE_LOCK = threading.Lock()


def _run_on_main_thread(fn, args: dict[str, Any], timeout: float = 120.0) -> Any:
    if threading.current_thread() is threading.main_thread():
        return fn(args)
    task = _MainThreadTask(fn, args)
    _TASK_QUEUE.put(task)
    if not task.event.wait(timeout=timeout):
        raise TimeoutError(f"Blender main thread did not respond within {timeout}s")
    if task.error is not None:
        raise RuntimeError(task.error)
    return task.result


_LAST_ACTIVITY = 0.0


def _pump_queue() -> float:
    global _LAST_ACTIVITY
    deadline = time.monotonic() + 0.05
    processed = False
    while time.monotonic() < deadline:
        try:
            task = _TASK_QUEUE.get_nowait()
        except queue.Empty:
            break
        processed = True
        try:
            task.result = task.fn(task.args)
        except Exception:
            task.error = traceback.format_exc()
        finally:
            task.event.set()
    now = time.monotonic()
    if processed:
        _LAST_ACTIVITY = now
        return 0.005
    # Stay ultra-responsive (10ms) for 5s after any MCP call, then relax to 50ms to save phone battery.
    return 0.01 if (now - _LAST_ACTIVITY) < 5.0 else 0.05


# ---------------------------------------------------------------------------
# MCP JSON-RPC 2.0 Dispatcher
# ---------------------------------------------------------------------------

def _handle_jsonrpc(req: dict[str, Any]) -> dict[str, Any] | None:
    _STATS["requests"] += 1
    req_id = req.get("id")
    method = req.get("method", "")
    params = req.get("params") or {}

    # Notifications have no id and require no JSON-RPC response body
    if req_id is None and method.startswith("notifications/"):
        return None

    def ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def err(code: int, message: str, data: Any = None) -> dict[str, Any]:
        _STATS["errors"] += 1
        e: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            e["data"] = data
        return {"jsonrpc": "2.0", "id": req_id, "error": e}

    try:
        if method == "initialize":
            client_proto = params.get("protocolVersion", PROTOCOL_VERSION)
            proto = client_proto if client_proto in SUPPORTED_PROTOCOLS else PROTOCOL_VERSION
            return ok({
                "protocolVersion": proto,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                    "prompts": {"listChanged": False},
                },
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": (
                    "Full unrestricted control over Blender. Use dedicated tools for structured "
                    "scene/mesh/material/node/GUI/viewport/render operations, or `blender_exec_python` "
                    "/ `blender_call_operator` / `blender_set_value` for unlimited access to any bpy API."
                ),
            })

        if method == "ping":
            return ok({})

        if method == "tools/list":
            return ok({
                "tools": [
                    {"name": name, "description": desc, "inputSchema": schema}
                    for name, desc, schema, _ in TOOLS
                ]
            })

        if method == "tools/call":
            tool_name = params.get("name", "")
            tool_args = params.get("arguments") or {}
            fn = TOOL_MAP.get(tool_name)
            if fn is None:
                return err(-32602, f"Unknown tool: {tool_name}")
            timeout = float(tool_args.get("timeout", 300.0 if tool_name == "blender_render" else 120.0))
            try:
                res = _run_on_main_thread(fn, tool_args, timeout=timeout)
                if isinstance(res, dict) and res.get("__mcp_image__"):
                    content = [
                        {"type": "image", "data": res["data"], "mimeType": res["mimeType"]},
                        {"type": "text", "text": json.dumps(res.get("meta", {}), indent=2)},
                    ]
                else:
                    content = [{"type": "text", "text": json.dumps(res, indent=2, default=str)}]
                return ok({"content": content, "isError": False})
            except Exception as exc:
                _STATS["errors"] += 1
                return ok({
                    "content": [{"type": "text", "text": f"Error in {tool_name}: {exc}"}],
                    "isError": True,
                })

        if method == "resources/list":
            return ok({"resources": RESOURCES})

        if method == "resources/read":
            uri = params.get("uri", "")
            if uri == "blender://scene/summary":
                data = _run_on_main_thread(_tool_get_scene_info, {})
            elif uri == "blender://ui/state":
                data = _run_on_main_thread(_tool_get_ui_state, {})
            elif uri == "blender://gpu/diagnostics":
                data = _run_on_main_thread(_tool_android_diagnostics, {})
            else:
                return err(-32602, f"Unknown resource URI: {uri}")
            return ok({
                "contents": [{
                    "uri": uri,
                    "mimeType": "application/json",
                    "text": json.dumps(data, indent=2, default=str),
                }]
            })

        if method == "prompts/list":
            return ok({"prompts": []})

        return err(-32601, f"Method not found: {method}")
    except Exception as exc:
        return err(-32603, f"Internal error: {exc}", traceback.format_exc())


# ---------------------------------------------------------------------------
# Threaded HTTP Server (MCP Streamable HTTP + Legacy SSE + Health)
# ---------------------------------------------------------------------------

class _MCPHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class _MCPHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        # Keep stdout/logcat clean during high-frequency AI calls.
        pass

    def _check_auth(self) -> bool:
        token = _ACTIVE_CONFIG.get("token") or ""
        if not token:
            return True
        auth = self.headers.get("Authorization", "")
        if auth == f"Bearer {token}":
            return True
        self._send_json(401, {"error": "Unauthorized"})
        return False

    def _send_cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, Accept, Mcp-Session-Id")
        self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id")

    def _send_json(self, status: int, payload: Any, extra_headers: dict[str, str] | None = None):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_DELETE(self):
        self.send_response(204)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/health", "/status"):
            self._send_json(200, get_server_status())
            return

        if not self._check_auth():
            return

        if parsed.path == "/sse":
            # Legacy MCP SSE transport
            session_id = uuid.uuid4().hex
            q: queue.Queue[str] = queue.Queue()
            with _SSE_LOCK:
                _SSE_CLIENTS[session_id] = q
            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            try:
                endpoint_ev = f"event: endpoint\ndata: /messages?session_id={session_id}\n\n"
                self.wfile.write(endpoint_ev.encode("utf-8"))
                self.wfile.flush()
                while _SERVER is not None:
                    try:
                        msg = q.get(timeout=15.0)
                        self.wfile.write(f"event: message\ndata: {msg}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except OSError:
                pass
            finally:
                with _SSE_LOCK:
                    _SSE_CLIENTS.pop(session_id, None)
            return

        if parsed.path == "/mcp":
            # Streamable HTTP SSE channel (optional server-initiated notifications)
            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            try:
                self.wfile.write(b": blender-android-mcp stream ready\n\n")
                self.wfile.flush()
                while _SERVER is not None:
                    time.sleep(15.0)
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
            except OSError:
                pass
            return

        self._send_json(404, {"error": f"Not found: {parsed.path}"})

    def do_POST(self):
        if not self._check_auth():
            return
        parsed = urllib.parse.urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception as exc:
            self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}})
            return

        # Legacy SSE message post
        if parsed.path == "/messages":
            qs = urllib.parse.parse_qs(parsed.query)
            sid = (qs.get("session_id") or [""])[0]
            resp = _handle_jsonrpc(body)
            with _SSE_LOCK:
                q = _SSE_CLIENTS.get(sid)
            if q is not None and resp is not None:
                q.put(json.dumps(resp))
            self._send_json(202, {"accepted": True})
            return

        # MCP Streamable HTTP (or raw /rpc)
        if parsed.path in ("/mcp", "/rpc", "/"):
            session_id = self.headers.get("Mcp-Session-Id") or uuid.uuid4().hex
            if isinstance(body, list):
                responses = [r for r in (_handle_jsonrpc(item) for item in body) if r is not None]
                if not responses:
                    self.send_response(202)
                    self._send_cors_headers()
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self._send_json(200, responses, {"Mcp-Session-Id": session_id})
                return

            resp = _handle_jsonrpc(body)
            if resp is None:
                self.send_response(202)
                self._send_cors_headers()
                self.send_header("Mcp-Session-Id", session_id)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send_json(200, resp, {"Mcp-Session-Id": session_id})
            return

        self._send_json(404, {"error": f"Not found: {parsed.path}"})


# ---------------------------------------------------------------------------
# Lifecycle API
# ---------------------------------------------------------------------------

def get_server_status() -> dict[str, Any]:
    return {
        "running": _SERVER is not None,
        "server": SERVER_NAME,
        "version": SERVER_VERSION,
        "protocol": PROTOCOL_VERSION,
        "host": _ACTIVE_CONFIG.get("host", "127.0.0.1"),
        "port": _ACTIVE_CONFIG.get("port", 8765),
        "endpoint": f"http://{_ACTIVE_CONFIG.get('host', '127.0.0.1')}:{_ACTIVE_CONFIG.get('port', 8765)}/mcp",
        "tool_count": len(TOOLS),
        "requests": _STATS["requests"],
        "errors": _STATS["errors"],
        "uptime_sec": round(time.time() - _STATS["started_at"], 1) if _SERVER is not None else 0.0,
    }


def _ensure_timer_registered():
    try:
        import bpy
        if not bpy.app.timers.is_registered(_pump_queue):
            bpy.app.timers.register(_pump_queue, first_interval=0.015, persistent=True)
    except Exception:
        pass


def start_server(host: str | None = None, port: int | None = None) -> dict[str, Any]:
    global _SERVER, _SERVER_THREAD, _ACTIVE_CONFIG
    if _SERVER is not None:
        return get_server_status()

    cfg = _load_config()
    if host is not None:
        cfg["host"] = host
    if port is not None:
        cfg["port"] = int(port)
    _ACTIVE_CONFIG = cfg

    _ensure_timer_registered()
    _SERVER = _MCPHTTPServer((cfg["host"], int(cfg["port"])), _MCPHandler)
    _STATS["started_at"] = time.time()
    _SERVER_THREAD = threading.Thread(target=_SERVER.serve_forever, name="BlenderMCPServer", daemon=True)
    _SERVER_THREAD.start()
    print(f"[blender-mcp] Listening on http://{cfg['host']}:{cfg['port']}/mcp ({len(TOOLS)} tools)")
    return get_server_status()


def stop_server() -> dict[str, Any]:
    global _SERVER, _SERVER_THREAD
    if _SERVER is not None:
        srv = _SERVER
        _SERVER = None
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass
        _SERVER_THREAD = None
        print("[blender-mcp] Stopped")
    return get_server_status()


# ---------------------------------------------------------------------------
# Blender UI Panel & Operators (3D Viewport N-Panel -> "AI MCP")
# ---------------------------------------------------------------------------

_BLENDER_CLASSES = []


def _define_blender_ui():
    import bpy

    if _BLENDER_CLASSES:
        return

    class WM_OT_mcp_start(bpy.types.Operator):
        bl_idname = "wm.mcp_server_start"
        bl_label = "Start MCP Server"
        bl_description = "Start the embedded full-access Blender MCP server"

        def execute(self, context):
            try:
                st = start_server()
                self.report({"INFO"}, f"MCP Server running at {st['endpoint']}")
            except Exception as exc:
                self.report({"ERROR"}, f"Failed to start MCP: {exc}")
            return {"FINISHED"}

    class WM_OT_mcp_stop(bpy.types.Operator):
        bl_idname = "wm.mcp_server_stop"
        bl_label = "Stop MCP Server"
        bl_description = "Stop the embedded Blender MCP server"

        def execute(self, context):
            stop_server()
            self.report({"INFO"}, "MCP Server stopped")
            return {"FINISHED"}

    class WM_OT_mcp_toggle_lan(bpy.types.Operator):
        bl_idname = "wm.mcp_server_toggle_lan"
        bl_label = "Toggle LAN Access (0.0.0.0)"
        bl_description = "Switch MCP binding between localhost (127.0.0.1) and all interfaces (0.0.0.0)"

        def execute(self, context):
            cfg = _load_config()
            cfg["host"] = "0.0.0.0" if cfg.get("host", "127.0.0.1") == "127.0.0.1" else "127.0.0.1"
            _save_config(cfg)
            was_running = _SERVER is not None
            if was_running:
                stop_server()
                start_server(host=cfg["host"], port=cfg["port"])
            self.report({"INFO"}, f"MCP host set to {cfg['host']}:{cfg['port']}")
            return {"FINISHED"}

    class VIEW3D_PT_android_mcp(bpy.types.Panel):
        bl_label = "AI MCP Server"
        bl_idname = "VIEW3D_PT_android_mcp"
        bl_space_type = "VIEW_3D"
        bl_region_type = "UI"
        bl_category = "AI MCP"

        def draw(self, context):
            layout = self.layout
            st = get_server_status()
            col = layout.column(align=True)
            col.label(text=f"Status: {'RUNNING' if st['running'] else 'STOPPED'}")
            col.label(text=f"URL: {st['endpoint']}")
            col.label(text=f"Tools: {st['tool_count']} | Calls: {st['requests']}")
            row = layout.row(align=True)
            if st["running"]:
                row.operator("wm.mcp_server_stop", text="Stop", icon="PAUSE")
            else:
                row.operator("wm.mcp_server_start", text="Start", icon="PLAY")
            layout.operator(
                "wm.mcp_server_toggle_lan",
                text="Switch to Localhost" if st["host"] == "0.0.0.0" else "Allow LAN (0.0.0.0)",
                icon="WORLD",
            )

    _BLENDER_CLASSES.extend([
        WM_OT_mcp_start,
        WM_OT_mcp_stop,
        WM_OT_mcp_toggle_lan,
        VIEW3D_PT_android_mcp,
    ])


def _on_load_post(_dummy):
    _ensure_timer_registered()


def register():
    import bpy
    from bpy.app.handlers import persistent

    _define_blender_ui()
    for cls in _BLENDER_CLASSES:
        try:
            bpy.utils.register_class(cls)
        except ValueError:
            pass

    handler = persistent(_on_load_post)
    if _on_load_post not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(handler)

    cfg = _load_config()
    if cfg.get("autostart", True):
        try:
            start_server()
        except Exception as exc:
            print(f"[blender-mcp] Autostart warning: {exc}")


def unregister():
    import bpy

    stop_server()
    try:
        if bpy.app.timers.is_registered(_pump_queue):
            bpy.app.timers.unregister(_pump_queue)
    except Exception:
        pass
    try:
        if _on_load_post in bpy.app.handlers.load_post:
            bpy.app.handlers.load_post.remove(_on_load_post)
    except Exception:
        pass
    for cls in reversed(_BLENDER_CLASSES):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass
