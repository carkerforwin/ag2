"""「虚拟塔」（tower）的 5 个接口 —— 官方蓝塔（vtc2 / eve_vtc_2006_01）。

2026-11-19 用户拍板：虚拟塔入口切到**官方蓝塔**（area vtc_all_05，
11 层：FLOOR 01..10 + EX FLOOR，stage vtc2_btl_001..011）。
官方抓包 D:\\downlaod\\バトル、VR着替えの通信データ 已确认：
    蓝塔 3~5 波、场景 vtc_1608、敌人/技能/AI 与 stage_override/vtc2_btl_*.json 一致。

主数据（master_config 里现成，不用改文件）：
    tower                 eve_vtc_2006_01  (rank_reward 26 档 / display_tab 5 档 /
                          how_to_play 5 张图；term 已过期 → _slim_master 下发时改活)
    tower_league_ranking  eve_vtc_2006_01  (11 个联赛，升降级条件齐全)
    tower_league          vt_league_ten01 / s01 / a01 … (名称+图标)
    area                  vtc_all_05  (type=3 TOWER, stages = vtc2_btl_001..011)
    stage                 vtc2_btl_*  (is_tower_stage=true)
    quest_chapter         vtc_all_05

战斗沿用 questStart/questEnd：vtc2_btl_* 会在 battle_quest._load_override
命中官方模板（waves / enemy_skills / stage_model / default_ai 全官方）。
分数由 main._h_quest_end 写入 userStage（每层最佳分），这里汇总。

接口（dump.cs:457555 起）：
    towerGetByTowerId         塔详情（总分 / 排名 / 联赛 / 领取状态）
    towerGetRanking           总榜
    towerGetLeagueRanking     联赛榜
    towerGetLeagueResetStatus 联赛重置分数表
    towerGetHistory           历史（display_type 0/1/3）
"""
import time

# 当前开放的虚拟塔（官方蓝塔 2020-06 赛季，数据最完整）
DEFAULT_TOWER_ID = "eve_vtc_2006_01"
# 初始联赛：天联赛（单人 rank 1，不会降级；图标/名称齐全）
DEFAULT_LEAGUE_ID = "vt_league_ten01"


def _now_ms():
    return int(time.time() * 1000)


def install(handlers, master_config):

    def _cfg():
        return master_config() if callable(master_config) else (master_config or {})

    def _rows(name):
        return ((_cfg().get(name) or {}).get("data")) or []

    def _empty_reward():
        import battle_quest as bq
        return bq._empty_reward(_cfg())

    def _tower(tower_id=DEFAULT_TOWER_ID):
        for r in _rows("tower"):
            if isinstance(r, dict) and r.get("tower_id") == tower_id:
                return r
        return {}

    def _league_ranking(tower_id=DEFAULT_TOWER_ID):
        for r in _rows("tower_league_ranking"):
            if isinstance(r, dict) and r.get("tower_id") == tower_id:
                return r
        return {}

    def _league_info(league_id):
        for r in _rows("tower_league"):
            if isinstance(r, dict) and r.get("tower_league_id") == league_id:
                return r
        return {}

    def _tower_stages(tower_id=DEFAULT_TOWER_ID):
        t = _tower(tower_id)
        area_id = t.get("area_id") or ""
        out = []
        for s in _rows("stage"):
            if isinstance(s, dict) and s.get("area_id") == area_id \
                    and s.get("is_tower_stage"):
                out.append(s)
        out.sort(key=lambda s: int(s.get("sequence") or 0))
        return out

    def _user_info(state):
        ub = (state.get("userBase") or {})
        return {
            "user_id": ub.get("user_id") or "",
            "name": ub.get("name") or "玩家",
            "rank": int(ub.get("rank") or 1),
            "honor_id": ub.get("honor_id") or "",
        }

    def _best_card(state):
        """排行榜里展示的代表卡：当前队伍第一格的 main。"""
        decks = (state.get("userDeck") or {}).get("deck") or []
        cur = (state.get("userDeck") or {}).get("current") or "DECK1"
        for d in decks:
            if isinstance(d, dict) and d.get("deck_name") == cur:
                slot = (d.get("cards") or [{}])[0] or {}
                m = slot.get("main") or {}
                ucid = m.get("user_card_id") or ""
                if ucid:
                    for c in ((state.get("userCard") or {}).get("cards") or []):
                        if isinstance(c, dict) and c.get("user_card_id") == ucid:
                            sl = c.get("skill_levels") or {}
                            return {
                                "user_card_id": ucid,
                                "card_id": c.get("card_id") or "",
                                "exp": int(c.get("exp") or 0),
                                "level": int(c.get("level") or 1),
                                "phase": int(c.get("phase") or 0),
                                "locked": bool(c.get("locked")),
                                "skill_levels": {
                                    "skill1": int(sl.get("skill1") or 1),
                                    "skill2": int(sl.get("skill2") or 1),
                                    "skill3": int(sl.get("skill3") or 1),
                                },
                                "memory_board": {
                                    "parameter": {"speed": 0, "health": 0,
                                                  "attack": 0, "defense": 0},
                                    "time": {"reset": 0},
                                    "unlock": False, "complete": False},
                                "time": {"create": 0, "update": 0},
                            }
        return None

    # ------------------------------------------------------ 分数/排名计算

    def _stage_ids(tower_id=DEFAULT_TOWER_ID):
        return {s.get("stage_id") for s in _tower_stages(tower_id)}

    def _stage_scores(state, tower_id=DEFAULT_TOWER_ID):
        ids = _stage_ids(tower_id)
        out = {}
        for row in ((state.get("userStage") or {}).get("stages") or []):
            if not isinstance(row, dict):
                continue
            sid = row.get("stage_id") or ""
            if sid in ids:
                out[sid] = max(out.get(sid, 0), int(row.get("score") or 0))
        return out

    def _total_score(state, tower_id=DEFAULT_TOWER_ID):
        return sum(_stage_scores(state, tower_id).values())

    def _cleared_count(state, tower_id=DEFAULT_TOWER_ID):
        ids = _stage_ids(tower_id)
        n = 0
        for row in ((state.get("userStage") or {}).get("stages") or []):
            if isinstance(row, dict) and (row.get("stage_id") or "") in ids:
                n += 1
        return n

    def _tower_state(state, tower_id=DEFAULT_TOWER_ID):
        ut = state.get("userTower")
        if not isinstance(ut, dict):
            ut = {}
            state["userTower"] = ut
        if ut.get("tower_id") != tower_id:
            # 换塔（或第一次）：清掉旧塔的排名/联赛字段
            ut.clear()
            ut["tower_id"] = tower_id
            ut["tower_league_id"] = DEFAULT_LEAGUE_ID
        if not ut.get("tower_league_id"):
            ut["tower_league_id"] = DEFAULT_LEAGUE_ID
        return ut

    def _my_league_id(state):
        return (_tower_state(state).get("tower_league_id")
                or DEFAULT_LEAGUE_ID)

    # ------------------------------------------------------------ 接口

    def tower_get_by_tower_id(state, data):
        tower_id = str((data or {}).get("tower_id") or DEFAULT_TOWER_ID)
        ut = _tower_state(state, tower_id)
        total = _total_score(state, tower_id)
        if _cleared_count(state, tower_id) > 0:
            ut["total_rank"] = 1
            ut["total_count"] = 1
            ut["league_rank"] = 1
            ut["league_count"] = 1
            # 打过至少一层后把「上次联赛」记成当前联赛：
            # 客户端的「本次所属为 X」公告只在 before 为空时弹，
            # 这样第一次进塔弹一次，之后不再骚扰（官方语义）。
            if not ut.get("before_tower_league_id"):
                ut["before_tower_league_id"] = (
                    ut.get("tower_league_id") or DEFAULT_LEAGUE_ID)
        return {
            "tower_id": tower_id,
            "tower_story_id": "",
            "tower_league_id": ut.get("tower_league_id") or DEFAULT_LEAGUE_ID,
            # 空 → 客户端弹「本次所属联赛」公告；看过一次后写当前联赛
            "before_tower_league_id": ut.get("before_tower_league_id") or "",
            "total_rank": int(ut.get("total_rank") or 0),
            "total_score": int(total),
            "total_count": int(ut.get("total_count") or 0),
            "league_rank": int(ut.get("league_rank") or 0),
            "league_count": int(ut.get("league_count") or 0),
            "reset_rank": int(ut.get("reset_rank") or 0),
            "next_tower_league_id": ut.get("next_tower_league_id") or "",
            "received_rank_reward": {
                "name": "",
                "rewards": _empty_reward(),
                "threshold": {"upper_limit": 0, "lower_limit": 0},
            },
            "received_league_rank_reward": {
                "name": "",
                "rewards": _empty_reward(),
                "threshold": {"upper_limit": 0, "lower_limit": 0},
            },
            "received_league_rewards": _empty_reward(),
            "join_league": True,
            "league_promotion_reward": [],
            "league_reset_status_viewed": int(ut.get("league_reset_status_viewed")
                                              or _now_ms()),
            "is_take_over": False,
            "join_union": False,
            "next_union_id": "",
            "next_union_league_id": "",
            "exchange_materials": [],
        }

    def _ranking_entry(state, tower_id=DEFAULT_TOWER_ID):
        u = _user_info(state)
        return {
            "user_id": u["user_id"],
            "name": u["name"],
            "rank": u["rank"],
            "honor": {"honor_id": u["honor_id"], "vtc_rank": 0},
            "ranking": 1,
            "score": int(_total_score(state, tower_id)),
            "card": _best_card(state),
            "tower_league_id": _my_league_id(state),
        }

    def tower_get_ranking(state, data):
        tower_id = str((data or {}).get("tower_id") or DEFAULT_TOWER_ID)
        return {"list": [_ranking_entry(state, tower_id)]}

    def tower_get_league_ranking(state, data):
        tower_id = str((data or {}).get("tower_id") or DEFAULT_TOWER_ID)
        e = _ranking_entry(state, tower_id)
        return {"list": [{
            "user_id": e["user_id"],
            "name": e["name"],
            "rank": e["rank"],
            "honor": e["honor"],
            "ranking": e["ranking"],
            "score": e["score"],
            "card": e["card"],
        }]}

    def tower_get_league_reset_status(state, data):
        tower_id = str((data or {}).get("tower_id") or DEFAULT_TOWER_ID)
        ut = _tower_state(state, tower_id)
        lid = _my_league_id(state)
        leagues = []
        row = _league_ranking(tower_id)
        for lg in (row.get("leagues") or []):
            if not isinstance(lg, dict):
                continue
            lid2 = lg.get("tower_league_id") or ""
            if not lid2:
                continue
            ups, lows = [], []
            for rw in (lg.get("rank_reward") or []):
                th = (rw or {}).get("threshold") or {}
                if int(th.get("upper_limit") or 0):
                    ups.append(int(th.get("upper_limit")))
                if int(th.get("lower_limit") or 0):
                    lows.append(int(th.get("lower_limit")))
            leagues.append({
                "tower_league_id": lid2,
                "rank_upper": min(ups or [1]),
                "rank_lower": max(lows or [999]),
                "promotion_score": 0,
                "demotion_score": 0,
            })
        if not leagues:
            leagues = [{"tower_league_id": lid, "rank_upper": 1,
                        "rank_lower": 999, "promotion_score": 0,
                        "demotion_score": 0}]
        return {
            "last_update": _now_ms(),
            "tower_league_id": lid,
            "total_score": int(_total_score(state, tower_id)),
            "total_rank": int(ut.get("total_rank") or 1),
            "reset_rank": int(ut.get("reset_rank") or 0),
            "league_rank": int(ut.get("league_rank") or 1),
            "leagues": leagues,
        }

    def tower_get_history(state, data):
        """历史：display_type 0=VT / 1=BB / 3=HP。

        UserTowerInfo.ctor(0x19B6DCC) 只读 (tower_league_id, rank)，
        display_type 决定填进 leagueId_vt/bb/hp 与 rank_vt/bb/hp。
        """
        tower_id = str((data or {}).get("tower_id") or DEFAULT_TOWER_ID)
        ut = _tower_state(state, tower_id)
        lid = _my_league_id(state)
        return {"list": [
            {"display_type": 0, "tower_id": tower_id,
             "tower_league_id": lid, "rank": int(ut.get("league_rank") or 1)},
            {"display_type": 1, "tower_id": "", "tower_league_id": "", "rank": 0},
            {"display_type": 3, "tower_id": "", "tower_league_id": "", "rank": 0},
        ]}

    handlers["towerGetByTowerId"] = tower_get_by_tower_id
    handlers["towerGetRanking"] = tower_get_ranking
    handlers["towerGetLeagueRanking"] = tower_get_league_ranking
    handlers["towerGetLeagueResetStatus"] = tower_get_league_reset_status
    handlers["towerGetHistory"] = tower_get_history
