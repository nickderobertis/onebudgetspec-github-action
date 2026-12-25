//! `finish`: the measured interval ends when the main results are saved. Only then do the
//! commands that read this job's own telemetry run, the one comment post with their verdicts,
//! and the completed results save.
use std::collections::BTreeSet;
use std::io::Write;
use std::num::NonZeroU32;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use onebudgetspec_core::comparison::{BudgetRun, ComparisonReport};
use onebudgetspec_core::history::{Commit, HistoryUpdate, ROLLING_ARTIFACT};
use onebudgetspec_core::measured::{self, MeasuredComparison, MeasuredRun};
use serde_json::Value;

use crate::catalog;
use crate::cli::FinishArgs;
use crate::history::{self, Onto, Prior, Saving};
use crate::job_log::JobLog;
use crate::proxy;
use crate::report;
use crate::rolling::{Artifacts, Rolling};
use crate::rows;
use crate::state::{self, Destination, Failure, Phases, file};
use crate::telemetry::{self, Metric};
use crate::tools;

/// Every GitHub API request of a run, REST and GraphQL, retries and pages included.
const GITHUB_API_REQUESTS: &str = "report-github-api-requests-per-run";

/// Each own command's budget id and the telemetry file it reads.
type OwnInputs = Vec<(String, PathBuf)>;

/// Now, as the saved results record it.
pub fn timestamp() -> String {
    chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Millis, true)
}

/// `finish`: prints whether a final upload is needed, for the action's output file.
///
/// A failure to save is a diagnostic: the exit stays what the saved results already say,
/// so a full disk neither fails a passing job nor hides a known budget failure.
pub fn run(args: &FinishArgs) -> Result<ExitCode, Failure> {
    let log = args
        .job_log
        .as_deref()
        .map(|directory| JobLog::open(directory, &args.out))
        .transpose()?;
    complete(&args.out, &args.main_upload, log.as_ref()).or_else(|failure| {
        if let Some(log) = &log {
            log.save_no_verdict(&failure);
        }
        let saved = state::read_json(&args.out.join(file::BUDGET_RUN))
            .and_then(|run| saved_exit(run).ok_or(failure));
        match saved {
            Ok(status) => Ok(ExitCode::from(status)),
            Err(failure) => Err(failure),
        }
    })
}

/// The ordinary exit of a saved run, under its saved enforcement selection.
fn saved_exit(run: Value) -> Option<u8> {
    let current: BudgetRun = serde_json::from_value::<MeasuredRun>(run).ok()?.run;
    let report = ComparisonReport {
        schema_version: 1,
        current,
        rows: Vec::new(),
        diagnostics: Vec::new(),
    };
    u8::try_from(report.exit_code()).ok()
}

fn saved_document<T: serde::de::DeserializeOwned>(path: &Path) -> Result<T, Failure> {
    serde_json::from_value(state::read_json(path)?)
        .map_err(|error| Failure::output(format!("saved {}: {error}", path.display())))
}

/// Stop the timer, save the telemetry, run the own commands, post the one comment and save the
/// completed verdicts, a base push's history, and the verdict for the job log when there is one.
pub fn complete(out: &Path, main_upload: &str, log: Option<&JobLog>) -> Result<ExitCode, Failure> {
    let stopped_at = report::now();
    let state_directory = state::state_directory(out);
    let mut continuation = state::read_json(&state_directory.join(file::CONTINUATION))?;
    let saving = (continuation["base"] == true)
        .then(|| Saving::from_continuation(&continuation))
        .transpose()?;
    let wiring = report::wiring(&state_directory)?;
    // The comparison's copy has no omitted budgets; this one, which is saved, keeps them.
    let mut current: MeasuredRun = saved_document(&out.join(file::BUDGET_RUN))?;
    let own = own_inputs(&continuation, &current.run);
    let phased = continuation["phased"].as_bool().unwrap_or(false);
    let job_labels = job_labels(&continuation);
    let persistence = persistence(phased, own.is_empty());
    let ended = Interval::Ended {
        stopped_at,
        delivered: false,
    };
    let own_figures = metrics(&continuation, &wiring.log, ended, main_upload);
    telemetry::write(
        &out.join(file::TELEMETRY),
        &job_labels,
        &own_figures,
        persistence,
    )?;
    let (own, not_run) =
        write_own_telemetry(own, &current.run, &job_labels, &own_figures, persistence);
    let changed = !own.is_empty() || !not_run.is_empty();

    let mut diagnostics = strings(&continuation["diagnostics"]);
    diagnostics.extend((phased && main_upload != "success").then(|| format!(
        "the main result upload ended {main_upload}: the previous artifact stays intact and this run's entry is lost from the base history"
    )));
    let core_cli = tools::locate(tools::CORE)?;
    let (commits, prior) = report::history_again(&continuation);
    apply_reasons(&mut current.run, not_run);
    let own_unchecked = if changed {
        let judged = judge_own(
            &core_cli,
            &wiring,
            &own,
            &mut current,
            report::deny_of(&continuation),
            log,
        );
        save_own_verdicts(out, &continuation, &current, (&commits, prior.as_ref()))?;
        judged
    } else {
        None
    };
    let unchecked = unchecked(&continuation).or(own_unchecked);
    let mut notes: Vec<String> = strings(&continuation["settings_line"]);
    let lost = phased && !changed && main_upload != "success";
    let saving = saving.map(|saving| if lost { Saving::Unsaved } else { saving });
    let history_saved = saving.is_some_and(|saving| {
        settle_history(
            out,
            (&continuation, &saving),
            (&wiring, prior.as_ref().map(|(_, prior)| prior)),
            (&current, &commits),
            unchecked.is_none(),
            (&mut diagnostics, &mut notes),
        )
    });
    let phase_start = report::now();
    let mut compared = report::compare(&core_cli, &out.join(file::INPUT))?;
    if let Some(to) = destination(&continuation) {
        post_comment(
            &wiring,
            &to,
            &compared,
            &mut diagnostics,
            &mut continuation,
            phase_start,
        );
        // The saved file holds the whole job's requests; the interval it records ended earlier.
        let delivered = Interval::Ended {
            stopped_at,
            delivered: true,
        };
        let figures = metrics(&continuation, &wiring.log, delivered, main_upload);
        telemetry::write(
            &out.join(file::TELEMETRY),
            &job_labels,
            &figures,
            persistence,
        )?;
    }
    report::save_report(out, &mut compared, &diagnostics)?;
    let exit_status = verdict(
        log,
        &compared,
        unchecked,
        notes,
        continuation["collect_only"] == true,
    )?;
    if phased {
        say_uploads(changed, history_saved)?;
    }
    Ok(ExitCode::from(u8::try_from(exit_status).unwrap_or(1)))
}

/// Name for the action's output file what is left to upload.
fn say_uploads(results: bool, history: bool) -> Result<(), Failure> {
    let uploads = format!(
        "final-upload={results}\nhistory-upload={history}\nrolling-artifact={ROLLING_ARTIFACT}"
    );
    writeln!(std::io::stdout().lock(), "{uploads}")
        .map_err(|error| Failure::output(format!("output failed: {error}")))
}

/// Save the verdict for the job log and answer the job's exit: an enforced check that could not
/// run outranks the ordinary one, and a collect-only job fails on no budget.
fn verdict(
    log: Option<&JobLog>,
    compared: &MeasuredComparison,
    unchecked: Option<(i32, String)>,
    mut notes: Vec<String>,
    collect_only: bool,
) -> Result<i32, Failure> {
    if collect_only {
        notes.push(COLLECT_ONLY_NOTE.to_owned());
    }
    if let Some(log) = log {
        match &unchecked {
            Some((code, reason)) => log.save_unchecked(*code, reason)?,
            None => log.save_verdict(compared)?,
        }
        log.save_notes(&notes)?;
    }
    Ok(if collect_only {
        0
    } else {
        unchecked.map_or_else(|| compared.exit_code(), |(code, _)| code)
    })
}

/// Why a collect-only job's exit is 0 whatever its rows say, under the verdict they give.
const COLLECT_ONLY_NOTE: &str = "collect-only: this job ran no budget command and no budget fails it; each verdict above is the one its own job saved";

/// Whether a push's run is fit to be a checkpoint's newest: its enforced check ran, and it holds a
/// figure.
enum Fitness {
    Fit,
    /// Why not.
    Unfit(&'static str),
}

impl Fitness {
    fn of(current: &MeasuredRun, checked: bool) -> Self {
        if !checked {
            Self::Unfit("this run's enforced check could not run")
        } else if !report::measured(&current.run) {
            Self::Unfit("this run completed no measurement")
        } else {
            Self::Fit
        }
    }
}

/// What became of a base push's history.
struct Settled {
    /// Whether there is anything to upload.
    saved: bool,
    /// Whether it holds a checkpoint, and why or why not.
    line: String,
    /// What was left out for size or put off.
    left_out: Vec<String>,
}

impl Settled {
    fn nothing(reason: &str) -> Self {
        Self {
            saved: false,
            line: format!("no checkpoint saved: {reason}"),
            left_out: Vec::new(),
        }
    }
}

/// Save a base push's history where `--history-out` names, and say in the report and the job log
/// whether a checkpoint is in it, or why not. Answers whether anything was saved.
fn settle_history(
    out: &Path,
    (continuation, saving): (&Value, &Saving),
    (wiring, prior): (&proxy::Wiring, Option<&Prior>),
    (current, commits): (&MeasuredRun, &[Commit]),
    checked: bool,
    (diagnostics, notes): (&mut Vec<String>, &mut Vec<String>),
) -> bool {
    let fitness = Fitness::of(current, checked);
    let settled = match (saving, continuation["history_out"].as_str()) {
        (Saving::Unread { reason }, _) => Err(format!(
            "the base history was not read, so this push's results alone are saved; the next base push reads it again and takes them in: {reason}"
        )),
        (Saving::Unsaved, _) => {
            Err("this run's results were not uploaded, so no history of it is either".into())
        }
        (_, None) => Err("no --history-out names where to save this push's history".into()),
        (Saving::Checkpoint, Some(directory)) => save_checkpoint(
            out,
            Path::new(directory),
            (prior, current, commits),
            &fitness,
        ),
        (Saving::Rolling { onto, artifacts }, Some(directory)) => every(continuation)
            .and_then(|every| {
                let push = RollingPush {
                    onto: *onto,
                    every,
                    fitness: &fitness,
                };
                push.save(
                    out,
                    Path::new(directory),
                    (wiring, artifacts),
                    (current, commits),
                )
            }),
    }
    .unwrap_or_else(|reason| Settled::nothing(&reason));
    if !checked {
        // Such a job's log has no report to show the diagnostics in, and nothing was judged.
        *notes = vec![settled.line.clone()];
    }
    diagnostics.push(settled.line);
    diagnostics.extend(settled.left_out.iter().cloned());
    notes.extend(settled.left_out);
    settled.saved
}

/// How many base commits apart a checkpoint is, as `report` resolved it.
fn every(continuation: &Value) -> Result<NonZeroU32, String> {
    serde_json::from_value(continuation["checkpoint_every"].clone())
        .map_err(|error| format!("the saved checkpoints.every is unreadable: {error}"))
}

fn filled_in(out: &Path) -> Result<Vec<MeasuredRun>, String> {
    saved_document::<HistoryUpdate>(&out.join(file::UPDATE))
        .map(|update| update.filled)
        .map_err(|failure| failure.to_string())
}

/// A base push about to save its rolling entry.
struct RollingPush<'a> {
    onto: Onto,
    every: NonZeroU32,
    fitness: &'a Fitness,
}

impl RollingPush<'_> {
    /// Roll the history forward to this push, its run finished, over what `report` read.
    fn save(
        &self,
        out: &Path,
        directory: &Path,
        (wiring, artifacts): (&proxy::Wiring, &Artifacts),
        (current, commits): (&MeasuredRun, &[Commit]),
    ) -> Result<Settled, String> {
        let repository = current
            .run
            .repository
            .parse()
            .map_err(|reason| format!("{}: {reason}", current.run.repository))?;
        let rolling = Rolling::open(
            wiring,
            &repository,
            &current.run.base_ref,
            artifacts,
            &state::state_directory(out),
        )
        .map_err(|failure| failure.to_string())?;
        let push = history::push(current.clone(), commits)?.filling(filled_in(out)?);
        // onebudgetspec saves a checkpoint whenever one is due; an unfit run puts it off.
        let every = match self.fitness {
            Fitness::Fit => self.every,
            Fitness::Unfit(_) => NonZeroU32::MAX,
        };
        let rolled = rolling.roll(&push, every)?;
        let waits = match (self.onto.remaining(self.every), self.fitness) {
            (Some(remaining), _) => Some(format!(
                "one is due in {remaining} more base commit(s), as checkpoints.every is {}",
                self.every
            )),
            (None, Fitness::Unfit(why)) => Some(format!(
                "one is due, but {why}; the next base push saves it"
            )),
            (None, Fitness::Fit) => None,
        };
        match (&rolled.checkpoint, self.fitness) {
            // Only a history read whole gives one unasked, and the next push reads it whole again.
            (Some(_), Fitness::Unfit(_)) => {
                return Err(waits.unwrap_or_else(|| "this run is no checkpoint's newest".into()));
            }
            _ => rolled.save(directory).map_err(|error| error.reason)?,
        }
        let line = if rolled.checkpoint.is_some() {
            format!("checkpoint saved in {}: {}", file::PACK, self.why())
        } else {
            let waits = waits.unwrap_or_else(|| "the next base push saves it".into());
            format!("no checkpoint saved: {waits}")
        };
        Ok(Settled {
            saved: true,
            line,
            left_out: rolled.notes,
        })
    }

    /// Why this push saves a checkpoint.
    fn why(&self) -> String {
        match self.onto {
            Onto::Checkpoint { commits } => {
                format!("{commits} base commit(s) after the one before")
            }
            Onto::OwnCheckpoint => "in place of the one this commit's earlier run saved".into(),
            Onto::Start { .. } => "the base branch had none".into(),
            Onto::Whole => {
                "no rolling entry to continue from, so the history was read whole".into()
            }
        }
    }
}

/// Save a checkpoint alone, of the file before that `--saved-history` named, the runs filled in and
/// this one, as onebudgetspec packs them.
fn save_checkpoint(
    out: &Path,
    directory: &Path,
    (prior, current, commits): (Option<&Prior>, &MeasuredRun, &[Commit]),
    fitness: &Fitness,
) -> Result<Settled, String> {
    if let Fitness::Unfit(why) = fitness {
        return Err(format!(
            "one is due, but {why}; the next base push saves it"
        ));
    }
    let (packed, off_branch) = history::pack(prior, filled_in(out)?, current, commits)?;
    // Written as onebudgetspec measured it against the reader's limit: compact, never pretty.
    state::write_json(&directory.join(file::PACK), &packed.history)
        .map_err(|failure| failure.to_string())?;
    let mut left_out = packed.notes;
    if off_branch > 0 {
        left_out.push(format!(
            "{off_branch} saved run(s) left out of {}: their commits are not on the base branch's first parents",
            file::PACK
        ));
    }
    Ok(Settled {
        saved: true,
        line: format!("checkpoint saved in {}", file::PACK),
        left_out,
    })
}

/// Save the run now holding its own commands' verdicts, and its comparison input judged again.
fn save_own_verdicts(
    out: &Path,
    continuation: &Value,
    current: &MeasuredRun,
    (commits, prior): (&[Commit], Option<&(Vec<u8>, Prior)>),
) -> Result<(), Failure> {
    state::write_json(&out.join(file::BUDGET_RUN), current)?;
    let history = history::base_history(
        &current.run.repository,
        &current.run.base_ref,
        commits.to_vec(),
        prior,
    );
    let shown = report::without_omitted(current, &strings(&continuation["omit_labels"]));
    let judged = report::judged_input(&shown, &history)?;
    state::write_json(&out.join(file::INPUT), &judged.input)
}

fn apply_reasons(current: &mut BudgetRun, reasons: Vec<(String, String)>) {
    for (id, reason) in reasons {
        if let Some(row) = current.unavailable.iter_mut().find(|row| row.id == id) {
            row.reason = reason;
        }
    }
}

/// Which uploads a telemetry document cannot include.
fn persistence(phased: bool, no_own_commands: bool) -> &'static str {
    if !phased {
        "no artifact upload: this run saved its results locally"
    } else if no_own_commands {
        "the one result upload ended before this was written"
    } else {
        "the main result upload ended before this was written; the final upload holding this file was still pending"
    }
}

/// The exit and reason the first phase recorded for an enforced check that could not run at all.
/// Such a check leaves no verdict, and its exit outranks the ordinary one.
fn unchecked(continuation: &Value) -> Option<(i32, String)> {
    let code = continuation["invocation_exit"]
        .as_i64()
        .and_then(|code| i32::try_from(code).ok())
        .filter(|code| *code != 0)?;
    let reason = continuation["invocation_reason"]
        .as_str()
        .unwrap_or("no reason was recorded");
    Some((code, reason.to_owned()))
}

/// Run the own commands through ordinary check and settle their rows, answering the exit and
/// reason of an enforced check that could not run at all.
fn judge_own(
    core_cli: &Path,
    wiring: &proxy::Wiring,
    own: &OwnInputs,
    measured: &mut MeasuredRun,
    deny_credentials: bool,
    log: Option<&JobLog>,
) -> Option<(i32, String)> {
    let ids: BTreeSet<&str> = own.iter().map(|(id, _)| id.as_str()).collect();
    let checked = rows::check_partitioned(
        core_cli,
        wiring,
        &measured.run.catalog,
        &ids,
        &measured.run.enforcement_exclude_labels,
        deny_credentials,
        log.map(|log| (log, "budgets reading this job's own telemetry")),
    );
    for (file, id, extras) in checked.extras {
        measured.set_extras(&file, &id, extras);
    }
    let current = &mut measured.run;
    current
        .unavailable
        .retain(|row| !ids.contains(row.id.as_str()));
    current.unavailable.extend(checked.unavailable);
    current.results.results.extend(checked.report.results);
    current.completed_at = timestamp();
    checked.invocation_exit.map(|code| {
        let reason = checked
            .invocation_reason
            .unwrap_or_else(|| "no reason was recorded".to_owned());
        (code, reason)
    })
}

/// Post the run's one comment, keeping what became of it in `diagnostics` and its seconds in the
/// saved phases.
fn post_comment(
    wiring: &proxy::Wiring,
    to: &Destination,
    compared: &MeasuredComparison,
    diagnostics: &mut Vec<String>,
    continuation: &mut Value,
    render_start: f64,
) {
    let mut report = compared.clone();
    report.report.diagnostics.extend_from_slice(diagnostics);
    let body = measured::render_markdown(&report);
    let post_start = report::now();
    continuation["phases"]["render"] = (post_start - render_start).into();
    let delivered = report::deliver(wiring, to, &report, body);
    diagnostics.extend(delivered.diagnostic);
    if !delivered.delivered {
        diagnostics.push(
            "report not delivered; this summary and the saved artifact remain available".into(),
        );
    }
    continuation["phases"]["delivery"] = (report::now() - post_start).into();
}

/// A saved list of strings, or one string, none when absent.
fn strings(saved: &Value) -> Vec<String> {
    if let Some(one) = saved.as_str() {
        return vec![one.to_owned()];
    }
    saved
        .as_array()
        .map(|items| {
            items
                .iter()
                .filter_map(|item| item.as_str().map(str::to_owned))
                .collect()
        })
        .unwrap_or_default()
}

/// Where the saved run posts its comment, if it does.
fn destination(continuation: &Value) -> Option<Destination> {
    let to = &continuation["destination"];
    Some(Destination {
        change_url: to["change_url"].as_str()?.to_owned(),
        key: to["key"].as_str()?.to_owned(),
    })
}

/// Write the telemetry each own command reads. A command whose file cannot be written, or whose
/// figure could not be established, does not run: that is its row's reason and nothing more.
fn write_own_telemetry(
    own: OwnInputs,
    current: &BudgetRun,
    labels: &[String],
    metrics: &[Metric<'_>],
    persistence: &str,
) -> (OwnInputs, Vec<(String, String)>) {
    let mut writable = Vec::new();
    let mut unwritable = Vec::new();
    for (id, path) in own {
        let unknown = current
            .catalog
            .iter()
            .find(|budget| budget.id == id)
            .and_then(|budget| catalog::own_metric(&budget.command))
            .and_then(|name| metrics.iter().find(|metric| metric.name == name))
            .and_then(|metric| metric.value.as_ref().err());
        if let Some(reason) = unknown {
            unwritable.push((id, reason.clone()));
            continue;
        }
        match telemetry::write(&path, labels, metrics, persistence) {
            Ok(()) => writable.push((id, path)),
            Err(failure) => {
                unwritable.push((id, format!("its telemetry was not saved: {failure}")));
            }
        }
    }
    (writable, unwritable)
}

/// Each own command's id and the checkout path of the telemetry file it reads.
fn own_inputs(continuation: &Value, current: &BudgetRun) -> OwnInputs {
    if continuation["run_own"] != true {
        return Vec::new();
    }
    continuation["own"]
        .as_array()
        .map_or(&[][..], Vec::as_slice)
        .iter()
        .filter_map(|entry| {
            let id = entry["id"].as_str()?;
            let budget = current.catalog.iter().find(|budget| budget.id == id)?;
            let directory = Path::new(&budget.file).parent()?;
            let input = Path::new(entry["input"].as_str()?);
            Some((id.to_owned(), catalog::checkout_relative(directory, input)?))
        })
        .collect()
}

/// The labels the telemetry carries: the job's, and the reader's default, so a repository's own
/// `labels` cannot strand its telemetry budgets.
fn job_labels(continuation: &Value) -> Vec<String> {
    let mut labels = strings(&continuation["job_labels"]);
    if !labels.iter().any(|label| label == telemetry::JOB_LABEL) {
        labels.push(telemetry::JOB_LABEL.to_owned());
    }
    labels
}

/// Save what the main upload can carry: the requests so far, its timer still running.
pub fn write_interim_telemetry(
    out: &Path,
    continuation: &Value,
    log: &Path,
) -> Result<(), Failure> {
    telemetry::write(
        &out.join(file::TELEMETRY),
        &job_labels(continuation),
        &metrics(continuation, log, Interval::Running, "pending"),
        "written before any result upload, all of them still pending",
    )
}

/// Where a metrics document stands in the job.
#[derive(Clone, Copy)]
enum Interval {
    /// The main upload has not ended, so the timer is still running.
    Running,
    /// The timer stopped when it ended; the comment posts after that.
    Ended { stopped_at: f64, delivered: bool },
}

/// Only what the request log and clocks hold. Artifact uploads run in another process whose
/// traffic this tool cannot see, so none is counted here or estimated.
fn metrics<'a>(
    continuation: &Value,
    log: &Path,
    interval: Interval,
    main_upload: &str,
) -> Vec<Metric<'a>> {
    let lines = proxy::read_log(log);
    let reached = |phase: &str| {
        lines
            .iter()
            .filter(|line| line["reached"] == true && line["phase"] == phase)
            .count()
    };
    let retries = lines.iter().filter(|line| line["retry"] == true).count();
    let uninstrumented = lines
        .iter()
        .filter(|line| line["uninstrumented"] == true)
        .count();
    let commands = reached("commands");
    let (workflow, history, delivery) =
        (reached("workflow"), reached("history"), reached("delivery"));
    let total = commands + workflow + history + delivery;
    let phases = Phases::from_json(&continuation["phases"]);
    let awaits_post = !continuation["destination"].is_null()
        && !matches!(
            interval,
            Interval::Ended {
                delivered: true,
                ..
            }
        );
    // Before the post, its requests and seconds are not known and this figure does not hold them.
    let (delivery, delivery_seconds) = if awaits_post {
        (
            "pending, the comment posts after this".to_owned(),
            "pending".to_owned(),
        )
    } else {
        (delivery.to_string(), format!("{:.2}", phases.delivery))
    };
    let breakdown = format!(
        "GitHub API requests made through gh (REST and GraphQL): commands={commands} workflow={workflow} archive={history} (history QueryCost {}, the rest merged-run reads and retries) delivery={delivery} including retries={retries}; artifact and storage transfers are not GitHub API requests and are not in this figure, main upload {main_upload}; seconds: install={:.2} check={:.2} archive={:.2} render={:.2} delivery={delivery_seconds}",
        continuation["history_cost"], phases.install, phases.check, phases.archive, phases.render,
    );
    let mut metrics = vec![Metric {
        name: GITHUB_API_REQUESTS,
        value: if uninstrumented == 0 {
            Ok(f64::from(u32::try_from(total).unwrap_or(u32::MAX)))
        } else {
            Err(format!(
                "gh gave no record of its requests on {uninstrumented} call(s), so this run's GitHub API request count cannot be established"
            ))
        },
        detail: breakdown.clone(),
    }];
    if let Interval::Ended { stopped_at, .. } = interval {
        let started_at = continuation["started_at"].as_f64().unwrap_or(stopped_at);
        metrics.push(Metric {
            name: "report-command-seconds",
            value: Ok((stopped_at - started_at).max(0.0)),
            detail: format!(
                "the interval runs from cold install to the end of the main result upload, before the comment post; {breakdown}"
            ),
        });
    }
    metrics
}
