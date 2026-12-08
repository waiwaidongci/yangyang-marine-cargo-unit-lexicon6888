# yangyang-marine-cargo-unit-lexicon

海运舱单计量缩写和箱型进入服务后，由海运报关量词查询与词典生效流程输出带失配审查的申报单位释义。 业务对象、数据边界和运维流程见[业务说明](DOMAIN.md)。

## 本地运行

```sh
python3 --version
python3 -m unittest
python3 -m service actions
python3 -m service --db state/demo.sqlite3 demo
python3 -m service --db state/demo.sqlite3 audit
python3 -m service --db state/demo.sqlite3 snapshot state/demo-backup.sqlite3
python3 -m service inspect-snapshot state/demo-backup.sqlite3
python3 -m service --db state/live.sqlite3 serve
python3 -m service --db state/shift.sqlite3 plan-shift-review --input fixtures/evening-shift-roster.json
```

使用 Python 3.11.2。已有 pytest 的环境也可以运行 `pytest -q`。`demo` 读取 `fixtures/demo.json` 并校验每一步的响应。首次演示使用新的 SQLite 路径，下一次完整演示可换一个路径。每个业务动作都是 CLI 子命令，可用 `--input` 接收 JSON 文件或标准输入。`snapshot` 如遇同名目标会返回结构化冲突，`inspect-snapshot --sha256` 可核对预期摘要。

晚班交班台的三席复核名单由 `plan-shift-review`（别名 `shift-review-roster`）编排：连续两班未复核与“已失效且现行规则不可签”两类各保底至少一席；两类候选均超过一席时，余席按等待时长降序、失效范围降序、编号升序确定性选取；停用规则 `deactivation-v2` 更新后，已失效解释一律不能标为可签；同一 `shift_id` 的名单首次采用后持久化，同班重试（含重启）名单与顺序保持一致。2026-12-08 晚班实际采用的三笔清单、六笔未入选原因与验证记录见[晚班名单报告](docs/SHIFT-HANDOVER-2026-12-08.md)，候选数据包为 `fixtures/evening-shift-roster.json`。

## 容器运行

```sh
docker compose up -d --build --wait
docker compose exec api python3 -m service demo
docker compose exec api python3 -m service audit
curl -fsS http://127.0.0.1:19801/health
docker compose down
```

Compose 默认绑定本机端口 19801，可用 `API_PORT` 覆盖。`SEARCH_DB` 指定本地 SQLite 路径，容器默认使用 `/data/service.sqlite3`。`docker compose down` 保留命名卷。容器内 CLI 和 HTTP 共享该卷。新库演示前可用 `docker compose exec api python3 -m service --db /data/second-demo.sqlite3 demo` 显式选择另一份数据库。

## 目录结构

```text
service/             业务服务包
  __main__.py       运行 python3 -m service 的入口
  cli.py            argparse 子命令及 JSON 输入
  application.py    事务分发、重试回执和审计记录
  http_api.py       ThreadingHTTPServer 接口与错误响应
  storage.py        建表、SQLite WAL 和事务管理
  maintenance.py   SQLite 快照与摘要校验命令
  snapshot.py      复制已提交状态并原子发布备份文件
  snapshot_report.py  备份完整性、摘要与表行数
  domain/           持久化业务状态、约束和计算
    decisions.py       Capture the operator's observed result and safely replay current evidence.
    journal.py         Prepare evidence packets and append immutable publication events.
    postings.py        Build structured posting keys incrementally from admitted evidence mutations.
    semantics.py       Interpret cargo line quantities by equipment, dimensions and unit regulation.
    withdrawals.py     Maintain corrective incident overlays separately from immutable releases.
    shift_roster.py    Evening-shift three-slot roster: category guarantees, wait/scope tie-break, retry-stable adoption.
    workflow.py        Wire publication, operator review and online evidence retrieval.
tests/               领域规则、持久化、HTTP 与 CLI 的回归测试
fixtures/            演示步骤及可复用业务示例输入（含晚班名单数据包）
docs/                API、运维、业务操作步骤与晚班名单报告
examples/            可执行的 HTTP 请求样例
Dockerfile           Python 3.11.2 slim 镜像构建
compose.yaml         本机 API 服务、健康检查和 SQLite 命名卷
requirements.txt     依赖清单
pyproject.toml       Python 版本及项目元数据
Makefile             test、demo 和 run 快捷命令
```

## 操作资料

- [HTTP 接口](docs/API.md)与[HTTP 示例请求](examples/actions.http)
- [端到端演示](docs/SCENARIO.md)
- [晚班复核名单报告（2026-12-08）](docs/SHIFT-HANDOVER-2026-12-08.md)
- [备份与恢复](docs/OPERATIONS.md)
