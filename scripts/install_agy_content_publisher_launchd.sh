#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
ACTION="${1:---install}"
USER_NAME="$(id -un)"
USER_ID="$(id -u)"
USER_HOME_DIR="${PANTHEON_USER_HOME_DIR:-}"
if [[ -z "${USER_HOME_DIR}" ]]; then
  USER_HOME_DIR="$(dscl . -read "/Users/${USER_NAME}" NFSHomeDirectory | awk '{print $2}')"
fi
if [[ "${USER_HOME_DIR}" != /* ]]; then
  echo "Pantheon user home 必須使用 absolute path。" >&2
  exit 1
fi
PYTHON_PATH="${PANTHEON_PYTHON_PATH:-${REPO_ROOT}/.venv/bin/python}"
MAX_RUNS="${PANTHEON_PUBLISH_MAX_RUNS:-3}"
EXACT_RUN_ID="${PANTHEON_PUBLISH_EXACT_RUN_ID:-}"
NEW_ONLY="${PANTHEON_PUBLISH_NEW_ONLY:-0}"
LAUNCHD_PATH="${PANTHEON_LAUNCHD_PATH:-/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin}"
LAUNCH_AGENTS_DIR="${USER_HOME_DIR}/Library/LaunchAgents"
TARGET_PLIST="${LAUNCH_AGENTS_DIR}/com.pantheon.agy-content-publisher.plist"
STAGE_DIR="${LAUNCH_AGENTS_DIR}/.pantheon-four-lane-stage"
TEMPLATE_PLIST="${REPO_ROOT}/ops/launchd/com.pantheon.agy-content-publisher.plist.example"
RUNTIME_MANIFEST_FILE="${PANTHEON_RUNTIME_MANIFEST_FILE:-${REPO_ROOT}/.work/pantheon-content-runtime-manifest.json}"
EXPECTED_RUNTIME_MANIFEST_DIGEST="${PANTHEON_EXPECTED_RUNTIME_MANIFEST_DIGEST:-}"
TEMP_PLIST=""

cleanup() {
  local RETURN_CODE="$?"
  if [[ -n "${TEMP_PLIST}" ]]; then
    rm -f "${TEMP_PLIST}"
  fi
  return "${RETURN_CODE}"
}
trap cleanup EXIT

if [[ "${ACTION}" != "--install" && "${ACTION}" != "--preflight" ]]; then
  echo "用法：scripts/install_agy_content_publisher_launchd.sh [--preflight|--install]" >&2
  exit 2
fi
if [[ "${PYTHON_PATH}" != /* ]]; then
  echo "Pantheon Python 必須使用 absolute path：${PYTHON_PATH}" >&2
  exit 1
fi
PYTHON_REALPATH="$(/usr/bin/perl -MCwd=realpath -e 'print realpath($ARGV[0]) // ""' "${PYTHON_PATH}")"
if [[ -z "${PYTHON_REALPATH}" || ! -f "${PYTHON_REALPATH}" || ! -x "${PYTHON_REALPATH}" || -L "${PYTHON_REALPATH}" ]]; then
  echo "找不到 Pantheon Python：${PYTHON_PATH}" >&2
  exit 1
fi
PYTHON_BIN="${PYTHON_REALPATH}"
LOCALE_POLICY_ENABLED=0
if [[ -f "${REPO_ROOT}/config/agy_content_locale_policy.json" ]]; then
  LOCALE_POLICY_ENABLED="$(cd "${REPO_ROOT}" && "${PYTHON_BIN}" -B -c 'from pathlib import Path; import sys; from scripts.agy_content_publisher import resolve_locale_policy; print(int(resolve_locale_policy(Path(sys.argv[1])) is not None))' "${REPO_ROOT}")"
  case "${LOCALE_POLICY_ENABLED}" in 0|1) ;; *) echo "locale policy validation failed" >&2; exit 1 ;; esac
fi
if [[ "${LOCALE_POLICY_ENABLED}" == "1" ]]; then
  if [[ -n "${EXACT_RUN_ID}" ]]; then
    echo "independent locale scheduler 不可混用 exact installer；請沿原 exact CLI。" >&2
    exit 1
  fi
  MAX_RUNS=1
fi
if ! [[ "${MAX_RUNS}" =~ ^[1-9][0-9]*$ ]]; then
  echo "PANTHEON_PUBLISH_MAX_RUNS 必須是正整數" >&2
  exit 1
fi
if [[ -n "${EXACT_RUN_ID}" ]]; then
  if ! [[ "${EXACT_RUN_ID}" =~ ^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$ ]]; then
    echo "PANTHEON_PUBLISH_EXACT_RUN_ID 格式不合法" >&2
    exit 1
  fi
  if [[ "${MAX_RUNS}" != "1" ]]; then
    echo "Canary exact run 必須搭配 PANTHEON_PUBLISH_MAX_RUNS=1" >&2
    exit 1
  fi
fi
if [[ "${NEW_ONLY}" != "0" && "${NEW_ONLY}" != "1" ]]; then
  echo "PANTHEON_PUBLISH_NEW_ONLY 只能是 0 或 1" >&2
  exit 1
fi
if [[ "${NEW_ONLY}" == "1" ]]; then
  echo "四軌 recovery 禁止 new-only；請改用獨立 maintenance 入口。" >&2
  exit 1
fi
if [[ ! "${EXPECTED_RUNTIME_MANIFEST_DIGEST}" =~ ^[0-9a-f]{64}$ ]]; then
  echo "缺少 exact runtime manifest expected digest。" >&2
  exit 1
fi
(
  cd "${REPO_ROOT}"
  "${PYTHON_BIN}" -m scripts.pantheon_content_runtime_manifest validate \
    --manifest "${RUNTIME_MANIFEST_FILE}" \
    --expected-digest "${EXPECTED_RUNTIME_MANIFEST_DIGEST}" \
    --expected-python-executable "${PYTHON_BIN}"
) >/dev/null
manifest_field() {
  (
    cd "${REPO_ROOT}"
    "${PYTHON_BIN}" -m scripts.pantheon_content_runtime_manifest field \
      --manifest "${RUNTIME_MANIFEST_FILE}" \
      --expected-digest "${EXPECTED_RUNTIME_MANIFEST_DIGEST}" --name "$1"
  )
}
optional_manifest_field() {
  (
    cd "${REPO_ROOT}"
    "${PYTHON_BIN}" -m scripts.pantheon_content_runtime_manifest field \
      --manifest "${RUNTIME_MANIFEST_FILE}" \
      --expected-digest "${EXPECTED_RUNTIME_MANIFEST_DIGEST}" --name "$1" --optional
  )
}
ACTOR_ROOT="$(manifest_field actor_root)"
QUEUE_ROOT="$(manifest_field queue_root)"
STATE_ROOT="$(manifest_field publisher_state_root)"
LOG_DIR="$(manifest_field log_root)"
RUNTIME_MANIFEST_DIGEST="$(manifest_field manifest_digest)"
RUNTIME_IDENTITY="$(manifest_field identity)"
RUNTIME_IDENTITY_DIGEST="$(manifest_field runtime_identity_digest)"
RUNTIME_CODE_DIGEST="$(manifest_field runtime_digest)"
RUNTIME_CONFIG_VERSION="$(manifest_field config_version)"
RUNTIME_GENERATION="$(manifest_field generation)"
RUNTIME_ACTOR_HEAD="$(manifest_field actor_head)"
RUNTIME_PYTHON_EXECUTABLE="$(optional_manifest_field python_executable)"
RUNTIME_UV_EXECUTABLE="$(manifest_field uv_executable)"
ACTIVATION_BARRIER="${STATE_ROOT}/four-lane-activation-${RUNTIME_GENERATION}.barrier"
READY_ROOT="${STAGE_DIR}/readiness/${RUNTIME_GENERATION}"
if [[ ! -d "${QUEUE_ROOT}/runs" ]]; then
  echo "找不到 Gemini queue runs：${QUEUE_ROOT}/runs" >&2
  exit 1
fi
if [[ "${ACTOR_ROOT}" != "${REPO_ROOT}" ]]; then
  echo "runtime manifest actor root 與 installer actor 不一致。" >&2
  exit 1
fi
if ! [[ "${RUNTIME_ACTOR_HEAD}" =~ ^[0-9a-f]{40}$ ]]; then
  echo "runtime manifest actor_head 無效。" >&2
  exit 1
fi
for LEGACY_QUEUE_ROOT in "${PANTHEON_GEMINI_QUEUE_ROOT:-}" "${AGY_GEMINI_QUEUE_ROOT:-}"; do
  if [[ -n "${LEGACY_QUEUE_ROOT}" && "${LEGACY_QUEUE_ROOT}" != "${QUEUE_ROOT}" ]]; then
    echo "runtime manifest queue root 與 legacy override 不一致。" >&2
    exit 1
  fi
done
if [[ -n "${PANTHEON_CONTENT_PUBLISHER_ROOT:-}" \
  && "${PANTHEON_CONTENT_PUBLISHER_ROOT}" != "${STATE_ROOT}" ]]; then
  echo "runtime manifest publisher state root 與 legacy override 不一致。" >&2
  exit 1
fi
STDOUT_LOG="${LOG_DIR}/agy-content-publisher.stdout.log"
STDERR_LOG="${LOG_DIR}/agy-content-publisher.stderr.log"
PUBLISH_MODE="--include-rewrites"
TEMP_PLIST="$(mktemp "${TMPDIR:-/tmp}/pantheon-content-publisher.XXXXXX")"
if [[ -n "$(git -C "${REPO_ROOT}" status --porcelain)" ]]; then
  echo "publisher actor worktree 不乾淨，拒絕部署" >&2
  exit 1
fi
RUNTIME_SHA="$(git -C "${REPO_ROOT}" rev-parse HEAD)"
if [[ "${RUNTIME_SHA}" != "${RUNTIME_ACTOR_HEAD}" ]]; then
  echo "publisher actor HEAD 與 runtime manifest actor_head 不一致，拒絕部署" >&2
  exit 1
fi
RUNTIME_DIGEST="$(
  cd "${REPO_ROOT}"
  "${PYTHON_BIN}" -c \
    'from pathlib import Path; from scripts.agy_content_publisher import runtime_manifest_digest; print(runtime_manifest_digest(Path.cwd()))'
)"
if [[ "${RUNTIME_DIGEST}" != "${RUNTIME_CODE_DIGEST}" ]]; then
  echo "publisher runtime digest 與 runtime manifest 不一致，拒絕部署" >&2
  exit 1
fi

# 與 Coordinator 共用 digest 命名的不可變路由；preflight 不建立正式配置。
MODEL_ROUTE_CONFIG_PATH="${REPO_ROOT}/config/agy_gemini_model_routes.v1.json"
MODEL_ROUTE_CONFIG_DIGEST="$(
  cd "${REPO_ROOT}"
  "${PYTHON_BIN}" -c 'from pathlib import Path; import sys; from scripts.agy_seo_copy_pipeline import load_model_route_config; print(load_model_route_config(Path(sys.argv[1])).digest)' "${MODEL_ROUTE_CONFIG_PATH}"
)"
if [[ ! "${MODEL_ROUTE_CONFIG_DIGEST}" =~ ^[0-9a-f]{64}$ ]]; then
  echo "Publisher model route source identity 無效。" >&2
  exit 1
fi
MODEL_ROUTE_STORE_DIR="${LAUNCH_AGENTS_DIR}/.pantheon-model-routes"
STAGED_MODEL_ROUTE_CONFIG="${MODEL_ROUTE_STORE_DIR}/model-route-config-${MODEL_ROUTE_CONFIG_DIGEST}.json"
if [[ -n "${AGY_GEMINI_MODEL_ROUTE_CONFIG:-}${AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST:-}" \
  && ( "${AGY_GEMINI_MODEL_ROUTE_CONFIG:-}" != "${STAGED_MODEL_ROUTE_CONFIG}" \
    || "${AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST:-}" != "${MODEL_ROUTE_CONFIG_DIGEST}" ) ]]; then
  echo "Publisher model route pin 不符合鎖定契約。" >&2
  exit 1
fi
validate_model_route() {
  (
    cd "${REPO_ROOT}"
    AGY_GEMINI_MODEL_ROUTE_CONFIG="$1" \
    AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST="${MODEL_ROUTE_CONFIG_DIGEST}" \
      "${PYTHON_BIN}" -c 'from scripts.agy_seo_copy_pipeline import model_route_config_from_environment; model_route_config_from_environment()'
  )
}
validate_model_route "${MODEL_ROUTE_CONFIG_PATH}"
if [[ -e "${STAGED_MODEL_ROUTE_CONFIG}" || -L "${STAGED_MODEL_ROUTE_CONFIG}" ]]; then
  if [[ -L "${STAGED_MODEL_ROUTE_CONFIG}" || ! -f "${STAGED_MODEL_ROUTE_CONFIG}" ]]; then
    echo "Publisher model route pin 不是普通檔案。" >&2
    exit 1
  fi
  validate_model_route "${STAGED_MODEL_ROUTE_CONFIG}"
fi

cp "${TEMPLATE_PLIST}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:0 ${PYTHON_BIN}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:5 ${ACTIVATION_BARRIER}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:7 ${RUNTIME_MANIFEST_DIGEST}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:9 ${RUNTIME_MANIFEST_FILE}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:13 ${READY_ROOT}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:17 ${PYTHON_BIN}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:21 ${REPO_ROOT}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:23 ${QUEUE_ROOT}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:25 ${STATE_ROOT}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:27 ${MAX_RUNS}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:31 ${REPO_ROOT}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:33 ${QUEUE_ROOT}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:35 ${STATE_ROOT}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:37 ${RUNTIME_SHA}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:39 ${RUNTIME_DIGEST}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :WorkingDirectory ${REPO_ROOT}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :EnvironmentVariables:PATH ${LAUNCHD_PATH}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :EnvironmentVariables:AGY_GEMINI_MODEL_ROUTE_CONFIG ${STAGED_MODEL_ROUTE_CONFIG}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :EnvironmentVariables:AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST ${MODEL_ROUTE_CONFIG_DIGEST}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :EnvironmentVariables:PANTHEON_PUBLISHER_STDOUT_LOG ${STDOUT_LOG}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :EnvironmentVariables:PANTHEON_PUBLISHER_STDERR_LOG ${STDERR_LOG}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :EnvironmentVariables:PANTHEON_RUNTIME_MANIFEST_DIGEST ${RUNTIME_MANIFEST_DIGEST}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :EnvironmentVariables:PANTHEON_RUNTIME_MANIFEST ${RUNTIME_MANIFEST_FILE}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :EnvironmentVariables:PANTHEON_RUNTIME_IDENTITY_DIGEST ${RUNTIME_IDENTITY_DIGEST}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :EnvironmentVariables:PANTHEON_RUNTIME_CODE_DIGEST ${RUNTIME_CODE_DIGEST}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :EnvironmentVariables:PANTHEON_RUNTIME_CONFIG_VERSION ${RUNTIME_CONFIG_VERSION}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :EnvironmentVariables:PANTHEON_RUNTIME_GENERATION ${RUNTIME_GENERATION}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :EnvironmentVariables:PANTHEON_RUNTIME_IDENTITY ${RUNTIME_IDENTITY}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :EnvironmentVariables:PANTHEON_RUNTIME_ACTOR_ROOT ${ACTOR_ROOT}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :EnvironmentVariables:PANTHEON_RUNTIME_QUEUE_ROOT ${QUEUE_ROOT}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :EnvironmentVariables:PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT ${STATE_ROOT}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :EnvironmentVariables:PANTHEON_RUNTIME_LOG_ROOT ${LOG_DIR}" "${TEMP_PLIST}"
if [[ -n "${RUNTIME_ACTOR_HEAD}" ]]; then
  /usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:PANTHEON_RUNTIME_ACTOR_HEAD string ${RUNTIME_ACTOR_HEAD}" "${TEMP_PLIST}"
fi
if [[ -n "${RUNTIME_PYTHON_EXECUTABLE}" ]]; then
  /usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:PANTHEON_RUNTIME_PYTHON_EXECUTABLE string ${RUNTIME_PYTHON_EXECUTABLE}" "${TEMP_PLIST}"
fi
if [[ -n "${RUNTIME_UV_EXECUTABLE}" ]]; then
  /usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:PANTHEON_RUNTIME_UV_EXECUTABLE string ${RUNTIME_UV_EXECUTABLE}" "${TEMP_PLIST}"
fi
/usr/libexec/PlistBuddy -c "Set :StandardOutPath ${STDOUT_LOG}" "${TEMP_PLIST}"
/usr/libexec/PlistBuddy -c "Set :StandardErrorPath ${STDERR_LOG}" "${TEMP_PLIST}"
if [[ -n "${EXACT_RUN_ID}" ]]; then
  /usr/libexec/PlistBuddy -c "Add :ProgramArguments:28 string --exact-run-id" "${TEMP_PLIST}"
  /usr/libexec/PlistBuddy -c "Add :ProgramArguments:29 string ${EXACT_RUN_ID}" "${TEMP_PLIST}"
fi
plutil -lint "${TEMP_PLIST}" >/dev/null

run_preflight() {
  local EXACT_RUN_ARGS=()
  if [[ -n "${EXACT_RUN_ID}" ]]; then
    EXACT_RUN_ARGS=(--exact-run-id "${EXACT_RUN_ID}")
  fi
  (
    cd "${REPO_ROOT}"
    AGY_GEMINI_MODEL_ROUTE_CONFIG="${MODEL_ROUTE_CONFIG_PATH}" \
    AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST="${MODEL_ROUTE_CONFIG_DIGEST}" \
    "${PYTHON_BIN}" -m scripts.agy_content_publisher \
      --repo-root "${REPO_ROOT}" \
      --queue-root "${QUEUE_ROOT}" \
      --state-root "${STATE_ROOT}" \
      --max-runs "${MAX_RUNS}" \
      ${EXACT_RUN_ARGS[@]+"${EXACT_RUN_ARGS[@]}"} \
      "${PUBLISH_MODE}" \
      --push \
      --deployment-preflight \
      --manifest-authorized-deployment-preflight \
      --runtime-manifest-authority "${RUNTIME_MANIFEST_FILE}" \
      --expected-manifest-digest "${RUNTIME_MANIFEST_DIGEST}" \
      --expected-repo-root "${REPO_ROOT}" \
      --expected-queue-root "${QUEUE_ROOT}" \
      --expected-state-root "${STATE_ROOT}" \
      --expected-runtime-sha "${RUNTIME_SHA}" \
      --expected-runtime-digest "${RUNTIME_DIGEST}" \
      --expected-push-mode push
  )
}

if [[ "${LOCALE_POLICY_ENABLED}" == "1" ]]; then
  /usr/libexec/PlistBuddy -c "Add :ProgramArguments: string --continuous-tick" "${TEMP_PLIST}"
fi
if [[ "${ACTION}" == "--preflight" ]]; then
  run_preflight
  exit 0
fi

run_preflight >/dev/null
mkdir -p "${MODEL_ROUTE_STORE_DIR}"
chmod 700 "${MODEL_ROUTE_STORE_DIR}"
if [[ ! -e "${STAGED_MODEL_ROUTE_CONFIG}" ]]; then
  install -m 600 "${MODEL_ROUTE_CONFIG_PATH}" "${STAGED_MODEL_ROUTE_CONFIG}"
fi
validate_model_route "${STAGED_MODEL_ROUTE_CONFIG}"
mkdir -p "${STAGE_DIR}"
install -m 600 "${TEMP_PLIST}" "${STAGE_DIR}/com.pantheon.agy-content-publisher.plist"
printf '%s\n' "${RUNTIME_MANIFEST_DIGEST}" > "${STAGE_DIR}/manifest-digest"
printf '%s\n' "${RUNTIME_GENERATION}" > "${STAGE_DIR}/generation"
printf '%s\n' "${MAX_RUNS}" > "${STAGE_DIR}/publisher-max-runs"
if [[ -n "${EXACT_RUN_ID}" ]]; then
  printf '%s\n' "${EXACT_RUN_ID}" > "${STAGE_DIR}/publisher-exact-run-id"
else
  rm -f "${STAGE_DIR}/publisher-exact-run-id"
fi
echo "Pantheon content publisher plist 已寫入 private aggregate stage；尚未 activation。"
