//! What counts as a change and when a checkpoint is due, as onebudgetspec's own configuration layers resolve it from the
//! checkout and the step's environment. The action adds no setting and no rule of its own.
use onebudgetspec_core::config::{self, Analysis, Configuration, Layer, Sources};
use onebudgetspec_core::history::CheckpointSetup;
use onebudgetspec_core::measured::{MeasuredRun, SavedAnalysis, result_name};

/// The settings in force for a run.
pub struct InForce {
    /// Every `analysis` value, with the layer and name that stated it.
    pub analysis: Analysis,
}

/// The settings of the checkout this runs in.
pub struct Checkout {
    /// What a saved run keeps: the project file's own `analysis` values.
    pub analysis: Option<SavedAnalysis>,
    /// How the base branch's checkpoints are saved and read.
    pub checkpoints: CheckpointSetup,
}

/// Resolve the settings where this runs.
pub fn checkout() -> Result<Checkout, String> {
    let sources = Sources::from_process(Vec::new(), None).map_err(|error| error.to_string())?;
    config::resolve(&sources)
        .map(|resolved| Checkout {
            analysis: resolved.saved_analysis(),
            checkpoints: resolved.checkpoints.values(),
        })
        .map_err(|error| error.to_string())
}

/// The settings a change's result `current` is judged by here: the flags none, the environment
/// this step was given, its own saved `analysis` as the project layer, then the user file and
/// each default, as onebudgetspec resolves them everywhere.
pub fn for_result(current: &MeasuredRun) -> Result<InForce, String> {
    let sources = Sources::from_process(Vec::new(), None).map_err(|error| error.to_string())?;
    let resolved: Configuration =
        config::resolve_for_result(&sources, current.analysis.as_ref(), &result_name(current))
            .map_err(|error| error.to_string())?;
    Ok(InForce {
        analysis: resolved.analysis,
    })
}

impl InForce {
    /// One line naming every value in force and the layer of each, for the job log.
    pub fn log_line(&self) -> String {
        format!("Judged as a change by: {}.", self.analysis.describe())
    }

    /// One line naming the values in force, when any is not the default; none otherwise.
    pub fn comment_line(&self) -> Option<String> {
        let analysis = &self.analysis;
        let layers = [
            analysis.min_noise_ratio.layer,
            analysis.confidence.layer,
            analysis.min_measurements.layer,
            analysis.min_measurements_after.layer,
            analysis.noise_floor_percent.layer,
        ];
        layers
            .iter()
            .any(|layer| *layer != Layer::Default)
            .then(|| self.log_line())
    }
}
