//! The figures a merged pull request's run saved, whichever workflow saved them, found through
//! onevcs: the change this commit merged, its `pull_request` runs at its last head, and the
//! newest unexpired artifact of the results' name one of those runs uploaded. With one page of
//! artifacts that is 4 requests: 1 when the commit merged no pull request, 2 when its head has
//! no `pull_request` run, 3 when none of those runs left the artifact.
use onebudgetspec_core::measured::MeasuredRun;

use crate::host::{NamedArtifact, NamedArtifacts, Reader};
use crate::state::file;

/// The most a saved `budget-run.json` may hold; a result's `detail` alone can reach 152.6 KB.
pub const MAX_BUDGET_RUN_BYTES: u64 = 256 * 1024 * 1024;

/// The most pages of the results' artifacts one run lists.
pub const ARTIFACT_PAGES: u32 = 3;

/// The request counter's phase every history read is logged under.
pub const PHASE: &str = "history";

/// The listing of every artifact of the results' name, newest first, read at most once a run.
pub struct Listing {
    name: String,
    read: Option<Result<NamedArtifacts, String>>,
}

impl Listing {
    /// The artifacts named `name`, not yet listed.
    pub fn new(name: &str) -> Self {
        Self {
            name: name.to_owned(),
            read: None,
        }
    }

    /// The name listed.
    pub fn name(&self) -> &str {
        &self.name
    }

    /// Whether it was asked already, so asking costs nothing more.
    pub fn is_read(&self) -> bool {
        self.read.is_some()
    }

    /// The listing, asked for the first time it is needed.
    pub fn artifacts(&mut self, reader: &mut Reader<'_>) -> Result<&[NamedArtifact], String> {
        let name = self.name.clone();
        let read = self
            .read
            .get_or_insert_with(|| reader.named_artifacts(PHASE, &name, None, ARTIFACT_PAGES));
        read.as_ref()
            .map(|listed| listed.artifacts.as_slice())
            .map_err(String::clone)
    }

    /// The listing as it was read, where it was.
    pub fn already_read(&self) -> Option<&NamedArtifacts> {
        self.read.as_ref()?.as_ref().ok()
    }
}

/// What the merged pull request's run recorded.
pub struct MergedRun {
    /// Its saved run, without any result's `detail`: one policy result's reaches 152.6 KB, and
    /// a history of them would approach many megabytes. Its own artifact keeps it.
    pub run: MeasuredRun,
    /// Where it came from, for the report's diagnostics.
    pub source: String,
}

/// Read `commit`'s merged pull request's newest saved run. An `Err` names the step that found
/// nothing, or the read that failed.
pub fn read(
    reader: &mut Reader<'_>,
    listing: &mut Listing,
    commit: &str,
) -> Result<MergedRun, String> {
    let change = reader.merged_change(PHASE, commit)?.ok_or_else(|| {
        format!("merged_change found no pull request whose merge made commit {commit}")
    })?;
    let number = change.number;
    let head = change.head_sha.as_str().to_owned();
    let runs = reader.commit_runs(PHASE, &head, &["pull_request"])?;
    let runs: Vec<String> = runs
        .iter()
        .filter(|run| run.event == "pull_request" && run.head_sha.as_str() == head)
        .map(|run| run.id.to_string())
        .collect();
    if runs.is_empty() {
        return Err(format!(
            "commit_runs found no pull_request run at pull request #{number}'s last head {head}"
        ));
    }
    let name = listing.name().to_owned();
    let newest = listing
        .artifacts(reader)?
        .iter()
        .filter(|artifact| {
            !artifact.expired
                && artifact.same_repository
                && artifact.head_sha.as_str() == head
                && runs.contains(&artifact.run_id)
        })
        .max_by_key(|artifact| artifact.id.parse::<u64>().unwrap_or_default())
        .cloned()
        .ok_or_else(|| {
            format!(
                "named_artifacts found no unexpired {name} artifact of pull request #{number}'s pull_request runs at {head} among the newest {ARTIFACT_PAGES} pages"
            )
        })?;
    let mut run = saved_run(reader, &newest.id)
        .map_err(|reason| format!("run {}'s {name} artifact: {reason}", newest.run_id))?;
    if run.run.head_sha != head {
        return Err(format!(
            "run {}'s {name} artifact measured {}, not pull request #{number}'s last head {head}",
            newest.run_id, run.run.head_sha
        ));
    }
    for result in &mut run.run.results.results {
        result.detail = None;
    }
    Ok(MergedRun {
        run,
        source: format!("merged pull request #{number}'s run {}", newest.run_id),
    })
}

/// The `budget-run.json` artifact `id` holds, read as the saved run it is.
pub fn saved_run(reader: &mut Reader<'_>, id: &str) -> Result<MeasuredRun, String> {
    let members = reader.members(PHASE, id, &[file::BUDGET_RUN], MAX_BUDGET_RUN_BYTES)?;
    let (_, bytes) = members
        .into_iter()
        .next()
        .ok_or_else(|| format!("no {}", file::BUDGET_RUN))?;
    serde_json::from_slice(&bytes)
        .map_err(|error| format!("{} is not a readable saved run: {error}", file::BUDGET_RUN))
}
