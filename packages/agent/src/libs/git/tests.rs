use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

use tempfile::TempDir;

use super::{git_dir, head, line_count, merged, newest, pieces, tracked, GitError, Newest};

pub fn git(dir: &Path, args: &[&str]) -> String {
    let output = Command::new("git")
        .current_dir(dir)
        .args([
            "-c",
            "user.name=alpha",
            "-c",
            "user.email=alpha@example.com",
        ])
        .args(args)
        .env(
            "GIT_COMMITTER_DATE",
            format!("{} +0000", 1_700_000_000 + commits(dir)),
        )
        .env("GIT_AUTHOR_DATE", "1700000000 +0000")
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    String::from_utf8(output.stdout).unwrap().trim().to_owned()
}

// Each commit a second later than the one before, so the newest is never a tie.
fn commits(dir: &Path) -> u64 {
    Command::new("git")
        .current_dir(dir)
        .args(["rev-list", "--count", "HEAD"])
        .output()
        .ok()
        .and_then(|output| String::from_utf8(output.stdout).ok())
        .and_then(|text| text.trim().parse().ok())
        .unwrap_or(0)
}

pub fn commit(dir: &Path, path: &str, text: &str) -> String {
    fs::write(dir.join(path), text).unwrap();
    git(dir, &["add", "--", path]);
    git(dir, &["commit", "-q", "-m", "change"]);
    git(dir, &["rev-parse", "HEAD"])
}

fn repo() -> (TempDir, PathBuf) {
    let dir = TempDir::new().unwrap();
    let root = fs::canonicalize(dir.path()).unwrap().join("alpha");
    fs::create_dir_all(&root).unwrap();
    git(&root, &["init", "-q", "."]);
    (dir, root)
}

#[test]
fn a_repository_says_its_top_and_head() {
    let (_dir, root) = repo();
    let first = commit(&root, "app.py", "one\n");
    assert_eq!(head(&root).unwrap(), (root.clone(), Some(first)));
}

#[test]
fn a_repository_without_commits_has_no_head() {
    let (_dir, root) = repo();
    assert_eq!(head(&root).unwrap(), (root.clone(), None));
}

#[test]
fn a_plain_directory_is_not_a_repository() {
    let dir = TempDir::new().unwrap();
    assert_eq!(head(dir.path()), Err(GitError::NotARepo));
    assert_eq!(git_dir(dir.path()), None);
}

#[test]
fn a_subdirectory_answers_for_the_repository_above_it() {
    let (_dir, root) = repo();
    fs::create_dir_all(root.join("src")).unwrap();
    commit(&root, "src/app.py", "one\n");
    assert_eq!(head(&root.join("src")).unwrap().0, root);
    assert_eq!(git_dir(&root.join("src")), Some(root.join(".git")));
}

#[test]
fn an_untracked_file_is_told_from_a_tracked_one() {
    let (_dir, root) = repo();
    commit(&root, "app.py", "one\n");
    fs::write(root.join("new.py"), "two\n").unwrap();
    assert!(tracked(&root, "app.py").unwrap());
    assert!(!tracked(&root, "new.py").unwrap());
}

#[test]
fn a_glob_in_a_name_is_taken_literally() {
    let (_dir, root) = repo();
    commit(&root, "app.py", "one\n");
    assert!(!tracked(&root, "*.py").unwrap());
}

#[test]
fn each_range_gets_the_newest_commit_among_its_lines() {
    let (_dir, root) = repo();
    let first = commit(&root, "app.py", "a\nb\nc\nd\n");
    let second = commit(&root, "app.py", "a\nB\nc\nd\n");
    let found = newest(&root, &root, "app.py", 4, &[(1, 1), (1, 3), (3, 4)]).unwrap();
    assert_eq!(
        found,
        [
            Some(Newest::Commit(first.clone())),
            Some(Newest::Commit(second)),
            Some(Newest::Commit(first)),
        ]
    );
}

#[test]
fn a_range_with_an_edited_line_is_uncommitted() {
    let (_dir, root) = repo();
    let first = commit(&root, "app.py", "a\nb\nc\n");
    fs::write(root.join("app.py"), "a\nb\nC\n").unwrap();
    let found = newest(&root, &root, "app.py", 3, &[(1, 2), (2, 3)]).unwrap();
    assert_eq!(
        found,
        [Some(Newest::Commit(first)), Some(Newest::Uncommitted)]
    );
}

#[test]
fn a_range_past_the_end_is_cut_or_answers_nothing() {
    let (_dir, root) = repo();
    let first = commit(&root, "app.py", "a\nb\n");
    let found = newest(&root, &root, "app.py", 2, &[(2, 9), (5, 9), (2, 1), (0, 0)]).unwrap();
    assert_eq!(found, [Some(Newest::Commit(first)), None, None, None]);
}

#[test]
fn many_ranges_are_answered_from_one_pass() {
    let (_dir, root) = repo();
    let text: String = (1..=200).map(|line| format!("{line}\n")).collect();
    let first = commit(&root, "app.py", &text);
    let ranges: Vec<(u64, u64)> = (1..=100).map(|line| (line * 2, line * 2)).collect();
    let found = newest(&root, &root, "app.py", 200, &ranges).unwrap();
    assert!(found
        .iter()
        .all(|one| *one == Some(Newest::Commit(first.clone()))));
}

#[test]
fn a_listed_revision_is_looked_through() {
    let (_dir, root) = repo();
    let first = commit(&root, "app.py", "a\nb\n");
    let reformat = commit(&root, "app.py", "a\nb \n");
    fs::write(root.join(".git-blame-ignore-revs"), format!("{reformat}\n")).unwrap();
    let found = newest(&root, &root, "app.py", 2, &[(2, 2)]).unwrap();
    assert_eq!(found, [Some(Newest::Commit(first))]);
}

#[test]
fn an_unreadable_list_of_revisions_costs_nothing() {
    let (_dir, root) = repo();
    let first = commit(&root, "app.py", "a\n");
    fs::write(root.join(".git-blame-ignore-revs"), "not-a-revision\n").unwrap();
    let found = newest(&root, &root, "app.py", 1, &[(1, 1)]).unwrap();
    assert_eq!(found, [Some(Newest::Commit(first))]);
}

#[test]
fn incremental_output_is_read_into_pieces_and_times() {
    let first = "a".repeat(40);
    let second = "b".repeat(40);
    let text = format!(
        "{first} 1 1 2\nauthor x\ncommitter-time 10\nfilename app.py\n\
         {second} 3 3 1\ncommitter-time 20\nprevious {first} app.py\nfilename app.py\n\
         {first} 4 5 1\nfilename app.py\n"
    );
    let (found, times) = pieces(&text);
    let shape: Vec<(String, u64, u64)> = found
        .iter()
        .map(|piece| (piece.hash.clone(), piece.start, piece.count))
        .collect();
    assert_eq!(
        shape,
        [
            (first.clone(), 1, 2),
            (second.clone(), 3, 1),
            (first.clone(), 5, 1)
        ]
    );
    assert_eq!(times[&first], 10);
    assert_eq!(times[&second], 20);
}

#[test]
fn ranges_that_touch_are_joined() {
    assert_eq!(
        merged(&[(5, 6), (1, 2), (3, 3), (9, 9)]),
        [(1, 3), (5, 6), (9, 9)]
    );
}

#[test]
fn lines_are_counted_as_an_editor_counts_them() {
    assert_eq!(line_count(b""), 0);
    assert_eq!(line_count(b"a"), 1);
    assert_eq!(line_count(b"a\n"), 1);
    assert_eq!(line_count(b"a\nb"), 2);
}
