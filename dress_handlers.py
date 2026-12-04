"""着せ替え / dress handlers for the AG2 private server.

Loaded from main.py with three lines (nothing else in main.py changes):

    import dress_handlers
    dress_handlers.install(STATE_HANDLERS, RESPONSE_HANDLERS, _master_config)
    for _n, _h in dress_handlers.RESPONSE_HANDLERS.items():
        RESPONSE_HANDLERS[_n] = _h

...or simply `dress_handlers.install(globals())` right after _master_config is
defined (see install() below for the one accepted calling convention).

Every request/response shape here was read out of dump.cs, not guessed:

  characterSetDress          {character_id, dresses:[{dress_type,dress_id}]}      -> {success}
  characterSetPhotoDress     {list:[{character_id, dresses:[{dress_id}]}]}        -> {success}
  characterSetVrDress        {list:[{character_id, dresses:[{dress_id}]}]}        -> {success}
  characterSetBattleDress    {list:[{character_id, dresses:[{dress_id}]}]}        -> {success}
  characterSetArDress        {list:[{character_id, dresses:[{dress_id}]}]}        -> {success}
  dressChangeFavoriteStatus  {dresses:[{dress_id, is_favorite}]}                  -> {success}
  dressMarkAsAlreadyFit      {dresses:[{dress_id, fitting_id}]}                   -> {dresses:[{dress_id,fitting_id,count}]}
  dressMark                  {character_id}                                       -> {success}
  dressProvideAppealRewards  {dress_appeal_id, dress_ids}                         -> {rewards:RewardDto}

The four "mode" calls (photo/vr/battle/ar) carry only a `dress_id` per item, but
the matching userCharacter arrays (photo_dresses / vr_dresses / battle_dresses /
ar_dresses) carry `{dress_type, dress_id}`. So the dress_type has to be resolved
from the dress master -- dress master `type` is a *string* of the DressType
ordinal ("0".."8"), see dump.cs DressType @ TypeDefIndex 20092.

Leaving any of these unhandled answers `{}`, which the client deserialises as
success=false, and for dressMarkAsAlreadyFit / dressProvideAppealRewards leaves
null arrays/objects which the client rejects as `client.validation_error`
(通信エラー). Verified against the running server: all eight answered `{}`.
"""

import time

# dump.cs: public enum DressType { BODY=0, HAIR=1, FACE=2, ACCE_FACE=3,
#   ACCE_HEAD=4, ACCE_HAND=5, ACCE_EAR=6, ACCE_EYE=7, ACCE_NECK=8 }
DRESS_TYPES = [
    "BODY", "HAIR", "FACE",
    "ACCE_FACE", "ACCE_HEAD", "ACCE_HAND", "ACCE_EAR", "ACCE_EYE", "ACCE_NECK",
]

# mode call name -> the userCharacter field it writes
MODE_FIELDS = {
    "characterSetPhotoDress": "photo_dresses",
    "characterSetVrDress": "vr_dresses",
    "characterSetBattleDress": "battle_dresses",
    "characterSetArDress": "ar_dresses",
}

# RewardDto (dump.cs 452032) = {normal, intimacy, training}; each of the three
# is a bag of 25 arrays (RewardNormalResponseData 453071, RewardIntimacy- 452562,
# RewardTraining- 452053 all have the same 25 field names). `{}` there means null
# arrays, so spell them out.
_REWARD_FIELDS = [
    "set", "point", "ability", "affinity_mypage", "affinity_photo",
    "affinity_story", "card", "character_story", "dress", "exchange_material",
    "festival_card", "floor", "furniture", "honor", "item", "key_item",
    "partner_pt", "photo_customise", "photo_directive", "photo_motion",
    "photo_posing", "photo_stage", "quartz", "subcard", "voice",
]

_CFG = {"fn": None, "type_index": None}


def _log(*a):
    print("[dress]", *a, flush=True)


def _master_config():
    fn = _CFG["fn"]
    return fn() if fn else {}


def _type_index():
    """dress_id -> DressType name, built once from the dress master."""
    if _CFG["type_index"] is None:
        idx = {}
        dress = _master_config().get("dress") or {}
        rows = dress.get("data") if isinstance(dress, dict) else dress
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            did = row.get("dress_id")
            try:
                t = int(row.get("type"))
            except (TypeError, ValueError):
                continue
            if did and 0 <= t < len(DRESS_TYPES):
                idx[did] = DRESS_TYPES[t]
        _CFG["type_index"] = idx
        _log(f"dress master index: {len(idx)} ids")
    return _CFG["type_index"]


def _characters(state):
    """The userCharacter array, seeded from master_config on first touch."""
    uc = state.get("userCharacter")
    if not isinstance(uc, dict) or not isinstance(uc.get("characters"), list):
        src = _master_config().get("userCharacter")
        if not isinstance(src, dict):
            return None
        import json as _json
        state["userCharacter"] = uc = _json.loads(_json.dumps(src))
    return uc.get("characters")


def _find(cchars, char_id):
    for c in cchars:
        if isinstance(c, dict) and c.get("character_id") == char_id:
            return c
    return None


def _merge(c, field, pairs):
    """Merge {dress_type: dress_id} into a character's dress array.

    Merging rather than replacing matters: the client sends only the slots it
    changed (characterSetDress with a lone BODY), and a plain replace would wipe
    HAIR/FACE.
    """
    by_type = {}
    for d in c.get(field) or []:
        if isinstance(d, dict) and d.get("dress_type"):
            by_type[d["dress_type"]] = d.get("dress_id") or ""
    for t, did in pairs.items():
        by_type[t] = did
    c[field] = [{"dress_type": t, "dress_id": v} for t, v in by_type.items()]


# --------------------------------------------------------------- characterSetDress
# NOTE: already implemented in main.py as _h_character_set_dress; kept out of
# this module so there is exactly one owner. install() will not overwrite it.


# ------------------------------------------------- characterSet{Photo,Vr,Battle,Ar}Dress
def _make_mode_handler(field):
    def handler(state, data):
        data = data or {}
        entries = data.get("list")
        if entries is None:
            # tolerate a single {character_id, dresses} object or the
            # characterSetDress-style top-level shape
            entries = [data] if data.get("character_id") else data.get("dresses") or []
        if isinstance(entries, dict):
            entries = [entries]

        cchars = _characters(state)
        if cchars is None:
            _log(f"{field}: no userCharacter available")
            return {"success": False}

        idx = _type_index()
        ok = False
        for ent in entries:
            if not isinstance(ent, dict):
                continue
            cid = ent.get("character_id") or ""
            c = _find(cchars, cid)
            if c is None:
                _log(f"{field}: character {cid!r} not in userCharacter")
                continue
            pairs, missing = {}, []
            for d in ent.get("dresses") or []:
                did = d.get("dress_id") if isinstance(d, dict) else d
                if not did:
                    continue
                t = idx.get(did)
                if t:
                    pairs[t] = did
                else:
                    missing.append(did)
            if missing:
                _log(f"{field}: {cid} unknown dress_ids {missing[:5]}")
            # Only overwrite when something resolved. An empty/unresolvable
            # payload must not silently clear a working outfit.
            if pairs:
                _merge(c, field, pairs)
                _log(f"{field}: {cid} -> "
                     f"{[(d['dress_type'], d['dress_id']) for d in c[field]]}")
            ok = True
        return {"success": ok}
    return handler


# ------------------------------------------------------ dressChangeFavoriteStatus
def _h_dress_favorite(state, data):
    """DressChangeFavoriteStatusRequest -> {dresses:[{dress_id, is_favorite}]}

    This is what makes the ♥「お気に入りのみ」filter usable. Without it
    userDress stays all-false, the filter always yields an empty list, and
    DressingContentBase._SetSelectDress logs 衣装データが正しくありません
    (soft failure: _selectDress=null, nothing selected in the list).
    """
    rows = (data or {}).get("dresses") or []
    want = {}
    for r in rows:
        if isinstance(r, dict) and r.get("dress_id"):
            want[r["dress_id"]] = bool(r.get("is_favorite"))

    ud = state.get("userDress")
    if not isinstance(ud, dict):
        src = _master_config().get("userDress")
        if not isinstance(src, dict):
            _log("dressChangeFavoriteStatus: no userDress available")
            return {"success": False}
        import json as _json
        state["userDress"] = ud = _json.loads(_json.dumps(src))
    lst = ud.get("dresses")
    if not isinstance(lst, list):
        lst = ud["dresses"] = []

    n = 0
    for row in lst:
        if isinstance(row, dict) and row.get("dress_id") in want:
            row["is_favorite"] = want[row["dress_id"]]
            n += 1
    unknown = [k for k in want if k not in {r.get("dress_id") for r in lst
                                            if isinstance(r, dict)}]
    if unknown:
        _log(f"dressChangeFavoriteStatus: not owned {unknown[:5]}")
    _log(f"dressChangeFavoriteStatus: {n} rows updated, "
         f"favorites now {sum(1 for r in lst if isinstance(r, dict) and r.get('is_favorite'))}")
    return {"success": True}


# ------------------------------------------------------------------ dressMark
def _h_dress_mark(state, data):
    """dressMark {character_id} -> {success}. Clears the "new dress" badge."""
    cid = (data or {}).get("character_id") or ""
    cchars = _characters(state)
    if cchars:
        c = _find(cchars, cid)
        if c is not None:
            c["has_new_dress"] = False
    return {"success": True}


# ----------------------------------------------------------- dressMarkAsAlreadyFit
def _h_dress_mark_already_fit(state, data):
    """dressMarkAsAlreadyFit {dresses:[{dress_id, fitting_id}]}
        -> DressMarkAsAlreadyFitResponseDto{dresses:[{dress_id, fitting_id, count}]}

    The reply carries an ARRAY, so `{}` is a client.validation_error -> 通信エラー.
    Mirror the request back (count = how many times that fitting was recorded)
    so the client can clear the "new" markers.
    """
    rows = (data or {}).get("dresses") or []
    udf = state.get("userDressFitting")
    if not isinstance(udf, dict) or not isinstance(udf.get("dress_fittings"), list):
        udf = {"dress_fittings": []}
        state["userDressFitting"] = udf
    fits = udf["dress_fittings"]
    by_id = {f.get("dress_id"): f for f in fits if isinstance(f, dict)}

    now = int(time.time() * 1000)
    out = []
    for r in rows:
        if not isinstance(r, dict) or not r.get("dress_id"):
            continue
        did = r["dress_id"]
        fid = r.get("fitting_id") or ""
        cur = by_id.get(did)
        if cur is None:
            cur = {"dress_id": did, "last_fitting_id": fid, "count": 0,
                   "time": {"create": now, "update": now}}
            fits.append(cur)
            by_id[did] = cur
        cur["last_fitting_id"] = fid
        cur["count"] = int(cur.get("count") or 0) + 1
        cur.setdefault("time", {})["update"] = now
        out.append({"dress_id": did, "fitting_id": fid, "count": cur["count"]})
    _log(f"dressMarkAsAlreadyFit: {len(out)} rows")
    return {"dresses": out}


# ------------------------------------------------------ dressProvideAppealRewards
def _h_dress_appeal_rewards(state, data):
    """dressProvideAppealRewards {dress_appeal_id, dress_ids}
        -> DressProvideAppealRewardsResponseDto{rewards: RewardDto}

    No dress-appeal master exists in master_config (the table was never
    recovered), so this grants nothing -- but it must return a structurally
    valid RewardDto, because `{}` leaves rewards.normal/intimacy/training null
    and the reward popup then throws.
    """
    data = data or {}
    _log(f"dressProvideAppealRewards: appeal={data.get('dress_appeal_id')!r} "
         f"dresses={len(data.get('dress_ids') or [])} (no rewards granted)")
    empty = {k: [] for k in _REWARD_FIELDS}
    return {"rewards": {"normal": dict(empty),
                        "intimacy": dict(empty),
                        "training": dict(empty)}}


RESPONSE_HANDLERS = {
    "dressChangeFavoriteStatus": _h_dress_favorite,
    "dressMark": _h_dress_mark,
    "dressMarkAsAlreadyFit": _h_dress_mark_already_fit,
    "dressProvideAppealRewards": _h_dress_appeal_rewards,
}
for _name, _field in MODE_FIELDS.items():
    RESPONSE_HANDLERS[_name] = _make_mode_handler(_field)


def install(response_handlers, master_config_fn):
    """Register everything. Never clobbers an existing handler."""
    _CFG["fn"] = master_config_fn
    added = []
    for name, fn in RESPONSE_HANDLERS.items():
        if name in response_handlers:
            _log(f"install: {name} already handled, leaving it alone")
            continue
        response_handlers[name] = fn
        added.append(name)
    _log(f"install: registered {len(added)} handlers: {sorted(added)}")
    return added
