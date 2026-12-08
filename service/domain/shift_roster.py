"""Evening handover desk: deterministic three-slot reefer review roster.

冷藏舱单释义复核由晚班交班台接管，每班固定三个复核名额。名单编排遵守：

1. ``two_shift_unreviewed`` 类——连续两个已完成班次未获复核的查询——至少
   一笔进入本班名单；
2. ``expired_unsignable`` 类——携带已失效解释、且按现行停用规则当前不能
   签署的查询——至少一笔进入本班名单；
3. 两类候选都超过一席时，剩余一席在未入选候选中按
   ``waiting_minutes DESC, invalidation_scope DESC, case_id ASC``
   （等待时长优先，失效范围次之，编号兜底）确定性选取；
4. 停用规则更新（策略 ``deactivation-v2``）后，已失效解释一律
   ``signable_now=False``，旧规则遗留的可签标记只作历史痕迹，不得把该查询
   标为可签；
5. 同一 ``shift_id`` 的名单首次采用后持久化；同班重试（含进程重启）返回
   完全相同的名单与顺序，不同输入复用同一班次返回 409。

纯函数 :func:`build_report` 负责全部规则计算，:func:`plan` 是带持久化的
服务动作，与其它领域动作一样经由 :class:`service.application.Application`
分发、审计。
"""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import journal

SEATS_PER_SHIFT = 3

CATEGORY_UNREVIEWED = 'two_shift_unreviewed'
CATEGORY_EXPIRED = 'expired_unsignable'

#: 停用规则更新前：旧规则下，已失效解释若留有旧的“可签”标记，仍可能被签署。
RULE_LEGACY_V1 = 'deactivation-legacy-v1'
#: 停用规则更新后（本班现行规则）：已失效解释不能标为可签。
RULE_DEACTIVATION_V2 = 'deactivation-v2'
RULE_POLICIES = {
    RULE_LEGACY_V1: {
        'version': 1,
        'label': '停用规则更新前：旧标记可能让已失效解释暂被标为可签',
        'expired_may_honor_legacy_mark': True,
    },
    RULE_DEACTIVATION_V2: {
        'version': 2,
        'label': '停用规则更新后：已失效解释一律不能标为可签',
        'expired_may_honor_legacy_mark': False,
    },
}
DEFAULT_RULE = RULE_DEACTIVATION_V2

ROLE_GUARANTEE_A = 'guarantee_two_shifts_unreviewed'
ROLE_GUARANTEE_B = 'guarantee_expired_unsignable'
ROLE_DISCRETIONARY = 'discretionary_wait_and_scope'
ROLE_FILL = 'general_fill'

EXPLANATION_STATUSES = ('valid', 'expired')
MAX_CANDIDATES = 120
MAX_WAIT_MINUTES = 24 * 60 * 30
MAX_SCOPE = 10000

PRIORITY_ORDER = ['waiting_minutes DESC', 'invalidation_scope DESC', 'case_id ASC']


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS shift_roster(
        shift_id TEXT PRIMARY KEY,
        rule_version TEXT NOT NULL,
        input_digest TEXT NOT NULL,
        report TEXT NOT NULL,
        adopted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')


def _candidate(raw, index):
    if not isinstance(raw, dict):
        raise ValueError(f'candidates[{index}] must be a JSON object')
    label = f'candidates[{index}]'
    case_id = journal.identifier(raw.get('case_id'), f'{label}.case_id')
    summary = raw.get('summary')
    if summary is not None:
        summary = journal.text(summary, f'{label}.summary', 160)
    missed_shifts = journal.integer(
        raw.get('missed_shifts'), 0, 999, f'{label}.missed_shifts')
    status = raw.get('explanation_status')
    if status not in EXPLANATION_STATUSES:
        raise ValueError(f'{label}.explanation_status must be valid or expired')
    waiting_minutes = journal.integer(
        raw.get('waiting_minutes'), 0, MAX_WAIT_MINUTES, f'{label}.waiting_minutes')
    invalidation_scope = journal.integer(
        raw.get('invalidation_scope'), 0, MAX_SCOPE, f'{label}.invalidation_scope')
    legacy_sign_mark = raw.get('legacy_sign_mark', False)
    if type(legacy_sign_mark) is not bool:
        raise ValueError(f'{label}.legacy_sign_mark must be a boolean')
    if status == 'valid' and legacy_sign_mark:
        raise ValueError(f'{label}.legacy_sign_mark only applies to expired explanations')
    return {
        'case_id': case_id,
        'summary': summary,
        'missed_shifts': missed_shifts,
        'explanation_status': status,
        'waiting_minutes': waiting_minutes,
        'invalidation_scope': invalidation_scope,
        'legacy_sign_mark': legacy_sign_mark,
    }


def _signable(item, policy):
    """Current signing eligibility under the active deactivation rule."""
    if item['explanation_status'] == 'valid':
        return True
    return bool(policy['expired_may_honor_legacy_mark'] and item['legacy_sign_mark'])


def _decorate(item, policy):
    signable_now = _signable(item, policy)
    qualifies = []
    if item['missed_shifts'] >= 2:
        qualifies.append(CATEGORY_UNREVIEWED)
    if item['explanation_status'] == 'expired' and not signable_now:
        qualifies.append(CATEGORY_EXPIRED)
    legacy_overridden = (
        item['explanation_status'] == 'expired'
        and item['legacy_sign_mark']
        and not signable_now
    )
    view = dict(item)
    view.update({
        'signable_now': signable_now,
        'qualifies': qualifies,
        'legacy_mark_overridden': legacy_overridden,
        '_sort_key': (
            -item['waiting_minutes'],
            -item['invalidation_scope'],
            item['case_id'],
        ),
    })
    return view


def _public(view, priority_rank):
    return {
        'case_id': view['case_id'],
        'summary': view['summary'],
        'missed_shifts': view['missed_shifts'],
        'explanation_status': view['explanation_status'],
        'waiting_minutes': view['waiting_minutes'],
        'invalidation_scope': view['invalidation_scope'],
        'legacy_sign_mark': view['legacy_sign_mark'],
        'signable_now': view['signable_now'],
        'legacy_mark_overridden': view['legacy_mark_overridden'],
        'qualifies': list(view['qualifies']),
        'priority_rank': priority_rank,
    }


def _category_rank(pool, case_id):
    for rank, item in enumerate(pool, 1):
        if item['case_id'] == case_id:
            return rank
    return None


def _roster_reason(pick, item, pools, policy):
    order, role = pick['order'], pick['role']
    waited = item['waiting_minutes']
    scope = item['invalidation_scope']
    if role == ROLE_GUARANTEE_A:
        rank_a = _category_rank(pools[CATEGORY_UNREVIEWED], item['case_id'])
        text = (
            f'强制保障席（连续两班未获复核）：该查询已连续 {item["missed_shifts"]} 个班次'
            f'未获复核（阈值为 ≥2）；在 {len(pools[CATEGORY_UNREVIEWED])} 笔 A 类候选中按'
            f'「等待时长↓、失效范围↓、case_id↑」排第 {rank_a}'
            f'（等待 {waited} 分钟、失效范围 {scope} 条），取得第 {order} 席。'
        )
        return text
    if role == ROLE_GUARANTEE_B:
        rank_b = _category_rank(pools[CATEGORY_EXPIRED], item['case_id'])
        text = (
            f'强制保障席（已失效解释且当前不能签署）：解释状态为 expired，按现行策略'
            f'「{policy["label"]}」判定 signable_now=false；在 '
            f'{len(pools[CATEGORY_EXPIRED])} 笔 B 类候选中按同一优先级键排第 {rank_b}'
            f'（等待 {waited} 分钟、失效范围 {scope} 条），取得第 {order} 席。'
        )
        if item['legacy_mark_overridden']:
            text += ' 旧停用规则遗留的“可签”标记已被更新后的规则覆盖，本笔不得签署。'
        return text
    if role == ROLE_DISCRETIONARY:
        text = (
            f'余席裁量：A、B 两类候选均超过一席（A {len(pools[CATEGORY_UNREVIEWED])} 笔、'
            f'B {len(pools[CATEGORY_EXPIRED])} 笔），两个保障席落定后，在全部未入选候选中'
            f'按「等待时长↓（{waited} 分钟）、失效范围↓（{scope} 条）、case_id↑」排序居首，'
            f'取得第 {order} 席。'
        )
        tags = []
        if CATEGORY_UNREVIEWED in item['qualifies']:
            tags.append(f'同时属 A 类（连续 {item["missed_shifts"]} 班未复核）')
        if CATEGORY_EXPIRED in item['qualifies']:
            tags.append('同时属 B 类（失效解释不可签）')
        if tags:
            text += ' 该笔' + '、'.join(tags) + '。'
        if item['legacy_mark_overridden']:
            text += ' 其旧规则遗留可签标记已按停用规则更新覆盖。'
        return text
    return (
        f'补足席位：保障类别已覆盖后，按确定性优先级键在未入选候选中顺位选取'
        f'（等待 {waited} 分钟、失效范围 {scope} 条），取得第 {order} 席。'
    )


def _exclusion_reasons(item, rank, total, pools, chosen_by_role, policy):
    codes = ['SEAT_QUOTA_FILLED']
    sentences = [
        f'本班固定 {SEATS_PER_SHIFT} 席且已全部采用；该笔在全池确定性优先级中排第 {rank}/{total}'
        f'（等待 {item["waiting_minutes"]} 分钟、失效范围 {item["invalidation_scope"]} 条）。'
    ]
    a_pool = pools[CATEGORY_UNREVIEWED]
    b_pool = pools[CATEGORY_EXPIRED]
    if CATEGORY_UNREVIEWED in item['qualifies']:
        codes.append('A_GUARANTEE_SEAT_LOST')
        rank_a = _category_rank(a_pool, item['case_id'])
        winner = chosen_by_role.get(ROLE_GUARANTEE_A)
        winner_text = (
            f'A 类保障席由 {winner["case_id"]} 取得'
            if winner else 'A 类保障席已由更早入选的重叠查询覆盖'
        )
        sentences.append(
            f'满足 A 类（连续 {item["missed_shifts"]} 班未获复核，≥2），但 A 类共 {len(a_pool)} 笔、'
            f'保障席仅 1 席，该笔在 A 类内排第 {rank_a}；{winner_text}。'
        )
    elif item['missed_shifts'] < 2:
        codes.append('NOT_ELIGIBLE_TWO_SHIFTS')
        sentences.append(
            f'不满足 A 类：仅连续 {item["missed_shifts"]} 班未获复核，未达到“连续两班”阈值。'
        )
    if CATEGORY_EXPIRED in item['qualifies']:
        codes.append('B_GUARANTEE_SEAT_LOST')
        rank_b = _category_rank(b_pool, item['case_id'])
        winner = chosen_by_role.get(ROLE_GUARANTEE_B)
        winner_text = (
            f'B 类保障席由 {winner["case_id"]} 取得'
            if winner else 'B 类保障席已由更早入选的重叠查询覆盖'
        )
        extra = '；现行停用规则下该失效解释不可签署，只能进入复核以更新释义'
        if item['legacy_mark_overridden']:
            extra += '，旧“可签”标记已被规则更新覆盖'
        sentences.append(
            f'满足 B 类（解释已失效、当前不能签署，失效范围 {item["invalidation_scope"]} 条），'
            f'但 B 类共 {len(b_pool)} 笔、保障席仅 1 席，该笔在 B 类内排第 {rank_b}；{winner_text}{extra}。'
        )
    elif item['explanation_status'] == 'expired':
        codes.append('EXPIRED_SIGNABLE_UNDER_POLICY')
        sentences.append(
            '解释虽已失效，但按所采用的旧版策略其遗留标记仍可签署，故不计入现行 B 类强制名单。'
        )
    else:
        codes.append('EXPLANATION_VALID')
        sentences.append('所附释义状态为有效，不属于“已失效解释”类别。')
    return codes, sentences


def build_report(data):
    """Apply the shift rules and return the full deterministic roster report."""
    if not isinstance(data, dict):
        raise ValueError('roster input must be a JSON object')
    shift_id = journal.identifier(data.get('shift_id'), 'shift_id')
    shift_name = data.get('shift_name')
    if shift_name is not None:
        shift_name = journal.text(shift_name, 'shift_name', 80)
    rule_version = data.get('rule_version', DEFAULT_RULE)
    if rule_version not in RULE_POLICIES:
        raise ValueError(
            f'rule_version must be one of {", ".join(sorted(RULE_POLICIES))}')
    policy = RULE_POLICIES[rule_version]

    raw_candidates = data.get('candidates')
    if not isinstance(raw_candidates, list) or not 1 <= len(raw_candidates) <= MAX_CANDIDATES:
        raise ValueError(f'candidates must contain 1–{MAX_CANDIDATES} queries')

    items = [_decorate(_candidate(raw, index), policy)
             for index, raw in enumerate(raw_candidates, 1)]
    case_ids = [item['case_id'] for item in items]
    if len(set(case_ids)) != len(case_ids):
        raise ValueError('candidate case_id values must be unique within a shift')

    ranked = sorted(items, key=lambda item: item['_sort_key'])
    for rank, item in enumerate(ranked, 1):
        item['priority_rank'] = rank

    pools = {
        CATEGORY_UNREVIEWED: [c for c in ranked if CATEGORY_UNREVIEWED in c['qualifies']],
        CATEGORY_EXPIRED: [c for c in ranked if CATEGORY_EXPIRED in c['qualifies']],
    }

    picks = []  # {'order', 'role', 'item'}
    chosen_ids = set()
    trace = []

    def choose(item, role, rule_desc):
        order = len(picks) + 1
        picks.append({'order': order, 'role': role, 'item': item})
        chosen_ids.add(item['case_id'])
        trace.append({
            'order': order,
            'role': role,
            'case_id': item['case_id'],
            'rule': rule_desc,
            'waiting_minutes': item['waiting_minutes'],
            'invalidation_scope': item['invalidation_scope'],
            'qualifies': list(item['qualifies']),
        })

    if pools[CATEGORY_UNREVIEWED]:
        choose(
            pools[CATEGORY_UNREVIEWED][0], ROLE_GUARANTEE_A,
            'A类保障：连续两班未复核至少一席，取A类中优先级键首位',
        )
    b_available = [c for c in pools[CATEGORY_EXPIRED] if c['case_id'] not in chosen_ids]
    if b_available:
        choose(
            b_available[0], ROLE_GUARANTEE_B,
            'B类保障：已失效且不可签至少一席，取未占用的B类优先级键首位',
        )

    both_overflow = (
        len(pools[CATEGORY_UNREVIEWED]) > 1 and len(pools[CATEGORY_EXPIRED]) > 1
    )
    while len(picks) < SEATS_PER_SHIFT:
        next_item = next((c for c in ranked if c['case_id'] not in chosen_ids), None)
        if next_item is None:
            break
        if len(picks) >= 2 and both_overflow:
            role = ROLE_DISCRETIONARY
            rule_desc = (
                '两类均超过一席：剩余一席在未入选候选中按等待时长、失效范围、编号'
                '的确定性优先级选取'
            )
        else:
            role = ROLE_FILL
            rule_desc = '保障覆盖后按同一确定性优先级补足三席名额'
        choose(next_item, role, rule_desc)

    roster = []
    chosen_public_by_role = {}
    for pick in picks:
        item = pick['item']
        entry = _public(item, item['priority_rank'])
        entry['order'] = pick['order']
        entry['slot'] = pick['role']
        entry['selection_reason'] = _roster_reason(pick, item, pools, policy)
        roster.append(entry)
        chosen_public_by_role[pick['role']] = entry

    not_selected = []
    for item in ranked:
        if item['case_id'] in chosen_ids:
            continue
        codes, reasons = _exclusion_reasons(
            item, item['priority_rank'], len(ranked), pools,
            chosen_public_by_role, policy)
        entry = _public(item, item['priority_rank'])
        entry['reason_codes'] = codes
        entry['reasons'] = reasons
        not_selected.append(entry)

    coverage = {}
    for category, pool in pools.items():
        selected_ids = [entry['case_id'] for entry in roster
                        if category in entry['qualifies']]
        coverage[category] = {
            'candidate_count': len(pool),
            'minimum_slots': 1,
            'selected_case_ids': selected_ids,
            'guarantee_met': bool(selected_ids),
        }

    return {
        'shift_id': shift_id,
        'shift_name': shift_name or f'{shift_id} 晚班交班台',
        'rule_version': rule_version,
        'rule_label': policy['label'],
        'seats_per_shift': SEATS_PER_SHIFT,
        'candidate_count': len(items),
        'category_counts': {
            CATEGORY_UNREVIEWED: len(pools[CATEGORY_UNREVIEWED]),
            CATEGORY_EXPIRED: len(pools[CATEGORY_EXPIRED]),
            'overlap_both': sum(
                1 for item in items
                if CATEGORY_UNREVIEWED in item['qualifies']
                and CATEGORY_EXPIRED in item['qualifies']),
        },
        'both_categories_overflow': both_overflow,
        'priority_order': PRIORITY_ORDER,
        'coverage': coverage,
        'roster': roster,
        'selected_count': len(roster),
        'not_selected_count': len(not_selected),
        'not_selected': not_selected,
        'selection_trace': trace,
        'retry_contract': (
            '同一 shift_id 的名单首次采用后持久化；同班重试返回相同的名单与顺序；'
            '不同候选数据复用同一 shift_id 将返回 409。'
        ),
    }


def plan(db, data):
    """Adopt (or replay) the roster for one evening shift."""
    report = build_report(data)
    digest = payload_hash(data)
    row = db.execute(
        'SELECT rule_version, input_digest, report, adopted_at '
        'FROM shift_roster WHERE shift_id=?',
        (report['shift_id'],),
    ).fetchone()
    if row is not None:
        if row['input_digest'] != digest or row['rule_version'] != report['rule_version']:
            raise ServiceError(
                409, 'shift_roster_already_adopted',
                '该班次名单已按前次输入采用；同一班次重试必须保持名单和顺序一致，'
                '不能用不同候选覆盖',
            )
        stored = json.loads(row['report'])
        return {**stored, 'shift_retry': True, 'adopted_at': row['adopted_at']}
    db.execute(
        'INSERT INTO shift_roster(shift_id, rule_version, input_digest, report) '
        'VALUES (?, ?, ?, ?)',
        (report['shift_id'], report['rule_version'], digest, encode(report)),
    )
    adopted_at = db.execute(
        'SELECT adopted_at FROM shift_roster WHERE shift_id=?',
        (report['shift_id'],),
    ).fetchone()[0]
    return {**report, 'shift_retry': False, 'adopted_at': adopted_at}
