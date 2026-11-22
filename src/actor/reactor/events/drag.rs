use tracing::trace;

use super::super::{Changes, Presentation, Reactor};
use crate::actor::reactor::managers::LayoutManager;
use crate::model::RiftState;
use crate::sys::screen::SpaceId;

pub fn build_drag_scene(
    state: &RiftState,
    layout: &LayoutManager,
    source: crate::actor::app::WindowId,
    space: SpaceId,
) -> crate::actor::drag::DragScene {
    crate::actor::drag::DragScene {
        action_override: layout.layout_engine.drop_action_override(space),
        source_neighbors: layout.layout_engine.source_move_neighbors(space, source),
        targets: layout
            .layout_engine
            .drop_scene_windows(space, source)
            .into_iter()
            .filter(|window| *window != source)
            .filter_map(|window| {
                Some(crate::actor::drag::DragSceneTarget {
                    window,
                    space,
                    frame: state.windows.window(window)?.frame_monotonic,
                })
            })
            .collect(),
    }
}

impl Reactor {
    pub(in crate::actor::reactor) fn cancel_drag(&mut self, changes: &mut Changes) {
        let cancelled = self.drag_manager.actor.cancel();
        self.drag_manager.release_preview();
        let Some(cancelled) = cancelled else { return };
        let source = cancelled.source;
        if cancelled.kind == crate::actor::drag::DragKind::ModifierMove
            && !source.tiled
            && source.last_frame != source.origin_frame
        {
            self.write_window_frame(source.window, source.origin_frame, false, None);
        } else {
            changes.arrange(
                self.assigned_space_for_window_id(source.window).or(source.origin_space),
                Presentation::Animated,
            );
        }
    }

    pub(in crate::actor::reactor) fn finish_drag(
        &mut self,
        changes: &mut Changes,
        button: crate::actor::drag::MouseButton,
    ) {
        let kind = self.drag_manager.actor.kind();
        let Some(commit) = self.drag_manager.actor.finish(button) else {
            self.note_drop(None, None);
            return;
        };
        self.note_drop(
            Some(&commit),
            commit.target.map(|target| target.intent.space).or(commit.source.current_space),
        );
        if let Some(kind) = kind.filter(|kind| {
            matches!(
                kind,
                crate::actor::drag::DragKind::ModifierMove
                    | crate::actor::drag::DragKind::ModifierResize(_)
            )
        }) {
            // One line per release of a rift-driven drag, in the fork's shape:
            // where the gesture began, what it last aimed at and where the
            // window was left, so a drag that ends somewhere other than where
            // it was aimed can be read from any dump (TR-04, DR-19). `from`,
            // `aimed` and `left_at` are `[x, width]`, `edges` `[horizontal,
            // vertical]` with `true` for the left or top edge.
            let source = &commit.source;
            let left_at = self.note_rift_drag_left(source);
            let (action, edges) = match kind.resize_edges() {
                Some(edges) => ("Resize", [edges.horizontal, edges.vertical]),
                None => ("Move", [None, None]),
            };
            crate::sys::trace::act(
                "modifier_drag_end",
                &serde_json::json!({
                    "wid": source.window.idx.get(),
                    "action": action,
                    "edges": edges,
                    "from": [source.origin_frame.origin.x, source.origin_frame.size.width],
                    "aimed": [source.last_frame.origin.x, source.last_frame.size.width],
                    "left_at": left_at.map(|f| [f.origin.x, f.size.width]),
                }),
            );
        }
        self.drag_manager.release_preview();
        if self.refreshes_blocked() {
            return;
        }
        let source = commit.source;
        let window = source.window;
        let Some(workspace) = self.state.windows.workspace_for_window(window) else {
            return;
        };
        let Some(owner) = self.assigned_space_for_window_id(window) else {
            return;
        };
        changes.arrange(Some(owner), Presentation::Animated);

        if kind.is_some_and(|kind| kind.resize_edges().is_some()) {
            // A resize is not a drop (UI-02). The layout already holds the new
            // size, and the release's arrange writes it whole, unanimated, so
            // the window lands where the gesture ended (DR-21, DR-22).
            changes.arrange(Some(owner), Presentation::Resize);
            let engine = &mut self.layout_manager.layout_engine;
            if engine.is_window_floating(window) {
                engine.store_floating_position(workspace, window, source.last_frame);
            }
            return;
        }
        if kind == Some(crate::actor::drag::DragKind::NativeResize) {
            let engine = &mut self.layout_manager.layout_engine;
            if engine.is_window_floating(window) {
                engine.store_floating_position(workspace, window, source.last_frame);
            }
            return;
        }

        // Where a float actually is, which a lagging session can miss (DR-10).
        let dropped_at = self.dropped_float_frame(&commit, kind);
        // A drop on a target is a statement about the tree that drew it,
        // however far the dragged frame hangs over the seam and wherever the
        // window server lists the target (DR-07, DR-08). Otherwise the window
        // goes where the pointer let go of it: the frame is only ever as far
        // onto the next display as the user got it.
        let target = commit.target.filter(|target| {
            self.is_space_active(target.intent.space)
                && self.state.windows.contains_window(target.intent.window)
        });
        let pointer_space = crate::sys::window_server::current_cursor_location()
            .ok()
            .and_then(|point| self.screen_for_point(point))
            .and_then(|screen| screen.space)
            .filter(|space| self.is_space_active(*space));
        let start = self.best_space_for_frame(&source.origin_frame);
        let landing = target
            .map(|target| target.intent.space)
            .or(pointer_space)
            .or_else(|| self.best_space_for_frame(&source.last_frame));
        let crossing =
            landing.filter(|space| Some(*space) != start && self.is_space_active(*space));
        let crossing = crossing.or_else(|| {
            // The last AX frame can lag mouse-up. Use a complete membership sample
            // only when current WindowServer membership corroborates its destination.
            if kind != Some(crate::actor::drag::DragKind::NativeMove)
                || !self.space_state.membership_complete
            {
                return None;
            }
            let wsid = self.state.windows.record(window)?.window_server_id()?;
            let space = *self.space_state.active_window_spaces.get(&wsid)?;
            (Some(space) != start
                && self.is_space_active(space)
                && crate::sys::window_server::window_spaces(wsid).as_slice() == [space])
            .then_some(space)
        });
        let space = crossing.unwrap_or(owner);
        let destination = if space == owner {
            workspace
        } else if let Some(id) = self.ensure_window_move_destination(changes, space) {
            id
        } else {
            self.request_window_transfer(changes, window, owner, None);
            self.request_space_snapshot();
            return;
        };

        let mut dropped_across = false;
        if let Some(target) = target
            && owner == space
            && target.intent.space == space
        {
            trace!(source=?window, target=?target.intent.window, action=?target.intent.action, "performing window drop");
            if self.layout_manager.layout_engine.apply_window_drop(
                crate::layout_engine::WindowDropRequest {
                    source: window,
                    target: target.intent.window,
                    space,
                    action: target.intent.action,
                },
            ) {
                changes.space(space).layout_changed = true;
                changes.drop_haptic = self.drag_manager.haptics_enabled;
            }
            self.pin_drop(window, space);
        } else if let Some(target) = target
            && target.intent.space == space
        {
            // From another display: out of its own tree and in beside the
            // target in one step, so the split the preview promised is the
            // only membership it ends up with (DR-06).
            trace!(source=?window, target=?target.intent.window, action=?target.intent.action, "performing a drop from another display");
            dropped_across = self.layout_manager.layout_engine.relocate_window_with_drop(
                &mut self.state.windows,
                &crate::layout_engine::WorkspaceDropRequest {
                    window,
                    workspace: destination,
                    target: Some((target.intent.window, target.intent.action)),
                    frame: None,
                },
            );
            if dropped_across {
                changes.space(space).layout_changed = true;
                changes.drop_haptic = self.drag_manager.haptics_enabled;
                changes.move_between(owner, space, Presentation::Animated);
                self.pin_drop(window, space);
            }
        }

        if !dropped_across && (crossing.is_some() || landing == Some(space)) {
            let floating = self.layout_manager.layout_engine.is_window_floating(window);
            let frame = floating.then(|| {
                self.space_state
                    .screen_by_space(space)
                    .filter(|_| landing != Some(space))
                    .map_or(dropped_at, |screen| {
                        crate::sys::geometry::frame_on_display(
                            dropped_at,
                            None,
                            screen.frame,
                            Default::default(),
                        )
                    })
            });
            if self.layout_manager.layout_engine.relocate_window_with_drop(
                &mut self.state.windows,
                &crate::layout_engine::WorkspaceDropRequest {
                    window,
                    workspace: destination,
                    target: None,
                    frame,
                },
            ) && space != owner
            {
                changes.move_between(owner, space, Presentation::Animated);
            }
        }
        // A completed drag has placement intent, not native membership. Use the
        // transfer fence for late snapshots and any queued modifier-frame writes.
        let owner = self.assigned_space_for_window_id(window).unwrap_or(owner);
        if crossing.is_some() || landing.is_some_and(|space| space != owner) {
            if landing == Some(owner)
                && self.layout_manager.layout_engine.is_window_floating(window)
            {
                self.send_transfer_frame(window, owner, Some(dropped_at), true, None);
            } else {
                self.request_window_transfer(changes, window, owner, None);
            }
            self.request_space_snapshot();
        }
        if self.layout_manager.layout_engine.is_window_floating(window) {
            self.watch_seam_drop(window, dropped_at);
        }
    }
}
