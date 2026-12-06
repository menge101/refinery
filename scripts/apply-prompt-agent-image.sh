#!/bin/sh
# Build, verify, and push the apply-prompt AgentCore image (linux/arm64).
#
# ECR apply-prompt-agent uses immutable tags. docker push of a BuildKit /
# containerd image often PUTs an OCI index and then a second manifest to the
# same tag, which ECR rejects with 400. This script loads a local image for
# architecture checks, then pushes one Docker schema 2 manifest (gzip, no
# attestations, oci-mediatypes=false).
#
# Usage:
#   AWS_PROFILE=nate-admin-development scripts/apply-prompt-agent-image.sh
#   scripts/apply-prompt-agent-image.sh --no-push
#   scripts/apply-prompt-agent-image.sh --tag 20261203121500
#
# DOCKER_BIN / AWS_BIN override docker and aws. Tests use these.
set -eu

DOCKER_BIN="${DOCKER_BIN:-docker}"
AWS_BIN="${AWS_BIN:-aws}"
REGION_DEFAULT="us-east-1"
REPOSITORY="apply-prompt-agent"
PLATFORM="linux/arm64"
LOCAL_TAG="apply-prompt-agent:pytest"
EXPECTED_UNAME="aarch64"

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
root=$(CDPATH= cd -- "$script_dir/.." && pwd)
image_dir="$root/infrastructure/apply_prompt_runtime"
lib_dir="$root/lib"

tag=""
region="$REGION_DEFAULT"
account=""
push=1

usage() {
  cat <<'EOF'
Build, verify linux/arm64, and push the apply-prompt AgentCore image.

Usage:
  apply-prompt-agent-image.sh [--tag TAG] [--no-push] [--region REGION] [--account ACCOUNT]

  --tag TAG        Unique ECR tag (not latest). Defaults to YYYYMMDDHHMMSS.
  --no-push        Build and check architecture only
  --region REGION  Defaults to us-east-1
  --account ID     Defaults to sts get-caller-identity
  -h, --help       Show this help

DOCKER_BIN and AWS_BIN override docker and aws.
EOF
}

die() {
  echo "error: $*" >&2
  exit 1
}

require_exe() {
  name=$1
  bin=$2
  case $bin in
    /*)
      if [ ! -x "$bin" ]; then
        die "$name is not executable: $bin"
      fi
      ;;
    *)
      if ! command -v "$bin" >/dev/null 2>&1; then
        die "$name not found on PATH: $bin"
      fi
      ;;
  esac
}

require_arm64() {
  text=$1
  body=$(printf '%s' "$text" | tr '[:upper:]' '[:lower:]')
  case "$body" in
    *linux/amd64* | amd64 | x86_64)
      die "image architecture is not linux/arm64: $text"
      ;;
    *linux/arm64* | arm64 | */arm64)
      return 0
      ;;
  esac
  die "image architecture is not linux/arm64: $text"
}

# Single Docker/OCI image manifests do not print Platform. A manifest list
# does; reject amd64 there. Local inspect + uname already verified aarch64.
require_pushed_manifest() {
  text=$1
  body=$(printf '%s' "$text" | tr '[:upper:]' '[:lower:]')
  case "$body" in
    *linux/amd64*)
      die "pushed image is not linux/arm64"
      ;;
    *linux/arm64*)
      return 0
      ;;
    *application/vnd.docker.distribution.manifest.v2+json* | *application/vnd.oci.image.manifest.v1+json*)
      return 0
      ;;
    *application/vnd.oci.image.index.v1+json* | *application/vnd.docker.distribution.manifest.list.v2+json*)
      die "pushed a manifest list/index without linux/arm64"
      ;;
  esac
  die "could not confirm linux/arm64 from imagetools inspect"
}

while [ $# -gt 0 ]; do
  case $1 in
    --tag)
      [ $# -ge 2 ] || die "--tag requires a value"
      tag=$2
      shift 2
      ;;
    --tag=*)
      tag=${1#--tag=}
      shift
      ;;
    --region)
      [ $# -ge 2 ] || die "--region requires a value"
      region=$2
      shift 2
      ;;
    --region=*)
      region=${1#--region=}
      shift
      ;;
    --account)
      [ $# -ge 2 ] || die "--account requires a value"
      account=$2
      shift 2
      ;;
    --account=*)
      account=${1#--account=}
      shift
      ;;
    --no-push)
      push=0
      shift
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    *)
      die "unknown argument: $1"
      ;;
  esac
done

if [ -z "$tag" ]; then
  tag=$(date +%Y%m%d%H%M%S)
fi
[ -n "$tag" ] || die "could not generate image tag"
[ "$tag" != "latest" ] || die "image tag must not be latest"
[ -n "$region" ] || die "--region is required"
[ -d "$image_dir" ] || die "image directory is missing: $image_dir"
[ -f "$image_dir/Dockerfile" ] || die "Dockerfile is missing: $image_dir/Dockerfile"
[ -d "$lib_dir" ] || die "lib directory is missing: $lib_dir"

require_exe docker "$DOCKER_BIN"
export DOCKER_BUILDKIT=1
export BUILDX_NO_DEFAULT_ATTESTATIONS=1

if [ "$push" -eq 1 ]; then
  require_exe aws "$AWS_BIN"
  if [ -z "$account" ]; then
    account=$("$AWS_BIN" sts get-caller-identity --query Account --output text)
  fi
  [ -n "$account" ] || die "could not resolve AWS account id"
  registry="${account}.dkr.ecr.${region}.amazonaws.com"
  uri="${registry}/${REPOSITORY}:${tag}"
  set +e
  describe_out=$("$AWS_BIN" ecr describe-images \
    --repository-name "$REPOSITORY" \
    --image-ids "imageTag=${tag}" \
    --region "$region" 2>&1)
  describe_status=$?
  set -e
  if [ "$describe_status" -eq 0 ]; then
    die "ECR tag ${tag} already exists and the repository is immutable; use a new --tag"
  fi
  case "$describe_out" in
    *ImageNotFoundException*)
      ;;
    *RepositoryNotFoundException*)
      die "ECR repository ${REPOSITORY} does not exist; deploy apply_prompt with AGENT_RUNTIME_ATTACH false first"
      ;;
    *)
      die "could not check ECR tag ${tag}: ${describe_out}"
      ;;
  esac
else
  registry=""
  uri="${REPOSITORY}:${tag}"
fi

"$DOCKER_BIN" buildx build \
  --platform "$PLATFORM" \
  --provenance=false \
  --sbom=false \
  --load \
  --build-context "src=${lib_dir}" \
  -t "$LOCAL_TAG" \
  "$image_dir"

arch=$("$DOCKER_BIN" image inspect -f '{{.Os}}/{{.Architecture}}' "$LOCAL_TAG")
require_arm64 "$arch"
uname_m=$("$DOCKER_BIN" run --rm --platform "$PLATFORM" "$LOCAL_TAG" uname -m)
[ "$uname_m" = "$EXPECTED_UNAME" ] || die "image is not ${EXPECTED_UNAME} (uname -m=${uname_m:-empty})"

if [ "$push" -eq 0 ]; then
  echo "built ${arch}: ${LOCAL_TAG} (not pushed; intended tag ${tag})"
  exit 0
fi

password=$("$AWS_BIN" ecr get-login-password --region "$region")
printf '%s\n' "$password" | "$DOCKER_BIN" login --username AWS --password-stdin "$registry" >/dev/null

"$DOCKER_BIN" buildx build \
  --platform "$PLATFORM" \
  --provenance=false \
  --sbom=false \
  --build-context "src=${lib_dir}" \
  --output "type=image,name=${uri},push=true,oci-mediatypes=false,compression=gzip,force-compression=true" \
  "$image_dir"

inspect=$("$DOCKER_BIN" buildx imagetools inspect "$uri")
require_pushed_manifest "$inspect"
echo "pushed ${arch}: ${LOCAL_TAG} ${uri}"
