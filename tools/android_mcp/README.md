# Blender Android Full-Access MCP Server

The Blender Android APK bundles an embedded Model Context Protocol (MCP) server in
`scripts/startup/bl_android_mcp.py` that starts automatically when Blender launches.

## Endpoints (running inside Blender)
- **Streamable HTTP MCP**: `http://127.0.0.1:8765/mcp`
- **Legacy SSE MCP**: `http://127.0.0.1:8765/sse`
- **Health / Status**: `http://127.0.0.1:8765/health`

## Connect from Termux / Antigravity CLI (on the same phone!)
Add to your MCP configuration (`mcp_config.json`):

```json
{
  "mcpServers": {
    "blender-android": {
      "command": "python3",
      "args": ["/data/data/com.termux/files/home/blender-android/tools/android_mcp/blender_mcp_bridge.py"]
    }
  }
}
```

Or connect directly via Streamable HTTP MCP to `http://127.0.0.1:8765/mcp`.

## Connect from a PC via ADB or LAN
- **Via ADB USB/Wireless**: `adb forward tcp:8765 tcp:8765` then connect to `http://127.0.0.1:8765/mcp`.
- **Via LAN Wi-Fi**: Open the **N-Panel -> AI MCP** tab inside Blender and tap **Allow LAN (0.0.0.0)**, then connect to `http://<phone-ip>:8765/mcp`.

## Capabilities (32 Full-Access Tools + 3 Live Resources)
- **Unlimited Python & Operators**: `blender_exec_python`, `blender_eval`, `blender_call_operator`, `blender_search_api`
- **Unlimited Values & RNA**: `blender_get_value`, `blender_set_value`, `blender_inspect_rna`
- **Full GUI & Viewport**: `blender_get_ui_state`, `blender_control_ui`, `blender_control_viewport`, `blender_capture_viewport`, `blender_send_ui_message`
- **Scene, Modeling & BMesh**: `blender_get_scene_info`, `blender_create_object`, `blender_modify_object`, `blender_manage_collections`, `blender_create_mesh_data`, `blender_edit_mesh`, `blender_manage_modifiers`
- **Materials, Nodes & World**: `blender_create_material`, `blender_edit_node_tree` (Shader/World/Geometry/Compositor), `blender_setup_world`
- **Animation, Rigging, Physics, Sculpt, Grease Pencil**: `blender_animate`, `blender_rig_and_constrain`, `blender_setup_physics`, `blender_sculpt_stroke`, `blender_grease_pencil`
- **Rendering, Files, Add-ons, Undo & Android/Turnip Tuning**: `blender_render`, `blender_file_ops`, `blender_manage_addons`, `blender_undo_redo`, `blender_android_diagnostics`
