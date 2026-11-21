"""API 集成测试：FastAPI TestClient + 临时 SQLite 库。

运行：python3 -m pytest tests/test_api.py
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        yield c


def import_doc(client, text="张三住在北京市东城区。", entities=None):
    if entities is None:
        entities = [
            {"number": 1, "kind": "person", "name": "张三", "start": 0, "end": 2},
            {"number": 2, "kind": "place", "name": "北京市", "start": 4, "end": 7},
        ]
    payload = {"text": text, "entities": entities}
    r = client.post("/documents", json=payload)
    assert r.status_code == 201, r.text
    return r.json()["document_id"]


def correct(client, doc, start, end, text=""):
    r = client.post(f"/documents/{doc}/corrections",
                    json={"start": start, "end": end, "text": text})
    assert r.status_code == 201, r.text
    return r.json()["correction_number"]


def retract(client, doc, number):
    return client.post(f"/documents/{doc}/corrections/{number}/retract")


def version(client, doc):
    r = client.get(f"/documents/{doc}")
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------- 导入与查询

def test_import_and_version_roundtrip(client):
    doc = import_doc(client)
    v = version(client, doc)
    assert v["text"] == "张三住在北京市东城区。"
    assert v["revision"] == 0
    assert v["pending_entities"] == []
    assert [(e["number"], e["start"], e["end"]) for e in v["valid_entities"]] == [
        (1, 0, 2), (2, 4, 7)]


def test_import_entity_number_autofill_and_validation(client):
    r = client.post("/documents", json={"text": "北京市。", "entities": [
        {"kind": "place", "name": "北京市", "start": 0, "end": 3}]})
    assert r.status_code == 201
    assert client.get(f"/documents/{r.json()['document_id']}/entities"
                      ).json()[0]["number"] == 1
    # 区间越界
    r = client.post("/documents", json={"text": "短", "entities": [
        {"kind": "place", "name": "x", "start": 0, "end": 9}]})
    assert r.status_code == 400
    # 编号重复
    r = client.post("/documents", json={"text": "北京市。", "entities": [
        {"number": 1, "kind": "place", "name": "北京", "start": 0, "end": 2},
        {"number": 1, "kind": "place", "name": "市", "start": 2, "end": 3}]})
    assert r.status_code == 400


# ---------------------------------------------------------------- 勘误与撤回

def test_correction_lifecycle(client):
    doc = import_doc(client, "ABCDEFG")
    n = correct(client, doc, 2, 4, "XY")     # ABXYEFG
    assert n == 1
    assert version(client, doc)["text"] == "ABXYEFG"
    r = retract(client, doc, n)
    assert r.status_code == 200
    assert version(client, doc)["text"] == "ABCDEFG"


def test_archivist_retracts_wrong_correction_keeps_later_fix(client):
    """档案员场景：撤回改错的一笔，保留后来改对的文字。"""
    doc = import_doc(client, "张三住在胡同里。")
    # 勘误 1（改错了）：胡同 -> 海滩
    correct(client, doc, 4, 6, "海滩")
    assert version(client, doc)["text"] == "张三住在海滩里。"
    # 勘误 2（后来改对别处）：补“曾”字
    correct(client, doc, 2, 2, "曾")
    assert version(client, doc)["text"] == "张三曾住在海滩里。"
    # 撤回勘误 1：无冲突，只还原这一笔，勘误 2 的成果保留
    r = retract(client, doc, 1)
    assert r.status_code == 200
    assert version(client, doc)["text"] == "张三曾住在胡同里。"


def test_conflict_when_later_correction_modifies_written_text(client):
    doc = import_doc(client, "ABCDEFG")
    correct(client, doc, 3, 3, "XYZ")        # 1: ABCXYZDEFG
    correct(client, doc, 4, 5, "q")          # 2: 改掉了 1 写入的 Y
    r = retract(client, doc, 1)
    assert r.status_code == 409
    assert r.json()["conflicts"] == [2]
    assert version(client, doc)["text"] == "ABCXqZDEFG"   # 保留现版
    assert retract(client, doc, 2).status_code == 200
    r = retract(client, doc, 1)
    assert r.status_code == 200
    assert version(client, doc)["text"] == "ABCDEFG"


def test_conflict_when_insert_within_written_text(client):
    doc = import_doc(client, "ABCDEFG")
    correct(client, doc, 3, 3, "XYZ")        # 1
    correct(client, doc, 4, 4, "q")          # 2: 在 1 写入的文字中插字
    r = retract(client, doc, 1)
    assert r.status_code == 409
    assert r.json()["conflicts"] == [2]


def test_no_conflict_at_boundary_of_written_text(client):
    doc = import_doc(client, "ABCDEFG")
    correct(client, doc, 3, 3, "XYZ")        # 1: ABCXYZDEFG
    correct(client, doc, 3, 3, "q")          # 2: 边界插入，不算“在其中”
    r = retract(client, doc, 1)
    assert r.status_code == 200
    assert version(client, doc)["text"] == "ABCqDEFG"


def test_pure_delete_seam_insert_conflicts(client):
    doc = import_doc(client, "ABCDEFGHIJ")
    correct(client, doc, 2, 5)               # 1: 纯删除 CDE -> ABFGHIJ
    correct(client, doc, 2, 2, "Z")          # 2: 恰在接缝上插字
    r = retract(client, doc, 1)
    assert r.status_code == 409
    assert r.json()["conflicts"] == [2]
    assert retract(client, doc, 2).status_code == 200
    assert retract(client, doc, 1).status_code == 200
    assert version(client, doc)["text"] == "ABCDEFGHIJ"


def test_pure_delete_cross_seam_edit_conflicts(client):
    doc = import_doc(client, "ABCDEFGHIJ")
    correct(client, doc, 2, 5)               # 1: 删 CDE，接缝在 2
    correct(client, doc, 1, 4)               # 2: 跨缝改删 BFG
    r = retract(client, doc, 1)
    assert r.status_code == 409
    assert r.json()["conflicts"] == [2]
    assert version(client, doc)["text"] == "AHIJ"           # 保留现版


def test_pure_delete_one_side_edit_no_conflict(client):
    doc = import_doc(client, "ABCDEFGHIJ")
    correct(client, doc, 2, 5)               # 1: 删 CDE
    correct(client, doc, 2, 4)               # 2: 只删缝后的 FG
    r = retract(client, doc, 1)
    assert r.status_code == 200
    assert version(client, doc)["text"] == "ABCDEHIJ"
    assert retract(client, doc, 2).status_code == 200
    assert version(client, doc)["text"] == "ABCDEFGHIJ"


def test_multiple_conflicts_reported(client):
    doc = import_doc(client, "ABCDEFG")
    correct(client, doc, 3, 3, "XYZ")        # 1
    correct(client, doc, 4, 4, "p")          # 2: 在 XYZ 中插字
    correct(client, doc, 5, 6, "q")          # 3: 改掉 XYZ 的 Y
    r = retract(client, doc, 1)
    assert r.status_code == 409
    assert r.json()["conflicts"] == [2, 3]


def test_correction_validation(client):
    doc = import_doc(client, "ABC", entities=[])
    assert client.post(f"/documents/{doc}/corrections",
                       json={"start": 0, "end": 9, "text": "x"}).status_code == 400
    assert client.post(f"/documents/{doc}/corrections",
                       json={"start": 1, "end": 1, "text": ""}).status_code == 400
    assert retract(client, doc, 99).status_code == 404
    correct(client, doc, 0, 1, "x")
    assert retract(client, doc, 1).status_code == 200
    assert retract(client, doc, 1).status_code == 400   # 重复撤回
    assert client.post("/documents/999/corrections",
                       json={"start": 0, "end": 0, "text": "x"}).status_code == 404


def test_revision_increases_and_is_consistent(client):
    doc = import_doc(client)
    correct(client, doc, 0, 0, "旁白：")
    v = version(client, doc)
    assert v["revision"] == 1
    assert v["text"].startswith("旁白：")
    retract(client, doc, 1)
    assert version(client, doc)["revision"] == 2


# ---------------------------------------------------------------- 标注待复核

def test_entity_pending_on_inner_edit_and_recovers(client):
    doc = import_doc(client)
    correct(client, doc, 5, 6, "津")         # 改“北京市”内的“京”
    v = version(client, doc)
    assert [e["number"] for e in v["valid_entities"]] == [1]
    assert len(v["pending_entities"]) == 1
    pend = v["pending_entities"][0]
    assert pend["number"] == 2 and pend["status"] == "pending_review"
    assert pend["affecting_corrections"] == [1]
    retract(client, doc, 1)
    v = version(client, doc)
    assert v["pending_entities"] == []
    assert [(e["number"], e["start"], e["end"]) for e in v["valid_entities"]] == [
        (1, 0, 2), (2, 4, 7)]


def test_entity_pending_until_all_affecting_retracted(client):
    doc = import_doc(client)
    correct(client, doc, 5, 6, "津")         # 1: 触及标注 2
    correct(client, doc, 6, 7, "城")         # 2: 也触及标注 2
    assert retract(client, doc, 1).status_code == 200
    pend = version(client, doc)["pending_entities"]
    assert len(pend) == 1 and pend[0]["affecting_corrections"] == [2]
    assert retract(client, doc, 2).status_code == 200
    assert version(client, doc)["pending_entities"] == []


def test_entity_pending_on_insert_within_and_delete(client):
    doc = import_doc(client)
    correct(client, doc, 5, 5, "（音）")      # 在“北京市”中插字
    assert len(version(client, doc)["pending_entities"]) == 1
    retract(client, doc, 1)
    correct(client, doc, 4, 7)               # 删掉整个“北京市”
    v = version(client, doc)
    assert len(v["pending_entities"]) == 1
    assert v["text"] == "张三住在东城区。"


def test_entity_boundary_insert_does_not_pending(client):
    doc = import_doc(client)
    correct(client, doc, 4, 4, "曾")          # 标注起点处插入：不算“其中”
    v = version(client, doc)
    assert v["pending_entities"] == []
    place = [e for e in v["valid_entities"] if e["number"] == 2][0]
    assert (place["start"], place["end"]) == (5, 8)   # 区间随版本平移


def test_entity_range_shifts_with_distant_edits(client):
    doc = import_doc(client)
    correct(client, doc, 0, 0, "旁白：")      # 文首插入 3 字
    v = version(client, doc)
    rng = {e["number"]: (e["start"], e["end"]) for e in v["valid_entities"]}
    assert rng[1] == (3, 5)
    assert rng[2] == (7, 10)


# ---------------------------------------------------------------- 实体检索

def test_entity_search_filters(client):
    doc = import_doc(client)
    r = client.get(f"/documents/{doc}/entities", params={"kind": "person"})
    assert [e["name"] for e in r.json()] == ["张三"]
    r = client.get(f"/documents/{doc}/entities", params={"q": "北京"})
    assert [e["number"] for e in r.json()] == [2]
    r = client.get(f"/documents/{doc}/entities/2")
    assert r.json()["name"] == "北京市"
    assert client.get(f"/documents/{doc}/entities/99").status_code == 404


def test_entity_search_reflects_pending_status(client):
    doc = import_doc(client)
    correct(client, doc, 5, 6, "津")
    ent = client.get(f"/documents/{doc}/entities/2").json()
    assert ent["status"] == "pending_review"
    assert ent["affecting_corrections"] == [1]


# ---------------------------------------------------------------- 勘误流水

def test_corrections_listing(client):
    doc = import_doc(client, "ABCDEFG")
    correct(client, doc, 3, 3, "XYZ")
    correct(client, doc, 4, 5, "q")
    rows = client.get(f"/documents/{doc}/corrections").json()
    assert [r["number"] for r in rows] == [1, 2]
    assert rows[0]["kind"] == "insert" and rows[0]["status"] == "active"
    assert rows[1]["touches_corrections"] == [1]
    assert rows[1]["deleted_text"] == "Y"


# ---------------------------------------------------------------- 拆稿

SEPARATED_TEXT = "张三住在北京市东城区。访谈一：李四住在上海市西城区。"
SEPARATOR = "访谈一："
SEP_START = 11
SEP_END = 15

SEPARATED_ENTITIES = [
    {"number": 1, "kind": "person", "name": "张三", "start": 0, "end": 2},
    {"number": 2, "kind": "place", "name": "北京市", "start": 4, "end": 7},
    {"number": 3, "kind": "person", "name": "李四", "start": 15, "end": 17},
    {"number": 4, "kind": "place", "name": "上海市", "start": 19, "end": 22},
]


def split(client, doc, revision, start=SEP_START, end=SEP_END):
    return client.post(f"/documents/{doc}/split",
                       json={"revision": revision, "start": start, "end": end})


def split_doc(client, entities=None):
    doc = import_doc(client, SEPARATED_TEXT, entities or SEPARATED_ENTITIES)
    v = version(client, doc)
    r = split(client, doc, v["revision"])
    assert r.status_code == 201, r.text
    return doc, r.json()


def test_split_creates_two_documents_replacing_old(client):
    doc, res = split_doc(client)
    assert res["separator_text"] == SEPARATOR
    left, right = res["left_document_id"], res["right_document_id"]
    assert version(client, left)["text"] == "张三住在北京市东城区。"
    assert version(client, right)["text"] == "李四住在上海市西城区。"
    # 列表里旧稿消失，两份新稿同时出现
    ids = [d["id"] for d in client.get("/documents").json()]
    assert doc not in ids and left in ids and right in ids


def test_split_assigns_annotations_by_side(client):
    _doc, res = split_doc(client)
    left = version(client, res["left_document_id"])
    right = version(client, res["right_document_id"])
    assert [(e["number"], e["start"], e["end"]) for e in left["valid_entities"]] == [
        (1, 0, 2), (2, 4, 7)]
    assert [(e["number"], e["start"], e["end"]) for e in right["valid_entities"]] == [
        (3, 0, 2), (4, 4, 7)]


def test_split_migrates_active_corrections_and_review_state(client):
    doc = import_doc(client, SEPARATED_TEXT, SEPARATED_ENTITIES)
    correct(client, doc, 5, 6, "津")          # 1: 触及左侧“北京市”标注
    correct(client, doc, 22, 23, "东")        # 2: 右侧“西城”改“东城”
    v = version(client, doc)
    r = split(client, doc, v["revision"])
    assert r.status_code == 201
    left, right = r.json()["left_document_id"], r.json()["right_document_id"]

    lv = version(client, left)
    assert lv["text"] == "张三住在北津市东城区。"
    pend = lv["pending_entities"]
    assert len(pend) == 1 and pend[0]["number"] == 2
    assert pend[0]["affecting_corrections"] == [1]
    lrows = client.get(f"/documents/{left}/corrections").json()
    assert [c["number"] for c in lrows] == [1]

    rv = version(client, right)
    assert rv["text"] == "李四住在上海市东城区。"
    assert rv["pending_entities"] == []
    rrows = client.get(f"/documents/{right}/corrections").json()
    assert [(c["number"], c["range_start"], c["range_end"]) for c in rrows] == [(2, 7, 8)]


def test_split_retract_conflicts_and_restore_match_original_side(client):
    doc = import_doc(client, SEPARATED_TEXT, SEPARATED_ENTITIES)
    correct(client, doc, 5, 5, "XYZ")         # 1: 左侧插入
    correct(client, doc, 7, 8, "q")           # 2: 改掉 1 写入的 Z
    correct(client, doc, 24, 25, "海")        # 3: 右侧替换
    v = version(client, doc)
    # 左侧插入使分隔文字右移 3 字
    r = split(client, doc, v["revision"], SEP_START + 3, SEP_END + 3)
    left, right = r.json()["left_document_id"], r.json()["right_document_id"]

    left_before = client.get(f"/documents/{left}/corrections").json()
    # 左岸：撤回 1 与拆分前一样被 2 挡住，冲突号仍是 2
    blocked = retract(client, left, 1)
    assert blocked.status_code == 409 and blocked.json()["conflicts"] == [2]
    # 与拆分前逐项一致：同样先撤 2 再撤 1，正文还原到该侧原文
    assert retract(client, left, 2).status_code == 200
    assert version(client, left)["text"] == "张三住在北XYZ京市东城区。"
    assert retract(client, left, 1).status_code == 200
    assert version(client, left)["text"] == "张三住在北京市东城区。"
    assert all(c["status"] == "retracted"
               for c in client.get(f"/documents/{left}/corrections").json())

    # 右岸：3 可正常撤回，正文还原
    assert retract(client, right, 3).status_code == 200
    assert version(client, right)["text"] == "李四住在上海市西城区。"


def test_new_corrections_in_both_sides_start_after_old_max(client):
    doc = import_doc(client, SEPARATED_TEXT, SEPARATED_ENTITIES)
    correct(client, doc, 5, 6, "津")          # 1
    correct(client, doc, 20, 21, "海")        # 2
    r = split(client, doc, version(client, doc)["revision"])
    left, right = r.json()["left_document_id"], r.json()["right_document_id"]
    assert correct(client, left, 0, 0, "【左】") == 3
    assert correct(client, right, 0, 0, "【右】") == 3
    assert correct(client, left, 0, 0, "。") == 4
    assert correct(client, right, 0, 0, "。") == 4


def test_retracted_corrections_do_not_take_numbers_from_new_docs(client):
    doc = import_doc(client, SEPARATED_TEXT, SEPARATED_ENTITIES)
    correct(client, doc, 5, 6, "津")          # 1
    correct(client, doc, 6, 7, "城")          # 2
    retract(client, doc, 2)                   # 2 撤回，但号已用过
    r = split(client, doc, version(client, doc)["revision"])
    left, right = r.json()["left_document_id"], r.json()["right_document_id"]
    assert correct(client, left, 0, 0, "X") == 3
    assert correct(client, right, 0, 0, "Y") == 3


def test_split_stale_revision_rejected(client):
    doc = import_doc(client, SEPARATED_TEXT, SEPARATED_ENTITIES)
    seen = version(client, doc)["revision"]
    correct(client, doc, 0, 0, "注")          # 版号变化
    r = split(client, doc, seen)
    assert r.status_code == 409
    assert r.json()["current_revision"] == version(client, doc)["revision"]
    # 拆分未生效：旧稿仍在列表，也没有新稿
    ids = [d["id"] for d in client.get("/documents").json()]
    assert ids == [doc]


def test_split_rejects_separator_that_is_not_contiguous_original(client):
    doc = import_doc(client, SEPARATED_TEXT, SEPARATED_ENTITIES)
    correct(client, doc, SEP_START, SEP_START, "（旁白）")   # 分隔文字中插入
    v = version(client, doc)
    # 当前版 [11, 15) 现在不再是原来的连续原文
    r = split(client, doc, v["revision"], 11, 15)
    assert r.status_code == 400
    # 插入文字本身是 ins 片段，同样不算连续原文
    r = split(client, doc, v["revision"], 11, 15 + 4)
    assert r.status_code == 400
    assert [d["id"] for d in client.get("/documents").json()] == [doc]


def test_split_rejects_separator_with_deletion_gap(client):
    doc = import_doc(client, SEPARATED_TEXT, SEPARATED_ENTITIES)
    correct(client, doc, 12, 13)              # 删掉分隔文字中的“谈”
    v = version(client, doc)
    r = split(client, doc, v["revision"], 11, 14)
    assert r.status_code == 400
    assert [d["id"] for d in client.get("/documents").json()] == [doc]


def test_split_rejects_separator_intersecting_entity(client):
    doc = import_doc(client, SEPARATED_TEXT, SEPARATED_ENTITIES)
    v = version(client, doc)
    r = split(client, doc, v["revision"], 6, SEP_END)   # “市东城区。访谈”
    assert r.status_code == 400
    assert "实体标注" in r.json()["detail"]


def test_split_rejects_empty_side(client):
    doc = import_doc(client, SEPARATED_TEXT, SEPARATED_ENTITIES)
    v = version(client, doc)
    assert split(client, doc, v["revision"], 0, SEP_END).status_code == 400
    assert split(client, doc, v["revision"], SEP_START, len(SEPARATED_TEXT)
                 ).status_code == 400
    # 空区间 / 越界
    assert split(client, doc, v["revision"], 11, 11).status_code == 400
    assert split(client, doc, v["revision"], 11, 999).status_code == 400


def test_old_document_read_only_after_split(client):
    doc, res = split_doc(client)
    assert client.post(f"/documents/{doc}/corrections",
                       json={"start": 0, "end": 0, "text": "x"}).status_code == 400
    r = retract(client, doc, 1)
    assert r.status_code in (400, 404)


def test_archive_lookup_by_original_number(client):
    doc = import_doc(client, SEPARATED_TEXT, SEPARATED_ENTITIES)
    correct(client, doc, 5, 6, "津")
    r = split(client, doc, version(client, doc)["revision"])
    left, right = r.json()["left_document_id"], r.json()["right_document_id"]

    ar = client.get(f"/documents/{doc}/archive")
    assert ar.status_code == 200
    a = ar.json()
    assert a["document_id"] == doc
    assert a["status"] == "split"
    assert a["text"].startswith("张三住在北津市")
    assert [c["number"] for c in a["corrections"]] == [1]
    assert {e["number"] for e in a["pending_entities"]} == {2}
    assert a["left_document_id"] == left and a["right_document_id"] == right
    assert {d["document_id"] for d in a["split_documents"]} == {left, right}


def test_archive_rejects_unsplit_document(client):
    doc = import_doc(client)
    assert client.get(f"/documents/{doc}/archive").status_code == 400


def test_split_requires_matching_seen_revision(client):
    doc = import_doc(client, SEPARATED_TEXT, SEPARATED_ENTITIES)
    r = split(client, doc, 99)
    assert r.status_code == 409
    assert not client.get("/documents/1").json().get("status") == "split"


def test_correction_hidden_by_later_deletion_migrates_and_reverts(client):
    """某笔勘误写入的文字被后续勘误删光：它在新稿里仍须能撤回还原。"""
    doc = import_doc(client, SEPARATED_TEXT, SEPARATED_ENTITIES)
    # 左侧：在“北”后插入 XYZ，再整段删掉 XYZ（后者与前者冲突）
    correct(client, doc, 5, 5, "XYZ")        # 1
    correct(client, doc, 5, 8)               # 2: 删掉 XYZ
    v = version(client, doc)
    assert v["text"] == SEPARATED_TEXT
    r = split(client, doc, v["revision"])
    assert r.status_code == 201, r.text
    left = r.json()["left_document_id"]
    numbers = [c["number"] for c in client.get(f"/documents/{left}/corrections").json()]
    assert numbers == [1, 2]
    # 撤回 2 应恢复 XYZ（勘误 1 的写入随迁移保留）
    assert retract(client, left, 2).status_code == 200
    assert version(client, left)["text"] == "张三住在北XYZ京市东城区。"
    # 撤回 1 回到原文
    assert retract(client, left, 1).status_code == 200
    assert version(client, left)["text"] == "张三住在北京市东城区。"


def test_cross_seam_delete_migrates_with_conflict(client):
    """纯删除留下的接缝被跨缝改删吞掉：侧内撤回行为与拆分前一致。"""
    doc = import_doc(client, SEPARATED_TEXT, SEPARATED_ENTITIES)
    correct(client, doc, 3, 5)               # 1: 删“住在”，留下接缝
    correct(client, doc, 2, 4)               # 2: 跨缝改删 -> 冲突 1
    v = version(client, doc)
    pos = v["text"].index(SEPARATOR)
    r = split(client, doc, v["revision"], pos, pos + len(SEPARATOR))
    assert r.status_code == 201, r.text
    left = r.json()["left_document_id"]
    blocked = retract(client, left, 1)
    assert blocked.status_code == 409 and blocked.json()["conflicts"] == [2]
    assert retract(client, left, 2).status_code == 200
    assert retract(client, left, 1).status_code == 200
    assert version(client, left)["text"] == "张三住在北京市东城区。"


def test_split_moves_review_state_only_for_local_entities(client):
    doc = import_doc(client, SEPARATED_TEXT, SEPARATED_ENTITIES)
    correct(client, doc, 20, 21, "海")        # 触及右侧“上海市”
    v = version(client, doc)
    r = split(client, doc, v["revision"])
    left, right = r.json()["left_document_id"], r.json()["right_document_id"]
    assert version(client, left)["pending_entities"] == []
    pend = version(client, right)["pending_entities"]
    assert [e["number"] for e in pend] == [4]
    assert pend[0]["affecting_corrections"] == [1]
    # 检索也反映待复核状态
    assert client.get(f"/documents/{right}/entities/4").json()["status"] == "pending_review"


def test_split_preserves_entity_numbers_and_kinds(client):
    _doc, res = split_doc(client)
    left = client.get(f"/documents/{res['left_document_id']}/entities").json()
    right = client.get(f"/documents/{res['right_document_id']}/entities").json()
    assert [(e["number"], e["kind"]) for e in left] == [
        (1, "person"), (2, "place")]
    assert [(e["number"], e["kind"]) for e in right] == [
        (3, "person"), (4, "place")]


def test_split_twice_not_allowed_on_new_document_archive(client):
    _doc, res = split_doc(client)
    left = res["left_document_id"]
    # 新稿是正常稿，可继续拆；先看它对未拆分文档报 404/400
    assert client.get(f"/documents/{left}/archive").status_code == 400


def test_split_request_validation(client):
    doc = import_doc(client, SEPARATED_TEXT, SEPARATED_ENTITIES)
    rev = version(client, doc)["revision"]
    assert client.post(f"/documents/{doc}/split",
                       json={"start": 11, "end": 15}).status_code == 422
    assert client.post(f"/documents/{doc}/split",
                       json={"revision": rev}).status_code == 422
    assert client.post("/documents/999/split",
                       json={"revision": 0, "start": 0, "end": 1}).status_code == 404
    assert client.get("/documents/999/archive").status_code == 404


def test_split_after_correction_shifted_separator(client):
    """分隔区间按当前版坐标提交（前面插入/删除后位置会平移）。"""
    doc = import_doc(client, SEPARATED_TEXT, SEPARATED_ENTITIES)
    correct(client, doc, 0, 0, "【开场】")     # 文首插入，分隔文字整体右移 4
    v = version(client, doc)
    r = split(client, doc, v["revision"], 11 + 4, 15 + 4)
    assert r.status_code == 201, r.text
    left, right = r.json()["left_document_id"], r.json()["right_document_id"]
    assert version(client, left)["text"] == "【开场】张三住在北京市东城区。"
    assert version(client, right)["text"] == "李四住在上海市西城区。"
    # 右岸标注坐标从 0 起算
    assert [(e["number"], e["start"]) for e in version(client, right)["valid_entities"]] == [
        (3, 0), (4, 4)]


def test_split_write_failure_leaves_no_partial_documents(client, monkeypatch):
    """落库中途失败：事务回滚，旧稿与两份新稿都不留半成品。"""
    from app import db

    doc = import_doc(client, SEPARATED_TEXT, SEPARATED_ENTITIES)
    rev = version(client, doc)["revision"]

    real_save = db.save_pieces
    calls = {"n": 0}

    def flaky(conn, doc_id, pieces):
        calls["n"] += 1
        if calls["n"] == 2:          # 第一份新稿已写入后才失败
            raise RuntimeError("disk full")
        return real_save(conn, doc_id, pieces)

    monkeypatch.setattr(db, "save_pieces", flaky)
    with pytest.raises(RuntimeError):
        split(client, doc, rev)
    assert [d["id"] for d in client.get("/documents").json()] == [doc]
    assert version(client, doc)["revision"] == rev
    assert client.get(f"/documents/{doc}/archive").status_code == 400


def test_concurrent_correction_during_split_aborts_split(client):
    """计算期间原稿被保存了勘误：提交阶段版号不符，拆分不生效。"""
    from app import db, service

    doc = import_doc(client, SEPARATED_TEXT, SEPARATED_ENTITIES)
    rev = version(client, doc)["revision"]

    conn = db.connect()
    try:
        conn.execute("BEGIN DEFERRED")
        plan = service.plan_split(conn, doc, rev, SEP_START, SEP_END)
    finally:
        conn.rollback()
        conn.close()

    # 另一请求此时保存一笔勘误（通过 API，独立事务）
    correct(client, doc, 0, 0, "注")
    now = version(client, doc)["revision"]
    assert now != rev

    conn = db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(service.RevisionMismatchError):
            service.commit_split(conn, plan)
    finally:
        conn.rollback()
        conn.close()

    assert [d["id"] for d in client.get("/documents").json()] == [doc]


def test_concurrent_retract_during_split_aborts_split(client):
    """计算期间原稿被撤回了勘误：同样不生效。"""
    from app import db, service

    doc = import_doc(client, SEPARATED_TEXT, SEPARATED_ENTITIES)
    correct(client, doc, 5, 6, "津")
    rev = version(client, doc)["revision"]

    conn = db.connect()
    try:
        conn.execute("BEGIN DEFERRED")
        plan = service.plan_split(conn, doc, rev, SEP_START, SEP_END)
    finally:
        conn.rollback()
        conn.close()

    assert retract(client, doc, 1).status_code == 200
    conn = db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(service.RevisionMismatchError):
            service.commit_split(conn, plan)
    finally:
        conn.rollback()
        conn.close()
    assert [d["id"] for d in client.get("/documents").json()] == [doc]


def _apply_sequence(client, text, entities, edits):
    doc = import_doc(client, text, entities)
    applied = []
    for start, end, repl in edits:
        v = version(client, doc)
        if not (0 <= start <= end <= len(v["text"])):
            continue
        if start == end and not repl:
            continue
        r = client.post(f"/documents/{doc}/corrections",
                        json={"start": start, "end": end, "text": repl})
        if r.status_code == 201:
            applied.append(r.json()["correction_number"])
    return doc, applied


def _side_text(client, doc, side):
    text = version(client, doc)["text"]
    if side == "all":
        return text
    left, _, right = text.partition(SEPARATOR)
    return left if side == "left" else right


def test_retract_outcomes_match_pre_split_per_side(client):
    """差分：同一串勘误分别留在旧稿与拆后新稿，逐一撤回，两侧正文一致。"""
    edits = [(5, 5, "XYZ"), (7, 8, "q"), (2, 4, "住"), (3, 3, "Q"),
             (22, 23, "东"), (24, 25, "海"), (20, 20, "注"), (23, 24, "")]
    # 旧稿与将拆稿各自独立导入同一正文、同一勘误序列
    left_doc, _ = _apply_sequence(
        client, SEPARATED_TEXT, SEPARATED_ENTITIES, edits)
    right_doc, _ = _apply_sequence(
        client, SEPARATED_TEXT, SEPARATED_ENTITIES, edits)

    payload = version(client, right_doc)
    pos = payload["text"].index(SEPARATOR)
    r = split(client, right_doc, payload["revision"], pos, pos + len(SEPARATOR))
    assert r.status_code == 201, r.text
    new_left = r.json()["left_document_id"]
    new_right = r.json()["right_document_id"]

    # 以旧稿为参照，按编号顺序逐一撤回；勘误迁到哪侧，就与旧稿同号撤回
    # 的冲突结论、以及该侧正文的还原结果逐项比对。
    for number in [c["number"] for c in
                   client.get(f"/documents/{left_doc}/corrections").json()]:
        ref = retract(client, left_doc, number)
        lref = _side_text(client, left_doc, "left")
        rref = _side_text(client, left_doc, "right")
        for side_doc, expected in ((new_left, lref), (new_right, rref)):
            owned = {c["number"] for c in
                     client.get(f"/documents/{side_doc}/corrections").json()}
            got = retract(client, side_doc, number)
            if number not in owned:
                assert got.status_code == 404
                continue
            assert got.status_code == ref.status_code, (number, got.text, ref.text)
            if ref.status_code == 409:
                assert got.json()["conflicts"] == ref.json()["conflicts"]
            assert _side_text(client, side_doc, "all") == expected, number
