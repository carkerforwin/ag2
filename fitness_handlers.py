"""フィットネス（健身）的三个动作接口。

用户 2026-10-04：「夏活的最后一个链接没有任务列表」。
夏活第三个入口 = フィットネス（`summer_vacation_contents` 里 type=2、sequence=3）。

这三个调用原本都落裸 `{}`（`fitnessGet` 在 master_config 里是个 0 行空桩）：

    fitnessGet    -> FitnessGetResponseDto
                     {int score; int daily_score;
                      string fitness_class_id; string next_fitness_class_id;}
    fitnessStart  -> FitnessStartResponseDto { bool success; }
    fitnessEnd    -> FitnessEndResponseDto (dump.cs:443701)
                     {string fitness_id; int times; int score; int daily_score;
                      string fitness_class_id; string next_fitness_class_id;
                      FitnessEndNewHonorsResponseData[] new_honors;}

fitnessGet 的**真实响应**来自离线包缓存（社区众测版玩家跑出来的）：

    D:\\ag2work\\offline_saves\\317e2caa89d8398c97628f8b29ebd8dc.bin  (108 B)
        {"score":0,"daily_score":0,
         "fitness_class_id":"fitness_class_00",
         "next_fitness_class_id":"fitness_class_01"}

四个字段与 dump.cs:443733 完全对齐，所以默认进度直接用这一份。

★ 进度存在 state 的 `userFitness` 键下 —— 服务端 `owns_state()` 只放行
  `user*` 前缀的键进 per-device overlay，用 "fitness" 会写不进存档。
★ FitnessEndResponseDto **没有**实现 ISerializationCallbackReceiver
  （dump.cs:443701 只有 [Serializable]），所以 new_honors 给空数组安全，
  不会像 RewardDto 那样被 OnAfterDeserialize 翻成 null。

    import fitness_handlers
    fitness_handlers.install(RESPONSE_HANDLERS, _master_config)
"""

# 离线包里抓到的真实初始进度
_DEFAULT_PROGRESS = {
    "score": 0,
    "daily_score": 0,
    "fitness_class_id": "fitness_class_00",
    "next_fitness_class_id": "fitness_class_01",
}


def install(handlers, master_config):
    STATE_KEY = "userFitness"

    def _progress(state):
        """读/初始化本设备的健身进度。"""
        node = state.get(STATE_KEY)
        if not isinstance(node, dict):
            node = dict(_DEFAULT_PROGRESS)
            state[STATE_KEY] = node
        for k, v in _DEFAULT_PROGRESS.items():
            node.setdefault(k, v)
        return node

    def fitness_get(state, data):
        """FitnessGetResponseDto —— 段位进度。

        界面上「现在多少分 / 下一个段位还差多少」就靠这四个值。
        """
        return dict(_progress(state))

    def fitness_start(state, data):
        """FitnessStartResponseDto { bool success; }"""
        return {"success": True}

    def fitness_end(state, data):
        """FitnessEndResponseDto —— 一次健身结束。

        分数按 fitness 主表里该课程的 calories 加（拿不到就不加），
        不编数据；`new_honors` 给空数组（见模块头说明）。
        """
        p = _progress(state)
        fid = ""
        times = 0
        if isinstance(data, dict):
            fid = data.get("fitness_id") or ""
            try:
                times = int(data.get("times") or 0)
            except (TypeError, ValueError):
                times = 0

        gained = 0
        try:
            cfg = master_config() if callable(master_config) else (master_config or {})
            for row in ((cfg.get("fitness") or {}).get("data") or []):
                if isinstance(row, dict) and row.get("fitness_id") == fid:
                    gained = int(row.get("calories") or 0)
                    break
        except Exception:
            gained = 0

        if gained:
            p["score"] = int(p.get("score") or 0) + gained
            p["daily_score"] = int(p.get("daily_score") or 0) + gained

        return {
            "fitness_id": fid,
            "times": times,
            "score": int(p.get("score") or 0),
            "daily_score": int(p.get("daily_score") or 0),
            "fitness_class_id": p.get("fitness_class_id") or "",
            "next_fitness_class_id": p.get("next_fitness_class_id") or "",
            "new_honors": [],
        }

    handlers["fitnessGet"] = fitness_get
    handlers["fitnessStart"] = fitness_start
    handlers["fitnessEnd"] = fitness_end
