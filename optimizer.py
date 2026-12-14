"""
スケジューリング最適化モジュール
PuLPを使用した制約付き最適化で外勤割り当てを生成
"""
import json
from datetime import date, timedelta
import jpholiday
import pulp
import numpy as np

from scheduling_utils import get_target_saturdays as _get_target_saturdays_base


# 優先度の weight 値定義（4ラベル）
PRIORITY_MANDATORY = 3.0   # 必須: 月1回以上割り当て
PRIORITY_NOMINATED = 2.0   # 指名: できれば来てほしい
PRIORITY_ANY = 1.0         # 任意: デフォルト
PRIORITY_EXCLUDED = 0.0    # 除外: 割当不可

# 後方互換エイリアス
PRIORITY_FIXED = PRIORITY_MANDATORY


def get_target_saturdays(year: int, month: int, excluded=None, extra=None, *, base_only=False) -> list[date]:
    """指定月の土曜日を取得（祝日除外）— scheduling_utils の共通関数を利用

    base_only=False (デフォルト): 設定シートの追加/除外日を自動反映
    base_only=True: カレンダー上の土曜日のみ（追加/除外設定を無視）
    """
    if base_only:
        return _get_target_saturdays_base(year, month)
    if excluded is None or extra is None:
        from database import get_saturday_extra_dates, get_saturday_excluded_dates
        year_month = f"{year}-{month:02d}"
        if extra is None:
            extra = get_saturday_extra_dates(year_month)
        if excluded is None:
            excluded = get_saturday_excluded_dates(year_month)
    return _get_target_saturdays_base(year, month, excluded=excluded, extra=extra)


def _target_month_info(saturdays: list[date]) -> tuple[tuple[int, int], int]:
    """対象日リストから (対象年月, 対象月のカレンダー上の土曜日数) を返す

    対象年月 = リスト内で最も多い年月（翌月の追加日などを除いた本来の月）
    """
    from collections import Counter
    ty, tm = Counter((d.year, d.month) for d in saturdays).most_common(1)[0][0]
    first = date(ty, tm, 1)
    d = first + timedelta(days=(5 - first.weekday()) % 7)
    n_month_sats = 0
    while d.month == tm:
        n_month_sats += 1
        d += timedelta(days=7)
    return (ty, tm), n_month_sats


def _saturday_week_numbers(saturdays: list[date]) -> tuple[dict[date, int], int]:
    """各対象日が「第何週（第何土曜）」かをカレンダー上の位置で返す

    祝日・年末年始・除外設定で対象日リストから抜けた土曜日があっても
    週番号がずれないよう、リスト内の順番ではなく日付から算出する。
    （例: 2027/1/2 が年末年始で除外されても 1/9 は第2週のまま）

    対象月以外の日付（翌月の追加日など）は、対象月の土曜日の続きとして
    第(対象月の土曜日数+1)週, … と数える。

    Returns: ({date: 週番号}, 最終週番号)
    """
    if not saturdays:
        return {}, 0
    target, n_month_sats = _target_month_info(saturdays)
    extras = sorted(s for s in saturdays if (s.year, s.month) != target)
    weeks = {}
    for s in saturdays:
        if (s.year, s.month) == target:
            weeks[s] = (s.day - 1) // 7 + 1
        else:
            weeks[s] = n_month_sats + extras.index(s) + 1
    return weeks, n_month_sats + len(extras)


def get_clinic_dates(clinic: dict, saturdays: list[date]) -> list[date]:
    """外勤先の頻度に応じた対象日を返す

    隔週・第1週・最終週はカレンダー上の週番号（第n土曜）で判定する。
    """
    freq = clinic.get("frequency", "weekly")
    if freq == "weekly":
        return saturdays
    weeks, last_week = _saturday_week_numbers(saturdays)
    if freq == "biweekly_odd":
        return [s for s in saturdays if weeks[s] % 2 == 1]
    elif freq == "biweekly_even":
        return [s for s in saturdays if weeks[s] % 2 == 0]
    elif freq == "first_only":
        return [s for s in saturdays if weeks[s] == 1]
    elif freq == "last_only":
        # 最終週 = カレンダー上の最終土曜（追加日がある場合はその最後の日）。
        # 最終土曜が祝日等で対象外なら該当なし（前の週に繰り上げない）
        return [s for s in saturdays if weeks[s] == last_week]
    elif freq == "irregular":
        return []  # 不定期: 日別設定で明示指定された日のみ
    else:
        return saturdays


def get_required_slots(clinics: list[dict], saturdays: list[date], date_overrides: dict = None) -> list[tuple]:
    """必要スロット一覧 [(clinic_id, date_str, required)] を返す

    休診（required=0）は除外。不定期は日別設定で required>0 の日のみ。
    solve_schedule / diagnose_infeasibility / 下書き編集グリッドで共通利用する。
    """
    overrides = date_overrides or {}
    slots = []
    for c in clinics:
        if c.get("frequency") == "irregular":
            for d in saturdays:
                ds = d.isoformat()
                req = overrides.get((c["id"], ds), 0)
                if req > 0:
                    slots.append((c["id"], ds, req))
        else:
            cd = get_clinic_dates(c, saturdays)
            for d in cd:
                ds = d.isoformat()
                req = overrides.get((c["id"], ds), 1)
                if req > 0:
                    slots.append((c["id"], ds, req))
    return slots


def compute_unfilled_slots(assignments: list[dict], required_slots: list[tuple]) -> list[dict]:
    """必要スロットと割当済みを突き合わせ、未充足分を返す

    Returns: [{"date", "clinic_id", "shortage"}, ...]（不足0のスロットは含めない）
    """
    assigned_count = {}
    for a in assignments:
        key = (a["clinic_id"], a["date"])
        assigned_count[key] = assigned_count.get(key, 0) + 1
    unfilled = []
    for cid, ds, req in required_slots:
        filled = assigned_count.get((cid, ds), 0)
        if filled < req:
            unfilled.append({"date": ds, "clinic_id": cid, "shortage": req - filled})
    return unfilled


def solve_schedule(
    doctors: list[dict],
    clinics: list[dict],
    saturdays: list[date],
    preferences: list[dict],
    affinities: list[dict],
    mode: str = "balanced",
    previous_earnings: dict = None,
    date_overrides: dict = None,
    suitability_scores: dict = None,
    relax_must: bool = False,
    double_shift_pairs: list[dict] = None,
    allow_unfilled: bool = False,
) -> dict | None:
    """
    最適化ソルバー

    mode:
      - "balanced": 給与ばらつき最小化を重視
      - "preference": 希望重視
      - "affinity": 優先度重視
      - "ml_integrated": ML適合性スコア重視

    suitability_scores: {(doctor_id, clinic_id): float} ML適合性スコア行列
    relax_must: Trueの場合、必須メンバーの月1回以上制約をソフト制約（ペナルティ）に緩和
    allow_unfilled: Trueの場合、スロット必要人数をソフト制約化し、埋められない枠は
                    未割当のまま許容する（超大ペナルティで最終手段化）
    """
    doc_ids = [d["id"] for d in doctors]
    clinic_list = clinics

    # 日別オーバーライド: {(clinic_id, date_str): required_doctors}
    overrides = date_overrides or {}

    # 各外勤先の対象日（休診=0 を除外）
    required_slots = get_required_slots(clinic_list, saturdays, overrides)
    slot_required = {(cid, ds): req for cid, ds, req in required_slots}
    # 全スロット: (clinic_id, date_str)
    slots = list(slot_required.keys())
    if not slots:
        return None

    # NG日・△日マップ
    ng_map = {}
    avoid_map = {}
    pref_clinics_map = {}
    for p in preferences:
        ng_map[p["doctor_id"]] = set(p.get("ng_dates", []))
        avoid_map[p["doctor_id"]] = set(p.get("avoid_dates", []))
        pref_clinics_map[p["doctor_id"]] = set(p.get("preferred_clinics", []))

    # 当直明け日マップ: {doctor_id: set(date_str)} PMのみ割当可
    post_night_map = {}
    for p in preferences:
        pn = set(p.get("post_night_dates") or [])
        if pn:
            post_night_map[p["doctor_id"]] = pn

    # 外勤先time_slotマップ
    clinic_time_slot = {c["id"]: c.get("time_slot", "") for c in clinic_list}

    # 日別外勤先希望マップ: {doctor_id: {date_str: clinic_id}}
    date_clinic_req_map = {}
    for p in preferences:
        dcr = p.get("date_clinic_requests", {})
        if dcr:
            date_clinic_req_map[p["doctor_id"]] = {
                ds: int(cid) for ds, cid in dcr.items()
            }

    # 優先度マップ (weight: 必須=3.0, 指名=2.0, 任意=1.0, 除外=0.0)
    priority_map = {}
    for a in affinities:
        priority_map[(a["doctor_id"], a["clinic_id"])] = a["weight"]

    # 必須ペア: weight=3.0 → 月1回以上割り当て
    must_pairs = {}        # {doctor_id: [clinic_ids]}
    clinic_nominated = {}  # {clinic_id: set(doctor_ids)} 指名医員
    clinic_excluded = {}   # {clinic_id: set(doctor_ids)} 除外メンバー(BL)
    never_pairs = {}       # {doctor_id: [clinic_ids]} 除外 → 割当不可
    for (did, cid), w in priority_map.items():
        if w == PRIORITY_MANDATORY:
            must_pairs.setdefault(did, []).append(cid)
        elif w == PRIORITY_NOMINATED:
            clinic_nominated.setdefault(cid, set()).add(did)
        elif w == PRIORITY_EXCLUDED:
            clinic_excluded.setdefault(cid, set()).add(did)
            never_pairs.setdefault(did, []).append(cid)

    # 限定メンバー（WL）: 外勤先マスタの fixed_doctors から構築
    clinic_fixed = {}      # {clinic_id: set(doctor_ids)}
    for c in clinic_list:
        fd = c.get("fixed_doctors") or []
        if fd:
            clinic_fixed[c["id"]] = set(fd)

    # 報酬マップ
    fee_map = {c["id"]: c.get("fee", 0) for c in clinic_list}

    # ---- PuLP モデル ----
    prob = pulp.LpProblem("GaikinSchedule", pulp.LpMinimize)

    # 決定変数: x[doc_id, clinic_id, date_str] ∈ {0,1}
    x = {}
    for doc_id in doc_ids:
        for (cid, ds) in slots:
            x[(doc_id, cid, ds)] = pulp.LpVariable(
                f"x_{doc_id}_{cid}_{ds}", cat=pulp.LpBinary
            )

    # ---- 制約条件 ----

    # 1. 各スロットに必要人数を割り当て（通常1人、2人体制の場合2人）
    #    allow_unfilled=True のときは shortage スラック付きソフト制約に切替
    slot_shortage = {}
    for (cid, ds) in slots:
        req = slot_required.get((cid, ds), 1)
        if allow_unfilled:
            short = pulp.LpVariable(
                f"short_{cid}_{ds}", lowBound=0, upBound=req, cat=pulp.LpInteger
            )
            slot_shortage[(cid, ds)] = short
            prob += (
                pulp.lpSum(x[(doc_id, cid, ds)] for doc_id in doc_ids) + short == req,
                f"slot_req_{cid}_{ds}"
            )
        else:
            prob += (
                pulp.lpSum(x[(doc_id, cid, ds)] for doc_id in doc_ids) == req,
                f"slot_req_{cid}_{ds}"
            )

    # 掛け持ちペアのセット構築: {(am_clinic_id, pm_clinic_id), ...}
    ds_pairs = set()
    if double_shift_pairs:
        for p in double_shift_pairs:
            ds_pairs.add((p["am_clinic_id"], p["pm_clinic_id"]))

    # 2. 各医員は同一日に最大1外勤（掛け持ちペア許可時は条件付きで2）
    all_dates = sorted(set(ds for _, ds in slots))
    for doc_id in doc_ids:
        for ds in all_dates:
            relevant = [(cid, ds2) for (cid, ds2) in slots if ds2 == ds]
            if not relevant:
                continue
            if ds_pairs:
                # 掛け持ち許可: 登録済みペアの組み合わせのみ最大2
                relevant_cids = set(cid for cid, _ in relevant)
                # この日にペアが成立しうるか
                has_pair = any(
                    am in relevant_cids and pm in relevant_cids
                    for am, pm in ds_pairs
                )
                if has_pair:
                    # AM側の外勤先は最大1つ
                    am_cids = {am for am, pm in ds_pairs if am in relevant_cids and pm in relevant_cids}
                    pm_cids = {pm for am, pm in ds_pairs if am in relevant_cids and pm in relevant_cids}
                    am_relevant = [(c, d) for c, d in relevant if c in am_cids]
                    pm_relevant = [(c, d) for c, d in relevant if c in pm_cids]
                    other_relevant = [(c, d) for c, d in relevant if c not in am_cids and c not in pm_cids]

                    if am_relevant:
                        prob += (
                            pulp.lpSum(x[(doc_id, c, d)] for c, d in am_relevant) <= 1,
                            f"ds_am_{doc_id}_{ds}"
                        )
                    if pm_relevant:
                        prob += (
                            pulp.lpSum(x[(doc_id, c, d)] for c, d in pm_relevant) <= 1,
                            f"ds_pm_{doc_id}_{ds}"
                        )
                    # ペア外の外勤先に割り当てる場合は掛け持ち不可
                    if other_relevant:
                        # other に1つでも割り当てたら合計1
                        other_sum = pulp.lpSum(x[(doc_id, c, d)] for c, d in other_relevant)
                        total_sum = pulp.lpSum(x[(doc_id, c, d)] for c, d in relevant)
                        # other_sum >= 1 ならば total_sum <= 1
                        # → total_sum <= 1 + (1 - other_sum) は非線形なので
                        #   other_sum + total_sum <= 2 かつ other_sum <= 1 で代替
                        prob += other_sum <= 1, f"ds_other_{doc_id}_{ds}"
                        # other に割り当てた場合、AM/PM両方には行けない
                        # total_sum <= 2 - other_sum → total_sum + other_sum <= 2
                        prob += (
                            total_sum + other_sum <= 2,
                            f"ds_total_other_{doc_id}_{ds}"
                        )
                    # 全体で最大2
                    prob += (
                        pulp.lpSum(x[(doc_id, c, d)] for c, d in relevant) <= 2,
                        f"one_per_day_{doc_id}_{ds}"
                    )
                else:
                    prob += (
                        pulp.lpSum(x[(doc_id, c, d)] for c, d in relevant) <= 1,
                        f"one_per_day_{doc_id}_{ds}"
                    )
            else:
                prob += (
                    pulp.lpSum(x[(doc_id, cid, ds2)] for (cid, ds2) in relevant) <= 1,
                    f"one_per_day_{doc_id}_{ds}"
                )

    # 3. ×日（NG）は割り当て不可
    for doc_id in doc_ids:
        ng_dates = ng_map.get(doc_id, set())
        for (cid, ds) in slots:
            if ds in ng_dates:
                prob += x[(doc_id, cid, ds)] == 0, f"ng_{doc_id}_{cid}_{ds}"

    # 3b. 当直明け日はPM以外の外勤先に割り当て不可
    for doc_id in doc_ids:
        pn_dates = post_night_map.get(doc_id, set())
        for (cid, ds) in slots:
            if ds in pn_dates and clinic_time_slot.get(cid, "") != "PM":
                prob += x[(doc_id, cid, ds)] == 0, f"post_night_{doc_id}_{cid}_{ds}"

    # 4. 除外（weight=0.0）は割り当て不可
    for doc_id in doc_ids:
        for cid in never_pairs.get(doc_id, []):
            for (slot_cid, ds) in slots:
                if slot_cid == cid:
                    prob += x[(doc_id, cid, ds)] == 0, f"never_{doc_id}_{cid}_{ds}"

    # 5. 必須（weight=3.0）は月1回以上割り当て
    must_slack_vars = {}
    for doc_id in doc_ids:
        for cid in must_pairs.get(doc_id, []):
            clinic_slots = [(c, d) for (c, d) in slots if c == cid]
            if clinic_slots:
                if relax_must:
                    # ソフト制約化: スラック変数で未充足を許容しペナルティを課す
                    slack = pulp.LpVariable(f"must_slack_{doc_id}_{cid}", lowBound=0)
                    must_slack_vars[(doc_id, cid)] = slack
                    prob += (
                        pulp.lpSum(x[(doc_id, c, d)] for (c, d) in clinic_slots) + slack >= 1,
                        f"must_{doc_id}_{cid}"
                    )
                else:
                    prob += (
                        pulp.lpSum(x[(doc_id, c, d)] for (c, d) in clinic_slots) >= 1,
                        f"must_{doc_id}_{cid}"
                    )

    # 6. 限定メンバー制約（WL: 限定メンバーが設定された外勤先にはリスト内の医員のみ割当可）
    for (cid, ds) in slots:
        fixed = clinic_fixed.get(cid, set())
        if fixed:
            for doc_id in doc_ids:
                if doc_id not in fixed:
                    prob += x[(doc_id, cid, ds)] == 0, f"fixed_{doc_id}_{cid}_{ds}"

    # 7. 月回数上限
    # max_assignments=0: 今月は割当不可（全スロット=0）
    # max_assignments未設定 or None: 制限なし
    # max_assignments>0: その回数まで
    for doc in doctors:
        max_a = doc.get("max_assignments")
        if max_a is not None and max_a == 0:
            for (cid, ds) in slots:
                prob += x[(doc["id"], cid, ds)] == 0, f"no_assign_{doc['id']}_{cid}_{ds}"
        elif max_a is not None and max_a > 0:
            prob += (
                pulp.lpSum(x[(doc["id"], cid, ds)] for (cid, ds) in slots) <= max_a,
                f"max_assign_{doc['id']}"
            )

    # ---- 目的関数 ----

    # 各医員の報酬合計
    earnings = {}
    for doc_id in doc_ids:
        earnings[doc_id] = pulp.lpSum(
            x[(doc_id, cid, ds)] * fee_map.get(cid, 0)
            for (cid, ds) in slots
        )

    # 前月までの累計を考慮
    prev = previous_earnings or {}
    total_earnings = {}
    for doc_id in doc_ids:
        total_earnings[doc_id] = earnings[doc_id] + prev.get(doc_id, 0)

    # 平均報酬
    n_docs = len(doc_ids)
    avg_earning = pulp.lpSum(total_earnings[d] for d in doc_ids) / n_docs

    # ばらつき（線形近似: 各医員と平均の差の絶対値の和）
    dev_plus = {}
    dev_minus = {}
    for doc_id in doc_ids:
        dev_plus[doc_id] = pulp.LpVariable(f"dev_p_{doc_id}", lowBound=0)
        dev_minus[doc_id] = pulp.LpVariable(f"dev_m_{doc_id}", lowBound=0)
        prob += total_earnings[doc_id] - avg_earning == dev_plus[doc_id] - dev_minus[doc_id]

    variance_term = pulp.lpSum(dev_plus[d] + dev_minus[d] for d in doc_ids)

    # 希望スコア（医員が希望した外勤先に行けるとプラス）
    preference_term = pulp.lpSum(
        x[(doc_id, cid, ds)]
        for doc_id in doc_ids
        for (cid, ds) in slots
        if cid in pref_clinics_map.get(doc_id, set())
    )

    # 優先度スコア（必須=3, 指名=2, 任意=1 の外勤先に行くとプラス）
    # 旧 nomination_term は priority_term に統合（指名=2.0 が自然にボーナスとして機能）
    priority_term = pulp.lpSum(
        x[(doc_id, cid, ds)] * priority_map.get((doc_id, cid), 0)
        for doc_id in doc_ids
        for (cid, ds) in slots
    )

    # △日ペナルティ（できれば避けたい日に割り当てるとペナルティ）
    avoid_penalty = pulp.lpSum(
        x[(doc_id, cid, ds)]
        for doc_id in doc_ids
        for (cid, ds) in slots
        if ds in avoid_map.get(doc_id, set())
    )

    # 回数の均等性（各医員の総外勤回数のばらつき）
    count_per_doc = {}
    for doc_id in doc_ids:
        count_per_doc[doc_id] = pulp.lpSum(
            x[(doc_id, cid, ds)] for (cid, ds) in slots
        )
    avg_count = pulp.lpSum(count_per_doc[d] for d in doc_ids) / n_docs
    count_dev_p = {}
    count_dev_m = {}
    for doc_id in doc_ids:
        count_dev_p[doc_id] = pulp.LpVariable(f"cnt_dp_{doc_id}", lowBound=0)
        count_dev_m[doc_id] = pulp.LpVariable(f"cnt_dm_{doc_id}", lowBound=0)
        prob += count_per_doc[doc_id] - avg_count == count_dev_p[doc_id] - count_dev_m[doc_id]
    count_variance = pulp.lpSum(count_dev_p[d] + count_dev_m[d] for d in doc_ids)

    # 日別外勤先希望ボーナス（特定日に特定外勤先を希望した場合のプラス）
    date_clinic_bonus = pulp.lpSum(
        x[(doc_id, cid, ds)]
        for doc_id in doc_ids
        for (cid, ds) in slots
        if date_clinic_req_map.get(doc_id, {}).get(ds) == cid
    )

    # 適合性スコア項（MLモデルによるペアスコア）
    if suitability_scores:
        suitability_term = pulp.lpSum(
            x[(doc_id, cid, ds)] * suitability_scores.get((doc_id, cid), 0.5)
            for doc_id in doc_ids
            for (cid, ds) in slots
        )
    else:
        suitability_term = 0

    # ◎制約緩和ペナルティ（relax_must=True時のみ有効）
    must_penalty = pulp.lpSum(
        100.0 * slack for slack in must_slack_vars.values()
    ) if must_slack_vars else 0

    # 掛け持ちペナルティ（同一日2外勤は大きなペナルティで最終手段にする）
    double_shift_penalty = 0
    if ds_pairs:
        ds_over = {}  # 同一日の割当が2になった場合を検出する補助変数
        for doc_id in doc_ids:
            for ds in all_dates:
                relevant = [(c, d) for c, d in slots if d == ds]
                if len(relevant) < 2:
                    continue
                day_sum = pulp.lpSum(x[(doc_id, c, d)] for c, d in relevant)
                # over >= day_sum - 1 (day_sum=2のとき over>=1)
                over = pulp.LpVariable(f"ds_over_{doc_id}_{ds}", lowBound=0)
                prob += over >= day_sum - 1
                ds_over[(doc_id, ds)] = over
        if ds_over:
            double_shift_penalty = pulp.lpSum(
                50.0 * v for v in ds_over.values()
            )

    # 未割当ペナルティ（allow_unfilled時のみ有効）
    # 他の全項（報酬ばらつき等、最大でも ~1e7 規模）を確実に上回る超大係数にし、
    # 「埋められる枠は必ず埋める・空きは真の最終手段」を保証する
    unfilled_penalty = pulp.lpSum(
        1e9 * s for s in slot_shortage.values()
    ) if slot_shortage else 0

    # モードに応じた重み設定
    #   w_var:  報酬ばらつき
    #   w_pref: 医員希望外勤先
    #   w_pri:  優先度（必須=3/指名=2/任意=1/除外=0）
    #   w_avoid: △日ペナルティ
    #   w_cnt:  回数均等
    #   w_dcr:  日別外勤先希望
    #   w_suit: ML適合性スコア
    if mode == "balanced":
        w_var, w_pref, w_pri, w_avoid, w_cnt, w_dcr, w_suit = 10.0, -1.0, -2.0, 3.0, 5.0, -3.0, -3.0
    elif mode == "preference":
        w_var, w_pref, w_pri, w_avoid, w_cnt, w_dcr, w_suit = 2.0, -5.0, -3.0, 3.0, 3.0, -5.0, -2.0
    elif mode == "affinity":
        w_var, w_pref, w_pri, w_avoid, w_cnt, w_dcr, w_suit = 2.0, -2.0, -5.0, 3.0, 3.0, -3.0, -2.0
    elif mode == "ml_integrated":
        w_var, w_pref, w_pri, w_avoid, w_cnt, w_dcr, w_suit = 5.0, -2.0, -2.0, 3.0, 3.0, -3.0, -5.0
    elif mode == "ml_salary":
        # ML適合性 + 給与均等重視
        w_var, w_pref, w_pri, w_avoid, w_cnt, w_dcr, w_suit = 10.0, -1.0, -1.0, 3.0, 3.0, -2.0, -5.0
    elif mode == "ml_preference":
        # ML適合性 + 希望重視
        w_var, w_pref, w_pri, w_avoid, w_cnt, w_dcr, w_suit = 3.0, -5.0, -3.0, 3.0, 2.0, -5.0, -5.0
    elif mode == "ml_count":
        # ML適合性 + 回数均等重視
        w_var, w_pref, w_pri, w_avoid, w_cnt, w_dcr, w_suit = 3.0, -1.0, -1.0, 3.0, 10.0, -2.0, -5.0
    else:
        w_var, w_pref, w_pri, w_avoid, w_cnt, w_dcr, w_suit = 5.0, -2.0, -3.0, 3.0, 5.0, -3.0, -3.0

    # suitability_scores が未提供の場合、適合性項の重みをゼロにする
    if not suitability_scores:
        w_suit = 0

    # 報酬が0の場合は回数均等をメインにする
    if all(fee_map.get(cid, 0) == 0 for cid in fee_map):
        w_var = 0

    prob += (
        w_var * variance_term
        + w_pref * preference_term
        + w_pri * priority_term
        + w_avoid * avoid_penalty
        + w_cnt * count_variance
        + w_dcr * date_clinic_bonus
        + w_suit * suitability_term
        + must_penalty
        + double_shift_penalty
        + unfilled_penalty
    )

    # ---- 求解 ----
    solver = pulp.PULP_CBC_CMD(msg=0, timeLimit=30)
    status = prob.solve(solver)

    if pulp.LpStatus[status] != "Optimal":
        return None

    # ---- 結果抽出 ----
    assignments = []
    for (cid, ds) in slots:
        for doc_id in doc_ids:
            if pulp.value(x[(doc_id, cid, ds)]) > 0.5:
                assignments.append({
                    "date": ds,
                    "clinic_id": cid,
                    "doctor_id": doc_id,
                })

    # 統計
    doc_earnings = {d: 0 for d in doc_ids}
    doc_counts = {d: 0 for d in doc_ids}
    for a in assignments:
        doc_earnings[a["doctor_id"]] += fee_map.get(a["clinic_id"], 0)
        doc_counts[a["doctor_id"]] += 1

    earnings_list = list(doc_earnings.values())
    total_var = float(np.std(earnings_list)) if earnings_list else 0

    # 満足度スコア
    sat = 0
    for a in assignments:
        did, cid = a["doctor_id"], a["clinic_id"]
        if cid in pref_clinics_map.get(did, set()):
            sat += 1
        sat += priority_map.get((did, cid), 0)

    # 未割当スロット（allow_unfilled時のみ発生しうる）
    unfilled_slots = []
    for (cid, ds), s in slot_shortage.items():
        n = int(round(pulp.value(s) or 0))
        if n > 0:
            unfilled_slots.append({"date": ds, "clinic_id": cid, "shortage": n})

    return {
        "assignments": assignments,
        "doctor_earnings": doc_earnings,
        "doctor_counts": doc_counts,
        "total_variance": total_var,
        "satisfaction_score": float(sat),
        "status": pulp.LpStatus[status],
        "unfilled_slots": unfilled_slots,
    }


def solve_with_relaxation(
    doctors, clinics, saturdays, preferences, affinities,
    mode="balanced", previous_earnings=None, date_overrides=None,
    suitability_scores=None, double_shift_pairs=None,
) -> dict | None:
    """段階的制約緩和付きの最適化。Infeasible時に制約を段階的に緩和して再試行。

    Returns:
        dict: solve_schedule の結果に "relaxations" キーを追加
    """
    relaxations = []

    # Step 0: 全制約で試行（掛け持ちなし）
    result = solve_schedule(
        doctors, clinics, saturdays, preferences, affinities,
        mode=mode, previous_earnings=previous_earnings,
        date_overrides=date_overrides,
        suitability_scores=suitability_scores,
    )
    if result:
        result["relaxations"] = []
        return result

    # Step 1: 掛け持ちペアが登録されていれば、同一日2外勤を許可して再試行
    # （◎必須制約は緩和せず維持する）
    if double_shift_pairs:
        relaxations.append("掛け持ちペアによる同一日2外勤を許可")
        result = solve_schedule(
            doctors, clinics, saturdays, preferences, affinities,
            mode=mode, previous_earnings=previous_earnings,
            date_overrides=date_overrides,
            suitability_scores=suitability_scores,
            double_shift_pairs=double_shift_pairs,
        )
        if result:
            result["relaxations"] = list(relaxations)
            return result

    # Step 2: 最終手段 — 一部スロットを未割当として許容し部分解を返す
    # （掛け持ちも併用して埋まる枠を最大化する。◎必須制約は据え置き）
    result = solve_schedule(
        doctors, clinics, saturdays, preferences, affinities,
        mode=mode, previous_earnings=previous_earnings,
        date_overrides=date_overrides,
        suitability_scores=suitability_scores,
        double_shift_pairs=double_shift_pairs,
        allow_unfilled=True,
    )
    if result and result.get("unfilled_slots"):
        n = sum(s["shortage"] for s in result["unfilled_slots"])
        relaxations.append(f"{n}枠を未割当として許容（要手動割当）")
        result["relaxations"] = list(relaxations)
        return result
    if result:
        # allow_unfilled でも未割当ゼロ（＝実は解けた）ならそのまま返す
        result["relaxations"] = list(relaxations)
        return result

    return None  # 解なし（◎必須制約の矛盾など、未割当許容でも解けない）


def diagnose_infeasibility(
    doctors, clinics, saturdays, preferences, affinities,
    date_overrides=None, ds_pairs=None,
) -> list[str]:
    """制約を満たせない原因の診断情報を返す"""
    issues = []
    overrides = date_overrides or {}
    from components.display_utils import build_display_name_map
    clinic_name = {c["id"]: c["name"] for c in clinics}
    doc_name = build_display_name_map(doctors)

    # スロット一覧を構築: [(clinic_id, date_str, required)]
    slots = get_required_slots(clinics, saturdays, overrides)
    slots_by_date = {}
    for cid, ds, req in slots:
        slots_by_date[ds] = slots_by_date.get(ds, 0) + req

    total_required = sum(r for _, _, r in slots)

    # 希望・優先度マップ
    ng_map = {}
    post_night_map = {}
    for p in preferences:
        ng_map[p["doctor_id"]] = set(p.get("ng_dates", []))
        pn = set(p.get("post_night_dates") or [])
        if pn:
            post_night_map[p["doctor_id"]] = pn

    priority_map = {}
    for a in affinities:
        priority_map[(a["doctor_id"], a["clinic_id"])] = a["weight"]

    # 限定メンバー（WL）: 外勤先マスタの fixed_doctors から構築
    clinic_fixed = {}
    for c in clinics:
        fd = c.get("fixed_doctors") or []
        if fd:
            clinic_fixed[c["id"]] = set(fd)

    clinic_excluded = {}
    must_pairs = {}
    for (did, cid), w in priority_map.items():
        if w == PRIORITY_MANDATORY:
            must_pairs.setdefault(did, []).append(cid)
        elif w == PRIORITY_EXCLUDED:
            clinic_excluded.setdefault(cid, set()).add(did)

    clinic_time_slot = {c["id"]: c.get("time_slot", "") for c in clinics}

    # --- 基本情報 ---
    issues.append(f"**基本情報**: 医員{len(doctors)}人 / スロット{total_required}枠 / 日数{len(slots_by_date)}日")
    cap = sum(d.get("max_assignments", 0) or 99 for d in doctors)
    issues.append(f"**月回数上限合計**: {cap}（必要: {total_required}）")

    # --- 日別サマリー ---
    day_problems = []
    for ds in sorted(slots_by_date):
        req = slots_by_date[ds]
        available = [d for d in doctors if ds not in ng_map.get(d["id"], set())]
        if len(available) < req:
            day_problems.append(f"{ds}: 必要{req}人だが利用可能{len(available)}人（NG日超過）")
    if day_problems:
        issues.append("**日別の医員不足**:")
        issues.extend(day_problems)

    # --- スロット別: 割当可能医員数チェック ---
    slot_problems = []
    for cid, ds, req in slots:
        eligible = []
        for d in doctors:
            did = d["id"]
            if ds in ng_map.get(did, set()):
                continue
            if priority_map.get((did, cid)) == PRIORITY_EXCLUDED:
                continue
            fixed = clinic_fixed.get(cid, set())
            if fixed and did not in fixed:
                continue
            if ds in post_night_map.get(did, set()) and clinic_time_slot.get(cid, "") != "PM":
                continue
            eligible.append(did)
        if len(eligible) < req:
            names = ", ".join(doc_name.get(e, "?") for e in eligible) or "なし"
            slot_problems.append(
                f"{ds} {clinic_name.get(cid, '?')}: "
                f"必要{req}人だが割当可能{len(eligible)}人（{names}）"
            )
    if slot_problems:
        issues.append("**割当可能医員が不足しているスロット**:")
        issues.extend(slot_problems)

    # --- 必須メンバー月1回以上 vs NG日 ---
    must_problems = []
    for did, cids in must_pairs.items():
        for cid in cids:
            clinic_slots = [(c, d) for c, d, _ in slots if c == cid]
            available_slots = [
                d for c, d in clinic_slots
                if d not in ng_map.get(did, set())
                and not (d in post_night_map.get(did, set()) and clinic_time_slot.get(cid, "") != "PM")
            ]
            if not available_slots:
                must_problems.append(
                    f"{doc_name.get(did, '?')} は {clinic_name.get(cid, '?')} の必須メンバーだが"
                    f"全日程がNG/制約により割当不可"
                )
    if must_problems:
        issues.append("**必須メンバー制約の矛盾**:")
        issues.extend(must_problems)

    # --- 同一日スロット数 vs 利用可能医員（制約込み） ---
    day_detail_problems = []
    for ds in sorted(slots_by_date):
        day_slots = [(cid, req) for cid, d, req in slots if d == ds]
        day_req = sum(r for _, r in day_slots)
        # この日に何らかのスロットに割当可能な医員
        available_any = set()
        for d in doctors:
            did = d["id"]
            if ds in ng_map.get(did, set()):
                continue
            for cid, _ in day_slots:
                if priority_map.get((did, cid)) == PRIORITY_EXCLUDED:
                    continue
                fixed = clinic_fixed.get(cid, set())
                if fixed and did not in fixed:
                    continue
                if ds in post_night_map.get(did, set()) and clinic_time_slot.get(cid, "") != "PM":
                    continue
                available_any.add(did)
                break
        if len(available_any) < day_req:
            day_detail_problems.append(
                f"{ds}: 必要{day_req}人だが制約込みで利用可能{len(available_any)}人"
            )
    if day_detail_problems:
        issues.append("**日別の制約込み医員不足**:")
        issues.extend(day_detail_problems)

    # --- 容量の余裕チェック ---
    slack = cap - total_required
    if slack <= 2:
        issues.append(f"**容量の余裕が非常に少ない**: 上限合計{cap} - 必要{total_required} = 余裕{slack}枠。"
                       "NG日や制約により実質的に不足する可能性が高いです")

    # --- 医員ごとの実質割当可能スロット数 ---
    doc_eligible_count = {}
    doc_eligible_slots = {}
    for d in doctors:
        did = d["id"]
        eligible = []
        for cid, ds, req in slots:
            if ds in ng_map.get(did, set()):
                continue
            if priority_map.get((did, cid)) == PRIORITY_EXCLUDED:
                continue
            fixed = clinic_fixed.get(cid, set())
            if fixed and did not in fixed:
                continue
            if ds in post_night_map.get(did, set()) and clinic_time_slot.get(cid, "") != "PM":
                continue
            eligible.append((cid, ds))
        # 同一日は1枠しか使えないので、割当可能日数でカウント
        eligible_dates = set(ds for _, ds in eligible)
        raw_ma = d.get("max_assignments")
        if raw_ma is not None and raw_ma == 0:
            max_a = 0
        else:
            max_a = raw_ma if raw_ma and raw_ma > 0 else 99
        effective = min(len(eligible_dates), max_a)
        doc_eligible_count[did] = effective
        doc_eligible_slots[did] = eligible

    effective_cap = sum(doc_eligible_count.values())
    if effective_cap < total_required:
        issues.append(f"**実質容量不足**: 制約考慮後の割当可能合計={effective_cap}枠 < 必要{total_required}枠")
        # 制約で大きく制限されている医員を表示
        constrained = []
        for d in doctors:
            did = d["id"]
            max_a = d.get("max_assignments", 0) or 99
            if doc_eligible_count[did] < max_a:
                constrained.append(
                    f"{doc_name[did]}: 上限{max_a}回だが実質{doc_eligible_count[did]}枠のみ可能"
                )
        if constrained:
            issues.append("**制約で制限されている医員**:")
            issues.extend(constrained[:10])

    # --- 日別の詳細分析（WLロックイン検出） ---
    day_analysis = []
    for ds in sorted(slots_by_date):
        day_slots_list = [(cid, req) for cid, d, req in slots if d == ds]
        day_req = sum(r for _, r in day_slots_list)

        # スロットごとの割当可能医員
        slot_eligible = {}
        for cid, req in day_slots_list:
            eligible = []
            for d in doctors:
                did = d["id"]
                if ds in ng_map.get(did, set()):
                    continue
                if priority_map.get((did, cid)) == PRIORITY_EXCLUDED:
                    continue
                fixed = clinic_fixed.get(cid, set())
                if fixed and did not in fixed:
                    continue
                if ds in post_night_map.get(did, set()) and clinic_time_slot.get(cid, "") != "PM":
                    continue
                eligible.append(did)
            slot_eligible[cid] = eligible

        # WLロックイン: WLスロットで割当可能がちょうど必要人数 → その医員は他に使えない
        locked = set()
        lock_details = []
        for cid, req in day_slots_list:
            elig = slot_eligible.get(cid, [])
            if clinic_fixed.get(cid) and len(elig) <= req:
                locked.update(elig)
                names = ", ".join(doc_name.get(e, "?") for e in elig)
                lock_details.append(
                    f"  {clinic_name.get(cid, '?')}(限定): 割当可能{len(elig)}人={names} → 全員ロック"
                )

        # ロックイン後の残りスロット vs 残り医員
        remaining_req = sum(r for cid, r in day_slots_list if not clinic_fixed.get(cid) or len(slot_eligible.get(cid, [])) > r)
        all_available = set()
        for cid, _ in day_slots_list:
            all_available.update(slot_eligible.get(cid, []))
        remaining_docs = all_available - locked
        # ロック済み医員を除いた非WLスロットの割当可能数
        non_locked_req = 0
        for cid, req in day_slots_list:
            if cid in clinic_fixed and len(slot_eligible.get(cid, [])) <= req:
                continue  # このスロットはロック済み
            non_locked_req += req

        if locked and len(remaining_docs) < non_locked_req:
            day_analysis.append(
                f"**{ds}**: 限定メンバーのロックインにより残り医員が不足"
            )
            day_analysis.extend(lock_details)
            day_analysis.append(
                f"  残りスロット{non_locked_req}枠に対し残り医員{len(remaining_docs)}人"
            )

    if day_analysis:
        issues.append("**日別のロックイン分析**:")
        issues.extend(day_analysis)

    # --- 必須予約による容量圧迫 ---
    must_reserved = 0
    must_details = []
    for did, cids in must_pairs.items():
        must_reserved += len(cids)
        if len(cids) > 1:
            cnames = ", ".join(clinic_name.get(cid, "?") for cid in cids)
            must_details.append(
                f"{doc_name.get(did, '?')}: {len(cids)}件の必須（{cnames}）"
            )
    if must_reserved > 0:
        free_cap = effective_cap - must_reserved
        issues.append(
            f"**必須予約**: {must_reserved}枠が必須で予約済み → "
            f"自由に使える容量={effective_cap}-{must_reserved}={free_cap}枠"
            f"（残り必要: {total_required - must_reserved}枠）"
        )
        if must_details:
            issues.extend(must_details)
        if free_cap < total_required - must_reserved:
            issues.append("⚠ 必須予約後の自由容量が不足しています")

    # --- 日別の二部マッチング（最大割当）チェック ---
    # 各スロットに十分な候補がいても、同一日1人1枠の制約で割当不可能なケースを検出
    def _max_matching(adj, left_nodes, right_nodes):
        """Hopcroft-Karp風の二部最大マッチング（DFS）"""
        match_r = {}
        def dfs(u, visited):
            for v in adj.get(u, []):
                if v in visited:
                    continue
                visited.add(v)
                if v not in match_r or dfs(match_r[v], visited):
                    match_r[v] = u
                    return True
            return False
        count = 0
        for u in left_nodes:
            if dfs(u, set()):
                count += 1
        return count

    matching_problems = []
    for ds in sorted(slots_by_date):
        day_slots_list = [(cid, req) for cid, d, req in slots if d == ds]
        day_req = sum(r for _, r in day_slots_list)

        # スロットを展開（2人体制は2枠）: slot_idx → clinic_id
        expanded_slots = []
        for cid, req in day_slots_list:
            for _ in range(req):
                expanded_slots.append(cid)

        # 利用可能な医員（NG/max_assignments=0 を除外）
        day_doctors = []
        for d in doctors:
            did = d["id"]
            if ds in ng_map.get(did, set()):
                continue
            ma = d.get("max_assignments")
            if ma is not None and ma == 0:
                continue
            day_doctors.append(did)

        # 二部グラフ: 医員 → 割当可能なスロット（展開済みインデックス）
        adj = {}
        for did in day_doctors:
            reachable = []
            for si, cid in enumerate(expanded_slots):
                if priority_map.get((did, cid)) == PRIORITY_EXCLUDED:
                    continue
                fixed = clinic_fixed.get(cid, set())
                if fixed and did not in fixed:
                    continue
                if ds in post_night_map.get(did, set()) and clinic_time_slot.get(cid, "") != "PM":
                    continue
                reachable.append(si)
            if reachable:
                adj[did] = reachable

        max_match = _max_matching(adj, day_doctors, list(range(len(expanded_slots))))
        if max_match < day_req:
            # どのスロットが埋まらないか特定
            slot_details = []
            for cid, req in day_slots_list:
                elig = []
                for did in day_doctors:
                    if priority_map.get((did, cid)) == PRIORITY_EXCLUDED:
                        continue
                    fixed = clinic_fixed.get(cid, set())
                    if fixed and did not in fixed:
                        continue
                    if ds in post_night_map.get(did, set()) and clinic_time_slot.get(cid, "") != "PM":
                        continue
                    elig.append(did)
                names = ", ".join(doc_name.get(e, "?") for e in elig)
                slot_details.append(f"  {clinic_name.get(cid, '?')}: 候補{len(elig)}人（{names}）")
            matching_problems.append(
                f"**{ds}**: {day_req}枠中{max_match}枠しか割当不可（医員の重複制約）"
            )
            matching_problems.extend(slot_details)
    if matching_problems:
        issues.append("**日別マッチング分析（同一日1人1枠の制約考慮）**:")
        issues.extend(matching_problems)

    # --- 全日程通しの実行可能性チェック（PuLP簡易LP） ---
    # 必須制約を除いた全ハード制約で最大何枠埋められるかを計算
    try:
        feas_prob = pulp.LpProblem("FeasCheck", pulp.LpMaximize)
        feas_x = {}
        active_dids = set()
        for d in doctors:
            did = d["id"]
            raw_ma = d.get("max_assignments")
            if raw_ma is not None and raw_ma == 0:
                continue
            for cid, ds, req in slots:
                if ds in ng_map.get(did, set()):
                    continue
                if priority_map.get((did, cid)) == PRIORITY_EXCLUDED:
                    continue
                fixed = clinic_fixed.get(cid, set())
                if fixed and did not in fixed:
                    continue
                if ds in post_night_map.get(did, set()) and clinic_time_slot.get(cid, "") != "PM":
                    continue
                feas_x[(did, cid, ds)] = pulp.LpVariable(f"f_{did}_{cid}_{ds}", cat=pulp.LpBinary)
                active_dids.add(did)

        feas_prob += pulp.lpSum(feas_x.values())

        # 各スロットに最大 required 人
        for cid, ds, req in slots:
            relevant = [feas_x[k] for k in feas_x if k[1] == cid and k[2] == ds]
            if relevant:
                feas_prob += pulp.lpSum(relevant) <= req

        # 同一日に1人1枠
        all_dates = sorted(slots_by_date.keys())
        for did in active_dids:
            for ds in all_dates:
                relevant = [feas_x[k] for k in feas_x if k[0] == did and k[2] == ds]
                if relevant:
                    feas_prob += pulp.lpSum(relevant) <= 1

        # 月回数上限
        for d in doctors:
            did = d["id"]
            raw_ma = d.get("max_assignments")
            if raw_ma and raw_ma > 0:
                relevant = [feas_x[k] for k in feas_x if k[0] == did]
                if relevant:
                    feas_prob += pulp.lpSum(relevant) <= raw_ma

        solver = pulp.PULP_CBC_CMD(msg=0, timeLimit=5)
        feas_prob.solve(solver)
        max_assignable = int(sum(pulp.value(v) or 0 for v in feas_x.values()))

        if max_assignable < total_required:
            issues.append(
                f"**全日程の実行可能性チェック**: 全ハード制約下で最大{max_assignable}枠のみ割当可能"
                f"（必要{total_required}枠、{total_required - max_assignable}枠不足）"
            )
            # 日ごとの不足を表示
            for ds in all_dates:
                day_assigned = int(sum(
                    pulp.value(feas_x[k]) or 0
                    for k in feas_x if k[2] == ds
                ))
                day_needed = slots_by_date[ds]
                if day_assigned < day_needed:
                    # どのスロットが埋まらなかったか
                    unfilled = []
                    for cid, d_s, req in slots:
                        if d_s != ds:
                            continue
                        filled = int(sum(
                            pulp.value(feas_x[k]) or 0
                            for k in feas_x if k[1] == cid and k[2] == ds
                        ))
                        if filled < req:
                            elig = [did for did in active_dids
                                    if (did, cid, ds) in feas_x]
                            names = ", ".join(doc_name.get(e, "?") for e in elig)
                            unfilled.append(
                                f"  {clinic_name.get(cid, '?')}: 候補{len(elig)}人（{names}）"
                            )
                    if unfilled:
                        issues.append(f"  {ds}: {day_needed}枠中{day_assigned}枠のみ割当可能")
                        issues.extend(unfilled)

            # ボトルネック医員
            bottleneck = []
            for d in doctors:
                did = d["id"]
                raw_ma = d.get("max_assignments")
                if raw_ma is not None and raw_ma == 0:
                    bottleneck.append(f"  {doc_name[did]}: max_assignments=0（割当対象外）")
                    continue
                ma = raw_ma if raw_ma and raw_ma > 0 else 99
                eligible_days = set(ds for _, ds in doc_eligible_slots.get(did, []))
                if len(eligible_days) < ma:
                    bottleneck.append(
                        f"  {doc_name[did]}: 上限{ma}回だが利用可能{len(eligible_days)}日"
                    )
            if bottleneck:
                issues.append("**ボトルネック医員**:")
                issues.extend(bottleneck[:10])
    except Exception:
        pass  # LP構築エラー時はスキップ

    # --- 掛け持ちペアの案内 ---
    if ds_pairs:
        pair_descs = []
        for p in ds_pairs:
            am_name = clinic_name.get(p["am_clinic_id"], "?")
            pm_name = clinic_name.get(p["pm_clinic_id"], "?")
            pair_descs.append(f"{am_name} → {pm_name}")
        issues.append(
            f"**掛け持ちペア登録あり**: {', '.join(pair_descs)}。"
            "通常の制約で解がない場合、掛け持ち（同一日2外勤）を許可して再試行します"
        )
    else:
        issues.append(
            "**掛け持ちペア未登録**: 外勤先マスタで掛け持ちペアを登録すると、"
            "人手不足時に同一日2外勤による解決が可能になります"
        )

    # --- 最終フォールバック ---
    if len(issues) == 2:
        issues.append("個別の制約は問題ありませんが、組み合わせにより解がない可能性があります。"
                       "NG日や限定メンバー・必須設定の緩和を検討してください")

    return issues


def generate_multiple_plans(
    doctors, clinics, saturdays, preferences, affinities,
    previous_earnings=None, date_overrides=None,
    suitability_scores=None, double_shift_pairs=None,
) -> list[dict]:
    """複数のプラン（案）を生成

    suitability_scores が提供された場合:
      ML適合性スコアベースの3案を生成（重みバランスを変えて多様性を確保）
    suitability_scores が未提供の場合:
      従来の3案（給与均等, 希望重視, 優先度重視）を生成
    """
    plans = []
    if suitability_scores:
        modes = [
            ("ml_salary", "案A: ML + 給与均等重視"),
            ("ml_preference", "案B: ML + 希望重視"),
            ("ml_count", "案C: ML + 回数均等重視"),
        ]
    else:
        modes = [
            ("balanced", "案A: 給与均等重視"),
            ("preference", "案B: 希望重視"),
            ("affinity", "案C: 優先度重視"),
        ]
    for mode, label in modes:
        result = solve_with_relaxation(
            doctors, clinics, saturdays, preferences, affinities,
            mode=mode, previous_earnings=previous_earnings,
            date_overrides=date_overrides,
            suitability_scores=suitability_scores,
            double_shift_pairs=double_shift_pairs,
        )
        if result:
            result["plan_name"] = label
            result["mode"] = mode
            plans.append(result)
    return plans
