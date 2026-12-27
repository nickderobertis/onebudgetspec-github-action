//! The rolling history a base push reads and saves: one entry of `budget-history-rolling` holding
//! every base commit since the newest checkpoint. What an entry holds, which ones to take in and
//! when a checkpoint is due are onebudgetspec's `history::roll`; this answers its questions of the
//! host through [`Reader`], each once a run, so `finish` rolls the finished run forward over what
//! `report` already read.
use std::collections::{BTreeMap, BTreeSet};
use std::num::NonZeroU32;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};

use chrono::{DateTime, Utc};
use onebudgetspec_core::history::cache::HostCache;
use onebudgetspec_core::history::provider::{
    CommitListing, CommitsQuery, Cost, Downloaded, EntriesQuery, ListedEntry, Listing, Provider,
    ProviderError, Workspace,
};
use onebudgetspec_core::history::{
    HistoryPack, Measurements, PACK_FILE, Push, ROLLING_ARTIFACT, ROLLING_FILE, RUN_FILE,
    RolledPush, Store, UPDATE_FILE, Unit, roll,
};
use onevcs::host_query::RepositorySlug;
use serde::{Deserialize, Serialize};

use crate::host::{NamedArtifact, Reader, read_members};
use crate::merged::{ARTIFACT_PAGES, PHASE};
use crate::proxy::Wiring;
use crate::state::{self, Failure, file};

/// The largest member of an entry read, as the plugin reads one: a push never rolls forward from
/// an entry its readers refuse.
const MAX_MEMBER_BYTES: u64 = 64 * 1024 * 1024;
/// The artifacts on one page of the host's listing.
const PAGE_ENTRIES: u32 = 100;
/// The most pages one listing reads, as the plugin's own reads do.
const ENTRY_PAGES: u32 = 50;
/// The most rolling entries one push gives up on, so an outage ends as an outage.
const MAX_GIVEN_UP: usize = 3;

/// What the host answered this run, kept in its state directory between `report` and `finish`.
#[derive(Default, Serialize, Deserialize)]
struct Answers {
    listings: Vec<Answered>,
    /// The files of each entry downloaded, by its key.
    downloaded: BTreeMap<String, Vec<String>>,
    /// Rolling entries the host lists and this run could not read, taken as expired: onebudgetspec
    /// then reads what they held from the results entries.
    given_up: BTreeSet<String>,
    /// Every request sent, the refused ones among them.
    #[serde(skip)]
    requests: u32,
    /// Entries that failed since they were last weighed.
    #[serde(skip)]
    failed: BTreeMap<String, Unread>,
}

/// One listing answered.
#[derive(Serialize, Deserialize)]
struct Answered {
    artifact: String,
    after: Option<String>,
    newest: Option<NonZeroU32>,
    entries: Vec<ListedEntry>,
    complete: bool,
    /// The most pages it was let read.
    max_pages: u32,
}

/// How an entry could not be read.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Unread {
    /// Its download failed, which another push may not find.
    Unreached,
    /// It was downloaded and is no readable archive, which no later read changes.
    Damaged,
}

impl Answered {
    /// This answer to `query`, when it holds one: a listing cut short of the pages `query` may read
    /// answers only what lies within it.
    fn answers(&self, query: &EntriesQuery) -> Option<Listing> {
        if self.artifact != query.artifact {
            return None;
        }
        let read_in_full = self.complete || self.max_pages >= max_pages(query);
        if self.after == query.after && self.newest == query.newest && read_in_full {
            return Some(listing(
                self.entries.clone(),
                self.complete,
                Cost::default(),
            ));
        }
        if self.after.is_some() || self.newest.is_some() || query.newest.is_some() {
            return None;
        }
        // A listing from the newest entry back holds every shorter one.
        let reached = query
            .after
            .as_ref()
            .and_then(|after| self.entries.iter().position(|entry| entry.key == *after));
        match reached {
            Some(at) => Some(listing(self.entries[..at].to_vec(), true, Cost::default())),
            None => self
                .complete
                .then(|| listing(self.entries.clone(), true, Cost::default())),
        }
    }
}

/// The most pages answering `query` reads.
fn max_pages(query: &EntriesQuery) -> u32 {
    query.newest.map_or(ENTRY_PAGES, |newest| {
        newest.get().div_ceil(PAGE_ENTRIES).min(ENTRY_PAGES)
    })
}

fn listing(entries: Vec<ListedEntry>, complete: bool, cost: Cost) -> Listing {
    Listing::new(entries, complete, None, cost)
}

/// The host as onebudgetspec asks it, through this run's request counter.
#[derive(Clone)]
struct Host {
    wiring: Wiring,
    repository: RepositorySlug,
    directory: PathBuf,
    answers: Arc<Mutex<Answers>>,
}

impl Host {
    fn answers(&self) -> MutexGuard<'_, Answers> {
        self.answers.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn reader(&self) -> Reader<'_> {
        Reader::new(&self.wiring, self.repository.clone(), &self.directory)
    }

    fn files(&self, key: &str) -> PathBuf {
        self.directory.join("entries").join(key)
    }

    /// Entry `key` as a reader of the report knows it: the commit whose push saved it.
    fn named(&self, key: &str) -> String {
        self.answers()
            .listings
            .iter()
            .find_map(|listed| {
                let entry = listed.entries.iter().find(|entry| entry.key == key)?;
                Some(format!("commit {}'s {}", entry.head_sha, listed.artifact))
            })
            .unwrap_or_else(|| format!("artifact {key}"))
    }

    /// Download entry `key`'s files into this run's own directory, once.
    fn download(&self, key: &str) -> Result<Cost, ProviderError> {
        let failed = |how: Unread, reason: String| {
            self.answers().failed.insert(key.to_owned(), how);
            ProviderError::new(format!("{}: {reason}", self.named(key)))
        };
        let mut reader = self.reader();
        let archive = reader.download(PHASE, key);
        let cost = self.spent(&reader);
        let archive = archive.map_err(|reason| {
            failed(
                Unread::Unreached,
                format!("could not download its artifact: {reason}"),
            )
        })?;
        let members = read_members(
            &archive,
            key,
            &[RUN_FILE, UPDATE_FILE, PACK_FILE, ROLLING_FILE],
            MAX_MEMBER_BYTES,
        );
        let _ = std::fs::remove_file(&archive);
        let members = members.map_err(|reason| failed(Unread::Damaged, reason))?;
        let directory = self.files(key);
        let unwritable =
            |error: std::io::Error| ProviderError::new(format!("{}: {error}", directory.display()));
        std::fs::create_dir_all(&directory).map_err(unwritable)?;
        let mut names = Vec::new();
        for (name, bytes) in members {
            std::fs::write(directory.join(&name), bytes).map_err(unwritable)?;
            names.push(name);
        }
        self.answers().downloaded.insert(key.to_owned(), names);
        Ok(cost)
    }

    /// What `reader` sent, counted.
    fn spent(&self, reader: &Reader<'_>) -> Cost {
        self.answers().requests += reader.requests;
        Cost::new(reader.requests, reader.requests).unwrap_or_default()
    }
}

impl Provider for Host {
    fn entries(&self, query: &EntriesQuery) -> Result<Listing, ProviderError> {
        let known = {
            let answers = self.answers();
            answers
                .listings
                .iter()
                .find_map(|listed| listed.answers(query))
        };
        let mut listing = if let Some(listing) = known {
            listing
        } else {
            let max_pages = max_pages(query);
            let mut reader = self.reader();
            let refused = |reason: String| {
                ProviderError::new(format!(
                    "could not list the {} artifacts: {reason}",
                    query.artifact
                ))
            };
            let listed =
                reader.named_artifacts(PHASE, &query.artifact, query.after.as_deref(), max_pages);
            let cost = self.spent(&reader);
            let listed = listed.map_err(refused)?;
            let entries = entries(&listed.artifacts).map_err(refused)?;
            self.answers().listings.push(Answered {
                artifact: query.artifact.clone(),
                after: query.after.clone(),
                newest: query.newest,
                entries: entries.clone(),
                complete: listed.complete,
                max_pages,
            });
            listing(entries, listed.complete, cost)
        };
        let answers = self.answers();
        for entry in &mut listing.entries {
            entry.expired |= answers.given_up.contains(&entry.key);
        }
        Ok(listing)
    }

    fn entry(
        &self,
        _repository: &str,
        key: &str,
        output: &Path,
    ) -> Result<Downloaded, ProviderError> {
        let held = self.answers().downloaded.contains_key(key);
        let cost = if held {
            Cost::default()
        } else {
            self.download(key)?
        };
        let names = self
            .answers()
            .downloaded
            .get(key)
            .cloned()
            .unwrap_or_default();
        for name in &names {
            std::fs::copy(self.files(key).join(name), output.join(name))
                .map_err(|error| ProviderError::new(format!("cannot copy {name}: {error}")))?;
        }
        Ok(Downloaded::new(names, cost))
    }

    fn workspace(&self, _directory: &Path) -> Result<Workspace, ProviderError> {
        Err(ProviderError::new(
            "a base push names its own repository; nothing asks for the checkout's",
        ))
    }

    fn commits(&self, _query: &CommitsQuery) -> Result<CommitListing, ProviderError> {
        Err(ProviderError::new(
            "a base push names its checkout's commits; nothing lists the host's",
        ))
    }
}

/// `artifacts` as entries, but for a fork's and one of no branch, which no history can place.
fn entries(artifacts: &[NamedArtifact]) -> Result<Vec<ListedEntry>, String> {
    let time = |text: &str| {
        DateTime::parse_from_rfc3339(text)
            .map(|time| time.with_timezone(&Utc))
            .map_err(|error| format!("the host named a time {text:?}: {error}"))
    };
    artifacts
        .iter()
        .filter(|artifact| artifact.same_repository)
        .filter_map(|artifact| {
            let branch = artifact.head_branch.as_deref()?;
            (!branch.trim().is_empty()).then_some((artifact, branch))
        })
        .map(|(artifact, branch)| {
            let mut entry = ListedEntry::new(
                artifact.id.clone(),
                branch,
                artifact.head_sha.as_str(),
                time(artifact.created_at.as_str())?,
            );
            entry.expires_at = artifact
                .expires_at
                .as_ref()
                .map(|expiry| time(expiry.as_str()))
                .transpose()?;
            entry.expired = artifact.expired;
            Ok(entry)
        })
        .collect()
}

/// The artifacts a repository's base pushes save, as the action's inputs name them.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Artifacts {
    /// Each run's results.
    pub results: String,
    /// The checkpoints earlier releases saved apart.
    pub history: String,
}

/// One base branch's rolling history, as this run reads it.
pub struct Rolling {
    host: Host,
    store: Store,
    unit: Unit,
}

impl Rolling {
    /// `repository`'s history on `base_ref`, its answers kept under `state_directory`.
    pub fn open(
        wiring: &Wiring,
        repository: &RepositorySlug,
        base_ref: &str,
        artifacts: &Artifacts,
        state_directory: &Path,
    ) -> Result<Self, Failure> {
        let directory = state_directory.join(file::ROLLING_READS);
        std::fs::create_dir_all(&directory).map_err(|error| {
            Failure::output(format!(
                "cannot create {}: {error}; choose a writable --out",
                directory.display()
            ))
        })?;
        let saved = directory.join(file::ANSWERS);
        let answers: Answers = if saved.is_file() {
            serde_json::from_value(state::read_json(&saved)?).map_err(|error| {
                Failure::output(format!(
                    "{} is unreadable: {error}; re-run the report step",
                    saved.display()
                ))
            })?
        } else {
            Answers::default()
        };
        let host = Host {
            wiring: wiring.clone(),
            repository: repository.clone(),
            directory: directory.clone(),
            answers: Arc::new(Mutex::new(answers)),
        };
        Ok(Self {
            store: Store::new(host.clone(), HostCache::new(directory.join("cache"))),
            host,
            unit: Unit::new(repository.as_str())
                .on(base_ref)
                .measured(Measurements::Ci {
                    history: artifacts.history.clone(),
                    artifact: artifacts.results.clone(),
                }),
        })
    }

    /// Take the results listing the merged pull request's look-up read, `complete` where it holds
    /// every entry, so rolling forward asks again only for what lies beyond it.
    pub fn listed(&self, results: &str, artifacts: &[NamedArtifact], complete: bool) {
        if let Ok(entries) = entries(artifacts) {
            self.host.answers().listings.push(Answered {
                artifact: results.to_owned(),
                after: None,
                newest: None,
                entries,
                complete,
                max_pages: ARTIFACT_PAGES,
            });
        }
    }

    /// The history rolled forward to `push`, a rolling entry that cannot be read passed over as
    /// one the host no longer keeps.
    pub fn roll(&self, push: &Push, every: NonZeroU32) -> Result<RolledPush, String> {
        loop {
            let rolled = roll(&self.store, &self.unit, push, every);
            if !self.give_up(rolled.is_err()) {
                return rolled.map_err(|error| error.reason);
            }
        }
    }

    /// Whether any rolling entry that failed since the last call is now given up on: a damaged one
    /// always, one not downloaded only where that `stopped` the push.
    fn give_up(&self, stopped: bool) -> bool {
        let mut answers = self.host.answers();
        let failed = std::mem::take(&mut answers.failed);
        let rolling: Vec<String> = failed
            .into_iter()
            .filter(|(_, how)| stopped || *how == Unread::Damaged)
            .map(|(key, _)| key)
            .filter(|key| {
                answers.listings.iter().any(|listed| {
                    listed.artifact == ROLLING_ARTIFACT
                        && listed.entries.iter().any(|entry| entry.key == *key)
                })
            })
            .collect();
        let before = answers.given_up.len();
        if before < MAX_GIVEN_UP {
            answers.given_up.extend(rolling);
        }
        answers.given_up.len() > before
    }

    /// Whether the newest rolling entry of a commit in `commits` is `sha`'s own, saved by an
    /// earlier run of this push's job.
    pub fn holds_own(&self, sha: &str, commits: &[onebudgetspec_core::history::Commit]) -> bool {
        let answers = self.host.answers();
        answers
            .listings
            .iter()
            .filter(|listed| listed.artifact == ROLLING_ARTIFACT)
            .flat_map(|listed| &listed.entries)
            .find(|entry| {
                entry.branch == self.unit.base_ref
                    && commits.iter().any(|commit| commit.sha == entry.head_sha)
            })
            .is_some_and(|entry| {
                entry.head_sha == sha && !entry.expired && !answers.given_up.contains(&entry.key)
            })
    }

    /// Whether entry `key` is downloaded already.
    pub fn is_read(&self, key: &str) -> bool {
        self.host.answers().downloaded.contains_key(key)
    }

    /// The checkpoint rolling entry `key` holds.
    pub fn checkpoint(&self, key: &str) -> Result<HistoryPack, String> {
        if !self.is_read(key) {
            self.host.download(key).map_err(|error| error.reason)?;
        }
        let path = self.host.files(key).join(PACK_FILE);
        let bytes = std::fs::read(&path)
            .map_err(|error| format!("{} holds no {PACK_FILE}: {error}", self.host.named(key)))?;
        serde_json::from_slice(&bytes).map_err(|error| {
            format!(
                "{}: {PACK_FILE} does not read: {error}",
                self.host.named(key)
            )
        })
    }

    /// The requests this run has sent for the rolling history.
    pub fn requests(&self) -> u32 {
        self.host.answers().requests
    }

    /// Keep every answer for `finish`.
    pub fn keep(&self) -> Result<(), Failure> {
        state::write_json(
            &self.host.directory.join(file::ANSWERS),
            &*self.host.answers(),
        )
    }
}
