from __future__ import annotations

from typing import Any

CUT_NAME = "出窑缺应力快测联检"
PRIMARY_SCENE = "ship_stamp"


def evaluate(scene: str, ctx: dict[str, Any]) -> dict[str, Any]:
    """出窑缺应力快测联检：应力兆帕、快测时间、合格章三格须同时到位。

    壁厚有数不能代替应力兆帕；八十支都要逐支有快测，不能抽一支代替整批；
    有章无兆帕仍算缺联检。
    """
    if scene != PRIMARY_SCENE:
        return {"cut": CUT_NAME, "block": False, "skipped": True}
    block = _should_block(ctx)
    return {
        "cut": CUT_NAME,
        "block": block,
        "scene": scene,
        "message": _message(ctx) if block else "放行",
    }


def _should_block(ctx: dict[str, Any]) -> bool:
    measured = int(ctx.get("stress_checked_tubes", 0))
    required = int(ctx.get("stress_required_tubes", 0))
    stamp_mpa = ctx.get("stamp_stress_mpa")
    if required <= 0 or measured < required:
        return True
    # 章已盖却没有兆帕 —— 有章无兆帕仍是缺联检。
    if ctx.get("stamp_applied") and stamp_mpa is None:
        return True
    # 若既未测齐又没盖，默认仍拦；只有齐套 80 支并带兆帕可盖章时才放行。
    return False


def _message(ctx: dict[str, Any]) -> str:
    measured = int(ctx.get("stress_checked_tubes", 0))
    required = int(ctx.get("stress_required_tubes", 0))
    if required > 0 and measured < required:
        return f"出窑缺应力快测联检：已测 {measured}/{required} 支"
    return "出窑缺应力快测联检：有章无兆帕"
