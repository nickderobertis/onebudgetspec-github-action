//! `report`: settle every budget from saved results or an ordinary check, then save one result
//! compared through core. No scalar is computed here and no measurement is run to fill a row.
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode, Stdio};
use std::time::{SystemTime, UNIX_EPOCH};

use onebudgetspec_core::ListedBudget;
use onebudgetspec_core::comparison::{BudgetRun, validate_history};
use onebudgetspec_core::delivery::{DeliveryResult, HistoricalFlag, PublishRequest};
use onebudgetspec_core::history::{
    BaseHistory, CheckpointSetup, Commit, HistoryPack, HistoryUpdate, ROLLING_ARTIFACT,
};
use onebudgetspec_core::measured::{
    self, MeasuredComparison, MeasuredInput, MeasuredList, MeasuredRun,
};
use onevcs::host_query::RepositorySlug;
use serde::Deserialize;
use serde_json::{Value, json};

use crate::catalog;
use crate::checkout;
use crate::cli::{Mode, ReportArgs, ReproduceArgs};
use crate::finish;
use crate::history::{self, Prior, Reach, Saving};
use crate::host::Reader;
use crate::job_log::{self, JobLog};
use crate::merged::{self, Listing};
use crate::proxy::{self, Wiring};
use crate::rolling::{Artifacts, Rolling};
use crate::rows::{self, Asked, SavedResults, Taken};
use crate::saved::NO_SAVED_RESULT;
use crate::settings;
use crate::state::{self, Destination, Failure, Phases, file};
use crate::tools;

/// The current time as Unix seconds.
pub fn now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0.0, |elapsed| elapsed.as_secs_f64())
}

/// Run the ordinary report over saved input through core's own command, which judges nothing
/// again: the judgement saved with the input is shown as it was made.
pub fn compare(core: &Path, input: &Path) -> Result<MeasuredComparison, Failure> {
    let output = tools::capture(
        Command::new(core)
            .args(["report", "--json", "--input"])
            .arg(input),
        "onebudgetspec report",
    )?;
    let mut compared: MeasuredComparison =
        serde_json::from_slice(&output.stdout).map_err(|error| {
            Failure::invalid(format!(
                "onebudgetspec report refused {}: {}{error}",
                input.display(),
                String::from_utf8_lossy(&output.stderr)
            ))
        })?;
    for row in &mut compared.report.rows {
        // Core appends each base commit's shortfall to a row's reason, which on a row with no
        // figure would name causes this reason exists not to claim. `baseline_n` still shows them.
        if row
            .unavailable
            .as_deref()
            .is_some_and(|reason| reason.starts_with(NO_SAVED_RESULT))
        {
            row.unavailable = Some(NO_SAVED_RESULT.to_owned());
        }
    }
    Ok(compared)
}

/// Save the comparison and the Markdown beside it, diagnostics appended.
pub fn save_report(
    out: &Path,
    compared: &mut MeasuredComparison,
    diagnostics: &[String],
) -> Result<String, Failure> {
    compared.report.diagnostics.extend_from_slice(diagnostics);
    let markdown = measured::render_markdown(compared);
    state::write_json(&out.join(file::REPORT), compared)?;
    state::write_bytes(&out.join(file::MARKDOWN), markdown.as_bytes())?;
    Ok(markdown)
}

struct Config<'a> {
    args: &'a ReportArgs,
    repository: RepositorySlug,
    head_sha: String,
    base_sha: String,
    excluded: Vec<String>,
    job_labels: Vec<String>,
    omitted: Vec<String>,
}

impl<'a> Config<'a> {
    fn validated(args: &'a ReportArgs) -> Result<Self, Failure> {
        let invalid = |what: &str| Failure::invalid(format!("{what}; see --help"));
        let repository: RepositorySlug = args
            .repo
            .parse()
            .map_err(|_| invalid("--repo must be OWNER/NAME"))?;
        if args.attempt == 0 {
            return Err(invalid("--attempt must be positive"));
        }
        if [&args.artifact_name, &args.history_artifact_name]
            .into_iter()
            .any(|name| name == ROLLING_ARTIFACT)
        {
            return Err(invalid(&format!(
                "--artifact-name and --history-artifact-name must not be {ROLLING_ARTIFACT}, where base pushes save the rolling history"
            )));
        }
        if args.artifact_name.trim().is_empty() {
            return Err(invalid("--artifact-name must not be blank"));
        }
        if args.history_artifact_name.trim().is_empty() {
            return Err(invalid("--history-artifact-name must not be blank"));
        }
        if let Some(history_out) = &args.history_out
            && job_log::resolved(history_out)?.starts_with(job_log::resolved(&args.out)?)
        {
            return Err(invalid(
                "--history-out lies inside --out, whose files are uploaded as the results; choose a directory outside it",
            ));
        }
        if args.history_artifact_name == args.artifact_name {
            return Err(invalid(
                "--history-artifact-name must differ from --artifact-name, whose artifact keeps its own files",
            ));
        }
        if args.mode == Mode::PullRequest && !args.change_url.starts_with("https://") {
            return Err(invalid("--mode pull-request needs an https --change-url"));
        }
        if args.mode == Mode::Base && args.base_ref.trim().is_empty() {
            return Err(invalid("--mode base needs --base-ref"));
        }
        if !args.saved_results_artifacts.is_empty() {
            if matches!(args.mode, Mode::Base | Mode::Privileged) {
                return Err(invalid(
                    "--saved-results-artifacts applies only to a pull-request or read-only run",
                ));
            }
            if args.saved_results_dir.is_none() {
                return Err(invalid(
                    "--saved-results-artifacts needs --saved-results-dir",
                ));
            }
        }
        let excluded = catalog::split_list(&args.enforcement_exclude_labels);
        let job_labels = catalog::split_list(&args.labels);
        let omitted = catalog::split_list(&args.omit_labels);
        let pattern = |label: &String| {
            label.starts_with(|first: char| first.is_ascii_lowercase())
                && label
                    .chars()
                    .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-')
        };
        if let Some(bad) = excluded
            .iter()
            .chain(&job_labels)
            .chain(&omitted)
            .find(|label| !pattern(label))
        {
            return Err(Failure::invalid(format!(
                "label {bad} must match ^[a-z][a-z0-9-]*$; see --help"
            )));
        }
        let head_sha = match &args.head_sha {
            Some(head) => head.clone(),
            None => checkout::head().map_err(|reason| {
                Failure::invalid(format!(
                    "cannot read HEAD: {reason}; run inside a checkout or pass --head-sha"
                ))
            })?,
        };
        let base_sha = args.base_sha.clone().unwrap_or_else(|| head_sha.clone());
        Ok(Self {
            args,
            repository,
            head_sha,
            base_sha,
            excluded,
            job_labels,
            omitted,
        })
    }

    fn asked(&self) -> Asked<'_> {
        Asked {
            mode: self.args.mode,
            collect_only: self.args.collect_only,
            job_labels: &self.job_labels,
            saved_results: !self.args.saved_results_artifacts.is_empty(),
        }
    }
}

/// Every budget's part in this run, settled: what it took, then its commands run.
struct Settled {
    current: MeasuredRun,
    own: Vec<(String, PathBuf)>,
    invocation_exit: Option<i32>,
    invocation_reason: Option<String>,
    diagnostics: Vec<String>,
}

fn settle_rows(
    config: &Config<'_>,
    listed: &MeasuredList,
    core_cli: &Path,
    (wiring, reader, listing): (&Wiring, &mut Reader<'_>, &mut Listing),
    phases: &mut Phases,
    log: Option<&JobLog>,
) -> Settled {
    let args = config.args;
    let budgets = &listed.list.budgets;
    let (shown, omitted_line) = shown_budgets(config, budgets);
    let mut sorted = rows::sort_catalog(&config.asked(), &shown, wiring);
    let mut diagnostics = std::mem::take(&mut sorted.diagnostics);
    diagnostics.extend(omitted_line);
    let phase_start = now();
    let mut taken = Taken::default();
    if args.mode == Mode::Base && reads_host(config) {
        rows::take_merged_run(
            reader,
            listing,
            &config.head_sha,
            &shown,
            &mut sorted,
            &mut taken,
            &mut diagnostics,
        );
    }
    phases.archive = now() - phase_start;
    if !args.saved_results_artifacts.is_empty() {
        let from = SavedResults {
            pattern: &args.saved_results_artifacts,
            directory: args.saved_results_dir.as_deref(),
            download: &args.saved_results_download,
            head_sha: &config.head_sha,
            excluded: &config.excluded,
        };
        rows::take_saved_results(
            &from,
            budgets,
            &shown,
            &mut sorted,
            &mut taken,
            &mut diagnostics,
        );
    }
    let phase_start = now();
    let checked = rows::check_partitioned(
        core_cli,
        wiring,
        &shown,
        &sorted.runnable,
        &config.excluded,
        denies_credentials(args.mode),
        log.map(|log| (log, "budgets")),
    );
    phases.check = now() - phase_start;
    let invocation_exit = checked.invocation_exit;
    let invocation_reason = checked.invocation_reason.clone();
    let own = sorted.own.clone();
    let current = rows::measured_run(
        current_run(config, budgets.clone()),
        listed,
        checked,
        taken,
        sorted.unavailable,
    );
    if args.collect_only && !measured(&current.run) {
        diagnostics.push(none_measured(&current.run));
    }
    Settled {
        current,
        own,
        invocation_exit,
        invocation_reason,
        diagnostics,
    }
}

/// The one plain line a collect-only run that measured nothing gives, naming every budget.
fn none_measured(run: &BudgetRun) -> String {
    let names: Vec<&str> = run.unavailable.iter().map(|row| row.id.as_str()).collect();
    format!(
        "No budget was measured on this run, so no result is saved: no job of it handed over a figure for {}.",
        if names.is_empty() {
            "any budget".to_owned()
        } else {
            names.join(", ")
        }
    )
}

/// `report`, keeping why it stopped in the job log when it has one.
pub fn run(args: &ReportArgs) -> Result<ExitCode, Failure> {
    let log = args
        .job_log
        .as_deref()
        .map(|directory| JobLog::open(directory, &args.out))
        .transpose()?;
    let answer = report(args, log.as_ref());
    if let (Err(failure), Some(log)) = (&answer, &log) {
        log.save_no_verdict(failure);
    }
    answer
}

/// What the base history read gave this run: how a base push saves its own, how far back the file
/// before goes and the file itself, the branch's commits from the checkout, and what the read cost.
struct Read {
    saving: Saving,
    reach: Reach,
    prior: Option<(Vec<u8>, Prior)>,
    commits: Vec<Commit>,
    cost: Value,
}

fn report(args: &ReportArgs, log: Option<&JobLog>) -> Result<ExitCode, Failure> {
    let config = Config::validated(args)?;
    let started_at = args.started_at.unwrap_or_else(now);
    let out = &args.out;
    let (state_directory, wiring) = prepared(args)?;
    let mut reader = Reader::new(&wiring, config.repository.clone(), &state_directory);
    let mut listing = Listing::new(&args.artifact_name);
    let core_cli = tools::locate(tools::CORE)?;
    let files = catalog::discover(&catalog::split_list(&args.budget_files))?;
    let listed = catalog::list(&core_cli, &files)?;
    let mut phases = Phases {
        install: args.install_seconds,
        ..Phases::default()
    };
    let Settled {
        mut current,
        own,
        invocation_exit,
        invocation_reason,
        mut diagnostics,
    } = settle_rows(
        &config,
        &listed,
        &core_cli,
        (&wiring, &mut reader, &mut listing),
        &mut phases,
        log,
    );
    let settings::Checkout {
        analysis,
        checkpoints,
    } = settings::checkout().map_err(|reason| refused_settings(&reason))?;
    current.analysis = analysis;

    let phase_start = now();
    let read = read_and_fill(
        &config,
        &current,
        checkpoints,
        (&wiring, &mut reader, &mut listing),
        &mut diagnostics,
    )?;
    phases.archive += now() - phase_start;
    diagnostics.extend(mode_diagnostics(args, &main_artifact(args, &own)));
    state::write_json(&out.join(file::BUDGET_RUN), &current)?;
    let history = history::base_history(
        &args.repo,
        &args.base_ref,
        read.commits.clone(),
        read.prior.as_ref(),
    );
    let judged = judged_input(&without_omitted(&current, &config.omitted), &history)?;
    diagnostics.extend(judged.comment_line.clone());
    compare_and_save(&core_cli, args, &judged.input, &diagnostics, &mut phases)?;

    let continuation = Continuation {
        config: &config,
        started_at,
        phases: &phases,
        own: &own,
        diagnostics: &diagnostics,
        invocation: (invocation_exit, invocation_reason.as_deref()),
        read: &read,
        checkpoints,
        settings_line: Some(&judged.log_line),
    }
    .to_json();
    state::write_json(&state_directory.join(file::CONTINUATION), &continuation)?;
    hand_over(
        args,
        &continuation,
        &wiring,
        &main_artifact(args, &own),
        log,
    )
}

/// The state directory, emptied of an earlier run's requests and host answers, the run's wiring, and
/// an empty directory for the push's history. A reused `--out` loses the history files only a base push of
/// this release or an earlier one saved.
fn prepared(args: &ReportArgs) -> Result<(PathBuf, Wiring), Failure> {
    let state_directory = state::state_directory(&args.out);
    std::fs::create_dir_all(&state_directory).map_err(|error| {
        Failure::output(format!(
            "cannot create {}: {error}; choose a writable --out",
            state_directory.display()
        ))
    })?;
    if let Some(history_out) = &args.history_out {
        reset_history_out(history_out)?;
    }
    let rolling_reads = state_directory.join(file::ROLLING_READS);
    match std::fs::remove_dir_all(&rolling_reads) {
        Err(error) if error.kind() != std::io::ErrorKind::NotFound => {
            return Err(Failure::output(format!(
                "cannot reset {}: {error}; choose a writable --out",
                rolling_reads.display()
            )));
        }
        _ => {}
    }
    for saved in [file::UPDATE, file::ROLLING] {
        remove_earlier(&args.out.join(saved), "--out")?;
    }
    let wiring = fresh_wiring(&state_directory)?;
    Ok((state_directory, wiring))
}

/// A phased run stops here for the main upload; any other completes now and prints its report.
fn hand_over(
    args: &ReportArgs,
    continuation: &Value,
    wiring: &Wiring,
    main_artifact: &str,
    log: Option<&JobLog>,
) -> Result<ExitCode, Failure> {
    let out = &args.out;
    if args.phased {
        finish::write_interim_telemetry(out, continuation, &wiring.log)?;
        writeln!(std::io::stdout().lock(), "main-artifact={main_artifact}")
            .map_err(|error| Failure::output(format!("output failed: {error}")))?;
        return Ok(ExitCode::SUCCESS);
    }
    let answer = finish::complete(out, "none", log)?;
    let markdown = std::fs::read_to_string(out.join(file::MARKDOWN)).unwrap_or_default();
    write!(std::io::stdout().lock(), "{markdown}")
        .map_err(|error| Failure::output(format!("output failed: {error}")))?;
    Ok(answer)
}

/// What `finish` needs from `report`.
struct Continuation<'a> {
    config: &'a Config<'a>,
    started_at: f64,
    phases: &'a Phases,
    own: &'a [(String, PathBuf)],
    diagnostics: &'a [String],
    invocation: (Option<i32>, Option<&'a str>),
    read: &'a Read,
    checkpoints: CheckpointSetup,
    settings_line: Option<&'a str>,
}

impl Continuation<'_> {
    fn to_json(&self) -> Value {
        let args = self.config.args;
        json!({
            "started_at": self.started_at,
            "phases": self.phases.to_json(),
            "own": self.own.iter().map(|(id, input)| json!({"id": id, "input": input})).collect::<Vec<_>>(),
            "job_labels": self.config.job_labels,
            "diagnostics": self.diagnostics,
            "omit_labels": self.config.omitted,
            "destination": destination(args).map(|to| json!({"change_url": to.change_url, "key": to.key})),
            "invocation_exit": self.invocation.0,
            "invocation_reason": self.invocation.1,
            "phased": args.phased,
            "deny_credentials": denies_credentials(args.mode),
            "history_cost": self.read.cost,
            "run_own": args.mode != Mode::Privileged && !args.collect_only,
            "history_save": (args.mode == Mode::Base).then_some(&self.read.saving),
            "checkpoint_every": self.checkpoints.every(),
            "collect_only": args.collect_only,
            "base": args.mode == Mode::Base,
            "base_ref": args.base_ref,
            "base_sha": self.config.base_sha,
            "prior_path": self.read.prior.as_ref().map(|_| prior_path(args)),
            "history_out": args.history_out,
            "settings_line": self.settings_line,
        })
    }
}

/// Read the base history, and on a base push fill in what it is missing, saving the runs filled
/// in beside the results.
fn read_and_fill(
    config: &Config<'_>,
    current: &MeasuredRun,
    checkpoints: CheckpointSetup,
    (wiring, reader, listing): (&Wiring, &mut Reader<'_>, &mut Listing),
    diagnostics: &mut Vec<String>,
) -> Result<Read, Failure> {
    let args = config.args;
    if args.mode != Mode::Base {
        return Ok(read_history(
            config,
            checkpoints,
            wiring,
            reader,
            diagnostics,
        ));
    }
    let read = if reads_host(config) {
        read_rolling(config, current, checkpoints, (wiring, listing), diagnostics)?
    } else {
        read_history(config, checkpoints, wiring, reader, diagnostics)
    };
    let gathered = if reads_host(config) && !read.commits.is_empty() {
        history::gather(
            reader,
            listing,
            &args.base_ref,
            &read.commits,
            read.prior(),
            &read.reach,
        )
    } else {
        history::Gathered::default()
    };
    diagnostics.extend(gathered.notes);
    let update = HistoryUpdate::new(&args.repo, &args.base_ref, &config.head_sha, gathered.runs);
    state::write_json(&args.out.join(file::UPDATE), &update)?;
    Ok(read)
}

/// A base push's read of the history on the host, by rolling forward what the previous push saved.
fn read_rolling(
    config: &Config<'_>,
    current: &MeasuredRun,
    checkpoints: CheckpointSetup,
    (wiring, listing): (&Wiring, &Listing),
    diagnostics: &mut Vec<String>,
) -> Result<Read, Failure> {
    let args = config.args;
    let mut read = Read::nothing();
    if let Err(reason) = credential() {
        read.unavailable(reason, diagnostics);
        return Ok(read);
    }
    if !read.list_commits(config, diagnostics) {
        return Ok(read);
    }
    let artifacts = Artifacts {
        results: args.artifact_name.clone(),
        history: args.history_artifact_name.clone(),
    };
    let rolling = Rolling::open(
        wiring,
        &config.repository,
        &args.base_ref,
        &artifacts,
        &state::state_directory(&args.out),
    )?;
    if let Some(listed) = listing.already_read() {
        rolling.listed(&args.artifact_name, &listed.artifacts, listed.complete);
    }
    let base = history::read_base(&rolling, current, &read.commits, checkpoints.every());
    read.cost = rolling.requests().into();
    rolling.keep()?;
    let base = match base {
        Ok(base) => base,
        Err(reason) => {
            read.unavailable(reason, diagnostics);
            return Ok(read);
        }
    };
    diagnostics.extend(base.notes);
    if let Reach::SinceCheckpoint { commits, .. } = &base.reach {
        diagnostics.push(format!(
            "compared with the {commits} base commit(s) since the newest checkpoint; a pull request compares with the whole history"
        ));
    }
    if base
        .history
        .as_ref()
        .is_none_or(|history| history.len() <= 1)
        && !matches!(base.reach, Reach::SinceCheckpoint { .. })
    {
        diagnostics.push(
            "no baseline yet: no base push before this one saved a result its history can hold"
                .into(),
        );
    }
    read.prior = base
        .history
        .map(|history| keep_prior(args, &history))
        .transpose()?;
    read.reach = base.reach;
    read.saving = Saving::Rolling {
        onto: base.onto,
        artifacts,
    };
    Ok(read)
}

/// Save `history` where `finish` reads the file before.
fn keep_prior(args: &ReportArgs, history: &HistoryPack) -> Result<(Vec<u8>, Prior), Failure> {
    let path = prior_path(args);
    state::write_json(&path, history)?;
    history::read_prior(&path)
        .unwrap_or_else(|| Err("it is gone".into()))
        .map_err(|reason| Failure::output(format!("{}: {reason}", path.display())))
}

/// Refuse to read the host with no credential for it.
fn credential() -> Result<(), String> {
    if std::env::var_os("GH_TOKEN").is_none() && std::env::var_os("GITHUB_TOKEN").is_none() {
        return Err("no GitHub credential: set GH_TOKEN or GITHUB_TOKEN".into());
    }
    Ok(())
}

impl Read {
    /// Nothing read yet, and no history to save but a first checkpoint.
    fn nothing() -> Self {
        Self {
            saving: Saving::Checkpoint,
            reach: Reach::Whole,
            prior: None,
            commits: Vec::new(),
            cost: Value::Null,
        }
    }

    /// Record that there is no history to read, and why, in the report and for the push's own.
    fn unavailable(&mut self, reason: String, diagnostics: &mut Vec<String>) {
        diagnostics.push(format!("baseline unavailable: {reason}"));
        self.saving = Saving::Unread { reason };
    }

    /// Take the base branch's commits from the checkout; false, saying why, when they cannot be read.
    fn list_commits(&mut self, config: &Config<'_>, diagnostics: &mut Vec<String>) -> bool {
        match checkout::base_commits(&config.base_sha) {
            Ok(commits) => {
                self.commits = commits;
                true
            }
            Err(reason) => {
                self.unavailable(
                    format!(
                        "the base branch's commits cannot be read at {}: {reason}; check out full history",
                        config.base_sha
                    ),
                    diagnostics,
                );
                false
            }
        }
    }

    fn prior(&self) -> Option<&Prior> {
        self.prior.as_ref().map(|(_, prior)| prior)
    }
}

/// Where the file before was read from: the saved file named, else the plugin's answer.
fn prior_path(args: &ReportArgs) -> PathBuf {
    args.saved_history
        .clone()
        .unwrap_or_else(|| state::state_directory(&args.out).join(file::PRIOR))
}

/// Empty `directory` of an earlier run's history, so only this run's can be uploaded.
fn reset_history_out(directory: &Path) -> Result<(), Failure> {
    std::fs::create_dir_all(directory).map_err(|error| {
        Failure::output(format!(
            "cannot create {}: {error}; choose a writable --history-out",
            directory.display()
        ))
    })?;
    for saved in [file::PACK, file::UPDATE, file::BUDGET_RUN] {
        remove_earlier(&directory.join(saved), "--history-out")?;
    }
    Ok(())
}

/// Remove the file an earlier run saved at `path`, in the directory `flag` names.
fn remove_earlier(path: &Path, flag: &str) -> Result<(), Failure> {
    match std::fs::remove_file(path) {
        Err(error) if error.kind() != std::io::ErrorKind::NotFound => {
            Err(Failure::output(format!(
                "cannot reset {}: {error}; choose a writable {flag}",
                path.display()
            )))
        }
        _ => Ok(()),
    }
}

/// A comparison input judged, and the lines naming the settings it was judged by.
pub struct Judged {
    /// The input.
    pub input: MeasuredInput,
    /// The settings in force, for the job log.
    pub log_line: String,
    /// For the comment: the settings in force, when any is not the default.
    pub comment_line: Option<String>,
}

/// `current`'s comparison input, judged by the one definition of worse over everything this run
/// has of the base history, under the settings in force here. Settings onebudgetspec refuses are
/// the ordinary refusal of an invalid configuration, as its own commands give it.
pub fn judged_input(current: &MeasuredRun, history: &BaseHistory) -> Result<Judged, Failure> {
    let in_force = settings::for_result(current).map_err(|reason| refused_settings(&reason))?;
    Ok(Judged {
        input: MeasuredInput::from_history_with(current.clone(), history, &in_force.analysis),
        log_line: in_force.log_line(),
        comment_line: in_force.comment_line(),
    })
}

/// Settings onebudgetspec refused, as the exit-2 refusal of an invalid configuration.
pub fn refused_settings(reason: &str) -> Failure {
    Failure::invalid(format!(
        "onebudgetspec refused the settings: {reason}; fix or remove that setting, then re-run"
    ))
}

/// Where this run's one comment goes, if it posts one.
fn destination(args: &ReportArgs) -> Option<Destination> {
    (args.mode == Mode::PullRequest).then(|| Destination {
        change_url: args.change_url.clone(),
        key: args.key.clone(),
    })
}

/// Where the main results go. With own commands still to run, the final upload takes the name
/// the history reads, so a failure there can never destroy these immutable results.
fn main_artifact(args: &ReportArgs, own: &[(String, PathBuf)]) -> String {
    if own.is_empty() || args.mode == Mode::Privileged || args.collect_only {
        args.artifact_name.clone()
    } else {
        format!("{}-main", args.artifact_name)
    }
}

fn denies_credentials(mode: Mode) -> bool {
    !matches!(mode, Mode::PullRequest | Mode::Base)
}

/// This run's identity, its rows still to be settled.
fn current_run(config: &Config<'_>, budgets: Vec<ListedBudget>) -> BudgetRun {
    let args = config.args;
    BudgetRun {
        schema_version: 1,
        repository: args.repo.clone(),
        head_sha: config.head_sha.clone(),
        base_ref: if args.base_ref.is_empty() {
            "none".into()
        } else {
            args.base_ref.clone()
        },
        run_id: args.run_id.clone(),
        run_url: args.run_url.clone(),
        attempt: args.attempt,
        completed_at: finish::timestamp(),
        catalog: budgets,
        results: onebudgetspec_core::CheckReport {
            schema_version: 1,
            results: Vec::new(),
        },
        unavailable: Vec::new(),
        enforcement_exclude_labels: config.excluded.clone(),
        result_notes: Vec::new(),
    }
}

/// `run` as the comparison reads it: core gives every catalog entry a row, so an omitted budget
/// leaves this copy's catalog and stays in the saved `budget-run.json`.
pub fn without_omitted(run: &MeasuredRun, omitted: &[String]) -> MeasuredRun {
    let mut shown = run.clone();
    shown
        .run
        .catalog
        .retain(|budget| !catalog::carries_any(&budget.labels, omitted));
    shown
}

fn mode_diagnostics(args: &ReportArgs, main_artifact: &str) -> Vec<String> {
    let mut diagnostics = Vec::new();
    if args.mode == Mode::ReadOnly && !args.read_only_reason.is_empty() {
        diagnostics.push(format!(
            "read-only run, no comment posted: {}",
            args.read_only_reason
        ));
    }
    if args.mode == Mode::Privileged {
        diagnostics.push(
            "privileged event: no budget command ran and no comment was posted; run this on pull_request".into(),
        );
    }
    let saved_in = if main_artifact == args.artifact_name {
        format!("artifact {main_artifact}")
    } else {
        format!(
            "artifact {main_artifact}, then with this job's own-command verdicts in artifact {}",
            args.artifact_name
        )
    };
    diagnostics.push(format!(
        "complete results are in {saved_in} of {}; artifacts expire under the repository's retention setting, after which that baseline reads as unavailable",
        args.run_url
    ));
    diagnostics
}

/// Save the input and the comparison of the main results. The comment posts once, from `finish`,
/// where the job's own figure is known.
fn compare_and_save(
    core_cli: &Path,
    args: &ReportArgs,
    input: &MeasuredInput,
    diagnostics: &[String],
    phases: &mut Phases,
) -> Result<(), Failure> {
    let input_path = args.out.join(file::INPUT);
    state::write_json(&input_path, input)?;
    let phase_start = now();
    let mut compared = compare(core_cli, &input_path)?;
    save_report(&args.out, &mut compared, diagnostics)?;
    phases.render = now() - phase_start;
    Ok(())
}

/// The wiring of a run starting in `state_directory`: a reused directory's old requests say
/// nothing about this run, so its log starts empty.
fn fresh_wiring(state_directory: &Path) -> Result<Wiring, Failure> {
    let wiring = wiring(state_directory)?;
    match std::fs::remove_file(&wiring.log) {
        Err(error) if error.kind() != std::io::ErrorKind::NotFound => {
            Err(Failure::output(format!(
                "cannot reset {}: {error}; choose a writable --out",
                wiring.log.display()
            )))
        }
        _ => Ok(wiring),
    }
}

/// The wiring of the run whose state directory is `state_directory`.
pub fn wiring(state_directory: &Path) -> Result<Wiring, Failure> {
    let proxy_directory = state_directory.join("bin");
    let proxy = proxy::install(&proxy_directory)?;
    Ok(Wiring {
        proxy,
        search_path: tools::search_path(&proxy_directory),
        log: state_directory.join(file::REST_LOG),
        real: proxy::real_gh(),
    })
}

/// The budgets that get a row, and the one line counting the rest.
fn shown_budgets(
    config: &Config<'_>,
    budgets: &[ListedBudget],
) -> (Vec<ListedBudget>, Option<String>) {
    let (omitted, shown): (Vec<_>, Vec<_>) = budgets
        .iter()
        .cloned()
        .partition(|budget| catalog::carries_any(&budget.labels, &config.omitted));
    let labels: Vec<&str> = config
        .omitted
        .iter()
        .filter(|label| omitted.iter().any(|budget| budget.labels.contains(label)))
        .map(String::as_str)
        .collect();
    let label_word = if labels.len() == 1 { "label" } else { "labels" };
    let labels = labels.join(", ");
    let line = match omitted.len() {
        0 => None,
        1 => Some(format!(
            "1 budget is left out because a pull request cannot measure it ({label_word} {labels})."
        )),
        count => Some(format!(
            "{count} budgets are left out because a pull request cannot measure them ({label_word} {labels})."
        )),
    };
    (shown, line)
}

/// Whether this run reads anything from the host: a run naming its saved history reads nothing.
fn reads_host(config: &Config<'_>) -> bool {
    let args = config.args;
    args.mode != Mode::Privileged && !args.base_ref.is_empty() && args.saved_history.is_none()
}

/// The base history before this run: the file before, with its reasons in `diagnostics` when
/// there is none, the branch's commits from the checkout, and the plugin's `QueryCost`.
fn read_history(
    config: &Config<'_>,
    checkpoints: CheckpointSetup,
    wiring: &Wiring,
    reader: &mut Reader<'_>,
    diagnostics: &mut Vec<String>,
) -> Read {
    let args = config.args;
    let mut read = Read::nothing();
    if args.mode == Mode::Privileged {
        return read;
    }
    if args.base_ref.is_empty() {
        diagnostics.push("baseline unavailable: this run names no base branch".into());
        return read;
    }
    if !read.list_commits(config, diagnostics) {
        return read;
    }
    let path = if let Some(saved) = &args.saved_history {
        saved.clone()
    } else {
        let answer = this_workflow(config, reader).and_then(|workflow| {
            read_host_history(config, checkpoints, wiring, workflow, diagnostics)
        });
        let outcome = match answer {
            Ok(answer) => {
                read.cost = answer.cost["rest_requests"].clone();
                answer.outcome
            }
            Err(reason) => Outcome::Unavailable { reason },
        };
        match outcome {
            Outcome::Available => {}
            Outcome::Empty { reason } => {
                diagnostics.push(format!("no baseline yet: {reason}"));
                return read;
            }
            Outcome::Unavailable { reason } => {
                read.unavailable(reason, diagnostics);
                return read;
            }
        }
        prior_path(args)
    };
    let parsed = history::read_prior(&path).map(|parsed| {
        parsed.and_then(|(bytes, prior)| proven(config, &prior).map(|()| (bytes, prior)))
    });
    match parsed {
        Some(Ok(prior)) => read.prior = Some(prior),
        Some(Err(reason)) => read.unavailable(
            format!("saved history {} refused: {reason}", path.display()),
            diagnostics,
        ),
        // A named file that is not there holds no checkpoint, as before a repository's first one.
        None if args.saved_history.is_some() => diagnostics.push(format!(
            "baseline unavailable: saved history {} cannot be read",
            path.display()
        )),
        None => read.unavailable(
            format!("saved history {} cannot be read", path.display()),
            diagnostics,
        ),
    }
    read
}

/// Refuse a saved file that is another repository's or branch's, or holds a commit that is not
/// the base head's ancestor.
fn proven(config: &Config<'_>, prior: &Prior) -> Result<(), String> {
    let args = config.args;
    let (repository, base_ref, heads): (&str, &str, Vec<String>) = match prior {
        Prior::Pack(pack, _) => (
            pack.repository(),
            pack.base_ref(),
            pack.commits()
                .into_iter()
                .map(|commit| commit.sha)
                .collect(),
        ),
        Prior::Rolling(rolling) => {
            validate_history(rolling)?;
            (
                &rolling.repository,
                &rolling.base_ref,
                rolling
                    .runs
                    .iter()
                    .map(|run| run.head_sha.clone())
                    .collect(),
            )
        }
    };
    if repository != args.repo || base_ref != args.base_ref {
        return Err(format!(
            "it names {repository} on {base_ref}, not {} on {}",
            args.repo, args.base_ref
        ));
    }
    let reachable = checkout::ancestors(&config.base_sha)?;
    match heads.iter().find(|head| !reachable.contains(head.as_str())) {
        Some(head) => Err(format!(
            "embedded commit {head} is not an ancestor of {}",
            config.base_sha
        )),
        None => Ok(()),
    }
}

/// The plugin's answer to `history`, of which this reads what follows.
#[derive(Deserialize)]
struct PluginAnswer {
    #[serde(flatten)]
    outcome: Outcome,
    /// Base commits the history does not hold.
    #[serde(default)]
    lost: Vec<Disclosed>,
    /// Saved files refused.
    #[serde(default)]
    skipped: Vec<Disclosed>,
    /// Its `QueryCost`.
    #[serde(default)]
    cost: Value,
}

/// How the plugin's read ended.
#[derive(Deserialize)]
#[serde(tag = "status", rename_all = "kebab-case")]
enum Outcome {
    /// The history is in the file named.
    Available,
    /// Everything was read, and no base push has saved anything yet.
    Empty { reason: String },
    /// The history could not be read, or not whole.
    Unavailable { reason: String },
}

/// One run the plugin's answer names, and why.
#[derive(Deserialize)]
struct Disclosed {
    reason: String,
}

/// Ask the plugin for the base history: the newest checkpoint with the base pushes after it folded
/// in, at most `checkpoints.fold_limit` of them, past which there is no baseline rather than a
/// partial one.
fn read_host_history(
    config: &Config<'_>,
    checkpoints: CheckpointSetup,
    wiring: &Wiring,
    workflow: u64,
    diagnostics: &mut Vec<String>,
) -> Result<PluginAnswer, String> {
    let args = config.args;
    let plugin = tools::locate(tools::PLUGIN).map_err(|failure| failure.to_string())?;
    let mut command = Command::new(plugin);
    command
        .args([
            "history",
            "--repo",
            &args.repo,
            "--base-ref",
            &args.base_ref,
        ])
        .args(["--base-sha", &config.base_sha, "--workflow"])
        .arg(workflow.to_string())
        .args(["--artifact-name", &args.artifact_name])
        .args(["--history-artifact-name", &args.history_artifact_name])
        .arg("--output")
        .arg(prior_path(args));
    command.args(["--fold-limit", &checkpoints.fold_limit().to_string()]);
    proxy::wire(&mut command, wiring, merged::PHASE, false);
    let output = command
        .output()
        .map_err(|error| format!("cannot run the history plugin: {error}"))?;
    let answer: PluginAnswer = serde_json::from_slice(&output.stdout).map_err(|error| {
        format!(
            "the history plugin answered unreadably ({error}): {}",
            String::from_utf8_lossy(&output.stderr).trim()
        )
    })?;
    for (items, what) in [
        (&answer.lost, "history entries lost"),
        (&answer.skipped, "history runs refused"),
    ] {
        diagnostics.extend(
            grouped_reasons(items)
                .into_iter()
                .map(|(reason, count)| format!("{count} {what}: {reason}")),
        );
    }
    Ok(answer)
}

/// Each distinct reason the plugin gave, first seen first, with how many items gave it. The run
/// ids and commits stay in the plugin's answer; the report reads one line per reason.
fn grouped_reasons(items: &[Disclosed]) -> Vec<(&str, usize)> {
    let mut grouped: Vec<(&str, usize)> = Vec::new();
    for item in items {
        let reason = item.reason.as_str();
        match grouped.iter_mut().find(|(seen, _)| *seen == reason) {
            Some((_, count)) => *count += 1,
            None => grouped.push((reason, 1)),
        }
    }
    grouped
}

/// The workflow this run belongs to: `--workflow`, or the one the host records for `--run-id`
/// among the runs at this run's commit.
fn this_workflow(config: &Config<'_>, reader: &mut Reader<'_>) -> Result<u64, String> {
    let args = config.args;
    if let Some(workflow) = args.workflow {
        return Ok(workflow);
    }
    let Ok(run_id) = args.run_id.parse::<u64>() else {
        return Err("no --workflow or numeric --run-id names the workflow to read".into());
    };
    credential()?;
    let runs = reader
        .commit_runs("workflow", &config.head_sha, &[])
        .map_err(|reason| format!("cannot look up this run's workflow: {reason}"))?;
    runs.iter()
        .find(|run| run.id == run_id)
        .map(|run| run.workflow_id)
        .ok_or_else(|| {
            format!(
                "cannot look up this run's workflow: the host records no run {run_id} at {}",
                config.head_sha
            )
        })
}

/// Whether `run` holds any figure: an errored result records none.
pub fn measured(run: &BudgetRun) -> bool {
    run.results
        .results
        .iter()
        .any(|result| result.actual.is_some())
}

/// Hand the rendered report to the plugin, over the reporter protocol core defines.
pub fn deliver(
    wiring: &Wiring,
    to: &Destination,
    compared: &MeasuredComparison,
    markdown: String,
) -> DeliveryResult {
    let report = &compared.report;
    let request = PublishRequest {
        schema_version: 1,
        destination: to.change_url.clone(),
        key: to.key.clone(),
        head_sha: report.current.head_sha.clone(),
        run_id: report.current.run_id.clone(),
        run_url: report.current.run_url.clone(),
        markdown,
        attempt: report.current.attempt,
        flags: report
            .rows
            .iter()
            .filter(|row| row.flag)
            .map(|row| HistoricalFlag {
                file: row.file.clone(),
                id: row.id.clone(),
                sigma_change: row.sigma_change,
                constant_baseline_change: row.sd == Some(0.0),
            })
            .collect(),
    };
    publish(wiring, &request).unwrap_or_else(|reason| DeliveryResult {
        delivered: false,
        url: None,
        diagnostic: Some(reason),
    })
}

fn publish(wiring: &Wiring, request: &PublishRequest) -> Result<DeliveryResult, String> {
    let plugin = tools::locate(tools::PLUGIN).map_err(|failure| failure.to_string())?;
    let body = serde_json::to_vec(request).map_err(|error| error.to_string())?;
    let mut command = Command::new(plugin);
    proxy::wire(&mut command, wiring, "delivery", false);
    let mut child = command
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|error| format!("cannot run the reporter: {error}"))?;
    let mut stdin = child.stdin.take().ok_or("the reporter took no input")?;
    let written = stdin.write_all(&body);
    drop(stdin);
    let output = child
        .wait_with_output()
        .map_err(|error| format!("the reporter did not finish: {error}"))?;
    written.map_err(|error| format!("the reporter took no request: {error}"))?;
    serde_json::from_slice(&output.stdout).map_err(|error| {
        format!(
            "the reporter answered unreadably ({error}): {}",
            String::from_utf8_lossy(&output.stderr).trim()
        )
    })
}

/// `reproduce`: the identical comparison from saved input, through core, nothing executed.
pub fn reproduce(args: &ReproduceArgs) -> Result<ExitCode, Failure> {
    let core = tools::locate(tools::CORE)?;
    let compared = compare(&core, &args.input)?;
    let rendered = if args.json {
        serde_json::to_string_pretty(&compared)
            .map_err(|error| Failure::output(format!("cannot encode the report: {error}")))?
            + "\n"
    } else {
        measured::render_markdown(&compared)
    };
    write!(std::io::stdout().lock(), "{rendered}")
        .map_err(|error| Failure::output(format!("output failed: {error}")))?;
    Ok(ExitCode::from(
        u8::try_from(compared.exit_code()).unwrap_or(1),
    ))
}

/// Whether budget commands get no GitHub credential in this run.
pub fn deny_of(continuation: &Value) -> bool {
    continuation["deny_credentials"].as_bool().unwrap_or(false)
}

/// The base branch's commits and the file before, read again by `finish` as `report` read them.
pub fn history_again(continuation: &Value) -> (Vec<Commit>, Option<(Vec<u8>, Prior)>) {
    let commits = continuation["base_sha"]
        .as_str()
        .filter(|_| {
            continuation["base_ref"]
                .as_str()
                .is_some_and(|base| !base.is_empty())
        })
        .and_then(|tip| checkout::base_commits(tip).ok())
        .unwrap_or_default();
    let prior = continuation["prior_path"]
        .as_str()
        .and_then(|path| history::read_prior(Path::new(path)))
        .and_then(Result::ok);
    (commits, prior)
}
