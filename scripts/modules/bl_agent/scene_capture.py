# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""Capture real editor pixels or a lit scene camera without replacing the artist's view."""

import hashlib

import bpy
from mathutils import Matrix, Vector
from . import artifacts


def _regions(scene, layer, session_id):
    if bpy.app.background:
        return
    for window in bpy.context.window_manager.windows:
        if window.scene != scene or window.view_layer != layer:
            continue
        for area in window.screen.areas:
            if area.type != 'VIEW_3D':
                continue
            for region in area.regions:
                if region.type != 'WINDOW' or min(region.width, region.height) <= 1:
                    continue
                identity = (session_id, window.as_pointer(), area.as_pointer(), region.as_pointer())
                handle = hashlib.sha256(repr(identity).encode()).hexdigest()[:24]
                yield handle, window, area, region


def viewports(scene, layer, session_id):
    return [{'viewport': key, 'screen': w.screen.name, 'area_xy': [a.x, a.y],
             'region_xy': [r.x, r.y], 'width': r.width, 'height': r.height}
            for key, w, a, r in _regions(scene, layer, session_id)]


def _check_budget(job_id, width, height):
    artifacts.admit(job_id)
    required = width * height * 4 + 65536
    if (required > artifacts._store.policy['file_bytes'] or
            artifacts.check(job_id) + required > artifacts._store.jobs[job_id]['budget']):
        from .storage import StoreError
        raise StoreError('RESOURCE_LIMIT', 'Image exceeds capture storage budget')


def _matrices(view, projection):
    return {'view_matrix': [list(row) for row in view],
            'projection_matrix': [list(row) for row in projection],
            'view_projection_matrix': [list(row) for row in projection @ view]}


def _viewport(context, params, provenance):
    import imbuf
    views = list(_regions(context.scene, context.view_layer, provenance['session_id']))
    if 'viewport' in params:
        views = [entry for entry in views if entry[0] == params['viewport']]
    if len(views) != 1:
        raise ValueError('Select one visible 3D region using scene.inspect with include_viewports')
    handle, win, area, region = views[0]
    _check_budget(context.job_id, area.width, area.height)
    path = artifacts.output_path(context.job_id, 'viewport.png')
    with bpy.context.temp_override(window=win, area=area, region=region):
        if bpy.ops.screen.screenshot_area(filepath=str(path)) != {'FINISHED'}:
            raise RuntimeError('Could not capture the viewport framebuffer')
        rv = bpy.context.region_data
        metadata = _matrices(rv.view_matrix, rv.window_matrix)
        metadata.update(viewport=handle, perspective=rv.view_perspective)
        # screenshot_area includes editor headers. The matrices describe the WINDOW
        # region alone, including in quad view. ImBuf crop uses inclusive bottom-left bounds.
        buf = imbuf.load(str(path))
        try:
            if tuple(buf.size) != (area.width, area.height):
                raise ValueError('Framebuffer and editor dimensions differ')
            x, y = region.x - area.x, region.y - area.y
            buf.crop((x, y), (x + region.width - 1, y + region.height - 1))
            imbuf.write(buf, filepath=str(path))
        finally:
            buf.free()
    return path, dict(metadata, width=region.width, height=region.height)


def _camera(context, params):
    source = context.scene
    name = params.get('camera')
    camera = source.objects.get(name) if isinstance(name, str) else None
    if camera is None or camera.type != 'CAMERA' or camera.data.type not in {'ORTHO', 'PERSP'}:
        raise ValueError('Select an orthographic or perspective camera in the requested scene')
    r = source.render
    size = params.get('resolution', 1024)
    if type(size) is not int or not 64 <= size <= 4096:
        raise ValueError('Camera resolution is the longest dimension in pixels (64 to 4096)')
    factor = size / max(r.resolution_x, r.resolution_y)
    width, height = max(4, round(r.resolution_x * factor)), max(4, round(r.resolution_y * factor))
    _check_budget(context.job_id, width, height)
    path = artifacts.output_path(context.job_id, 'camera.png')
    # A linked scene copy keeps real lights, world, materials, animation and layer visibility.
    # Only the copy's camera, output and render settings change. External file outputs
    # from the scene compositor and sequencer are outside a camera capture.
    scene = source.copy()
    try:
        scene["_agent_capture"] = True
        scene.camera = camera
        scene.timeline_markers.clear()
        render = scene.render
        render.resolution_x, render.resolution_y, render.resolution_percentage = width, height, 100
        render.use_border = render.use_multiview = render.use_sequencer = render.use_compositing = False
        render.use_render_cache = False
        render.image_settings.file_format = 'PNG'
        render.image_settings.color_mode = 'RGBA'
        render.image_settings.color_depth = '8'
        render.filepath = str(path)
        layer = scene.view_layers[context.view_layer.name]
        with bpy.context.temp_override(scene=source, view_layer=context.view_layer):
            graph = bpy.context.evaluated_depsgraph_get()
        evaluated = camera.evaluated_get(graph)
        if evaluated.data.type not in {'ORTHO', 'PERSP'}:
            raise ValueError('Evaluated camera has a non-linear projection')
        view = evaluated.matrix_world.normalized().inverted()
        projection = evaluated.calc_matrix_camera(graph, x=width, y=height,
                                                  scale_x=render.pixel_aspect_x, scale_y=render.pixel_aspect_y)
        metadata = _matrices(view, projection)
        metadata.update(camera=camera.name, perspective=evaluated.data.type, width=width, height=height,
                        pixel_aspect=[render.pixel_aspect_x, render.pixel_aspect_y])
        if bpy.ops.render.render(scene=scene.name, layer=layer.name, write_still=True) != {'FINISHED'}:
            raise RuntimeError('Camera render did not finish')
    finally:
        bpy.data.scenes.remove(scene)
    return path, metadata


def render(context, params, provenance):
    if 'session_id' not in provenance:
        raise ValueError('Artist viewport and scene camera captures require a live session')
    source = params['source']
    options = {'viewport': {'source', 'viewport'}, 'camera': {'source', 'camera', 'resolution'}}
    if not isinstance(source, str) or source not in options or params.keys() - options[source]:
        raise ValueError('Unsupported source or options for scene capture')
    if source == 'viewport':
        path, metadata = _viewport(context, params, provenance)
    else:
        path, metadata = _camera(context, params)
    from . import runtime
    context.view_layer.update()
    runtime._sync()
    # Rendering a temporary scene can invalidate Blender's depsgraph for shared objects.
    # Retain the post-render revision only after checking the source geometry again.
    if (runtime._revision == provenance['revision'] or
            runtime._fingerprint(context.scene.objects) == provenance.get('fingerprint')):
        metadata['pick_revision'] = runtime._revision
    metadata.update(provenance, role='scene_view', view=source, source=source, subframe=context.scene.frame_subframe,
                    scene=context.scene.name,
                    view_layer=context.view_layer.name, pixel_origin='top_left')
    return [artifacts.register(context.job_id, path, 'image/png', metadata)]


def pixel_ray(metadata, x, y):
    width, height = metadata['width'], metadata['height']
    if type(x) is not int or type(y) is not int or not (0 <= x < width and 0 <= y < height):
        raise ValueError('Expected integer pixels inside the captured image')
    u, v = 2 * (x + 0.5) / width - 1, 1 - 2 * (y + 0.5) / height
    inv = Matrix(metadata['view_projection_matrix']).inverted()
    near, far = (inv @ Vector((u, v, z, 1)) for z in (-1, 1))
    near = near.xyz / near.w
    # Infinite far planes produce a direction (homogeneous w = 0).
    direction = (far.xyz - near * far.w).normalized()
    distance = (far.xyz / far.w - near).length if far.w > 0 else None
    return {'pixel': [x, y], 'world_ray': {'origin': list(near), 'direction': list(direction),
                                           'clip_distance': distance},
            'provenance': {k: metadata[k] for k in ('session_id', 'scene_epoch', 'revision', 'frame', 'source')}}


def scene_hit(metadata, ray):
    """Intersect the retained ray with the matching live view layer, within its clip range."""
    from . import runtime
    scene = bpy.data.scenes.get(metadata['scene'])
    layer = scene.view_layers.get(metadata['view_layer']) if scene else None
    if layer is not None:
        layer.update()
    runtime._sync()
    if (layer is None or metadata['session_id'] != runtime._info()['session_id'] or
            metadata['scene_epoch'] != runtime._epoch or metadata.get('pick_revision') != runtime._revision or
            metadata['frame'] != scene.frame_current or metadata['subframe'] != scene.frame_subframe):
        raise runtime.OperationError('REVISION_CONFLICT', 'The scene changed after this capture. Capture a new view.')
    with bpy.context.temp_override(scene=scene, view_layer=layer):
        graph = bpy.context.evaluated_depsgraph_get()
        distance = ray['clip_distance']
        hit, position, normal, face, obj, _ = scene.ray_cast(
            graph, ray['origin'], ray['direction'], **({'distance': distance} if distance is not None else {}))
    if not hit:
        return None
    return {'object': obj.name, 'handle': runtime._handle(obj.original), 'position': list(position),
            'normal': list(normal), 'face_index': face}
