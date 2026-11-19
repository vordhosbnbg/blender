# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""Named camera capture, lighting, annotation coordinates and source preservation."""

import tempfile

import bpy
from mathutils import Vector

from bl_agent import artifacts, runtime

scene = bpy.context.scene
layer = bpy.context.view_layer
artist_camera = scene.camera
camera = artist_camera.copy()
camera.data = artist_camera.data.copy()
scene.collection.objects.link(camera)
camera.location, camera.rotation_euler = (0, 0, 8), (0, 0, 0)
camera.data.type, camera.data.ortho_scale = 'ORTHO', 7
artist_camera.location = (20, 0, 8)
artist_camera.rotation_euler = (0, 0, 0)
cube = scene.objects['Cube']
material = bpy.data.materials.new('Green lamp')
material.use_nodes = True
emission = material.node_tree.nodes.new('ShaderNodeEmission')
emission.inputs['Color'].default_value = (0, 1, 0, 1)
output = material.node_tree.nodes.get('Material Output')
material.node_tree.links.new(emission.outputs['Emission'], output.inputs['Surface'])
cube.data.materials.clear()
cube.data.materials.append(material)
scene.view_settings.view_transform = 'Standard'
scene.render.engine = 'CYCLES'
scene.cycles.samples, scene.cycles.use_denoising = 1, False
scene.render.resolution_x, scene.render.resolution_y, scene.render.resolution_percentage = 320, 160, 75
scene.render.filepath = '//artists-render.png'
scene.timeline_markers.new('Artist camera cut', frame=1).camera = artist_camera
background = scene.world.node_tree.nodes.get('Background')
background.inputs['Color'].default_value = (1, .005, .001, 1)
selector = {'scene': scene.name, 'view_layer': layer.name}

with tempfile.TemporaryDirectory() as workspace:
    bpy.ops.wm.save_as_mainfile(filepath=workspace + "/artist.blend")
    assert not bpy.data.is_dirty
    bpy.agent_bridge.start(workspace=workspace)
    try:
        def capture(key, parameters):
            inspected = bpy.agent_bridge.inspect({'context': selector, 'fingerprint': True})
            request = {'operation': 'capture.render', 'operation_key': key, 'execution_mode': 'live',
                       'context': selector, 'session_id': inspected['session_id'], 'scene_epoch': inspected['scene_epoch'],
                       'expected_revision': inspected['revision'], 'expected_fingerprint': inspected['fingerprint'],
                       'parameters': parameters}
            accepted = bpy.agent_bridge.request('job.submit', request)
            bpy.agent_bridge.poll()
            return bpy.agent_bridge.request('job.status', {'job_id': accepted['job_id']})

        def source_state():
            return (list(bpy.data.scenes), list(bpy.data.objects), list(bpy.data.collections),
                    layer.objects.active, bpy.context.window.scene, bpy.data.filepath, bpy.data.is_dirty)

        before = source_state()
        job = capture('named', {'source': 'camera', 'camera': camera.name, 'resolution': 128})
        assert job['state'] == 'succeeded', job
        record, = job['outcome']['result']['artifacts']
        meta = record['metadata']
        assert (meta['width'], meta['height'], meta['camera']) == (128, 64, camera.name)
        point = runtime._dispatch('capture.pick', {
            'artifact_id': record['artifact_id'], 'x': 63, 'y': 31, 'intersect_scene': True})
        assert point['scene_hit']['object'] == 'Cube' and abs(point['scene_hit']['position'][2] - 1) < .001
        ray = point['world_ray']
        assert Vector(ray['direction']).dot(Vector((0, 0, -1))) > .9999
        assert -.04 < ray['origin'][0] < 0 and 0 < ray['origin'][1] < .04, ray
        assert before == source_state(), (before, source_state())
        assert bpy.context.scene == scene and scene.camera == artist_camera
        assert scene.timeline_markers[0].camera == artist_camera
        assert scene.render.filepath == '//artists-render.png' and scene.render.resolution_percentage == 75
        assert (scene.render.resolution_x, scene.render.resolution_y) == (320, 160)
        image = bpy.data.images.load(str(artifacts.path_for(record['artifact_id'])), check_existing=False)
        try:
            assert tuple(image.size) == (128, 64)
            red, green, blue = image.pixels[0:3]
            assert red > 5 * max(green, blue), (red, green, blue)
            offset = (32 * 128 + 64) * image.channels
            red, green, blue = image.pixels[offset:offset + 3]
            assert green > 5 * max(red, blue), (red, green, blue)
        finally:
            bpy.data.images.remove(image)
        scene.frame_set(2)
        try:
            runtime._dispatch('capture.pick', {'artifact_id': record['artifact_id'], 'x': 63, 'y': 31,
                                               'intersect_scene': True})
        except runtime.OperationError as exc:
            assert exc.kind == 'REVISION_CONFLICT'
        else:
            raise AssertionError('Captured ray intersected a different frame')
        offline = capture('viewport', {'source': 'viewport'})
        assert offline['state'] == 'failed' and 'visible 3D region' in str(offline['outcome']), offline
    finally:
        bpy.agent_bridge.stop()
print('AGENT_SCENE_CAMERA_OK')
