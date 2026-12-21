#!/usr/bin/env bash
# Full D1-D12 benchmark: 3 engines x 6 datasets x 24 profiles x 12 templates x 100 starts.
# The source uses unbounded WALK. The remp Spanner backend caps repeated segments.
# Existing completed result batches are skipped only when their inputs match.
set -uo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_ROOT="${RUN_ROOT:-${ROOT_DIR}/.millennium-release-full}"
RESULTS_ROOT="${RESULTS_ROOT:-${RUN_ROOT}/results}"
DATA_ROOT="${DATA_ROOT:-${ROOT_DIR}/.millennium-full/data}"
FROZEN_STARTS_DIR="${FROZEN_STARTS_DIR:-}"
LOG_ROOT="${RUN_ROOT}/logs/phases"
STATUS_FILE="${RUN_ROOT}/status.tsv"
PROJECT_PYTHON="${PROJECT_PYTHON:-${ROOT_DIR}/.venv/bin/python}"
# DuckPGQ was validated with DuckDB 1.4.4. Keep the environment outside the
# repository if desired by setting these variables; the defaults are portable
# repository-local paths rather than machine-specific /tmp paths.
DUCKPGQ_PYTHON="${DUCKPGQ_PYTHON:-${ROOT_DIR}/.venv/bin/python}"
DUCKPGQ_EXTENSION_DIR="${DUCKPGQ_EXTENSION_DIR:-${ROOT_DIR}/.duckpgq-ext-1.4.4}"
DUCKPGQ_EXTENSION_VERSION="${DUCKPGQ_EXTENSION_VERSION:-1.4.4}"
DUCKPGQ_PLATFORM="${DUCKPGQ_PLATFORM:-linux_amd64}"
ENGINE_FILTER="${ENGINE_FILTER:-all}"
QUERY_TIMEOUT_SECONDS="${QUERY_TIMEOUT_SECONDS:-10}"
SAMPLE_SIZE="${SAMPLE_SIZE:-100}"
SAMPLE_SEED="${SAMPLE_SEED:-0}"
QUERY_PROFILES="${QUERY_PROFILES:-simple complex}"
read -r -a QUERY_PROFILE_LIST <<< "${QUERY_PROFILES}"
for _profile in "${QUERY_PROFILE_LIST[@]}"; do
    case "${_profile}" in simple|complex) ;; *) echo "Invalid QUERY_PROFILES=${QUERY_PROFILES}; expected simple and/or complex" >&2; exit 2 ;; esac
done
PROGRESS_EVERY="${PROGRESS_EVERY:-100}"
COMPOSE_FILE="${ROOT_DIR}/docker-compose.millennium-full.yml"
SPANNER_CONTAINER="${SPANNER_CONTAINER:-cpq-millennium-full-spanneromni}"
SPANNER_CLI="${SPANNER_CLI:-/google/spanner/bin/spanner}"
SPANNER_SHARD_ROWS="${SPANNER_SHARD_ROWS:-100000}"
SPANNER_MAX_HOPS="${SPANNER_MAX_HOPS:-100}"
SPANNER_SKIP_NATIVE_COUNT_PREFLIGHT="${SPANNER_SKIP_NATIVE_COUNT_PREFLIGHT:-0}"
SPANNER_STOP_GRACE_SECONDS="${SPANNER_STOP_GRACE_SECONDS:-5400}"
NEO4J_STOP_GRACE_SECONDS="${NEO4J_STOP_GRACE_SECONDS:-120}"
RESTART_READY_TIMEOUT_SECONDS="${RESTART_READY_TIMEOUT_SECONDS:-1800}"
RUN_PROTOCOL="restart-per-template-v2"
MILLENNIUM_ROOT="${MILLENNIUM_ROOT:-${ROOT_DIR}/../MillenniumDB}"
QUERY_SOURCE_FILE="${MILLENNIUM_QUERY_SUITE:-${MILLENNIUM_ROOT}/evaluation/query_suite.py}"
export MILLENNIUM_ROOT MILLENNIUM_QUERY_SUITE="${QUERY_SOURCE_FILE}"
if ! QUERY_WORKLOAD_HASH="$(${PROJECT_PYTHON} -c 'import sys; sys.path.insert(0, sys.argv[1]); from benchmark_millennium_queries import workload_fingerprint; print(workload_fingerprint("remp"))' "${ROOT_DIR}/src")"; then
    echo "[$(date --iso-8601=seconds)] FATAL unable to compute query workload fingerprint" >&2
    exit 2
fi
if [[ -n "${EXPECTED_QUERY_WORKLOAD_HASH:-}" && "${QUERY_WORKLOAD_HASH}" != "${EXPECTED_QUERY_WORKLOAD_HASH}" ]]; then
    echo "Frozen query workload fingerprint mismatch" >&2
    exit 2
fi
SOURCE_REAL_ROOT="${MILLENNIUM_DATA_ROOT:-${MILLENNIUM_ROOT}/evaluation/data}"
SOURCE_INT_ROOT="${MILLENNIUM_INTEGER_DATA_ROOT:-${MILLENNIUM_ROOT}/integer-benchmark-d1d5-lia-lra/data}"

export COMPOSE_PROJECT_NAME="cpq-millennium-full"
export PYTHONUNBUFFERED=1
FAILURES=0
declare -A SPANNER_PREFLIGHT_DONE=()
declare -A SPANNER_PREFLIGHT_FAILED=()

case "${ENGINE_FILTER}" in
    all|duckpgq|spanner|neo4j) ;;
    *) echo "Invalid ENGINE_FILTER=${ENGINE_FILTER}; expected all, duckpgq, spanner, or neo4j" >&2; exit 2 ;;
esac

engine_enabled() {
    [[ "${ENGINE_FILTER}" == all || "${ENGINE_FILTER}" == "$1" ]]
}

# Data preparation needs DuckDB, but a Neo4j/Spanner-only resume does not need
# the pinned DuckPGQ runtime or extension. Reuse the project environment when
# the optional DuckPGQ environment has been cleaned from /tmp.
if ! engine_enabled duckpgq && [[ ! -f "${DUCKPGQ_PYTHON}" ]]; then
    DUCKPGQ_PYTHON="${PROJECT_PYTHON}"
fi

mkdir -p "${RESULTS_ROOT}" "${DATA_ROOT}" "${LOG_ROOT}"
exec 9>"${RUN_ROOT}/run.lock"
if ! flock -n 9; then
    echo "Another Millennium full benchmark already holds ${RUN_ROOT}/run.lock"
    exit 3
fi
PROTOCOL_MARKER="${RUN_ROOT}/protocol.json"
if [[ -f "${PROTOCOL_MARKER}" ]]; then
    "${PROJECT_PYTHON}" - "${PROTOCOL_MARKER}" "${SAMPLE_SIZE}" "${SAMPLE_SEED}" "${QUERY_TIMEOUT_SECONDS}" "${SPANNER_MAX_HOPS}" "${SPANNER_SKIP_NATIVE_COUNT_PREFLIGHT}" "${SPANNER_STOP_GRACE_SECONDS}" "${NEO4J_STOP_GRACE_SECONDS}" "${RESTART_READY_TIMEOUT_SECONDS}" "${QUERY_WORKLOAD_HASH}" "${QUERY_PROFILES}" <<'PROTOCOLPY'
import json, sys
m=json.load(open(sys.argv[1]))
expected_profiles=sorted(sys.argv[11].split())
if (m.get("protocol") != "restart-per-template-v2" or int(m.get("sample_size", -1)) != int(sys.argv[2]) or int(m.get("seed", -1)) != int(sys.argv[3]) or float(m.get("timeout_seconds", -1)) != float(sys.argv[4]) or int(m.get("spanner_max_hops", -1)) != int(sys.argv[5]) or int(m.get("skip_native_count_preflight", -1)) != int(sys.argv[6]) or int(m.get("spanner_stop_grace_seconds", -1)) != int(sys.argv[7]) or int(m.get("neo4j_stop_grace_seconds", -1)) != int(sys.argv[8]) or int(m.get("restart_ready_timeout_seconds", -1)) != int(sys.argv[9]) or m.get("query_workload_hash") != sys.argv[10] or sorted(str(m.get("query_profiles", "")).split()) != expected_profiles): raise SystemExit(1)
PROTOCOLPY
    [[ $? -eq 0 ]] || { echo "Protocol marker mismatch; choose a new RUN_ROOT" >&2; exit 3; }
else
    if [[ -n "$(find "${RESULTS_ROOT}" -mindepth 1 -print -quit 2>/dev/null)" ]]; then
        echo "Results exist without a protocol marker; choose a new RUN_ROOT" >&2
        exit 3
    fi
    printf '{"protocol": "restart-per-template-v2", "sample_size": %s, "seed": %s, "timeout_seconds": %s, "spanner_max_hops": %s, "skip_native_count_preflight": %s, "spanner_stop_grace_seconds": %s, "neo4j_stop_grace_seconds": %s, "restart_ready_timeout_seconds": %s, "query_workload_hash": "%s", "query_profiles": "%s"}\n' "${SAMPLE_SIZE}" "${SAMPLE_SEED}" "${QUERY_TIMEOUT_SECONDS}" "${SPANNER_MAX_HOPS}" "${SPANNER_SKIP_NATIVE_COUNT_PREFLIGHT}" "${SPANNER_STOP_GRACE_SECONDS}" "${NEO4J_STOP_GRACE_SECONDS}" "${RESTART_READY_TIMEOUT_SECONDS}" "${QUERY_WORKLOAD_HASH}" "${QUERY_PROFILES}" > "${PROTOCOL_MARKER}"
fi
if [[ ! -f "${STATUS_FILE}" ]]; then
    printf 'timestamp\tphase\tengine\tdataset\tmode\tfamily\texit_code\tdetail\n' > "${STATUS_FILE}"
fi

timestamp() {
    date --iso-8601=seconds
}

status() {
    local phase="$1" engine="$2" dataset="$3" mode="$4" family="$5" code="$6" detail="$7"
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
        "$(timestamp)" "${phase}" "${engine}" "${dataset}" "${mode}" "${family}" "${code}" "${detail}" \
        >> "${STATUS_FILE}"
}

require_file() {
    if [[ ! -f "$1" ]]; then
        echo "[$(timestamp)] FATAL missing file: $1"
        status preflight all all all all 2 "missing file: $1"
        exit 2
    fi
}

require_dir() {
    if [[ ! -d "$1" ]]; then
        echo "[$(timestamp)] FATAL missing directory: $1"
        status preflight all all all all 2 "missing directory: $1"
        exit 2
    fi
}

dataset_asset_name() {
    case "$1" in
        pokec) echo "soc-pokec" ;;
        paradise) echo "icij-paradise" ;;
        *) echo "$1" ;;
    esac
}

real_qm() {
    case "$1" in
        pokec) echo "${SOURCE_REAL_ROOT}/soc-pokec.qm" ;;
        paradise) echo "${SOURCE_REAL_ROOT}/icij-paradise.qm" ;;
        *) echo "${SOURCE_REAL_ROOT}/$1.qm" ;;
    esac
}

integer_qm() {
    case "$1" in
        pokec) echo "${SOURCE_INT_ROOT}/pokec.integer.qm" ;;
        telecom) echo "${SOURCE_INT_ROOT}/telecom.integer.qm" ;;
        *) real_qm "$1" ;;
    esac
}

prepared_is_valid() {
    local database="$1" metadata="$2" ready="$3" dataset="$4" mode="$5"
    [[ -s "${database}" && -s "${metadata}" && -f "${ready}" ]] || return 1
    "${DUCKPGQ_PYTHON}" - "${database}" "${metadata}" "${dataset}" "${mode}" <<'PY'
import json, sys
import duckdb
from pathlib import Path
db, meta_path, dataset, mode = sys.argv[1:]
meta = json.loads(Path(meta_path).read_text())
expected_mode = "INT" if mode == "int" else "REAL"
if meta.get("dataset") != dataset or meta.get("numeric_mode") != expected_mode:
    raise SystemExit(1)
with duckdb.connect(db, read_only=True) as con:
    tables = {r[0] for r in con.execute("SHOW TABLES").fetchall()}
    if not {"cpq_nodes", "cpq_edges", "cpq_metadata"} <= tables:
        raise SystemExit(1)
    nodes = con.execute("SELECT count(*) FROM cpq_nodes").fetchone()[0]
    edges = con.execute("SELECT count(*) FROM cpq_edges").fetchone()[0]
if int(meta.get("nodes", -1)) != nodes or int(meta.get("edges", -1)) != edges:
    raise SystemExit(1)
PY
}

quarantine_final_prepared() {
    local dataset="$1" mode="$2"
    local database="${DATA_ROOT}/${dataset}-${mode}.duckdb"
    local metadata="${DATA_ROOT}/${dataset}-${mode}.metadata.json"
    local ready="${database}.ready"
    local quarantine="${RUN_ROOT}/quarantine/${dataset}-${mode}-$(date +%Y%m%dT%H%M%S)-$$-${RANDOM}"
    mkdir -p "${quarantine}"
    local moved=0
    for artifact in "${database}" "${metadata}" "${ready}"; do
        if [[ -e "${artifact}" ]]; then
            mv -- "${artifact}" "${quarantine}/"
            moved=1
        fi
    done
    if [[ ${moved} -eq 1 ]]; then
        echo "[$(timestamp)] QUARANTINED invalid prepared data ${dataset}/${mode} -> ${quarantine}"
    fi
}

prepare_database() {
    local dataset="$1" mode="$2" qm="$3" arith="$4"
    local database="${DATA_ROOT}/${dataset}-${mode}.duckdb"
    local metadata="${DATA_ROOT}/${dataset}-${mode}.metadata.json"
    local ready="${database}.ready"
    local phase_log="${LOG_ROOT}/prepare-${dataset}-${mode}.log"

    if prepared_is_valid "${database}" "${metadata}" "${ready}" "${dataset}" "${mode}"; then
        echo "[$(timestamp)] SKIP prepared data ${dataset}/${mode}"
        status prepare data "${dataset}" "${mode}" all 0 skipped
        return 0
    fi
    if [[ -e "${database}" || -e "${metadata}" || -e "${ready}" ]]; then
        quarantine_final_prepared "${dataset}" "${mode}"
    fi

    local staging_dir="${DATA_ROOT}/.staging-${dataset}-${mode}-$$-${RANDOM}"
    local staging_database="${staging_dir}/database.duckdb"
    local staging_metadata="${staging_dir}/metadata.json"
    local staging_ready="${staging_database}.ready"
    mkdir -p "${staging_dir}"
    local csv_bundle=""
    case "${dataset}" in
        pokec|ldbc10|telecom)
            local asset="$(dataset_asset_name "${dataset}")"
            local suffix=""
            [[ "${mode}" == int ]] && suffix="-integer"
            if [[ -f "${ROOT_DIR}/neo4j/import/${asset}${suffix}/manifest.json" ]]; then
                csv_bundle="${ROOT_DIR}/neo4j/import/${asset}${suffix}"
            fi
            ;;
    esac
    echo "[$(timestamp)] PREPARE ${dataset}/${mode} from ${qm} (staging=${staging_dir}${csv_bundle:+, csv=${csv_bundle}})"
    # Keep stdout as machine-readable metadata; stderr is the diagnostic phase log.
    local prepare_args=(--qm "${qm}" --database "${staging_database}" --dataset "${dataset}" --arith "${arith}")
    [[ -n "${csv_bundle}" ]] && prepare_args+=(--csv-bundle "${csv_bundle}")
    "${DUCKPGQ_PYTHON}" "${ROOT_DIR}/src/prepare_millennium_duckdb.py" "${prepare_args[@]}" \
        >"${staging_metadata}" 2>"${phase_log}"
    local code=$?
    if [[ ${code} -eq 0 ]]; then
        touch "${staging_ready}"
        if ! prepared_is_valid "${staging_database}" "${staging_metadata}" "${staging_ready}" "${dataset}" "${mode}"; then
            echo "[$(timestamp)] ERROR staged prepared output validation failed for ${dataset}/${mode}" | tee -a "${phase_log}"
            code=2
        fi
    fi
    if [[ ${code} -eq 0 ]]; then
        mv -- "${staging_database}" "${database}"
        mv -- "${staging_metadata}" "${metadata}"
        # The final marker is published last, after both final artifacts are visible.
        mv -- "${staging_ready}" "${ready}"
        rmdir "${staging_dir}" 2>/dev/null || true
    else
        echo "[$(timestamp)] STAGING RETAINED for diagnosis: ${staging_dir}" | tee -a "${phase_log}"
        FAILURES=$((FAILURES + 1))
    fi
    status prepare data "${dataset}" "${mode}" all "${code}" "${phase_log}"
    return "${code}"
}

prepare_starts() {
    local dataset="$1"
    local database="${DATA_ROOT}/${dataset}-real.duckdb"
    local starts="${FROZEN_STARTS_DIR:-${DATA_ROOT}}/${dataset}.starts-${SAMPLE_SIZE}-seed-${SAMPLE_SEED}.json"
    local phase_log="${LOG_ROOT}/starts-${dataset}.log"
    if [[ -s "${starts}" ]] && validate_starts "${dataset}"; then
        echo "[$(timestamp)] SKIP validated starts ${dataset}: ${starts}"
        record_starts_fingerprint "${dataset}" "${starts}"
        return $?
    fi
    if [[ -n "${FROZEN_STARTS_DIR}" || -e "${starts}" ]]; then
        echo "[$(timestamp)] ERROR missing or invalid starts file ${starts}"
        FAILURES=$((FAILURES + 1))
        return 2
    fi
    echo "[$(timestamp)] SAMPLE ${SAMPLE_SIZE} shared starts for ${dataset} (seed=${SAMPLE_SEED})"
    "${DUCKPGQ_PYTHON}" - "${ROOT_DIR}" "${database}" "${dataset}" "${starts}" "${SAMPLE_SIZE}" "${SAMPLE_SEED}" <<'PY' 2>&1 | tee "${phase_log}"
import json
import random
import sys
from pathlib import Path

root, database, dataset, output, sample_size, seed = sys.argv[1:]
sys.path.insert(0, str(Path(root) / "src"))
import duckdb
from millennium_queries import source_specs

spec = source_specs()[dataset]
with duckdb.connect(database, read_only=True) as con:
    rows = con.execute(
        "SELECT qm_id FROM cpq_nodes WHERE strpos(labels, ?) > 0 ORDER BY qm_id",
        ["|" + spec.node_labels[0] + "|"],
    ).fetchall()
pool = [str(row[0]) for row in rows]
count = int(sample_size)
if len(pool) < count:
    raise SystemExit(f"Need {count} unique starts, found {len(pool)} for {dataset}")
starts = random.Random(int(seed)).sample(pool, count)
Path(output).write_text(json.dumps(starts, indent=2) + "\n", encoding="utf-8")
print(json.dumps({"dataset": dataset, "pool_size": len(pool), "sample_size": count,
                  "seed": int(seed), "output": output}, indent=2))
PY
    local code=${PIPESTATUS[0]}
    if [[ ${code} -eq 0 ]] && ! validate_starts "${dataset}"; then code=2; fi
    if [[ ${code} -eq 0 ]] && ! record_starts_fingerprint "${dataset}" "${starts}"; then code=2; fi
    if [[ ${code} -ne 0 ]]; then FAILURES=$((FAILURES + 1)); fi
    status starts data "${dataset}" real all "${code}" "${phase_log}"
    return "${code}"
}

record_starts_fingerprint() {
    local dataset="$1" starts="$2" digest
    local marker="${RUN_ROOT}/starts-${dataset}.sha256"
    read -r digest _ < <(sha256sum -- "${starts}") || return 2
    if [[ ! "${digest}" =~ ^[0-9a-f]{64}$ ]]; then
        return 2
    fi
    if [[ -f "${marker}" ]]; then
        if [[ "$(< "${marker}")" != "${digest}" ]]; then
            echo "Frozen starts fingerprint mismatch for ${dataset}" >&2
            return 2
        fi
    else
        printf '%s\n' "${digest}" > "${marker}"
    fi
}

validate_starts() {
    local dataset="$1"
    local starts="${FROZEN_STARTS_DIR:-${DATA_ROOT}}/${dataset}.starts-${SAMPLE_SIZE}-seed-${SAMPLE_SEED}.json"
    local real_db="${DATA_ROOT}/${dataset}-real.duckdb"
    local int_db="${DATA_ROOT}/${dataset}-int.duckdb"
    "${DUCKPGQ_PYTHON}" - "${starts}" "${real_db}" "${int_db}" "${SAMPLE_SIZE}" <<'PY'
import json, sys
import duckdb
from pathlib import Path
starts = json.loads(Path(sys.argv[1]).read_text())
if len(starts) != int(sys.argv[4]) or len(set(starts)) != len(starts): raise SystemExit(1)
for db in sys.argv[2:4]:
    with duckdb.connect(db, read_only=True) as con:
        found = {str(r[0]) for r in con.execute("SELECT qm_id FROM cpq_nodes WHERE qm_id IN (SELECT * FROM UNNEST(?))", [starts]).fetchall()}
    if found != set(starts): raise SystemExit(1)
PY
}

result_is_complete() {
    local output="$1" engine="$2" dataset="$3" family="$4" constraint="${5:-}" template="${6:-}" profile="${7:-complex}"
    local starts_file="${FROZEN_STARTS_DIR:-${DATA_ROOT}}/${dataset}.starts-${SAMPLE_SIZE}-seed-${SAMPLE_SEED}.json"
    local expected
    if [[ -n "${constraint}" && -n "${template}" ]]; then expected=${SAMPLE_SIZE}; else expected=$((SAMPLE_SIZE * 12 * 3)); fi
    [[ -s "${output}/benchmark_results.json" && -s "${starts_file}" ]] || return 1
    "${PROJECT_PYTHON}" - "${output}/benchmark_results.json" "${engine}" "${dataset}" "${family}" "${SAMPLE_SIZE}" "${SAMPLE_SEED}" "${expected}" "${QUERY_TIMEOUT_SECONDS}" "${SPANNER_MAX_HOPS:-100}" "${constraint}" "${template}" "${starts_file}" "${profile}" "${QUERY_WORKLOAD_HASH}" <<'CHECKPY'
import hashlib, json, sys
rows = json.loads(open(sys.argv[1]).read())
engine, dataset, family, sample, seed, expected = sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5]), int(sys.argv[6]), int(sys.argv[7])
timeout_expected = float(sys.argv[8]); spanner_max_hops = int(sys.argv[9]); constraint = sys.argv[10]; template = sys.argv[11]; starts_file = sys.argv[12]; profile = sys.argv[13]; fingerprint = sys.argv[14]
if len(rows) != expected or len({str(r.get("start_id")) for r in rows}) != sample: raise SystemExit(1)
starts = json.load(open(starts_file))
if {r.get("start_id") for r in rows} != set(starts): raise SystemExit(1)
starts_hash = hashlib.sha256(json.dumps(starts, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()
for r in rows:
    if r.get("engine") != engine or r.get("dataset") != dataset or r.get("arithmetic") != family: raise SystemExit(1)
    if constraint and r.get("constraint") != constraint: raise SystemExit(1)
    if r.get("profile") != profile or r.get("query_workload_fingerprint") != fingerprint: raise SystemExit(1)
    if r.get("translator") != "remp" or r.get("register_semantics") != "intended" or r.get("starts_fingerprint") != starts_hash: raise SystemExit(1)
    if not r.get("source_sha256") or not r.get("equivalence_class") or not r.get("timeout_scope"): raise SystemExit(1)
    if template and r.get("template") != f"regular{int(template):02d}": raise SystemExit(1)
    if engine == "spanner":
        if r.get("requested_path_mode") != "unbounded" or r.get("path_mode") != "bounded_approximation" or int(r.get("max_depth", -1)) != spanner_max_hops: raise SystemExit(1)
    elif r.get("max_depth") is not None or r.get("path_mode") != "unbounded": raise SystemExit(1)
    if int(r.get("sampling_seed", -1)) != seed or r.get("status") not in {"ok", "timeout", "overflow"}: raise SystemExit(1)
    if constraint and r.get("execution_protocol") != "restart-per-template-v2": raise SystemExit(1)
    try:
        if abs(float(r.get("timeout_seconds")) - timeout_expected) > 1e-9: raise SystemExit(1)
    except (TypeError, ValueError): raise SystemExit(1)
if len({(r.get("start_id"), r.get("constraint"), r.get("template"), r.get("profile")) for r in rows}) != expected: raise SystemExit(1)
CHECKPY
}

restart_engine() {
    local engine="$1"
    local database="${2:-}"
    if [[ "${engine}" == duckpgq ]]; then
        echo "[$(timestamp)] RESTART protocol duckpgq: worker process boundary"
        return 0
    fi
    local container="${SPANNER_CONTAINER}"
    local stop_grace="${SPANNER_STOP_GRACE_SECONDS}"
    [[ "${engine}" == neo4j ]] && container="cpq-millennium-full-neo4j" && stop_grace="${NEO4J_STOP_GRACE_SECONDS}"
    echo "[$(timestamp)] RESTART protocol ${engine} container=${container} database=${database:-health-only} stop_grace=${stop_grace}s ready_timeout=${RESTART_READY_TIMEOUT_SECONDS}s"
    local running health
    running=$(docker inspect --format "{{.State.Running}}" "${container}" 2>/dev/null || true)
    health=$(docker inspect --format "{{.State.Health.Status}}" "${container}" 2>/dev/null || true)
    if [[ "${running}" == true && "${health}" != healthy && -n "${health}" ]]; then
        echo "[$(timestamp)] ERROR ${engine} is already running but not healthy; waiting/restart refused" >&2
        return 1
    fi
    docker stop --time "${stop_grace}" "${container}" >/dev/null || return 1
    docker start "${container}" >/dev/null || return 1
    local deadline=$((SECONDS + RESTART_READY_TIMEOUT_SECONDS))
    local last_log=0
    while (( SECONDS < deadline )); do
        health=$(docker inspect --format "{{.State.Health.Status}}" "${container}" 2>/dev/null || true)
        if [[ "${health}" == healthy ]]; then
            if [[ -z "${database}" ]]; then
                echo "[$(timestamp)] RESTARTED ${engine} healthy"
                return 0
            fi
            if [[ "${engine}" == spanner ]] && timeout 30s docker exec "${container}" "${SPANNER_CLI}" sql --database="${database}" --deployment-endpoint="127.0.0.1:15000" --execute='SELECT 1' >/dev/null 2>&1; then
                echo "[$(timestamp)] RESTARTED ${engine} query-ready database=${database}"
                return 0
            fi
            if [[ "${engine}" == neo4j ]] && timeout 30s docker exec "${container}" cypher-shell -u neo4j -p password --database="${database}" 'RETURN 1;' >/dev/null 2>&1; then
                echo "[$(timestamp)] RESTARTED ${engine} query-ready database=${database}"
                return 0
            fi
        fi
        if (( SECONDS - last_log >= 30 )); then
            echo "[$(timestamp)] WAIT ${engine} health=${health:-unknown} database=${database:-none}"
            last_log=${SECONDS}
        fi
        sleep 2
    done
    echo "[$(timestamp)] ERROR ${engine} did not become query-ready within ${RESTART_READY_TIMEOUT_SECONDS}s" >&2
    return 1
}

run_benchmark() {
    local engine="$1" dataset="$2" mode="$3" family="$4" constraint="${5:-}" template="${6:-}" profile="${7:-complex}"; shift 7
    local suffix="${family}/${profile}"; [[ -n "${constraint}" ]] && suffix="${suffix}/${constraint}/regular$(printf '%02d' "${template}")"
    local output="${RESULTS_ROOT}/${engine}/${dataset}/${mode}/${suffix}"
    local phase_log="${LOG_ROOT}/${engine}-${dataset}-${mode}-${family}-${profile}${constraint:+-${constraint}-regular$(printf '%02d' "${template}")}.log"
    if result_is_complete "${output}" "${engine}" "${dataset}" "${family}" "${constraint}" "${template}" "${profile}"; then echo "[$(timestamp)] SKIP validated ${engine}/${dataset}/${mode}/${suffix}"; return 0; fi
    echo "[$(timestamp)] RUN ${engine}/${dataset}/${mode}/${suffix}"; mkdir -p "${output}"
    "$@" --translator remp --register-semantics intended --constraint "${constraint}" --template "${template}" --query-profile "${profile}" --execution-protocol "${RUN_PROTOCOL}" --results-dir "${output}" 2>&1 | tee "${phase_log}"
    local code=${PIPESTATUS[0]}; if rg -n -e 'Traceback \(most recent call last\):' -e 'ModuleNotFoundError' -e 'ImportError' "${phase_log}" >/dev/null; then code=2; elif result_is_complete "${output}" "${engine}" "${dataset}" "${family}" "${constraint}" "${template}" "${profile}"; then code=0; else code=2; fi
    [[ ${code} -ne 0 ]] && FAILURES=$((FAILURES + 1)); status benchmark "${engine}" "${dataset}" "${mode}" "${family}/${constraint}/regular${template}" "${code}" "${phase_log}"; echo "[$(timestamp)] DONE ${engine}/${dataset}/${mode}/${suffix} exit=${code}"
    [[ ${code} -ne 0 ]] && return 1; return 0
}

aggregate_family() {
    local engine="$1"
    local dataset="$2"
    local mode="$3"
    local family="$4" profile="$5"
    local root="${RESULTS_ROOT}/${engine}/${dataset}/${mode}/${family}/${profile}"
    "${PROJECT_PYTHON}" - "${root}" "${ROOT_DIR}" <<'AGGPY'
import json, pathlib, sys
root=pathlib.Path(sys.argv[1]); sys.path.insert(0, sys.argv[2] + "/src")
from benchmark_core import write_results, summarize_query_means, write_mean_summary
rows=[]
for path in sorted(root.glob('D*/regular*/benchmark_results.json')):
    rows.extend(json.loads(path.read_text()))
if not rows: raise SystemExit(1)
write_results(rows, root)
write_mean_summary(summarize_query_means(rows), root)
AGGPY
}

run_duckpgq_family() {
    local dataset="$1" mode="$2" family="$3"
    local database="${DATA_ROOT}/${dataset}-${mode}.duckdb"
    local metadata="${DATA_ROOT}/${dataset}-${mode}.metadata.json"
    local starts="${FROZEN_STARTS_DIR:-${DATA_ROOT}}/${dataset}.starts-${SAMPLE_SIZE}-seed-${SAMPLE_SEED}.json"
    local constraints=(D1 D2 D3); [[ "${family}" == lia ]] && constraints=(D4 D5 D6); [[ "${family}" == nra ]] && constraints=(D7 D8 D9); [[ "${family}" == nia ]] && constraints=(D10 D11 D12)
    for profile in "${QUERY_PROFILE_LIST[@]}"; do
    for constraint in "${constraints[@]}"; do for template in $(seq 1 12); do
        run_benchmark duckpgq "${dataset}" "${mode}" "${family}" "${constraint}" "${template}" "${profile}" "${DUCKPGQ_PYTHON}" "${ROOT_DIR}/src/benchmark_millennium_queries.py" --engine duckpgq --datasets "${dataset}" --arith "${family}" --query-profile "${profile}" --duckdb-path "${database}" --extension-directory "${DUCKPGQ_EXTENSION_DIR}" --data-metadata "${metadata}" --start-ids-file "${starts}" --sample-size "${SAMPLE_SIZE}" --seed "${SAMPLE_SEED}" --timeout-seconds "${QUERY_TIMEOUT_SECONDS}" --progress-every "${PROGRESS_EVERY}" || return 1
        restart_engine duckpgq || { FAILURES=$((FAILURES + 1)); return 1; }
    done; done
    aggregate_family duckpgq "${dataset}" "${mode}" "${family}" "${profile}"
    done
}

normalize_spanner_output() {
    sed -E 's/\x1B\[[0-9;?]*[[:alpha:]]//g; s/\r/\n/g'
}

spanner_import_phase() {
    local database="$1" url="$2" phase="$3" state_dir="$4"
    local state="${state_dir}/${phase}.done" op_file="${state_dir}/${phase}.op" log="${state_dir}/${phase}.log"
    mkdir -p "${state_dir}"
    if [[ -s "${state}" ]]; then
        echo "[$(timestamp)] RESUME Spanner ${phase} from ${state}"
        return 0
    fi
    local launch op status_out
    if [[ -s "${op_file}" ]]; then
        op=$(<"${op_file}")
        echo "[$(timestamp)] RESUME Spanner ${phase} operation ${op}" | tee -a "${log}"
    else
        launch=$(docker exec "${SPANNER_CONTAINER}" "${SPANNER_CLI}" databases import "${database}" --url="${url}" --format=csv --deployment-endpoint="127.0.0.1:15000" 2>&1) || { printf '%s\n' "${launch}" | tee -a "${log}"; return 2; }
        printf '%s\n' "${launch}" | tee -a "${log}"
        op=$(normalize_spanner_output <<<"${launch}" | sed -n 's/.*\(_auto_op_[A-Za-z0-9_-]*\).*/\1/p' | tail -n 1)
        [[ -n "${op}" ]] || { echo "Missing import operation ID" | tee -a "${log}"; return 2; }
        printf '%s\n' "${op}" > "${op_file}.tmp" && mv -f "${op_file}.tmp" "${op_file}"
    fi
    while :; do
        status_out=$(docker exec "${SPANNER_CONTAINER}" "${SPANNER_CLI}" operations describe --database="${database}" "${op}" --deployment-endpoint="127.0.0.1:15000" 2>&1) || { printf '%s\n' "${status_out}" | tee -a "${log}"; return 2; }
        printf '%s\n' "${status_out}" > "${state_dir}/${phase}.last"
        local normalized_status
        normalized_status=$(normalize_spanner_output <<<"${status_out}")
        if grep -Eq "^error:" <<<"${normalized_status}" && ! grep -Eq "^error:[[:space:]]*null[[:space:]]*$" <<<"${normalized_status}"; then printf '%s\n' "${normalized_status}" | tee -a "${log}"; return 2; fi
        if grep -Eq "^[[:space:]]*done:[[:space:]]*true[[:space:]]*$" <<<"${normalized_status}"; then printf '%s\n' "${status_out}" | tee -a "${log}"; printf '%s\n' "${op}" > "${state}"; return 0; fi
        sleep 2
    done
}

prepare_spanner_bundle() {
    local dataset="$1" mode="$2" asset="$3"
    local duckdb="${DATA_ROOT}/${dataset}-${mode}.duckdb"
    local bundle="${DATA_ROOT}/spanner/${dataset}-${mode}"
    local key="${asset}_$( [[ "${mode}" == "int" ]] && echo integer || echo real )"
    local marker="${bundle}/.spanner_loaded"
    local database="cpq_${key}"
    local numeric="REAL"; [[ "${mode}" == "int" ]] && numeric="INT"
    local metadata="${bundle}/metadata.json"
    mkdir -p "${DATA_ROOT}/spanner"

    if [[ -e "${bundle}" ]]; then
        [[ -f "${metadata}" && -f "${bundle}/schema.sql" && -f "${bundle}/nodes/csv-export.json" && -f "${bundle}/edges/csv-export.json" ]] || {
            echo "Spanner bundle is incomplete; refusing unsafe resume: ${bundle}" >&2; return 2;
        }
        if ! "${PROJECT_PYTHON}" - "${metadata}" "${duckdb}" "${dataset}" "${numeric}" "${database}" "${SPANNER_SHARD_ROWS}" <<'PY'
import json, pathlib, sys
meta = json.loads(pathlib.Path(sys.argv[1]).read_text())
expected = {"source_database": str(pathlib.Path(sys.argv[2]).resolve()), "dataset": sys.argv[3], "numeric_mode": sys.argv[4], "target_database": sys.argv[5], "shard_rows": int(sys.argv[6])}
actual = {"source_database": str(pathlib.Path(meta.get("source_database", "")).resolve()), "dataset": meta.get("dataset"), "numeric_mode": meta.get("numeric_mode"), "target_database": meta.get("target_database"), "shard_rows": (meta.get("native_import") or {}).get("shard_rows")}
if actual != expected:
    print(f"Spanner bundle metadata mismatch: expected={expected} actual={actual}", file=sys.stderr); raise SystemExit(1)
PY
        then return 2; fi
        if ! docker exec "${SPANNER_CONTAINER}" "${SPANNER_CLI}" databases list --deployment-endpoint="127.0.0.1:15000" 2>/dev/null | awk -v db="${database}" '$1 == db {found=1} END {exit !found}'; then
            echo "Spanner bundle exists but target database is missing; refusing unsafe resume: ${database}" >&2; return 2
        fi
        echo "[$(timestamp)] RESUME existing Spanner bundle ${bundle}"
    else
        "${PROJECT_PYTHON}" "${ROOT_DIR}/src/prepare_spanner_omni_import.py" --database "${duckdb}" --output "${bundle}" --numeric-mode "${numeric}" --file-prefix "file:///spanner/import/${key}" --dataset "${dataset}" --target-database "${database}" --shard-rows "${SPANNER_SHARD_ROWS}" || return 2
        docker exec "${SPANNER_CONTAINER}" mkdir -p "/spanner/import/${key}/nodes" "/spanner/import/${key}/edges" || return 2
        docker cp "${bundle}/schema.sql" "${SPANNER_CONTAINER}:/spanner/import/${key}/schema.sql" || return 2
        docker cp "${bundle}/metadata.json" "${SPANNER_CONTAINER}:/spanner/import/${key}/metadata.json" || return 2
        docker cp "${bundle}/nodes/." "${SPANNER_CONTAINER}:/spanner/import/${key}/nodes/" || return 2
        docker cp "${bundle}/edges/." "${SPANNER_CONTAINER}:/spanner/import/${key}/edges/" || return 2
        if ! docker exec "${SPANNER_CONTAINER}" "${SPANNER_CLI}" databases create "${database}" --deployment-endpoint="127.0.0.1:15000"; then
            echo "[$(timestamp)] FATAL database creation failed for ${database}; no marker permits reuse. Inspect/remove the partial database manually." >&2; return 2
        fi
        "${PROJECT_PYTHON}" "${ROOT_DIR}/src/apply_spanner_omni_schema.py" --schema "${bundle}/schema.sql" --database "${database}" --endpoint 127.0.0.1:15000 --project default --instance default || return 2
    fi
    local schema_marker="${bundle}/.schema.done"
    if [[ ! -s "${schema_marker}" ]]; then
        local tables_out graph_out
        if ! tables_out=$(docker exec "${SPANNER_CONTAINER}" "${SPANNER_CLI}" sql --database="${database}" --deployment-endpoint="127.0.0.1:15000" --execute="SELECT table_name FROM information_schema.tables WHERE table_name IN ('cpq_nodes','cpq_edges')" 2>/dev/null); then
            echo "Unable to verify Spanner tables; refusing unsafe resume: ${database}" >&2; return 2
        fi
        if ! graph_out=$(docker exec "${SPANNER_CONTAINER}" "${SPANNER_CLI}" sql --database="${database}" --deployment-endpoint="127.0.0.1:15000" --execute="SELECT PROPERTY_GRAPH_NAME FROM INFORMATION_SCHEMA.PROPERTY_GRAPHS WHERE PROPERTY_GRAPH_NAME='cpq_graph'" 2>/dev/null); then
            echo "Unable to verify Spanner property graph; refusing unsafe resume: ${database}" >&2; return 2
        fi
        if printf '%s\n' "${tables_out}" | grep -q cpq_nodes && printf '%s\n' "${tables_out}" | grep -q cpq_edges; then
            if ! printf '%s\n' "${graph_out}" | grep -q cpq_graph; then
                local graph_schema="${bundle}/.graph-schema.sql"
                sed -n '/CREATE PROPERTY GRAPH/,$p' "${bundle}/schema.sql" > "${graph_schema}"
                "${PROJECT_PYTHON}" "${ROOT_DIR}/src/apply_spanner_omni_schema.py" --schema "${graph_schema}" --database "${database}" --endpoint 127.0.0.1:15000 --project default --instance default || return 2
            fi
        elif [[ -z "${tables_out}" ]]; then
            "${PROJECT_PYTHON}" "${ROOT_DIR}/src/apply_spanner_omni_schema.py" --schema "${bundle}/schema.sql" --database "${database}" --endpoint 127.0.0.1:15000 --project default --instance default || return 2
        else
            echo "Spanner schema is partially present; refusing unsafe retry: ${database}" >&2; return 2
        fi
        printf '%s\n' "$(timestamp)" > "${schema_marker}.tmp" && mv -f "${schema_marker}.tmp" "${schema_marker}"
    fi
    if [[ -f "${marker}" ]]; then return 0; fi
    echo "[$(timestamp)] IMPORT Spanner nodes ${dataset}/${mode} shard_rows=${SPANNER_SHARD_ROWS}"
    spanner_import_phase "${database}" "file:///spanner/import/${key}/nodes" nodes "${bundle}/.import-state" || return 2
    echo "[$(timestamp)] IMPORT Spanner edges ${dataset}/${mode} shard_rows=${SPANNER_SHARD_ROWS}"
    spanner_import_phase "${database}" "file:///spanner/import/${key}/edges" edges "${bundle}/.import-state" || return 2
    return 0
}

spanner_preflight() {
    local dataset="$1" mode="$2" asset="$3"
    local database="cpq_${asset}_$( [[ "${mode}" == "int" ]] && echo integer || echo real )"
    prepare_spanner_bundle "${dataset}" "${mode}" "${asset}" || return 1
    local key="${dataset}/${mode}"
    if [[ -n "${SPANNER_PREFLIGHT_DONE[${key}]:-}" ]]; then
        [[ -z "${SPANNER_PREFLIGHT_FAILED[${key}]:-}" ]]
        return $?
    fi
    SPANNER_PREFLIGHT_DONE[${key}]=1
    if [[ "${SPANNER_SKIP_NATIVE_COUNT_PREFLIGHT}" == 1 ]]; then
        # prepare_spanner_bundle has already checked the database and waited for
        # both import operations; large-table COUNT(*) is not needed to run queries.
        echo "[$(timestamp)] SKIP native count preflight Spanner Omni ${dataset}/${mode}"
        status preflight spanner "${dataset}" "${mode}" all 0 skipped-native-counts
        return 0
    fi
    local metadata="${DATA_ROOT}/${dataset}-${mode}.metadata.json"
    local suffix=""
    if [[ "${mode}" == "int" ]]; then suffix="-integer"; fi
    local family="lra"
    [[ "${mode}" == "int" ]] && family="lia"
    local phase_log="${LOG_ROOT}/spanner-preflight-${dataset}-${mode}.log"
    echo "[$(timestamp)] PREFLIGHT Spanner Omni ${dataset}/${mode}"
    if ! "${PROJECT_PYTHON}" "${ROOT_DIR}/src/benchmark_millennium_queries.py" \
        --validate-only --engine spanner --datasets "${dataset}" --arith "${family}" \
        --spanner-database "${database}" \
        --spanner-container "${SPANNER_CONTAINER}" \
        --spanner-metadata "${DATA_ROOT}/spanner/${dataset}-${mode}/metadata.json" \
        --timeout-seconds "${QUERY_TIMEOUT_SECONDS}" 2>&1 | tee "${phase_log}"; then
        SPANNER_PREFLIGHT_FAILED[${key}]=1
        FAILURES=$((FAILURES + 1))
        status preflight spanner "${dataset}" "${mode}" all 2 "${phase_log}"
        return 1
    fi
    status preflight spanner "${dataset}" "${mode}" all 0 "${phase_log}"
    python3 -c 'import json, pathlib, sys, time; p=pathlib.Path(sys.argv[1]); m=json.loads(p.read_text()); m["native_validated_at"]=time.time(); m["database"]=sys.argv[2]; pathlib.Path(sys.argv[3]).write_text(json.dumps(m, indent=2)+"\n")' "${DATA_ROOT}/spanner/${dataset}-${mode}/metadata.json" "${database}" "${DATA_ROOT}/spanner/${dataset}-${mode}/.spanner_loaded"
    return 0
}

run_spanner_family() {
    local dataset="$1" mode="$2" family="$3" asset="$4"
    local database="cpq_${asset}_$( [[ "${mode}" == "int" ]] && echo integer || echo real )"
    spanner_preflight "${dataset}" "${mode}" "${asset}" || return 1
    local starts="${FROZEN_STARTS_DIR:-${DATA_ROOT}}/${dataset}.starts-${SAMPLE_SIZE}-seed-${SAMPLE_SEED}.json"
    local constraints=(D1 D2 D3); [[ "${family}" == lia ]] && constraints=(D4 D5 D6); [[ "${family}" == nra ]] && constraints=(D7 D8 D9); [[ "${family}" == nia ]] && constraints=(D10 D11 D12)
    for profile in "${QUERY_PROFILE_LIST[@]}"; do
    for constraint in "${constraints[@]}"; do for template in $(seq 1 12); do
        run_benchmark spanner "${dataset}" "${mode}" "${family}" "${constraint}" "${template}" "${profile}" "${PROJECT_PYTHON}" "${ROOT_DIR}/src/benchmark_millennium_queries.py" --engine spanner --datasets "${dataset}" --arith "${family}" --query-profile "${profile}" --spanner-database "${database}" --spanner-container "${SPANNER_CONTAINER}" --spanner-metadata "${DATA_ROOT}/spanner/${dataset}-${mode}/metadata.json" --spanner-max-hops "${SPANNER_MAX_HOPS}" --start-ids-file "${starts}" --sample-size "${SAMPLE_SIZE}" --seed "${SAMPLE_SEED}" --timeout-seconds "${QUERY_TIMEOUT_SECONDS}" --progress-every "${PROGRESS_EVERY}" || return 1
        restart_engine spanner "${database}" || return 1
    done; done
    aggregate_family spanner "${dataset}" "${mode}" "${family}" "${profile}"
    done
}

neo4j_import() {
    local dataset="$1" mode="$2" asset="$3"
    local suffix=""
    if [[ "${mode}" == "int" ]]; then suffix="-integer"; fi
    local bundle="${asset}${suffix}"
    local phase_log="${LOG_ROOT}/neo4j-import-${dataset}-${mode}.log"
    local starts="${FROZEN_STARTS_DIR:-${DATA_ROOT}}/${dataset}.starts-${SAMPLE_SIZE}-seed-${SAMPLE_SEED}.json"
    local metadata="${DATA_ROOT}/${dataset}-${mode}.metadata.json"
    local extra=()
    case "${dataset}" in
        paradise) extra+=(--skip-bad-relationships) ;;
        icij-leak) extra+=(--skip-bad-relationships --multiline-fields) ;;
        ldbc10) extra+=(--skip-duplicate-nodes --skip-bad-relationships --bad-tolerance 5000000) ;;
    esac
    echo "[$(timestamp)] IMPORT Neo4j ${dataset}/${mode} from ${bundle}"
    "${PROJECT_PYTHON}" "${ROOT_DIR}/src/import_with_neo4j_admin.py" "${bundle}" \
        --compose-file "${COMPOSE_FILE}" --heap-size 4G --threads 16 \
        --max-off-heap-memory 8G --high-parallel-io on --wait-timeout 600 \
        --expected-metadata "${metadata}" --start-ids-file "${starts}" \
        "${extra[@]}" 2>&1 | tee "${phase_log}"
    local code=${PIPESTATUS[0]}
    if [[ ${code} -ne 0 ]]; then FAILURES=$((FAILURES + 1)); fi
    status import neo4j "${dataset}" "${mode}" all "${code}" "${phase_log}"
    return "${code}"
}

run_neo4j_family() {
    local dataset="$1" mode="$2" family="$3"
    local metadata="${DATA_ROOT}/${dataset}-${mode}.metadata.json"
    local starts="${FROZEN_STARTS_DIR:-${DATA_ROOT}}/${dataset}.starts-${SAMPLE_SIZE}-seed-${SAMPLE_SEED}.json"
    local constraints=(D1 D2 D3); [[ "${family}" == lia ]] && constraints=(D4 D5 D6); [[ "${family}" == nra ]] && constraints=(D7 D8 D9); [[ "${family}" == nia ]] && constraints=(D10 D11 D12)
    for profile in "${QUERY_PROFILE_LIST[@]}"; do
    for constraint in "${constraints[@]}"; do for template in $(seq 1 12); do
        run_benchmark neo4j "${dataset}" "${mode}" "${family}" "${constraint}" "${template}" "${profile}" "${PROJECT_PYTHON}" "${ROOT_DIR}/src/benchmark_millennium_queries.py" --engine neo4j --datasets "${dataset}" --arith "${family}" --query-profile "${profile}" --uri bolt://localhost:17687 --user neo4j --password password --database neo4j --data-metadata "${metadata}" --start-ids-file "${starts}" --sample-size "${SAMPLE_SIZE}" --seed "${SAMPLE_SEED}" --timeout-seconds "${QUERY_TIMEOUT_SECONDS}" --progress-every "${PROGRESS_EVERY}" || return 1
        restart_engine neo4j neo4j || { FAILURES=$((FAILURES + 1)); return 1; }
    done; done
    aggregate_family neo4j "${dataset}" "${mode}" "${family}" "${profile}"
    done
}

require_file "${PROJECT_PYTHON}"
require_file "${DUCKPGQ_PYTHON}"
if engine_enabled duckpgq; then
    require_file "${DUCKPGQ_EXTENSION_DIR}/v${DUCKPGQ_EXTENSION_VERSION}/${DUCKPGQ_PLATFORM}/duckpgq.duckdb_extension"
fi
require_file "${COMPOSE_FILE}"
require_dir "${ROOT_DIR}/neo4j/import"
command -v docker >/dev/null || { echo "docker is required"; exit 2; }
if engine_enabled spanner; then
    if docker inspect "${SPANNER_CONTAINER}" >/dev/null 2>&1; then
        if [[ "$(docker inspect --format "{{.State.Running}}" "${SPANNER_CONTAINER}")" == true ]]; then
            echo "[$(timestamp)] Reusing running Spanner Omni container ${SPANNER_CONTAINER}"
        else
            echo "[$(timestamp)] Starting existing Spanner Omni container ${SPANNER_CONTAINER}"
            docker start "${SPANNER_CONTAINER}"
        fi
    else
        docker compose -f "${COMPOSE_FILE}" up -d spanneromni
    fi
    if ! docker inspect --format "{{.State.Running}}" "${SPANNER_CONTAINER}" 2>/dev/null | grep -qx true; then echo "Spanner Omni container ${SPANNER_CONTAINER} is not running; start it with docker compose -f ${COMPOSE_FILE} up -d spanneromni"; exit 2; fi
    for _health_try in $(seq 1 60); do [[ "$(docker inspect --format "{{.State.Health.Status}}" "${SPANNER_CONTAINER}" 2>/dev/null)" == healthy ]] && break; sleep 1; done
    if [[ "$(docker inspect --format "{{.State.Health.Status}}" "${SPANNER_CONTAINER}" 2>/dev/null)" != healthy ]]; then echo "Spanner Omni healthcheck did not become healthy"; exit 2; fi
    # Establish a clean baseline for the restart protocol while preserving volumes.
    restart_engine spanner || exit 2
fi
if engine_enabled neo4j && docker inspect cpq-millennium-full-neo4j >/dev/null 2>&1; then
    restart_engine neo4j || exit 2
fi
if engine_enabled duckpgq; then
    DUCK_VERSION="$(${DUCKPGQ_PYTHON} -c 'import duckdb; print(duckdb.__version__)')"
    if [[ "${DUCK_VERSION}" != "1.4.4" ]]; then
        echo "[$(timestamp)] FATAL DuckDB 1.4.4 required, found ${DUCK_VERSION}"
        exit 2
    fi
fi

# Small datasets first, then the two large datasets, so useful results appear early.
DATASET_ORDER="${DATASET_ORDER:-ldbc01 paradise icij-leak pokec ldbc10 telecom}"
if [[ -n "${DATASET_FILTER:-}" ]]; then
    DATASET_ORDER="${DATASET_FILTER}"
fi
read -r -a DATASETS <<< "${DATASET_ORDER}"
for dataset in "${DATASETS[@]}"; do
    case "${dataset}" in
        pokec|ldbc01|ldbc10|icij-leak|paradise|telecom) ;;
        *) echo "Invalid dataset '${dataset}'; expected pokec, ldbc01, ldbc10, icij-leak, paradise, or telecom" >&2; exit 2 ;;
    esac
done
ENGINE_COUNT=3
[[ "${ENGINE_FILTER}" != all ]] && ENGINE_COUNT=1
LOGICAL_QUERIES=$((ENGINE_COUNT * ${#DATASETS[@]} * 4 * 3 * 12 * ${#QUERY_PROFILE_LIST[@]} * SAMPLE_SIZE))
echo "[$(timestamp)] START Millennium full benchmark"
echo "logical_queries=${LOGICAL_QUERIES} engines=${ENGINE_COUNT} datasets=${#DATASETS[@]} constraints=12 profiles=${QUERY_PROFILES} templates=12 starts=${SAMPLE_SIZE}"
echo "engine_filter=${ENGINE_FILTER}"
echo "requested_path_mode=unbounded spanner_path_mode=bounded_approximation spanner_max_hops=${SPANNER_MAX_HOPS} timeout_seconds=${QUERY_TIMEOUT_SECONDS} seed=${SAMPLE_SEED}"
echo "results=${RESULTS_ROOT}"
for dataset in "${DATASETS[@]}"; do
    asset="$(dataset_asset_name "${dataset}")"
    real_source="$(real_qm "${dataset}")"
    int_source="$(integer_qm "${dataset}")"
    if ! prepared_is_valid "${DATA_ROOT}/${dataset}-real.duckdb" "${DATA_ROOT}/${dataset}-real.metadata.json" "${DATA_ROOT}/${dataset}-real.duckdb.ready" "${dataset}" real; then
        require_file "${real_source}"
    fi
    if ! prepared_is_valid "${DATA_ROOT}/${dataset}-int.duckdb" "${DATA_ROOT}/${dataset}-int.metadata.json" "${DATA_ROOT}/${dataset}-int.duckdb.ready" "${dataset}" int; then
        require_file "${int_source}"
    fi
    if engine_enabled neo4j || engine_enabled spanner; then
        require_file "${ROOT_DIR}/neo4j/import/${asset}/manifest.json"
        require_file "${ROOT_DIR}/neo4j/import/${asset}-integer/manifest.json"
    fi

    if ! prepare_database "${dataset}" real "${real_source}" lra; then continue; fi
    if ! prepare_database "${dataset}" int "${int_source}" lia; then continue; fi
    if ! prepare_starts "${dataset}"; then exit 2; fi

    if engine_enabled duckpgq; then
        if ! run_duckpgq_family "${dataset}" real lra; then exit 1; fi
        if ! run_duckpgq_family "${dataset}" real nra; then exit 1; fi
        if ! run_duckpgq_family "${dataset}" int lia; then exit 1; fi
        if ! run_duckpgq_family "${dataset}" int nia; then exit 1; fi
    fi

    if engine_enabled spanner; then
        if ! run_spanner_family "${dataset}" real lra "${asset}"; then exit 1; fi
        if ! run_spanner_family "${dataset}" real nra "${asset}"; then exit 1; fi
        if ! run_spanner_family "${dataset}" int lia "${asset}"; then exit 1; fi
        if ! run_spanner_family "${dataset}" int nia "${asset}"; then exit 1; fi
    fi

    if engine_enabled neo4j; then
        if ! neo4j_import "${dataset}" real "${asset}"; then exit 1; fi
        if ! run_neo4j_family "${dataset}" real lra; then exit 1; fi
        if ! run_neo4j_family "${dataset}" real nra; then exit 1; fi
        if ! neo4j_import "${dataset}" int "${asset}"; then exit 1; fi
        if ! run_neo4j_family "${dataset}" int lia; then exit 1; fi
        if ! run_neo4j_family "${dataset}" int nia; then exit 1; fi
    fi
done

if [[ ${FAILURES} -ne 0 ]]; then
    echo "[$(timestamp)] FINISHED with ${FAILURES} failed batches"
    status finished all all all all 1 "${RESULTS_ROOT}"
    exit 1
fi
echo "[$(timestamp)] FINISHED Millennium full benchmark"
status finished all all all all 0 "${RESULTS_ROOT}"
exit 0
