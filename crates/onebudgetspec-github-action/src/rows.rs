//! Each catalog budget's row: taken from a saved result or the merged pull request's run, or
//! measured by ordinary check, or unavailable with its reason. No scalar is computed here.
use std::collections::BTreeSet;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

use onebudgetspec_core::comparison::{ResultNote, UnavailableBudget};
use onebudgetspec_core::measured::{Extras, MeasuredReport, MeasuredRun};
use onebudgetspec_core::{CheckReport, CheckResult, ListedBudget, Verdict, exit};

use crate::catalog::{self, Disposition};
use crate::checkout;
use crate::cli::Mode;
use crate::host::Reader;
use crate::job_log::{self, JobLog};
use crate::merged;
use crate::proxy::{self, Wiring};
use crate::saved::{self, NO_SAVED_RESULT};

/// An own budget's row in the main results, which are saved before its telemetry exists.
pub const OWN_NOT_JUDGED: &str = "not judged when this file was saved: this job's own telemetry ends with this upload, and its verdict is in the completed results";

/// Why a budget has no row of a collect-only job's own: it runs no budget command.
pub const COLLECT_ONLY: &str = "not measured: this collect-only job runs no budget command, and no job of this run saved a result for it";

/// Why a budget has no figure on a collect-only base push.
pub const COLLECT_ONLY_BASE: &str = "not measured: this collect-only job runs no budget command, and the merged pull request's run holds no figure for it";

/// A result's additions, by the budgets file and id it is saved under.
pub type Extra = (String, String, Extras);

/// Every result of `report` with what it carries beyond today's result.
pub fn extras_of(report: &MeasuredReport) -> Vec<Extra> {
    report
        .report
        .results
        .iter()
        .filter_map(|result| {
            report
                .extras(&result.file, &result.id)
                .map(|extras| (result.file.clone(), result.id.clone(), extras.clone()))
        })
        .collect()
}

/// The check run's ordinary answers, merged.
pub struct Checked {
    /// Every result, unchanged, minus measurements GitHub's refusal left incomplete and
    /// report-only budgets whose measurement failed.
    pub report: CheckReport,
    /// What those results carry beyond today's result.
    pub extras: Vec<Extra>,
    /// Rows that could not be measured, with why.
    pub unavailable: Vec<UnavailableBudget>,
    /// The exit of a check that could not run at all.
    pub invocation_exit: Option<i32>,
    /// Why that check could not run, when it could not.
    pub invocation_reason: Option<String>,
}

/// Run `ids` through ordinary check, enforced ones apart from report-only ones, each once.
/// With `group`, each check's output is folded in the job log under what it measures.
pub fn check_partitioned(
    core: &Path,
    wiring: &Wiring,
    catalog: &[ListedBudget],
    ids: &BTreeSet<&str>,
    excluded: &[String],
    deny_credentials: bool,
    group: Option<(&JobLog, &str)>,
) -> Checked {
    let selected: Vec<&ListedBudget> = catalog
        .iter()
        .filter(|budget| ids.contains(budget.id.as_str()))
        .collect();
    let (report_only, enforced): (Vec<_>, Vec<_>) = selected
        .iter()
        .partition(|budget| catalog::carries_any(&budget.labels, excluded));
    let mut checked = Checked {
        report: CheckReport {
            schema_version: 1,
            results: Vec::new(),
        },
        extras: Vec::new(),
        unavailable: Vec::new(),
        invocation_exit: None,
        invocation_reason: None,
    };
    let partitions = [(&enforced, excluded, true), (&report_only, &[][..], false)];
    for (budgets, exclude, is_enforced) in partitions {
        if budgets.is_empty() {
            continue;
        }
        let names: Vec<&str> = budgets
            .iter()
            .map(|budget: &&&ListedBudget| budget.id.as_str())
            .collect();
        let title = format!(
            "Measuring {} {} ({}): {}",
            if is_enforced {
                "enforced"
            } else {
                "report-only"
            },
            group.map_or("budgets", |(_, what)| what),
            budgets.len(),
            names.join(", ")
        );
        let call = job_log::grouped(group.map(|(log, _)| log), &title, || {
            ordinary_check(core, wiring, budgets, exclude, deny_credentials)
        });
        match call {
            Ok(report) => {
                checked.extras.extend(extras_of(&report));
                checked.report.results.extend(report.report.results);
            }
            Err((status, reason)) => {
                if is_enforced {
                    checked.invocation_exit = Some(status);
                    checked.invocation_reason = Some(reason.clone());
                }
                checked
                    .unavailable
                    .extend(budgets.iter().map(|budget| UnavailableBudget {
                        file: budget.file.clone(),
                        id: budget.id.clone(),
                        reason: format!("ordinary check could not run: {reason}"),
                    }));
            }
        }
    }
    let log = proxy::read_log(&wiring.log);
    let unavailable = &mut checked.unavailable;
    checked.report.results.retain(|result| {
        let blocked = proxy::blocked_reason(&log, &result.id);
        match unmeasured_reason(result, blocked, excluded) {
            Some(reason) => {
                unavailable.push(UnavailableBudget {
                    file: result.file.clone(),
                    id: result.id.clone(),
                    reason,
                });
                false
            }
            None => true,
        }
    });
    checked
}

/// Why an errored `result` reads as unavailable rather than as the ordinary `error`: GitHub
/// refused its reads, or it is report-only.
fn unmeasured_reason(
    result: &CheckResult,
    blocked: Option<String>,
    excluded: &[String],
) -> Option<String> {
    if result.verdict != Verdict::Error {
        return None;
    }
    blocked.or_else(|| {
        catalog::carries_any(&result.labels, excluded).then(|| {
            let message = result.error.as_deref().unwrap_or("no reason given");
            format!("report-only measurement failed: {message}")
        })
    })
}

fn ordinary_check(
    core: &Path,
    wiring: &Wiring,
    budgets: &[&&ListedBudget],
    exclude: &[String],
    deny_credentials: bool,
) -> Result<MeasuredReport, (i32, String)> {
    let files: BTreeSet<&str> = budgets.iter().map(|budget| budget.file.as_str()).collect();
    let mut command = Command::new(core);
    command.args(["check", "--json"]).args(&files);
    for budget in budgets {
        command.args(["--id", &budget.id]);
    }
    for label in exclude {
        command.args(["--exclude-label", label]);
    }
    proxy::wire(&mut command, wiring, "commands", deny_credentials);
    let output = command
        .stderr(Stdio::inherit())
        .output()
        .map_err(|error| (exit::INVALID, format!("cannot run onebudgetspec: {error}")))?;
    serde_json::from_slice(&output.stdout).map_err(|error| {
        (
            // A check that exited zero with no readable report did not succeed.
            output
                .status
                .code()
                .filter(|code| *code != 0)
                .unwrap_or(exit::ERROR),
            format!("exit {:?}, no report: {error}", output.status.code()),
        )
    })
}

/// What one run asks of its rows.
pub struct Asked<'a> {
    /// What kind of run this is.
    pub mode: Mode,
    /// Whether it runs no budget command at all.
    pub collect_only: bool,
    /// The labels declaring a budget measurable in this job.
    pub job_labels: &'a [String],
    /// Whether saved results were asked for.
    pub saved_results: bool,
}

/// Every catalog entry's part in this run: the runnable ids, the own commands, the rows
/// unavailable with why, and the diagnostics sorting them gave.
pub struct Sorted<'a> {
    /// What ordinary check runs.
    pub runnable: BTreeSet<&'a str>,
    /// Each own command's id and the telemetry it reads.
    pub own: Vec<(String, PathBuf)>,
    /// Rows that cannot be measured here, with why.
    pub unavailable: Vec<UnavailableBudget>,
    /// What sorting them found worth saying.
    pub diagnostics: Vec<String>,
}

/// Decide every catalog entry's part in this run.
pub fn sort_catalog<'a>(
    asked: &Asked<'_>,
    budgets: &'a [ListedBudget],
    wiring: &Wiring,
) -> Sorted<'a> {
    let mut sorted = Sorted {
        runnable: BTreeSet::new(),
        own: Vec::new(),
        unavailable: Vec::new(),
        diagnostics: Vec::new(),
    };
    for budget in budgets {
        let disposition = if asked.mode == Mode::Privileged {
            Disposition::Unavailable(
                "this privileged event never runs budget commands, which a fork could have changed"
                    .into(),
            )
        } else if asked.collect_only {
            Disposition::Unavailable(
                if asked.mode == Mode::Base {
                    COLLECT_ONLY_BASE
                } else {
                    COLLECT_ONLY
                }
                .into(),
            )
        } else {
            catalog::dispose(budget, &wiring.search_path)
        };
        match disposition {
            Disposition::Runnable => {
                sorted.runnable.insert(budget.id.as_str());
            }
            Disposition::Own { input } => {
                sorted.own.push((budget.id.clone(), input));
                sorted.unavailable.push(UnavailableBudget {
                    file: budget.file.clone(),
                    id: budget.id.clone(),
                    reason: OWN_NOT_JUDGED.into(),
                });
            }
            Disposition::Unavailable(reason) => {
                // With saved results asked for, a row left with none claims no cause.
                if !asked.saved_results
                    && !asked.collect_only
                    && catalog::carries_any(&budget.labels, asked.job_labels)
                {
                    sorted.diagnostics.push(format!(
                        "{} is labelled as measurable in this job, yet {reason}",
                        budget.id
                    ));
                }
                sorted.unavailable.push(UnavailableBudget {
                    file: budget.file.clone(),
                    id: budget.id.clone(),
                    reason,
                });
            }
        }
    }
    sorted
}

/// What rows came from elsewhere than a command run in this job.
#[derive(Default)]
pub struct Taken {
    /// The results, as their catalog entries' own.
    pub results: Vec<CheckResult>,
    /// What those results carry beyond today's result.
    pub extras: Vec<Extra>,
    /// The notes on results a build cache replayed.
    pub notes: Vec<ResultNote>,
}

/// Settle `budget` with `result`: its command does not run and it has no unavailable reason.
fn take(
    result: CheckResult,
    extras: Option<&Extras>,
    budget: &ListedBudget,
    sorted: &mut Sorted<'_>,
    taken: &mut Taken,
) {
    sorted.runnable.remove(budget.id.as_str());
    sorted
        .unavailable
        .retain(|row| row.file != budget.file || row.id != budget.id);
    if let Some(extras) = extras {
        taken
            .extras
            .push((result.file.clone(), result.id.clone(), extras.clone()));
    }
    taken.results.push(result);
}

/// A base push: each row not this job's own takes the merged pull request's figure, if it has
/// one, with what that run saved beside it.
pub fn take_merged_run(
    reader: &mut Reader<'_>,
    listing: &mut merged::Listing,
    head_sha: &str,
    shown: &[ListedBudget],
    sorted: &mut Sorted<'_>,
    taken: &mut Taken,
    diagnostics: &mut Vec<String>,
) {
    let run = match merged::read(reader, listing, head_sha) {
        Ok(run) => run,
        Err(reason) => {
            diagnostics.push(format!(
                "merged pull request's figures not read, so each row stands as this job has it: {reason}"
            ));
            return;
        }
    };
    let mut count = 0;
    for budget in shown {
        if sorted.own.iter().any(|(id, _)| *id == budget.id) {
            continue;
        }
        // An errored result holds no figure to carry, and the merge is not this job's failure.
        let Some(found) = saved::latest_for(&run.run.run.results.results, budget)
            .filter(|result| result.verdict != Verdict::Error)
        else {
            continue;
        };
        let extras = run.run.extras(&found.file, &found.id).cloned();
        match saved::adopted(found, budget) {
            Ok(result) => {
                take(result, extras.as_ref(), budget, sorted, taken);
                count += 1;
            }
            Err(reason) => diagnostics.push(format!(
                "{}'s figure from {} ignored: {reason}",
                budget.id, run.source
            )),
        }
    }
    diagnostics.push(format!("{count} rows are the figures of {}", run.source));
}

/// Where a pull request's saved results came from, and how their download ended.
pub struct SavedResults<'a> {
    /// The artifact name pattern they were downloaded by.
    pub pattern: &'a str,
    /// Where they were downloaded to.
    pub directory: Option<&'a Path>,
    /// How the download ended, as the workflow reports it.
    pub download: &'a str,
    /// The commit whose replayed results are noted.
    pub head_sha: &'a str,
    /// The labels whose budgets are report-only.
    pub excluded: &'a [String],
}

/// A pull request: each row not this job's own takes its saved result, keeping its verdict and
/// what it carries; what nothing can settle reads as having none, claiming no cause.
pub fn take_saved_results(
    from: &SavedResults<'_>,
    budgets: &[ListedBudget],
    shown: &[ListedBudget],
    sorted: &mut Sorted<'_>,
    taken: &mut Taken,
    diagnostics: &mut Vec<String>,
) {
    if from.download == "failure" {
        diagnostics.push(format!(
            "downloading the {} artifacts failed, so this report holds what arrived",
            from.pattern
        ));
    }
    let results = from
        .directory
        .map(|directory| saved::read(directory, diagnostics))
        .unwrap_or_default();
    let unknown: BTreeSet<&str> = results
        .iter()
        .map(|(result, _)| result.id.as_str())
        .filter(|id| !budgets.iter().any(|budget| budget.id == *id))
        .collect();
    for id in unknown {
        diagnostics.push(format!(
            "saved result {id} ignored: the catalog holds no such budget"
        ));
    }
    let head_committed = (!results.is_empty())
        .then(|| checkout::committed_at(from.head_sha))
        .transpose()
        .unwrap_or_else(|reason| {
            diagnostics.push(format!(
                "cannot tell replayed results from fresh ones, so none is marked: the head {}: {reason}",
                from.head_sha
            ));
            None
        });
    let own = sorted.own.clone();
    for row in sorted
        .unavailable
        .iter_mut()
        .filter(|row| !own.iter().any(|(id, _)| *id == row.id))
    {
        NO_SAVED_RESULT.clone_into(&mut row.reason);
    }
    for budget in shown {
        if own.iter().any(|(id, _)| *id == budget.id) {
            continue;
        }
        let Some((found, extras)) = results
            .iter()
            .filter(|(result, _)| result.id == budget.id)
            .max_by_key(|(result, _)| result.ended_at)
        else {
            continue;
        };
        let result = match saved::adopted(found, budget) {
            Ok(result) => result,
            Err(reason) => {
                diagnostics.push(format!("saved result {} ignored: {reason}", budget.id));
                continue;
            }
        };
        if let Some(reason) = unmeasured_reason(&result, None, from.excluded) {
            sorted.runnable.remove(budget.id.as_str());
            sorted
                .unavailable
                .retain(|row| row.file != budget.file || row.id != budget.id);
            sorted.unavailable.push(UnavailableBudget {
                file: budget.file.clone(),
                id: budget.id.clone(),
                reason,
            });
            continue;
        }
        taken
            .notes
            .extend(head_committed.and_then(|date| saved::replay_note(&result, date)));
        take(result, extras.as_ref(), budget, sorted, taken);
    }
}

/// The run's rows as one saved run: `checked`'s and `taken`'s results with what they carry,
/// every row without one unavailable, and each budget's own additions from the catalog.
pub fn measured_run(
    mut run: onebudgetspec_core::comparison::BudgetRun,
    catalog_extras: &onebudgetspec_core::measured::MeasuredList,
    checked: Checked,
    taken: Taken,
    unavailable: Vec<UnavailableBudget>,
) -> MeasuredRun {
    run.results = checked.report;
    run.results.results.extend(taken.results);
    run.unavailable = unavailable;
    run.unavailable.extend(checked.unavailable);
    run.result_notes = taken.notes;
    let mut measured = MeasuredRun::new(run);
    for (file, id, extras) in checked.extras.into_iter().chain(taken.extras) {
        measured.set_extras(&file, &id, extras);
    }
    for budget in &catalog_extras.list.budgets {
        if let Some(extras) = catalog_extras.budget_extras(&budget.file, &budget.id) {
            measured.set_budget_extras(&budget.file, &budget.id, extras.clone());
        }
    }
    measured
}
