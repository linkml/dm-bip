#!/bin/bash
################################################################################
# BDC Data Harmonization Workflow Script
################################################################################
# Description:
#   This script orchestrates the BDC (BioData Catalyst) data harmonization
#   pipeline, transforming raw study data into BDCHM (BioData Catalyst
#   Harmonized Model) format.
#
# Usage:
#   ./bdc-workflow.sh --schema <SCHEMA_NAME> --source <RAW_DATA_PATH> [OPTIONS]
#
# Required Parameters:
#   --schema      Name of the schema configuration (e.g., "FHS", "COPDGene")
#   --source      Path to the raw data source directory
#
# Optional Parameters:
#   --trans-spec  Alternate trans-spec source (OWNER/REPO[@REF][:PATH])
#   --workdir     Working directory for pipeline execution (default: /app)
#   --jobs        Number of parallel make jobs (default: 8)
#
# Examples:
#   ./bdc-workflow.sh --schema FHS --source /data/raw/fhs_study
#   ./bdc-workflow.sh --schema FHS --source /data/raw/fhs_study --workdir /custom/path
#   ./bdc-workflow.sh --schema FHS --source /data/raw/fhs_study --jobs 4
#   ./bdc-workflow.sh --schema FHS --source /data/raw/fhs_study \
#     --trans-spec RTIInternational/NHLBI-BDC-DMC-HV@main
#
# Environment:
#   - Designed to run within the dm-bip Docker container
#   - Expects /app as the default working directory
#   - Requires access to bdc-harmonized-variables and NHLBI-BDC-DMC-HM repos (cloned at /app/)
#   - Set BDC_PULL_LATEST=true to git-pull cloned repos at startup (for dev/testing)
#
# Output:
#   - Cleaned source data in ${HOME}/<source>_CleanedSource/
#   - Harmonized BDCHM data in ${HOME}/<source>_BDCHM/
################################################################################

# Exit immediately if a command exits with a non-zero status
# -e: exit on error, -u: exit on undefined variable, -o pipefail: catch pipe errors
set -euo pipefail

# Capture stderr to a log file while still passing it through to the original stderr
exec 2> >(tee -a "${HOME}/stderr_internal_copy.log" >&2)

#------------------------------------------------------------------------------
# Function: Display usage information
#------------------------------------------------------------------------------
usage() {
  cat << EOF
Usage: $0 --schema <SCHEMA_NAME> --source <RAW_DATA_PATH> [OPTIONS]

Required Parameters:
  --schema      Name of the schema configuration for the study
  --source      Path to the raw data source directory

Optional Parameters:
  --trans-spec  Alternate trans-spec source (OWNER/REPO[@REF][:PATH])
  --workdir     Working directory for pipeline execution (default: /app)
  --jobs        Number of parallel make jobs (default: 8)
  --profile     Enable map-step diagnostics (py-spy CPU profile + cgroup
                memory/OOM); see docs/map-diagnostics.md
  --accession   dbGaP accession (phs) — run identity / completion notification
  --version     Submission version — run identity / completion notification
  --consent     Consent code — completion notification
  --jira-key    JIRA issue key — correlation in the completion notification

Examples:
  $0 --schema FHS --source /data/raw/fhs_study
  $0 --schema FHS --source /data/raw/fhs_study \
     --trans-spec RTIInternational/NHLBI-BDC-DMC-HV@main
  $0 --schema FHS --source /data/raw/fhs_study --jobs 4

EOF
  exit "${1:-1}"
}

#------------------------------------------------------------------------------
# Initialize variables
#------------------------------------------------------------------------------
DM_SCHEMA_NAME=""
DM_RAW_SOURCE=""
TRANS_SPEC_SLUG=""
WORKING_DIR="/app"  # Default working directory
MAKE_JOBS=8         # Default parallel jobs
# Map-step diagnostics (py-spy CPU profile + cgroup memory/OOM); see
# docs/map-diagnostics.md. Off by default; set via --profile or the
# DM_MAP_PROFILE environment variable.
DM_MAP_PROFILE="${DM_MAP_PROFILE:-false}"

# Optional orchestration parameters supplied by the JIRA/DST trigger. Informational
# for now: they feed the run identity and the completion notification (notify.py).
DM_ACCESSION=""
DM_VERSION=""
DM_CONSENT=""
DM_JIRA_KEY=""

#------------------------------------------------------------------------------
# 1. Parse Named Parameters
#------------------------------------------------------------------------------
# Check if no arguments provided
if [[ $# -eq 0 ]]; then
  usage
fi

while [[ $# -gt 0 ]]; do
  case $1 in
    --schema)
      [[ -z "${2:-}" || "$2" == --* ]] && { echo "Error: --schema requires a value"; exit 1; }
      DM_SCHEMA_NAME="$2"
      shift 2
      ;;
    --source)
      [[ -z "${2:-}" || "$2" == --* ]] && { echo "Error: --source requires a value"; exit 1; }
      DM_RAW_SOURCE="$2"
      shift 2
      ;;
    --workdir)
      [[ -z "${2:-}" || "$2" == --* ]] && { echo "Error: --workdir requires a value"; exit 1; }
      WORKING_DIR="$2"
      shift 2
      ;;
    --trans-spec)
      [[ -z "${2:-}" || "$2" == --* ]] && { echo "Error: --trans-spec requires a value (OWNER/REPO[@REF][:PATH])"; exit 1; }
      TRANS_SPEC_SLUG="$2"
      shift 2
      ;;
    --accession)
      [[ -z "${2:-}" || "$2" == --* ]] && { echo "Error: --accession requires a value"; exit 1; }
      DM_ACCESSION="$2"
      shift 2
      ;;
    --version)
      [[ -z "${2:-}" || "$2" == --* ]] && { echo "Error: --version requires a value"; exit 1; }
      DM_VERSION="$2"
      shift 2
      ;;
    --consent)
      [[ -z "${2:-}" || "$2" == --* ]] && { echo "Error: --consent requires a value"; exit 1; }
      DM_CONSENT="$2"
      shift 2
      ;;
    --jira-key)
      [[ -z "${2:-}" || "$2" == --* ]] && { echo "Error: --jira-key requires a value"; exit 1; }
      DM_JIRA_KEY="$2"
      shift 2
      ;;
    --jobs)
      [[ -z "${2:-}" || "$2" == --* ]] && { echo "Error: --jobs requires a positive integer value"; exit 1; }
      if ! [[ "$2" =~ ^[1-9][0-9]*$ ]]; then
        echo "Error: --jobs value must be a positive integer (got '$2')"
        exit 1
      fi
      MAKE_JOBS="$2"
      shift 2
      ;;
    --profile)
      DM_MAP_PROFILE="true"
      shift
      ;;
    -h|--help)
      usage 0
      ;;
    *)
      echo "Error: Unknown parameter '$1'"
      echo "Use --help for usage information"
      exit 1
      ;;
  esac
done

#------------------------------------------------------------------------------
# 2. Required Parameter Validation
#------------------------------------------------------------------------------
if [[ -z "$DM_SCHEMA_NAME" ]]; then
  echo "ERROR: --schema is a required parameter and cannot be empty."
  echo "Use --help for usage information"
  exit 1
fi

if [[ -z "$DM_RAW_SOURCE" ]]; then
  echo "ERROR: --source is a required parameter and cannot be empty."
  echo "Use --help for usage information"
  exit 1
fi

# Validate working directory exists — must happen before any `uv run --directory`
# call below, so a bad --workdir surfaces this script's clearer error message
# rather than uv's.
if [[ ! -d "$WORKING_DIR" ]]; then
  echo "ERROR: Working directory does not exist: $WORKING_DIR"
  exit 1
fi

#------------------------------------------------------------------------------
# 2b. Resolve the Raw Source to a Local Directory (pluggable acquisition seam)
#------------------------------------------------------------------------------
# Downstream stages always consume a local directory. How that directory comes
# to exist depends on the source scheme (local dir / s3:// / drs://). Today only
# a local path (incl. a Seven Bridges volume presented as a local path) is
# supported; s3:// and drs:// are recognized and deferred. See resolve_source.py
# and docs/design/automated-harmonization-orchestration.md (§7, §8).
DM_RAW_SOURCE=$(uv run --directory "$WORKING_DIR" scripts/workflow/resolve_source.py --source "$DM_RAW_SOURCE") || exit 1

#------------------------------------------------------------------------------
# 3. Pull Repos and Resolve Trans-Spec
#------------------------------------------------------------------------------
TRANS_SPEC_REPO_DIR=""
TRANS_SPEC_EXPLICIT_PATH=""

if [[ "${BDC_PULL_LATEST:-false}" == "true" ]]; then
  echo "BDC_PULL_LATEST=true — checking network connectivity..."
  if timeout 10 curl -sf --max-time 5 https://github.com > /dev/null 2>&1; then
    NETWORK_AVAILABLE=true
    echo "  Network available — pulling latest from cloned repos..."
    # Always pull the target schema repo
    if [[ -d /app/NHLBI-BDC-DMC-HM/.git ]] && ! git -C /app/NHLBI-BDC-DMC-HM symbolic-ref -q HEAD > /dev/null; then
      # The image pins the target schema to a commit; there is no branch to pull.
      echo "  NHLBI-BDC-DMC-HM is pinned to $(git -C /app/NHLBI-BDC-DMC-HM rev-parse --short HEAD), not pulling"
    elif [[ -d /app/NHLBI-BDC-DMC-HM/.git ]]; then
      echo "  Updating NHLBI-BDC-DMC-HM..."
      if ! timeout 30 git -C /app/NHLBI-BDC-DMC-HM pull --ff-only 2>&1; then
        echo "  WARNING: Failed to pull NHLBI-BDC-DMC-HM, continuing with build-time version"
      fi
    fi
    # Pull the default trans-spec repo unless overridden by --trans-spec
    if [[ -z "$TRANS_SPEC_SLUG" ]] && [[ -d /app/bdc-harmonized-variables/.git ]]; then
      echo "  Updating bdc-harmonized-variables..."
      if ! timeout 30 git -C /app/bdc-harmonized-variables pull --ff-only 2>&1; then
        echo "  WARNING: Failed to pull bdc-harmonized-variables, continuing with build-time version"
      fi
    fi
    echo "✓ Repos updated"
  else
    NETWORK_AVAILABLE=false
    echo "  WARNING: No network access (github.com unreachable), using build-time versions"
  fi
fi

# Handle --trans-spec slug: clone alternate trans-spec repo (dev mode only)
if [[ -n "$TRANS_SPEC_SLUG" ]]; then
  if [[ "${BDC_PULL_LATEST:-false}" != "true" ]]; then
    echo "ERROR: --trans-spec is only supported when BDC_PULL_LATEST=true (dev mode)"
    exit 1
  fi
  if [[ "${NETWORK_AVAILABLE:-false}" != "true" ]]; then
    echo "ERROR: --trans-spec requires network access but github.com is unreachable"
    exit 1
  fi

  # Parse slug: OWNER/REPO[@REF][:PATH]
  slug_fields=$(uv run --directory "$WORKING_DIR" scripts/workflow/parse_trans_spec_slug.py "$TRANS_SPEC_SLUG") || exit 1
  IFS=$'\x1f' read -r TRANS_SPEC_OWNER_REPO TRANS_SPEC_REPO_NAME TRANS_SPEC_REF TRANS_SPEC_EXPLICIT_PATH <<< "$slug_fields"
  TRANS_SPEC_REPO_DIR="/app/${TRANS_SPEC_REPO_NAME}"

  echo "Trans-spec override: ${TRANS_SPEC_OWNER_REPO}"
  [[ -n "$TRANS_SPEC_REF" ]] && echo "  Ref: ${TRANS_SPEC_REF}"
  [[ -n "$TRANS_SPEC_EXPLICIT_PATH" ]] && echo "  Path: ${TRANS_SPEC_EXPLICIT_PATH}"

  # Clone or update the repo
  EXPECTED_URL="https://github.com/${TRANS_SPEC_OWNER_REPO}.git"
  if [[ -d "${TRANS_SPEC_REPO_DIR}/.git" ]]; then
    # Verify the existing clone points to the requested repo
    CURRENT_URL=$(git -C "$TRANS_SPEC_REPO_DIR" remote get-url origin 2>/dev/null || true)
    if [[ "$CURRENT_URL" != "$EXPECTED_URL" ]]; then
      echo "  Updating origin URL: ${CURRENT_URL} → ${EXPECTED_URL}"
      git -C "$TRANS_SPEC_REPO_DIR" remote set-url origin "$EXPECTED_URL"
    fi
    echo "  Repo already present at ${TRANS_SPEC_REPO_DIR}, fetching..."
    timeout 30 git -C "$TRANS_SPEC_REPO_DIR" fetch origin 2>&1
  else
    echo "  Cloning ${TRANS_SPEC_OWNER_REPO}..."
    timeout 60 git clone "$EXPECTED_URL" "$TRANS_SPEC_REPO_DIR" 2>&1
  fi

  # Checkout the requested ref (or pull default branch)
  if [[ -n "$TRANS_SPEC_REF" ]]; then
    echo "  Checking out ${TRANS_SPEC_REF}..."
    git -C "$TRANS_SPEC_REPO_DIR" checkout "$TRANS_SPEC_REF" 2>&1 \
      || git -C "$TRANS_SPEC_REPO_DIR" checkout "origin/${TRANS_SPEC_REF}" 2>&1
  else
    git -C "$TRANS_SPEC_REPO_DIR" pull --ff-only 2>&1 || true
  fi

  echo "✓ Trans-spec repo ready: ${TRANS_SPEC_REPO_DIR} ($(git -C "$TRANS_SPEC_REPO_DIR" rev-parse --short HEAD))"
fi

#------------------------------------------------------------------------------
# 4. Configuration and Path Setup
#------------------------------------------------------------------------------
echo "================================================================"
echo "BDC Data Harmonization Workflow"
echo "================================================================"
echo "Schema:       $DM_SCHEMA_NAME"
echo "Raw Source:   $DM_RAW_SOURCE"
echo "Working Dir:  $WORKING_DIR"
echo "Parallel Jobs: $MAKE_JOBS"
echo "================================================================"

# Extract the base name from the raw source path
RAW_DIR_NAME=$(basename "$DM_RAW_SOURCE")
OUTPUT_NAME="${RAW_DIR_NAME}_BDCHM"

# Define the top-level processed output directory (created before the pipeline runs)
PROCESSED_DATETIME=$(date +"%Y%m%d_%H%M%S")
PROCESSED_DIR="${HOME}/DMC_${RAW_DIR_NAME}_${DM_SCHEMA_NAME}_Processed_${PROCESSED_DATETIME}"

# Define output directories inside the processed directory
DM_OUTPUT_DIR="${PROCESSED_DIR}/${OUTPUT_NAME}"
DM_INPUT_DIR="${PROCESSED_DIR}/${RAW_DIR_NAME}_CleanedSource"

#------------------------------------------------------------------------------
# 4b. Completion Notification Hook
#------------------------------------------------------------------------------
# Report the run outcome (SUCCESS/FAILURE) so it can be surfaced to users
# (Freshdesk -> DST) and the JIRA lifecycle issue advanced. Stage 0 logs the
# notification; Stage 2 delivers it to Freshdesk. See notify.py and design doc §9a.
#
# Installed here — right after PROCESSED_DIR is known — so failures in the
# remaining setup (e.g. trans-spec resolution) and the pipeline itself are
# reported. An EXIT trap (not ERR) is used so explicit `exit` paths are covered
# too; it fires once, at the true end, and decides SUCCESS vs FAILURE by exit code.
notify() {
  uv run --directory "$WORKING_DIR" scripts/workflow/notify.py \
    --status "$1" \
    --schema "$DM_SCHEMA_NAME" \
    --accession "$DM_ACCESSION" \
    --version "$DM_VERSION" \
    --consent "$DM_CONSENT" \
    --jira-key "$DM_JIRA_KEY" \
    --output "$PROCESSED_DIR" \
    || echo "WARNING: completion notification failed" >&2
}
notify_on_exit() {
  local rc=$?
  trap - EXIT  # fire once
  if [[ $rc -eq 0 ]]; then notify SUCCESS; else notify FAILURE; fi
}
trap notify_on_exit EXIT

# Define paths to external dependencies (within container)
# When an orchestrator (bdc-cohort-workflow.sh, Parallel Multi-Consent Execution)
# has already resolved and staged the trans-spec directory, use it directly and
# skip resolution entirely -- concurrent workers must not run git or the resolver.
# See linkml/dm-bip#350.
if [[ -n "${DM_TRANS_SPEC_DIR_PREBUILT:-}" ]]; then
  DM_TRANS_SPEC_DIR="$DM_TRANS_SPEC_DIR_PREBUILT"
  if [[ ! -d "$DM_TRANS_SPEC_DIR" ]]; then
    echo "ERROR: DM_TRANS_SPEC_DIR_PREBUILT points at non-existent dir: $DM_TRANS_SPEC_DIR"
    exit 1
  fi
  echo "  Trans-spec version:   ${DM_TRANS_SPEC_DIR} (pre-built)"
else
  # Resolve trans-spec directory: use slug-cloned repo if --trans-spec was given,
  # otherwise fall back to the build-time clone of bdc-harmonized-variables.
  RESOLVER_REPO_DIR="${TRANS_SPEC_REPO_DIR:-/app/bdc-harmonized-variables}"
  RESOLVER_ARGS=(--repo-dir "$RESOLVER_REPO_DIR" --schema-name "$DM_SCHEMA_NAME")
  if [[ -n "${TRANS_SPEC_EXPLICIT_PATH:-}" ]]; then
    RESOLVER_ARGS+=(--explicit-path "$TRANS_SPEC_EXPLICIT_PATH")
  fi
  DM_TRANS_SPEC_DIR=$(uv run --directory "$WORKING_DIR" scripts/workflow/resolve_trans_spec_dir.py "${RESOLVER_ARGS[@]}") || exit 1
  echo "  Trans-spec version:   ${DM_TRANS_SPEC_DIR}"
fi
DM_MAP_TARGET_SCHEMA="/app/NHLBI-BDC-DMC-HM/src/bdchm/schema/bdchm.yaml"

echo ""
echo "Configuration:"
echo "  Processed Directory:  $PROCESSED_DIR"
echo "  Input Directory:      $DM_INPUT_DIR"
echo "  Output Directory:     $DM_OUTPUT_DIR"
echo "  Transform Spec Dir:   $DM_TRANS_SPEC_DIR"
echo "  Target Schema:        $DM_MAP_TARGET_SCHEMA"
echo "================================================================"

# Validate that required external paths exist
if [[ ! -d "$DM_TRANS_SPEC_DIR" ]]; then
  echo "WARNING: Transform spec directory not found: $DM_TRANS_SPEC_DIR"
  echo "         Pipeline may fail if transformation specs are required."
fi

if [[ ! -f "$DM_MAP_TARGET_SCHEMA" ]]; then
  echo "WARNING: Target schema file not found: $DM_MAP_TARGET_SCHEMA"
  echo "         Pipeline may fail during mapping validation."
fi

#------------------------------------------------------------------------------
# 5. Create Workspace Directories
#------------------------------------------------------------------------------
echo ""
echo "Creating workspace directories..."
mkdir -p "$PROCESSED_DIR"
mkdir -p "$DM_OUTPUT_DIR"
mkdir -p "$DM_INPUT_DIR"
echo "✓ Workspace directories created"

#------------------------------------------------------------------------------
# 6. Execute Data Harmonization Pipeline
#------------------------------------------------------------------------------
echo ""
echo "Starting data harmonization pipeline..."
echo "================================================================"

# Run make pipeline with all necessary parameters
# -C flag changes to the specified working directory before executing make
# -j allows up to $MAKE_JOBS parallel validation processes
# BDC_PULL_LATEST=true means dev mode: pull latest specs from default branches
# and run mapping in non-strict mode so all errors are logged in one pass.
# In prod (BDC_PULL_LATEST=false/unset), strict mode is the default — mapping
# fails on the first error. (TODO: rename BDC_PULL_LATEST to BDC_DEV_MODE)
# Output validation follows the same rule: dev runs report every finding and
# finish, prod runs fail when mapped output does not conform to the target schema.
DM_MAP_STRICT_ARG=""
DM_VALIDATE_OUTPUT_STRICT_ARG=""
if [ "${BDC_PULL_LATEST:-false}" = "true" ]; then
  DM_MAP_STRICT_ARG="DM_MAP_STRICT=false"
  DM_VALIDATE_OUTPUT_STRICT_ARG="DM_VALIDATE_OUTPUT_STRICT=false"
fi

# tsv is required by the hv_dataqc fan-in step, which reads mapped output by
# filename (Demography.tsv, Visit.tsv, ... -- see hv_dataqc/extract_harmonized).
# Overridable rather than hard-coded: DM_MAP_OUTPUT_TYPE is a space-separated
# list whose first value is the primary format. Do not drop tsv from the list.
#
# jsonl is emitted alongside it because output validation needs structured
# records and skips every entity when tsv is the only format.
DM_MAP_OUTPUT_TYPE="${DM_MAP_OUTPUT_TYPE:-tsv jsonl}"

make -j "$MAKE_JOBS" pipeline \
  -C "$WORKING_DIR" \
  DM_SCHEMA_NAME="$DM_SCHEMA_NAME" \
  DM_RAW_SOURCE="$DM_RAW_SOURCE" \
  DM_OUTPUT_DIR="$DM_OUTPUT_DIR" \
  DM_INPUT_DIR="$DM_INPUT_DIR" \
  DM_TRANS_SPEC_DIR="$DM_TRANS_SPEC_DIR" \
  DM_MAP_TARGET_SCHEMA="$DM_MAP_TARGET_SCHEMA" \
  DM_MAP_OUTPUT_TYPE="$DM_MAP_OUTPUT_TYPE" \
  DM_REPO_MANIFEST="/app/repo-manifest.yaml" \
  DM_MAP_PROFILE="$DM_MAP_PROFILE" \
  $DM_MAP_STRICT_ARG \
  $DM_VALIDATE_OUTPUT_STRICT_ARG

#------------------------------------------------------------------------------
# 7. Pipeline Completion
#------------------------------------------------------------------------------
echo ""
echo "================================================================"
echo "✓ Pipeline completed successfully!"
echo "================================================================"
echo "Output Location: $PROCESSED_DIR"
echo "================================================================"

#------------------------------------------------------------------------------
# 8. Copy Log Files and Build Artifacts to Processed Directory
#    NOTE: Must remain last — any echoes after this won't appear in the log.
#    Best-effort: a copy failure here must not flip a successful run to FAILURE
#    (the EXIT trap reports SUCCESS only if the run exits 0).
#------------------------------------------------------------------------------
cp -R -- "$DM_TRANS_SPEC_DIR" "$PROCESSED_DIR/" \
  || echo "WARNING: failed to copy trans-spec directory" >&2
cp /Dockerfile.archived "$PROCESSED_DIR/" || echo "WARNING: failed to copy archived Dockerfile" >&2
find "${HOME}" -maxdepth 1 -name "*.log" -exec cp {} "$PROCESSED_DIR/" \; \
  || echo "WARNING: failed to copy one or more log files" >&2
