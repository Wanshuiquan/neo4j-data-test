# REMP 译后查询一致性测试

本目录**不实现翻译**。测试把生成程序产出的 GQL、Cypher、SQL/PGQ 查询原样交给目标执行器，比较它们与 MillenniumDB 执行原始 REMP 查询的实际结果。不替换 guard、不展开成固定跳数、不修改生成的查询，也不用 expected CSV 生成目标答案。

## 当前状态

- 自动发现 MillenniumDB 的所有 `test_suites/data_test*` 中 `.qm` 和 `.mql` 文件；同一 suite 内每个图与每条查询配对，包括额外图。目前是 **9 个图文件、82 个查询文件、106 个图—查询组合**。
- 三目标完整运行应有 **318 项比较**。缺译文、无执行器、超时、执行失败、列或结果不一致均不计通过，`check` 返回非零。
- 已实际运行 106 项 MDB 源查询。三个主图案例与其旧 CSV 不一致，详见 `evidence/mdb-baseline-20261202.json`。CSV 仅作附加诊断，实际 MDB 输出才是本任务的基线。
- 用户尚未选定生成程序和目标引擎。**尚未验证三目标的 318 项原生执行一致性。** 单元测试中的模拟执行器只验证测试流程，不是目标引擎证据。

## 运行

以下命令从研究工作区根目录执行；脚本自身不依赖当前目录。标准库足以执行发现、MDB 基线和外部适配器协议。单元测试和可选 DuckDB 执行器依赖 `requirements-test.txt`。

```bash
python3 neo4j-evaluation/test/agree/run.py inventory --output /tmp/agree-inventory
python3 neo4j-evaluation/test/agree/run.py baseline --output /tmp/agree-baseline
python3 neo4j-evaluation/test/agree/run.py check --config /absolute/path/config.json --output /tmp/agree-check
```

每次使用新的输出目录；已有 `manifest.json` 或 `report.json` 时拒绝覆盖。`--millennium` 和 `--mdb` 可指定源码目录和二进制，默认自动定位当前工作区。`--timeout` 是单条 MDB 查询的超时秒数。无 `ORDER BY` 的本语料默认忽略行顺序；需要行顺序一致时使用 `--ordered`。

`inventory` 仅生成清单。`baseline` 只运行 MDB，成功退出不代表目标一致。`check` 仅在全部 106×3 比较通过时退出 0；未通过为 1，配置或发现错误为 2。报告中 `all_targets_agree` 仅在完整 `check` 成功时为真。

## 接入方式一：已生成的查询文件

`manifest.json` 中每个 `case_id` 对应一个文件夹。例如：

```text
generated/
  data_test_lia/data_test_lia/queries/case4/
    gql.query
    cypher.query
    sqlpgq.json
```

每个目标必须恰有一个 `<target>.query` 或 `<target>.json`。`.query` 是原始查询文本；`.json` 使用下述生成器响应协议，适合带参数或装载脚本的查询。

```bash
python3 neo4j-evaluation/test/agree/run.py check \
  --queries /absolute/path/generated \
  --config /absolute/path/executors.json \
  --output /tmp/agree-from-files
```

文件模式优先使用输入文件，不调用生成器；缺失时直接失败，不另行翻译。生成文件可以供多个相同源查询使用，但必须给每个图—查询组合提供入口，以便完整审计覆盖。

## 接入方式二：生成命令

复制 `config.example.json` 并替换其中绝对路径。`generator` 可为全局命令，也可放在某个 `targets.<target>` 下覆盖全局命令；`executor` 按目标配置。命令使用 `argv` 数组，**不通过 shell**；相对路径按调用 runner 的工作目录解释，推荐全部使用绝对路径。连接密码应由执行器从环境变量读取，避免写进配置或查询。

每次生成命令从 stdin 接收一个 JSON：

```json
{
  "case_id": "data_test_lia/data_test_lia/queries/case4",
  "target": "gql",
  "source_query": "原始 MQL 文本",
  "query_path": "/absolute/path/case4.mql",
  "graph_path": "/absolute/path/data_test_lia.qm",
  "source_sha256": "源查询哈希",
  "graph_sha256": "源图哈希"
}
```

stdout 必须只输出一个 JSON，诊断信息写 stderr。成功响应例如：

```json
{"query": "生成程序给出的完整原生查询", "params": {}}
```

也可使用 `{"query_file":"/absolute/path/generated.gql"}`，与 `query` 二选一。可选字段：

- `params`：参数对象，执行器必须原样绑定。
- `setup_sql` 或 `setup_file`：装载原图所需的准备语句或绝对文件路径，两者互斥。也可用 `setup_files`，但执行器必须明确支持，不能忽略。
- `columns`：供执行器使用的列类型说明对象；测试层不会据此删除、重排或重命名返回列。

生成器不会收到 MDB 结果、CSV 期望值或任何正确答案字段。该接口只隔离数据流，并不把外部程序沙箱化；应使用可信的生成器和执行器。为可复现运行，生成程序自身的版本也应固定。

## 执行器协议与图装载

执行器从 stdin 接收同一来源信息，加上 `query` 以及可选参数和 setup 字段。它负责把 `graph_path` 指向的原图装载到**独立测试数据库**、执行所给查询原文，再输出：

```json
{
  "engine": "实际引擎及版本",
  "target": "gql",
  "columns": ["e", "p"],
  "rows": [["[(P1)-[:friend]->(P4)-[:friend]->(P5)-[:friend]->(P6)]", 56]]
}
```

执行器的 `target`/`dialect` 若提供，必须匹配请求目标。图导入需保留节点标识、标签、属性、边方向、重边以及指向字面量的属性边。不要复用含有其他测试数据的数据库；不要清空用户现有数据库。SQL/PGQ 执行器可用宿主 SQL，但纯 GQL 执行器不能用 SQL 或 Cypher 执行后冒称 GQL。

`native_sql.py --protocol` 是可选的 DuckDB 执行器：读取 setup 和 query 原文，在新的内存数据库执行。SQL/PGQ 模式需要安装兼容的 DuckPGQ 扩展，可通过 `AGREE_DUCKPGQ_EXTENSION` 指定本地扩展；缺失时报错，不自动下载，也不回退成普通 SQL。图表 schema 必须由生成程序或其装载适配器提供，测试不假定任意译后查询都采用同一种 schema。提供的 `load_graph` 辅助函数仅用于显式选择本模块 schema 的适配器，不会自动改写图或查询。

## 比较规则与产物

- 列名与列序必须一致，所有返回列均比较。
- 默认比较完整行的多重集合，重复次数保留；不能将其改成端点集合或仅比较非空。
- 数值仅消除表示差异，例如 `56` 与 `56.0`；不使用误差容限。
- 路径和参数见证照常比较。MDB 的 DFS 路径与 Z3 模型可能并非唯一，因此合法但不同的见证仍报 `mismatch`，不会自动升级为一致。
- 目标节点可返回 `{"type":"node","id":"P1"}`；目标路径可返回 `{"type":"path","nodes":["P3","P1"],"edges":[{"label":"friend","direction":"in"}]}`。路径按源 CSV 可观察的表示比较；源 CSV 未暴露的重边身份不在该比较中。
- `null`、空字符串和文本 `"null"` 不会自动混同；执行器需准确映射源引擎的可观察值。

每次运行保存 `manifest.json`、`report.json`、每例源查询、实际 `mdb.csv`/`mdb.json`、目标查询及哈希、目标结果、比较详情、生成／执行器 stdout/stderr 和 MDB 导入／服务器日志。失败时保留证据。

```bash
python3 -m pip install -r neo4j-evaluation/test/agree/requirements-test.txt
python3 -m pytest -q neo4j-evaluation/test/agree
```
