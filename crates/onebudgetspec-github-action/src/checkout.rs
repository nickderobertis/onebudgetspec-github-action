//! What the checkout says about its commits, read through onevcs: the head, ancestry, when a
//! commit was made and the base branch's commits. Nothing here asks the host.
use std::path::Path;

use chrono::{DateTime, Utc};
use onebudgetspec_core::history::Commit;
use onevcs::history;

/// The checkout this tool runs in.
const HERE: &str = ".";

/// The commit `HEAD` names.
pub fn head() -> Result<String, String> {
    history::checkout_state(Path::new(HERE))
        .map(|state| state.head.0)
        .map_err(|error| error.to_string())
}

/// Every commit reachable from `tip`, itself included, in one read: proving a whole saved history
/// commit by commit would start several processes for each.
pub fn ancestors(tip: &str) -> Result<std::collections::HashSet<String>, String> {
    let tip = local(tip).ok_or_else(|| format!("the checkout holds no commit {tip}"))?;
    history::log(Path::new(HERE), None, &tip, false)
        .map(|commits| commits.into_iter().map(|commit| commit.id.0).collect())
        .map_err(|error| error.to_string())
}

fn local(text: &str) -> Option<onevcs::Sha> {
    history::commit(Path::new(HERE), text)
        .ok()
        .flatten()
        .map(|commit| commit.id)
}

/// Whether the checkout holds only part of its history.
pub fn is_shallow() -> Result<bool, String> {
    history::is_shallow(Path::new(HERE)).map_err(|error| error.to_string())
}

/// When `sha` was committed: its committer time, not its author's.
pub fn committed_at(sha: &str) -> Result<DateTime<Utc>, String> {
    let commit = history::commit(Path::new(HERE), sha)
        .map_err(|error| error.to_string())?
        .ok_or_else(|| format!("the checkout holds no commit {sha}"))?;
    let facts = history::commit_facts(Path::new(HERE), commit.parents.first(), &commit.id, true)
        .map_err(|error| error.to_string())?;
    let found = facts
        .into_iter()
        .find(|facts| facts.sha.as_str() == commit.id.0)
        .ok_or_else(|| format!("the checkout cannot describe commit {sha}"))?;
    parse_time(found.committed_at.as_str())
}

fn parse_time(text: &str) -> Result<DateTime<Utc>, String> {
    DateTime::parse_from_rfc3339(text)
        .map(|date| date.with_timezone(&Utc))
        .map_err(|error| format!("unreadable commit time {text}: {error}"))
}

/// The base branch's commits up to `tip`, newest first, along its first parents: the commits a
/// base push measures, each with its subject, author, time and page on the host.
pub fn base_commits(tip: &str) -> Result<Vec<Commit>, String> {
    let tip = local(tip)
        .ok_or_else(|| format!("the checkout holds no commit {tip}; check out full history"))?;
    let facts = history::commit_facts(Path::new(HERE), None, &tip, true)
        .map_err(|error| error.to_string())?;
    facts
        .into_iter()
        .map(|facts| {
            let mut commit = Commit::new(
                facts.sha.as_str(),
                facts.summary,
                facts.author,
                parse_time(facts.committed_at.as_str())?,
            );
            commit.url = facts.url;
            Ok(commit)
        })
        .collect()
}
