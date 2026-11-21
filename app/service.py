"""业务操作层（框架无关）：导入、勘误、撤回、版本查询、实体检索。

所有写操作在单个事务内完成；版本查询在一次读事务内取正文与标注，
保证“从同一版返回”。
"""

from __future__ import annotations

import sqlite3

from . import db, engine


class NotFoundError(Exception):
    pass


class ValidationError(Exception):
    pass


class ConflictError(Exception):
    def __init__(self, message: str, conflicts: list[int]):
        super().__init__(message)
        self.conflicts = conflicts


class RevisionMismatchError(Exception):
    """提交时所见版号已变：操作不生效。"""

    def __init__(self, message: str, revision: int):
        super().__init__(message)
        self.revision = revision


# ---------------------------------------------------------------- 导入

def import_document(conn: sqlite3.Connection, text: str, entities: list[dict]) -> dict:
    """导入正文及带编号、按字符区间标出的人名/地名。"""
    used: set[int] = set()
    for ent in entities:
        n = ent.get("number")
        if n is not None:
            if n in used:
                raise ValidationError(f"实体编号重复: {n}")
            used.add(n)

    assigned: list[dict] = []
    next_n = 1
    for ent in entities:
        ent = dict(ent)
        if ent.get("number") is None:
            while next_n in used:
                next_n += 1
            ent["number"] = next_n
            used.add(next_n)
        s, t = ent["start"], ent["end"]
        if not (0 <= s < t <= len(text)):
            raise ValidationError(
                f"实体 {ent['number']} 区间 [{s}, {t}) 超出正文范围或为空")
        assigned.append(ent)

    cur = conn.execute(
        "INSERT INTO documents (original_text) VALUES (?)", (text,))
    doc_id = cur.lastrowid
    conn.executemany(
        'INSERT INTO entities (document_id, number, kind, name, start, "end")'
        " VALUES (?, ?, ?, ?, ?, ?)",
        [(doc_id, e["number"], e["kind"], e["name"], e["start"], e["end"])
         for e in assigned],
    )
    db.save_pieces(conn, doc_id, [engine.piece("orig", None, 0, len(text))])
    return {"document_id": doc_id, "revision": 0, "entity_count": len(assigned)}


# ---------------------------------------------------------------- 勘误

def apply_correction(conn: sqlite3.Connection, doc_id: int,
                     s: int, e: int, text: str) -> dict:
    """按当前版把 [s, e) 替换为 text，返回勘误号。"""
    doc = _get_document(conn, doc_id)
    _ensure_active(doc)
    pieces = db.load_pieces(conn, doc_id)
    total = engine.total_length(pieces)
    if not (0 <= s <= e <= total):
        raise ValidationError(f"区间 [{s}, {e}) 超出当前版长度 {total}")
    if s == e and not text:
        raise ValidationError("空操作：区间为空且未提供替换文本")

    number = db.next_correction_number(conn, doc_id)
    kind = "insert" if s == e else ("delete" if not text else "replace")

    new_pieces, deleted, conflicts = engine.apply_edit(pieces, s, e, text, number)
    deleted_text = engine.render(deleted, doc["original_text"],
                                 db.correction_texts(conn, doc_id))

    # 标注受影响判定：用应用前的片段表（与 [s, e) 同一坐标系）
    effects = []
    for ent in _entities(conn, doc_id):
        ca, cb = engine.current_range(pieces, ent["start"], ent["end"])
        if engine.edit_touches_span(s, e, bool(text), ca, cb):
            effects.append(ent["id"])

    conn.execute(
        "INSERT INTO corrections"
        " (document_id, number, kind, text, range_start, range_end,"
        "  deleted_text, deleted_pieces)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (doc_id, number, kind, text, s, e, deleted_text, db.dumps_pieces(deleted)),
    )
    conn.executemany(
        "INSERT INTO correction_conflicts (document_id, correction_number, target_number)"
        " VALUES (?, ?, ?)",
        [(doc_id, number, t) for t in sorted(conflicts)],
    )
    conn.executemany(
        "INSERT INTO entity_effects (document_id, entity_id, correction_number)"
        " VALUES (?, ?, ?)",
        [(doc_id, ent_id, number) for ent_id in effects],
    )
    db.save_pieces(conn, doc_id, new_pieces)
    revision = _bump_revision(conn, doc_id)
    return {"correction_number": number, "kind": kind, "revision": revision}


def retract_correction(conn: sqlite3.Connection, doc_id: int, number: int) -> dict:
    """按号撤回一笔勘误。

    若仍生效的后续勘误改删了该笔写入的文字、在其中插字，或在该笔纯删除
    留下的接缝插字/跨缝改删，则抛出 ConflictError（携带冲突勘误号），
    当前版保持不变；否则只还原这一笔。
    """
    doc = _get_document(conn, doc_id)
    _ensure_active(doc)
    row = conn.execute(
        "SELECT * FROM corrections WHERE document_id = ? AND number = ?",
        (doc_id, number),
    ).fetchone()
    if row is None:
        raise NotFoundError(f"勘误号不存在: {number}")
    if row["status"] == "retracted":
        raise ValidationError(f"勘误 {number} 已撤回")

    conflicts = db.active_conflicts_against(conn, doc_id, number)
    if conflicts:
        raise ConflictError("存在仍生效的冲突后续勘误，保留现版", conflicts)

    pieces = db.load_pieces(conn, doc_id)
    deleted = db.loads_pieces(row["deleted_pieces"])
    new_pieces = engine.revert_edit(pieces, deleted, number, row["kind"])

    db.save_pieces(conn, doc_id, new_pieces)
    conn.execute(
        "UPDATE corrections SET status = 'retracted'"
        " WHERE document_id = ? AND number = ?",
        (doc_id, number),
    )
    # 该笔不再生效：它对标注的影响随之解除
    conn.execute(
        "DELETE FROM entity_effects WHERE document_id = ? AND correction_number = ?",
        (doc_id, number),
    )
    revision = _bump_revision(conn, doc_id)
    return {"retracted": number, "revision": revision}


# ---------------------------------------------------------------- 拆稿

def plan_split(conn: sqlite3.Connection, doc_id: int, base_revision: int,
               s: int, e: int) -> dict:
    """校验拆稿请求并算出结果；不改动任何数据。

    这是“计算阶段”：在只读事务里跑完整个计算，允许其他请求在此期间
    继续保存原稿的勘误或撤回。随后 commit_split 在写事务里校验版号，
    若版号已变就抛 RevisionMismatchError，这次拆分不生效。
    """
    doc = _get_document(conn, doc_id)
    _ensure_active(doc)
    if doc["revision"] != base_revision:
        raise RevisionMismatchError(
            f"所见版号 {base_revision} 与当前版号 {doc['revision']} 不一致",
            doc["revision"])

    pieces = db.load_pieces(conn, doc_id)
    total = engine.total_length(pieces)
    if not (0 <= s < e <= total):
        raise ValidationError(f"分隔区间 [{s}, {e}) 超出当前版长度 {total} 或为空")

    span = engine.original_span_for_range(pieces, s, e)
    if span is None:
        raise ValidationError("分隔文字须对应一段连续原文（不含插入或删除留下的缺口）")
    oa, ob = span

    entities = _entities(conn, doc_id)
    for ent in entities:
        if ent["start"] < ob and oa < ent["end"]:
            raise ValidationError(
                f"分隔文字与实体标注 {ent['number']}（{ent['name']}）相交")

    corr_texts = db.correction_texts(conn, doc_id)
    separator = engine.render(_slice(pieces, s, e), doc["original_text"], corr_texts)
    left_pieces, right_pieces = engine.split_pieces(pieces, s, e)
    left_text = engine.render(left_pieces, doc["original_text"], corr_texts)
    right_text = engine.render(right_pieces, doc["original_text"], corr_texts)
    if not left_text or not right_text:
        raise ValidationError("去掉分隔文字后，两侧正文都须非空")

    # 右侧新稿的原文坐标从 0 起算（对应旧原文的 ob 处）
    right_pieces = engine.shift_orig(right_pieces, -ob)

    # 两份新稿的新勘误都从旧稿用过的最大勘误号之后起算
    max_number = conn.execute(
        "SELECT COALESCE(MAX(number), 0) AS n FROM corrections WHERE document_id = ?",
        (doc_id,),
    ).fetchone()["n"]
    number_floor = max(max_number, doc["number_floor"], _ancestor_floor(conn, doc))

    rows = conn.execute(
        "SELECT * FROM corrections WHERE document_id = ? AND status = 'active'"
        " ORDER BY number", (doc_id,)
    ).fetchall()
    active_numbers = {r["number"] for r in rows}
    conflict_rows = conn.execute(
        "SELECT correction_number, target_number FROM correction_conflicts"
        " WHERE document_id = ?", (doc_id,)
    ).fetchall()

    # 每笔仍生效勘误在新稿当前版中的位置。可见的写入/接缝直接由片段表
    # 定位；写入被后续勘误删光的，只能退到它应用时的审计区间。
    left_anchors = engine.locate_sources(left_pieces)
    right_anchors = engine.locate_sources(right_pieces)
    anchors = {"left": left_anchors, "right": right_anchors}

    # 写入/接缝被完全删光的勘误仍须迁移（后续勘误撤回时要还原它）。
    # 通过后续勘误 deleted_pieces 的引用关系与冲突关系把它并到同一侧。
    refs: dict[int, list[int]] = {}
    for r in rows:
        for p in db.loads_pieces(r["deleted_pieces"]):
            if (p["kind"] in ("ins", "seam") and p["src"] in active_numbers
                    and p["src"] != r["number"]):
                refs.setdefault(p["src"], []).append(r["number"])

    side_of: dict[int, str] = {}
    adjacency: dict[int, set[int]] = {}
    queue: list[int] = []
    for side in ("left", "right"):
        for num in anchors[side]:
            if num in side_of and side_of[num] != side:
                raise ValidationError(
                    f"勘误 {num} 的写入跨过分隔文字，无法确定归属；请调整分隔区间")
            if num not in side_of:
                side_of[num] = side
                queue.append(num)
    for src, targets in refs.items():
        for target in targets:
            adjacency.setdefault(src, set()).add(target)
            adjacency.setdefault(target, set()).add(src)
    for cr in conflict_rows:
        a, b = cr["correction_number"], cr["target_number"]
        adjacency.setdefault(a, set()).add(b)
        adjacency.setdefault(b, set()).add(a)
    while queue:
        num = queue.pop()
        for other in adjacency.get(num, ()):
            if other not in active_numbers or other in side_of:
                continue
            side_of[other] = side_of[num]
            queue.append(other)
    # 仍无法归类的，按审计区间落在分隔区间哪一侧来判断
    for r in rows:
        if r["number"] in side_of:
            continue
        if r["range_end"] <= oa:
            side_of[r["number"]] = "left"
        elif r["range_start"] >= ob:
            side_of[r["number"]] = "right"

    side_plans = []
    for side, side_pieces, side_original in (
        ("left", left_pieces, doc["original_text"][:oa]),
        ("right", right_pieces, doc["original_text"][ob:]),
    ):
        # 新稿当前版坐标：左岸与旧稿一致；右岸去掉分隔文字后整体左移，
        # 旧坐标减去分隔区间终点即为新坐标。
        shift = 0 if side == "left" else ob
        corrections = []
        for r in rows:
            if side_of.get(r["number"]) != side:
                continue
            num = r["number"]
            if num in anchors[side]:
                # locate_sources 返回的已是新稿当前版坐标
                start = min(a for a, _ in anchors[side][num])
                end = max(b for _, b in anchors[side][num])
            else:
                start = max(0, r["range_start"] - shift)
                end = max(0, r["range_end"] - shift)
            corrections.append(_migrated_correction(
                r, start, end, ob if side == "right" else 0))
        kept = {c["number"] for c in corrections}
        conflicts = [(cr["correction_number"], cr["target_number"])
                     for cr in conflict_rows
                     if cr["correction_number"] in kept
                     and cr["target_number"] in kept]
        side_entities = _side_entities(entities, oa, ob, side)
        on_side = {ent["number"] for ent in side_entities}
        effects = []
        for num in kept:
            for ent_number in _effect_entity_numbers(conn, doc_id, num):
                if ent_number in on_side:
                    effects.append((ent_number, num))
        side_plans.append({
            "side": side,
            "original_text": side_original,
            "pieces": side_pieces,
            "corrections": corrections,
            "conflicts": conflicts,
            "entities": side_entities,
            "effects": effects,
        })

    return {
        "document_id": doc_id,
        "base_revision": base_revision,
        "separator_original_range": [oa, ob],
        "separator_text": separator,
        "number_floor": number_floor,
        "sides": side_plans,
    }


def commit_split(conn: sqlite3.Connection, plan: dict) -> dict:
    """在写事务内落库。版号已变（有人保存过勘误/撤回）则整笔不生效。"""
    doc = _get_document(conn, plan["document_id"])
    _ensure_active(doc)
    if doc["revision"] != plan["base_revision"]:
        raise RevisionMismatchError(
            f"原稿版号已变（{plan['base_revision']} -> {doc['revision']}），"
            "本次拆分不生效", doc["revision"])

    new_ids: dict[str, int] = {}
    for side in plan["sides"]:
        cur = conn.execute(
            "INSERT INTO documents (original_text, revision, status, split_from,"
            " split_side, number_floor) VALUES (?, 0, 'active', ?, ?, ?)",
            (side["original_text"], plan["document_id"], side["side"],
             plan["number_floor"]),
        )
        new_id = cur.lastrowid
        new_ids[side["side"]] = new_id

        entity_ids: dict[int, int] = {}
        for ent in side["entities"]:
            ec = conn.execute(
                'INSERT INTO entities (document_id, number, kind, name, start, "end")'
                " VALUES (?, ?, ?, ?, ?, ?)",
                (new_id, ent["number"], ent["kind"], ent["name"],
                 ent["start"], ent["end"]),
            )
            entity_ids[ent["number"]] = ec.lastrowid

        # 仍生效的勘误随所属侧迁移，保留原勘误号
        conn.executemany(
            "INSERT INTO corrections (document_id, number, kind, text,"
            " range_start, range_end, deleted_text, deleted_pieces, status)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(new_id, c["number"], c["kind"], c["text"], c["range_start"],
              c["range_end"], c["deleted_text"], db.dumps_pieces(c["deleted_pieces"]),
              "active") for c in side["corrections"]],
        )
        conn.executemany(
            "INSERT INTO correction_conflicts (document_id, correction_number,"
            " target_number) VALUES (?, ?, ?)",
            [(new_id, a, b) for a, b in side["conflicts"]],
        )
        conn.executemany(
            "INSERT INTO entity_effects (document_id, entity_id, correction_number)"
            " VALUES (?, ?, ?)",
            [(new_id, entity_ids[entity_number], num)
             for entity_number, num in side["effects"]],
        )
        db.save_pieces(conn, new_id, side["pieces"])

    conn.execute("UPDATE documents SET status = 'split' WHERE id = ?",
                 (plan["document_id"],))
    revision = _bump_revision(conn, plan["document_id"])
    return {
        "document_id": plan["document_id"],
        "source_document_id": plan["document_id"],
        "left_document_id": new_ids["left"],
        "right_document_id": new_ids["right"],
        "documents": [new_ids["left"], new_ids["right"]],
        "document_ids": [new_ids["left"], new_ids["right"]],
        "left": new_ids["left"],
        "right": new_ids["right"],
        "separator_text": plan["separator_text"],
        "separator_original_range": plan["separator_original_range"],
        "revision": revision,
    }


def get_split_archive(conn: sqlite3.Connection, doc_id: int) -> dict:
    """旧稿回查：凭原号返回正文、标注、勘误与两个新稿号。"""
    doc = _get_document(conn, doc_id)
    children = _split_children(conn, doc_id)
    if doc["status"] != "split" and not children:
        raise ValidationError(f"文档 {doc_id} 尚未拆分")
    version = get_version(conn, doc_id)
    by_side = {c["split_side"]: c["id"] for c in children}
    return {
        "document_id": doc_id,
        "status": doc["status"],
        "revision": doc["revision"],
        "text": version["text"],
        "valid_entities": version["valid_entities"],
        "pending_entities": version["pending_entities"],
        "corrections": list_corrections(conn, doc_id),
        "split_documents": [
            {"document_id": c["id"], "side": c["split_side"]} for c in children],
        "left_document_id": by_side.get("left"),
        "right_document_id": by_side.get("right"),
    }


def _ancestor_floor(conn: sqlite3.Connection, doc: sqlite3.Row) -> int:
    """拆稿产生的新稿若再次拆分，沿用祖先旧稿的号段下界。"""
    floor = doc["number_floor"] or 0
    parent = doc["split_from"]
    seen: set[int] = set()
    while parent is not None and parent not in seen:
        seen.add(parent)
        row = conn.execute(
            "SELECT split_from, number_floor FROM documents WHERE id = ?",
            (parent,)).fetchone()
        if row is None:
            break
        floor = max(floor, row["number_floor"] or 0)
        parent = row["split_from"]
    return floor


def _split_children(conn: sqlite3.Connection, doc_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, split_side FROM documents WHERE split_from = ? ORDER BY id",
        (doc_id,),
    ).fetchall()


def _ensure_active(doc: sqlite3.Row) -> None:
    if doc["status"] != "active":
        raise ValidationError(f"文档 {doc['id']} 已拆分，只供回查")


def _slice(pieces: list[dict], s: int, e: int) -> list[dict]:
    """取当前版 [s, e) 对应的片段子表（用于渲染分隔文字）。"""
    out = []
    pos = 0
    for p in pieces:
        plen = p["b"] - p["a"]
        lo, hi = max(pos, s), min(pos + plen, e)
        if lo < hi:
            out.append(engine.piece(p["kind"], p["src"],
                                    p["a"] + (lo - pos), p["a"] + (hi - pos)))
        pos += plen
    return out


def _migrated_correction(row: sqlite3.Row, start: int, end: int,
                         orig_base: int) -> dict:
    """把一笔仍生效的勘误换算到新稿坐标系，保留原勘误号。

    deleted_pieces 里的原文坐标换成新稿原文坐标；写入片段与接缝的
    坐标相对各自文本，保持不变。
    """
    deleted = []
    for p in db.loads_pieces(row["deleted_pieces"]):
        q = dict(p)
        if q["kind"] == "orig":
            q["a"] -= orig_base
            q["b"] -= orig_base
        deleted.append(q)
    return {
        "number": row["number"],
        "kind": row["kind"],
        "text": row["text"],
        "range_start": start,
        "range_end": end,
        "deleted_text": row["deleted_text"],
        "deleted_pieces": deleted,
    }


def _side_entities(entities: list[sqlite3.Row], oa: int, ob: int,
                   side: str) -> list[dict]:
    """切给某一侧的标注，区间换成该新稿的原文坐标。

    分隔区间不与标注相交（已校验），标注必整体落在某一侧。
    """
    base = 0 if side == "left" else ob
    out = []
    for ent in entities:
        if side == "left":
            if ent["end"] > oa:
                continue
        elif ent["start"] < ob:
            continue
        out.append({
            "number": ent["number"], "kind": ent["kind"], "name": ent["name"],
            "start": ent["start"] - base, "end": ent["end"] - base,
        })
    return out


def _effect_entity_numbers(conn: sqlite3.Connection, doc_id: int,
                           number: int) -> list[int]:
    rows = conn.execute(
        "SELECT e.number AS n FROM entity_effects ef JOIN entities e"
        "  ON e.document_id = ef.document_id AND e.id = ef.entity_id"
        " WHERE ef.document_id = ? AND ef.correction_number = ?",
        (doc_id, number),
    ).fetchall()
    return [r["n"] for r in rows]


# ---------------------------------------------------------------- 查询

def get_version(conn: sqlite3.Connection, doc_id: int) -> dict:
    """从同一版返回正文、有效标注的当前字符区间及待复核标注。"""
    doc = _get_document(conn, doc_id)
    pieces = db.load_pieces(conn, doc_id)
    text = engine.render(pieces, doc["original_text"],
                         db.correction_texts(conn, doc_id))
    valid, pending = [], []
    for ent in _entities(conn, doc_id):
        item = _entity_view(pieces, ent, _effects_map(conn, doc_id))
        (pending if item["affecting_corrections"] else valid).append(item)
    return {
        "document_id": doc_id,
        "revision": doc["revision"],
        "status": doc["status"],
        "text": text,
        "valid_entities": valid,
        "pending_entities": pending,
    }


def search_entities(conn: sqlite3.Connection, doc_id: int,
                    kind: str | None = None, q: str | None = None) -> list[dict]:
    """实体检索：按类型（人名/地名）和名称子串过滤，返回当前区间与状态。"""
    doc = _get_document(conn, doc_id)
    pieces = db.load_pieces(conn, doc_id)
    effects = _effects_map(conn, doc_id)
    out = []
    for ent in _entities(conn, doc_id):
        if kind and ent["kind"] != kind:
            continue
        if q and q not in ent["name"]:
            continue
        out.append(_entity_view(pieces, ent, effects))
    return out


def list_corrections(conn: sqlite3.Connection, doc_id: int) -> list[dict]:
    _get_document(conn, doc_id)
    rows = conn.execute(
        "SELECT * FROM corrections WHERE document_id = ? ORDER BY number", (doc_id,)
    ).fetchall()
    conflicts = conn.execute(
        "SELECT correction_number, target_number FROM correction_conflicts"
        " WHERE document_id = ? ORDER BY correction_number, target_number",
        (doc_id,),
    ).fetchall()
    cmap: dict[int, list[int]] = {}
    for c in conflicts:
        cmap.setdefault(c["correction_number"], []).append(c["target_number"])
    return [
        {
            "number": r["number"],
            "kind": r["kind"],
            "text": r["text"],
            "range_start": r["range_start"],
            "range_end": r["range_end"],
            "deleted_text": r["deleted_text"],
            "status": r["status"],
            "touches_corrections": cmap.get(r["number"], []),
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def list_documents(conn: sqlite3.Connection) -> list[dict]:
    """文档列表：已拆分的旧稿不再列出，由两份新稿同时取代。"""
    rows = conn.execute(
        """
        SELECT d.id, d.revision, d.created_at,
               length(d.original_text) AS original_length,
               (SELECT COUNT(*) FROM entities e WHERE e.document_id = d.id) AS entity_count,
               (SELECT COUNT(*) FROM corrections c
                 WHERE c.document_id = d.id AND c.status = 'active') AS active_corrections
        FROM documents d
        WHERE d.status = 'active'
        ORDER BY d.id
        """
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- 内部

def _get_document(conn: sqlite3.Connection, doc_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if row is None:
        raise NotFoundError(f"文档不存在: {doc_id}")
    return row


def _entities(conn: sqlite3.Connection, doc_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        'SELECT id, number, kind, name, start, "end" FROM entities'
        " WHERE document_id = ? ORDER BY number",
        (doc_id,),
    ).fetchall()


def _effects_map(conn: sqlite3.Connection, doc_id: int) -> dict[int, list[int]]:
    rows = conn.execute(
        "SELECT entity_id, correction_number FROM entity_effects"
        " WHERE document_id = ? ORDER BY correction_number",
        (doc_id,),
    ).fetchall()
    out: dict[int, list[int]] = {}
    for r in rows:
        out.setdefault(r["entity_id"], []).append(r["correction_number"])
    return out


def _entity_view(pieces: list[dict], ent: sqlite3.Row,
                 effects: dict[int, list[int]]) -> dict:
    cs, ce = engine.current_range(pieces, ent["start"], ent["end"])
    affecting = effects.get(ent["id"], [])
    return {
        "number": ent["number"],
        "kind": ent["kind"],
        "name": ent["name"],
        "start": cs,
        "end": ce,
        "status": "pending_review" if affecting else "valid",
        "affecting_corrections": affecting,
        "original_start": ent["start"],
        "original_end": ent["end"],
    }


def _bump_revision(conn: sqlite3.Connection, doc_id: int) -> int:
    conn.execute("UPDATE documents SET revision = revision + 1 WHERE id = ?", (doc_id,))
    return conn.execute(
        "SELECT revision FROM documents WHERE id = ?", (doc_id,)).fetchone()["revision"]
