# neo4j-evaluation Agent & Cloud Data Guide

本目录包含 VLDB 2027 论文的三套对比基线系统评测框架：**DuckPGQ (SQL/PGQ)**、**Neo4j (Cypher)** 与 **Spanner Omni (GQL)**。

---

## 1. GCS 云端数据库快照

- **GCP Project**: `project-b9602242-9e24-4df7-a2b`
- **GCS Bucket**: `gs://vldb2027-cpqdata`（Region: `europe-west4`，Standard，Uniform 访问控制）
- **恢复总览文档**: `gs://vldb2027-cpqdata/README_RESTORE.md`

### 本仓库相关目录

| GCS 路径 | 内容说明 | 对象数 | GCS 占用 |
|---|---|---:|---:|
| `gs://vldb2027-cpqdata/spanner/` | `spanner_omni_volume.tar.zst`（全部 12 个已导入库实时数据卷，已剔除 `import/*` 与 `logs/*`）+ `spanner_import_markers.tar.zst` + `MANIFEST.json` | 3 | **30.03 GiB** |
| `gs://vldb2027-cpqdata/neo4j-import/` | 全部 12 个 Neo4j CSV 导入包（6 数据集 × real/int，均含各自 `manifest.json`/`load.cypher`）+ `MANIFEST.json` | 13 | **24.48 GiB** |
| `gs://vldb2027-cpqdata/duckpgq/` | 6 个按数据集打包的 `.tar.zst`（各含 real/int `.duckdb`、`.metadata.json`、`.ready`）+ `MANIFEST.json` | 7 | **2.92 GiB** |
| `gs://vldb2027-cpqdata/extensions/` | `v1.4.4/linux_amd64/duckpgq.duckdb_extension` | 1 | **31.83 MiB** |
| `gs://vldb2027-cpqdata/starts/` | 全部 13 个跨引擎共享起点 JSON（`*.starts-{5,10,100}-seed-0.json`） | 13 | **8.35 KiB** |

---

## 2. GCP VM 恢复命令与各引擎使用注意

### DuckPGQ (`DuckDB 1.4.4`)
- **版本锁死**：必须使用 **`duckdb==1.4.4`** 环境与配套扩展，切勿使用 DuckDB 1.5.x（加载扩展会崩溃）。
- **恢复示例（以 `pokec` 为例）**：
  ```bash
  mkdir -p runs/.millennium-full/data ~/.duckdb/extensions/v1.4.4/linux_amd64
  gcloud storage cp gs://vldb2027-cpqdata/duckpgq/pokec-duckpgq.tar.zst /tmp/
  tar -I zstd -xf /tmp/pokec-duckpgq.tar.zst -C runs/.millennium-full/data
  gcloud storage cp gs://vldb2027-cpqdata/starts/pokec.starts-*.json runs/.millennium-full/data/
  gcloud storage cp gs://vldb2027-cpqdata/extensions/v1.4.4/linux_amd64/duckpgq.duckdb_extension \
    ~/.duckdb/extensions/v1.4.4/linux_amd64/
  ```
- 运行评测时传 `--extension-directory ~/.duckdb/extensions`（或实际扩展目录）。
- 邻接表建立（`adjacency_build_ms`）与递归查询执行（`query_execution_ms`）已分开计时，`duration_ms = adjacency_build_ms + query_execution_ms`（不含 `DROP TABLE` 清理时间）。

### Neo4j (`neo4j:5.26-community`)
- **镜像无需自推**：GCP VM 直接 `docker pull neo4j:5.26-community`。
- **恢复与导入**：解压对应 CSV 包到 `neo4j/import/` 后，使用 `src/import_with_neo4j_admin.py` 导入。
  ```bash
  mkdir -p neo4j/import
  gcloud storage cp gs://vldb2027-cpqdata/neo4j-import/soc-pokec.tar.zst /tmp/
  tar -I zstd -xf /tmp/soc-pokec.tar.zst -C neo4j/import
  ```
- **ICIJ 特别注意**：导入 `icij-leak*` 和 `icij-paradise*` 时，**务必参照 `scripts/run_millennium_full.sh` 传入 `--expected-metadata`**，确保 `valid_until` 描述文本按规则提取为末尾年份并补齐 `N` 前缀，与 MDB/DuckPGQ/Spanner 保持数值语义一致。

### Spanner Omni (`us-docker.pkg.dev/spanner-omni/images/spanner-omni:2026.r2.1-beta`)
- **镜像无需自推**：GCP VM 直接从 Google 官方仓库拉取 `us-docker.pkg.dev/spanner-omni/images/spanner-omni:2026.r2.1-beta`。
- **数据卷还原必须补建 `import/` 与 `logs/` 空目录**：
  ```bash
  docker volume create neo4j-evaluation_millennium_full_spanner
  gcloud storage cp \
    gs://vldb2027-cpqdata/spanner/spanner_omni_volume.tar.zst \
    gs://vldb2027-cpqdata/spanner/spanner_import_markers.tar.zst /tmp/
  zstd -dc /tmp/spanner_omni_volume.tar.zst | docker run --rm -i \
    -v neo4j-evaluation_millennium_full_spanner:/vol alpine \
    sh -c 'mkdir -p /vol/import /vol/logs && tar -C /vol -xf -'
  mkdir -p runs/.millennium-full/data/spanner
  tar -I zstd -xf /tmp/spanner_import_markers.tar.zst -C runs/.millennium-full/data/spanner
  ```
- Spanner Omni 容器使用 `network_mode: host`（占用 `15000..15025`），切勿与同机其他 Spanner 实例冲突。

### 通用评测规范
1. **计时与超时口径**：四套系统均采用客户端端到端计时（`timing_scope="client_end_to_end"`），超时严格以服务端/引擎超时报错为准（无客户端时长启发式覆盖，DuckPGQ OOM 记为 `status="error"`，无多分支客户端 `case_budget_exhausted` 截断）。
2. **数值语义默认模式**：`src/benchmark_millennium_queries.py` 与 `scripts/run_millennium_full.sh` 默认使用 `--register-semantics intended`，保留浮点寄存器值，与修复后的 MillenniumDB `double` 寄存器完全对齐。
3. **云端硬件与 I/O**：VM 与 Bucket 保持同区（`europe-west4`），数据挂宿主机高速 SSD（避免容器 overlayfs），同一台 VM 内四套引擎严格串行运行。

完整全引擎云端清单与校验信息见 `../review/data-cloud.md`。
