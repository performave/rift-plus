//! Single-owner drag interaction primitives.
//!
//! The event tap only publishes the latest pointer value. Geometry and drag
//! semantics are consumed by the drag actor/reactor bridge, never in the tap.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

use objc2_core_foundation::{CGPoint, CGRect};

use crate::actor::app::WindowId;
#[cfg(test)]
use crate::common::config::MouseAction;
use crate::common::config::{DragDropSettings, MouseDragAction, MouseDropAction};
use crate::layout_engine::{Direction, WindowDropAction};
pub use crate::model::drag::{
    DragCancel, DragCommit, DragKind, DragScene, DragSceneTarget, DragSource, DropIntent,
    DropTarget, DropZone, ResizeEdges,
};
use crate::sys::geometry::SameAs;
use crate::sys::screen::SpaceId;

const HYSTERESIS_POINTS: f64 = 8.0;

/// How far outside every target the pointer may be and still drop onto the
/// nearest one: the gutter between tiles, which belongs to neither (DR-02,
/// DR-06). Upstream took the nearest target at any distance.
const GAP_GRACE: f64 = 24.0;

/// How long the pointer has to stay in a new zone of the same target before
/// the drop follows it there (DR-06). Samples near a boundary land on either
/// side of it, and following each one flapped the preview at report rate.
const ZONE_DWELL: std::time::Duration = std::time::Duration::from_millis(150);

#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub enum MouseButton {
    Left,
    Right,
}

/// Serializable so a trace records the pointer of a drag (TR-03).
#[derive(Debug, Clone, Copy, serde::Serialize, serde::Deserialize)]
pub struct DragMotion {
    #[serde(with = "crate::sys::geometry::CGPointDef")]
    pub point: CGPoint,
}

/// Latest-value transport with at most one outstanding actor wake.
#[derive(Debug, Default)]
struct DragMotionState {
    latest: Mutex<Option<DragMotion>>,
    wake_queued: AtomicBool,
}

#[derive(Clone, Debug, Default)]
pub struct DragMotionPublisher(Arc<DragMotionState>);

impl DragMotionPublisher {
    /// Publish a sample. Returns true exactly when the caller must enqueue a wake.
    pub fn publish(&self, motion: DragMotion) -> bool {
        let mut latest = self.0.latest.lock().expect("drag motion mutex poisoned");
        *latest = Some(motion);
        !self.0.wake_queued.swap(true, Ordering::AcqRel)
    }

    /// Keep a sample without asking for a wake: the next wake, or the
    /// release's, carries it. How the tap paces a captured drag's updates to
    /// one every `MODIFIER_DRAG_INTERVAL` without losing any movement, since
    /// every sample is a position rather than a step (DR-22).
    pub fn store(&self, motion: DragMotion) {
        *self.0.latest.lock().expect("drag motion mutex poisoned") = Some(motion);
    }

    /// Consume the newest sample and re-arm publication atomically with respect
    /// to the value mutex, so a concurrent publication cannot be stranded.
    pub fn take_latest(&self) -> Option<DragMotion> {
        let mut latest = self.0.latest.lock().expect("drag motion mutex poisoned");
        let motion = latest.take();
        self.0.wake_queued.store(false, Ordering::Release);
        motion
    }

    pub fn wake_queued(&self) -> bool { self.0.wake_queued.load(Ordering::Acquire) }
}

#[derive(Debug, Clone)]
pub struct Session {
    pub source: DragSource,
    button: MouseButton,
    pub pointer: CGPoint,
    pub anchor_point: CGPoint,
    pub scene: DragScene,
    target: TargetState,
    unavailable: Vec<(WindowId, DropZone, WindowDropAction)>,
    pub kind: DragKind,
    /// For a rift-driven resize, the frame the last update handed on. Which
    /// edges an update moved is read against it, not against the window's
    /// report, which trails the write (DR-18).
    applied: CGRect,
    /// A zone of the current target the pointer has moved into, and since
    /// when: believed once it has lasted `ZONE_DWELL`.
    zone_candidate: Option<(DropIntent, std::time::Instant)>,
}

#[derive(Debug, Clone, Copy, Default)]
enum TargetState {
    #[default]
    None,
    Candidate(DropIntent),
    Validated(DropTarget),
}

impl TargetState {
    fn intent(self) -> Option<DropIntent> {
        match self {
            Self::Candidate(intent) => Some(intent),
            Self::Validated(target) => Some(target.intent),
            Self::None => None,
        }
    }

    fn validated(self) -> Option<DropTarget> {
        match self {
            Self::Validated(target) => Some(target),
            Self::None | Self::Candidate(_) => None,
        }
    }
}

impl Session {
    fn new(
        source: DragSource,
        button: MouseButton,
        pointer: CGPoint,
        scene: DragScene,
        kind: DragKind,
    ) -> Self {
        Self {
            applied: source.origin_frame,
            zone_candidate: None,
            source,
            button,
            pointer,
            anchor_point: pointer,
            scene,
            target: TargetState::None,
            unavailable: Vec::new(),
            kind,
        }
    }

    fn invalidate_drop(&mut self) {
        self.target = TargetState::None;
        self.unavailable.clear();
        self.zone_candidate = None;
    }

    /// Holds a move into another zone of the same target until the pointer
    /// has stayed there for `ZONE_DWELL`; a move to another target, or off
    /// every target, is believed at once.
    fn dwell(&mut self, next: Option<DropIntent>) -> Option<DropIntent> {
        let (Some(current), Some(new)) = (self.target.intent(), next) else {
            self.zone_candidate = None;
            return next;
        };
        if current.window != new.window || current.zone == new.zone {
            self.zone_candidate = None;
            return next;
        }
        let now = crate::sys::trace::now();
        match self.zone_candidate {
            Some((candidate, since))
                if candidate.window == new.window && candidate.zone == new.zone =>
            {
                if now.saturating_duration_since(since) >= ZONE_DWELL {
                    self.zone_candidate = None;
                    next
                } else {
                    Some(current)
                }
            }
            _ => {
                self.zone_candidate = Some((new, now));
                Some(current)
            }
        }
    }
}

#[derive(Debug, Clone)]
pub struct DragActor {
    session: Option<Session>,
    settings: DragDropSettings,
}

impl DragActor {
    pub fn new(settings: DragDropSettings) -> Self { Self { session: None, settings } }

    pub fn is_active(&self) -> bool { self.session.is_some() }

    pub fn drop_enabled(&self) -> bool { self.settings.enabled }

    fn session(&self) -> Option<&Session> { self.session.as_ref() }

    pub fn source(&self) -> Option<DragSource> { self.session().map(|session| session.source) }

    pub fn target(&self) -> Option<DropTarget> { self.session()?.target.validated() }

    /// The drop the preview shows: only one validated to rearrange something,
    /// so what is drawn is a promise about the drop (UI-02). Upstream also
    /// drew the dragged window's own tile while the pointer was over it,
    /// which promised nothing; the fork's overlay shows exactly while a drop
    /// is pending. A resize is never a drop, wherever it leaves the pointer.
    pub fn preview_target(&self) -> Option<DropTarget> {
        let session = self.session()?;
        if session.kind.resize_edges().is_some() {
            return None;
        }
        let target = session.target.validated()?;
        (session.source.tiled || target.intent.action == WindowDropAction::Stack).then_some(target)
    }

    pub fn intent(&self) -> Option<DropIntent> { self.session()?.target.intent() }

    pub fn kind(&self) -> Option<DragKind> { self.session().map(|session| session.kind) }

    /// Where the pointer is, and where the press that began the drag was.
    pub fn pointer(&self) -> Option<(CGPoint, CGPoint)> {
        self.session().map(|session| (session.pointer, session.anchor_point))
    }

    /// Update reactor-resolved space membership and invalidate destination state.
    pub fn update_current_space(&mut self, current_space: Option<SpaceId>) -> bool {
        let Some(session) = &mut self.session else {
            return false;
        };
        if session.source.current_space == current_space {
            return false;
        }
        session.source.current_space = current_space;
        session.invalidate_drop();
        true
    }

    pub fn replace_scene(&mut self, scene: DragScene) {
        let Some(session) = &mut self.session else {
            return;
        };
        let previous = session.target.intent();
        session.scene = scene;
        session.invalidate_drop();
        if self.settings.enabled
            && session.source.tiled
            && matches!(session.kind, DragKind::NativeMove | DragKind::ModifierMove)
        {
            let next = hit_test_available(
                &session.scene,
                session.pointer,
                self.settings.drop_zone_fraction,
                self.settings.drop_action,
                previous,
                &session.unavailable,
                Some(session.source),
                None,
            );
            session.target = next.map_or(TargetState::None, TargetState::Candidate);
        }
    }

    pub fn set_preview(&mut self, intent: DropIntent, preview_area: Option<CGRect>) -> bool {
        let Some(session) = &mut self.session else {
            return false;
        };
        if !session
            .target
            .intent()
            .is_some_and(|current| current.window == intent.window && current.zone == intent.zone)
        {
            return false;
        }
        if intent.window == session.source.window
            && !matches!(intent.action, WindowDropAction::Move(_))
        {
            return false;
        }
        if let Some(preview_area) = preview_area {
            session.target = TargetState::Validated(DropTarget { intent, preview_area });
            return false;
        }
        session.unavailable.push((intent.window, intent.zone, intent.action));
        let next = hit_test_available(
            &session.scene,
            session.pointer,
            self.settings.drop_zone_fraction,
            self.settings.drop_action,
            None,
            &session.unavailable,
            Some(session.source),
            None,
        );
        session.target = next.map_or(TargetState::None, TargetState::Candidate);
        !matches!(session.target, TargetState::None)
    }

    pub fn update_config(&mut self, settings: DragDropSettings) {
        let semantics_changed = self.settings.drop_action != settings.drop_action
            || self.settings.drop_zone_fraction != settings.drop_zone_fraction;
        self.settings = settings;
        if (semantics_changed || !settings.enabled)
            && let Some(session) = &mut self.session
        {
            session.invalidate_drop();
        }
    }

    pub fn begin_native(&mut self, source: DragSource, scene: DragScene) {
        if self.is_active() {
            return;
        }
        let kind = if source.origin_frame.size.same_as(source.last_frame.size) {
            DragKind::NativeMove
        } else {
            DragKind::NativeResize
        };
        let pointer = CGPoint::new(
            source.last_frame.origin.x + source.last_frame.size.width / 2.0,
            source.last_frame.origin.y + source.last_frame.size.height / 2.0,
        );
        self.session = Some(Session::new(source, MouseButton::Left, pointer, scene, kind));
    }

    /// Updates an existing native drag without rebuilding its immutable scene.
    ///
    /// Returns `true` when `window` owns the active native drag session.
    pub fn update_native(
        &mut self,
        window: WindowId,
        frame: CGRect,
        current_space: Option<SpaceId>,
    ) -> bool {
        let Some(session) = &mut self.session else {
            return false;
        };
        if session.source.window != window
            || !matches!(session.kind, DragKind::NativeMove | DragKind::NativeResize)
        {
            return false;
        }
        session.source.last_frame = frame;
        session.kind = if session.source.origin_frame.size.same_as(frame.size) {
            DragKind::NativeMove
        } else {
            DragKind::NativeResize
        };
        if session.source.current_space != current_space {
            session.source.current_space = current_space;
            session.invalidate_drop();
        }
        true
    }

    pub fn begin_modifier(
        &mut self,
        source: DragSource,
        button: MouseButton,
        point: CGPoint,
        action: impl Into<MouseDragAction>,
        scene: DragScene,
    ) {
        if self.is_active() {
            return;
        }
        let kind = match action.into() {
            MouseDragAction::Move => DragKind::ModifierMove,
            MouseDragAction::Resize => {
                DragKind::ModifierResize(ResizeEdges::from_press(source.origin_frame, point))
            }
            MouseDragAction::None => return,
        };
        self.session = Some(Session::new(source, button, point, scene, kind));
    }

    /// A rift-driven resize moving `edges`, for a modifier press whose edges
    /// the reactor has turned where one cannot move (DR-19) or a grab of a
    /// tile boundary (DR-23). It has no drop targets.
    pub fn begin_resize(
        &mut self,
        source: DragSource,
        button: MouseButton,
        point: CGPoint,
        edges: ResizeEdges,
    ) {
        if self.is_active() {
            return;
        }
        let kind = DragKind::ModifierResize(edges);
        self.session = Some(Session::new(source, button, point, DragScene::default(), kind));
    }

    pub fn motion(&mut self, motion: DragMotion) -> bool {
        let Some(session) = &mut self.session else {
            return false;
        };
        let home_preview_changed = contains(session.source.origin_frame, session.pointer, 0.0)
            != contains(session.source.origin_frame, motion.point, 0.0);
        session.pointer = motion.point;
        // Measured from the press, against the frame captured then, so a
        // long drag cannot drift from the cursor (DR-16).
        let dx = motion.point.x - session.anchor_point.x;
        let dy = motion.point.y - session.anchor_point.y;
        if session.kind == DragKind::ModifierMove {
            session.source.last_frame = CGRect::new(
                CGPoint::new(
                    session.source.origin_frame.origin.x + dx,
                    session.source.origin_frame.origin.y + dy,
                ),
                session.source.origin_frame.size,
            );
        } else if let Some(edges) = session.kind.resize_edges() {
            session.source.last_frame = edges.apply(session.source.origin_frame, dx, dy);
        }
        let next = if !self.settings.enabled
            || session.kind == DragKind::NativeResize
            || session.kind.resize_edges().is_some()
            || !session.source.tiled
        {
            None
        } else {
            hit_test_available(
                &session.scene,
                motion.point,
                self.settings.drop_zone_fraction,
                self.settings.drop_action,
                session.target.intent(),
                &session.unavailable,
                Some(session.source),
                None,
            )
        };
        let next = session.dwell(next);
        let changed = next != session.target.intent()
            || next.is_some_and(|next| session.target.intent().is_none_or(|i| i.zone != next.zone));
        if changed {
            session.target = next.map_or(TargetState::None, TargetState::Candidate);
        }
        changed || home_preview_changed
    }

    pub fn interactive_update(&mut self) -> Option<(WindowId, CGRect)> {
        let Some(session) = &mut self.session else {
            return None;
        };
        (session.kind == DragKind::ModifierMove)
            .then_some((session.source.window, session.source.last_frame))
    }

    /// A rift-driven resize's next step: the window, the frame the last step
    /// handed on and the one the pointer asks for now. `None` when nothing
    /// changed since, or when this is no resize.
    pub fn resize_update(&mut self) -> Option<(WindowId, CGRect, CGRect)> {
        let session = self.session.as_mut()?;
        session.kind.resize_edges()?;
        let (from, to) = (session.applied, session.source.last_frame);
        if from.same_as(to) {
            return None;
        }
        session.applied = to;
        Some((session.source.window, from, to))
    }

    pub fn owns_button(&self, button: MouseButton) -> bool {
        self.session().is_some_and(|session| session.button == button)
    }

    pub fn finish(&mut self, button: MouseButton) -> Option<DragCommit> {
        if !self.owns_button(button) {
            return None;
        }
        let session = self.session.take()?;
        Some(DragCommit {
            source: session.source,
            target: session.target.validated(),
            pointer: session.pointer,
        })
    }

    pub fn cancel(&mut self) -> Option<DragCancel> {
        let session = self.session.take()?;
        Some(DragCancel {
            source: session.source,
            kind: session.kind,
        })
    }

    pub fn window_removed(&mut self, window: WindowId) {
        let Some(session) = &mut self.session else {
            return;
        };
        if session.source.window == window {
            self.cancel();
            return;
        }
        session.scene.targets.retain(|target| target.window != window);
        if session.target.intent().is_some_and(|intent| intent.window == window) {
            session.target = TargetState::None;
        }
    }
}

impl PartialEq for DropTarget {
    fn eq(&self, other: &Self) -> bool {
        self.intent.window == other.intent.window
            && self.intent.space == other.intent.space
            && self.intent.zone == other.intent.zone
    }
}

impl PartialEq for DropIntent {
    fn eq(&self, other: &Self) -> bool {
        self.window == other.window && self.space == other.space && self.action == other.action
    }
}

pub(super) fn contains(rect: CGRect, point: CGPoint, margin: f64) -> bool {
    point.x >= rect.origin.x - margin
        && point.x <= rect.origin.x + rect.size.width + margin
        && point.y >= rect.origin.y - margin
        && point.y <= rect.origin.y + rect.size.height + margin
}

pub fn classify_zone(frame: CGRect, point: CGPoint, fraction: f64) -> Option<DropZone> {
    if frame.size.width <= 0.0 || frame.size.height <= 0.0 || !contains(frame, point, 0.0) {
        return None;
    }
    let left = (point.x - frame.origin.x) / frame.size.width;
    let right = 1.0 - left;
    let top = (point.y - frame.origin.y) / frame.size.height;
    let bottom = 1.0 - top;
    if left >= fraction && right >= fraction && top >= fraction && bottom >= fraction {
        return Some(DropZone::Center);
    }
    let mut nearest = (left, DropZone::West);
    for candidate in [
        (right, DropZone::East),
        (top, DropZone::North),
        (bottom, DropZone::South),
    ] {
        if candidate.0 < nearest.0 {
            nearest = candidate;
        }
    }
    Some(nearest.1)
}

fn zone_frame(frame: CGRect, zone: DropZone, fraction: f64) -> CGRect {
    let (x, y, width, height) = match zone {
        DropZone::Center => (fraction, fraction, 1.0 - 2.0 * fraction, 1.0 - 2.0 * fraction),
        DropZone::West => (0.0, 0.0, fraction, 1.0),
        DropZone::East => (1.0 - fraction, 0.0, fraction, 1.0),
        DropZone::North => (0.0, 0.0, 1.0, fraction),
        DropZone::South => (0.0, 1.0 - fraction, 1.0, fraction),
    };
    CGRect::new(
        CGPoint::new(
            frame.origin.x + frame.size.width * x,
            frame.origin.y + frame.size.height * y,
        ),
        objc2_core_foundation::CGSize::new(frame.size.width * width, frame.size.height * height),
    )
}

/// The side of `frame` a point is on, ignoring the centre: the whole
/// rectangle divided into four triangles by its diagonals, ties going to the
/// horizontal sides. For a drop that has no swap to offer -- one from
/// another display -- every point over the target is an insert (DR-06).
pub fn classify_edge(frame: CGRect, point: CGPoint) -> Option<DropZone> {
    if frame.size.width <= 0.0 || frame.size.height <= 0.0 || !contains(frame, point, 0.0) {
        return None;
    }
    let nx = (point.x - frame.origin.x) / frame.size.width - 0.5;
    let ny = (point.y - frame.origin.y) / frame.size.height - 0.5;
    Some(if nx.abs() >= ny.abs() {
        if nx < 0.0 {
            DropZone::West
        } else {
            DropZone::East
        }
    } else if ny < 0.0 {
        DropZone::North
    } else {
        DropZone::South
    })
}

pub fn resolve_action(zone: DropZone, center: MouseDropAction) -> WindowDropAction {
    match zone {
        DropZone::Center => center.into(),
        DropZone::West => WindowDropAction::Insert(Direction::Left),
        DropZone::East => WindowDropAction::Insert(Direction::Right),
        DropZone::North => WindowDropAction::Insert(Direction::Up),
        DropZone::South => WindowDropAction::Insert(Direction::Down),
    }
}

/// Hit-test a cached immutable scene without allocating or sorting.
pub fn hit_test(
    scene: &DragScene,
    point: CGPoint,
    fraction: f64,
    center: MouseDropAction,
    previous: Option<DropIntent>,
) -> Option<DropIntent> {
    hit_test_available(scene, point, fraction, center, previous, &[], None, None)
}

/// Projected scenes include the source for presentation; it is not a relative drop target.
pub fn hit_test_projected(
    scene: &DragScene,
    source: WindowId,
    point: CGPoint,
) -> Option<DropIntent> {
    if scene
        .targets
        .iter()
        .find(|target| target.window == source)
        .and_then(|target| classify_zone(target.frame, point, 0.25))
        == Some(DropZone::Center)
    {
        return None;
    }
    hit_test_available(
        scene,
        point,
        0.25,
        MouseDropAction::Stack,
        None,
        &[],
        None,
        Some(source),
    )
}

fn hit_test_available(
    scene: &DragScene,
    point: CGPoint,
    fraction: f64,
    center: MouseDropAction,
    previous: Option<DropIntent>,
    unavailable: &[(WindowId, DropZone, WindowDropAction)],
    source: Option<DragSource>,
    excluded: Option<WindowId>,
) -> Option<DropIntent> {
    // Dragged onto another display, the window is no member of the tree the
    // targets there come from: a swap between two trees does not exist, so
    // every point over a target is an insert on the side it is nearest, and
    // the preview never blinks out in a target's middle (DR-06).
    let elsewhere = source.is_some_and(|source| source.origin_space != source.current_space);
    // The dragged window's own slot is never a target (DR-02). Upstream
    // offered its edges as the keyboard's moves (7936260c); declined.
    if source.is_some_and(|source| !elsewhere && contains(source.origin_frame, point, 0.0)) {
        return None;
    }
    // A scene left from the display the drag came from has no targets here.
    let here = |target: &&DragSceneTarget| {
        Some(target.window) != excluded
            && source.is_none_or(|source| Some(target.space) == source.current_space)
    };
    if !elsewhere
        && let Some(previous) = previous
        && let Some(target) = scene
            .targets
            .iter()
            .find(|target| target.window == previous.window && here(target))
    {
        let retained = zone_frame(target.frame, previous.zone, fraction);
        if contains(retained, point, HYSTERESIS_POINTS) {
            let intent = DropIntent {
                frame: target.frame,
                action: previous.action,
                ..previous
            };
            if !unavailable.contains(&(intent.window, intent.zone, intent.action)) {
                return Some(intent);
            }
        }
    }
    let intent_for = |target: &DragSceneTarget, point: CGPoint| {
        let (zone, action) = if elsewhere {
            // A layout that can only swap has nothing to offer a window from
            // another tree.
            if scene.action_override.is_some() {
                return None;
            }
            let zone = classify_edge(target.frame, point)?;
            (zone, resolve_action(zone, center))
        } else {
            let zone = classify_zone(target.frame, point, fraction)?;
            (
                zone,
                scene.action_override.unwrap_or_else(|| resolve_action(zone, center)),
            )
        };
        Some(DropIntent {
            window: target.window,
            space: target.space,
            frame: target.frame,
            zone,
            action,
        })
    };

    for target in scene.targets.iter().filter(here) {
        if contains(target.frame, point, 0.0)
            && let Some(intent) = intent_for(target, point)
            && !unavailable.contains(&(intent.window, intent.zone, intent.action))
        {
            return Some(intent);
        }
    }

    let nearest = scene.targets.iter().enumerate().filter(|(_, target)| {
        here(target)
            && target.frame.size.width > 0.0
            && target.frame.size.height > 0.0
            && distance_to_rect_squared(target.frame, point) <= GAP_GRACE * GAP_GRACE
    });
    if unavailable.is_empty() {
        let (_, target) = nearest.min_by(|(a_order, a), (b_order, b)| {
            distance_to_rect_squared(a.frame, point)
                .total_cmp(&distance_to_rect_squared(b.frame, point))
                .then_with(|| a_order.cmp(b_order))
        })?;
        let clamped = CGPoint::new(
            point.x.clamp(
                target.frame.origin.x,
                target.frame.origin.x + target.frame.size.width,
            ),
            point.y.clamp(
                target.frame.origin.y,
                target.frame.origin.y + target.frame.size.height,
            ),
        );
        return intent_for(target, clamped);
    }
    nearest
        .filter_map(|(order, target)| {
            let clamped = CGPoint::new(
                point.x.clamp(
                    target.frame.origin.x,
                    target.frame.origin.x + target.frame.size.width,
                ),
                point.y.clamp(
                    target.frame.origin.y,
                    target.frame.origin.y + target.frame.size.height,
                ),
            );
            let intent = intent_for(target, clamped)?;
            (!unavailable.contains(&(intent.window, intent.zone, intent.action))).then_some((
                distance_to_rect_squared(target.frame, point),
                order,
                intent,
            ))
        })
        .min_by(|a, b| a.0.total_cmp(&b.0).then_with(|| a.1.cmp(&b.1)))
        .map(|(_, _, intent)| intent)
}

fn distance_to_rect_squared(frame: CGRect, point: CGPoint) -> f64 {
    let dx = (frame.origin.x - point.x)
        .max(0.0)
        .max(point.x - (frame.origin.x + frame.size.width));
    let dy = (frame.origin.y - point.y)
        .max(0.0)
        .max(point.y - (frame.origin.y + frame.size.height));
    dx * dx + dy * dy
}

pub fn preview_frame(target: DropTarget) -> CGRect {
    let mut frame = target.preview_area;
    frame.origin.x += 4.0;
    frame.origin.y += 4.0;
    frame.size.width = (frame.size.width - 8.0).max(0.0);
    frame.size.height = (frame.size.height - 8.0).max(0.0);
    frame
}

#[cfg(test)]
mod tests {
    use objc2_core_foundation::CGSize;

    use super::*;

    fn frame(x: f64, y: f64, width: f64, height: f64) -> CGRect {
        CGRect::new(CGPoint::new(x, y), CGSize::new(width, height))
    }
    fn point(x: f64, y: f64) -> CGPoint { CGPoint::new(x, y) }
    fn rect() -> CGRect { frame(0.0, 0.0, 200.0, 100.0) }
    fn w(idx: u32) -> WindowId { WindowId::new(1, idx) }
    fn space() -> SpaceId { SpaceId::new(1) }
    fn target(idx: u32, frame: CGRect) -> DragSceneTarget {
        DragSceneTarget {
            window: w(idx),
            space: space(),
            frame,
        }
    }
    fn source(tiled: bool) -> DragSource {
        DragSource {
            window: w(1),
            origin_frame: rect(),
            last_frame: rect(),
            origin_space: Some(space()),
            current_space: Some(space()),
            tiled,
        }
    }
    fn scene(frame: CGRect) -> DragScene {
        DragScene {
            action_override: None,
            source_neighbors: [false; 4],
            targets: vec![target(2, frame)],
        }
    }
    fn scene_with(targets: Vec<DragSceneTarget>) -> DragScene {
        DragScene {
            action_override: None,
            source_neighbors: [false; 4],
            targets,
        }
    }
    fn motion(actor: &mut DragActor, x: f64, y: f64) -> bool {
        actor.motion(DragMotion { point: point(x, y) })
    }
    fn native(tiled: bool, last_frame: CGRect, scene: DragScene) -> DragActor {
        let mut source = source(tiled);
        source.last_frame = last_frame;
        let mut actor = DragActor::new(DragDropSettings::default());
        actor.begin_native(source, scene);
        actor
    }
    fn modifier(action: MouseAction, tiled: bool) -> DragActor {
        let mut actor = DragActor::new(DragDropSettings::default());
        actor.begin_modifier(
            source(tiled),
            MouseButton::Left,
            point(100.0, 50.0),
            action,
            scene(rect()),
        );
        actor
    }

    #[test]
    fn classifies_target_local_center_and_edges() {
        for (coords, zone) in [
            ((100., 50.), DropZone::Center),
            ((1., 50.), DropZone::West),
            ((199., 50.), DropZone::East),
            ((100., 1.), DropZone::North),
            ((100., 99.), DropZone::South),
            ((0., 0.), DropZone::West),
            ((200., 0.), DropZone::East),
            ((0., 100.), DropZone::West),
            ((200., 100.), DropZone::East),
        ] {
            assert_eq!(
                classify_zone(rect(), point(coords.0, coords.1), 0.25),
                Some(zone)
            );
        }
        assert_eq!(
            resolve_action(DropZone::South, MouseDropAction::Swap),
            WindowDropAction::Insert(Direction::Down),
        );
        assert_eq!(classify_zone(rect(), point(-1.0, 50.0), 0.25), None);
    }

    #[test]
    fn target_zones_keep_their_local_frames() {
        let target = frame(10.0, 20.0, 200.0, 100.0);
        for (zone, expected) in [
            (DropZone::Center, frame(60.0, 45.0, 100.0, 50.0)),
            (DropZone::West, frame(10.0, 20.0, 50.0, 100.0)),
            (DropZone::East, frame(160.0, 20.0, 50.0, 100.0)),
            (DropZone::North, frame(10.0, 20.0, 200.0, 25.0)),
            (DropZone::South, frame(10.0, 95.0, 200.0, 25.0)),
        ] {
            assert_eq!(zone_frame(target, zone, 0.25), expected);
        }
    }

    #[test]
    fn preview_inset_clamps_small_tiles() {
        let intent = hit_test(
            &scene(rect()),
            point(100.0, 50.0),
            0.25,
            MouseDropAction::Swap,
            None,
        )
        .unwrap();
        for (area, expected) in [
            (rect(), frame(4.0, 4.0, 192.0, 92.0)),
            (frame(10.0, 20.0, 6.0, 6.0), frame(14.0, 24.0, 0.0, 0.0)),
        ] {
            assert_eq!(
                preview_frame(DropTarget { intent, preview_area: area }),
                expected
            );
        }
    }

    #[test]
    fn publisher_coalesces_to_newest_motion() {
        let publisher = DragMotionPublisher::default();
        for x in 0..1_000 {
            assert_eq!(
                publisher.publish(DragMotion {
                    point: CGPoint::new(x as f64, 0.0),
                }),
                x == 0
            );
        }
        assert!(publisher.wake_queued());
        assert_eq!(publisher.take_latest().unwrap().point.x, 999.0);
        assert!(!publisher.wake_queued());
        assert!(publisher.publish(DragMotion {
            point: CGPoint::new(1_000.0, 0.0),
        }));
    }

    #[test]
    fn native_tiled_move_targets_pointer_zone_and_commits_once() {
        let target_frame = frame(200.0, 0.0, 100.0, 100.0);
        let moved = frame(10.0, 0.0, 200.0, 100.0);
        let mut actor = native(true, moved, scene(target_frame));
        assert!(motion(&mut actor, 201.0, 50.0));
        let intent = actor.intent().unwrap();
        assert_eq!(intent.action, WindowDropAction::Insert(Direction::Left));
        actor.set_preview(intent, Some(target_frame));
        let preview = preview_frame(actor.target().unwrap());
        assert_eq!(preview.origin, CGPoint::new(204.0, 4.0));
        assert_eq!(preview.size, CGSize::new(92.0, 92.0));
        let commit = actor.finish(MouseButton::Left).unwrap();
        assert_eq!(commit.source.window, w(1));
        assert_eq!(commit.target.unwrap().intent.window, w(2));
        assert!(actor.finish(MouseButton::Left).is_none());
    }

    /// Upstream's `original_tile_edges_offer_keyboard_equivalent_moves`,
    /// retargeted: the dragged tile's own edges offer no move (7936260c
    /// declined). The dragged window's own slot is never a target, edges
    /// included (DR-02), so letting go there arranges it back.
    #[test]
    fn the_dragged_tiles_own_edges_offer_no_move() {
        // Diagonal, so no window lies straight past any edge of the source's tile.
        let scene = scene(frame(220.0, 120.0, 200.0, 100.0));
        for (x, y) in [(1.0, 50.0), (199.0, 50.0), (100.0, 1.0), (100.0, 99.0)] {
            let mut actor = native(true, rect(), scene.clone());
            motion(&mut actor, x, y);
            assert!(actor.intent().is_none(), "({x}, {y}) offered a drop");
            assert!(actor.preview_target().is_none());
            assert!(actor.finish(MouseButton::Left).unwrap().target.is_none());
        }
    }

    #[test]
    fn floating_moves_do_not_preview_the_starting_position() {
        let mut native_drag = native(false, rect(), DragScene::default());
        motion(&mut native_drag, 100.0, 50.0);
        assert!(native_drag.preview_target().is_none());

        let mut modifier_drag = DragActor::new(DragDropSettings::default());
        modifier_drag.begin_modifier(
            source(false),
            MouseButton::Left,
            point(100.0, 50.0),
            MouseAction::Move,
            DragScene::default(),
        );
        assert!(modifier_drag.preview_target().is_none());
        motion(&mut modifier_drag, 110.0, 50.0);
        assert!(modifier_drag.preview_target().is_none());
    }

    /// Upstream's `source_tile_edge_is_preview_only_until_pointer_enters_neighbor`,
    /// retargeted: over its own tile the dragged window previews nothing at
    /// all. The preview is shown exactly while a drop is pending (UI-02), and
    /// a drop into its own slot rearranges nothing.
    #[test]
    fn the_dragged_tiles_own_slot_previews_nothing() {
        let mut drag_scene = scene(frame(200.0, 0.0, 200.0, 100.0));
        drag_scene.source_neighbors[1] = true;
        let mut actor = native(true, rect(), drag_scene.clone());
        motion(&mut actor, 199.0, 50.0);
        assert!(actor.intent().is_none());
        assert!(actor.preview_target().is_none(), "no promise over its own slot");
        assert!(actor.finish(MouseButton::Left).unwrap().target.is_none());

        let mut actor = native(true, rect(), drag_scene);
        motion(&mut actor, 201.0, 50.0);
        assert_eq!(
            actor.intent().unwrap().action,
            WindowDropAction::Insert(Direction::Left)
        );
        let intent = actor.intent().unwrap();
        actor.set_preview(intent, Some(rect()));
        assert!(
            actor.preview_target().is_some(),
            "the neighbour's edge is a drop"
        );
        assert!(!motion(&mut actor, 225.0, 50.0));
        assert_eq!(
            actor.intent().unwrap().action,
            WindowDropAction::Insert(Direction::Left)
        );
        assert!(motion(&mut actor, 199.0, 50.0));
        assert!(actor.intent().is_none());
        assert!(
            actor.preview_target().is_none(),
            "back home, nothing is promised"
        );
        assert!(actor.finish(MouseButton::Left).unwrap().target.is_none());
    }

    /// Upstream's `unavailable_source_tile_edge_does_not_retry_the_same_move`,
    /// retargeted: with no move offered on the dragged tile's own edges there
    /// is nothing for the reactor's resolution loop to retry, and nothing to
    /// commit.
    #[test]
    fn the_dragged_tiles_own_edges_leave_nothing_to_retry() {
        for (x, y) in [(1.0, 50.0), (199.0, 50.0), (100.0, 1.0), (100.0, 99.0)] {
            let mut actor = native(true, rect(), scene_with(vec![]));
            assert!(!motion(&mut actor, x, y), "({x}, {y}) changed the drop");
            assert!(actor.intent().is_none());
            assert!(actor.finish(MouseButton::Left).unwrap().target.is_none());
        }
    }

    #[test]
    fn unavailable_preview_does_not_expose_a_target() {
        // Beside the dragged tile, not over it: its own slot is no target.
        let mut actor = native(true, rect(), scene(frame(200.0, 0.0, 200.0, 100.0)));
        motion(&mut actor, 201.0, 50.0);
        let intent = actor.intent().unwrap();
        actor.set_preview(intent, None);
        assert!(actor.target().is_none());
        assert!(actor.finish(MouseButton::Left).unwrap().target.is_none());
    }

    /// The fallback to the next target holds within the grace band beside the
    /// pointer (DR-02); upstream's took the next target at any distance.
    #[test]
    fn unavailable_nearest_target_falls_back_to_the_next_target() {
        let nearest = w(2);
        let fallback = w(3);
        let scene = scene_with(vec![
            target(2, frame(220.0, 0.0, 200.0, 100.0)),
            target(3, frame(425.0, 0.0, 200.0, 100.0)),
        ]);
        let mut actor = native(true, rect(), scene);
        motion(&mut actor, 418.0, 50.0);
        let intent = actor.intent().unwrap();
        assert_eq!(intent.window, nearest);
        assert!(actor.set_preview(intent, None));
        assert_eq!(actor.intent().unwrap().window, fallback);
    }

    /// Past the grace band the pointer is over nothing: upstream took the
    /// nearest target at any distance, so a drop on empty desktop landed on a
    /// tile across the screen (DR-02).
    #[test]
    fn a_pointer_far_from_every_target_has_no_drop() {
        let scene = scene_with(vec![target(2, frame(220.0, 0.0, 200.0, 100.0))]);
        let mut actor = native(true, rect(), scene);
        motion(&mut actor, 240.0, 115.0);
        assert!(actor.intent().is_some(), "within 24 px of the target's edge");
        motion(&mut actor, 600.0, 400.0);
        assert!(actor.intent().is_none());
        assert!(actor.finish(MouseButton::Left).unwrap().target.is_none());
    }

    /// In the gutter between two targets, as far from both, the first in the
    /// scene wins; the gutter is within the grace band (DR-02).
    #[test]
    fn equidistant_outside_targets_keep_scene_order() {
        let scene = scene_with(vec![
            target(2, frame(0.0, 0.0, 100.0, 100.0)),
            target(3, frame(120.0, 0.0, 100.0, 100.0)),
        ]);
        let point = point(110.0, 50.0);
        assert_eq!(
            hit_test(&scene, point, 0.25, MouseDropAction::Swap, None).unwrap().window,
            w(2)
        );
    }

    #[test]
    fn overlapping_targets_prefer_scene_order() {
        let visible = w(2);
        let scene = scene_with(vec![target(2, rect()), target(3, rect())]);
        let intent =
            hit_test(&scene, point(100.0, 50.0), 0.25, MouseDropAction::Swap, None).unwrap();
        assert_eq!(intent.window, visible);
    }

    #[test]
    fn replacing_scene_invalidates_a_validated_preview() {
        let mut actor = native(true, rect(), scene(frame(200.0, 0.0, 200.0, 100.0)));
        motion(&mut actor, 201.0, 50.0);
        let intent = actor.intent().unwrap();
        actor.set_preview(intent, Some(rect()));
        assert!(actor.target().is_some());

        // Moved, but still within the grace band of the pointer.
        let moved = frame(215.0, 0.0, 200.0, 100.0);
        actor.replace_scene(scene(moved));
        assert!(actor.target().is_none());
        let moved_intent = actor.intent().unwrap();
        assert_eq!(moved_intent.frame, moved);
        actor.set_preview(moved_intent, Some(moved));
        let mut settings = DragDropSettings::default();
        settings.drop_action = MouseDropAction::Stack;
        actor.update_config(settings);
        assert!(actor.intent().is_none());
        assert!(actor.target().is_none());
    }

    #[test]
    fn floating_move_never_builds_a_drop_target() {
        let moved = frame(10.0, 0.0, 200.0, 100.0);
        let mut actor = native(false, moved, scene(rect()));
        motion(&mut actor, 100.0, 50.0);
        assert!(actor.target().is_none());
    }

    #[test]
    fn modifier_space_change_invalidates_origin_drop_state() {
        let destination = SpaceId::new(2);
        let mut actor = DragActor::new(DragDropSettings::default());
        actor.begin_modifier(
            source(true),
            MouseButton::Left,
            point(100.0, 50.0),
            MouseAction::Move,
            scene(frame(200.0, 0.0, 200.0, 100.0)),
        );
        motion(&mut actor, 201.0, 50.0);
        let intent = actor.intent().unwrap();
        actor.set_preview(intent, Some(rect()));
        assert!(actor.target().is_some());

        assert!(actor.update_current_space(Some(destination)));
        assert_eq!(actor.source().unwrap().current_space, Some(destination));
        assert!(actor.intent().is_none());
        assert!(actor.target().is_none());
        // The scene left from the origin display offers nothing on this one.
        motion(&mut actor, 201.0, 50.0);
        assert!(actor.intent().is_none());
        assert!(actor.finish(MouseButton::Left).unwrap().target.is_none());
    }

    /// The fork's `drag_swap` zones, re-homed (DR-01): with the default
    /// fraction the middle half on each axis swaps, and each of the four
    /// triangles running in from the edges inserts on its side. A degenerate
    /// target cannot be divided.
    #[test]
    fn drop_zones_follow_the_cursor_within_the_target() {
        let target = frame(100.0, 100.0, 400.0, 400.0);
        let at = |x: f64, y: f64| {
            classify_zone(target, point(x, y), 0.25)
                .map(|zone| resolve_action(zone, MouseDropAction::Swap))
        };

        // The middle half in each axis swaps.
        assert_eq!(at(300.0, 300.0), Some(WindowDropAction::Swap));
        assert_eq!(at(210.0, 210.0), Some(WindowDropAction::Swap));

        // Each edge triangle inserts on that side.
        assert_eq!(at(300.0, 110.0), Some(WindowDropAction::Insert(Direction::Up)));
        assert_eq!(
            at(490.0, 300.0),
            Some(WindowDropAction::Insert(Direction::Right))
        );
        assert_eq!(at(300.0, 490.0), Some(WindowDropAction::Insert(Direction::Down)));
        assert_eq!(at(110.0, 300.0), Some(WindowDropAction::Insert(Direction::Left)));

        // A degenerate target cannot be divided.
        assert_eq!(
            classify_zone(frame(0.0, 0.0, 0.0, 0.0), point(0.0, 0.0), 0.25),
            None
        );
    }

    /// The fork's `drag_swap::edge_direction`, re-homed as `classify_edge`
    /// (DR-06): for a drop from another display the whole target is divided
    /// into four triangles by its diagonals, and the exact middle still
    /// answers something.
    #[test]
    fn edge_direction_divides_the_whole_target_into_four_triangles() {
        let target = frame(100.0, 100.0, 400.0, 400.0);
        let at = |x: f64, y: f64| classify_edge(target, point(x, y));

        assert_eq!(at(300.0, 150.0), Some(DropZone::North));
        assert_eq!(at(450.0, 300.0), Some(DropZone::East));
        assert_eq!(at(300.0, 450.0), Some(DropZone::South));
        assert_eq!(at(150.0, 300.0), Some(DropZone::West));
        assert_eq!(at(300.0, 300.0), Some(DropZone::East));
        assert_eq!(at(50.0, 300.0), None, "outside the target");
    }

    /// Dragged onto another display, a target's whole face is edge zones: a
    /// swap between two trees does not exist, so even its middle inserts
    /// (DR-06).
    #[test]
    fn a_target_on_another_display_offers_only_inserts() {
        let elsewhere = SpaceId::new(2);
        let mut actor = native(true, rect(), DragScene::default());
        assert!(actor.update_current_space(Some(elsewhere)));
        actor.replace_scene(scene_with(vec![DragSceneTarget {
            window: w(2),
            space: elsewhere,
            frame: frame(1000.0, 0.0, 400.0, 400.0),
        }]));
        motion(&mut actor, 1200.0, 200.0);
        assert!(matches!(
            actor.intent().unwrap().action,
            WindowDropAction::Insert(_)
        ));
        motion(&mut actor, 1010.0, 200.0);
        // A different zone of the same target waits out the dwell.
        std::thread::sleep(ZONE_DWELL);
        motion(&mut actor, 1010.0, 200.0);
        assert_eq!(
            actor.intent().unwrap().action,
            WindowDropAction::Insert(Direction::Left)
        );
    }

    /// A sample on the other side of a zone boundary of the same target does
    /// not move the drop; a pointer that stays there does, after the dwell
    /// (DR-06).
    #[test]
    fn a_zone_change_waits_out_the_dwell() {
        let mut actor = native(true, rect(), scene(frame(200.0, 0.0, 400.0, 400.0)));
        motion(&mut actor, 210.0, 200.0);
        assert_eq!(
            actor.intent().unwrap().action,
            WindowDropAction::Insert(Direction::Left)
        );
        assert!(!motion(&mut actor, 400.0, 200.0), "one sample in the middle");
        assert_eq!(
            actor.intent().unwrap().action,
            WindowDropAction::Insert(Direction::Left)
        );
        std::thread::sleep(ZONE_DWELL);
        assert!(motion(&mut actor, 400.0, 200.0));
        assert_eq!(actor.intent().unwrap().action, WindowDropAction::Swap);
    }

    #[test]
    fn stack_scene_resolves_every_zone_to_swap() {
        let mut scene = scene(rect());
        scene.action_override = Some(WindowDropAction::Swap);
        for point in [point(1.0, 50.0), point(100.0, 50.0)] {
            let intent = hit_test(&scene, point, 0.25, MouseDropAction::Stack, None).unwrap();
            assert_eq!(intent.action, WindowDropAction::Swap);
        }
    }

    #[test]
    fn cancellation_identifies_native_and_modifier_sessions() {
        let mut moved = source(false);
        moved.last_frame = frame(20.0, 20.0, 200.0, 100.0);
        let mut actor = native(false, moved.last_frame, DragScene::default());
        assert_eq!(actor.cancel().unwrap().kind, DragKind::NativeMove);

        actor.begin_modifier(
            moved,
            MouseButton::Left,
            point(10.0, 10.0),
            MouseAction::Move,
            DragScene::default(),
        );
        assert_eq!(actor.cancel().unwrap().kind, DragKind::ModifierMove);
    }

    #[test]
    fn only_the_owning_button_finishes_a_modifier_drag() {
        let mut actor = DragActor::new(DragDropSettings::default());
        actor.begin_modifier(
            source(true),
            MouseButton::Left,
            point(10.0, 10.0),
            MouseAction::Move,
            DragScene::default(),
        );

        assert!(actor.finish(MouseButton::Right).is_none());
        assert!(actor.is_active());
        assert!(actor.finish(MouseButton::Left).is_some());
        assert!(!actor.is_active());
    }
}
