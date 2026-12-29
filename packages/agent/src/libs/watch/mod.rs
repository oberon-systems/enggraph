use std::collections::{BTreeSet, HashMap, HashSet};
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc as channel, Arc};
use std::thread;
use std::time::{Duration, Instant};

use notify::{recommended_watcher, EventKind, RecommendedWatcher, RecursiveMode, Watcher};
use tokio::sync::mpsc;
use tokio_tungstenite::tungstenite::Message;

use crate::libs::confine::{is_denied, Refusal, Root};
use crate::libs::exports::Export;
use crate::libs::git;
use crate::libs::protocol::{changed, moved, resync};
use crate::libs::walk;

const TICK: Duration = Duration::from_millis(200);
const DEBOUNCE: Duration = Duration::from_secs(1);
// Past this a list of paths says less than asking for a full pass does.
const MAX_PATHS: usize = 1000;
// Listings here hash nothing, so no file is read and no size limit applies.
const NOT_READ: u64 = 0;
const HEAD: &str = "HEAD";

/// The watch over a set of exports, on a thread of its own, until it is dropped.
pub struct Watch {
    stop: Arc<AtomicBool>,
}

impl Watch {
    pub fn start(exports: &[Export], skip: &[String], out: mpsc::Sender<Message>) -> Self {
        let stop = Arc::new(AtomicBool::new(false));
        let roots: Vec<(String, Root)> = exports
            .iter()
            .map(|export| (export.name.clone(), Root::new(&export.path)))
            .collect();
        let skip: HashSet<String> = skip.iter().cloned().collect();
        let stopping = Arc::clone(&stop);
        thread::spawn(move || run(roots, &skip, &out, &stopping));
        Self { stop }
    }
}

impl Drop for Watch {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
    }
}

#[derive(Default)]
struct Owed {
    paths: HashMap<String, BTreeSet<String>>,
    resync: HashSet<String>,
    heads: BTreeSet<String>,
}

impl Owed {
    fn note(&mut self, export: &str, path: String) {
        let paths = self.paths.entry(export.to_owned()).or_default();
        paths.insert(path);
        if paths.len() > MAX_PATHS {
            self.paths.remove(export);
            self.resync.insert(export.to_owned());
        }
    }

    // What finds no room waits here, merged, however long nobody takes it.
    fn flush(&mut self, out: &mpsc::Sender<Message>) -> bool {
        for export in std::mem::take(&mut self.resync) {
            self.paths.remove(&export);
            if !offer(out, resync(&export)) {
                self.resync.insert(export);
            }
        }
        for export in std::mem::take(&mut self.heads) {
            if !offer(out, moved(&export)) {
                self.heads.insert(export);
            }
        }
        for (export, paths) in std::mem::take(&mut self.paths) {
            let listed: Vec<String> = paths.iter().cloned().collect();
            if !offer(out, changed(&export, &listed)) {
                self.paths.insert(export, paths);
            }
        }
        !out.is_closed()
    }
}

fn offer(out: &mpsc::Sender<Message>, frame: String) -> bool {
    out.try_send(Message::text(frame)).is_ok()
}

fn skipped(path: &str, skip: &HashSet<String>) -> bool {
    path.split('/').any(|part| skip.contains(part))
}

// One watch per directory, ours to decide: a recursive watch gives up on the first
// directory it cannot read, and it follows links out of the tree.
fn add(watcher: &mut RecommendedWatcher, root: &Root, top: &str, skip: &HashSet<String>) {
    let mut pending = vec![top.to_owned()];
    while let Some(current) = pending.pop() {
        let named = root.path().join(&current);
        // Held across the watch: the name is watched, and must still be this directory.
        let Ok(held) = root.open_dir(&current).and_then(|dir| Ok(dir.metadata()?)) else {
            continue;
        };
        if let Err(err) = watcher.watch(&named, RecursiveMode::NonRecursive) {
            tracing::warn!(directory = %current, error = %err, "not watching this directory");
            continue;
        }
        let same = std::fs::metadata(&named)
            .is_ok_and(|now| now.dev() == held.dev() && now.ino() == held.ino());
        if !same {
            let _ = watcher.unwatch(&named);
            tracing::warn!(directory = %current, "not watching what became a link");
            continue;
        }
        let listing = walk::list(root, &current, NOT_READ, false);
        pending.extend(listing.dirs.into_iter().filter(|dir| !skipped(dir, skip)));
    }
}

fn locate<'a>(roots: &'a [(String, Root)], path: &'a Path) -> Option<(&'a str, &'a Root, &'a str)> {
    roots
        .iter()
        .filter_map(|(name, root)| {
            let rel = path.strip_prefix(root.path()).ok()?.to_str()?;
            Some((name.as_str(), root, rel))
        })
        .max_by_key(|(_, root, _)| root.path().as_os_str().len())
}

// A directory that arrives whole has files nothing will report; they count as changed.
fn adopt(
    watcher: &mut RecommendedWatcher,
    (export, root): (&str, &Root),
    rel: &str,
    skip: &HashSet<String>,
    owed: &mut Owed,
) {
    add(watcher, root, rel, skip);
    walk::walk(root, rel, NOT_READ, false, &mut |listing| {
        for entry in listing.entries {
            if !skipped(&entry.path, skip) {
                owed.note(export, entry.path);
            }
        }
        true
    });
}

/// The directories of each repository where git rewrites `HEAD` and appends to its log.
type GitDirs = HashMap<PathBuf, Vec<String>>;

// Watched on their own: they are outside the export, or under a directory the walk skips.
fn watch_git_dirs(watcher: &mut RecommendedWatcher, roots: &[(String, Root)]) -> GitDirs {
    let mut dirs = GitDirs::new();
    for (name, root) in roots {
        let Some(git_dir) = git::git_dir(root.path()) else {
            continue;
        };
        for dir in [git_dir.join("logs"), git_dir] {
            if dir.is_dir() && watcher.watch(&dir, RecursiveMode::NonRecursive).is_ok() {
                dirs.entry(dir).or_default().push(name.clone());
            }
        }
    }
    dirs
}

// Whatever else git writes in its own directory is no change of the tree.
fn in_git_dir(path: &Path, git_dirs: &GitDirs, owed: &mut Owed) -> bool {
    let Some(exports) = path.parent().and_then(|dir| git_dirs.get(dir)) else {
        return false;
    };
    if path.file_name().is_some_and(|name| name == HEAD) {
        owed.heads.extend(exports.iter().cloned());
    }
    true
}

fn absorb(
    event: notify::Event,
    watcher: &mut RecommendedWatcher,
    (roots, git_dirs): (&[(String, Root)], &GitDirs),
    skip: &HashSet<String>,
    owed: &mut Owed,
) {
    if event.need_rescan() {
        owed.resync
            .extend(roots.iter().map(|(name, _)| name.clone()));
        owed.heads.extend(git_dirs.values().flatten().cloned());
        return;
    }
    if matches!(event.kind, EventKind::Access(_)) {
        return;
    }
    for path in &event.paths {
        if in_git_dir(path, git_dirs, owed) {
            continue;
        }
        let Some((export, root, rel)) = locate(roots, path) else {
            continue;
        };
        if rel.is_empty() || skipped(rel, skip) {
            continue;
        }
        let seen = root.lstat(rel);
        // A name reached through a link out of the tree is not this tree's to report.
        if matches!(seen, Err(Refusal::Outside)) {
            continue;
        }
        if seen.is_ok_and(|meta| meta.is_dir()) {
            if matches!(event.kind, EventKind::Create(_) | EventKind::Modify(_)) {
                adopt(watcher, (export, root), rel, skip, owed);
            }
            continue;
        }
        if !rel.rsplit('/').next().is_some_and(is_denied) {
            owed.note(export, rel.to_owned());
        }
    }
}

fn run(
    roots: Vec<(String, Root)>,
    skip: &HashSet<String>,
    out: &mpsc::Sender<Message>,
    stop: &AtomicBool,
) {
    let (events, incoming) = channel::channel();
    let mut watcher = match recommended_watcher(move |event: notify::Result<notify::Event>| {
        let _ = events.send(event);
    }) {
        Ok(watcher) => watcher,
        Err(err) => {
            tracing::warn!(error = %err, "changes on this host go unnoticed");
            return;
        }
    };
    let mut owed = Owed::default();
    for (name, root) in &roots {
        add(&mut watcher, root, "", skip);
        // Whatever changed while there was no socket, or before this watch stood.
        owed.resync.insert(name.clone());
    }
    let git_dirs = watch_git_dirs(&mut watcher, &roots);
    let mut flushed = Instant::now();
    if !owed.flush(out) {
        return;
    }
    while !stop.load(Ordering::Relaxed) && !out.is_closed() {
        match incoming.recv_timeout(TICK) {
            Ok(Ok(event)) => absorb(event, &mut watcher, (&roots, &git_dirs), skip, &mut owed),
            Ok(Err(err)) => tracing::warn!(error = %err, "the watch reported an error"),
            Err(channel::RecvTimeoutError::Timeout) => {}
            Err(channel::RecvTimeoutError::Disconnected) => return,
        }
        if flushed.elapsed() >= DEBOUNCE {
            flushed = Instant::now();
            if !owed.flush(out) {
                return;
            }
        }
    }
}

#[cfg(test)]
mod tests;
