//! The host's answers, read through onevcs's host queries and nothing else.
//!
//! onevcs reaches GitHub through the program `ONEVCS_GH` names, which only a process's own
//! environment sets, and this crate forbids the `unsafe` that changing its own would take. So each
//! question is asked by a child of this tool, started under the hidden `host-read` verb with
//! the run's request counter wired in, and its answer comes back as onevcs's own JSON.
use std::io::{Read, Write};
use std::num::NonZeroU64;
use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode, Stdio};

use onevcs::host_query::{
    self, ArtifactRequest, CommitRunsRequest, CommitSelector, CommitSha, HostQueryError,
    MergedChangeRequest, NamedArtifactsRequest, PositiveId, QueryCost, RepositorySlug,
};
use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::proxy::{self, Wiring};

pub use onevcs::host_query::{
    ArtifactDownload, Change, CommitRuns, MergedChange, NamedArtifact, NamedArtifacts, Run,
};

/// The hidden verb a child answers one question under.
pub const VERB: &str = "host-read";

/// One question, as a parent hands it to its child.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "query", rename_all = "kebab-case", deny_unknown_fields)]
pub enum Query {
    /// The merged change request whose merge commit `commit` is.
    MergedChange {
        /// The repository.
        repository: RepositorySlug,
        /// The commit.
        commit: CommitSha,
    },
    /// The runs at `commit` of the given events.
    CommitRuns {
        /// The repository.
        repository: RepositorySlug,
        /// The commit.
        commit: CommitSha,
        /// The events kept; every event when empty.
        events: Vec<String>,
    },
    /// Every artifact named `name`, newest first, back to `after` or at most `max_pages` pages.
    NamedArtifacts {
        /// The repository.
        repository: RepositorySlug,
        /// The artifact name.
        name: String,
        /// Only the ones newer than this artifact id.
        after: Option<NonZeroU64>,
        /// The most pages read.
        max_pages: u32,
    },
    /// One artifact's archive, saved at `output`.
    Artifact {
        /// The repository.
        repository: RepositorySlug,
        /// The artifact id.
        id: NonZeroU64,
        /// Where its ZIP archive is written.
        output: PathBuf,
    },
}

/// A child's answer when its question had none: the reason, and what it spent.
#[derive(Serialize, Deserialize)]
struct Refusal {
    reason: String,
    cost: QueryCost,
}

/// One repository's host, asked through the run's request counter, keeping count of the
/// requests every answer and refusal cost.
pub struct Reader<'a> {
    wiring: &'a Wiring,
    repository: RepositorySlug,
    scratch: PathBuf,
    /// REST requests sent so far.
    pub requests: u32,
}

impl<'a> Reader<'a> {
    /// `repository`'s host, downloading into `scratch`.
    pub fn new(wiring: &'a Wiring, repository: RepositorySlug, scratch: &Path) -> Self {
        Self {
            wiring,
            repository,
            scratch: scratch.to_path_buf(),
            requests: 0,
        }
    }

    fn ask<T: DeserializeOwned + Costed>(
        &mut self,
        phase: &str,
        query: &Query,
    ) -> Result<T, String> {
        let this =
            std::env::current_exe().map_err(|error| format!("cannot find this tool: {error}"))?;
        let body = serde_json::to_vec(query).map_err(|error| error.to_string())?;
        let mut command = Command::new(this);
        command.arg(VERB);
        proxy::wire(&mut command, self.wiring, phase, false);
        let mut child = command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .map_err(|error| format!("cannot ask the host: {error}"))?;
        let written = child
            .stdin
            .take()
            .ok_or_else(|| "the host reader took no question".to_owned())
            .and_then(|mut stdin| stdin.write_all(&body).map_err(|error| error.to_string()));
        let output = child
            .wait_with_output()
            .map_err(|error| format!("the host reader did not finish: {error}"))?;
        written?;
        if output.status.success() {
            let answer: T = serde_json::from_slice(&output.stdout)
                .map_err(|error| format!("the host reader answered unreadably: {error}"))?;
            self.requests += answer.cost().rest_requests;
            return Ok(answer);
        }
        match serde_json::from_slice::<Refusal>(&output.stdout) {
            Ok(refusal) => {
                self.requests += refusal.cost.rest_requests;
                Err(refusal.reason)
            }
            Err(_) => Err(format!(
                "the host reader failed: {}",
                String::from_utf8_lossy(&output.stderr).trim()
            )),
        }
    }

    /// The merged change request whose merge made `commit`, if one did.
    pub fn merged_change(&mut self, phase: &str, commit: &str) -> Result<Option<Change>, String> {
        let answer: MergedChange = self.ask(
            phase,
            &Query::MergedChange {
                repository: self.repository.clone(),
                commit: commit.parse()?,
            },
        )?;
        Ok(answer.change)
    }

    /// The runs at `commit` of `events`, every event when empty, by creation.
    pub fn commit_runs(
        &mut self,
        phase: &str,
        commit: &str,
        events: &[&str],
    ) -> Result<Vec<Run>, String> {
        let answer: CommitRuns = self.ask(
            phase,
            &Query::CommitRuns {
                repository: self.repository.clone(),
                commit: commit.parse()?,
                events: events.iter().map(|event| (*event).to_owned()).collect(),
            },
        )?;
        Ok(answer.runs)
    }

    /// Every artifact named `name`, newest first, back to the artifact id `after` when one is given,
    /// reading at most `max_pages` pages.
    pub fn named_artifacts(
        &mut self,
        phase: &str,
        name: &str,
        after: Option<&str>,
        max_pages: u32,
    ) -> Result<NamedArtifacts, String> {
        self.ask(
            phase,
            &Query::NamedArtifacts {
                repository: self.repository.clone(),
                name: name.to_owned(),
                after: after
                    .map(|id| {
                        id.parse()
                            .map_err(|_| format!("{id:?} is not an artifact id"))
                    })
                    .transpose()?,
                max_pages,
            },
        )
    }

    /// Download artifact `id`'s archive, answering where it lies.
    pub fn download(&mut self, phase: &str, id: &str) -> Result<PathBuf, String> {
        let output = self.scratch.join(format!("artifact-{id}.zip"));
        let _: ArtifactDownload = self.ask(
            phase,
            &Query::Artifact {
                repository: self.repository.clone(),
                id: id
                    .parse()
                    .map_err(|_| format!("{id:?} is not an artifact id"))?,
                output: output.clone(),
            },
        )?;
        Ok(output)
    }

    /// Download artifact `id` and answer each of `names` it holds, none over `limit` bytes.
    pub fn members(
        &mut self,
        phase: &str,
        id: &str,
        names: &[&str],
        limit: u64,
    ) -> Result<Vec<(String, Vec<u8>)>, String> {
        let archive = self.download(phase, id)?;
        let members = read_members(&archive, id, names, limit);
        let _ = std::fs::remove_file(&archive);
        members
    }
}

/// Each of `names` the archive of artifact `id` holds, none over `limit` bytes.
pub fn read_members(
    archive: &Path,
    id: &str,
    names: &[&str],
    limit: u64,
) -> Result<Vec<(String, Vec<u8>)>, String> {
    let file = std::fs::File::open(archive).map_err(|error| error.to_string())?;
    let mut archive = zip::ZipArchive::new(file)
        .map_err(|error| format!("artifact {id} is not a readable archive: {error}"))?;
    let mut members = Vec::new();
    for name in names {
        let Ok(member) = archive.by_name(name) else {
            continue;
        };
        let mut bytes = Vec::new();
        member
            .take(limit + 1)
            .read_to_end(&mut bytes)
            .map_err(|error| format!("cannot read {name} of artifact {id}: {error}"))?;
        if bytes.len() as u64 > limit {
            return Err(format!(
                "{name} of artifact {id} is over the {limit} byte limit"
            ));
        }
        members.push(((*name).to_owned(), bytes));
    }
    Ok(members)
}

/// An answer that says what it cost.
pub trait Costed {
    /// The requests it took.
    fn cost(&self) -> &QueryCost;
}

macro_rules! costed {
    ($($answer:ty),*) => {$(
        impl Costed for $answer {
            fn cost(&self) -> &QueryCost {
                &self.cost
            }
        }
    )*};
}
costed!(MergedChange, CommitRuns, NamedArtifacts, ArtifactDownload);

/// The child's side: read one question from stdin, ask onevcs, answer on stdout. A refusal
/// exits 1 with its reason and cost as JSON on stdout and the reason on stderr.
pub fn answer() -> ExitCode {
    let mut body = Vec::new();
    if let Err(error) = std::io::stdin().read_to_end(&mut body) {
        return refuse(
            &format!("cannot read the question: {error}"),
            QueryCost::default(),
        );
    }
    let query: Query = match serde_json::from_slice(&body) {
        Ok(query) => query,
        Err(error) => {
            return refuse(
                &format!("unreadable question: {error}"),
                QueryCost::default(),
            );
        }
    };
    let answered = match asked(&query) {
        Ok(answered) => answered,
        Err(Asked::Invalid(reason)) => return refuse(&reason, QueryCost::default()),
        Err(Asked::Refused(error)) => return refuse(&error.reason, error.cost),
    };
    match std::io::stdout()
        .lock()
        .write_all(answered.to_string().as_bytes())
    {
        Ok(()) => ExitCode::SUCCESS,
        Err(_) => ExitCode::FAILURE,
    }
}

enum Asked {
    Invalid(String),
    Refused(HostQueryError),
}

fn asked(query: &Query) -> Result<Value, Asked> {
    let json = |value: Result<Value, serde_json::Error>| {
        value.map_err(|error| Asked::Invalid(error.to_string()))
    };
    match query {
        Query::MergedChange { repository, commit } => {
            let request = MergedChangeRequest {
                repo: repository.clone(),
                commit: commit.clone(),
            };
            json(serde_json::to_value(
                host_query::merged_change(&request).map_err(Asked::Refused)?,
            ))
        }
        Query::CommitRuns {
            repository,
            commit,
            events,
        } => {
            let request = CommitRunsRequest {
                repository: repository.clone(),
                commit: CommitSelector::Commit(commit.clone()),
                events: events.clone(),
            };
            json(serde_json::to_value(
                host_query::commit_runs(&request).map_err(Asked::Refused)?,
            ))
        }
        Query::NamedArtifacts {
            repository,
            name,
            after,
            max_pages,
        } => {
            let request = NamedArtifactsRequest {
                repo: repository.clone(),
                name: name.clone(),
                after: after
                    .map(|id| id.to_string().parse::<PositiveId>())
                    .transpose()
                    .map_err(Asked::Invalid)?,
                if_changed_from: None,
                max_pages: *max_pages,
            };
            json(serde_json::to_value(
                host_query::named_artifacts(&request).map_err(Asked::Refused)?,
            ))
        }
        Query::Artifact {
            repository,
            id,
            output,
        } => {
            let request = ArtifactRequest {
                repo: repository.clone(),
                artifact_id: id
                    .to_string()
                    .parse::<PositiveId>()
                    .map_err(Asked::Invalid)?,
                output: output.clone(),
            };
            json(serde_json::to_value(
                host_query::artifact(&request).map_err(Asked::Refused)?,
            ))
        }
    }
}

fn refuse(reason: &str, cost: QueryCost) -> ExitCode {
    let refusal = Refusal {
        reason: reason.to_owned(),
        cost,
    };
    let _ = std::io::stdout().lock().write_all(
        serde_json::to_string(&refusal)
            .unwrap_or_default()
            .as_bytes(),
    );
    let _ = writeln!(std::io::stderr().lock(), "{reason}");
    ExitCode::FAILURE
}
