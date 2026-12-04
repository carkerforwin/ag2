"""Battle numbers, recovered from the `settings` master rather than guessed.

`settings` (320 rows of key / int_value / str_value / bool_value) turns out to be
the game's whole balance table, and it holds the battle constants verbatim:

    battle.parameter.attack_coefficient                 50
    battle.parameter.defense_coefficient                33
    battle.parameter.critical_hit_probability           10
    battle.parameter.near_miss_damage_rate              25
    battle.parameter.damage_range                        5
    battle.parameter.weak_weapon_coefficient            30
    battle.parameter.weak_character_coefficient         30
    battle.parameter.advantage_attribute.damage_fluctuation    50
    battle.parameter.disadvantage_attribute.damage_fluctuation 25
    battle.parameter.sub_card.effect_rate               30
    battle.parameter.sub_card.same_weapon_effect_rate   20

Those two sub_card rows are the interesting ones: they confirm, in official data,
what the Chinese strategy guides describe by hand - a sub card contributes 30% of
its stats, and 36% when it shares the main card's weapon type (30 x 1.2).

WHAT IS AUTHORITATIVE vs. INFERRED
    authoritative - every constant in this file is read from `settings`
    authoritative - the sub-card percentages, crit rate, attribute/weakness
                    multipliers, and the card-power coefficients
    inferred      - the exact way attack_coefficient and defense_coefficient are
                    combined. The names and magnitudes pin it down to
                    `attack*50 - defense*33`, scaled by 1/100, but the original
                    may order the operations slightly differently.
Anything inferred is marked INFERRED at the point of use, so a later correction
is a one-line change rather than a rewrite.
"""
from __future__ import annotations

import math
import random
from typing import Any, Dict, List, Optional

# Attribute: RED=0 BLUE=1 GREEN=2 BLACK=3 WHITE=4 MIX=5 ULTIMA=6
ATTR_RED, ATTR_BLUE, ATTR_GREEN, ATTR_BLACK, ATTR_WHITE, ATTR_MIX, ATTR_ULTIMA = range(7)

# WeaponType: SWORD LANCE HAMMER SHOTEL SATELLITE GUN
WEAPON_NAMES = ["SWORD", "LANCE", "HAMMER", "SHOTEL", "SATELLITE", "GUN"]

# CardType: ATTACK DEFENSE HEALTH SUPPORT
CARD_ATTACK, CARD_DEFENSE, CARD_HEALTH, CARD_SUPPORT = range(4)

# RED beats GREEN beats BLUE beats RED; BLACK and WHITE beat each other;
# ULTIMA is outside the cycle.
_BEATS = {
    ATTR_RED: ATTR_GREEN,
    ATTR_GREEN: ATTR_BLUE,
    ATTR_BLUE: ATTR_RED,
    ATTR_BLACK: ATTR_WHITE,
    ATTR_WHITE: ATTR_BLACK,
}


def attribute_relation(attacker: int, defender: int) -> int:
    """+1 advantage, -1 disadvantage, 0 neutral."""
    if attacker is None or defender is None:
        return 0
    if attacker == ATTR_ULTIMA:
        return 1
    if _BEATS.get(attacker) == defender:
        return 1
    if _BEATS.get(defender) == attacker:
        return -1
    return 0


class BattleParams:
    """Flat view over the `settings` rows, with the battle defaults filled in."""

    DEFAULTS = {
        "attack_coefficient": 50,
        "defense_coefficient": 33,
        "critical_hit_probability": 10,
        "near_miss_damage_rate": 25,
        "damage_range": 5,
        "default_agility": 5,
        "default_accuracy": 100,
        "weak_weapon_coefficient": 30,
        "weak_character_coefficient": 30,
        "pvp_critical_damage_up_percent": 30,
        "advantage_damage_fluctuation": 50,
        "disadvantage_damage_fluctuation": 25,
        "sub_card_effect_rate": 30,
        "sub_card_same_weapon_effect_rate": 20,
        "pvp_attack_coefficient": 50,
        "pvp_defense_coefficient": 33,
        "card_parameter_coefficient": 4000,
        "card_skill_lv_coefficient": 200000,
        "card_skill_coefficient": 500,
        "deck_subcard_power_coefficient": 3000,
        "deck_adjustment_coefficient": 16500,
    }

    # settings key -> attribute name
    KEYS = {
        "battle.parameter.attack_coefficient": "attack_coefficient",
        "battle.parameter.defense_coefficient": "defense_coefficient",
        "battle.parameter.critical_hit_probability": "critical_hit_probability",
        "battle.parameter.near_miss_damage_rate": "near_miss_damage_rate",
        "battle.parameter.damage_range": "damage_range",
        "battle.parameter.default_agility": "default_agility",
        "battle.parameter.default_accuracy": "default_accuracy",
        "battle.parameter.weak_weapon_coefficient": "weak_weapon_coefficient",
        "battle.parameter.weak_character_coefficient": "weak_character_coefficient",
        "battle.parameter.pvp_critical_damage_up_percent": "pvp_critical_damage_up_percent",
        "battle.parameter.pvp_attack_coefficient": "pvp_attack_coefficient",
        "battle.parameter.pvp_defense_coefficient": "pvp_defense_coefficient",
        "battle.parameter.advantage_attribute.damage_fluctuation":
            "advantage_damage_fluctuation",
        "battle.parameter.disadvantage_attribute.damage_fluctuation":
            "disadvantage_damage_fluctuation",
        "battle.parameter.sub_card.effect_rate": "sub_card_effect_rate",
        "battle.parameter.sub_card.same_weapon_effect_rate":
            "sub_card_same_weapon_effect_rate",
        "card.parameter_coefficient": "card_parameter_coefficient",
        "card.skill_lv_coefficient": "card_skill_lv_coefficient",
        "card.skill_coefficient": "card_skill_coefficient",
        "deck.subcard_power_coefficient": "deck_subcard_power_coefficient",
        "deck.adjustment_coefficient": "deck_adjustment_coefficient",
    }

    def __init__(self, settings_rows: Optional[List[dict]] = None, pvp: bool = False):
        self.values = dict(self.DEFAULTS)
        self.rarity_coefficient: Dict[int, int] = {}
        self.skill_position_coefficient: Dict[str, int] = {}
        self.category_coefficient: Dict[str, int] = {}
        self.max_level: Dict[int, int] = {}
        self.pvp = pvp

        for row in settings_rows or []:
            key = str(row.get("key", ""))
            val = row.get("int_value")
            if val is None:
                continue
            if key in self.KEYS:
                self.values[self.KEYS[key]] = int(val)
            elif key.startswith("card.rarity_coefficient."):
                self.rarity_coefficient[int(key.rsplit(".", 1)[1])] = int(val)
            elif key.startswith("card.skill_position_coefficient."):
                self.skill_position_coefficient[key.rsplit(".", 1)[1]] = int(val)
            elif key.startswith("card.category_coefficient."):
                self.category_coefficient[key.rsplit(".", 1)[1]] = int(val)
            elif key.startswith("card.max_level."):
                self.max_level[int(key.rsplit(".", 1)[1])] = int(val)

    def __getattr__(self, name):
        try:
            return self.values[name]
        except KeyError as exc:  # pragma: no cover - typo guard
            raise AttributeError(name) from exc

    # ---------------------------------------------------------------- damage

    def attack_coefficient(self) -> int:
        return (self.values["pvp_attack_coefficient"] if self.pvp
                else self.values["attack_coefficient"])

    def defense_coefficient(self) -> int:
        return (self.values["pvp_defense_coefficient"] if self.pvp
                else self.values["defense_coefficient"])

    def base_damage(self, attack: int, defense: int) -> int:
        """INFERRED shape: `attack*50 - defense*33`, in hundredths.

        The two constants are integers in the tens, so the natural reading is a
        percentage pair rather than a divisor pair. The result is floored at 1 so
        a high-defense target never takes zero.
        """
        raw = attack * self.attack_coefficient() - defense * self.defense_coefficient()
        return max(1, raw // 100)

    def modifiers(self, attacker_attr: int, defender_attr: int,
                  weapon: int, weak_weapons: Optional[List[int]] = None,
                  character_advantage: bool = False,
                  critical: bool = False) -> Dict[str, float]:
        """Every multiplier that applies, as a named dict so it can be shown."""
        mods: Dict[str, float] = {}

        rel = attribute_relation(attacker_attr, defender_attr)
        if rel > 0:
            adv = self.values["advantage_damage_fluctuation"]
            pvp_adv = self.values.get("pvp_damage_fluctuation")
            mods["attribute"] = 1.0 + (pvp_adv if self.pvp and pvp_adv else adv) / 100.0
        elif rel < 0:
            dis = self.values["disadvantage_damage_fluctuation"]
            pvp_dis = self.values.get("pvp_disadvantage_damage_fluctuation")
            mods["attribute"] = 1.0 - (pvp_dis if self.pvp and pvp_dis else dis) / 100.0
        else:
            mods["attribute"] = 1.0

        if weapon is not None and weak_weapons and weapon in weak_weapons:
            mods["weak_weapon"] = 1.0 + self.values["weak_weapon_coefficient"] / 100.0
        else:
            mods["weak_weapon"] = 1.0

        if character_advantage:
            mods["weak_character"] = 1.0 + self.values["weak_character_coefficient"] / 100.0
        else:
            mods["weak_character"] = 1.0

        if critical:
            mods["critical"] = 1.0 + self.values["pvp_critical_damage_up_percent"] / 100.0
        else:
            mods["critical"] = 1.0

        return mods

    def roll_damage(self, attack: int, defense: int, **mod_kw) -> Dict[str, Any]:
        """Full damage roll: base x modifiers x variance, with the roll shown."""
        rng = random.Random()
        base = self.base_damage(attack, defense)
        mods = self.modifiers(**mod_kw)
        total = float(base)
        for v in mods.values():
            total *= v

        rng_pct = self.values["damage_range"] / 100.0
        variance = 1.0 + rng.uniform(-rng_pct, rng_pct)
        crit = rng.randrange(100) < self.values["critical_hit_probability"]
        # a critical re-rolls the critical multiplier into the total
        if crit:
            mods["critical"] = 1.0 + self.values["pvp_critical_damage_up_percent"] / 100.0
            total *= mods["critical"]

        return {
            "damage": max(1, int(total * variance)),
            "base": base,
            "modifiers": mods,
            "variance": round(variance, 4),
            "critical": crit,
        }

    # ------------------------------------------------------------ deck stats

    def sub_card_rate(self, same_weapon: bool) -> float:
        """30%, or 36% when the sub card shares the main card's weapon type."""
        pct = self.values["sub_card_effect_rate"]
        if same_weapon:
            pct = pct * (1.0 + self.values["sub_card_same_weapon_effect_rate"] / 100.0)
        return pct / 100.0

    def aggregate(self, main: Dict[str, int], subs: List[Dict[str, int]],
                  same_weapon: Optional[List[bool]] = None) -> Dict[str, int]:
        """Main card stats plus the sub cards' contribution.

        main / subs are {attack, defense, health, speed} dicts. `same_weapon[i]`
        says whether sub i matches the main card's weapon type.

        The contribution is rounded **up**, which the published worked example
        pins down:

            main つむぎ attack 219, sub つむぎ attack 231 (same weapon -> 36%)
            231 * 0.36 = 83.16  ->  84
            219 + 84 = 303

        Truncating would give 302. This is the same ceiling rule the card growth
        curve uses (`ceil(initial * card_parameter / 1000)`).
        """
        total = {k: int(v) for k, v in main.items()}
        for i, sub in enumerate(subs or []):
            same = bool(same_weapon[i]) if same_weapon and i < len(same_weapon) else False
            rate = self.sub_card_rate(same)
            for k, v in sub.items():
                if k in total:
                    total[k] += math.ceil(int(v) * rate)
        return total

    # ----------------------------------------------------------- card power

    def card_power(self, rarity: int, parameter_sum: int, skill_level_sum: int,
                   category: str = "other",
                   skill_positions: Optional[List[str]] = None) -> int:
        """Deck/UI power for one card, from the card.*_coefficient rows.

        INFERRED composition: each coefficient is a per-ten-thousand weight, so
        the terms are combined as weighted sums over 10000. The coefficients
        themselves are authoritative.
        """
        rar = self.rarity_coefficient.get(rarity, 10000)
        cat = self.category_coefficient.get(category, 10000)

        pos = 0
        for p in (skill_positions or []):
            pos += self.skill_position_coefficient.get(p, 10000)
        pos = pos or 10000

        return int(
            parameter_sum * self.values["card_parameter_coefficient"] * rar / 1e8
            + skill_level_sum * self.values["card_skill_lv_coefficient"]
            * self.values["card_skill_coefficient"] / 1e8
            + cat * pos / 1e4
        )


def params_from_config(cfg: dict, pvp: bool = False) -> BattleParams:
    rows = ((cfg.get("settings") or {}).get("data")) or []
    return BattleParams(rows, pvp=pvp)


if __name__ == "__main__":  # quick sanity check against the real table
    import json
    import os
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "master_config.json")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            p = params_from_config(json.load(f))
        print("attack_coefficient   ", p.attack_coefficient())
        print("defense_coefficient  ", p.defense_coefficient())
        print("crit%                ", p.critical_hit_probability)
        print("sub card 30%         ", p.sub_card_rate(False))
        print("sub card same weapon ", p.sub_card_rate(True))
        print("rarity coeff         ", p.rarity_coefficient)
        print("max_level            ", p.max_level)
        print()
        print("base_damage(1000 atk, 500 def) =", p.base_damage(1000, 500))
        print("advantage hit:",
              p.roll_damage(1000, 500, attacker_attr=ATTR_RED, defender_attr=ATTR_GREEN,
                            weapon=0, weak_weapons=[0]))
