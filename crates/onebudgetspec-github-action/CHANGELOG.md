# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.0.3](https://github.com/nickderobertis/onebudgetspec-github-action/compare/v1.0.2...v1.0.3) - 2026-12-27

### Fixed

- *(catalog)* leave out the budgets of repositories checked out inside this one ([#63](https://github.com/nickderobertis/onebudgetspec-github-action/pull/63))

## [1.0.2](https://github.com/nickderobertis/onebudgetspec-github-action/compare/v1.0.1...v1.0.2) - 2026-12-27

### Fixed

- *(history)* save the base history of a repository with more than 300 saved results ([#61](https://github.com/nickderobertis/onebudgetspec-github-action/pull/61))

## [1.0.1](https://github.com/nickderobertis/onebudgetspec-github-action/compare/v1.0.0...v1.0.1) - 2026-12-26

### Fixed

- *(action)* ride out a brief package index outage while installing the core tool ([#59](https://github.com/nickderobertis/onebudgetspec-github-action/pull/59))

## [1.0.0](https://github.com/nickderobertis/onebudgetspec-github-action/compare/v0.6.0...v1.0.0) - 2026-12-25

### Added

- release v1 with a moving v1 tag, each base push rolling its history update forward ([#55](https://github.com/nickderobertis/onebudgetspec-github-action/pull/55))

## [0.6.0](https://github.com/nickderobertis/onebudgetspec-github-action/compare/v0.5.0...v0.6.0) - 2026-12-24

### Added

- [**breaking**] save budget history as a checkpoint every 10 base commits and otherwise only each push's own results ([#51](https://github.com/nickderobertis/onebudgetspec-github-action/pull/51))

## [0.5.0](https://github.com/nickderobertis/onebudgetspec-github-action/compare/v0.4.1...v0.5.0) - 2026-12-23

### Added

- save a compact 200-commit budget history beside the rolling file, and carry samples ([#46](https://github.com/nickderobertis/onebudgetspec-github-action/pull/46))

## [0.4.1](https://github.com/nickderobertis/onebudgetspec-github-action/compare/v0.4.0...v0.4.1) - 2026-12-09

### Fixed

- *(report)* say no verdict exists when the enforced check could not run, instead of passed ([#37](https://github.com/nickderobertis/onebudgetspec-github-action/pull/37))

## [0.4.0](https://github.com/nickderobertis/onebudgetspec-github-action/compare/v0.3.0...v0.4.0) - 2026-12-09

### Added

- *(report)* name each failing budget with its value and limit in the job log, on the readable core report ([#34](https://github.com/nickderobertis/onebudgetspec-github-action/pull/34))

## [0.3.0](https://github.com/nickderobertis/onebudgetspec-github-action/compare/v0.2.0...v0.3.0) - 2026-11-08

### Added

- *(report)* post the budget comment with what needs attention first ([#28](https://github.com/nickderobertis/onebudgetspec-github-action/pull/28))

## [0.2.0](https://github.com/nickderobertis/onebudgetspec-github-action/compare/v0.1.2...v0.2.0) - 2026-11-07

### Added

- *(report)* show saved results and the job's own figure ([#25](https://github.com/nickderobertis/onebudgetspec-github-action/pull/25))

## [0.1.2](https://github.com/nickderobertis/onebudgetspec-github-action/compare/v0.1.1...v0.1.2) - 2026-11-06

### Fixed

- *(report)* keep one comment and save base history under the Actions token ([#17](https://github.com/nickderobertis/onebudgetspec-github-action/pull/17))

## [0.1.1](https://github.com/nickderobertis/onebudgetspec-github-action/compare/v0.1.0...v0.1.1) - 2026-11-06

### Fixed

- *(report)* show a report-only budget that cannot measure as unavailable ([#12](https://github.com/nickderobertis/onebudgetspec-github-action/pull/12))
- *(ci)* let a failed release publish be run again for its tag ([#10](https://github.com/nickderobertis/onebudgetspec-github-action/pull/10))

## [0.1.0](https://github.com/nickderobertis/onebudgetspec-github-action/releases/tag/v0.1.0) - 2026-11-05

### Added

- run budget reports from GitHub Actions and the CLI ([#6](https://github.com/nickderobertis/onebudgetspec-github-action/pull/6))
- scaffold Rust tool and release foundation

### Fixed

- finish scaffold verification and bootstrap diagnostics ([#1](https://github.com/nickderobertis/onebudgetspec-github-action/pull/1))
# Changelog

All notable changes are generated from Conventional Commits by release-plz.
