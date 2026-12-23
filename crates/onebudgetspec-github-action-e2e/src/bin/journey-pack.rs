//! The journeys' fixture writer for a compact base history at scale: one run per commit, each
//! measuring every one of a number of budgets, packed by onebudgetspec's own `pack_append` so the
//! file is exactly what a base branch of that size would have saved. Too large to write by hand.
//!
//! Reads one JSON request on stdin: `repository`, `base_ref`, `budgets` (how many), `description`
//! and `command` (what every budget declares, as its budgets file does), `link_bytes` (each
//! result's link's length beyond its prefix; 0 for none), `last_run` (the newest run's id, the one
//! its artifact belongs to), `output`, and `commits`, oldest first, each `sha`, `summary`, `author`
//! and `committed_at`. Writes the file to `output` and prints its size in bytes.
use std::io::Read;

use onebudgetspec_core::history::{Commit, HistoryPack, pack_append_shrinking_toward};
use onebudgetspec_core::measured::MeasuredRun;
use serde_json::{Value, json};

/// Runs packed per call: a whole history at once would hold every result in memory together.
const BATCH: usize = 25;

/// What every run of the history measures, and how.
struct Shape<'a> {
    /// How many budgets.
    budgets: usize,
    /// Each budget's description and command, as its budgets file declares them.
    declared: (&'a Value, &'a Value),
    /// Each result's link's length beyond its prefix; 0 for none.
    link_bytes: usize,
}

fn main() -> Result<(), String> {
    let mut input = String::new();
    std::io::stdin()
        .read_to_string(&mut input)
        .map_err(|error| error.to_string())?;
    let request: Value = serde_json::from_str(&input).map_err(|error| error.to_string())?;
    let text = |key: &str| request[key].as_str().unwrap_or_default().to_owned();
    let number = |key: &str| request[key].as_u64().unwrap_or_default();
    let (repository, base_ref) = (text("repository"), text("base_ref"));
    let budgets = usize::try_from(number("budgets")).map_err(|error| error.to_string())?;
    let shape = Shape {
        budgets,
        declared: (&request["description"], &request["command"]),
        link_bytes: usize::try_from(number("link_bytes")).map_err(|error| error.to_string())?,
    };
    let commits: Vec<Commit> = request["commits"]
        .as_array()
        .ok_or("no commits")?
        .iter()
        .map(|commit| {
            let at = commit["committed_at"].as_str().unwrap_or_default();
            let at = chrono::DateTime::parse_from_rfc3339(at)
                .map_err(|error| format!("{at}: {error}"))?
                .with_timezone(&chrono::Utc);
            let text = |key: &str| commit[key].as_str().unwrap_or_default().to_owned();
            Ok(Commit::new(
                text("sha"),
                text("summary"),
                text("author"),
                at,
            ))
        })
        .collect::<Result<_, String>>()?;
    let first_run = number("last_run") + 1 - u64::try_from(commits.len()).unwrap_or(0);
    let mut pack: Option<HistoryPack> = None;
    for (start, batch) in commits
        .chunks(BATCH)
        .enumerate()
        .map(|(n, b)| (n * BATCH, b))
    {
        let runs = batch
            .iter()
            .enumerate()
            .map(|(offset, commit)| {
                let index = start + offset;
                // A base run measures minutes after the one before, whenever its commit was made.
                let at = commits[0].committed_at
                    + chrono::Duration::minutes(i64::try_from(index).unwrap_or(0));
                run(
                    &repository,
                    &base_ref,
                    (commit, at),
                    first_run + u64::try_from(index).unwrap_or(0),
                    &shape,
                )
            })
            .collect::<Result<Vec<MeasuredRun>, String>>()?;
        let packed = pack_append_shrinking_toward(pack.as_ref(), &runs, &commits, usize::MAX)
            .map_err(|error| error.reason)?;
        pack = Some(packed.history);
    }
    let bytes = serde_json::to_vec(&pack.ok_or("no runs")?).map_err(|error| error.to_string())?;
    std::fs::write(text("output"), &bytes).map_err(|error| error.to_string())?;
    println!("{}", bytes.len());
    Ok(())
}

/// The saved run of `commit`, measured `at`: every budget, each figure a little apart from the
/// last.
fn run(
    repository: &str,
    base_ref: &str,
    (commit, at): (&Commit, chrono::DateTime<chrono::Utc>),
    run_id: u64,
    shape: &Shape<'_>,
) -> Result<MeasuredRun, String> {
    let at = at.to_rfc3339();
    let catalog: Vec<Value> = (0..shape.budgets)
        .map(|index| budget(index, shape.declared))
        .collect();
    let results: Vec<Value> = (0..shape.budgets)
        .map(|index| {
            let step = (u64::try_from(index).unwrap_or(0) + run_id) % 3;
            let actual = 10.0 + f64::from(u32::try_from(step).unwrap_or(0)) / 10.0;
            let mut result = json!({
                "id": format!("budget-{index:05}"), "file": "budgets.yaml", "labels": [], "unit": "count",
                "direction": "max", "threshold": 1000.0, "verdict": "within", "actual": actual,
                "headroom": 1000.0 - actual, "headroom_percent": (1000.0 - actual) / 10.0, "detail": null,
                "error": null, "started_at": at, "ended_at": at,
                "host": {"load1": 0.5, "cpus": 4, "mem_available_mib": 1024, "conditions": {}},
            });
            if shape.link_bytes > 0 {
                result["link"] = json!({
                    "url": format!("https://ci.example/{run_id}/{index}/{}", "x".repeat(shape.link_bytes)),
                    "label": "run",
                });
            }
            result
        })
        .collect();
    let document = json!({
        "schema_version": 1, "repository": repository, "head_sha": commit.sha, "base_ref": base_ref,
        "run_id": run_id.to_string(), "run_url": format!("https://github.com/{repository}/actions/runs/{run_id}"),
        "attempt": 1, "completed_at": at, "catalog": catalog,
        "results": {"schema_version": 1, "results": results},
        "unavailable": [], "enforcement_exclude_labels": [], "result_notes": [],
    });
    serde_json::from_value(document).map_err(|error| error.to_string())
}

/// Budget `index` as the journey's budgets file declares it, with this `description` and `command`.
fn budget(index: usize, (description, command): (&Value, &Value)) -> Value {
    json!({
        "id": format!("budget-{index:05}"), "file": "budgets.yaml", "description": description,
        "labels": [], "measure": "reported", "command": command, "unit": "count", "direction": "max",
        "threshold": 1000.0, "timeout_seconds": null,
    })
}
