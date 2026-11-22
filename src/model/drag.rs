use objc2_core_foundation::{CGPoint, CGRect};

use crate::actor::app::WindowId;
use crate::layout_engine::WindowDropAction;
use crate::sys::screen::SpaceId;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DragKind {
    NativeMove,
    NativeResize,
    ModifierMove,
    /// Rift resizing a window from the pointer, for a modifier press or a
    /// grab of the boundary between two tiles (DR-16, DR-23). Never a drop.
    ModifierResize(ResizeEdges),
}

impl DragKind {
    /// The edges, when rift itself is resizing the window.
    pub fn resize_edges(self) -> Option<ResizeEdges> {
        match self {
            Self::ModifierResize(edges) => Some(edges),
            _ => None,
        }
    }
}

/// Floor for a rift-driven resize, so a fast drag cannot collapse a window to
/// nothing (or invert it) before the user lets go.
const MIN_MODIFIER_DRAG_SIZE: f64 = 100.0;

/// Which edges of a window a rift-driven resize moves.
///
/// Chosen from where the press landed, like grabbing a corner: the halves the
/// cursor is in are the ones that follow it. `Some(true)` on an axis is the
/// near edge (left, top), `Some(false)` the far one, and `None` leaves that
/// axis alone: grabbing one edge of a tile moves only its own axis, or the
/// drag would also shove whichever boundary owns the other.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct ResizeEdges {
    pub horizontal: Option<bool>,
    pub vertical: Option<bool>,
}

impl ResizeEdges {
    /// The edges a modifier press chooses: the halves of the window it is in.
    pub fn from_press(frame: CGRect, at: CGPoint) -> Self {
        Self {
            horizontal: Some(at.x < frame.mid().x),
            vertical: Some(at.y < frame.mid().y),
        }
    }

    /// The frame after dragging `dx`/`dy` from where the press landed.
    ///
    /// A left-edge drag moves the origin and takes the width the other way, so
    /// the opposite edge stays put; a right-edge drag only changes the width.
    pub fn apply(self, frame: CGRect, dx: f64, dy: f64) -> CGRect {
        let mut out = frame;
        match self.horizontal {
            Some(true) => {
                out.origin.x = frame.origin.x + dx;
                out.size.width = frame.size.width - dx;
            }
            Some(false) => out.size.width = frame.size.width + dx,
            None => {}
        }
        match self.vertical {
            Some(true) => {
                out.origin.y = frame.origin.y + dy;
                out.size.height = frame.size.height - dy;
            }
            Some(false) => out.size.height = frame.size.height + dy,
            None => {}
        }
        // Never let a fast drag invert the window through zero. Clamping the
        // size alone would let a left drag keep walking the origin, so the
        // origin is pinned to the edge that is not moving.
        if out.size.width < MIN_MODIFIER_DRAG_SIZE {
            out.size.width = MIN_MODIFIER_DRAG_SIZE;
            if self.horizontal == Some(true) {
                out.origin.x = frame.origin.x + frame.size.width - MIN_MODIFIER_DRAG_SIZE;
            }
        }
        if out.size.height < MIN_MODIFIER_DRAG_SIZE {
            out.size.height = MIN_MODIFIER_DRAG_SIZE;
            if self.vertical == Some(true) {
                out.origin.y = frame.origin.y + frame.size.height - MIN_MODIFIER_DRAG_SIZE;
            }
        }
        out
    }
}

#[derive(Debug, Clone, Copy)]
pub struct DragSceneTarget {
    pub window: WindowId,
    pub space: SpaceId,
    pub frame: CGRect,
}

#[derive(Debug, Clone, Default)]
pub struct DragScene {
    /// Layout-wide semantic override. Stack layouts use Swap for every zone.
    pub action_override: Option<WindowDropAction>,
    /// Whether each source-tile edge points toward a logical tiled neighbor.
    pub source_neighbors: [bool; 4],
    pub targets: Vec<DragSceneTarget>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DropZone {
    Center,
    West,
    East,
    North,
    South,
}

#[derive(Debug, Clone, Copy)]
pub struct DropIntent {
    pub window: WindowId,
    pub space: SpaceId,
    pub frame: CGRect,
    pub zone: DropZone,
    pub action: WindowDropAction,
}

#[derive(Debug, Clone, Copy)]
pub struct DropTarget {
    pub intent: DropIntent,
    pub preview_area: CGRect,
}

#[derive(Debug, Clone, Copy)]
pub struct DragSource {
    pub window: WindowId,
    pub origin_frame: CGRect,
    pub last_frame: CGRect,
    pub origin_space: Option<SpaceId>,
    pub current_space: Option<SpaceId>,
    pub tiled: bool,
}

#[derive(Debug, Clone)]
pub struct DragCommit {
    pub source: DragSource,
    pub target: Option<DropTarget>,
    /// Where the pointer last was: the drop lands on its display (DR-07).
    pub pointer: CGPoint,
}

#[derive(Debug, Clone, Copy)]
pub struct DragCancel {
    pub source: DragSource,
    pub kind: DragKind,
}
