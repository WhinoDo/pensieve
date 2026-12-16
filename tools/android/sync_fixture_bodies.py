"""冻结配方 ``pensieve.synthetic-detail/4`` 的纯生成函数（无 I/O、无 pytest）。

同一套生成规则被两处消费：

- ``tests/test_android_sync_contract.py``：跨端契约、bytes 分页与负控的
  1.7 MB 案例本体来源；
- ``tools/benchmark_mobile_sync.py``：真实七页业务 seed（真实
  ``create_revision`` → ``save_case`` → ``answer_case``/``review_case``）
  复用同一正文/选项/证据规则，避免第二套配方。

这里只放确定性生成函数：不读文件、不碰数据库、不导入 pytest 或整个测试
文件；benchmark 运行时可安全导入。原实现的字节与校验保持逐字节不变。
"""

from __future__ import annotations

import copy
import hashlib

from server.sync.schema import canonical_json


def revision_body(recipe, revision_index):
    """按配方确定性生成一个修订正文（单 segment 覆盖全文）。"""
    paragraphs = [
        recipe["paragraph_prefix"] + (recipe["paragraph_index_format"] % index)
        + recipe["paragraph_filler"] * recipe["paragraph_filler_repeat"]
        + recipe["paragraph_suffix"]
        for index in range(recipe["paragraphs_per_revision"])
    ]
    return "".join(paragraphs)


def generate_revision_bodies(recipe):
    return [revision_body(recipe, index) for index in range(recipe["revision_count"])]


def generate_option_text(recipe, index):
    """确定性生成长选项文案：前缀含序号（保证互异）+ 填充串截到固定长度。"""
    prefix = recipe["option_text_prefix_format"] % index
    filler = recipe["option_text_filler"]
    size = recipe["option_text_code_points"]
    text = prefix + filler * ((size - len(prefix)) // len(filler) + 1)
    return text[:size]


def generate_case_payload(recipe):
    """由 ``case_template`` + 生成规则重建完整 JudgmentCase payload。

    - ``options`` 按 ``option_count`` 生成（配方用既有模型上限 255）；
    - ``evidence_rules`` 的固定证据与每个选项一条证据都引用配方合成修订的
      正文切片：``content_hash`` 是正文全文 UTF-8 的完整 SHA256（单 segment
      覆盖全文），``quote`` 必须等于正文的 code point 区间切片；
    - 修订正文只作合成配方中的范围/hash 校验来源，不进入详情聚合。
    """
    bodies = generate_revision_bodies(recipe)
    payload = copy.deepcopy(recipe["case_template"])
    payload["options"] = [
        {
            "option_id": recipe["option_id_format"] % index,
            "text": generate_option_text(recipe, index),
            "duration_minutes": None,
            "origin": recipe["option_origin"],
            "confirmed": True,
        }
        for index in range(recipe["option_count"])
    ]
    field_evidence = {}
    for rule in recipe["evidence_rules"]:
        body = bodies[rule["revision_index"]]
        quote = body[rule["start"]:rule["end"]]
        assert quote == rule["quote"], (
            f"evidence rule {rule['field']}@{rule['revision_index']} quote 与正文不符"
        )
        field_evidence.setdefault(rule["field"], []).append(
            {
                "revision_id": recipe["revision_id_format"] % rule["revision_index"],
                "segment_id": recipe["segment_id_format"] % rule["revision_index"],
                "content_hash": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                "start": rule["start"],
                "end": rule["end"],
                "quote": quote,
                "origin": "user",
            }
        )
    quote_len = recipe["evidence_quote_code_points"]
    for index, option in enumerate(payload["options"]):
        revision_index = index % recipe["revision_count"]
        body = bodies[revision_index]
        start = (index * recipe["evidence_start_stride"]) % (len(body) - quote_len + 1)
        field_evidence.setdefault("options." + option["option_id"], []).append(
            {
                "revision_id": recipe["revision_id_format"] % revision_index,
                "segment_id": recipe["segment_id_format"] % revision_index,
                "content_hash": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                "start": start,
                "end": start + quote_len,
                "quote": body[start:start + quote_len],
                "origin": "user",
            }
        )
    payload["field_evidence"] = field_evidence
    return payload


def generate_case_bytes(recipe):
    """案例本体的规范字节：完整详情值的 canonical UTF-8。"""
    return canonical_json(generate_case_payload(recipe)).encode("utf-8")
