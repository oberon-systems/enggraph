use std::collections::HashMap;
use std::ffi::OsStr;
use std::io::{self, Read};
use std::path::{Path, PathBuf};
use std::process::{Command, ExitStatus, Stdio};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

/// How long one git command may run before it is killed.
pub const DEADLINE: Duration = Duration::from_secs(10);
pub const MAX_RANGES: usize = 4096;
const FIRST_POLL: Duration = Duration::from_millis(1);
const LAST_POLL: Duration = Duration::from_millis(20);
const MAX_STDOUT: u64 = 16 * 1024 * 1024;
const MAX_STDERR: u64 = 64 * 1024;
const MAX_MESSAGE: usize = 200;
// Past this many separate ranges one pass over the whole file costs less than many -L.
const MAX_LINE_FLAGS: usize = 64;
const IGNORE_REVS: &str = ".git-blame-ignore-revs";
const NOT_COMMITTED: &str = "0000000000000000000000000000000000000000";
// Inherited, these would point git at another repository than the tree asked about.
const FOREIGN_ENV: &[&str] = &[
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
];

/// Why git gave no answer; the code goes on the wire.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum GitError {
    Unavailable,
    NotARepo,
    Failed(String),
}

impl GitError {
    pub fn code(&self) -> &'static str {
        match self {
            Self::Unavailable => "git_unavailable",
            Self::NotARepo => "not_a_repo",
            Self::Failed(_) => "git_failed",
        }
    }

    pub fn message(&self) -> String {
        match self {
            Self::Unavailable => "no git binary on this host".to_owned(),
            Self::NotARepo => "not a git repository".to_owned(),
            Self::Failed(message) => message.clone(),
        }
    }
}

/// The newest commit among the lines of one range.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Newest {
    Commit(String),
    Uncommitted,
}

struct Output {
    status: ExitStatus,
    stdout: Vec<u8>,
    stderr: Vec<u8>,
}

fn command(dir: &Path) -> Command {
    let mut command = Command::new("git");
    command
        .current_dir(dir)
        .args([
            "--no-pager",
            "--literal-pathspecs",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.quotePath=false",
        ])
        .env("GIT_OPTIONAL_LOCKS", "0")
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("GIT_NO_LAZY_FETCH", "1")
        .env("LC_ALL", "C")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    for name in FOREIGN_ENV {
        command.env_remove(name);
    }
    command
}

fn drain(source: impl Read + Send + 'static, cap: u64) -> JoinHandle<io::Result<Vec<u8>>> {
    thread::spawn(move || {
        let mut kept = Vec::new();
        source.take(cap + 1).read_to_end(&mut kept)?;
        Ok(kept)
    })
}

fn joined(reader: JoinHandle<io::Result<Vec<u8>>>, cap: u64) -> Result<Vec<u8>, GitError> {
    let kept = reader
        .join()
        .map_err(|_| GitError::Failed("reading git's output failed".to_owned()))?
        .map_err(|err| GitError::Failed(err.to_string()))?;
    if kept.len() as u64 > cap {
        return Err(GitError::Failed(
            "git answered past the output limit".to_owned(),
        ));
    }
    Ok(kept)
}

fn run<I, S>(dir: &Path, args: I) -> Result<Output, GitError>
where
    I: IntoIterator<Item = S>,
    S: AsRef<OsStr>,
{
    let mut child = command(dir).args(args).spawn().map_err(|err| {
        if err.kind() == io::ErrorKind::NotFound {
            GitError::Unavailable
        } else {
            GitError::Failed(err.to_string())
        }
    })?;
    let (Some(stdout), Some(stderr)) = (child.stdout.take(), child.stderr.take()) else {
        let _ = child.kill();
        let _ = child.wait();
        return Err(GitError::Failed("git has no output".to_owned()));
    };
    let stdout = drain(stdout, MAX_STDOUT);
    let stderr = drain(stderr, MAX_STDERR);
    let started = Instant::now();
    let mut poll = FIRST_POLL;
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) if started.elapsed() < DEADLINE => {
                thread::sleep(poll);
                poll = (poll * 2).min(LAST_POLL);
            }
            outcome => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(GitError::Failed(match outcome {
                    Err(err) => err.to_string(),
                    _ => "git ran past its deadline".to_owned(),
                }));
            }
        }
    };
    Ok(Output {
        status,
        stdout: joined(stdout, MAX_STDOUT)?,
        stderr: joined(stderr, MAX_STDERR)?,
    })
}

fn refusal(stderr: &[u8]) -> GitError {
    let text = String::from_utf8_lossy(stderr);
    if text.contains("not a git repository") {
        return GitError::NotARepo;
    }
    let line = text
        .lines()
        .find(|line| !line.trim().is_empty())
        .unwrap_or("git failed");
    let line = line.trim().trim_start_matches("fatal: ");
    GitError::Failed(line.chars().take(MAX_MESSAGE).collect())
}

fn is_hash(text: &str) -> bool {
    text.len() == NOT_COMMITTED.len() && text.bytes().all(|byte| byte.is_ascii_hexdigit())
}

/// The top of the work tree holding `dir`, and its HEAD; no HEAD before the first commit.
pub fn head(dir: &Path) -> Result<(PathBuf, Option<String>), GitError> {
    let output = run(
        dir,
        [
            "rev-parse",
            "--show-toplevel",
            "-q",
            "--verify",
            "HEAD^{commit}",
        ],
    )?;
    let code = output.status.code();
    if !matches!(code, Some(0 | 1)) {
        return Err(refusal(&output.stderr));
    }
    let text = String::from_utf8_lossy(&output.stdout);
    let mut lines = text.lines();
    let top = lines
        .next()
        .filter(|line| !line.is_empty())
        .ok_or_else(|| refusal(&output.stderr))?;
    let head = lines.next().filter(|line| is_hash(line)).map(str::to_owned);
    Ok((PathBuf::from(top), head.filter(|_| code == Some(0))))
}

/// Where the repository holding `dir` keeps its own files, if it is one.
pub fn git_dir(dir: &Path) -> Option<PathBuf> {
    let output = run(dir, ["rev-parse", "--absolute-git-dir"]).ok()?;
    if !output.status.success() {
        return None;
    }
    let text = String::from_utf8_lossy(&output.stdout);
    text.lines()
        .next()
        .filter(|line| !line.is_empty())
        .map(PathBuf::from)
}

/// Whether git tracks the file; an untracked one is never handed to git again.
pub fn tracked(dir: &Path, path: &str) -> Result<bool, GitError> {
    let output = run(dir, ["ls-files", "-z", "--", path])?;
    if !output.status.success() {
        return Err(refusal(&output.stderr));
    }
    Ok(!output.stdout.is_empty())
}

struct Piece {
    hash: String,
    start: u64,
    count: u64,
}

fn pieces(text: &str) -> (Vec<Piece>, HashMap<String, i64>) {
    let mut found = Vec::new();
    let mut times = HashMap::new();
    let mut current: Option<Piece> = None;
    for line in text.lines() {
        match current.take() {
            None => {
                let fields: Vec<&str> = line.split(' ').collect();
                if let [hash, _, start, count] = fields[..] {
                    if let (true, Ok(start), Ok(count)) =
                        (is_hash(hash), start.parse(), count.parse())
                    {
                        current = Some(Piece {
                            hash: hash.to_owned(),
                            start,
                            count,
                        });
                    }
                }
            }
            Some(piece) if line.starts_with("filename ") => found.push(piece),
            Some(piece) => {
                if let Some(time) = line.strip_prefix("committer-time ") {
                    if let Ok(time) = time.parse() {
                        times.insert(piece.hash.clone(), time);
                    }
                }
                current = Some(piece);
            }
        }
    }
    (found, times)
}

fn newest_in(
    (start, end): (u64, u64),
    found: &[Piece],
    times: &HashMap<String, i64>,
) -> Option<Newest> {
    let mut best: Option<(&str, i64)> = None;
    for piece in found {
        let last = piece.start + piece.count.max(1) - 1;
        if piece.start > end || last < start {
            continue;
        }
        if piece.hash == NOT_COMMITTED {
            return Some(Newest::Uncommitted);
        }
        let time = times.get(&piece.hash).copied().unwrap_or(i64::MIN);
        if best.is_none_or(|(_, newest)| time > newest) {
            best = Some((&piece.hash, time));
        }
    }
    best.map(|(hash, _)| Newest::Commit(hash.to_owned()))
}

fn merged(ranges: &[(u64, u64)]) -> Vec<(u64, u64)> {
    let mut sorted = ranges.to_vec();
    sorted.sort_unstable();
    let mut joined: Vec<(u64, u64)> = Vec::new();
    for (start, end) in sorted {
        match joined.last_mut() {
            Some(last) if start <= last.1 + 1 => last.1 = last.1.max(end),
            _ => joined.push((start, end)),
        }
    }
    joined
}

fn blame(
    dir: &Path,
    path: &str,
    lines: &[(u64, u64)],
    ignore: Option<&Path>,
) -> Result<Output, GitError> {
    let mut args: Vec<&OsStr> = vec![
        OsStr::new("blame"),
        OsStr::new("--incremental"),
        OsStr::new("--no-textconv"),
    ];
    if let Some(ignore) = ignore {
        args.push(OsStr::new("--ignore-revs-file"));
        args.push(ignore.as_os_str());
    }
    let flags: Vec<String> = if lines.len() <= MAX_LINE_FLAGS {
        lines
            .iter()
            .map(|(start, end)| format!("-L{start},{end}"))
            .collect()
    } else {
        Vec::new()
    };
    args.extend(flags.iter().map(OsStr::new));
    args.push(OsStr::new("--"));
    args.push(OsStr::new(path));
    run(dir, args)
}

/// The newest commit of each range of a file of `lines` lines, by blame of the work tree.
///
/// A range with no line in the file answers `None`.
pub fn newest(
    dir: &Path,
    top: &Path,
    path: &str,
    lines: u64,
    ranges: &[(u64, u64)],
) -> Result<Vec<Option<Newest>>, GitError> {
    let held: Vec<Option<(u64, u64)>> = ranges
        .iter()
        .map(|&(start, end)| {
            let end = end.min(lines);
            (start >= 1 && start <= end).then_some((start, end))
        })
        .collect();
    let wanted = merged(&held.iter().flatten().copied().collect::<Vec<_>>());
    if wanted.is_empty() {
        return Ok(vec![None; ranges.len()]);
    }
    let ignore = top.join(IGNORE_REVS);
    let ignore = ignore.is_file().then_some(ignore);
    let mut output = blame(dir, path, &wanted, ignore.as_deref())?;
    // A list of revisions git cannot read must not cost the answer.
    if !output.status.success() && ignore.is_some() {
        output = blame(dir, path, &wanted, None)?;
    }
    if !output.status.success() {
        return Err(refusal(&output.stderr));
    }
    let (found, times) = pieces(&String::from_utf8_lossy(&output.stdout));
    Ok(held
        .iter()
        .map(|range| range.and_then(|range| newest_in(range, &found, &times)))
        .collect())
}

/// Lines as an editor counts them: a last line without a newline still counts.
pub fn line_count(bytes: &[u8]) -> u64 {
    let breaks = bytes.iter().filter(|byte| **byte == b'\n').count() as u64;
    breaks + u64::from(bytes.last().is_some_and(|byte| *byte != b'\n'))
}

#[cfg(test)]
pub mod tests;
