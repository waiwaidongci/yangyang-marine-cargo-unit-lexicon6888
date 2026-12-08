# 晚班交班台 · 冷藏舱单释义复核名单（2026-12-08 晚班）

> 班次标识：`2026-12-08-evening`
> 现行规则：`deactivation-v2`（停用规则更新后：已失效解释一律不能标为可签）
> 名额：每班 **3 笔**。候选数据包：[`fixtures/evening-shift-roster.json`](../fixtures/evening-shift-roster.json)（9 笔查询）
> 编排实现：[`service/domain/shift_roster.py`](../service/domain/shift_roster.py)，动作 `plan-shift-review`（别名 `shift-review-roster`）
> 回归测试：[`tests/test_shift_roster.py`](../tests/test_shift_roster.py)（13 项）

## 一、编排规则（确定性，可审计）

1. **A 类保障席**：连续两个已完成班次未获复核（`missed_shifts ≥ 2`）的查询，至少 1 笔进入名单。A 类共 **6** 笔。
2. **B 类保障席**：携带已失效解释（`explanation_status=expired`）且按现行 `deactivation-v2` 规则当前不能签署（`signable_now=false`）的查询，至少 1 笔进入名单。B 类共 **5** 笔（其中 3 笔与 A 类重叠）。
3. 两类候选都超过一席（A=6、B=5，`both_categories_overflow=true`），第 3 席为余席裁量，在两个保障席落定后，于未入选候选中按统一优先级键选取：
   **`waiting_minutes` 降序 → `invalidation_scope` 降序 → `case_id` 升序**（等待时长优先，失效范围次之，编号兜底，杜绝随机性）。
4. 停用规则更新后，失效解释的旧 `legacy_sign_mark=true` 只作为历史痕迹，输出中强制 `signable_now=false` 并标记 `legacy_mark_overridden=true`。
5. 名单按 `shift_id` 持久化到 `shift_roster` 表：同班重试（无论是否带 `Idempotency-Key`、是否重启进程）返回**完全相同的名单与顺序**；同一班次改用不同候选数据返回 `409 shift_roster_already_adopted`。

## 二、本班实际采用的三笔清单（按采用顺序）

| 顺序 | 席位角色 | 查询 | 关键指标 | 入选理由 |
| --- | --- | --- | --- | --- |
| 1 | `guarantee_two_shifts_unreviewed`（A 类保障席） | **`rvq-03`** | 连续 **4** 班未复核；等待 **620** 分钟（全池最长）；解释有效；失效范围 0；全池优先级排名 1 | 满足 A 类硬保障；在 6 笔 A 类候选中按优先级键排第 1。业务背景：`２，５ ＭＴ`=2500 kg 净重，补正后 `reefer-mass` 净重上限降至 2000 kg，该行当前超限，必须由本班复核处置。 |
| 2 | `guarantee_expired_unsignable`（B 类保障席） | **`rvq-06`** | 仅漏 1 班（不属 A 类）；解释**已失效**；等待 **540** 分钟；失效范围 **4** 条；`signable_now=false`；全池排名 2 | 满足 B 类硬保障；在 5 笔 B 类候选中按同一优先级键排第 1。业务背景：净重与毛重证据同时符合且未指定口径，旧歧义释义随口径/停用规则更新失效，本班只能复核并重建释义，**不得签署**。 |
| 3 | `discretionary_wait_and_scope`（余席裁量） | **`rvq-01`** | 连续 **3** 班未复核（A+B 双类）；等待 **480** 分钟；失效范围 **6** 条；旧标记 `legacy_sign_mark=true` 已被 v2 覆盖为 `signable_now=false`；全池排名 3 | 两个保障席由 `rvq-03`、`rvq-06` 占用后，该笔在全部未入选候选中按「等待 480↓、范围 6↓、编号」排序居首，取得余席。它同时命中 A、B 两类，且带有旧规则遗留的“可签”标记——正是停用规则更新要求纠正的情形。 |

**名单顺序（重试一致）：`rvq-03` → `rvq-06` → `rvq-01`。**

三笔中 `rvq-06`、`rvq-01` 为已失效解释，输出均为 `signable_now=false`，本班对这两笔的动作是复核、调取现行通告/补正并更新释义，而不是签认旧解释；`rvq-03` 解释本身有效（`signable_now=true`），但因连续多班未复核且当前超上限，占用 A 类保障席完成复核。

## 三、未入选笔数与各自原因

候选共 9 笔，采用 3 笔，**未入选 6 笔**（输出中按全池优先级排名排列）：

| 排名 | 查询 | 类别归属 | 未入选原因（与服务输出 `reasons` 一致） |
| --- | --- | --- | --- |
| 4 | **`rvq-02`** | A+B（连续 2 班；失效范围 3） | 三席已满。A 类保障席仅 1 席，该笔在 A 类内排第 3（等待 360 分钟），A 席由等待 620 分钟的 `rvq-03` 取得；B 类内排第 3（等待 360 分钟、范围 3），B 席由等待 540 分钟的 `rvq-06` 取得；余席竞争中其全池排名第 4，次于 `rvq-01`（等待 480、范围 6）。失效解释在现行规则下不可签，可顺延后续班次复核。 |
| 5 | **`rvq-09`** | 仅 A（连续 2 班；解释有效） | 三席已满。A 类共 6 笔、保障席仅 1 席，该笔等待 260 分钟在 A 类内排第 4，低于 `rvq-03`(620)、`rvq-01`(480)、`rvq-02`(360)；全池排名第 5。其释义有效，无 B 类强制需求。 |
| 6 | **`rvq-04`** | A+B（连续 2 班；失效范围 **9**，全池最广；旧可签标记） | 三席已满，是“等待时长 vs 失效范围”排序的关键对照：优先级键以等待时长为首，该笔仅等待 200 分钟，短于余席赢家 `rvq-01` 的 480 分钟；其 9 条的最大失效范围在次级比较中无法反超。A 类内排第 5、B 类内排第 4，两个保障席分别由 `rvq-03`、`rvq-06` 取得；旧“可签”标记已被 v2 覆盖。建议下一班优先按范围复核。 |
| 7 | **`rvq-05`** | 仅 A（连续 2 班；解释有效；零因子隔离相关挂起） | 三席已满。该笔等待 150 分钟为 A 类中最短，A 类内排第 6；全池排名第 7。零因子 `bad-factor` 已在导入时隔离，不影响现行发布。 |
| 8 | **`rvq-08`** | 仅 B（漏 0 班；失效范围 2；旧可签标记） | 不满足 A 类（上一班已处理过撤回复查，连续未复核为 0）。B 类共 5 笔、保障席仅 1 席，该笔等待 120 分钟在 B 类内排第 5，B 席由 `rvq-06` 取得；全池排名第 8。旧可签标记被 v2 覆盖，当前不可签。 |
| 9 | **`rvq-07`** | 两类均不满足（漏 0 班；解释有效） | 上一班已获复核结论、无失效解释，不触发任何强制类别；等待 80 分钟为全池最短，全池排名第 9，三席已满。 |

## 四、规则更新与重试一致性的验证记录

- 单元/回归：`python3 -m unittest` 与 `pytest -q` 均为 **88 passed**（原 75 项 + 新增 13 项），覆盖清单顺序、两类保障、重叠候选、三级 tie-break、v2 强制不可签、旧 v1 策略对照、输入校验、持久化重试、重启后一致、同班异输入 409、请求回执重放。
- CLI 实测（新库 `state/evening-roster.sqlite3`）：
  - 首次 `plan-shift-review --input fixtures/evening-shift-roster.json` → `shift_retry=false`，名单 `['rvq-03','rvq-06','rvq-01']`；
  - 同班第二次同输入 → `shift_retry=true`、`adopted_at` 相同，`roster` 与 `not_selected` 逐字段相等；
  - 同班改用删掉一笔的数据包 → 退出码 2，`409 shift_roster_already_adopted`，原名单不变；
  - HTTP `POST /v1/actions/plan-shift-review` 同样验证：无键重试返回 `shift_retry=true` 且顺序一致；同一 `Idempotency-Key` 第二次返回外层 `replayed=true`；不同键同班次仍返回持久化名单。

## 五、复现命令

```sh
# 计算并采用本班名单（输出为完整结构化报告）
python3 -m service --db state/evening-roster.sqlite3 \
  plan-shift-review --input fixtures/evening-shift-roster.json

# 同班重试：名单与顺序保持一致（shift_retry=true）
python3 -m service --db state/evening-roster.sqlite3 \
  plan-shift-review --input fixtures/evening-shift-roster.json

# 测试
python3 -m unittest tests.test_shift_roster -v
```

HTTP 方式见 [`examples/actions.http`](../examples/actions.http) 第 5 节。
