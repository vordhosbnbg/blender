# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""Public in-process API; transport and job ownership live in the compiled service."""


_last_edit_workspace = None


def start(*, workspace=None, allow_scripts=False, storage_limits=None):
    from _bpy import agent_bridge as native
    native.ensure_main_thread()
    from . import runtime
    runtime.configure(workspace=workspace, allow_scripts=allow_scripts, storage_limits=storage_limits)
    native.start()
    try:
        runtime.started()
    except Exception:
        native.stop()
        raise
    if workspace and allow_scripts:
        global _last_edit_workspace
        _last_edit_workspace = str(runtime._workspace)
    return status()


def stop():
    from _bpy import agent_bridge as native
    native.stop()


def status():
    import json
    from _bpy import agent_bridge as native
    from . import runtime
    info = json.loads(native.info_json())
    return {**info, **runtime.workspace_status(info),
            'last_edit_workspace': _last_edit_workspace}


def resume_workspace(workspace):
    """Local UI action: enable the selected script directory in this Blender process."""
    from pathlib import Path
    from _bpy import agent_bridge as native
    from . import runtime
    native.ensure_main_thread()
    if not workspace:
        raise ValueError("Choose the workspace directory that contains your editing scripts")
    path = Path(workspace).resolve(strict=True)
    if not path.is_dir():
        raise ValueError("Workspace must be a directory")
    current = status()
    limits = runtime._storage_limits
    if current['running']:
        if current['workspace'] == str(path) and current['workspace_editing']:
            return current
        previous = dict(workspace=runtime._workspace, allow_scripts=runtime._allow_scripts, storage_limits=limits)
        native.stop_if_idle()
        try:
            return start(workspace=path, allow_scripts=True, storage_limits=limits)
        except Exception:
            # Restore the previous service policy if the new workspace cannot initialize storage.
            start(**previous)
            raise
    return start(workspace=path, allow_scripts=True, storage_limits=limits)


def poll():
    """Dispatch on the main thread in a headless process; the GUI uses a native timer."""
    from _bpy import agent_bridge as native
    native.poll()


def register_recipe(descriptor, function):
    from _bpy import agent_bridge as native
    native.ensure_main_thread()
    from . import runtime
    runtime.register_recipe(descriptor, function)


def request(method, params=None):
    """Accept/query/control a native job. Does not wait or dispatch recursively."""
    import json
    from _bpy import agent_bridge as native
    from .client import BridgeError
    result = json.loads(native.request_json(json.dumps({
        'jsonrpc': '2.0', 'id': 'in-process', 'method': method, 'params': params or {},
    }, separators=(',', ':'), allow_nan=False)))
    if 'error' in result:
        raise BridgeError(result['error'])
    return result['result']


def jobs(*, limit=20):
    return request('job.list', {'limit': limit})


def events(*, after=0, limit=64):
    return request('events.poll', {'after': after, 'limit': limit})


def inspect(params):
    from _bpy import agent_bridge as native
    native.ensure_main_thread()
    from . import runtime
    return runtime._inspect(params)


def recipes():
    from _bpy import agent_bridge as native
    native.ensure_main_thread()
    from . import runtime
    return runtime._dispatch('recipes.list', {})


def describe_recipe(recipe_id):
    import json
    from _bpy import agent_bridge as native
    native.ensure_main_thread()
    from . import runtime
    return json.loads(json.dumps(runtime._dispatch('recipes.describe', {'id': recipe_id})))
