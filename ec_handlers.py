"""试炼（EC / エクストラコンテンツ / 天月试炼）的关卡列表接口。

**「天月试炼关卡没有」的根因**：`ecTop` / `ecProgress` 这两个响应压根没有
handler，一直吃 `empty_responses.json` 里的空桩：

    "ecProgress": {"ecs": []},
    "ecTop": {"default_ec_id": "", "details": []},

客户端拿到两个空列表 → 试炼界面一个关卡都不列。

DTO（dump.cs:440262 起）：

    EcTopResponseDto
        string default_ec_id
        EcTopDetailsResponseData[] details
            string ec_id; bool unlock;
            { string card_id; } evolution
            { string ec_stage_id; bool cleared; }[] stages
            bool cleared

    EcProgressResponseDto
        EcProgressEcsResponseData[] ecs
            string ec_id; bool unlock;
            { string ec_stage_id; bool cleared; bool unlock; int progress;
              { string ec_mission_id; bool cleared; bool unlock; int progress; }[] missions;
            }[] stages
            bool cleared

数据源（现成的，一张都不用补）：

    ec                19 行   每个角色一个试炼（有村诗音的试炼 / 吉良小百合的试炼 …）
    ec_stage         114 行   19 角色 × 6 层
    ec_mission       779 行   每个 stage 2~9 条任务
    ec_reincarnation 114 行   转生用的卡

★★★ 2026-11-05：原来这里把 `cleared` / `progress` 全部写死 False / 0，
   导致「打完关卡试炼界面仍显示未通关、任务进度永远 0」。现在全部从存档算：

       cleared(stage)  <- 该层 area 里**所有**关卡都在 userStage 里
       progress(stage) <- 该层已通关的关卡数
       mission         <- 按 ec_mission.detail.category 分 7 类，见 _mission_state
       cleared(ec)     <- 该角色 6 层全部通关

`unlock` 仍然一律 True（宁可全开也别锁，和 refle 那边同一个教训）。

    import ec_handlers
    ec_handlers.install(RESPONSE_HANDLERS, _master_config)
"""


def install(handlers, master_config):

    def _cfg():
        return master_config() if callable(master_config) else (master_config or {})

    def _seq(x):
        try:
            return int(x.get("sequence") or 0)
        except (TypeError, ValueError):
            return 0

    def _index(rows, key):
        out = {}
        for r in rows:
            out.setdefault(r.get(key) or "", []).append(r)
        return out

    # ---------------------------------------------------------------- 存档读取
    def _cleared_ids(state):
        """userStage 里所有通关的 stage_id。"""
        us = state.get("userStage") or {}
        rows = us.get("stages") if isinstance(us, dict) else None
        out = set()
        for r in (rows or []):
            if isinstance(r, dict) and r.get("stage_id"):
                out.add(str(r["stage_id"]))
        return out

    def _area_stages():
        """area_id -> [stage_id]（只收 ec_ 开头的层）。"""
        out = {}
        for a in ((_cfg().get("area") or {}).get("data") or []):
            if not isinstance(a, dict):
                continue
            aid = str(a.get("area_id") or "")
            if not aid.startswith("ec_"):
                continue
            ids = []
            for v in (a.get("stages") or {}).values():
                if isinstance(v, list):
                    ids.extend(str(x) for x in v if x)
            out[aid] = ids
        return out

    def _ec_area(ec_stage_id):
        """ec_stage_id -> area_id：'air_1' -> 'ec_air_01'。"""
        p = str(ec_stage_id or "").rsplit("_", 1)
        if len(p) == 2 and p[1].isdigit():
            return "ec_%s_%02d" % (p[0], int(p[1]))
        return ""

    def _intimacy(state):
        """character_id -> 亲密度等级（userCharacter.intimacy.level）。"""
        out = {}
        uc = state.get("userCharacter") or {}
        rows = uc.get("characters") if isinstance(uc, dict) else None
        for r in (rows or []):
            if not isinstance(r, dict):
                continue
            cid = str(r.get("character_id") or "")
            it = r.get("intimacy") or {}
            if cid and isinstance(it, dict):
                try:
                    out[cid] = int(it.get("level") or 0)
                except (TypeError, ValueError):
                    pass
        return out

    def _items(state):
        """item_id -> 持有数量。"""
        out = {}
        il = state.get("itemList") or {}
        rows = il.get("list") if isinstance(il, dict) else None
        for r in (rows or []):
            if not isinstance(r, dict):
                continue
            iid = str(r.get("item_id") or "")
            if iid:
                try:
                    out[iid] = int(r.get("quantity") or 0)
                except (TypeError, ValueError):
                    pass
        return out

    def _card_phase(state):
        """card_id -> phase（限界突破）。"""
        out = {}
        uc = state.get("userCard") or {}
        rows = uc.get("cards") if isinstance(uc, dict) else None
        for r in (rows or []):
            if not isinstance(r, dict):
                continue
            cid = str(r.get("card_id") or "")
            if cid:
                try:
                    out[cid] = int(r.get("phase") or 0)
                except (TypeError, ValueError):
                    pass
        return out

    def _reincarnated(state):
        """已转生的 ec_id 集合（userEcReincarnation）。"""
        ue = state.get("userEcReincarnation") or {}
        rows = ue.get("reincarnations") if isinstance(ue, dict) else None
        out = {}
        for r in (rows or []):
            if isinstance(r, dict):
                eid = str(r.get("ec_id") or "")
                cid = str(r.get("card_id") or "")
                if eid:
                    out[eid] = cid
        return out

    # ------------------------------------------------------------ 任务达成条件
    def _mission_state(m, cleared, area_map, intimacy, items, phases):
        """(cleared, progress) —— category 见 ec_mission.detail。"""
        d = m.get("detail") or {}
        try:
            cat = int(d.get("category") or 0)
            need = int(d.get("value") or 0)
        except (TypeError, ValueError):
            cat, need = 0, 0
        target = str(d.get("target_id") or "")

        # 0/3：该层全部关卡（0=关卡完成 / 3=观看剧情，剧情没有存档记录，
        #      按「该层已通关」推断，至少不会永远卡在 0）
        if cat in (0, 3):
            ids = area_map.get(target) or []
            got = sum(1 for x in ids if x in cleared)
            return (bool(ids) and got >= len(ids)), got
        # 4：亲密度到 Lv
        if cat == 4:
            lv = int(intimacy.get(target) or 0)
            return lv >= need, lv
        # 5：收集道具
        if cat == 5:
            qty = int(items.get(target) or 0)
            return qty >= need, qty
        # 6：限界突破
        if cat == 6:
            ph = int(phases.get(target) or 0)
            return ph >= need, ph
        # 7：月衣覚醒（服务端还没有这条记录）
        return False, 0

    # ------------------------------------------------------------------ 响应
    def ec_top(state, data):
        cfg = _cfg()
        ecs = sorted(((cfg.get("ec") or {}).get("data") or []), key=_seq)
        by_ec = _index((cfg.get("ec_stage") or {}).get("data") or [], "ec_id")
        cleared = _cleared_ids(state)
        area_map = _area_stages()
        rein = _reincarnated(state)

        details = []
        for e in ecs:
            eid = e.get("ec_id") or ""
            stages = []
            all_clear = True
            for s in sorted(by_ec.get(eid, []), key=_seq):
                sid = s.get("ec_stage_id") or ""
                ids = area_map.get(_ec_area(sid)) or []
                ok = bool(ids) and all(x in cleared for x in ids)
                if not ok:
                    all_clear = False
                stages.append({"ec_stage_id": sid, "cleared": ok})
            if not stages:
                all_clear = False
            details.append({
                "ec_id": eid,
                "unlock": True,
                "evolution": {"card_id": rein.get(eid, "")},
                "stages": stages,
                "cleared": all_clear,
            })
        return {
            "default_ec_id": (ecs[0].get("ec_id") if ecs else "") or "",
            "details": details,
        }

    def ec_progress(state, data):
        cfg = _cfg()
        ecs = sorted(((cfg.get("ec") or {}).get("data") or []), key=_seq)
        by_ec = _index((cfg.get("ec_stage") or {}).get("data") or [], "ec_id")
        by_stage = _index((cfg.get("ec_mission") or {}).get("data") or [],
                          "ec_stage_id")
        cleared = _cleared_ids(state)
        area_map = _area_stages()
        intimacy = _intimacy(state)
        items = _items(state)
        phases = _card_phase(state)

        out = []
        for e in ecs:
            eid = e.get("ec_id") or ""
            stages = []
            all_clear = True
            for s in sorted(by_ec.get(eid, []), key=_seq):
                sid = s.get("ec_stage_id") or ""
                ids = area_map.get(_ec_area(sid)) or []
                got = sum(1 for x in ids if x in cleared)
                ok = bool(ids) and got >= len(ids)
                if not ok:
                    all_clear = False
                missions = []
                for m in sorted(by_stage.get(sid, []), key=_seq):
                    mc, mp = _mission_state(m, cleared, area_map,
                                            intimacy, items, phases)
                    missions.append({
                        "ec_mission_id": m.get("ec_mission_id") or "",
                        "cleared": mc,
                        "unlock": True,
                        "progress": mp,
                    })
                stages.append({
                    "ec_stage_id": sid,
                    "cleared": ok,
                    "unlock": True,
                    "progress": got,
                    "missions": missions,
                })
            if not stages:
                all_clear = False
            out.append({
                "ec_id": eid,
                "unlock": True,
                "stages": stages,
                "cleared": all_clear,
            })
        return {"ecs": out}

    handlers["ecTop"] = ec_top
    handlers["ecProgress"] = ec_progress
