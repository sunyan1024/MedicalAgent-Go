import argparse
from collections import Counter
import json
from pathlib import Path
import statistics


def read(path):
    return json.loads(path.read_text())


def markdown_cell(text):
    return str(text).replace("|", "｜").replace("\n", " ")


def fmt(value, digits=2):
    return "—" if value is None else f"{value:.{digits}f}"


def avg(values):
    return statistics.mean(values) if values else None


def mid(values):
    return statistics.median(values) if values else None


def case_scores(row):
    if row["outcome"] == "unjudged":
        return {}
    result = {}
    for group in ("ordinary", "rag"):
        score_cards = [
            review["result"]["a" if review["a_group"] == group else "b"]
            for review in row["reviews"]
        ]
        result[group] = {
            key: avg([card[key] for card in score_cards])
            for key in ("correctness", "completeness")
        }
    return result


def succeeded(row, arm):
    return row.get(arm) is not None and not row[arm].get("error")


def token_total(row, group):
    usage = (row.get(group) or {}).get("usage")
    return None if usage is None else usage.get("total_tokens")


def checked_outcome(reviews):
    winners = []
    for review in reviews:
        if not review.get("result"):
            continue
        label = review["result"]["winner"]
        winners.append("tie" if label == "tie" else review[label.lower() + "_group"])
    if len(winners) != 2:
        return "unjudged"
    return winners[0] if winners[0] == winners[1] else "disagreement"


def report(out):
    metadata = read(out / "metadata.json")
    index_path = out / "indexes.json"
    status_path = out / "status.json"
    status = read(status_path) if status_path.exists() else {"completed": False}
    indexes = read(index_path) if index_path.exists() else []
    rows = []
    for case in metadata["selected_cases"]:
        path = out / (case["id"] + ".json")
        if not path.exists():
            rows.append({"case": case, "outcome": "unjudged", "pending": True})
            continue
        row = read(path)
        assert row["case"] == case
        assert row["outcome"] == checked_outcome(row.get("reviews", []))
        if len(row.get("reviews", [])) == 2:
            a, b = row["reviews"]
            assert a["a_group"] == b["b_group"] and a["b_group"] == b["a_group"]
        row["scores"] = case_scores(row)
        rows.append(row)
    outcomes = Counter(row["outcome"] for row in rows)
    valid = [row for row in rows if row["outcome"] != "unjudged"]
    paired = [row for row in rows if succeeded(row, "ordinary") and succeeded(row, "rag")]
    retrieval = [row for row in rows if row.get("retrieval") is not None]
    valid_reviews = sum(bool(rev.get("result")) for row in rows for rev in row.get("reviews", []))
    hits = sum(row["retrieval"]["hit_at_5"] for row in retrieval)
    first_hits = sum(row["retrieval"].get("expected_rank") == 1 for row in retrieval)
    fallbacks = sum(row["retrieval"]["fallback"] for row in retrieval)
    empty = sum(not row["retrieval"]["excerpts"] for row in retrieval)
    degraded_rerank = [
        row["case"]["id"] for row in retrieval
        if any("rerank failed" in event for event in row["retrieval"]["attempts"][-1].get("events", []))
    ]
    stats = {
        "scheduled": len(rows), "blocked": sum(bool(row.get("blocked")) for row in rows),
        "pending": sum(bool(row.get("pending")) for row in rows), "paired_answers": len(paired),
        "valid_reviews": valid_reviews, "valid_pairs": len(valid), "outcomes": dict(outcomes),
        "retrieval_cases": len(retrieval), "hits_at_1": first_hits, "hits_at_5": hits, "fallbacks": fallbacks,
        "empty_retrievals": empty, "rerank_fallback_cases": degraded_rerank,
    }
    sources = list(dict.fromkeys(row["case"]["expected_sources"][0] for row in rows))
    reused_ids = set(metadata.get("reused_case_ids", []))
    lines = [
        "# 医学指南 RAG 对照测评",
        "",
        f"题集覆盖 {len(sources)} 份指南。已完成 {len(paired)}/{len(rows)} 对回答，"
        f"取得 {valid_reviews}/{2 * len(rows)} 条有效裁判结果。",
        f"在 {len(valid)} 道双次评审均有效的题中，"
        f"RAG 胜 {outcomes['rag']} 题，平 {outcomes['tie']} 题，普通聊天胜 {outcomes['ordinary']} 题，"
        f"裁判分歧 {outcomes['disagreement']} 题。",
        "",
        f"两组使用 `{metadata['answer_model']}`，思考模式{'开启' if metadata['answer_thinking'] else '关闭'}。"
        f"改写使用 `{metadata['rewrite_model']}`，裁判使用 `{metadata['judge_model']}`。"
        "生成顺序逐题交替，裁判交换 A/B。逐题分数是两次盲评对同一回答的平均。",
        f"RAG 使用企业知识库现有的 {len(indexes)} 份文档，题目覆盖其中 12 份。",
        "",
        "## 质量与耗时",
        "",
        "| 指标 | 普通聊天 | RAG | RAG 减普通聊天 | 样本数 |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    if reused_ids:
        if not status.get("completed") and not status.get("error"):
            lines.insert(2, "**测评仍在运行。以下指标基于当前已写入的结果。**\n")
        lines[4:4] = [
            f"合并上一轮 {len(reused_ids)} 题，其余 {len(rows)-len(reused_ids)} 题为本轮实跑。"
            "合并前已核对题集哈希、参考答案、记录的模型设置及 Redis 索引清单。",
            "",
        ]
    for key, label in (("correctness", "正确性均分 / 5"), ("completeness", "完整性均分 / 5")):
        ordinary = [row["scores"]["ordinary"][key] for row in valid]
        rag = [row["scores"]["rag"][key] for row in valid]
        delta = avg([r - o for o, r in zip(ordinary, rag)])
        stats[key] = {"ordinary": avg(ordinary), "rag": avg(rag), "delta": delta, "n": len(valid)}
        lines.append(f"| {label} | {fmt(avg(ordinary))} | {fmt(avg(rag))} | {fmt(delta)} | {len(valid)} |")
    ordinary = [row["ordinary"]["duration_ms"] for row in paired]
    rag_gen = [row["rag"]["duration_ms"] for row in paired]
    rag_total = [row["rag"]["duration_ms"] + row["retrieval"]["duration_ms"] for row in paired]
    for label, timings, key, statistic in (
        ("回答耗时均值（秒，含 RAG 准备）", rag_total, "answer_seconds_mean", avg),
        ("回答耗时中位数（秒，含 RAG 准备）", rag_total, "answer_seconds_median", mid),
        ("纯生成耗时均值（秒）", rag_gen, "generate_seconds_mean", avg),
    ):
        left = statistic([v / 1000 for v in ordinary])
        right = statistic([v / 1000 for v in timings])
        delta = right - left if left is not None and right is not None else None
        stats[key] = {"ordinary": left, "rag": right, "delta": delta, "n": len(paired)}
        lines.append(f"| {label} | {fmt(left)} | {fmt(right)} | {fmt(delta)} | {len(paired)} |")
    comparable_usage = [row for row in paired if all(token_total(row, a) is not None for a in ("ordinary", "rag"))]
    o_tokens = avg([token_total(row, "ordinary") for row in comparable_usage])
    r_tokens = avg([token_total(row, "rag") for row in comparable_usage])
    delta = (r_tokens - o_tokens) if r_tokens is not None else None
    stats["avg_generation_tokens"] = {
        "ordinary": o_tokens, "rag": r_tokens, "delta": delta, "n": len(comparable_usage),
    }
    lines.append(f"| 每题生成调用 Token 均值（输入 + 输出） | {fmt(o_tokens, 1)} | {fmt(r_tokens, 1)} | {fmt(delta, 1)} | {len(comparable_usage)} |")
    for key, label in (
        ("prompt_tokens", "每题输入 Token 均值"),
        ("completion_tokens", "每题输出 Token 均值（含思考）"),
    ):
        by_arm = {
            arm: [row[arm]["usage"].get(key) for row in comparable_usage]
            for arm in ("ordinary", "rag")
        }
        paired_tokens = [
            (o, r) for o, r in zip(by_arm["ordinary"], by_arm["rag"])
            if o is not None and r is not None
        ]
        left = avg([o for o, _ in paired_tokens])
        right = avg([r for _, r in paired_tokens])
        delta = right - left if right is not None else None
        stats[key] = {"ordinary": left, "rag": right, "delta": delta, "n": len(paired_tokens)}
        lines.append(f"| {label} | {fmt(left, 1)} | {fmt(right, 1)} | {fmt(delta, 1)} | {len(paired_tokens)} |")
    usage_judge = [
        rev["call"]["usage"]["total_tokens"] for row in rows for rev in row.get("reviews", [])
        if rev["call"].get("usage") and rev["call"]["usage"].get("total_tokens") is not None
    ]
    stats["judge_usage"] = {"reported_calls": len(usage_judge), "total_tokens": sum(usage_judge) if usage_judge else None}
    stats["retrieval_prepare_seconds_mean"] = avg(
        [row["retrieval"]["duration_ms"] / 1000 for row in retrieval]
    )
    if usage_judge:
        lines.extend(["", f"裁判共有 {len(usage_judge)} 次返回用量，合计 {sum(usage_judge):,} Token。"])
    lines.extend([
        "",
        f"预期指南 `Hit@1` 为 **{first_hits}/{len(retrieval)}**，`Hit@5` 为 **{hits}/{len(retrieval)}**，"
        f"其中工作流回退 {fallbacks} 题，空检索 {empty} 题。命中指前五个片段中至少一个来自预期指南。"
        f"另有 {len(degraded_rerank)} 题的重排失败并回退到召回排序。"
        "检索失败计入已尝试题，预检阻塞题单独计数。",
        "耗时累计各阶段请求的实际执行时间。耗时表排除 60 秒限流等待及裁判。"
        "生成 Token 使用模型返回值，缺失值保留为空。"
        "Token 表使用两组均返回用量的同一批题，统计范围为回答生成。查询改写、向量化和重排调用另计。",
        "",
        "## 逐题结果",
        "",
        "| 题号 | 预期指南 | 命中排名 | 普通聊天 正确性 / 完整性 | RAG 正确性 / 完整性 | 裁判结论 | 普通聊天 / RAG 生成调用 Token |",
        "| --- | --- | ---: | --- | --- | --- | --- |",
    ])
    labels = {"ordinary": "普通聊天胜", "rag": "RAG 胜", "tie": "平局", "disagreement": "裁判分歧", "unjudged": "评审未完成"}
    for row in rows:
        case = row["case"]
        score_cells = []
        for arm in ("ordinary", "rag"):
            score = row.get("scores", {}).get(arm, {})
            score_cells.append(f"{fmt(score.get('correctness'), 1)} / {fmt(score.get('completeness'), 1)}")
        label = "索引阻塞" if row.get("blocked") else "待运行" if row.get("pending") else labels[row["outcome"]]
        lines.append(
            f"| {case['id']} | {markdown_cell(case['expected_sources'][0])} | "
            f"{(row.get('retrieval') or {}).get('expected_rank', '—')} | "
            f"{score_cells[0]} | {score_cells[1]} | {label} | "
            f"{fmt(token_total(row, 'ordinary'), 0)} / {fmt(token_total(row, 'rag'), 0)} |"
        )
    def summary_rows(subset):
        judged = [row for row in subset if row["outcome"] != "unjudged"]
        attempted = [r["retrieval"] for r in subset if r.get("retrieval")]
        counts = Counter(row["outcome"] for row in judged)
        return {
            "total": len(subset),
            "judged": len(judged),
            "hits_at_5": sum(r["hit_at_5"] for r in attempted),
            "retrieval_attempts": len(attempted),
            "rag_wins": counts["rag"],
            "ordinary_wins": counts["ordinary"],
            "ties": counts["tie"],
            "disagreements": counts["disagreement"],
            "correctness_delta": avg([
                r["scores"]["rag"]["correctness"] - r["scores"]["ordinary"]["correctness"]
                for r in judged
            ]),
        }

    by_source = {source: summary_rows([
        r for r in rows if r["case"]["expected_sources"][0] == source
    ]) for source in sources}
    stats["by_source"] = by_source
    if reused_ids:
        stats["batches"] = {
            "previous": summary_rows([r for r in rows if r["case"]["id"] in reused_ids]),
            "new": summary_rows([r for r in rows if r["case"]["id"] not in reused_ids]),
        }
    lines.extend([
        "", "## 分指南结果", "",
        "| 指南 | 已完成双评 / 题数 | Hit@5 | RAG 胜 / 平 / 负 / 分歧 | 正确性分差 |",
        "| --- | ---: | ---: | ---: | ---: |",
    ])
    for source, item in by_source.items():
        lines.append(
            f"| {markdown_cell(source)} | {item['judged']}/{item['total']} | "
            f"{item['hits_at_5']}/{item['retrieval_attempts']} | "
            f"{item['rag_wins']} / {item['ties']} / {item['ordinary_wins']} / {item['disagreements']} | "
            f"{fmt(item['correctness_delta'])} |"
        )

    lines.extend(["", "## 裁判理由与运行缺口", ""])
    if out.name == "run-20261201-v2":
        lines.extend(["预检已复用生产流程，为原有向量切片补建缺失的 Redis 中文关键词索引。", ""])
    for row in rows:
        lines.append(f"### {row['case']['id']}")
        lines.append("")
        for n, review in enumerate(row.get("reviews", []), start=1):
            value = review.get("result")
            if value:
                labels_ab = {"ordinary": "普通聊天", "rag": "RAG"}
                mapping = f"A 为{labels_ab[review['a_group']]}，B 为{labels_ab[review['b_group']]}"
                reason = markdown_cell(value["reason"]).strip()
                lines.append(f"- 第 {n} 次评审（{mapping}）{reason}")
            else:
                lines.append(f"- 第 {n} 次评审失败。{markdown_cell(review['call'].get('error', '未知错误'))}")
        if row.get("blocked"):
            lines.append("- 预检时预期指南或索引不可用。")
        if row.get("pending"):
            lines.append("- 未生成测评记录。")
        for arm, label in (("ordinary", "普通聊天"), ("rag", "RAG"), ("retrieval", "检索")):
            call = row.get(arm) or {}
            if call.get("error"):
                lines.append(f"- {label}阶段失败。{markdown_cell(call['error'])}")
            if call.get("fallback"):
                lines.append(f"- RAG 回退到原问题。原因 `{call.get('fallback_reason', '')}`。")
            for n, attempt in enumerate(call.get("attempts") or [], start=1):
                events = [e for e in attempt.get("events") or [] if " fallback=" in e or " retriever failed" in e]
                if events:
                    lines.append(f"- {label}第 {n} 次尝试出现 {len(events)} 条回退或检索错误事件，见逐题记录。")
        lines.append("")
    n_evidence = len([row for row in rows if row.get("retrieval")])
    if not n_evidence:
        lines.extend(["本次未取得真实检索和配对结果，无法估计 RAG 增益。", ""])
    if status.get("error"):
        lines.extend([f"运行停止。{markdown_cell(status['error'])}", ""])
    lines.extend([
        "本报告的分数依据题集参考答案和指定指南版本，仅覆盖本次抽取的题及固定的一次生成。",
        f"题集 SHA-256 为 `{metadata['dataset_sha256']}`。",
        "",
    ])
    data = {
        "metadata": metadata,
        "indexes": indexes,
        "status": status,
        "metrics": stats,
        "cases": rows,
    }
    (out / "results.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    (out / "报告.md").write_text("\n".join(lines))
    print(json.dumps(stats, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    report(parser.parse_args().output)
