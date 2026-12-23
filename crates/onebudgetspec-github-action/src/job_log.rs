//! `--job-log`: what a GitHub Actions job log shows of a run. The core's measuring output goes
//! inside collapsed groups, and the verdict is saved for the step that concludes the job: the
//! core's text report, then one error annotation per enforced budget failing the check. When
//! no verdict exists, the reason does instead, and an enforced check that could not run at all
//! also gets its one annotation. The directory lies outside `--out`, so no
//! uploaded artifact changes.
use std::io::Write;
use std::path::{Path, PathBuf};

use onebudgetspec_core::comparison::ComparisonReport;
use onebudgetspec_core::measured::{self, MeasuredComparison};
use onebudgetspec_core::text::{against_limit, one_line};
use onebudgetspec_core::{CheckResult, Verdict};

use crate::catalog;
use crate::state::{self, Failure};

/// The files one run writes into the job-log directory.
pub mod file {
    /// The core's text report of the final comparison.
    pub const VERDICT: &str = "verdict.txt";
    /// One `::error` workflow command per enforced budget failing the check.
    pub const ANNOTATIONS: &str = "annotations.txt";
    /// Why no verdict exists: the failure that stopped the run.
    pub const NO_VERDICT: &str = "no-verdict.txt";
    /// Why no verdict exists: the enforced check could not run, with the exit it recorded.
    pub const UNCHECKED: &str = "unchecked.txt";
    /// The lines the job log shows after the verdict: the settings in force, what the compact
    /// history left out, and why a collect-only job fails on no budget.
    pub const NOTES: &str = "notes.txt";
}

/// A validated job-log directory.
#[derive(Debug, Clone)]
pub struct JobLog {
    directory: PathBuf,
}

impl JobLog {
    /// The job log in `directory`, created if needed and emptied of an earlier run's verdict.
    /// It must lie outside `out`, whose whole tree the action uploads.
    pub fn open(directory: &Path, out: &Path) -> Result<Self, Failure> {
        if resolved(directory)?.starts_with(resolved(out)?) {
            return Err(Failure::invalid(format!(
                "--job-log {} lies inside --out {}, whose files are uploaded; choose a directory outside it",
                directory.display(),
                out.display()
            )));
        }
        std::fs::create_dir_all(directory).map_err(|error| {
            Failure::output(format!(
                "cannot create {}: {error}; choose a writable --job-log",
                directory.display()
            ))
        })?;
        for name in [
            file::VERDICT,
            file::ANNOTATIONS,
            file::NO_VERDICT,
            file::UNCHECKED,
            file::NOTES,
        ] {
            match std::fs::remove_file(directory.join(name)) {
                Err(error) if error.kind() != std::io::ErrorKind::NotFound => {
                    return Err(Failure::output(format!(
                        "cannot reset {}: {error}; choose a writable --job-log",
                        directory.join(name).display()
                    )));
                }
                _ => {}
            }
        }
        Ok(Self {
            directory: directory.to_owned(),
        })
    }

    /// Save `compared`'s verdict: the core's text, and an annotation per failing enforced budget.
    pub fn save_verdict(&self, compared: &MeasuredComparison) -> Result<(), Failure> {
        let annotations: String = failing_enforced(&compared.report)
            .map(|result| annotation(result) + "\n")
            .collect();
        state::write_bytes(
            &self.directory.join(file::VERDICT),
            measured::render_text(compared).as_bytes(),
        )?;
        state::write_bytes(
            &self.directory.join(file::ANNOTATIONS),
            annotations.as_bytes(),
        )
    }

    /// Save why this run has no verdict when its enforced check could not run at all: the exit
    /// and reason recorded for it, and the one annotation naming that cause. The core's text
    /// would call the check passed, as no enforced row has a result, so it is not saved.
    pub fn save_unchecked(&self, code: i32, reason: &str) -> Result<(), Failure> {
        let cause = format!("exit {code}: {}", one_line(reason));
        state::write_bytes(
            &self.directory.join(file::UNCHECKED),
            format!("{cause}\n").as_bytes(),
        )?;
        state::write_bytes(
            &self.directory.join(file::ANNOTATIONS),
            format!(
                "::error title={}::{}\n",
                escape_property("Budget check could not run"),
                escape_data(&format!(
                    "no budget verdict: the enforced budgets' check could not run, {cause}"
                ))
            )
            .as_bytes(),
        )
    }

    /// Save the lines shown after the verdict, one apiece; none removes any.
    pub fn save_notes(&self, notes: &[String]) -> Result<(), Failure> {
        let text: String = notes.iter().map(|note| one_line(note) + "\n").collect();
        state::write_bytes(&self.directory.join(file::NOTES), text.as_bytes())
    }

    /// Save why this run has no verdict. Best effort: the failure itself is still reported.
    pub fn save_no_verdict(&self, failure: &Failure) {
        let _ = state::write_bytes(
            &self.directory.join(file::NO_VERDICT),
            format!("{}\n", one_line(&failure.to_string())).as_bytes(),
        );
    }
}

/// `path` absolute with every symlink of its existing part resolved, so a link cannot carry a
/// directory into `--out` unseen. Neither directory need exist yet, and nothing is created.
pub fn resolved(path: &Path) -> Result<PathBuf, Failure> {
    let cannot = |error: std::io::Error| {
        Failure::invalid(format!("cannot resolve {}: {error}", path.display()))
    };
    let absolute = std::path::absolute(path).map_err(cannot)?;
    let mut existing = absolute.as_path();
    let mut missing = Vec::new();
    while !existing.exists() {
        let (Some(parent), Some(name)) = (existing.parent(), existing.file_name()) else {
            break;
        };
        missing.push(name);
        existing = parent;
    }
    let mut answer = existing.canonicalize().map_err(cannot)?;
    answer.extend(missing.iter().rev());
    Ok(answer)
}

/// Run `measure` with its output folded under `title` when `log` is set, so the job log's own
/// lines stay the action's.
pub fn grouped<T>(log: Option<&JobLog>, title: &str, measure: impl FnOnce() -> T) -> T {
    if log.is_none() {
        return measure();
    }
    // A stderr that cannot be written loses only the fold, never the measurement.
    let _ = writeln!(
        std::io::stderr().lock(),
        "::group::{}",
        escape_data(&one_line(title))
    );
    let answer = measure();
    let _ = writeln!(std::io::stderr().lock(), "::endgroup::");
    answer
}

/// The enforced results failing the check, by the rule the core's exit applies: over or
/// errored, and carrying no label the saved selection excludes from enforcement.
fn failing_enforced(report: &ComparisonReport) -> impl Iterator<Item = &CheckResult> {
    let current = &report.current;
    current.results.results.iter().filter(move |result| {
        matches!(result.verdict, Verdict::Over | Verdict::Error)
            && !current.catalog.iter().any(|budget| {
                budget.file == result.file
                    && budget.id == result.id
                    && catalog::carries_any(&budget.labels, &current.enforcement_exclude_labels)
            })
    })
}

/// One `::error` command naming the budget and its value against its limit, or its error.
fn annotation(result: &CheckResult) -> String {
    let (title, outcome) = match result.actual {
        Some(actual) if result.verdict == Verdict::Over => (
            "Budget over its limit",
            against_limit(result.direction, result.threshold, actual, &result.unit),
        ),
        _ => (
            "Budget measurement failed",
            format!(
                "measurement failed: {}",
                one_line(result.error.as_deref().unwrap_or("no value was measured"))
            ),
        ),
    };
    format!(
        "::error file={},title={}::{}: {}",
        escape_property(&result.file),
        escape_property(&format!("{title}: {}", result.id)),
        escape_data(&result.id),
        escape_data(&outcome)
    )
}

/// A workflow command's message, as the runner unescapes it.
fn escape_data(text: &str) -> String {
    text.replace('%', "%25")
        .replace('\r', "%0D")
        .replace('\n', "%0A")
}

/// A workflow command's property value, as the runner unescapes it.
fn escape_property(text: &str) -> String {
    escape_data(text).replace(':', "%3A").replace(',', "%2C")
}
