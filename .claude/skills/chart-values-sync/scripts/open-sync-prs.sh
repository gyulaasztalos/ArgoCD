#!/usr/bin/env bash
#
# Opens, updates or closes one pull request per values.yaml sync that
# `cvs.py sync --out PLAN_DIR` planned. Run by .github/workflows/values-sync.yml.
#
#   open-sync-prs.sh PLAN_DIR
#
# Needs git, yq and gh (GH_TOKEN with contents and pull-requests write), and a
# clone whose `origin` it may push to. It only ever pushes values-sync/* branches.
# BOT_NAME and BOT_EMAIL are the identity behind GH_TOKEN: commits by anybody else on
# a sync branch are left alone.

set -euo pipefail

PLAN_DIR="${1:?usage: open-sync-prs.sh PLAN_DIR}"
BASE_BRANCH="${BASE_BRANCH:-main}"
BRANCH_PREFIX="values-sync"
BOT_NAME="${BOT_NAME:?the git user name of the bot}"
BOT_EMAIL="${BOT_EMAIL:?the git e-mail of the bot}"

BODY_FILE="$(mktemp)"
trap 'rm -f "${BODY_FILE}"' EXIT

# One value of the plan being handled
function plan_field {
    yq -r ".${1}" "${PLAN_FILE}"
}

# Number of the open pull request of a branch, empty when there is none
function open_pr_number {
    gh pr list --head "${1}" --base "${BASE_BRANCH}" --state open --json number --jq '.[0].number // empty'
}

# True when a pull request with this title was closed without merging: the owner said no
function was_declined {
    local DECLINED_TITLES
    DECLINED_TITLES="$(gh pr list --head "${1}" --base "${BASE_BRANCH}" --state closed \
        --json title,mergedAt --jq '.[] | select(.mergedAt == null) | .title')" || return 2
    grep -Fxq -- "${2}" <<< "${DECLINED_TITLES}"
}

# Commit of a branch on the remote, empty when the branch doesn't exist
function remote_commit {
    git ls-remote --heads origin "refs/heads/${1}" | cut -f1
}

# True when somebody else committed to the sync branch: those edits must survive
function has_foreign_commits {
    local AUTHORS
    AUTHORS="$(git log --format='%ae' "origin/${BASE_BRANCH}..${1}")" || return 2
    grep -Fxvq -- "${BOT_EMAIL}" <<< "${AUTHORS}"
}

# The values file matches the chart again: a pull request left open has no purpose
function close_obsolete_pr {
    local BRANCH="${1}"
    local PR_NUMBER
    PR_NUMBER="$(open_pr_number "${BRANCH}")" || return 1
    if [ -z "${PR_NUMBER}" ]
    then
        return 0
    fi
    gh pr close "${PR_NUMBER}" --comment "The values file already matches the chart on ${BASE_BRANCH}." || return 1
    echo "${BRANCH}: closed pull request ${PR_NUMBER}, nothing left to sync"
}

# Commit the planned file on top of the base branch, push it, open or refresh the pull request
function publish {
    local BRANCH="${1}"
    local TITLE VALUES_PATH STATUS MERGED_FILE REMOTE_COMMIT PR_NUMBER
    TITLE="$(plan_field title)" || return 1
    VALUES_PATH="$(plan_field values_path)" || return 1
    STATUS="$(plan_field status)" || return 1
    MERGED_FILE="${PLAN_FILE%.json}.yaml"
    plan_field body > "${BODY_FILE}" || return 1

    PR_NUMBER="$(open_pr_number "${BRANCH}")" || return 1
    if [ -z "${PR_NUMBER}" ]
    then
        local DECLINED=0
        was_declined "${BRANCH}" "${TITLE}" || DECLINED="${?}"
        if [ "${DECLINED}" -eq 0 ]
        then
            echo "${BRANCH}: skipped, this sync was closed without merging before"
            return 0
        elif [ "${DECLINED}" -ne 1 ]
        then
            return 1
        fi
    fi

    REMOTE_COMMIT="$(remote_commit "${BRANCH}")" || return 1
    if [ -n "${REMOTE_COMMIT}" ]
    then
        git fetch --quiet origin "${REMOTE_COMMIT}" || return 1

        local FOREIGN=0
        has_foreign_commits "${REMOTE_COMMIT}" || FOREIGN="${?}"
        if [ "${FOREIGN}" -eq 0 ]
        then
            echo "::warning::${BRANCH} has commits by somebody else, left alone. Merge or close its pull request first."
            return 0
        elif [ "${FOREIGN}" -ne 1 ]
        then
            return 1
        fi

        # A new push would only restart the checks, so leave an identical proposal alone
        if [ -n "${PR_NUMBER}" ] && git show "${REMOTE_COMMIT}:${VALUES_PATH}" | cmp -s - "${MERGED_FILE}"
        then
            echo "${BRANCH}: pull request ${PR_NUMBER} is up to date"
            return 0
        fi
    fi

    git switch --quiet --force-create "${BRANCH}" "origin/${BASE_BRANCH}" || return 1
    cp "${MERGED_FILE}" "${VALUES_PATH}" || return 1
    git add -- "${VALUES_PATH}" || return 1
    git -c user.name="${BOT_NAME}" -c user.email="${BOT_EMAIL}" commit --quiet --message "${TITLE}" || return 1
    # Overwrites the branch only if it is still at the commit checked above
    git push --quiet --force-with-lease="refs/heads/${BRANCH}:${REMOTE_COMMIT}" \
        origin "HEAD:refs/heads/${BRANCH}" || return 1

    if [ -n "${PR_NUMBER}" ]
    then
        gh api --silent --method PATCH "repos/{owner}/{repo}/pulls/${PR_NUMBER}" \
            --raw-field title="${TITLE}" --field body=@"${BODY_FILE}" || return 1
        echo "${BRANCH}: updated pull request ${PR_NUMBER}"
        return 0
    fi

    # A draft can't be merged by accident
    local DRAFT_FLAG=()
    if [ "${STATUS}" = "attention" ]
    then
        DRAFT_FLAG=(--draft)
    fi
    gh pr create --head "${BRANCH}" --base "${BASE_BRANCH}" --title "${TITLE}" \
        --body-file "${BODY_FILE}" ${DRAFT_FLAG[@]+"${DRAFT_FLAG[@]}"} || return 1
}

FAILED=()
for PLAN_FILE in "${PLAN_DIR}"/*.json
do
    if [ ! -e "${PLAN_FILE}" ]
    then
        echo "No plans in ${PLAN_DIR}"
        break
    fi

    SYNC_BRANCH="${BRANCH_PREFIX}/$(plan_field app)-$(plan_field chart)"
    ACTION="publish"
    if [ "$(plan_field status)" = "in-sync" ]
    then
        ACTION="close_obsolete_pr"
    fi

    # One failing pull request must not keep the others from opening
    if ! "${ACTION}" "${SYNC_BRANCH}"
    then
        echo "::error::${SYNC_BRANCH}: ${ACTION} failed"
        FAILED+=("${SYNC_BRANCH}")
    fi
done

if [ "${#FAILED[@]}" -gt 0 ]
then
    exit 1
fi
