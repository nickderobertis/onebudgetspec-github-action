//! The action's real entry point, end to end; the journeys are `action_journeys.py`.
//! Unix only: the action runs on Linux and macOS, and Windows runners get a diagnostic.
#![cfg(unix)]
mod support;

use onebudgetspec_core::comparison::ComparisonReport;
use onebudgetspec_core::{render_markdown, render_text};

#[test]
fn action_journeys() {
    let crate_directory = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    // The journeys leave each saved report beside its saved Markdown here, for the check below.
    let rendered = tempfile::tempdir().expect("a directory for the saved reports");
    let output = std::process::Command::new("uv")
        .args([
            "run",
            "--no-project",
            "--quiet",
            "--with",
            "pyyaml",
            "--with",
            "jsonschema",
            "python",
        ])
        .arg(crate_directory.join("action_journeys.py"))
        .env("SCAFFOLD_BINARY", support::binary())
        .env("JOURNEY_RENDERED", rendered.path())
        .current_dir(crate_directory)
        .output()
        .expect("uv runs the journeys; install it with `just bootstrap`");
    assert!(
        output.status.success(),
        "{}\n{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    assert_saved_renders_are_the_core_renders(rendered.path());
}

/// Each job's saved `report.md` is, byte for byte, the released core's render of the
/// `comparison-report.json` saved beside it: nothing rewrites the Markdown afterwards. Where a
/// job's conclude step printed a verdict, its `verdict.txt` is likewise the core's text render.
fn assert_saved_renders_are_the_core_renders(rendered: &std::path::Path) {
    let mut jobs = 0;
    let mut verdicts = 0;
    for pair in std::fs::read_dir(rendered).expect("the saved reports' directory") {
        let pair = pair.expect("a saved report's directory").path();
        let saved = std::fs::read(pair.join("comparison-report.json")).expect("the saved report");
        let report: ComparisonReport =
            serde_json::from_slice(&saved).expect("the saved report reads as the core's type");
        let markdown = std::fs::read_to_string(pair.join("report.md")).expect("the saved Markdown");
        assert_eq!(render_markdown(&report), markdown, "{}", pair.display());
        let verdict = pair.join("verdict.txt");
        if verdict.exists() {
            let printed = std::fs::read_to_string(&verdict).expect("the saved verdict");
            assert_eq!(render_text(&report), printed, "{}", pair.display());
            verdicts += 1;
        }
        jobs += 1;
    }
    assert!(
        jobs > 0,
        "the fixture repository's journey saved no report to compare"
    );
    assert!(
        verdicts >= 2,
        "the failing and passing job-log journeys each save the verdict their conclude step printed"
    );
}
