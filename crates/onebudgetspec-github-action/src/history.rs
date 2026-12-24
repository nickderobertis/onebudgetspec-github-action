//! The base branch's saved history: the file before (the newest checkpoint with the base pushes
//! after it folded in, or an earlier release's 20-commit `rolling-history.json`), what a base push
//! fills in of it, and whether that push's checkpoint is due. Building, judging and shrinking the compact file belong to onebudgetspec's
//! `history::pack_append`; this only hands it runs and the branch's commit order.
use std::collections::{HashMap, HashSet};
use std::num::NonZeroU32;
use std::path::Path;

use onebudgetspec_core::comparison::RollingHistory;
use onebudgetspec_core::history::{
    Base, BaseHistory, Commit, HistoryPack, PACK_FILE, PACK_LIMIT_BYTES, PACK_RUNS, Packed,
    SavedRuns, pack_append,
};
use onebudgetspec_core::measured::MeasuredRun;
use serde::de::IgnoredAny;
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::host::{NamedArtifact, Reader};
use crate::merged::{self, Listing};
use crate::state::{Failure, file};

/// The most requests a base push spends filling in history beyond its own reads.
pub const EXTRA_REQUESTS: u32 = 10;

/// The file before, as read.
pub enum Prior {
    /// A compact history, and the commits it holds a run of.
    Pack(Box<HistoryPack>, Vec<String>),
    /// A 20-commit file.
    Rolling(RollingHistory),
}

/// What tells the two files apart: only the compact one carries earlier history.
#[derive(Deserialize)]
struct Kind {
    #[serde(default)]
    carried: Option<IgnoredAny>,
}

/// Of a compact file, which commit each run is of, read without expanding a run: at thousands
/// of budgets every run holds thousands of results.
#[derive(Deserialize)]
struct RunCommits {
    commits: Vec<Sha>,
    runs: Vec<RunCommit>,
}

#[derive(Deserialize)]
struct Sha {
    sha: String,
}

#[derive(Deserialize)]
struct RunCommit {
    commit: usize,
}

impl Prior {
    /// Read the saved file `bytes`, whichever of the two it is.
    pub fn read(bytes: &[u8]) -> Result<Self, String> {
        let kind: Kind =
            serde_json::from_slice(bytes).map_err(|error| format!("not JSON: {error}"))?;
        if kind.carried.is_none() {
            return serde_json::from_slice(bytes)
                .map(Self::Rolling)
                .map_err(|error| format!("invalid rolling history: {error}"));
        }
        let pack: HistoryPack = serde_json::from_slice(bytes)
            .map_err(|error| format!("invalid compact history: {error}"))?;
        let listed: RunCommits = serde_json::from_slice(bytes)
            .map_err(|error| format!("invalid compact history: {error}"))?;
        let held = listed
            .runs
            .iter()
            .filter_map(|run| listed.commits.get(run.commit))
            .map(|commit| commit.sha.clone())
            .collect();
        Ok(Self::Pack(Box::new(pack), held))
    }

    /// The commits it holds a run of.
    fn held(&self) -> HashSet<String> {
        match self {
            Self::Pack(_, held) => held.iter().cloned().collect(),
            Self::Rolling(rolling) => rolling
                .runs
                .iter()
                .map(|run| run.head_sha.clone())
                .collect(),
        }
    }
}

/// Everything a reader has of the base history: the branch's commits from the checkout and the
/// saved file before, named as the artifact holds it.
pub fn base_history(
    repository: &str,
    base_ref: &str,
    commits: Vec<Commit>,
    prior: Option<&(Vec<u8>, Prior)>,
) -> BaseHistory {
    let mut saved = SavedRuns::new();
    match prior {
        // Already read and checked: reading its bytes again would cost a whole parse at scale.
        Some((_, Prior::Pack(pack, _))) => saved.add_pack(PACK_FILE, pack.as_ref().clone()),
        Some((bytes, Prior::Rolling(_))) => saved.read(file::ROLLING, bytes),
        None => {}
    }
    BaseHistory::new(Base::new(repository, base_ref, commits), saved)
}

/// What a read of the base history found of its checkpoints.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Found {
    /// The newest checkpoint, with this many base commits after it, the commit read at included.
    Checkpoint {
        /// Those commits, whether or not their jobs saved anything.
        commits_after: usize,
    },
    /// The base history was read whole and holds no checkpoint.
    NoCheckpoint,
    /// The base history could not be read, or not whole.
    Unavailable {
        /// Why.
        reason: String,
    },
}

/// Whether a base push saves a checkpoint, as `report` hands it to `finish`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "checkpoint", rename_all = "kebab-case", deny_unknown_fields)]
pub enum Checkpoint {
    /// Its read found none, so it saves the first.
    First,
    /// The newest one is of this push's own commit: a re-run of the job that saved it, whose
    /// figures no reader would otherwise take, as only later commits are folded onto it.
    Rerun,
    /// `checkpoints.every` base commits have passed since the last one.
    Due {
        /// Base commits since the last one, this push's included.
        commits_after: usize,
    },
    /// Not yet.
    Later {
        /// Base commits still to come before one is due.
        remaining: usize,
    },
    /// Its read gave no history, so a checkpoint would not be exact.
    Unread {
        /// Why.
        reason: String,
    },
}

impl Checkpoint {
    /// What the push that read `found` does, one being due every `every` base commits.
    /// `own_commits` is 1 where the push's own commit is not among those the read counted.
    pub fn decide(found: &Found, every: NonZeroU32, own_commits: usize) -> Self {
        let every = usize::try_from(every.get()).unwrap_or(usize::MAX);
        match found {
            Found::NoCheckpoint => Self::First,
            Found::Unavailable { reason } => Self::Unread {
                reason: reason.clone(),
            },
            Found::Checkpoint { commits_after } => {
                let commits_after = commits_after + own_commits;
                match every.checked_sub(commits_after) {
                    _ if commits_after == 0 => Self::Rerun,
                    None | Some(0) => Self::Due { commits_after },
                    Some(remaining) => Self::Later { remaining },
                }
            }
        }
    }

    /// Back from the saved continuation, refusing anything `report` does not write.
    pub fn from_continuation(continuation: &Value) -> Result<Self, Failure> {
        let saved = &continuation["checkpoint"];
        serde_json::from_value(saved.clone()).map_err(|error| {
            Failure::output(format!(
                "the saved continuation's checkpoint decision {saved} is unreadable: {error}; re-run the report step"
            ))
        })
    }
}

/// What a base push gathered of the commits its history is missing, and what it said of them.
#[derive(Default)]
pub struct Gathered {
    /// Saved runs of commits the file before does not hold, oldest commit first, without any
    /// result's `detail`, which their own artifacts keep.
    pub runs: Vec<MeasuredRun>,
    /// What was filled in, and what was left.
    pub notes: Vec<String>,
}

/// Fill in what the file before is missing, within [`EXTRA_REQUESTS`] requests beyond what
/// `reader` has already spent: first the newest base commits missing between the oldest commit
/// held and this one, each from the base's own saved result or else its merged pull request's
/// figures; then, while fewer than [`PACK_RUNS`] commits are held, older saved 20-commit files,
/// newest first. `commits` is the branch, newest first, this push's own commit first.
pub fn gather(
    reader: &mut Reader<'_>,
    listing: &mut Listing,
    base_ref: &str,
    commits: &[Commit],
    prior: Option<&Prior>,
) -> Gathered {
    let mut held = prior.map(Prior::held).unwrap_or_default();
    let order: HashMap<&str, usize> = commits
        .iter()
        .enumerate()
        .map(|(index, commit)| (commit.sha.as_str(), index))
        .collect();
    let window = &commits[1.min(commits.len())..commits.len().min(PACK_RUNS + 1)];
    let oldest_held = held
        .iter()
        .filter_map(|sha| order.get(sha.as_str()).copied())
        .max();
    let missing: Vec<&Commit> = match oldest_held {
        Some(oldest) => window
            .iter()
            .filter(|commit| order[commit.sha.as_str()] < oldest && !held.contains(&commit.sha))
            .collect(),
        None => Vec::new(),
    };
    let start = reader.requests;
    let mut gathered = Gathered::default();
    let mut attempted = 0;
    let mut sources: Vec<(String, usize)> = Vec::new();
    let mut gaps: Vec<(String, usize)> = Vec::new();
    for commit in &missing {
        // The costliest fill is a merged pull request's: its change, its runs, the listing and the
        // archive; a fill that might not fit is not begun.
        let worst = 3 + u32::from(!listing.is_read());
        if reader.requests - start + worst > EXTRA_REQUESTS {
            break;
        }
        attempted += 1;
        // Each line names its reason alone, as the history's other lines do.
        match fill(reader, listing, base_ref, &commit.sha) {
            Ok((run, source)) => {
                held.insert(commit.sha.clone());
                gathered.runs.push(run);
                count(&mut sources, source.to_owned());
            }
            Err(reason) => count(&mut gaps, reason.replace(&commit.sha, "its commit")),
        }
    }
    gathered.notes.extend(
        sources.into_iter().map(|(source, count)| {
            format!("{count} missing base commit(s) filled in from {source}")
        }),
    );
    gathered.notes.extend(
        gaps.into_iter()
            .map(|(reason, count)| format!("{count} missing base commit(s) stay gaps: {reason}")),
    );
    let left = missing.len() - attempted;
    if left > 0 {
        gathered.notes.push(format!(
            "{left} more missing base commit(s) wait for a later push: each push spends at most {EXTRA_REQUESTS} extra requests filling in history"
        ));
    }
    older_files(
        reader,
        listing,
        base_ref,
        commits,
        &order,
        &mut held,
        start,
        &mut gathered,
    );
    gathered
        .runs
        .sort_by_key(|run| std::cmp::Reverse(order.get(run.run.head_sha.as_str()).copied()));
    for result in gathered
        .runs
        .iter_mut()
        .flat_map(|run| &mut run.run.results.results)
    {
        result.detail = None;
    }
    gathered
}

/// Count one more of `what`, first seen first.
fn count(counts: &mut Vec<(String, usize)>, what: String) {
    match counts.iter_mut().find(|(seen, _)| *seen == what) {
        Some((_, count)) => *count += 1,
        None => counts.push((what, 1)),
    }
}

/// One missing commit's run, and where it came from: the base's own saved result at it, else
/// its merged pull request's figures under its commit.
fn fill(
    reader: &mut Reader<'_>,
    listing: &mut Listing,
    base_ref: &str,
    sha: &str,
) -> Result<(MeasuredRun, &'static str), String> {
    let name = listing.name().to_owned();
    let own = listing
        .artifacts(reader)?
        .iter()
        .filter(|artifact| on_base(artifact, base_ref) && artifact.head_sha.as_str() == sha)
        .max_by_key(|artifact| artifact.id.parse::<u64>().unwrap_or_default())
        .cloned();
    if let Some(artifact) = own {
        let run = merged::saved_run(reader, &artifact.id)
            .map_err(|reason| format!("run {}'s {name} artifact: {reason}", artifact.run_id))?;
        if run.run.head_sha != sha || run.run.base_ref != base_ref {
            return Err(format!(
                "run {}'s {name} artifact measured {} on {}, not {sha} on {base_ref}",
                artifact.run_id, run.run.head_sha, run.run.base_ref
            ));
        }
        return Ok((run, "the base's own saved results"));
    }
    let mut merged = merged::read(reader, listing, sha)?;
    sha.clone_into(&mut merged.run.run.head_sha);
    base_ref.clone_into(&mut merged.run.run.base_ref);
    Ok((merged.run, "their merged pull requests' figures"))
}

/// Whether `artifact` was uploaded by a run of this repository on the base branch, unexpired.
fn on_base(artifact: &NamedArtifact, base_ref: &str) -> bool {
    !artifact.expired
        && artifact.same_repository
        && artifact.head_branch.as_deref() == Some(base_ref)
}

/// While fewer than [`PACK_RUNS`] of the newest commits are held, take in the newest saved
/// 20-commit file older than everything held, and so on back, within the request budget.
#[allow(clippy::too_many_arguments)] // Each is a distinct part of one gathering pass, threaded through.
fn older_files(
    reader: &mut Reader<'_>,
    listing: &mut Listing,
    base_ref: &str,
    commits: &[Commit],
    order: &HashMap<&str, usize>,
    held: &mut HashSet<String>,
    start: u32,
    gathered: &mut Gathered,
) {
    let name = listing.name().to_owned();
    loop {
        let window = PACK_RUNS + 1;
        let in_window = held
            .iter()
            .filter(|sha| order.get(sha.as_str()).is_some_and(|index| *index < window))
            .count();
        let Some(oldest) = held
            .iter()
            .filter_map(|sha| order.get(sha.as_str()).copied())
            .max()
        else {
            return;
        };
        if in_window >= PACK_RUNS || oldest + 1 >= commits.len() {
            return;
        }
        let worst = 1 + u32::from(!listing.is_read());
        if reader.requests - start + worst > EXTRA_REQUESTS {
            if in_window < PACK_RUNS {
                gathered.notes.push(format!(
                    "older history waits for a later push: each push spends at most {EXTRA_REQUESTS} extra requests filling in history"
                ));
            }
            return;
        }
        let Ok(artifacts) = listing.artifacts(reader) else {
            return;
        };
        let next = artifacts
            .iter()
            .filter(|artifact| on_base(artifact, base_ref))
            .filter_map(|artifact| {
                order
                    .get(artifact.head_sha.as_str())
                    .filter(|index| **index > oldest)
                    .map(|index| (*index, artifact))
            })
            .min_by_key(|(index, artifact)| {
                (
                    *index,
                    std::cmp::Reverse(artifact.id.parse::<u64>().unwrap_or_default()),
                )
            })
            .map(|(_, artifact)| artifact.clone());
        let Some(artifact) = next else {
            return;
        };
        let read = reader
            .members(
                merged::PHASE,
                &artifact.id,
                &[file::ROLLING],
                PACK_LIMIT_BYTES as u64,
            )
            .and_then(|members| {
                let (_, bytes) = members
                    .into_iter()
                    .next()
                    .ok_or_else(|| format!("no {}", file::ROLLING))?;
                serde_json::from_slice::<RollingHistory>(&bytes)
                    .map_err(|error| format!("{} is not readable: {error}", file::ROLLING))
            });
        let rolling = match read {
            Ok(rolling) => rolling,
            Err(reason) => {
                gathered.notes.push(format!(
                    "an older {} not taken in: its {name} artifact: {reason}",
                    file::ROLLING
                ));
                // Its commit counts as reached, so the next turn looks past it.
                held.insert(artifact.head_sha.as_str().to_owned());
                continue;
            }
        };
        let mut taken = 0;
        for run in rolling.runs {
            if order.contains_key(run.head_sha.as_str()) && !held.contains(&run.head_sha) {
                held.insert(run.head_sha.clone());
                gathered.runs.push(MeasuredRun::new(run));
                taken += 1;
            }
        }
        held.insert(artifact.head_sha.as_str().to_owned());
        gathered.notes.push(format!(
            "older history taken in: {taken} base commit(s) from an earlier {}",
            file::ROLLING
        ));
    }
}

/// The compact file after this push: the file before, the runs filled in and this run, placed
/// by the branch's commits, `commits` newest first. Runs of commits the branch does not hold
/// are counted and left out.
pub fn pack(
    prior: Option<&Prior>,
    filled: Vec<MeasuredRun>,
    current: &MeasuredRun,
    commits: &[Commit],
) -> Result<(Packed, usize), String> {
    let on_branch: HashSet<&str> = commits.iter().map(|commit| commit.sha.as_str()).collect();
    let (previous, mut runs) = match prior {
        Some(Prior::Pack(pack, _)) => (Some(pack.as_ref()), Vec::new()),
        Some(Prior::Rolling(rolling)) => (
            None,
            rolling.runs.iter().cloned().map(MeasuredRun::new).collect(),
        ),
        None => (None, Vec::new()),
    };
    runs.extend(filled);
    runs.push(current.clone());
    let before = runs.len();
    runs.retain(|run| on_branch.contains(run.run.head_sha.as_str()));
    let off_branch = before - runs.len();
    let oldest_first: Vec<Commit> = commits.iter().rev().cloned().collect();
    pack_append(previous, &runs, &oldest_first)
        .map(|packed| (packed, off_branch))
        .map_err(|error| error.reason)
}

/// Read the saved file at `path`, if there is one.
pub fn read_prior(path: &Path) -> Option<Result<(Vec<u8>, Prior), String>> {
    let bytes = std::fs::read(path).ok()?;
    Some(Prior::read(&bytes).map(|prior| (bytes, prior)))
}
