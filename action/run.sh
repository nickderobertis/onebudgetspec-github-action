#!/usr/bin/env bash
# The action's steps, each mapping the workflow context onto the driver's explicit flags.
# Only `conclude` may fail the job, and only with an ordinary budget verdict.
set -uo pipefail
step="$1"
state="$RUNNER_TEMP/onebudgetspec-action"
out="$RUNNER_TEMP/onebudgetspec-report"
history_out="$RUNNER_TEMP/onebudgetspec-history"
driver="$state/tools/onebudgetspec-github-action"
exit_file="$state/exit"

summarize() {
  [ -z "${GITHUB_STEP_SUMMARY:-}" ] || cat "$1" >> "$GITHUB_STEP_SUMMARY"
}

report() {
  mkdir -p "$out"
  printf 'out=%s\nmain-artifact=%s\nhistory-out=%s\n' "$out" "$ARTIFACT_NAME" "$history_out" >> "$GITHUB_OUTPUT"
  if [ -f "$state/install-failed" ]; then
    printf '## Budget report\n\nNo budget ran: %s\n' "$(cat "$state/install-failed")" > "$out/report.md"
    return 0
  fi
  local mode read_only_reason="" change_url="" base_ref="${BASE_REF:-}" saved_pattern=""
  case "$EVENT_NAME" in
    pull_request)
      saved_pattern="$SAVED_RESULTS_ARTIFACTS"
      if [ "$HEAD_REPOSITORY" = "$REPOSITORY" ]; then
        mode=pull-request
        change_url="$SERVER_URL/$REPOSITORY/pull/$PR_NUMBER"
      else
        mode=read-only
        read_only_reason="this change comes from the fork $HEAD_REPOSITORY, whose token cannot post"
      fi
      ;;
    push)
      mode=base
      if [ "$REF_TYPE" != branch ]; then
        mode=read-only
        read_only_reason="a $REF_TYPE push belongs to no base branch"
        base_ref=""
      fi
      ;;
    pull_request_target | workflow_run)
      mode=privileged
      ;;
    *)
      mode=read-only
      read_only_reason="$EVENT_NAME is neither a change request nor a base push"
      base_ref=""
      ;;
  esac
  local code=0
  "$driver" report \
    --budget-files "$BUDGET_FILES" \
    --labels "$LABELS" \
    --artifact-name "$ARTIFACT_NAME" \
    --history-artifact-name "$HISTORY_ARTIFACT_NAME" \
    --collect-only "$COLLECT_ONLY" \
    --enforcement-exclude-labels "$ENFORCEMENT_EXCLUDE_LABELS" \
    --saved-results-artifacts "$saved_pattern" \
    --saved-results-dir "$RUNNER_TEMP/onebudgetspec-saved-results" \
    --saved-results-download "$SAVED_RESULTS_DOWNLOAD" \
    --omit-labels "$OMIT_LABELS" \
    --repo "$REPOSITORY" --head-sha "$HEAD_SHA" --base-ref "$base_ref" --base-sha "$BASE_SHA" \
    --run-id "$RUN_ID" --run-url "$SERVER_URL/$REPOSITORY/actions/runs/$RUN_ID" --attempt "$RUN_ATTEMPT" \
    --mode "$mode" --read-only-reason "$read_only_reason" --change-url "$change_url" \
    --out "$out" --history-out "$history_out" --phased --job-log "$state" \
    --started-at "$(cat "$state/started-at")" \
    --install-seconds "$(cat "$state/install-seconds")" \
    >> "$GITHUB_OUTPUT" || code=$?
  # Exit 2 is the ordinary refusal of an invalid budgets file. Any other failure here is a
  # file or stream the report could not use: a diagnostic, never a failed job.
  [ "$code" -ne 2 ] || printf '%s\n' "$code" > "$exit_file"
  if [ "$code" -ne 0 ]; then
    echo "::warning::the budget report stopped with exit $code; see this step's log."
    [ -e "$out/report.md" ] || printf '## Budget report\n\nThe report stopped with exit %s; see this step'"'"'s log.\n' "$code" > "$out/report.md"
  fi
}

finish() {
  # A report that never produced a continuation has nothing to finish, and its exit stands.
  [ -f "$out/.state/continuation.json" ] || return 0
  local code=0
  "$driver" finish --out "$out" --main-upload "$MAIN_UPLOAD" --job-log "$state" >> "$GITHUB_OUTPUT" || code=$?
  printf '%s\n' "$code" > "$exit_file"
}

# The verdict leads this step's log: the core's text report, then an error annotation per
# enforced budget failing the check. Without one, why none exists, and an enforced check that
# could not run at all also gets its one annotation.
verdict() {
  if [ -f "$state/verdict.txt" ]; then
    # llmlint: ignore[tool_output_is_signal] this output is the step's answer on every run: the action's contract prints the verdict a passing check reaches too, so a reader of a green job sees it passed and what it flagged.
    cat "$state/verdict.txt"
    # llmlint: ignore[tool_output_is_signal] each annotation names a failing budget with its value against its limit, which is the next action's subject; the remedy, lowering the figure or deliberately changing the limit, is the repository's decision and not one this action can name.
    [ ! -f "$state/annotations.txt" ] || cat "$state/annotations.txt"
    # llmlint: ignore[tool_output_is_signal] these lines belong to the verdict above: the settings it was judged by, what the checkpoint left out for size, and why a collect-only job fails on no budget.
    [ ! -f "$state/notes.txt" ] || cat "$state/notes.txt"
  elif [ -f "$state/unchecked.txt" ]; then
    printf 'No budget verdict: the enforced budgets'"'"' check could not run: %s. Fix what it names and re-run the job.\n' "$(cat "$state/unchecked.txt")"
    # llmlint: ignore[tool_output_is_signal] the one annotation names why the job failed with no verdict, on the checks page where a reader looks first; its remedy is the reason it carries.
    [ ! -f "$state/annotations.txt" ] || cat "$state/annotations.txt"
    # llmlint: ignore[tool_output_is_signal] on a base push this one line says whether the checkpoint was saved, which no verdict here would otherwise show.
    [ ! -s "$state/notes.txt" ] || cat "$state/notes.txt"
  elif [ -f "$state/install-failed" ]; then
    printf 'No budget verdict: the report tools were not installed: %s. Fix that, as the "Install the report tools" step'"'"'s warning says, and re-run the job.\n' "$(cat "$state/install-failed")"
  elif [ -f "$state/no-verdict.txt" ]; then
    printf 'No budget verdict: the report stopped: %s. Fix what it names and re-run the job.\n' "$(cat "$state/no-verdict.txt")"
  else
    echo "No budget verdict: the report stopped before reaching one. Fix what the \"Check and compare\" step's log names and re-run the job."
  fi
}

conclude() {
  verdict
  [ ! -f "$out/report.md" ] || summarize "$out/report.md"
  if [ "${FINAL_UPLOAD:-skipped}" = failure ]; then
    echo "::warning::the final result upload failed: artifact $ARTIFACT_NAME-main holds the results without this job's own-command verdicts, and this commit is lost from the base history."
    [ -z "${GITHUB_STEP_SUMMARY:-}" ] || printf '\nThe final result upload failed: artifact %s-main holds the results without this job'"'"'s own-command verdicts, and this commit is lost from the base history.\n' "$ARTIFACT_NAME" >> "$GITHUB_STEP_SUMMARY"
  fi
  if [ "${HISTORY_UPLOAD:-skipped}" = failure ]; then
    echo "::warning::the rolling history upload failed: artifact $ROLLING_ARTIFACT holds no entry of this commit. The next base push takes it in from this run's results, and saves any checkpoint still due; nothing needs re-running."
  fi
  [ -f "$exit_file" ] || exit 0
  exit "$(cat "$exit_file")"
}

"$step"
