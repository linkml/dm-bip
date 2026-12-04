FROM python:3.12-slim

ENV DEBIAN_FRONTEND=noninteractive

# System dependencies
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        build-essential \
        git \
        curl \
        parallel \
    && rm -rf /var/lib/apt/lists/*

# Install uv from official Docker image, pinned for stability
COPY --from=ghcr.io/astral-sh/uv:0.9.22 /uv /uvx /usr/local/bin/

ENV PATH="/root/.local/bin:$PATH"

WORKDIR /app


# Copy dependency files and source package for layer caching
COPY pyproject.toml uv.lock README.md ./
COPY src/ src/

# Install dependencies using uv
RUN uv sync --frozen

# Copy the rest (scripts, tests, configs, etc.)
COPY . ./

# Ensure all workflow scripts are executable.
RUN chmod +x scripts/workflow/*.sh

# Archive the Dockerfile used to build this image at a known root-level path
COPY Dockerfile /Dockerfile.archived

# Build metadata — set by CI or manual builds
ARG DM_BIP_VERSION=unknown
ARG DM_BIP_GIT_REF=unknown
ARG DM_BIP_BUILD_DATE=unknown

ENV DM_BIP_VERSION=${DM_BIP_VERSION}
ENV DM_BIP_GIT_REF=${DM_BIP_GIT_REF}
ENV DM_BIP_BUILD_DATE=${DM_BIP_BUILD_DATE}

LABEL org.opencontainers.image.version=${DM_BIP_VERSION}
LABEL org.opencontainers.image.revision=${DM_BIP_GIT_REF}
LABEL org.opencontainers.image.created=${DM_BIP_BUILD_DATE}
LABEL org.opencontainers.image.source=https://github.com/linkml/dm-bip

# Clone external repos (shallow, single layer)
# When BDC_PULL_LATEST=true (dev builds), clone default branches so git pull works at runtime.
# When false (release builds), pin to specific tags for reproducibility.
#
# NHLBI-BDC-DMC-HV-dataqc holds the hv_dataqc/ Python code invoked by the
# Parallel Multi-Consent Execution Mode fan-in step
# (scripts/workflow/hv-dataqc-cohort.sh). It is separate from any HV clone
# bdc-workflow.sh may create at runtime via --trans-spec so that:
#   - hv_dataqc code can be pinned to a different branch than the YAMLs
#   - the cohort workflow's hv-dataqc step never contends on a working-tree
#     lock with the per-consent workers
# --depth 1 is sufficient — runtime `git fetch --depth 1 origin <branch>` +
# `git checkout <branch>` only needs the tip commit, no shared history.
ARG BDC_PULL_LATEST=false
ENV BDC_PULL_LATEST=${BDC_PULL_LATEST}
# TEMPORARY: the target schema is pinned to a commit on NHLBI-BDC-DMC-HM#286 (nested
# questionnaire answers, has_questionnaire) on every tier, because no release has it
# yet. Move this back to `--branch <tag>` for release builds, and to the default
# branch for dev builds, once a tag newer than v1.5.0 includes that change.
ARG BDCHM_COMMIT=9eda49804d9296959634e25e5402ee70daa447fd
RUN git init -q NHLBI-BDC-DMC-HM && \
    git -C NHLBI-BDC-DMC-HM remote add origin https://github.com/RTIInternational/NHLBI-BDC-DMC-HM.git && \
    git -C NHLBI-BDC-DMC-HM fetch -q --depth 1 origin ${BDCHM_COMMIT} && \
    git -C NHLBI-BDC-DMC-HM checkout -q FETCH_HEAD
RUN if [ "$BDC_PULL_LATEST" = "true" ]; then \
      git clone --depth 1 https://github.com/amc-corey-cox/bdc-harmonized-variables.git && \
      git clone --depth 1 https://github.com/RTIInternational/NHLBI-BDC-DMC-HV.git NHLBI-BDC-DMC-HV-dataqc; \
    else \
      git clone --depth 1 --branch 2026.03-2 https://github.com/amc-corey-cox/bdc-harmonized-variables.git && \
      git clone --depth 1 --branch main https://github.com/RTIInternational/NHLBI-BDC-DMC-HV.git NHLBI-BDC-DMC-HV-dataqc; \
    fi

# Capture git metadata for cloned repos so Python never needs to shell out to git
RUN for repo in NHLBI-BDC-DMC-HM bdc-harmonized-variables NHLBI-BDC-DMC-HV-dataqc; do \
      echo "${repo}:"; \
      echo "  commit: $(git -C ${repo} rev-parse HEAD)"; \
      echo "  ref: $(git -C ${repo} describe --tags --always)"; \
    done > /app/repo-manifest.yaml

CMD ["uv", "run", "dm-bip", "run"]
