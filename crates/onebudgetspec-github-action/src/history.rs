//! The base branch's saved history: the file before (a compact `budget-history.json` or the
//! 20-commit `rolling-history.json`), what a base push fills in of it, and the two files a base
//! push saves. Building, judging and shrinking the compact file belong to onebudgetspec's
//! `history::pack_append`; this only hands it runs and the branch's commit order.
use std::collections::{HashMap, HashSet};
use std::path::Path;

use onebudgetspec_core::comparison::{BudgetRun, RollingHistory, validate_history};
use onebudgetspec_core::history::{
    Base, BaseHistory, Commit, HistoryPack, PACK_FILE, PACK_LIMIT_BYTES, PACK_RUNS, Packed,
    SavedRuns, pack_append,
};
use onebudgetspec_core::measured::MeasuredRun;
use serde::Deserialize;
use serde::de::IgnoredAny;

use crate::host::{NamedArtifact, Reader};
use crate::merged::{self, Listing};
use crate::state::file;

/// The base history holds at most this many commits in the 20-commit file.
pub const ROLLING_COMMITS: usize = 20;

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

/// What a base push gathered of the commits its history is missing, and what it said of them.
#[derive(Default)]
pub struct Gathered {
    /// Saved runs of commits the file before does not hold, as their artifacts saved them.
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

/// The 20-commit file a base push saves for tools at earlier releases: the newest runs of the
/// file before, this run last. `None` with the reason when it cannot be saved.
pub fn rolling(prior: Option<&Prior>, current: &BudgetRun) -> Result<RollingHistory, String> {
    let mut runs: Vec<BudgetRun> = prior
        .map(|prior| match prior {
            Prior::Pack(pack, _) => {
                let held = pack.len();
                (held.saturating_sub(ROLLING_COMMITS)..held)
                    .filter_map(|index| pack.run(index))
                    .map(|run| run.run)
                    .collect()
            }
            Prior::Rolling(rolling) => rolling.runs.clone(),
        })
        .unwrap_or_default();
    runs.retain(|run| run.head_sha != current.head_sha);
    runs.push(current.clone());
    let keep_from = runs.len().saturating_sub(ROLLING_COMMITS);
    runs.drain(..keep_from);
    let history = RollingHistory {
        schema_version: 1,
        repository: current.repository.clone(),
        base_ref: current.base_ref.clone(),
        runs,
    };
    validate_history(&history)?;
    Ok(history)
}

/// The compact file after this push: the file before, the runs gathered and this run, placed
/// by the branch's commits, `commits` newest first. Runs of commits the branch does not hold
/// are counted and left out.
pub fn pack(
    prior: Option<&Prior>,
    gathered: Vec<MeasuredRun>,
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
    runs.extend(gathered);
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
