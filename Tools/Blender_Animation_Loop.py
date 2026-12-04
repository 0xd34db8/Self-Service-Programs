import bpy

_last_state = None

def sync_timeline_to_action(scene, depsgraph):
    global _last_state
    view_layer = getattr(bpy.context, "view_layer", None) or scene.view_layers[0]
    obj = view_layer.objects.active
    if not obj or not obj.animation_data or not obj.animation_data.action:
        return

    action = obj.animation_data.action
    if action.use_frame_range:
        start, end = int(action.frame_start), int(action.frame_end)
    else:
        start, end = int(action.frame_range[0]), int(action.frame_range[1])

    state = (action.name, start, end)
    if state == _last_state:
        return
    _last_state = state

    scene.frame_start = start
    scene.frame_end = max(start, end)
    scene.frame_current = start

bpy.app.handlers.depsgraph_update_post[:] = [
    h for h in bpy.app.handlers.depsgraph_update_post
    if getattr(h, "__name__", "") != "sync_timeline_to_action"
]
bpy.app.handlers.depsgraph_update_post.append(sync_timeline_to_action)
sync_timeline_to_action(bpy.context.scene, None)
