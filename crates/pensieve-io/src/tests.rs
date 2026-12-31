use crate::{
    break_parent_cycles, detect_import_format, escape_xml, escape_xml_attr, export_board_payload,
    import_board_payload, import_markdown, import_native_json, import_opml, import_xmind_bytes,
    render_board_svg, sanitize_export_filename, ExportFormat, ExportOptions, ImportFormat,
    MermaidDirection, SvgThemeMode, ThinkingIoError, MAX_ABS_COORD, MAX_ARCHIVE_ENTRIES,
    MAX_ARCHIVE_UNCOMPRESSED_BYTES, MAX_IMPORT_NODES, MAX_TREE_WALK_DEPTH,
};
use base64::engine::general_purpose::STANDARD as BASE64_STD;
use base64::Engine;
use serde_json::{json, Value};
use std::io::{Cursor, Write};
use zip::write::SimpleFileOptions;
use zip::{CompressionMethod, ZipWriter};

fn sample_graph() -> Value {
    json!({
        "nodes": [
            {"id": "n1", "kind": "issue", "label": "Y 轴 [0,0] 回归排查", "parent_id": null, "x": 10, "y": 20, "pinned": true, "dev_status": "investigating"},
            {"id": "n2", "kind": "fact", "label": "TryParse 失败置 0", "parent_id": "n1", "note": "TrendChartViewModel.cs:552", "dev_status": "pitfall"},
            {"id": "n3", "kind": "conclusion", "label": "回归引入于 e6f969e", "parent_id": "n1", "ai_review": "因果链完整，需补边界测试", "dev_status": "verified"},
            {"id": "n4", "kind": "action", "label": "还原失败保 -1 判断", "parent_id": "n3", "dev_status": "located"},
            {"id": "n5", "kind": "formula", "tag": "延迟推导", "icon": "👩🏽‍🔬", "label": "[P0] 尾延迟边界 <x & y>", "parent_id": "n2", "latex": "$$T_{p99} \\le \\tau$$"},
            {"id": "n6", "kind": "source", "label": "LiveCharts2 轴范围文档", "parent_id": "n2", "origin": "reference"},
            {"id": "c1", "kind": "option", "label": "未采纳候选方案", "parent_id": "n1", "stage": "candidate"},
            {"id": "g1", "kind": "ghost_question", "label": "待思考盲点", "parent_id": "n1"}
        ],
        "edges": [
            {"id": "e1", "from": "n1", "to": "n2", "relation": "原因", "edge_kind": "tree"},
            {"id": "e2", "from": "n1", "to": "n3", "relation": "推导", "edge_kind": "tree"},
            {"id": "e3", "from": "n3", "to": "n4", "relation": "落地", "edge_kind": "tree"},
            {"id": "e4", "from": "n2", "to": "n5", "relation": "公式", "edge_kind": "tree"},
            {"id": "e5", "from": "n2", "to": "n6", "relation": "参考", "edge_kind": "tree"},
            {"id": "er1", "from": "n6", "to": "n3", "relation": "佐证", "edge_kind": "reference_link"},
            {"id": "ec1", "from": "n1", "to": "c1", "relation": "候选", "edge_kind": "tree"}
        ]
    })
}

#[test]
fn filename_sanitization_blocks_slashes_and_control_chars() {
    let fname = sanitize_export_filename("a/b\\c:d*e?f\"g<h>i|j\nk\x07", ExportFormat::Json);
    assert!(!fname.contains('/'));
    assert!(!fname.contains('\\'));
    assert!(fname.ends_with(".pensieve-board.json"));
    assert_eq!(
        sanitize_export_filename("...", ExportFormat::Dossier),
        "pensieve-board.dossier.md"
    );
    assert_eq!(
        sanitize_export_filename("", ExportFormat::Mermaid),
        "思考画板.mmd"
    );
}

#[test]
fn roundtrip_native_json_and_candidate_filtering() {
    let graph = sample_graph();

    // Default include_candidates = false excludes candidate & ghost_question
    let opts_default = ExportOptions {
        board_id: Some("b-1"),
        mood: Some("专注"),
        energy: Some("高"),
        ..ExportOptions::new(ExportFormat::Json, "排查/报告", "正文内容", &graph)
    };
    let (bytes_no_cand, mime, fname) = export_board_payload(&opts_default).expect("export json");
    assert!(mime.starts_with("application/json"));
    assert!(!fname.contains('/'));
    let imp_no_cand = import_board_payload(
        Some(&fname),
        None,
        Some(std::str::from_utf8(&bytes_no_cand).expect("utf8")),
        None,
    )
    .expect("import json");
    let nodes_no_cand = imp_no_cand.graph["nodes"].as_array().expect("nodes");
    assert_eq!(nodes_no_cand.len(), 6);

    // Explicit include_candidates = true preserves candidate & ghost_question & origin
    let mut opts_with_cand = opts_default.clone();
    opts_with_cand.include_candidates = true;
    let (bytes_with_cand, _, _) = export_board_payload(&opts_with_cand).expect("export json all");
    let text = std::str::from_utf8(&bytes_with_cand).expect("utf8");
    assert_eq!(
        detect_import_format(Some(&fname), Some(text)).expect("detect"),
        ImportFormat::Json
    );
    let imp = import_board_payload(Some(&fname), None, Some(text), None).expect("import json all");
    assert_eq!(imp.title, "排查/报告");
    assert_eq!(imp.body, "正文内容");
    assert_eq!(imp.mood.as_deref(), Some("专注"));
    let nodes = imp.graph["nodes"].as_array().expect("nodes");
    assert_eq!(nodes.len(), 8);
    assert!(nodes
        .iter()
        .any(|n| n["id"] == "c1" && n["stage"] == "candidate"));
    assert!(nodes
        .iter()
        .any(|n| n["id"] == "n6" && n["origin"] == "reference"));
}

#[test]
fn roundtrip_md_xmind_canvas_opml_and_invariant_one() {
    let graph = sample_graph();

    for fmt in [
        ExportFormat::Md,
        ExportFormat::Xmind,
        ExportFormat::Canvas,
        ExportFormat::Opml,
    ] {
        let opts = ExportOptions::new(fmt, "多格式往返测试", "主体正文", &graph);
        let (bytes, _, fname) = export_board_payload(&opts).expect("export");
        let b64 = BASE64_STD.encode(&bytes);
        let imp = import_board_payload(Some(&fname), None, None, Some(&b64)).expect("import");
        let nodes = imp.graph["nodes"].as_array().expect("nodes");
        assert_eq!(
            nodes.len(),
            6,
            "format {fmt} should exclude candidate & ghost_question"
        );

        // Invariant 1: external structured imports force origin="node_input", stage="committed"
        for n in nodes {
            assert_eq!(
                n["origin"], "node_input",
                "format {fmt} violated origin invariant"
            );
            assert_eq!(
                n["stage"], "committed",
                "format {fmt} violated stage invariant"
            );
        }

        // Verify formula, AI review, bracketed title, custom tag, reference_link edge survive
        let formula_node = nodes
            .iter()
            .find(|n| n["label"] == "[P0] 尾延迟边界 <x & y>")
            .unwrap_or_else(|| panic!("format {fmt} lost bracketed formula node: {nodes:?}"));
        assert_eq!(formula_node["kind"], "formula");
        assert_eq!(formula_node["tag"], "延迟推导");
        assert_eq!(formula_node["latex"], "T_{p99} \\le \\tau");

        let conc_node = nodes
            .iter()
            .find(|n| n["label"] == "回归引入于 e6f969e")
            .expect("conclusion node");
        assert_eq!(
            conc_node["ai_review"].as_str(),
            Some("因果链完整，需补边界测试")
        );
        assert_eq!(conc_node["dev_status"].as_str(), Some("verified"));

        if fmt == ExportFormat::Canvas {
            assert!(nodes.iter().all(|n| n["pinned"] == true));
            assert!(nodes
                .iter()
                .all(|n| n.get("x").is_some() && n.get("y").is_some()));
        }

        let edges = imp.graph["edges"].as_array().expect("edges");
        assert!(
            edges.iter().any(|e| e["edge_kind"] == "reference_link"),
            "format {fmt} lost reference_link edge"
        );
    }
}

#[test]
fn export_dossier_mermaid_and_svg_themes() {
    let graph = sample_graph();

    let (dossier_bytes, _, dossier_name) = export_board_payload(&ExportOptions::new(
        ExportFormat::Dossier,
        "研究汇编",
        "快照",
        &graph,
    ))
    .expect("dossier");
    assert!(dossier_name.ends_with(".dossier.md"));
    let dossier_txt = std::str::from_utf8(&dossier_bytes).expect("utf8");
    assert!(dossier_txt.contains("Pensieve 研究与排障汇编"));
    assert!(dossier_txt.contains("T_{p99} \\le \\tau"));

    let mut mmd_opts = ExportOptions::new(ExportFormat::Mermaid, "流程图", "", &graph);
    mmd_opts.direction = MermaidDirection::Td;
    let (mmd_bytes, _, mmd_name) = export_board_payload(&mmd_opts).expect("mermaid");
    assert!(mmd_name.ends_with(".mmd"));
    let mmd_txt = std::str::from_utf8(&mmd_bytes).expect("utf8");
    assert!(mmd_txt.starts_with("flowchart TD\n"));
    assert!(mmd_txt.contains("&lt;x &amp; y&gt;"));
    assert!(mmd_txt.contains("-.->|\"佐证\"|"));
    assert!(!mmd_txt.contains("未采纳候选方案"));

    for theme in [
        SvgThemeMode::Adaptive,
        SvgThemeMode::Light,
        SvgThemeMode::Dark,
    ] {
        let mut svg_opts = ExportOptions::new(ExportFormat::Svg, "矢量图 <script>", "", &graph);
        svg_opts.svg_theme = theme;
        let (svg_bytes, svg_mime, svg_name) = export_board_payload(&svg_opts).expect("svg");
        assert!(svg_mime.starts_with("image/svg+xml"));
        assert!(svg_name.ends_with(".svg"));
        let svg_txt = std::str::from_utf8(&svg_bytes).expect("utf8");
        assert!(svg_txt.contains(&format!("data-ps-theme=\"{}\"", theme.as_str())));
        assert!(!svg_txt.contains("<script>"));
        assert!(svg_txt.contains("&lt;script&gt;"));
        assert!(!svg_txt.contains("未采纳候选方案"));
    }
}

#[test]
fn security_rejects_opml_doctype_and_entity_case_insensitively() {
    let xxe1 = "<?xml version=\"1.0\"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM \"file:///etc/passwd\">]><opml><body><outline text=\"a\"/></body></opml>";
    assert!(matches!(
        import_opml(xxe1, "t"),
        Err(ThinkingIoError::SecurityViolation(_))
    ));

    // Padding > 4096 bytes before <!dOcTyPe must still be caught!
    let padded = format!(
        "<?xml version=\"1.0\"?>{}<!dOcTyPe opml><opml><body><outline text=\"a\"/></body></opml>",
        " ".repeat(6000)
    );
    assert!(matches!(
        import_opml(&padded, "t"),
        Err(ThinkingIoError::SecurityViolation(_))
    ));

    let entity_only =
        "<opml><!-- <!EnTiTy boom '123'> --><body><outline text=\"a\"/></body></opml>";
    assert!(matches!(
        import_opml(entity_only, "t"),
        Err(ThinkingIoError::SecurityViolation(_))
    ));
}

#[test]
fn security_rejects_xmind_too_many_entries_and_deflate_bomb_via_read_take() {
    // 1) Too many entries (> MAX_ARCHIVE_ENTRIES = 64)
    let mut cursor = Cursor::new(Vec::new());
    {
        let mut zw = ZipWriter::new(&mut cursor);
        let opts = SimpleFileOptions::default().compression_method(CompressionMethod::Stored);
        zw.start_file("content.json", opts).expect("start");
        zw.write_all(b"[]").expect("write");
        for i in 0..(MAX_ARCHIVE_ENTRIES + 3) {
            zw.start_file(format!("extra_{i}.txt"), opts)
                .expect("start");
            zw.write_all(b"x").expect("write");
        }
        zw.finish().expect("finish");
    }
    let err =
        import_xmind_bytes(&cursor.into_inner(), "bomb").expect_err("must reject entry count");
    assert!(matches!(err, ThinkingIoError::SecurityViolation(_)));

    // 2) Deflate bomb: < 100 KiB compressed, > 32 MiB uncompressed!
    let mut bomb_cursor = Cursor::new(Vec::new());
    {
        let mut zw = ZipWriter::new(&mut bomb_cursor);
        let opts = SimpleFileOptions::default().compression_method(CompressionMethod::Deflated);
        zw.start_file("content.json", opts).expect("start");
        let chunk = vec![b' '; 1024 * 1024]; // 1 MiB spaces compresses to ~1 KiB
        for _ in 0..33 {
            zw.write_all(&chunk).expect("write");
        }
        zw.finish().expect("finish");
    }
    let bomb_bytes = bomb_cursor.into_inner();
    assert!(bomb_bytes.len() < 256 * 1024, "compressed bomb is tiny");
    let err2 =
        import_xmind_bytes(&bomb_bytes, "bomb").expect_err("must reject >32 MiB uncompressed");
    assert!(matches!(err2, ThinkingIoError::SecurityViolation(_)));

    // 3) Spoofed ZIP header uncompressed_size = 2 while deflate stream actually expands > 32 MiB!
    // Patch the 32-bit uncompressed size fields in local header and central directory to 2,
    // verifying Read::take catches it even if header lies!
    let mut spoofed = bomb_bytes.clone();
    let expected_real_size = (33u32 * 1024 * 1024).to_le_bytes();
    let fake_size = 2u32.to_le_bytes();
    let mut patched = 0usize;
    let mut idx = 0usize;
    while idx + 4 <= spoofed.len() {
        if spoofed[idx..idx + 4] == expected_real_size {
            spoofed[idx..idx + 4].copy_from_slice(&fake_size);
            patched += 1;
            idx += 4;
        } else {
            idx += 1;
        }
    }
    assert!(
        patched >= 2,
        "patched local + central directory uncompressed_size"
    );
    assert_eq!(MAX_ARCHIVE_UNCOMPRESSED_BYTES, 32 * 1024 * 1024);
    let err3 = import_xmind_bytes(&spoofed, "spoofed")
        .expect_err("Read::take must catch spoofed ZIP bomb");
    assert!(
        matches!(
            err3,
            ThinkingIoError::SecurityViolation(_) | ThinkingIoError::InvalidPayload(_)
        ),
        "unexpected error: {err3:?}"
    );
}

#[test]
fn markdown_import_caps_at_max_import_nodes() {
    let mut md = String::from("# Root\n");
    for i in 0..(MAX_IMPORT_NODES + 50) {
        md.push_str(&format!("- Node {i}\n"));
    }
    let imp = import_markdown(&md, "Many").expect("import md");
    let nodes = imp.graph["nodes"].as_array().expect("nodes");
    assert_eq!(nodes.len(), MAX_IMPORT_NODES);
}

#[test]
fn native_json_preserves_valid_origin_and_stage_and_defaults_invalid() {
    let payload = json!({
        "title": "原生不变量校验",
        "body": "存在正文时允许保留 body origin",
        "graph": {
            "nodes": [
                {"id": "n_body", "kind": "issue", "label": "正文节点", "origin": "body", "stage": "committed"},
                {"id": "n_ref", "kind": "source", "label": "文献节点", "origin": "reference", "stage": "committed"},
                {"id": "n_ai", "kind": "option", "label": "AI 发散候选", "origin": "ai_diverged", "stage": "candidate"},
                {"id": "n_bad", "kind": "fact", "label": "非法字段降级", "origin": "untrusted_origin", "stage": "untrusted_stage"}
            ],
            "edges": []
        }
    });
    let imp = import_board_payload(
        Some("board.pensieve-board.json"),
        None,
        Some(&payload.to_string()),
        None,
    )
    .expect("import native json");
    let nodes = imp.graph["nodes"].as_array().expect("nodes");
    let by_id = |id: &str| nodes.iter().find(|n| n["id"] == id).expect("node");
    assert_eq!(by_id("n_body")["origin"], "body");
    assert_eq!(by_id("n_ref")["origin"], "reference");
    assert_eq!(by_id("n_ai")["origin"], "ai_diverged");
    assert_eq!(by_id("n_ai")["stage"], "candidate");
    assert_eq!(by_id("n_bad")["origin"], "node_input");
    assert_eq!(by_id("n_bad")["stage"], "committed");
}

#[test]
fn three_node_parent_cycle_and_deep_markdown_never_stack_overflow() {
    let cyclic_graph = json!({
        "nodes": [
            {"id": "tail", "kind": "fact", "label": "非环下游子节点", "parent_id": "n3"},
            {"id": "n1", "kind": "issue", "label": "环节点一", "parent_id": "n3"},
            {"id": "n2", "kind": "fact", "label": "环节点二", "parent_id": "n1"},
            {"id": "n3", "kind": "conclusion", "label": "环节点三", "parent_id": "n2"}
        ],
        "edges": [
            {"id": "e1", "from": "n1", "to": "n2", "edge_kind": "tree"},
            {"id": "e2", "from": "n2", "to": "n3", "edge_kind": "tree"},
            {"id": "e3", "from": "n3", "to": "n1", "edge_kind": "tree"},
            {"id": "e4", "from": "n3", "to": "tail", "edge_kind": "tree"}
        ]
    });

    // Verify break_parent_cycles breaks n1 -> n2 -> n3 -> n1 without detaching non-cycle `tail`
    let mut raw_maps: Vec<serde_json::Map<String, Value>> = cyclic_graph["nodes"]
        .as_array()
        .expect("nodes")
        .iter()
        .filter_map(|v| v.as_object().cloned())
        .collect();
    break_parent_cycles(&mut raw_maps, true);
    let tail_after = raw_maps.iter().find(|m| m["id"] == "tail").expect("tail");
    assert_eq!(tail_after["parent_id"], "n3");
    let roots_after = raw_maps
        .iter()
        .filter(|m| m.get("parent_id").is_none_or(Value::is_null))
        .count();
    assert_eq!(roots_after, 1);

    // Export raw un-normalized 3-node cycle across md, dossier, xmind, opml, svg, canvas, json, mermaid
    for fmt in [
        ExportFormat::Md,
        ExportFormat::Dossier,
        ExportFormat::Xmind,
        ExportFormat::Opml,
        ExportFormat::Svg,
        ExportFormat::Canvas,
        ExportFormat::Json,
        ExportFormat::Mermaid,
    ] {
        for dir in [MermaidDirection::Td, MermaidDirection::Lr] {
            let mut opts = ExportOptions::new(fmt, "三节点环路导出", "正文", &cyclic_graph);
            opts.direction = dir;
            let (bytes, _, _) = export_board_payload(&opts)
                .unwrap_or_else(|e| panic!("export {fmt} ({dir:?}) failed on 3-node cycle: {e}"));
            assert!(!bytes.is_empty());
            if matches!(
                fmt,
                ExportFormat::Md | ExportFormat::Dossier | ExportFormat::Opml | ExportFormat::Svg
            ) {
                let txt = std::str::from_utf8(&bytes).expect("utf8");
                assert!(txt.contains("环节点一"), "{fmt} missing n1");
                assert!(txt.contains("环节点二"), "{fmt} missing n2");
                assert!(txt.contains("环节点三"), "{fmt} missing n3");
            }
        }
    }

    // Deeply nested Markdown list (> MAX_TREE_WALK_DEPTH = 128 levels) caps stack depth safely
    let mut deep_md = String::from("# Deep Root\n");
    for depth in 0..(MAX_TREE_WALK_DEPTH * 2) {
        deep_md.push_str(&format!("{}- Level {depth}\n", "  ".repeat(depth)));
    }
    let imp = import_markdown(&deep_md, "Deep").expect("deep md import");
    let parent_by_id: std::collections::HashMap<&str, Option<&str>> = imp.graph["nodes"]
        .as_array()
        .expect("nodes")
        .iter()
        .map(|n| (n["id"].as_str().expect("id"), n["parent_id"].as_str()))
        .collect();
    for &start_id in parent_by_id.keys() {
        let mut hops = 0usize;
        let mut cur = parent_by_id.get(start_id).copied().flatten();
        while let Some(pid) = cur {
            hops += 1;
            assert!(
                hops < MAX_TREE_WALK_DEPTH,
                "markdown depth exceeded MAX_TREE_WALK_DEPTH: {hops}"
            );
            cur = parent_by_id.get(pid).copied().flatten();
        }
    }
}

#[test]
fn extreme_coordinates_do_not_overflow_canvas_or_explode_svg_dimensions() {
    let extreme_graph = json!({
        "nodes": [
            {"id": "root", "kind": "issue", "label": "父节点居中求平均", "parent_id": null},
            {"id": "c1", "kind": "fact", "label": "极大正坐标一", "parent_id": "root", "x": 1e300, "y": -1e300, "pinned": true},
            {"id": "c2", "kind": "fact", "label": "极大正坐标二", "parent_id": "root", "x": 1e300, "y": 1e300, "pinned": true},
            {"id": "c3", "kind": "conclusion", "label": "极大负坐标", "parent_id": "root", "x": -1e300, "y": 1e300, "pinned": true}
        ],
        "edges": [
            {"id": "e1", "from": "root", "to": "c1", "edge_kind": "tree"},
            {"id": "e2", "from": "root", "to": "c2", "edge_kind": "tree"},
            {"id": "e3", "from": "root", "to": "c3", "edge_kind": "tree"}
        ]
    });

    // Canvas export uses compute_fallback_positions (`sum_x` in i128 + clamped coords)
    let (canvas_bytes, _, _) = export_board_payload(&ExportOptions::new(
        ExportFormat::Canvas,
        "极端坐标",
        "",
        &extreme_graph,
    ))
    .expect("canvas export must not overflow");
    let canvas_val: Value = serde_json::from_slice(&canvas_bytes).expect("canvas json");
    for n in canvas_val["nodes"].as_array().expect("canvas nodes") {
        let xv = n["x"].as_f64().expect("x");
        let yv = n["y"].as_f64().expect("y");
        assert!(xv.abs() <= MAX_ABS_COORD);
        assert!(yv.abs() <= MAX_ABS_COORD);
    }

    // SVG export (both vertical and horizontal) clamps canvas width & height to 1..=65_535
    for horizontal in [false, true] {
        let (svg, width, height) = render_board_svg(
            "极端坐标 SVG",
            &extreme_graph,
            false,
            horizontal,
            SvgThemeMode::Adaptive,
            None,
        );
        assert!(
            (1..=65_535).contains(&width),
            "SVG width out of range: {width}"
        );
        assert!(
            (1..=65_535).contains(&height),
            "SVG height out of range: {height}"
        );
        assert!(svg.contains(&format!("width=\"{width}\" height=\"{height}\"")));
    }
}

#[test]
fn streaming_opml_caps_outlines_at_max_import_nodes_and_guards_depth_and_attrs() {
    let mut xml = String::from(
        "<?xml version=\"1.0\" encoding=\"utf-8\"?><opml version=\"2.0\"><head><title>大纲上限</title></head><body>",
    );
    for i in 0..3000 {
        if i % 5 == 0 {
            xml.push_str(&format!(
                "<outline text=\"Parent {i}\"><outline text=\"Child {i}\" /></outline>"
            ));
        } else {
            xml.push_str(&format!("<outline text=\"Leaf {i}\" />"));
        }
    }
    xml.push_str("</body></opml>");

    let imported = import_opml(&xml, "Fallback").expect("streaming opml cap");
    let nodes = imported.graph["nodes"].as_array().expect("nodes");
    assert_eq!(nodes.len(), MAX_IMPORT_NODES);
    assert!(!imported.warnings.is_empty());

    // Excess nesting (> MAX_TREE_WALK_DEPTH = 128) must be rejected during streaming
    let mut deep_xml = String::from("<opml><body>");
    for _ in 0..MAX_TREE_WALK_DEPTH {
        deep_xml.push_str("<outline text=\"d\">");
    }
    deep_xml.push_str("<outline text=\"overflow\" />");
    for _ in 0..MAX_TREE_WALK_DEPTH {
        deep_xml.push_str("</outline>");
    }
    deep_xml.push_str("</body></opml>");
    assert!(matches!(
        import_opml(&deep_xml, "Deep"),
        Err(ThinkingIoError::SecurityViolation(_))
    ));

    // Excess attribute count per tag (> 32) must be rejected during streaming
    let mut many_attrs = String::from("<opml><body><outline text=\"ok\"");
    for i in 0..40 {
        many_attrs.push_str(&format!(" a{i}=\"1\""));
    }
    many_attrs.push_str(" /></body></opml>");
    assert!(matches!(
        import_opml(&many_attrs, "Attrs"),
        Err(ThinkingIoError::SecurityViolation(_))
    ));
}

#[test]
fn import_and_export_hardening_bom_diary_evidence_duplicate_xmind_xml_and_windows_names() {
    // 1) UTF-8 BOM on content_text +diary_body evidence verification
    let raw_json = json!({
        "title": "证据校验",
        "body": "真实正文🙂锚点切片",
        "graph": {
            "nodes": [
                {
                    "id": "valid_ev",
                    "kind": "fact",
                    "label": "合法证据",
                    "origin": "body",
                    "evidence": {"start": 4, "end": 7, "quote": "🙂锚点", "source_type": "diary_body"}
                },
                {
                    "id": "forged_ev",
                    "kind": "fact",
                    "label": "伪造证据",
                    "origin": "body",
                    "evidence": {"start": 0, "end": 4, "quote": "篡改内容", "source_type": "diary_body"}
                }
            ],
            "edges": []
        }
    });
    let bom_text = format!("\u{feff}{raw_json}");
    let imp = import_board_payload(None, None, Some(&bom_text), None)
        .expect("BOM-prefixed extensionless JSON must sniff and parse");
    assert_eq!(imp.source_format, ImportFormat::Json);
    let nodes = imp.graph["nodes"].as_array().expect("nodes");
    let valid_node = nodes.iter().find(|n| n["id"] == "valid_ev").expect("valid");
    let forged_node = nodes
        .iter()
        .find(|n| n["id"] == "forged_ev")
        .expect("forged");
    assert_eq!(valid_node["evidence"]["quote"], "🙂锚点");
    assert!(
        forged_node.get("evidence").is_none(),
        "forged diary_body evidence must be dropped"
    );
    let direct_imp = import_native_json(&raw_json.to_string(), "t").expect("direct json");
    let direct_forged = direct_imp.graph["nodes"]
        .as_array()
        .expect("nodes")
        .iter()
        .find(|n| n["id"] == "forged_ev")
        .expect("forged");
    assert!(direct_forged.get("evidence").is_none());

    // 2) Duplicate content.json in XMind archive must be rejected
    let mut dup_cursor = Cursor::new(Vec::new());
    {
        let mut zw = ZipWriter::new(&mut dup_cursor);
        let opts = SimpleFileOptions::default().compression_method(CompressionMethod::Stored);
        zw.start_file("content.json", opts).expect("start 1");
        zw.write_all(
            b"[{\"id\":\"s1\",\"title\":\"A\",\"rootTopic\":{\"id\":\"r1\",\"title\":\"First\"}}]",
        )
        .expect("write 1");
        zw.start_file("./content.json", opts).expect("start 2");
        zw.write_all(
            b"[{\"id\":\"s2\",\"title\":\"B\",\"rootTopic\":{\"id\":\"r2\",\"title\":\"Second\"}}]",
        )
        .expect("write 2");
        zw.finish().expect("finish");
    }
    assert!(matches!(
        import_xmind_bytes(&dup_cursor.into_inner(), "dup"),
        Err(ThinkingIoError::SecurityViolation(_))
    ));

    // 3) XML 1.0 illegal control characters stripped in escape_xml / escape_xml_attr
    let dirty = "A\x00B\x07C\x0bD\x0cE\x1fF\tG\nH";
    assert_eq!(escape_xml(dirty), "ABCDEF\tG\nH");
    assert_eq!(escape_xml_attr(dirty), "ABCDEF&#9;G&#10;H");

    // 4) Windows reserved device basenames prefixed with `_`
    for reserved in [
        "CON", "con", "PRN", "aux", "NUL", "COM1", "com9", "LPT1", "lpt9", "CON.v1",
    ] {
        let sanitized = sanitize_export_filename(reserved, ExportFormat::Md);
        assert!(
            sanitized.starts_with('_'),
            "reserved name {reserved} was not prefixed: {sanitized}"
        );
    }
    assert_eq!(
        sanitize_export_filename("Context", ExportFormat::Md),
        "Context.md"
    );
}

#[test]
fn svg_math_2d_layout_renders_fractions_radicals_limits_matrices_and_caps_depth() {
    use crate::svg_math::{
        layout_math_ast, plan_svg_math_block, render_svg_math_block, split_top_level_latex_lines,
        TexParser, MAX_TEX_DEPTH,
    };

    // 1) Quadratic formula: fraction <line>, radical <path>, ± and − operators
    let quad_plan = plan_svg_math_block(r"\frac{-b \pm \sqrt{b^2-4ac}}{2a}", 236.0, 12.2)
        .expect("quadratic plan");
    let quad_svg = render_svg_math_block(&quad_plan, 12.0, 20.0, "#115e59");
    assert!(quad_svg.contains("class=\"ps-math\""));
    assert!(quad_svg.contains("<g class=\"math-expr\">"));
    assert!(quad_svg.contains("<line "));
    assert!(quad_svg.contains("<path "));
    assert!(quad_svg.contains("±"));
    assert!(quad_svg.contains("−"));

    // 2) Display-mode summation stacks limits above and below ∑
    let sum_ast = TexParser::new(r"\sum_{k=1}^{n} k^2").parse();
    let sum_disp = layout_math_ast(&sum_ast, 12.2, true);
    let sum_inline = layout_math_ast(&sum_ast, 12.2, false);
    assert!(
        sum_disp.ascent > sum_inline.ascent && sum_disp.descent > sum_inline.descent,
        "display limits should stack taller than inline limits"
    );

    // 3) Matrix & array environments position multiple cells across rows/columns
    let mat_plan =
        plan_svg_math_block(r"\begin{pmatrix} 1 & 2 \\ 3 & 4 \end{pmatrix}", 236.0, 12.2)
            .expect("matrix plan");
    let mat_svg = render_svg_math_block(&mat_plan, 0.0, 0.0, "#115e59");
    assert!(mat_svg.contains(">1</text>"));
    assert!(mat_svg.contains(">2</text>"));
    assert!(mat_svg.contains(">3</text>"));
    assert!(mat_svg.contains(">4</text>"));

    let arr_plan = plan_svg_math_block(
        r"\begin{array}{cc} \mathbf{A} & \mathbb{R} \\ \mathcal{L} & \hat{y} \end{array}",
        236.0,
        12.2,
    )
    .expect("array plan");
    let arr_svg = render_svg_math_block(&arr_plan, 0.0, 0.0, "#115e59");
    assert!(arr_svg.contains("ℝ"));
    assert!(arr_svg.contains("𝒜") || arr_svg.contains("ℒ"));
    assert!(!arr_svg.contains(">cc<"));

    // 4) Top-level line splitter preserves \\ inside \begin{...}...\end{...}
    let lines =
        split_top_level_latex_lines("a = 1 \\\\ \\begin{bmatrix} x & y \\\\ z & w \\end{bmatrix}");
    assert_eq!(lines.len(), 2);

    // 5) 150-deep nested braces (> MAX_TEX_DEPTH = 64) and >2048 tokens fall back safely
    assert_eq!(MAX_TEX_DEPTH, 64);
    let deep = format!("{}x{}", "{".repeat(150), "}".repeat(150));
    let mut deep_parser = TexParser::new(&deep);
    let _deep_ast = deep_parser.parse();
    assert!(deep_parser.limit_exceeded());

    let many_tokens = "x + ".repeat(1200);
    let mut token_parser = TexParser::new(&many_tokens);
    let _tok_ast = token_parser.parse();
    assert!(token_parser.limit_exceeded());

    // 6) Full board SVG escapes quotes/newlines/< in data-latex & aria-label via escape_xml_attr
    let math_graph = json!({
        "nodes": [
            {
                "id": "f1",
                "kind": "formula",
                "label": "二次求根与特殊属性转义",
                "latex": "\\frac{-b \\pm \\sqrt{b^2-4ac}}{2a} < \"x\"",
                "parent_id": null
            },
            {
                "id": "f_deep",
                "kind": "fact",
                "label": "超深花括号降级安全卡片",
                "latex": deep,
                "parent_id": "f1"
            }
        ],
        "edges": [{"id": "e1", "from": "f1", "to": "f_deep", "edge_kind": "tree"}]
    });
    let (board_svg, _, _) = render_board_svg(
        "数学矢量排版",
        &math_graph,
        false,
        false,
        SvgThemeMode::Light,
        None,
    );
    assert!(board_svg.contains("<g class=\"math-expr\">"));
    assert!(board_svg.contains("&lt; &quot;x&quot;"));
}
