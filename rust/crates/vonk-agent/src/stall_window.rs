//! Work ends only when its progress stops advancing, never on elapsed time.
//!
//! One rule at two scales:
//! - [`StallWindow`]: an order ends only when its reported progress (bytes,
//!   items, phase; see [`OperationProgress::advanced_from`]) stops advancing
//!   for a whole window. Lease renewals, retries and elapsed time are not
//!   progress.
//! - [`Inactivity`]: a transfer ends only when no bytes (or other progress)
//!   moved for a whole window. It is the transport's bound and never a total:
//!   its expiry is a retryable [`Stalled`] observation that names the window
//!   and the bytes that did move.
//!
//! A wait for a slot is waiting: start no window until the slot is in hand.
//! A peer verifying a complete upload gets a longer, still-bounded peer-wait
//! window ([`Inactivity::wait_on_peer`]) so verification outlives a single
//! transfer window without allowing a silent peer to hold the wait forever.

use std::{
    future::Future,
    sync::{
        Arc,
        atomic::{AtomicBool, AtomicU64, Ordering},
    },
    task::Poll,
    time::Duration,
};

use futures_util::{Stream, StreamExt};
use tokio::time::Instant;
use vonk_agent_protocol::OperationProgress;

pub(crate) struct StallWindow {
    window: Duration,
    anchor: Instant,
    last: Option<OperationProgress>,
    /// Whether the progress moved past an earlier snapshot, not merely appeared.
    progressed: bool,
}

impl StallWindow {
    pub(crate) fn new(window: Duration) -> Self {
        Self {
            window,
            anchor: Instant::now(),
            last: None,
            progressed: false,
        }
    }

    /// Sample the order's progress; the window restarts when it advanced.
    pub(crate) fn observe(&mut self, current: Option<OperationProgress>) {
        if let Some(current) = current
            && current.advanced_from(self.last.as_ref())
        {
            self.anchor = Instant::now();
            self.progressed |= self.last.is_some();
            self.last = Some(current);
        }
    }

    /// The stall instant once the order has progressed past its first
    /// snapshot; `None` while it has not.
    pub(crate) fn progressed_deadline(&self) -> Option<Instant> {
        self.progressed.then(|| self.deadline())
    }

    /// The instant the order counts as stalled unless it progresses first.
    pub(crate) fn deadline(&self) -> Instant {
        self.anchor + self.window
    }

    /// Resolve once a full window passes without progress.
    pub(crate) async fn stalled(&mut self, progress: impl Fn() -> Option<OperationProgress>) {
        let sample = (self.window / 4).max(Duration::from_millis(10));
        loop {
            self.observe(progress());
            let now = Instant::now();
            if now >= self.deadline() {
                return;
            }
            tokio::time::sleep_until(self.deadline().min(now + sample)).await;
        }
    }
}

/// A transfer made no progress for a whole inactivity window.
#[derive(Debug, Clone, Copy, PartialEq, Eq, thiserror::Error)]
#[error("no transfer progress for {} s after {bytes} bytes", window.as_secs())]
pub struct Stalled {
    pub window: Duration,
    pub bytes: u64,
}

/// How many inactivity windows a peer may take to verify and answer after the
/// full upload body has arrived. Long enough for large-archive verification,
/// yet strictly bounded so a silent peer cannot hold the transfer forever.
pub const PEER_WAIT_WINDOWS: u32 = 8;

/// The inactivity bound of one transfer: `window` after its latest progress.
///
/// Cheap to clone and shared across threads, so a body stream, a blocking
/// worker and the awaiting task observe and check the same window.
#[derive(Clone, Debug)]
pub struct Inactivity {
    window: Duration,
    peer_window: Duration,
    origin: Instant,
    /// Nanoseconds after `origin` of the latest progress.
    last: Arc<AtomicU64>,
    bytes: Arc<AtomicU64>,
    /// The full upload body has been sent; the peer has `peer_window` to answer.
    waiting: Arc<AtomicBool>,
}

impl Inactivity {
    pub fn new(window: Duration) -> Self {
        Self {
            window,
            peer_window: window.saturating_mul(PEER_WAIT_WINDOWS),
            origin: Instant::now(),
            last: Arc::new(AtomicU64::new(0)),
            bytes: Arc::new(AtomicU64::new(0)),
            waiting: Arc::new(AtomicBool::new(false)),
        }
    }

    pub fn window(&self) -> Duration {
        self.window
    }

    /// The bound applied while waiting for a peer to verify and answer a
    /// complete upload ([`Self::wait_on_peer`]).
    pub fn peer_window(&self) -> Duration {
        self.peer_window
    }

    fn active_window(&self) -> Duration {
        if self.waiting.load(Ordering::Acquire) {
            self.peer_window
        } else {
            self.window
        }
    }

    /// Progress other than bytes (an item, a phase): the window restarts.
    pub fn observe(&self) {
        let elapsed = u64::try_from(self.origin.elapsed().as_nanos()).unwrap_or(u64::MAX);
        self.last.fetch_max(elapsed, Ordering::AcqRel);
        self.waiting.store(false, Ordering::Release);
    }

    /// `amount` bytes moved: the window restarts. Zero bytes are no progress.
    pub fn observe_bytes(&self, amount: u64) {
        if amount > 0 {
            self.bytes.fetch_add(amount, Ordering::AcqRel);
            self.observe();
        }
    }

    pub fn bytes(&self) -> u64 {
        self.bytes.load(Ordering::Acquire)
    }

    /// The instant the transfer counts as stalled unless it progresses first.
    pub fn deadline(&self) -> Instant {
        // Load `waiting` before `last` to pair with `observe()`'s store order
        // (`last` then `waiting = false` Release), so a reader that observes
        // `waiting == false` is guaranteed to observe the updated `last`.
        let window = self.active_window();
        let last = self.last.load(Ordering::Acquire);
        self.origin + Duration::from_nanos(last) + window
    }

    /// The upload is complete and its peer is verifying it: wait up to
    /// [`Self::peer_window`] for the answer rather than stalling after a single
    /// transfer window. Any later progress restarts the normal window.
    pub fn wait_on_peer(&self) {
        self.waiting.store(true, Ordering::Release);
    }

    pub fn expired(&self) -> bool {
        Instant::now() >= self.deadline()
    }

    /// The evidence of this window's expiry.
    pub fn stalled(&self) -> Stalled {
        Stalled {
            window: self.active_window(),
            bytes: self.bytes(),
        }
    }

    /// Resolve once the active inactivity window passes without progress.
    pub async fn idle(&self) {
        loop {
            let deadline = self.deadline();
            let now = Instant::now();
            if now >= deadline {
                return;
            }
            // Cap each sleep at `window` so later progress that leaves
            // peer-wait mode cannot be missed behind a longer peer-wait sleep.
            tokio::time::sleep_until(deadline.min(now + self.window)).await;
        }
    }

    /// Run `work` while it progresses; end it once it stalls for a window.
    pub async fn bound<F: Future>(&self, work: F) -> Result<F::Output, Stalled> {
        tokio::select! {
            biased;
            output = work => Ok(output),
            () = self.idle() => Err(self.stalled()),
        }
    }

    /// Count every chunk of this `length`-byte upload body as progress; once
    /// it is fully sent, wait on the peer that received it. (A transport that
    /// stops reading at the declared length never polls the stream's end.)
    pub fn observe_upload<S, B, E>(
        &self,
        body: S,
        length: u64,
    ) -> impl Stream<Item = Result<B, E>> + use<S, B, E>
    where
        S: Stream<Item = Result<B, E>>,
        B: AsRef<[u8]>,
    {
        let sent = self.clone();
        let complete = self.clone();
        let mut remaining = length;
        body.inspect(move |chunk| {
            if let Ok(chunk) = chunk {
                let bytes = chunk.as_ref().len() as u64;
                sent.observe_bytes(bytes);
                remaining = remaining.saturating_sub(bytes);
                if remaining == 0 {
                    sent.wait_on_peer();
                }
            }
        })
        .chain(futures_util::stream::poll_fn(move |_| {
            complete.wait_on_peer();
            Poll::Ready(None)
        }))
    }
}

#[cfg(test)]
mod tests;
