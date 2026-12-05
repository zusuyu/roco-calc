#!/usr/bin/env python3
"""严格在线流式对局历史推测：逐帧处理，内存中最多保留最近 3 帧。

支持从 RocoCapture 的目录或 zip 压缩包按时间顺序逐帧读取，不提前偷看未来帧，
不将整段录屏解压或缓存在内存中。

示例：
    python stream_battle.py 实际录屏1 --output .cache/stream_battle/实际录屏1
"""

import argparse
from collections import Counter, deque
import csv
from dataclasses import dataclass, field
import io
import json
from pathlib import Path
import re
import sys
import time
import zipfile

ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
DEFAULT_LAYOUT = ROOT / "configs" / "stream_1920x1080.json"
DEFAULT_TARGET_FPS = 5.0
MAX_WINDOW_FRAMES = 3

FRAME_NAME_RE = re.compile(r"frame_(\d+)_(\d+(?:\.\d+)?)s\.png$")
ACTION_KEYWORDS = ("聚能", "应对", "切换", "替换", "首领化", "逃跑", "冻结", "灼烧", "中毒", "睡眠", "束缚", "星陨")


def load_all_skill_names():
    skills = {}
    path = ROOT / "data" / "skills.csv"
    if not path.exists():
        return skills
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            name = (row.get("name") or "").strip()
            if name:
                skills[name] = {
                    "name": name,
                    "category": (row.get("category") or "").strip(),
                    "type": (row.get("type") or "").strip(),
                    "power": int(row["power"]) if (row.get("power") or "").isdigit() else None,
                }
    return skills


def load_all_pet_names():
    names = set()
    path = ROOT / "data" / "pets.csv"
    if not path.exists():
        return names
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            name = (row.get("name") or "").strip()
            if name:
                names.add(name)
    return names


def parse_frame_meta_from_name(name):
    match = FRAME_NAME_RE.search(name)
    if not match:
        return {"file": name, "capture_sequence": None, "elapsed_s": None}
    return {
        "file": name,
        "capture_sequence": int(match.group(1)),
        "elapsed_s": float(match.group(2)),
    }


def iter_capture_frames(source_path):
    """按时间顺序逐帧产出 (meta, PIL.Image)，不一次性载入或解压全部帧。"""
    from PIL import Image

    source = Path(source_path)
    frames_meta = {}
    meta_file = source / "frames.jsonl" if source.is_dir() else source.parent / "frames.jsonl"
    if meta_file.exists():
        for line in meta_file.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                if "file" in row:
                    frames_meta[row["file"]] = row
            except json.JSONDecodeError:
                continue

    if source.is_dir():
        pngs = sorted(source.glob("*.png"))
        if pngs:
            for png in pngs:
                meta = dict(frames_meta.get(png.name, parse_frame_meta_from_name(png.name)))
                meta["_source_path"] = str(png)
                with Image.open(png) as img:
                    yield meta, img.convert("RGB")
            return
        zips = sorted(source.glob("*.zip"))
        if not zips:
            raise FileNotFoundError(f"目录 {source} 中既没有 PNG 也没有 ZIP 录屏文件")
        source = zips[0]

    if source.suffix.lower() == ".zip":
        with zipfile.ZipFile(source, "r") as zf:
            names = [n for n in zf.namelist() if n.lower().endswith(".png") and not n.startswith("__MACOSX")]
            names.sort(key=lambda n: (
                parse_frame_meta_from_name(Path(n).name).get("capture_sequence") or 0,
                Path(n).name,
            ))
            for name in names:
                base = Path(name).name
                meta = dict(frames_meta.get(base, parse_frame_meta_from_name(base)))
                with zf.open(name, "r") as handle:
                    data = handle.read()
                with Image.open(io.BytesIO(data)) as img:
                    yield meta, img.convert("RGB")
        return

    raise ValueError(f"不支持的输入路径：{source}")


def parse_hp_strict(text, known_max_hp=None):
    """解析我方 生命/最大生命；仅在已知最大生命时容错常见斜线误读。"""
    cleaned = re.sub(r"[\s()（）\[\].,。]+", "", text or "")
    match = re.fullmatch(r"(\d{1,4})/(\d{1,4})", cleaned)
    if match:
        cur, mx = int(match.group(1)), int(match.group(2))
        if 0 <= cur <= mx and 50 <= mx <= 2000:
            return cur, mx, "exact"
    if known_max_hp is not None:
        mx_str = str(known_max_hp)
        if cleaned.endswith(mx_str) and len(cleaned) > len(mx_str) + 1:
            sep = cleaned[-(len(mx_str) + 1)]
            prefix = cleaned[:-(len(mx_str) + 1)]
            if sep in ("/", "7", "1", "|", "l", "I") and prefix.isdigit():
                cur = int(prefix)
                if 0 <= cur <= known_max_hp:
                    return cur, known_max_hp, "known_max_hp_sep_fix"
    return None, None, "unresolved"


def parse_full_hp_preview(text):
    """赛前准备界面均为满血 (X/X)，允许识别形如 4457445 的对称斜线误读。"""
    cur, mx, mode = parse_hp_strict(text)
    if mx is not None:
        return mx
    cleaned = re.sub(r"[\s()（）\[\].,。]+", "", text or "")
    match = re.fullmatch(r"(\d{3,4})[/71|lI](\d{3,4})", cleaned)
    if match and match.group(1) == match.group(2):
        val = int(match.group(1))
        if 50 <= val <= 2000:
            return val
    return None


def _same_len_edit1(a, b):
    if not a or not b or len(a) != len(b) or len(a) < 2:
        return False
    return sum(ch1 != ch2 for ch1, ch2 in zip(a, b)) == 1


def parse_hp_percent(text):
    cleaned = re.sub(r"\s+", "", text or "")
    match = re.fullmatch(r"(\d{1,3})%", cleaned)
    if match:
        val = int(match.group(1))
        if 0 <= val <= 100:
            return val
    return None


def parse_energy(text):
    cleaned = re.sub(r"\s+", "", text or "")
    if re.fullmatch(r"\d{1,2}", cleaned):
        val = int(cleaned)
        if 0 <= val <= 10:
            return val
    return None


def parse_action_texts(readings, all_skills):
    """从行动提示区域 OCR 文本中提取技能名、聚能、应对、切换等结构化提示。"""
    parsed = []
    for item in readings:
        raw = (item.get("text") or "").strip()
        conf = float(item.get("confidence") or 0.0)
        if not raw or conf < 0.45:
            continue
        compact = re.sub(r"\s+", "", raw)
        matched_skill = None
        if compact in all_skills:
            matched_skill = compact
        else:
            # 检查是否包含已知技能名（按长度降序优先匹配长名）
            for sname in sorted(all_skills, key=len, reverse=True):
                if len(sname) >= 2 and sname in compact:
                    matched_skill = sname
                    break
        keywords = [kw for kw in ACTION_KEYWORDS if kw in compact]
        cost_match = re.search(r"[-－]\s*(\d+)\s*[*]?", compact)
        energy_hint = int(cost_match.group(1)) if cost_match else None
        parsed.append({
            "raw_text": raw,
            "confidence": round(conf, 4),
            "skill": matched_skill,
            "keywords": keywords,
            "energy_hint": energy_hint,
        })
    return parsed


def ocr_single_line(image, box, engine, scale=3):
    from PIL import Image

    crop = image.crop(box)
    if scale != 1:
        crop = crop.resize((int(crop.width * scale), int(crop.height * scale)), Image.Resampling.LANCZOS)
    result = engine(crop, use_det=False, use_cls=False)
    text = result.txts[0].strip() if result.txts else ""
    score = float(result.scores[0]) if result.scores else 0.0
    return text, score


def ocr_detect_box(image, box, engine, scale=2):
    from PIL import Image

    crop = image.crop(box)
    if scale != 1:
        crop = crop.resize((int(crop.width * scale), int(crop.height * scale)), Image.Resampling.LANCZOS)
    result = engine(crop, use_det=True, use_cls=False)
    out = []
    for text, score in zip(result.txts or (), result.scores or ()):
        out.append({"text": str(text).strip(), "confidence": round(float(score), 4)})
    return out


def ocr_energy_with_retry(image, box, engine):
    text, score = ocr_single_line(image, box, engine, scale=3)
    val = parse_energy(text)
    if val is not None and score >= 0.80:
        return val, {"text": text, "confidence": round(score, 4), "retried": False}
    # 低置信度或解析失败时用 ocr_frame.retry_number 重试
    from ocr_frame import retry_number

    initial = {"text": text, "confidence": score} if text else None
    retried_val, readings = retry_number(image.crop(box), engine, initial)
    if retried_val is not None and 0 <= retried_val <= 10:
        return retried_val, {"text": text, "confidence": round(score, 4), "retried": True, "retry_value": retried_val}
    if val is not None and score >= 0.55:
        return val, {"text": text, "confidence": round(score, 4), "retried": True}
    return None, {"text": text, "confidence": round(score, 4), "retried": True}


def scan_damage_numbers(image, box, engine):
    """在 HP 发生下降时，从最近 3 帧窗口内的战场区域扫描纯数字浮字。"""
    readings = ocr_detect_box(image, box, engine, scale=1.5)
    nums = []
    for r in readings:
        compact = re.sub(r"\s+", "", r["text"])
        if re.fullmatch(r"-?\d{2,4}", compact) and r["confidence"] >= 0.65:
            val = abs(int(compact))
            if 10 <= val <= 3000:
                nums.append({"value": val, "raw_text": r["text"], "confidence": r["confidence"]})
    return nums


@dataclass
class FrameRecord:
    index: int
    meta: dict
    scene: str
    hud: dict = field(default_factory=dict)
    actions: dict = field(default_factory=dict)


class OnlineBattleTracker:
    """严格遵循「每秒5帧、最多保留近3帧、每帧处理完立即删除原图只留信息」的在线状态机。"""

    def __init__(self, layout, engine=None, avatar_matcher=None, max_window=MAX_WINDOW_FRAMES,
                 delete_processed=False):
        if max_window > MAX_WINDOW_FRAMES or max_window < 1:
            raise ValueError(f"max_window 必须在 1..{MAX_WINDOW_FRAMES} 之间")
        self.layout = layout
        self.engine = engine
        self.avatar_matcher = avatar_matcher
        self.max_window = max_window
        self.delete_processed = delete_processed

        # 核心约束：最多保留最近 3 帧的结构化观测，原图在单帧处理结束后立即释放/删除
        self.window = deque(maxlen=max_window)
        self.peak_window_size = 0
        self.frames_processed = 0
        self.deleted_source_files = 0

        self.all_skills = load_all_skill_names()
        self.all_pets = load_all_pet_names()

        # 队伍名册与身份缓存（纯结构化文本，不存图像）
        self.rosters = {"our": [], "opponent": []}
        self.roster_by_display = {"our": {}, "opponent": {}}
        self.team_preview_captured = False

        # 头像 3 帧确认投票状态
        self.avatar_votes = {"our": {}, "opponent": {}}
        self.confirmed_identities = {"our": {}, "opponent": {}}

        # 我方已观测到的精灵四技能
        self.observed_our_skills = {}
        # 双方已通过行动提示见过的技能
        self.seen_skills = {"our": {}, "opponent": {}}

        # 稳定 HUD 状态追踪
        self.last_confirmed_hud = None
        self.stable_hud_streak = 0
        self.non_hud_streak = 0
        self.battle_started = False
        self.battle_ended = False
        self.battle_result = None

        # 当前正在进行的回合
        self.current_turn = None
        self.turns = []

        # 轻量级逐帧文本轨迹（不含任何图像）
        self.timeline = []

    def _resolve_pet_name(self, side, display_name):
        if not display_name:
            return None
        if display_name in self.confirmed_identities[side]:
            return self.confirmed_identities[side][display_name].get("name")
        if display_name in self.roster_by_display[side]:
            entry = self.roster_by_display[side][display_name]
            if entry.get("pet_name"):
                return entry["pet_name"]
        if display_name in self.all_pets:
            return display_name
        return None

    def _known_max_hp(self, display_name):
        if not display_name:
            return None
        entry = self.roster_by_display["our"].get(display_name)
        if entry and entry.get("max_hp"):
            return entry["max_hp"]
        if self.last_confirmed_hud and self.last_confirmed_hud["our"]["display_name"] == display_name:
            return self.last_confirmed_hud["our"]["max_hp"]
        return None

    def _try_parse_team_preview(self, image, meta):
        cfg = self.layout.get("team_preview")
        if not cfg:
            return False
        btn_text, btn_score = ocr_single_line(image, cfg["ready_button"], self.engine, scale=2)
        if not any(k in btn_text for k in ("准备", "取消", "开始", "匹配")):
            return False
        if self.team_preview_captured:
            return True

        for side, key in (("our", "our_slots"), ("opponent", "opponent_slots")):
            slots_out = []
            for slot_cfg in cfg[key]:
                name_text, name_score = ocr_single_line(image, slot_cfg["name"], self.engine, scale=2)
                display_name = re.sub(r"\s+", "", name_text) if name_score >= 0.45 else None
                max_hp = None
                hp_raw = None
                if "hp" in slot_cfg:
                    hp_text, _ = ocr_single_line(image, slot_cfg["hp"], self.engine, scale=2)
                    hp_raw = hp_text
                    max_hp = parse_full_hp_preview(hp_text)
                avatar_info = None
                pet_name = display_name if display_name in self.all_pets else None
                pet_id = None
                if self.avatar_matcher is not None and "avatar" in slot_cfg:
                    avatar_info = self.avatar_matcher.match(image.crop(slot_cfg["avatar"]), display_name)
                    if avatar_info.get("identity"):
                        pet_name = avatar_info["identity"]["name"]
                        pet_id = avatar_info["identity"].get("pet_id")
                # 仅当头像没有高分指向其他精灵时，才用单字纠错补全明显 OCR 错字（避免把昵称"圣区翼王"误改为"圣羽翼王"）
                top_score = (
                    avatar_info["candidates"][0]["score"]
                    if avatar_info and avatar_info.get("candidates")
                    else 0.0
                )
                if pet_name is None and display_name and top_score < 0.85:
                    near = [p for p in self.all_pets if _same_len_edit1(display_name, p)]
                    if len(near) == 1:
                        pet_name = near[0]
                if pet_name and display_name and _same_len_edit1(display_name, pet_name):
                    display_name = pet_name
                entry = {
                    "slot": slot_cfg["slot"],
                    "display_name": display_name,
                    "pet_name": pet_name,
                    "pet_id": pet_id,
                    "max_hp": max_hp,
                    "hp_raw": hp_raw,
                    "avatar_status": avatar_info["status"] if avatar_info else None,
                    "avatar_top1": (
                        {
                            "pets": [p["name"] for p in avatar_info["candidates"][0]["pets"]],
                            "score": avatar_info["candidates"][0]["score"],
                        }
                        if avatar_info and avatar_info.get("candidates")
                        else None
                    ),
                }
                slots_out.append(entry)
                if display_name:
                    self.roster_by_display[side][display_name] = entry
                if pet_name and pet_name != display_name:
                    self.roster_by_display[side].setdefault(pet_name, entry)
                if display_name and pet_name:
                    self.confirmed_identities[side][display_name] = {
                        "name": pet_name,
                        "pet_id": pet_id,
                        "source": "team_preview_avatar" if avatar_info and avatar_info.get("identity") else "team_preview",
                    }
            self.rosters[side] = slots_out
        self.team_preview_captured = True
        return True

    def _read_hud(self, image):
        our_cfg = self.layout["our"]
        opp_cfg = self.layout["opponent"]

        our_name_raw, our_name_score = ocr_single_line(image, our_cfg["display_name"], self.engine, scale=3)
        opp_name_raw, opp_name_score = ocr_single_line(image, opp_cfg["display_name"], self.engine, scale=3)
        our_name = re.sub(r"\s+", "", our_name_raw) if our_name_score >= 0.45 else None
        opp_name = re.sub(r"\s+", "", opp_name_raw) if opp_name_score >= 0.45 else None

        # 先读 HP 与百分比，用来判断本帧是否真的处于对战 HUD 画面
        our_hp_raw, our_hp_score = ocr_single_line(image, our_cfg["hp"], self.engine, scale=3)
        opp_pct_raw, opp_pct_score = ocr_single_line(image, opp_cfg["hp_percent"], self.engine, scale=3)

        known_mx = self._known_max_hp(our_name)
        our_hp, our_max_hp, hp_mode = parse_hp_strict(our_hp_raw, known_max_hp=known_mx)
        opp_pct = parse_hp_percent(opp_pct_raw)

        # 只有至少一侧读出有效血量或百分比才认定为对战 HUD 帧
        if our_hp is None and opp_pct is None:
            return None

        our_energy, our_energy_dbg = ocr_energy_with_retry(image, our_cfg["energy"], self.engine)
        opp_energy, opp_energy_dbg = ocr_energy_with_retry(image, opp_cfg["energy"], self.engine)

        return {
            "our": {
                "display_name": our_name,
                "pet_name": self._resolve_pet_name("our", our_name),
                "hp": our_hp,
                "max_hp": our_max_hp,
                "energy": our_energy,
                "raw": {
                    "name": our_name_raw,
                    "hp": our_hp_raw,
                    "hp_mode": hp_mode,
                    "energy": our_energy_dbg,
                },
            },
            "opponent": {
                "display_name": opp_name,
                "pet_name": self._resolve_pet_name("opponent", opp_name),
                "hp_percent": opp_pct,
                "energy": opp_energy,
                "raw": {
                    "name": opp_name_raw,
                    "hp_percent": opp_pct_raw,
                    "energy": opp_energy_dbg,
                },
            },
        }

    def _update_avatar_confirmation(self, image, hud):
        if self.avatar_matcher is None:
            return
        for side in ("our", "opponent"):
            dname = hud[side]["display_name"]
            if not dname:
                continue
            if dname in self.confirmed_identities[side]:
                hud[side]["pet_name"] = self.confirmed_identities[side][dname]["name"]
                continue
            votes = self.avatar_votes[side].setdefault(dname, [])
            if len(votes) >= self.max_window:
                continue
            box = self.layout[side].get("avatar")
            if not box:
                continue
            res = self.avatar_matcher.match(image.crop(box), dname)
            if res.get("identity"):
                self.confirmed_identities[side][dname] = {
                    "name": res["identity"]["name"],
                    "pet_id": res["identity"].get("pet_id"),
                    "source": "hud_avatar_" + res["status"],
                }
                hud[side]["pet_name"] = res["identity"]["name"]
            elif res.get("candidates"):
                top = res["candidates"][0]
                if len(top["pets"]) == 1:
                    votes.append((top["pets"][0]["name"], top["pets"][0].get("pet_id"), top["score"]))
                    # 3 帧窗口内至少 2 帧指向同一高分候选即确认
                    counter = Counter(v[0] for v in votes if v[2] >= 0.72)
                    if counter:
                        best_name, count = counter.most_common(1)[0]
                        if count >= 2:
                            best_id = next(v[1] for v in votes if v[0] == best_name)
                            self.confirmed_identities[side][dname] = {
                                "name": best_name,
                                "pet_id": best_id,
                                "source": "hud_avatar_3frame_vote",
                            }
                            hud[side]["pet_name"] = best_name

    def _read_our_skills_if_needed(self, image, hud):
        pet_key = hud["our"]["pet_name"] or hud["our"]["display_name"]
        if not pet_key or pet_key in self.observed_our_skills:
            return
        from ocr_skills import load_skill_pool, recognize

        try:
            pool = load_skill_pool(hud["our"]["pet_name"]) if hud["our"]["pet_name"] in self.all_pets else load_skill_pool()
        except Exception:
            pool = load_skill_pool()

        slots = []
        valid_count = 0
        for s_cfg in self.layout.get("skills", []):
            crop = image.crop(s_cfg["name"])
            crop = crop.resize((crop.width * 3, crop.height * 3))
            detected = recognize(crop, pool, self.engine, single_line=True)
            rows = detected.get("skill_readings") or []
            row = rows[0] if len(rows) == 1 else {}
            sname = row.get("name")
            if sname:
                valid_count += 1
            slots.append({
                "slot": s_cfg["slot"],
                "name": sname,
                "category": row.get("category"),
                "status": row.get("status", "unresolved"),
            })
        if valid_count >= 2:
            self.observed_our_skills[pet_key] = slots

    def _normalize_display_name(self, side, raw_name):
        if not raw_name:
            return None
        name = re.sub(r"[\s？?！!。,.·:：;；()（）\[\]]+", "", raw_name)
        if not name:
            return None
        known_roster = set(self.roster_by_display[side].keys())
        # 去除右侧粘连的等级数字（如 "水灵6" -> "水灵"）
        stripped = re.sub(r"[0-9]+$", "", name)
        if stripped and stripped != name and (stripped in known_roster or stripped in self.all_pets):
            name = stripped
        if name in known_roster or name in self.all_pets:
            return name
        # 若与上一帧同侧名称仅差 1 字（同长度），视为单帧 OCR 抖动
        if self.last_confirmed_hud:
            prev_name = self.last_confirmed_hud[side]["display_name"]
            if prev_name and _same_len_edit1(name, prev_name):
                return prev_name
        # 与已知 6 宠名册仅差 1 字且唯一匹配
        near_roster = [r for r in known_roster if _same_len_edit1(name, r)]
        if len(near_roster) == 1:
            return near_roster[0]
        return name

    def _stabilize_hud(self, hud):
        """使用最近 3 帧窗口抑制单帧 OCR 抖动（不偷看未来帧）。"""
        out = {
            "our": dict(hud["our"]),
            "opponent": dict(hud["opponent"]),
        }
        for side in ("our", "opponent"):
            norm = self._normalize_display_name(side, out[side]["display_name"])
            out[side]["display_name"] = norm
            out[side]["pet_name"] = self._resolve_pet_name(side, norm)

        prev = self.last_confirmed_hud
        if prev is None:
            return out

        # 名称缺失，或突然出现不在名册/精灵库中的陌生字符串（单帧 OCR 噪点）时沿用上一帧
        for side in ("our", "opponent"):
            curr_dn = out[side]["display_name"]
            prev_dn = prev[side]["display_name"]
            if not curr_dn:
                out[side]["display_name"] = prev_dn
                out[side]["pet_name"] = prev[side]["pet_name"]
            elif curr_dn != prev_dn and curr_dn not in self.roster_by_display[side] and curr_dn not in self.all_pets:
                # 只有在 3 帧窗口里上一帧也读到同样的陌生名才接受（防止单帧乱码导致假切宠）
                prev_raw_same = bool(
                    self.window
                    and self.window[-1].scene == "battle_hud"
                    and self.window[-1].hud.get(side, {}).get("raw", {}).get("name", "").strip() == curr_dn
                )
                if not prev_raw_same:
                    out[side]["display_name"] = prev_dn
                    out[side]["pet_name"] = prev[side]["pet_name"]

        # 同一只精灵的 max_hp 不应突变；单帧读丢时沿用上一帧
        if out["our"]["display_name"] == prev["our"]["display_name"]:
            if out["our"]["hp"] is None and prev["our"]["hp"] is not None:
                out["our"]["hp"] = prev["our"]["hp"]
                out["our"]["max_hp"] = prev["our"]["max_hp"]
            elif (
                out["our"]["max_hp"] is not None
                and prev["our"]["max_hp"] is not None
                and out["our"]["max_hp"] != prev["our"]["max_hp"]
            ):
                known = self._known_max_hp(out["our"]["display_name"])
                if known and out["our"]["max_hp"] != known:
                    out["our"]["hp"] = prev["our"]["hp"]
                    out["our"]["max_hp"] = prev["our"]["max_hp"]

        if out["opponent"]["display_name"] == prev["opponent"]["display_name"]:
            if out["opponent"]["hp_percent"] is None and prev["opponent"]["hp_percent"] is not None:
                out["opponent"]["hp_percent"] = prev["opponent"]["hp_percent"]

        # 能量读丢时沿用上一帧
        for side in ("our", "opponent"):
            if out[side]["energy"] is None and prev[side]["energy"] is not None:
                out[side]["energy"] = prev[side]["energy"]
        return out

    def _snapshot(self, hud):
        return {
            "our": {
                "pet": hud["our"]["pet_name"] or hud["our"]["display_name"],
                "display_name": hud["our"]["display_name"],
                "hp": hud["our"]["hp"],
                "max_hp": hud["our"]["max_hp"],
                "energy": hud["our"]["energy"],
            },
            "opponent": {
                "pet": hud["opponent"]["pet_name"] or hud["opponent"]["display_name"],
                "display_name": hud["opponent"]["display_name"],
                "hp_percent": hud["opponent"]["hp_percent"],
                "energy": hud["opponent"]["energy"],
            },
        }

    def _hud_equal(self, a, b):
        if a is None or b is None:
            return False
        return (
            a["our"]["display_name"] == b["our"]["display_name"]
            and a["our"]["hp"] == b["our"]["hp"]
            and a["our"]["energy"] == b["our"]["energy"]
            and a["opponent"]["display_name"] == b["opponent"]["display_name"]
            and a["opponent"]["hp_percent"] == b["opponent"]["hp_percent"]
            and a["opponent"]["energy"] == b["opponent"]["energy"]
        )

    def _ensure_turn(self, meta, before_hud):
        if self.current_turn is None:
            self.current_turn = {
                "turn": len(self.turns) + 1,
                "start_time_s": meta.get("elapsed_s"),
                "end_time_s": meta.get("elapsed_s"),
                "start_frame": meta.get("file"),
                "end_frame": meta.get("file"),
                "before": self._snapshot(before_hud),
                "after": self._snapshot(before_hud),
                "events": [],
                "_seen_banners": set(),
            }

    def _add_event(self, event):
        if self.current_turn is not None:
            self.current_turn["events"].append(event)

    def _finalize_turn(self, meta, after_hud):
        if self.current_turn is None:
            return
        turn = self.current_turn
        turn["end_time_s"] = meta.get("elapsed_s")
        turn["end_frame"] = meta.get("file")
        turn["after"] = self._snapshot(after_hud)
        turn.pop("_seen_banners", None)
        turn["summary"] = self._summarize_turn(turn)
        if turn["events"]:
            self.turns.append(turn)
        self.current_turn = None

    def _summarize_turn(self, turn):
        parts = []
        for ev in turn["events"]:
            kind = ev["type"]
            side_cn = "我方" if ev["side"] == "our" else "敌方"
            if kind == "action_banner":
                label = ev.get("skill") or "/".join(ev.get("keywords") or []) or ev.get("raw_text")
                parts.append(f"{side_cn}[{ev['pet']}]提示:{label}")
            elif kind == "switch":
                tag = "强制补位" if ev.get("forced") else "切换"
                parts.append(f"{side_cn}{tag}:{ev['from_pet']}→{ev['to_pet']}")
            elif kind == "hp_change":
                if ev["side"] == "our":
                    dmg_txt = f"(浮字{ev['float_damage']})" if ev.get("float_damage") else ""
                    parts.append(f"我方[{ev['pet']}]HP {ev['before']}→{ev['after']}({ev['delta']:+d}){dmg_txt}")
                else:
                    dmg_txt = f"(浮字{ev['float_damage']})" if ev.get("float_damage") else ""
                    parts.append(f"敌方[{ev['pet']}]HP {ev['before']}%→{ev['after']}%({ev['delta']:+d}%){dmg_txt}")
            elif kind == "energy_change":
                hint = "(疑似聚能)" if ev.get("inferred_charge") else ""
                parts.append(f"{side_cn}能量 {ev['before']}→{ev['after']}({ev['delta']:+d}){hint}")
        return "；".join(parts) if parts else "状态变化"

    def _scan_current_damage(self, image, target_side):
        """在当前帧原图释放前，扫描战场伤害区域的浮字数字。"""
        zone = self.layout.get("damage_zones", {}).get(target_side)
        if not zone or self.engine is None:
            return None
        nums = scan_damage_numbers(image, zone, self.engine)
        if not nums:
            return None
        nums.sort(key=lambda x: x["confidence"], reverse=True)
        return nums[0]["value"]

    def _release_frame_image(self, image, meta):
        """单帧处理结束后立即关闭原图内存；如启用 delete_processed 则同步删除磁盘原图。"""
        if image is not None and hasattr(image, "close"):
            try:
                image.close()
            except Exception:
                pass
        src = meta.get("_source_path") if isinstance(meta, dict) else None
        if self.delete_processed and src:
            path = Path(src)
            try:
                if path.exists():
                    path.unlink()
                    self.deleted_source_files += 1
            except OSError:
                pass

    def feed(self, meta, image):
        """处理单帧图像；最多保留近 3 帧结构化状态，本帧做完后原图立即释放/删除。"""
        try:
            return self._feed_impl(meta, image)
        finally:
            self._release_frame_image(image, meta)

    def _feed_impl(self, meta, image):
        self.frames_processed += 1
        t_s = meta.get("elapsed_s")
        fname = meta.get("file")

        # 1. 尝试识别对局 HUD
        hud = self._read_hud(image)
        if hud is None:
            # 2. 非 HUD 帧：检查是否为赛前 6v6 准备界面
            if not self.battle_started and self._try_parse_team_preview(image, meta):
                rec = FrameRecord(self.frames_processed, meta, "team_preview")
                self.window.append(rec)
                self.peak_window_size = max(self.peak_window_size, len(self.window))
                self.timeline.append({"t": t_s, "file": fname, "scene": "team_preview"})
                return rec

            # 3. 过场/动画/结算帧
            self.non_hud_streak += 1
            rec = FrameRecord(self.frames_processed, meta, "non_hud")
            self.window.append(rec)
            self.peak_window_size = max(self.peak_window_size, len(self.window))
            self.timeline.append({"t": t_s, "file": fname, "scene": "non_hud"})
            # 若对战已开始且长时间无 HUD，检查结算字样
            if self.battle_started and not self.battle_ended and self.non_hud_streak >= 3:
                end_text, end_score = ocr_single_line(image, [760, 180, 1160, 360], self.engine, scale=1.5)
                if end_score >= 0.5 and any(k in end_text for k in ("胜利", "失败", "结算", "对决结束")):
                    self.battle_ended = True
                    self.battle_result = end_text
                    if self.current_turn is not None and self.last_confirmed_hud is not None:
                        self._finalize_turn(meta, self.last_confirmed_hud)
            return rec

        # 对战 HUD 帧
        self.battle_started = True
        self.non_hud_streak = 0
        hud = self._stabilize_hud(hud)
        self._update_avatar_confirmation(image, hud)

        # 读取双方行动提示区域
        our_banners = parse_action_texts(
            ocr_detect_box(image, self.layout["actions"]["our"], self.engine, scale=1.5),
            self.all_skills,
        )
        opp_banners = parse_action_texts(
            ocr_detect_box(image, self.layout["actions"]["opponent"], self.engine, scale=1.5),
            self.all_skills,
        )
        actions = {"our": our_banners, "opponent": opp_banners}

        # 只把结构化记录推入 maxlen=3 窗口（不存原图）
        rec = FrameRecord(self.frames_processed, meta, "battle_hud", hud=hud, actions=actions)
        self.window.append(rec)
        self.peak_window_size = max(self.peak_window_size, len(self.window))

        prev = self.last_confirmed_hud
        if prev is None:
            self.last_confirmed_hud = hud
            self.stable_hud_streak = 1
            self.timeline.append({
                "t": t_s, "file": fname, "scene": "battle_hud",
                "our": self._snapshot(hud)["our"],
                "opponent": self._snapshot(hud)["opponent"],
                "actions": actions,
            })
            return rec

        # 检测本帧相对上一确认 HUD 的所有变化
        has_banner = bool(our_banners or opp_banners)
        changed = not self._hud_equal(hud, prev)

        if has_banner or changed:
            self.stable_hud_streak = 0
            self._ensure_turn(meta, prev)

            # A. 记录行动提示（同一回合内同文本去重）
            for side, banners in (("our", our_banners), ("opponent", opp_banners)):
                pet = hud[side]["pet_name"] or hud[side]["display_name"]
                for b in banners:
                    if not (b["skill"] or b["keywords"]):
                        continue
                    key = (side, b["skill"] or b["raw_text"])
                    if key not in self.current_turn["_seen_banners"]:
                        self.current_turn["_seen_banners"].add(key)
                        self._add_event({
                            "time_s": t_s,
                            "file": fname,
                            "type": "action_banner",
                            "side": side,
                            "pet": pet,
                            "skill": b["skill"],
                            "keywords": b["keywords"],
                            "energy_hint": b["energy_hint"],
                            "raw_text": b["raw_text"],
                            "confidence": b["confidence"],
                        })
                        if b["skill"]:
                            self.seen_skills[side].setdefault(pet or "未知", [])
                            if b["skill"] not in self.seen_skills[side][pet or "未知"]:
                                self.seen_skills[side][pet or "未知"].append(b["skill"])

            # B. 检测切宠 / 击倒补位（同精灵名抖动不计为切换）
            switched_sides = set()
            for side in ("our", "opponent"):
                prev_dn = prev[side]["display_name"]
                curr_dn = hud[side]["display_name"]
                prev_pet = prev[side]["pet_name"] or prev_dn
                curr_pet = hud[side]["pet_name"] or curr_dn
                if prev_dn and curr_dn and prev_dn != curr_dn and prev_pet != curr_pet:
                    prev_hp_zero = (prev["our"]["hp"] == 0) if side == "our" else (prev["opponent"]["hp_percent"] == 0)
                    switched_sides.add(side)
                    self._add_event({
                        "time_s": t_s,
                        "file": fname,
                        "type": "switch",
                        "side": side,
                        "from_pet": prev_pet,
                        "to_pet": curr_pet,
                        "forced": prev_hp_zero,
                    })

            # C. 检测我方 HP 变化
            if (
                hud["our"]["display_name"] == prev["our"]["display_name"]
                and prev["our"]["hp"] is not None
                and hud["our"]["hp"] is not None
                and hud["our"]["hp"] != prev["our"]["hp"]
            ):
                delta = hud["our"]["hp"] - prev["our"]["hp"]
                float_dmg = self._scan_current_damage(image, "our") if delta < 0 else None
                self._add_event({
                    "time_s": t_s,
                    "file": fname,
                    "type": "hp_change",
                    "side": "our",
                    "pet": hud["our"]["pet_name"] or hud["our"]["display_name"],
                    "before": prev["our"]["hp"],
                    "after": hud["our"]["hp"],
                    "max_hp": hud["our"]["max_hp"],
                    "delta": delta,
                    "float_damage": float_dmg,
                })

            # D. 检测敌方 HP% 变化
            if (
                hud["opponent"]["display_name"] == prev["opponent"]["display_name"]
                and prev["opponent"]["hp_percent"] is not None
                and hud["opponent"]["hp_percent"] is not None
                and hud["opponent"]["hp_percent"] != prev["opponent"]["hp_percent"]
            ):
                delta = hud["opponent"]["hp_percent"] - prev["opponent"]["hp_percent"]
                float_dmg = self._scan_current_damage(image, "opponent") if delta < 0 else None
                self._add_event({
                    "time_s": t_s,
                    "file": fname,
                    "type": "hp_change",
                    "side": "opponent",
                    "pet": hud["opponent"]["pet_name"] or hud["opponent"]["display_name"],
                    "before": prev["opponent"]["hp_percent"],
                    "after": hud["opponent"]["hp_percent"],
                    "delta": delta,
                    "float_damage": float_dmg,
                })

            # E. 检测双方能量变化（同帧切宠带来的能量变化不误标为聚能）
            for side in ("our", "opponent"):
                e_prev = prev[side]["energy"]
                e_curr = hud[side]["energy"]
                if e_prev is not None and e_curr is not None and e_curr != e_prev:
                    delta = e_curr - e_prev
                    side_banners = our_banners if side == "our" else opp_banners
                    inferred_charge = (
                        side not in switched_sides
                        and (delta >= 4 or (delta > 0 and e_curr == 10))
                        and not any(b["skill"] for b in side_banners)
                    )
                    self._add_event({
                        "time_s": t_s,
                        "file": fname,
                        "type": "energy_change",
                        "side": side,
                        "pet": hud[side]["pet_name"] or hud[side]["display_name"],
                        "before": e_prev,
                        "after": e_curr,
                        "delta": delta,
                        "inferred_charge": inferred_charge,
                    })
        else:
            self.stable_hud_streak += 1
            # 连续 2 帧 HUD 稳定且无行动提示：尝试读一次我方 4 技能（若尚未读过），并结算当前回合
            if self.stable_hud_streak == 2:
                self._read_our_skills_if_needed(image, hud)
                if self.current_turn is not None:
                    self._finalize_turn(meta, hud)

        self.last_confirmed_hud = hud
        self.timeline.append({
            "t": t_s, "file": fname, "scene": "battle_hud",
            "our": self._snapshot(hud)["our"],
            "opponent": self._snapshot(hud)["opponent"],
            "actions": actions if has_banner else None,
        })
        return rec

    def finish(self):
        """流结束时结算最后一回合。"""
        if self.current_turn is not None and self.last_confirmed_hud is not None:
            last_meta = self.window[-1].meta if self.window else {}
            self._finalize_turn(last_meta, self.last_confirmed_hud)

    def build_report(self, source_name, elapsed_wall_s):
        return {
            "schema_version": 1,
            "mode": "online_single_frame_stream",
            "source": str(source_name),
            "window_rule": {
                "target_capture_fps": DEFAULT_TARGET_FPS,
                "max_retained_frames": self.max_window,
                "peak_retained_frames": self.peak_window_size,
                "raw_images_retained_in_window": 0,
                "release_raw_after_frame": True,
                "delete_processed_source_files": self.delete_processed,
                "deleted_source_files": self.deleted_source_files,
                "streaming_one_by_one": True,
            },
            "stats": {
                "frames_processed": self.frames_processed,
                "turns_inferred": len(self.turns),
                "battle_result": self.battle_result,
                "wall_time_s": round(elapsed_wall_s, 2),
                "avg_ms_per_frame": round(elapsed_wall_s * 1000 / max(1, self.frames_processed), 1),
            },
            "rosters": self.rosters,
            "confirmed_identities": self.confirmed_identities,
            "observed_our_skills": self.observed_our_skills,
            "seen_skills": self.seen_skills,
            "turns": self.turns,
        }


def run_stream(source, layout_path=DEFAULT_LAYOUT, output_dir=None, use_avatar=True,
               limit=None, delete_processed=False):
    import cv2
    from rapidocr import RapidOCR
    from download_ocr import prepare_config

    layout = json.loads(Path(layout_path).read_text(encoding="utf-8-sig"))
    cv2.setNumThreads(2)
    engine = RapidOCR(
        config_path=str(prepare_config()),
        params={"Global.log_level": "error", "Det.limit_side_len": 960},
    )
    matcher = None
    if use_avatar:
        from avatar_match import AvatarMatcher
        matcher = AvatarMatcher()

    tracker = OnlineBattleTracker(
        layout=layout,
        engine=engine,
        avatar_matcher=matcher,
        max_window=MAX_WINDOW_FRAMES,
        delete_processed=delete_processed,
    )
    start = time.perf_counter()
    for idx, (meta, image) in enumerate(iter_capture_frames(source), 1):
        tracker.feed(meta, image)
        if limit and idx >= limit:
            break
    tracker.finish()
    wall_s = time.perf_counter() - start
    report = tracker.build_report(source, wall_s)

    if output_dir is not None:
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "battle_inferred.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        summary = {
            "source": report["source"],
            "window_rule": report["window_rule"],
            "stats": report["stats"],
            "rosters": report["rosters"],
            "observed_our_skills": report["observed_our_skills"],
            "seen_skills": report["seen_skills"],
            "turns": [
                {
                    "turn": t["turn"],
                    "time_s": [t["start_time_s"], t["end_time_s"]],
                    "before": t["before"],
                    "after": t["after"],
                    "summary": t["summary"],
                }
                for t in report["turns"]
            ],
        }
        (out / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (out / "timeline.json").write_text(
            json.dumps(tracker.timeline, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="录屏目录或 zip 压缩包路径")
    parser.add_argument("--layout", type=Path, default=DEFAULT_LAYOUT)
    parser.add_argument("--output", type=Path, default=ROOT / ".cache" / "stream_battle" / "output")
    parser.add_argument("--no-avatar", action="store_true")
    parser.add_argument("--delete-processed", action="store_true",
                        help="目录模式下每处理完 1 帧立即删除该帧原图 PNG，只保留提取的信息")
    parser.add_argument("--limit", type=int, help="仅处理前 N 帧（调试用）")
    args = parser.parse_args()

    report = run_stream(
        args.source,
        layout_path=args.layout,
        output_dir=args.output,
        use_avatar=not args.no_avatar,
        limit=args.limit,
        delete_processed=args.delete_processed,
    )
    print(json.dumps({
        "window_rule": report["window_rule"],
        "stats": report["stats"],
        "turns_preview": [f"T{t['turn']} ({t['start_time_s']}s-{t['end_time_s']}s): {t['summary']}" for t in report["turns"]],
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
