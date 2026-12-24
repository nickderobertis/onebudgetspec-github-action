//! `finish`: the measured interval ends when the main results are saved. Only then do the
//! commands that read this job's own telemetry run, the one comment post with their verdicts,
//! and the completed results save.
use std::collections::BTreeSet;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use onebudgetspec_core::comparison::{BudgetRun, ComparisonReport};
use onebudgetspec_core::history::{Commit, HistoryUpdate};
use onebudgetspec_core::measured::{self, MeasuredComparison, MeasuredRun};
use serde_json::Value;

use crate::catalog;
use crate::cli::FinishArgs;
use crate::history::{self, Checkpoint, Prior};
use crate::job_log::JobLog;
use crate::proxy;
use crate::report;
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
/// completed verdicts, a base push's checkpoint where one is due, and the verdict for the job log
/// when there is one.
pub fn complete(out: &Path, main_upload: &str, log: Option<&JobLog>) -> Result<ExitCode, Failure> {
    let stopped_at = report::now();
    let state_directory = state::state_directory(out);
    let mut continuation = state::read_json(&state_directory.join(file::CONTINUATION))?;
    let checkpoint = (continuation["base"] == true)
        .then(|| Checkpoint::from_continuation(&continuation))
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
    let checkpoint_saved = checkpoint.is_some_and(|checkpoint| {
        settle_checkpoint(
            out,
            (&continuation, &checkpoint),
            (prior.as_ref().map(|(_, prior)| prior), &current, &commits),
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
        let uploads = format!("final-upload={changed}\nhistory-upload={checkpoint_saved}");
        writeln!(std::io::stdout().lock(), "{uploads}")
            .map_err(|error| Failure::output(format!("output failed: {error}")))?;
    }
    Ok(ExitCode::from(u8::try_from(exit_status).unwrap_or(1)))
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

/// Save a base push's checkpoint where one is due, and say in the report and the job log whether it
/// did, or why not. Answers whether a file was saved.
fn settle_checkpoint(
    out: &Path,
    (continuation, checkpoint): (&Value, &Checkpoint),
    history: (Option<&Prior>, &MeasuredRun, &[Commit]),
    checked: bool,
    (diagnostics, notes): (&mut Vec<String>, &mut Vec<String>),
) -> bool {
    let saving = save_checkpoint(out, continuation, checkpoint, history, checked);
    let saved = saving.is_ok();
    let (line, left_out) = match saving {
        Err(reason) => (format!("no checkpoint saved: {reason}"), Vec::new()),
        Ok(left_out) => {
            let why = match checkpoint {
                Checkpoint::Due { commits_after } => {
                    format!("{commits_after} base commit(s) after the one before")
                }
                Checkpoint::Rerun => "in place of the one this commit's earlier run saved".into(),
                _ => "the base branch had none".into(),
            };
            (
                format!("checkpoint saved in {}: {why}", file::PACK),
                left_out,
            )
        }
    };
    if !checked {
        // Such a job's log has no report to show the diagnostics in, and nothing was judged.
        *notes = vec![line.clone()];
    }
    diagnostics.push(line);
    diagnostics.extend(left_out.iter().cloned());
    notes.extend(left_out);
    saved
}

/// Save a base push's checkpoint beside the results, for its own artifact, where one is due: the
/// file before, the runs filled in of missing commits, and this run, as onebudgetspec packs them.
/// Answers what it left out for size, which the comment and the job log alike say, or why none
/// was saved.
fn save_checkpoint(
    out: &Path,
    continuation: &Value,
    checkpoint: &Checkpoint,
    (prior, current, commits): (Option<&Prior>, &MeasuredRun, &[Commit]),
    checked: bool,
) -> Result<Vec<String>, String> {
    match checkpoint {
        Checkpoint::Later { remaining } => {
            return Err(format!(
                "one is due in {remaining} more base commit(s), as checkpoints.every is {}",
                continuation["checkpoint_every"]
            ));
        }
        Checkpoint::Unread { reason } => {
            return Err(format!(
                "the base history was not read, so one would not be exact; the next base push reads it again: {reason}"
            ));
        }
        Checkpoint::First | Checkpoint::Rerun | Checkpoint::Due { .. } => {}
    }
    if !checked {
        return Err(
            "one is due, but this run's enforced check could not run; the next base push saves it"
                .into(),
        );
    }
    if !report::measured(&current.run) {
        return Err(
            "one is due, but this run completed no measurement; the next base push saves it".into(),
        );
    }
    let directory = continuation["history_out"]
        .as_str()
        .ok_or("one is due, but no --history-out names where to save it")?;
    let update: HistoryUpdate =
        saved_document(&out.join(file::UPDATE)).map_err(|failure| failure.to_string())?;
    let (packed, off_branch) = history::pack(prior, update.filled, current, commits)?;
    // Written as onebudgetspec measured it against the reader's limit: compact, never pretty.
    state::write_json(&Path::new(directory).join(file::PACK), &packed.history)
        .map_err(|failure| failure.to_string())?;
    let mut left_out = packed.notes;
    if off_branch > 0 {
        left_out.push(format!(
            "{off_branch} saved run(s) left out of {}: their commits are not on the base branch's first parents",
            file::PACK
        ));
    }
    Ok(left_out)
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
