use std::sync::Arc;
use std::sync::atomic::{AtomicU32, Ordering};

use dashmap::DashMap;
use objc2_core_foundation::CGRect;
use serde::{Deserialize, Serialize};

use crate::actor::reactor::transaction_manager::TransactionId;
use crate::sys::geometry::SameAs;
use crate::sys::trace::{Rect, rect_from, rect_to};
use crate::sys::window_server::WindowServerId;

#[derive(Clone, Copy, Debug, Default)]
enum FrameWrite {
    #[default]
    Idle,
    Pending(CGRect),
    Failed,
    Settled {
        target: CGRect,
        observed: CGRect,
    },
}

#[derive(Clone, Copy, Debug, Default)]
pub struct TxRecord {
    pub txid: TransactionId,
    write: FrameWrite,
    /// When the pending write was sent, by the recorder's clock, so a write
    /// the app never answers stops standing for the frame it asked for
    /// (LE-08). Not recorded in a trace's header: a restored write is taken
    /// as just sent.
    sent_at: Option<std::time::Instant>,
}

/// How long a write may go unanswered before it no longer counts as asked:
/// apps answer in tens of milliseconds, and one swallowed while macOS changes
/// the displays is never answered at all. Left on the books, it made every
/// later arrange skip the window as already requested, and two TextEdits sat
/// over each other at the frames macOS had cascaded them to (`fast-churn`).
pub const UNANSWERED_WRITE: std::time::Duration = std::time::Duration::from_secs(1);

impl TxRecord {
    /// How long the pending write has gone unanswered, if one is pending.
    pub fn target_age(self) -> Option<std::time::Duration> {
        self.target()?;
        Some(crate::sys::trace::now().saturating_duration_since(self.sent_at?))
    }

    /// Whether the pending write has gone unanswered past `UNANSWERED_WRITE`.
    pub fn unanswered(self) -> bool { self.target_age().is_some_and(|age| age > UNANSWERED_WRITE) }

    pub fn target(self) -> Option<CGRect> {
        match self.write {
            FrameWrite::Pending(frame) => Some(frame),
            _ => None,
        }
    }

    pub fn covers(self, desired: CGRect, current: CGRect) -> bool {
        match self.write {
            FrameWrite::Idle => current.same_as(desired),
            FrameWrite::Pending(target) => target.same_as(desired) && !self.unanswered(),
            FrameWrite::Failed => false,
            FrameWrite::Settled { target, observed } => {
                target.same_as(desired) && observed.same_as(current)
            }
        }
    }

    pub fn needs_full_retry(self) -> bool { matches!(self.write, FrameWrite::Failed) }

    pub fn refused(self, desired: CGRect, current: CGRect) -> bool {
        matches!(self.write, FrameWrite::Settled { target, observed }
            if !target.same_as(observed) && self.covers(desired, current))
    }
}

#[derive(Debug, Default)]
struct Transactions {
    records: DashMap<WindowServerId, TxRecord>,
    sequence: AtomicU32,
}

/// Shared frame-write state. A batch may share an ID across windows.
#[derive(Clone, Default, Debug)]
pub struct WindowTxStore(Arc<Transactions>);

impl WindowTxStore {
    pub fn new() -> Self { Self::default() }

    pub fn next_id(&self) -> TransactionId {
        // Zero is reserved for writes to windows with no server identity.
        let id = self.0.sequence.fetch_add(1, Ordering::Relaxed).wrapping_add(1);
        TransactionId::new(if id == 0 {
            self.0.sequence.fetch_add(1, Ordering::Relaxed).wrapping_add(1)
        } else {
            id
        })
    }

    pub fn begin(&self, id: WindowServerId, target: Option<CGRect>) -> TransactionId {
        let mut record = self.0.records.entry(id).or_default();
        let txid = self.next_id();
        *record = TxRecord {
            txid,
            write: target.map_or(FrameWrite::Idle, FrameWrite::Pending),
            sent_at: target.map(|_| crate::sys::trace::now()),
        };
        txid
    }

    pub fn insert(&self, id: WindowServerId, txid: TransactionId, target: CGRect) {
        self.0.records.insert(id, TxRecord {
            txid,
            write: FrameWrite::Pending(target),
            sent_at: Some(crate::sys::trace::now()),
        });
    }

    /// Moves the pending write's send time back by `by`, as if it had been
    /// waiting that long. For the reactor's tests.
    #[cfg(test)]
    pub fn backdate_target(&self, id: &WindowServerId, by: std::time::Duration) {
        if let Some(mut record) = self.0.records.get_mut(id)
            && let Some(at) = record.sent_at
        {
            record.sent_at = at.checked_sub(by);
        }
    }

    pub fn get(&self, id: &WindowServerId) -> Option<TxRecord> {
        self.0.records.get(id).map(|entry| *entry)
    }

    pub fn remove(&self, id: &WindowServerId) { self.0.records.remove(id); }

    pub fn clear_target(&self, id: &WindowServerId) {
        if let Some(mut record) = self.0.records.get_mut(id)
            && !record.needs_full_retry()
        {
            record.write = FrameWrite::Idle;
        }
    }

    pub fn clear_target_if_current(&self, id: &WindowServerId, txid: TransactionId) {
        if let Some(mut record) = self.0.records.get_mut(id)
            && record.txid == txid
            && !record.needs_full_retry()
        {
            record.write = FrameWrite::Idle;
        }
    }

    pub fn fail(&self, id: WindowServerId, txid: TransactionId) {
        if let Some(mut record) = self.0.records.get_mut(&id)
            && record.txid == txid
        {
            record.write = FrameWrite::Failed;
        }
    }

    pub fn acknowledge(&self, id: WindowServerId, txid: TransactionId, observed: CGRect) {
        if let Some(mut record) = self.0.records.get_mut(&id)
            && record.txid == txid
            && let FrameWrite::Pending(target) | FrameWrite::Settled { target, .. } = record.write
        {
            record.write = FrameWrite::Settled { target, observed };
        }
    }

    /// Every window's last transaction and write state, and the sequence the
    /// next id comes from, for a trace header: a replay must issue the ids
    /// live issued, or it discards the frame reports live accepted.
    pub fn snapshot(&self) -> TxSnapshot {
        let mut entries: Vec<TxSnapshotEntry> = self
            .0
            .records
            .iter()
            .map(|entry| {
                let (target, observed, failed) = match entry.value().write {
                    FrameWrite::Idle => (None, None, false),
                    FrameWrite::Pending(target) => (Some(rect_to(target)), None, false),
                    FrameWrite::Failed => (None, None, true),
                    FrameWrite::Settled { target, observed } => {
                        (Some(rect_to(target)), Some(rect_to(observed)), false)
                    }
                };
                TxSnapshotEntry {
                    window: *entry.key(),
                    txid: entry.value().txid,
                    target,
                    observed,
                    failed,
                }
            })
            .collect();
        entries.sort_by_key(|entry| entry.window.as_u32());
        TxSnapshot {
            sequence: Some(self.0.sequence.load(Ordering::Relaxed)),
            entries,
        }
    }

    /// Puts back what `snapshot` took, in place of whatever the store holds.
    /// A header written before the ids came from one sequence has none, and
    /// the sequence then resumes past every id it restores, so no write of
    /// the replay's reuses one.
    pub fn restore(&self, snapshot: &TxSnapshot) {
        self.0.records.clear();
        for entry in &snapshot.entries {
            let write = match (entry.target, entry.observed, entry.failed) {
                (_, _, true) => FrameWrite::Failed,
                (Some(target), Some(observed), false) => FrameWrite::Settled {
                    target: rect_from(target),
                    observed: rect_from(observed),
                },
                (Some(target), None, false) => FrameWrite::Pending(rect_from(target)),
                (None, _, false) => FrameWrite::Idle,
            };
            let sent_at = matches!(write, FrameWrite::Pending(_)).then(crate::sys::trace::now);
            self.0.records.insert(entry.window, TxRecord {
                txid: entry.txid,
                write,
                sent_at,
            });
        }
        let sequence = snapshot.sequence.unwrap_or_else(|| {
            snapshot.entries.iter().map(|entry| entry.txid.get()).max().unwrap_or(0)
        });
        self.0.sequence.store(sequence, Ordering::Relaxed);
    }

    #[cfg(test)]
    fn next_txid(&self, id: WindowServerId) -> TransactionId { self.begin(id, None) }

    #[cfg(test)]
    pub fn set_last_txid(&self, id: WindowServerId, txid: TransactionId) {
        self.0.records.insert(id, TxRecord {
            txid,
            write: FrameWrite::Idle,
            sent_at: None,
        });
    }

    #[cfg(test)]
    pub fn last_txid(&self, id: &WindowServerId) -> TransactionId {
        self.get(id).map(|record| record.txid).unwrap_or_default()
    }
}

/// The transaction store in a trace header (TR-05).
#[derive(Clone, Debug, Default, Serialize, Deserialize)]
pub struct TxSnapshot {
    /// The sequence the next id is drawn from. `None` in the headers this fork
    /// wrote before the merge, when ids were counted per window; those headers
    /// are a bare list of entries.
    #[serde(default)]
    pub sequence: Option<u32>,
    pub entries: Vec<TxSnapshotEntry>,
}

/// One window's transaction state in a trace header. `window`, `txid` and
/// `target` are the fields the fork's headers always had.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct TxSnapshotEntry {
    pub window: WindowServerId,
    pub txid: TransactionId,
    /// The frame of the last write: pending, or settled at `observed`.
    pub target: Option<Rect>,
    /// Where the app said the window ended up, once it answered the write.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub observed: Option<Rect>,
    /// The app reported that it could not apply the write.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub failed: bool,
}

#[cfg(test)]
mod tests {
    use objc2_core_foundation::{CGPoint, CGRect, CGSize};

    use super::*;

    #[test]
    fn clear_target_keeps_last_txid_and_fences_retired_presentations() {
        let store = WindowTxStore::new();
        let wsid = WindowServerId::new(1);
        let target = CGRect::new(CGPoint::new(10.0, 20.0), CGSize::new(30.0, 40.0));
        let txid = store.next_txid(wsid);
        store.insert(wsid, txid, target);
        assert_eq!(txid, TransactionId::default().next());
        assert_eq!(store.get(&wsid).unwrap().target(), Some(target));

        store.clear_target(&wsid);

        let record = store.get(&wsid).expect("tx record should exist");
        assert_eq!(record.txid, txid);
        assert_eq!(record.target(), None);

        let newer = store.next_txid(wsid);
        store.insert(wsid, newer, target);
        store.clear_target_if_current(&wsid, txid);
        assert_eq!(
            store.get(&wsid).unwrap().target(),
            Some(target),
            "late retirement must preserve the new target"
        );
        store.clear_target_if_current(&wsid, newer);
        assert_eq!(store.get(&wsid).unwrap().target(), None);
        assert_eq!(store.last_txid(&wsid), newer);
    }

    #[test]
    fn next_txid_advances_after_clearing_target() {
        let store = WindowTxStore::new();
        let wsid = WindowServerId::new(2);

        let txid_1 = store.next_txid(wsid);
        let target = CGRect::new(CGPoint::new(1.0, 2.0), CGSize::new(3.0, 4.0));
        store.insert(wsid, txid_1, target);
        store.clear_target(&wsid);

        let txid_2 = store.next_txid(wsid);
        assert_eq!(txid_2, txid_1.next());
    }

    #[test]
    fn set_last_txid_clears_any_stale_target() {
        let store = WindowTxStore::new();
        let wsid = WindowServerId::new(3);
        let txid_1 = store.next_txid(wsid);
        let target = CGRect::new(CGPoint::new(5.0, 6.0), CGSize::new(7.0, 8.0));
        store.insert(wsid, txid_1, target);

        let txid_2 = txid_1.next();
        store.set_last_txid(wsid, txid_2);

        let record = store.get(&wsid).expect("tx record should exist");
        assert_eq!(record.txid, txid_2);
        assert_eq!(record.target(), None);
    }
}
