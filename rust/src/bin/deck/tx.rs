//! Bounded client-to-host writer. Neither the UI nor the decoder writes to TCP.
use deckdisplay::*;
use std::collections::VecDeque;
use std::io;
use std::net::{Shutdown, TcpStream};
use std::sync::{Arc, Condvar, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

const TX_LIMIT: usize = 256 * 1024;
const MOTION_LIMIT: usize = 8 * 1024;
const CLOSE_GRACE: Duration = Duration::from_millis(350);

#[derive(Debug, PartialEq, Eq)]
enum Push {
    Queued,
    Dropped,
    Overflow,
}

struct Packet {
    kind: u8,
    data: Vec<u8>,
}

fn motion_key(kind: u8, data: &[u8]) -> Option<(u8, u8)> {
    if kind == DD_MSG_INPUT
        && data.len() == DD_INPUT_EVENT_SIZE
        && matches!(data[0], DD_IN_TOUCH_MOVE | DD_IN_MOUSE_ABS)
    {
        Some((data[0], data[1]))
    } else {
        None
    }
}

#[derive(Default)]
struct Pending {
    packets: VecDeque<Packet>,
    bytes: usize,
    aborted: bool,
    closing: Option<Instant>,
}

impl Pending {
    fn push(&mut self, kind: u8, data: &[u8]) -> Push {
        let motion = motion_key(kind, data);
        if let Some(key) = motion {
            if let Some(tail) = self.packets.back_mut() {
                if motion_key(tail.kind, &tail.data) == Some(key) {
                    tail.data.copy_from_slice(data);
                    return Push::Queued;
                }
            }
        }
        let bytes = DD_HEADER_SIZE + data.len();
        if self.bytes.saturating_add(bytes)
            > if motion.is_some() {
                MOTION_LIMIT
            } else {
                TX_LIMIT
            }
        {
            return if motion.is_some() || kind == DD_MSG_STATS {
                Push::Dropped
            } else {
                Push::Overflow
            };
        }
        self.packets.push_back(Packet {
            kind,
            data: data.to_vec(),
        });
        self.bytes += bytes;
        Push::Queued
    }

    fn pop(&mut self) -> Option<Packet> {
        let packet = self.packets.pop_front()?;
        self.bytes -= DD_HEADER_SIZE + packet.data.len();
        Some(packet)
    }
}

type SharedQueue = Arc<(Mutex<Pending>, Condvar)>;

fn drain(queue: &SharedQueue, mut transmit: impl FnMut(&Packet) -> io::Result<()>) {
    let (lock, ready) = &**queue;
    loop {
        let packet = {
            let mut pending = lock.lock().unwrap();
            loop {
                if pending.aborted
                    || pending
                        .closing
                        .is_some_and(|deadline| Instant::now() >= deadline)
                {
                    return;
                }
                if let Some(packet) = pending.pop() {
                    break packet;
                }
                if pending.closing.is_some() {
                    return;
                }
                pending = ready.wait(pending).unwrap();
            }
        };
        // Popped packets are immutable: never replace anything already being written.
        if transmit(&packet).is_err() {
            return;
        }
    }
}

pub struct Tx {
    queue: SharedQueue,
    control_socket: TcpStream,
    worker: Option<JoinHandle<()>>,
    graceful: bool,
}

impl Tx {
    pub fn start(stream: &TcpStream) -> io::Result<Self> {
        let control_socket = stream.try_clone()?;
        let mut writer = stream.try_clone()?;
        let queue: SharedQueue = Arc::default();
        let receiver = queue.clone();
        let worker = thread::Builder::new()
            .name("deck-tcp-writer".into())
            .spawn(move || {
                drain(&receiver, |p| send(&mut writer, p.kind, 0, &p.data));
                let _ = writer.shutdown(Shutdown::Both);
            })?;
        Ok(Self {
            queue,
            control_socket,
            worker: Some(worker),
            graceful: false,
        })
    }

    pub fn enqueue(&self, kind: u8, data: &[u8]) {
        let (lock, ready) = &*self.queue;
        let mut pending = lock.lock().unwrap();
        if pending.aborted || pending.closing.is_some() {
            return;
        }
        match pending.push(kind, data) {
            Push::Queued => ready.notify_one(),
            Push::Dropped => {}
            Push::Overflow => {
                // It is worse to silently lose a release than to close the
                // session and let the host release all held input.
                pending.aborted = true;
                ready.notify_one();
                drop(pending);
                let _ = self.control_socket.shutdown(Shutdown::Both);
            }
        }
    }

    pub fn finish(mut self, reason: &str) -> Option<JoinHandle<()>> {
        self.enqueue(DD_MSG_BYE, reason.as_bytes());
        let (lock, ready) = &*self.queue;
        lock.lock().unwrap().closing = Some(Instant::now() + CLOSE_GRACE);
        ready.notify_one();
        self.graceful = true;
        self.worker.take()
    }
}

impl Drop for Tx {
    fn drop(&mut self) {
        if !self.graceful {
            let (lock, ready) = &*self.queue;
            lock.lock().unwrap().aborted = true;
            ready.notify_one();
            let _ = self.control_socket.shutdown(Shutdown::Both);
        }
    }
}

#[derive(Default)]
pub struct IdrRetry {
    due: Option<u64>,
    attempts: u32,
}

impl IdrRetry {
    pub fn failed(&mut self, now: u64) -> bool {
        if self.due.is_none() {
            self.due = Some(now);
        }
        self.poll(now)
    }

    pub fn poll(&mut self, now: u64) -> bool {
        if self.due.is_some_and(|due| now >= due) {
            self.due = Some(now.saturating_add(1_500_000 << self.attempts));
            self.attempts = (self.attempts + 1).min(3);
            true
        } else {
            false
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::mpsc;

    fn input(q: &mut Pending, kind: u8, id: u8, pressed: bool, value: i32) -> Push {
        let mut packet = [0; DD_INPUT_EVENT_SIZE];
        packet[..4].copy_from_slice(&[kind, id, u8::from(pressed), 0]);
        packet[4..8].copy_from_slice(&value.to_le_bytes());
        q.push(DD_MSG_INPUT, &packet)
    }

    fn event(p: Packet) -> (u8, u8, u8, u32) {
        (p.data[0], p.data[1], p.data[2], le32(&p.data[4..]))
    }

    #[test]
    fn slow_writer_merges_only_adjacent_absolute_moves_and_preserves_input_order() {
        let mut q = Pending::default();
        input(&mut q, DD_IN_TOUCH_DOWN, 1, true, 0);
        for value in 1..=10_000 {
            input(&mut q, DD_IN_TOUCH_MOVE, 1, true, value);
        }
        input(&mut q, DD_IN_TOUCH_MOVE, 2, true, 7);
        input(&mut q, DD_IN_TOUCH_UP, 1, false, 10_000);
        input(&mut q, DD_IN_MOUSE_ABS, 0, false, 44);
        input(&mut q, DD_IN_MOUSE_BUTTON, 1, true, 0);
        input(&mut q, DD_IN_MOUSE_ABS, 0, false, 88);
        input(&mut q, DD_IN_MOUSE_BUTTON, 1, false, 0);
        assert_eq!(
            std::iter::from_fn(|| q.pop())
                .map(event)
                .collect::<Vec<_>>(),
            vec![
                (DD_IN_TOUCH_DOWN, 1, 1, 0),
                (DD_IN_TOUCH_MOVE, 1, 1, 10_000),
                (DD_IN_TOUCH_MOVE, 2, 1, 7),
                (DD_IN_TOUCH_UP, 1, 0, 10_000),
                (DD_IN_MOUSE_ABS, 0, 0, 44),
                (DD_IN_MOUSE_BUTTON, 1, 1, 0),
                (DD_IN_MOUSE_ABS, 0, 0, 88),
                (DD_IN_MOUSE_BUTTON, 1, 0, 0)
            ]
        );
    }

    #[test]
    fn motion_cannot_crowd_out_button_release_or_overflow_the_queue() {
        let mut q = Pending::default();
        for i in 0..20_000 {
            input(&mut q, DD_IN_TOUCH_MOVE, (i % 2) as u8, true, i);
        }
        assert!(q.bytes <= MOTION_LIMIT);
        assert_eq!(input(&mut q, DD_IN_KEY, 0, false, 42), Push::Queued);
        assert_eq!(q.packets.back().unwrap().data[0], DD_IN_KEY);
        assert!((0..20_000).any(|_| input(&mut q, DD_IN_KEY, 0, true, 42) == Push::Overflow));
        assert!(q.bytes <= TX_LIMIT);
    }

    #[test]
    fn a_blocked_write_does_not_lock_queue_or_let_the_inflight_packet_change() {
        let queue: SharedQueue = Arc::default();
        input(&mut queue.0.lock().unwrap(), DD_IN_MOUSE_ABS, 0, false, 101);
        let writer_queue = queue.clone();
        let (enter, writing) = mpsc::channel();
        let (unblock, release) = mpsc::channel();
        let writer = thread::spawn(move || {
            let mut first = true;
            let mut packets = vec![];
            drain(&writer_queue, |p| {
                if first {
                    first = false;
                    enter.send(()).unwrap();
                    release.recv_timeout(Duration::from_secs(2)).unwrap();
                }
                packets.push(le32(&p.data[4..]));
                Ok(())
            });
            packets
        });
        writing.recv_timeout(Duration::from_secs(2)).unwrap();
        {
            let mut q = queue
                .0
                .try_lock()
                .expect("socket writer held the queue while stalled");
            input(&mut q, DD_IN_MOUSE_ABS, 0, false, 102);
            input(&mut q, DD_IN_MOUSE_ABS, 0, false, 103);
            q.closing = Some(Instant::now() + Duration::from_secs(2));
        }
        unblock.send(()).unwrap();
        assert_eq!(writer.join().unwrap(), [101, 103]);
    }

    #[test]
    fn idr_requests_back_off_and_reset_after_recovery() {
        let mut retry = IdrRetry::default();
        let mut now = 1000;
        assert!(!retry.poll(now));
        assert!(retry.failed(now));
        for interval in [1_500_000, 3_000_000, 6_000_000, 12_000_000, 12_000_000] {
            now += interval;
            assert!(!retry.failed(now - 1));
            assert!(retry.poll(now));
        }
        retry = IdrRetry::default();
        assert!(!retry.poll(now + 12_000_000));
        assert!(retry.failed(now));
    }
}
