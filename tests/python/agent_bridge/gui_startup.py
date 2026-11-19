# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""Normal GUI startup fixture: the service must already be running before this script."""

import json
from pathlib import Path
import sys

import bpy

directory = Path(sys.argv[sys.argv.index('--') + 1])
status = bpy.agent_bridge.status()
assert status['running'], 'Default GUI startup did not start the bridge'
addons = sorted(bpy.context.preferences.addons.keys())
status.update({'scene': bpy.context.scene.name, 'view_layer': bpy.context.view_layer.name,
               'enabled_addons': addons, 'panel_registered': hasattr(bpy.types, 'VIEW3D_PT_agent_bridge')})
(directory / 'ready.json').write_text(json.dumps(status))


def finish():
    if not (directory / 'quit').exists():
        return .02
    from bpy_extras.view3d_utils import region_2d_to_vector_3d
    from bl_agent.scene_capture import _regions
    try:
        assert addons == sorted(bpy.context.preferences.addons.keys())
        target = (directory / 'quit').read_text()
        key, window, area, region = next(item for item in _regions(
            bpy.context.scene, bpy.context.view_layer, status['session_id']) if item[0] == target)
        with bpy.context.temp_override(window=window, area=area, region=region):
            direction = region_2d_to_vector_3d(region, bpy.context.region_data, (.5, region.height - .5))
        (directory / 'viewport-ray.json').write_text(json.dumps(list(direction)))
    finally:
        bpy.ops.wm.quit_blender()
    return None


bpy.app.timers.register(finish, first_interval=.02)
