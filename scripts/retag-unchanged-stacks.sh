#!/usr/bin/env bash
# Advance deploy tags to origin/main when cdk diff reports no changes.
#
# Usage:
#   scripts/retag-unchanged-stacks.sh
#   scripts/retag-unchanged-stacks.sh --dry-run
#   scripts/retag-unchanged-stacks.sh --push
#
# CDK_BIN / GIT_BIN override the cdk and git invocations. Tests use these.
set -euo pipefail

dry_run=0
do_push=0

usage() {
  cat <<'EOF'
Usage: retag-unchanged-stacks.sh [--dry-run] [--push]

Requires HEAD to be origin/main. For each CDK stack, runs cdk diff.
If every stack for a deploy tag is unchanged, moves that tag to HEAD.

  --dry-run   Print actions only; do not update tags
  --push      Force-push moved tags to origin (triggers Bitbucket tag pipelines)
EOF
}

die() {
  echo "error: $*" >&2
  exit 1
}

cdk_cmd() {
  if [[ -n "${CDK_BIN:-}" ]]; then
    "$CDK_BIN" "$@"
  else
    uv run cdk "$@"
  fi
}

git_cmd() {
  if [[ -n "${GIT_BIN:-}" ]]; then
    "$GIT_BIN" "$@"
  else
    git "$@"
  fi
}

tag_for_stack() {
  case "$1" in
    dev/*) echo "dev" ;;
    qa/*) echo "qa" ;;
    staging/*) echo "staging" ;;
    prod/*) echo "prod" ;;
    middleware/*) echo "middleware" ;;
    InfrastructureStack) echo "infra" ;;
    IdentityAccessStack) echo "identity" ;;
    AlexDesktopUserStack) echo "alex_desktop_user" ;;
    ApplyPromptStack) echo "apply_prompt" ;;
    NetworkingStack) echo "network" ;;
    RegionalInfrastructure-779846793683-us-east-1) echo "maven-us-east-1" ;;
    DefaultVpc-779846793683-us-east-1) echo "default-vpc-779846793683-UE1" ;;
    OrgInfraManagement) echo "org_security" ;;
    OrgInfraSecurity-us-east-1) echo "org_security" ;;
    *) return 1 ;;
  esac
}

list_contains() {
  local needle="$1"
  local haystack="$2"
  printf '%s\n' "$haystack" | grep -Fxq -- "$needle"
}

unique_lines() {
  printf '%s\n' "$1" | sed '/^$/d' | sort -u
}

# cdk ls prints "id (stackName)" when the construct path and CloudFormation
# name differ (Stage stacks). cdk diff accepts the id, not the display name.
normalize_stack_id() {
  printf '%s\n' "${1%% (*}"
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --dry-run) dry_run=1 ;;
      --push) do_push=1 ;;
      -h | --help)
        usage
        exit 0
        ;;
      *)
        usage >&2
        die "unknown argument: $1"
        ;;
    esac
    shift
  done
}

require_clean_main_head() {
  if [[ -n "$(git_cmd status --porcelain)" ]]; then
    die "working tree is not clean; commit or stash before retagging"
  fi

  echo "Fetching origin/main and tags..."
  git_cmd fetch origin main
  # Existing local tags may already have been moved; refresh them from origin
  # so "already at HEAD" means the published tag, not a leftover local move.
  git_cmd fetch origin --force --tags

  head="$(git_cmd rev-parse HEAD)"
  main="$(git_cmd rev-parse refs/remotes/origin/main)"

  if [[ "$head" != "$main" ]]; then
    echo "error: HEAD is not the tip of origin/main" >&2
    echo "  HEAD:        ${head}" >&2
    echo "  origin/main: ${main}" >&2
    exit 1
  fi

  echo "HEAD matches origin/main (${head})"
}

list_app_stacks() {
  echo "Listing stacks..."
  stacks=""
  while IFS= read -r stack; do
    [[ -z "$stack" ]] && continue
    stack="$(normalize_stack_id "$stack")"
    [[ -z "$stack" ]] && continue
    stacks="${stacks}${stack}"$'\n'
  done < <(cdk_cmd ls)

  if [[ -z "$(unique_lines "$stacks")" ]]; then
    die "cdk ls returned no stacks"
  fi

  unmapped_stacks=""
  mapped=""
  while IFS= read -r stack; do
    [[ -z "$stack" ]] && continue
    if tag_for_stack "$stack" >/dev/null; then
      mapped="${mapped}${stack}"$'\n'
    else
      unmapped_stacks="${unmapped_stacks}${stack}"$'\n'
    fi
  done < <(printf '%s' "$stacks")

  if [[ -n "$(unique_lines "$unmapped_stacks")" ]]; then
    echo "warning: stacks with no deploy tag in bitbucket-pipelines.yml (skipped):" >&2
    unique_lines "$unmapped_stacks" >&2
  fi

  stacks="$mapped"
}

classify_stack_diff() {
  local stack="$1"
  local diff_log="$2"
  local diff_status="$3"

  if grep -Fq "There were no differences" "$diff_log" && [[ "$diff_status" -eq 0 ]]; then
    echo "unchanged"
    return 0
  fi
  if [[ "$diff_status" -ne 0 ]] && grep -Eq '\[(\+|~|-)\]|IAM Statement Changes|Security Group Changes|Parameters|Outputs|Resources' "$diff_log"; then
    echo "changed"
    return 0
  fi
  echo "error"
}

diff_listed_stacks() {
  changed_stacks=""
  error_stacks=""
  unchanged_stacks=""

  while IFS= read -r stack; do
    [[ -z "$stack" ]] && continue
    local tag
    tag="$(tag_for_stack "$stack")"
    echo
    echo "=== cdk diff ${stack}  (tag: ${tag}) ==="

    local diff_log
    diff_log="$(mktemp)"
    set +e
    cdk_cmd diff --fail "$stack" >"$diff_log" 2>&1
    local diff_status=$?
    set -e
    cat "$diff_log"

    local classification
    classification="$(classify_stack_diff "$stack" "$diff_log" "$diff_status")"
    rm -f "$diff_log"

    case "$classification" in
      unchanged)
        echo "-> unchanged"
        unchanged_stacks="${unchanged_stacks}${stack}"$'\n'
        ;;
      changed)
        echo "-> would introduce changes"
        changed_stacks="${changed_stacks}${stack}"$'\n'
        ;;
      *)
        echo "-> diff failed (not treating as unchanged)"
        error_stacks="${error_stacks}${stack}"$'\n'
        ;;
    esac
  done < <(printf '%s' "$stacks")

  if [[ -n "$(unique_lines "$error_stacks")" ]]; then
    echo
    echo "error: cdk diff failed for:" >&2
    unique_lines "$error_stacks" >&2
    echo "No tags were updated." >&2
    exit 1
  fi
}

collect_deploy_tags() {
  all_tags=""
  while IFS= read -r stack; do
    [[ -z "$stack" ]] && continue
    all_tags="${all_tags}$(tag_for_stack "$stack")"$'\n'
  done < <(printf '%s' "$stacks")
}

advance_unchanged_tags() {
  advanced_tags=""
  already_current_tags=""
  held_tags=""
  push_tags=""

  local tag
  while IFS= read -r tag; do
    [[ -z "$tag" ]] && continue

    local tag_changed=""
    local stack
    while IFS= read -r stack; do
      [[ -z "$stack" ]] && continue
      [[ "$(tag_for_stack "$stack")" == "$tag" ]] || continue
      if list_contains "$stack" "$changed_stacks"; then
        tag_changed="${tag_changed}${stack}"$'\n'
      fi
    done < <(printf '%s' "$stacks")

    if [[ -n "$(unique_lines "$tag_changed")" ]]; then
      held_tags="${held_tags}${tag}"$'\n'
      continue
    fi

    local current=""
    if git_cmd rev-parse -q --verify "refs/tags/${tag}" >/dev/null; then
      current="$(git_cmd rev-parse "refs/tags/${tag}")"
    fi

    if [[ "$current" == "$head" ]]; then
      already_current_tags="${already_current_tags}${tag}"$'\n'
      continue
    fi

    local previous="${current:-<missing>}"
    if [[ "$dry_run" -eq 1 ]]; then
      echo "dry-run: would move tag ${tag} ${previous} -> ${head}"
    else
      git_cmd tag -f "$tag" "$head"
      echo "moved tag ${tag} ${previous} -> ${head}"
    fi
    advanced_tags="${advanced_tags}${tag}"$'\n'
    push_tags="${push_tags}${tag}"$'\n'
  done < <(unique_lines "$all_tags")
}

push_advanced_tags() {
  [[ "$do_push" -eq 1 && "$dry_run" -eq 0 ]] || return 0
  local tag
  while IFS= read -r tag; do
    [[ -z "$tag" ]] && continue
    echo "force-pushing tag ${tag} (this starts the Bitbucket ${tag} pipeline)"
    git_cmd push --force origin "refs/tags/${tag}"
  done < <(unique_lines "$push_tags")
}

print_summary() {
  echo
  echo "======== summary ========"
  echo "HEAD ${head} (origin/main)"
  echo

  if [[ -n "$(unique_lines "${unmapped_stacks:-}")" ]]; then
    echo "Stacks with no deploy tag (skipped):"
    unique_lines "$unmapped_stacks" | sed 's/^/  /'
    echo
  fi

  if [[ -n "$(unique_lines "$advanced_tags")" ]]; then
    echo "Tags advanced to HEAD:"
    unique_lines "$advanced_tags" | sed 's/^/  /'
  else
    echo "Tags advanced to HEAD: (none)"
  fi
  echo

  if [[ -n "$(unique_lines "$already_current_tags")" ]]; then
    echo "Tags already at HEAD:"
    unique_lines "$already_current_tags" | sed 's/^/  /'
    echo
  fi

  if [[ -n "$(unique_lines "$held_tags")" ]]; then
    echo "Tags left in place (stack would change):"
    local tag
    while IFS= read -r tag; do
      [[ -z "$tag" ]] && continue
      echo "  ${tag}:"
      local stack
      while IFS= read -r stack; do
        [[ -z "$stack" ]] && continue
        [[ "$(tag_for_stack "$stack")" == "$tag" ]] || continue
        list_contains "$stack" "$changed_stacks" || continue
        echo "    ${stack}"
      done < <(printf '%s' "$stacks")
    done < <(unique_lines "$held_tags")
    echo
  fi

  echo "Stacks that would introduce a change:"
  if [[ -z "$(unique_lines "$changed_stacks")" ]]; then
    echo "  (none)"
  else
    local stack
    while IFS= read -r stack; do
      [[ -z "$stack" ]] && continue
      echo "  ${stack}  [$(tag_for_stack "$stack")]"
    done < <(unique_lines "$changed_stacks")
  fi

  if [[ "$do_push" -eq 0 && -n "$(unique_lines "$push_tags")" ]]; then
    echo
    echo "Local tags only. To publish (triggers Bitbucket deploys):"
    local tag
    while IFS= read -r tag; do
      [[ -z "$tag" ]] && continue
      echo "  git push --force origin refs/tags/${tag}"
    done < <(unique_lines "$push_tags")
  fi
}

main() {
  parse_args "$@"
  cd "$(git_cmd rev-parse --show-toplevel)"
  require_clean_main_head
  list_app_stacks
  diff_listed_stacks
  collect_deploy_tags
  advance_unchanged_tags
  push_advanced_tags
  print_summary
  if [[ -n "$(unique_lines "$changed_stacks")" ]]; then
    exit 2
  fi
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  main "$@"
fi
