//! The production catalog, and whether each entry's existing command can run here.
//!
//! Nothing here knows a budget's kind. A command is judged only by what its own argv names:
//! a program this runner lacks or a saved input that is absent is a reason it cannot run,
//! and a missing selection label never is.
use std::path::{Component, Path, PathBuf};
use std::process::Command;

use globset::{GlobBuilder, GlobSetBuilder};
use onebudgetspec_core::ListReport;
use onebudgetspec_core::ListedBudget;
use onebudgetspec_core::measured::MeasuredList;

use crate::state::Failure;
use crate::tools;

/// A tree under one of these directory names holds test data, not production budgets.
const EXCLUDED_TREES: [&str; 5] = [
    "fixture",
    "fixtures",
    "__fixtures__",
    "testdata",
    "conformance",
];
/// Arguments naming what a command writes, so their absence says nothing.
const OUTPUT_FLAGS: [&str; 4] = ["--output", "--out", "-o", "--write"];

/// How a catalog entry takes part in this run.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Disposition {
    /// Its existing command runs through ordinary check.
    Runnable,
    /// It reads this tool's own telemetry, so it runs once that telemetry exists: `input`,
    /// relative to its budgets file's directory.
    Own { input: PathBuf },
    /// It cannot run here, for this reason.
    Unavailable(String),
}

/// Split comma- or newline-separated action input into its values.
pub fn split_list(input: &str) -> Vec<String> {
    input
        .split([',', '\n'])
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .map(str::to_owned)
        .collect()
}

/// Whether any of a budget's `labels` is in `selected`.
pub fn carries_any(labels: &[String], selected: &[String]) -> bool {
    labels.iter().any(|label| selected.contains(label))
}

/// The production budgets files `patterns` match, relative to the checkout: every
/// `budgets.yaml` onebudgetspec's own discovery finds there, honouring `.gitignore`, outside any
/// other repository's checkout, and any other file a pattern names outright.
pub fn discover(patterns: &[String]) -> Result<Vec<String>, Failure> {
    let mut set = GlobSetBuilder::new();
    for pattern in patterns {
        let glob = GlobBuilder::new(pattern)
            .literal_separator(true)
            .build()
            .map_err(|error| {
                Failure::invalid(format!(
                    "--budget-files {pattern}: {error}; pass a valid glob"
                ))
            })?;
        set.add(glob);
    }
    let set = set
        .build()
        .map_err(|error| Failure::invalid(format!("--budget-files: {error}")))?;
    crate::checkout::head().map_err(|reason| {
        Failure::invalid(format!(
            "this directory is not a checkout ({reason}); run inside a checkout"
        ))
    })?;
    let found = onebudgetspec_core::discover(&[PathBuf::from(".")], true).map_err(|error| {
        Failure::invalid(format!(
            "cannot search this directory for budgets files: {error}; run inside a checkout"
        ))
    })?;
    let named = patterns
        .iter()
        .filter(|pattern| !pattern.contains(['*', '?', '[', '{']))
        .filter(|pattern| Path::new(pattern.as_str()).is_file())
        .cloned();
    let mut files: Vec<String> = found
        .into_iter()
        .map(|file| file.display)
        .filter(|file| set.is_match(file) && !in_nested_checkout(file))
        .chain(named)
        .filter(|file| !file.split('/').any(|part| EXCLUDED_TREES.contains(&part)))
        .collect();
    files.sort();
    files.dedup();
    Ok(files)
}

/// Whether `file`, relative to this checkout, is inside another one, such as a submodule. Git
/// marks a checkout's root with `.git`: a directory in a clone, a file in a submodule.
fn in_nested_checkout(file: &str) -> bool {
    Path::new(file)
        .ancestors()
        .skip(1)
        .filter(|directory| !directory.as_os_str().is_empty())
        .any(|directory| directory.join(".git").exists())
}

/// The complete catalog of `files`, through ordinary `list`, with each budget's own additions.
pub fn list(core: &Path, files: &[String]) -> Result<MeasuredList, Failure> {
    if files.is_empty() {
        return Ok(MeasuredList::new(ListReport {
            schema_version: 1,
            budgets: Vec::new(),
        }));
    }
    let output = tools::capture(
        Command::new(core).args(["list", "--json"]).args(files),
        "onebudgetspec list",
    )?;
    if !output.status.success() {
        return Err(Failure::invalid(format!(
            "onebudgetspec list refused the budgets files: {}",
            String::from_utf8_lossy(&output.stderr).trim()
        )));
    }
    serde_json::from_slice(&output.stdout).map_err(|error| {
        Failure::invalid(format!("onebudgetspec list answered unreadably: {error}"))
    })
}

/// Decide `budget`'s part in this run from its argv and what this runner holds.
pub fn dispose(budget: &ListedBudget, search_path: &std::ffi::OsStr) -> Disposition {
    let Some(directory) = Path::new(&budget.file).parent() else {
        return Disposition::Unavailable("its budgets file has no directory".into());
    };
    if let Some(input) = own_input(&budget.command) {
        return match checkout_relative(directory, &input) {
            Some(_) => Disposition::Own { input },
            None => Disposition::Unavailable(format!(
                "its telemetry input {} leaves the checkout",
                input.display()
            )),
        };
    }
    let program = &budget.command[0];
    let found = if is_bare(program) {
        tools::on_path(program, search_path).is_some()
    } else {
        directory.join(program).exists()
    };
    if !found {
        return Disposition::Unavailable(format!(
            "its command needs {program}, which this runner does not have"
        ));
    }
    let mut writes_next = false;
    for argument in &budget.command[1..] {
        let writes = std::mem::replace(&mut writes_next, OUTPUT_FLAGS.contains(&argument.as_str()));
        if !writes && names_a_path(argument) && !directory.join(argument).exists() {
            return Disposition::Unavailable(format!(
                "its command reads {argument}, which is not available in this job"
            ));
        }
    }
    Disposition::Runnable
}

fn is_bare(program: &str) -> bool {
    !program.contains(['/', '\\'])
}

/// A relative path written as one: code, flags, URLs and plain words are not.
fn names_a_path(argument: &str) -> bool {
    argument.contains('/')
        && !argument.starts_with('-')
        && !argument.contains(char::is_whitespace)
        && !argument.contains("://")
        && !argument.contains(['$', '=', '\'', '"', '(', ')', '{', '}', '%'])
        && Path::new(argument).is_relative()
}

/// The `--input` of a command that is this tool's own `telemetry` reader.
fn own_input(command: &[String]) -> Option<PathBuf> {
    let [program, verb, rest @ ..] = command else {
        return None;
    };
    if program != tools::DRIVER || verb != "telemetry" {
        return None;
    }
    let position = rest.iter().position(|argument| argument == "--input")?;
    rest.get(position + 1).map(PathBuf::from)
}

/// The `--metric` an own `telemetry` command reads.
pub fn own_metric(command: &[String]) -> Option<&str> {
    let position = command.iter().position(|argument| argument == "--metric")?;
    command.get(position + 1).map(String::as_str)
}

/// `input` under `directory`, unless it would leave the checkout.
pub fn checkout_relative(directory: &Path, input: &Path) -> Option<PathBuf> {
    let joined = directory.join(input);
    let inside = joined
        .components()
        .all(|part| matches!(part, Component::Normal(_) | Component::CurDir));
    inside.then_some(joined)
}
