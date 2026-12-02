#!/usr/bin/env python3
"""Aggregate checkpoint files from the paired medical guideline benchmark."""

import argparse
import csv
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean

ARMS = ("ordinary", "rag")
STAGES = {
    "ordinary": "普通问答生成",
    "preparation": "RAG 检索准备",
    "rewrite": "查询改写",
    "embedding": "向量化",
    "rerank": "重排",
    "rag": "RAG 回答生成",
    "rag_total": "RAG 总回答",
    "blind": "回答盲评",
    "evidence": "证据评审",
}


def read(path, default=None):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def write(path, content):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(content, encoding="utf-8")
    temporary.replace(path)


def avg(values):
    return mean(values) if values else None


def rate(numerator, denominator):
    return numerator / denominator if denominator else None


def latency(values):
    values = sorted(values)
    n = len(values)
    return {
        "n": n,
        "mean_ms": avg(values),
        "p50_ms": values[math.ceil(n * 0.50) - 1] if n else None,
        "p95_ms": values[math.ceil(n * 0.95) - 1] if n else None,
    }


def ok(value):
    return bool(value) and not value.get("error")


def mapped_winner(review):
    winner = review["result"]["winner"]
    return review[f"{winner.lower()}_group"] if winner in ("A", "B") else "tie"


def double_review(row):
    reviews = row.get("reviews", [])
    if len(reviews) != 2:
        return "unjudged"
    first, second = reviews
    if (first["a_group"], first["b_group"]) != (second["b_group"], second["a_group"]):
        raise ValueError(f"{row['case']['id']} has inconsistent A/B order")
    if not all(review.get("result") for review in reviews):
        return "unjudged"
    a, b = map(mapped_winner, reviews)
    return a if a == b else "disagreement"


def case_scores(row):
    scores = {arm: defaultdict(list) for arm in ARMS}
    for review in row["reviews"]:
        for position in ("a", "b"):
            arm = review[f"{position}_group"]
            for criterion, score in review["result"][position].items():
                scores[arm][criterion].append(score)
    return {arm: {key: avg(vals) for key, vals in metrics.items()} for arm, metrics in scores.items()}


def evidence_metrics(row):
    retrieval = row.get("retrieval") or {}
    excerpts = retrieval.get("excerpts", [])
    empty = ok(retrieval) and not excerpts and row["case"]["expected_answer"].strip()
    metrics = {
        "coverage": 0.0 if empty else None, "reference_points": None, "covered_points": None,
        "effective_excerpts": None, "excerpt_count": len(excerpts), "excerpt_precision": None,
        "supported": None, "contradicted": None, "insufficient": None,
        "faithfulness": None, "invalid_citations": None, "citations": None,
    }
    evidence = (row.get("evidence") or {}).get("result")
    if not evidence:
        return metrics

    by_id = defaultdict(list)
    for excerpt in excerpts:
        by_id[excerpt["id"]].append(excerpt["content"])
    citations = 0
    invalid = 0

    def verified_ids(refs):
        nonlocal citations, invalid
        matched = set()
        for ref in refs:
            citations += 1
            key, quote = ref["id"], ref["quote"]
            valid = bool(key and quote.strip()) and any(quote in text for text in by_id[key])
            if valid != ref["valid"]:
                raise ValueError(f"{row['case']['id']} has inconsistent citation validation")
            if valid:
                matched.add(key)
            else:
                invalid += 1
        return matched

    points = evidence["reference_points"]
    support = [verified_ids(point["citations"]) for point in points]
    supported_excerpts = set().union(*support)
    covered = sum(bool(ids) for ids in support)
    effective = sum(excerpt["id"] in supported_excerpts for excerpt in excerpts)
    claim_counts = Counter()
    for claim in evidence["answer_claims"]:
        citations_match = verified_ids(claim["citations"])
        claim_counts[claim["status"] if citations_match else "insufficient"] += 1
    metrics.update(
        coverage=rate(covered, len(points)), reference_points=len(points), covered_points=covered,
        effective_excerpts=effective, excerpt_precision=rate(effective, len(excerpts)),
        faithfulness=rate(claim_counts["supported"], len(evidence["answer_claims"])),
        invalid_citations=invalid, citations=citations,
    )
    metrics.update({key: claim_counts[key] for key in ("supported", "contradicted", "insufficient")})
    return metrics


def usage_stats(rows):
    all_calls = defaultdict(list)

    def add(stage, value):
        if not value:
            return
        for i, attempt in enumerate(value["attempts"]):
            calls = attempt.get("calls") or []
            if stage == "preparation":
                for call in calls:
                    phase = "rewrite" if call["stage"] == "chat" else call["stage"]
                    all_calls[phase].append(call.get("usage"))
            else:
                chat = [call.get("usage") for call in calls if call["stage"] == "chat"]
                if not chat:
                    chat = [value.get("usage") if i == len(value["attempts"]) - 1 else None]
                all_calls[stage].extend(chat)

    for row in rows:
        for stage in ARMS:
            add(stage, row.get(stage))
        add("preparation", row.get("retrieval"))
        for review in row.get("reviews", []):
            add("blind", review["call"])
        add("evidence", (row.get("evidence") or {}).get("call"))

    output = {}
    for stage in ("ordinary", "rewrite", "embedding", "rerank", "rag", "blind", "evidence"):
        calls = all_calls[stage]
        reported = [u for u in calls if u and u.get("total_tokens") is not None]
        totals = {
            key: sum(values) if (values := [u[key] for u in reported if key in u]) else None
            for key in ("total_tokens", "prompt_tokens", "completion_tokens")
        }
        output[stage] = {"calls": len(calls), "reported": len(reported), "unknown": len(calls) - len(reported), **totals}
    return output


def ranking(retrieved):
    count = len(retrieved)
    return {
        "retrieval_n": count,
        "hit_at_1": rate(sum(r.get("expected_rank") == 1 for r in retrieved), count),
        "hit_at_5": rate(sum(r["hit_at_5"] for r in retrieved), count),
        "mrr_at_5": avg([1 / r["expected_rank"] if r["hit_at_5"] else 0 for r in retrieved]),
        "empty": sum(not r["excerpts"] for r in retrieved),
        "fallback": sum(r["fallback"] for r in retrieved),
        "rerank_fallback": sum(rerank_fallback(r) for r in retrieved),
    }


def aggregate(rows):
    retrieved = [row["retrieval"] for row in rows if ok(row.get("retrieval"))]
    paired = [row for row in rows if all(ok(row.get(arm)) for arm in ARMS)]
    reviewed = [row for row in rows if row["outcome"] != "unjudged"]
    outcomes = Counter(row["outcome"] for row in rows)
    summary = {
        **ranking(retrieved), "rows": len(rows), "paired": len(paired), "double_review": len(reviewed),
        "valid_blind": sum(bool(r.get("result")) for row in rows for r in row.get("reviews", [])),
        "valid_evidence": sum(bool((row.get("evidence") or {}).get("result")) for row in rows),
        "outcomes": dict(outcomes), "agreement": rate(len(reviewed) - outcomes["disagreement"], len(reviewed)),
        "timing": {
            "ordinary": latency([row["ordinary"]["duration_ms"] for row in paired]),
            "rag": latency([row["rag"]["duration_ms"] for row in paired]),
            "preparation": latency([r["duration_ms"] for r in retrieved]),
            "rag_total": latency([row["rag"]["duration_ms"] + row["retrieval"]["duration_ms"] for row in paired]),
        },
        "usage": usage_stats(rows),
    }
    for metric in ("correctness", "completeness"):
        summary[metric] = {arm: avg([row["scores"][arm][metric] for row in reviewed]) for arm in ARMS}
    undefined = {
        "coverage": 0,
        "excerpt_precision": sum(not r["excerpts"] for r in retrieved),
        "faithfulness": sum(
            bool((row.get("evidence") or {}).get("result"))
            and not row["evidence"]["result"]["answer_claims"] for row in rows
        ),
    }
    for metric, na in undefined.items():
        values = [row["evidence_metrics"][metric] for row in rows if row["evidence_metrics"][metric] is not None]
        summary[metric] = {"mean": avg(values), "n": len(values), "not_applicable": na, "missing": len(rows) - len(values) - na}
    summary["claims"] = {key: sum(row["evidence_metrics"][key] or 0 for row in rows) for key in
                         ("supported", "contradicted", "insufficient", "invalid_citations", "citations")}
    return summary


def rerank_fallback(retrieval):
    events = retrieval["attempts"][-1].get("events", [])
    return any("rerank failed" in event or "init reranker failed" in event for event in events)


def failures(rows):
    for row in rows:
        reasons = []
        retrieval = row.get("retrieval")
        if retrieval and retrieval.get("error"):
            reasons.append("检索阶段错误")
        elif retrieval:
            if retrieval["fallback"]:
                reasons.append(f"工作流回退（{retrieval['fallback_reason']}）")
            if not retrieval["excerpts"]:
                reasons.append("空检索")
            elif not retrieval["hit_at_5"]:
                reasons.append("前 5 个片段未命中预期指南")
            if rerank_fallback(retrieval):
                reasons.append("重排回退")
        for arm in ARMS:
            if row.get(arm) and not ok(row[arm]):
                reasons.append(f"{STAGES[arm]}失败")
        if any(not rev.get("result") for rev in row.get("reviews", [])):
            reasons.append("回答盲评失败")
        if row.get("evidence") and not row["evidence"].get("result"):
            reasons.append("证据评审失败")
        if row["outcome"] == "disagreement":
            reasons.append("两轮盲评结论分歧")
        if row["outcome"] == "ordinary":
            reasons.append("两轮盲评均判普通回答胜")
        e = row["evidence_metrics"]
        if e["invalid_citations"]:
            reasons.append(f"{e['invalid_citations']} 条引文未匹配原片段")
        if e["contradicted"]:
            reasons.append(f"{e['contradicted']} 条陈述与证据矛盾")
        if e["coverage"] is not None and e["coverage"] < 0.5:
            reasons.append("证据覆盖不足一半")
        if reasons:
            yield {"id": row["case"]["id"], "reasons": reasons}


def fmt(value, digits=2):
    return "—" if value is None else f"{value:.{digits}f}"


def percent(value):
    return "—" if value is None else f"{value:.1%}"


def previous_metrics(prior):
    metrics = prior["metrics"]
    retrieved = [row["retrieval"] for row in prior["cases"] if row.get("retrieval")]
    return {
        **ranking(retrieved), "index_count": len(prior["indexes"]),
        "paired": metrics["paired_answers"], "double_review": metrics["valid_pairs"],
        "agreement": rate(metrics["valid_pairs"] - metrics["outcomes"].get("disagreement", 0), metrics["valid_pairs"]),
        "outcomes": metrics["outcomes"], "valid_blind": metrics["valid_reviews"],
        "correctness": metrics["correctness"], "completeness": metrics["completeness"],
        "answer_seconds_mean": metrics["answer_seconds_mean"],
        "generate_seconds_mean": metrics["generate_seconds_mean"],
        "generation_tokens": metrics["avg_generation_tokens"],
        "retrieval_prepare_seconds_mean": metrics["retrieval_prepare_seconds_mean"],
        "blind_usage": metrics["judge_usage"],
    }


def comparison(current, prior):
    results = [
        ("已完成回答对 / 100", current["paired"], prior["paired"], 100),
        ("有效回答盲评 / 200", current["valid_blind"], prior["valid_blind"], 200),
        ("有效证据评审 / 100", current["valid_evidence"], "—", 100),
    ]
    for label, key, printer in (
        ("预期指南 Hit@1", "hit_at_1", percent), ("预期指南 Hit@5", "hit_at_5", percent),
        ("预期指南 MRR@5", "mrr_at_5", fmt), ("空检索", "empty", str),
        ("工作流回退", "fallback", str), ("重排回退", "rerank_fallback", str),
    ):
        results.append((label, printer(current[key]), printer(prior[key]), current["retrieval_n"]))
    for label, arm in (("RAG 一致判胜", "rag"), ("普通问答一致判胜", "ordinary"),
                       ("两轮均判平", "tie"), ("两轮分歧", "disagreement")):
        results.append((label, current["outcomes"].get(arm, 0), prior["outcomes"].get(arm, 0), current["double_review"]))
    results.append(("裁判一致率（含平局）", percent(current["agreement"]), percent(prior["agreement"]), current["double_review"]))
    for label, metric in (("正确性", "correctness"), ("完整性", "completeness")):
        for arm in ARMS:
            results.append((f"{STAGES[arm]}{label}均分 / 5", fmt(current[metric][arm]),
                            fmt(prior[metric][arm]), current["double_review"]))
    for label, metric in (("证据覆盖率", "coverage"), ("片段有效率", "excerpt_precision"), ("回答忠实度", "faithfulness")):
        results.append((label, percent(current[metric]["mean"]), "—", current[metric]["n"]))
    for label, key, old in (
        ("普通问答总耗时均值（秒）", "ordinary", prior["answer_seconds_mean"]["ordinary"]),
        ("RAG 生成耗时均值（秒）", "rag", prior["generate_seconds_mean"]["rag"]),
        ("RAG 总回答耗时均值（秒）", "rag_total", prior["answer_seconds_mean"]["rag"]),
        ("RAG 检索准备耗时均值（秒）", "preparation", prior["retrieval_prepare_seconds_mean"]),
    ):
        sample = current["timing"][key]
        results.append((label, fmt(sample["mean_ms"] / 1000 if sample["n"] else None), fmt(old), sample["n"]))
    return results


def render(out, status, meta, indexes, current, prior, failed):
    results = comparison(current, prior)
    with (out / "summary.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["指标", "本轮", "上一轮", "本轮分母"])
        writer.writerows(results)

    lines = [
        "# 医学指南 RAG 对照评测", "",
        f"题集为 100 道题，覆盖 12 份指南。已核对题集 SHA-256 {meta['dataset_sha256']}。",
        f"本轮检索当前企业库 {len(indexes)} 项索引，上一轮为 {prior['index_count']} 项。"
        f"记录清单中具备当前检索配置所需索引的文档有 {sum(row['ready'] for row in indexes)} 份。"
        "两组共用 TOML 的 RAG 生成和思考设置，输入差异仅为参考片段。"
        f"思考设置为{'开启' if meta['generation_thinking'] else '关闭'}。生成顺序逐题交替，每题两次盲评互换 A/B。",
        "配置和规则指纹保存在结果目录。两轮的生成配置均取自 TOML 的 RAG 配置段，企业库范围和回答提示有所变化。",
        "",
    ]
    if status.get("evidence_timeout_seconds"):
        seconds = status["evidence_timeout_seconds"]
        lines.extend([f"续跑时证据评审的单次时限调整为 {seconds} 秒。"
                      "保留此前已完成的评审，重试此前超时的证据评审，回答盲评仍使用 TOML 裁判时限。", ""])
    if status.get("error"):
        lines.extend(["**运行遇到错误。失败阶段见 status.json，以下指标以已写入结果为准。**", ""])
    elif status.get("preflight_only"):
        lines.extend(["**已完成只读预检，尚无真实模型评测结果。**", ""])
    elif not status.get("completed"):
        lines.extend(["**当前为阶段性结果。**", ""])
    lines.extend([
        "## 与上一轮比较", "",
        f"上一轮检索、回答配对和双盲评的样本数分别为 {prior['retrieval_n']}、{prior['paired']}、{prior['double_review']}。",
        "— 表示无有效样本或该轮未报告，部分结果和上一轮全量结果的对照仅供描述。", "",
        "| 指标 | 本轮 | 上一轮 | 本轮分母 |", "| --- | ---: | ---: | ---: |",
    ])
    lines.extend(f"| {name} | {value} | {old} | {n} |" for name, value, old, n in results)
    lines.extend([
        "", "## 证据与陈述核验", "",
        "覆盖率衡量获支持的参考要点比例，片段有效率衡量至少支持一个参考要点的片段比例，"
        "忠实度衡量有证据支持的可核查陈述比例。三项指标先逐题计算，再取有效题目的均值。",
        "空检索且有参考答案时覆盖率记 0。没有片段或可核查陈述时，相应比例记为不适用。"
        "引文须在对应 ID 的片段中逐字匹配，缺少可核验引文的支持或矛盾判断计入证据不足。",
        "",
        f"片段有效率不适用 {current['excerpt_precision']['not_applicable']} 题，"
        f"忠实度不适用 {current['faithfulness']['not_applicable']} 题。",
        f"证据评审共标出支持 {current['claims']['supported']} 条、"
        f"矛盾 {current['claims']['contradicted']} 条、证据不足 {current['claims']['insufficient']} 条，"
        f"引文校验失败 {current['claims']['invalid_citations']}/{current['claims']['citations']} 条。",
        "", "## 耗时与 Token", "",
        "耗时排除裁判及阶段之间的重试等待，包含各阶段实际尝试耗时。P50 和 P95 采用最近秩。"
        "回答耗时使用两组均成功的样本，检索准备耗时使用已取得检索结果的样本。",
        "", "| 阶段 | 均值（秒） | P50（秒） | P95（秒） | 样本数 |", "| --- | ---: | ---: | ---: | ---: |",
    ])
    for stage, values in current["timing"].items():
        secs = [fmt(values[k] / 1000 if values["n"] else None) for k in ("mean_ms", "p50_ms", "p95_ms")]
        lines.append(f"| {STAGES[stage]} | {' | '.join(secs)} | {values['n']} |")
    lines.extend([
        "", "用量汇总实际返回的 Token，包含有记录的重试。缺失用量计为未知。", "",
        "| 阶段 | 已观察调用 | 返回用量 | 未知用量 | 已返回 Token 合计 |", "| --- | ---: | ---: | ---: | ---: |",
    ])
    for stage, value in current["usage"].items():
        total = value["total_tokens"] if value["total_tokens"] is not None else "—"
        lines.append(f"| {STAGES[stage]} | {value['calls']} | {value['reported']} | {value['unknown']} | {total} |")
    lines.extend([
        "",
        f"上一轮每题生成 Token 均值为普通问答 {fmt(prior['generation_tokens']['ordinary'], 1)}、"
        f"RAG {fmt(prior['generation_tokens']['rag'], 1)}，配对样本 {prior['generation_tokens']['n']}。"
        f"回答盲评返回 {prior['blind_usage']['reported_calls']} 次用量，合计 {prior['blind_usage']['total_tokens']} Token。",
        "", "## 代表性失败与分歧", "",
    ])
    if not failed:
        lines.append("当前检查点没有可列出的失败题。")
    for item in failed[:10]:
        lines.append(f"- {item['id']}：{'、'.join(item['reasons'])}。")
    write(out / "报告.md", "\n".join(lines) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    out = parser.parse_args().output
    meta = read(out / "metadata.json")
    if meta is None:
        parser.error("metadata.json is missing")
    status = read(out / "status.json", {})
    indexes = read(out / "retrieval_indexes.json")
    if indexes is None:
        indexes = read(out / "preflight_indexes.json", [])
    prior = previous_metrics(read(Path(meta["previous_results"])))
    rows = []
    for i, case in enumerate(meta["selected_cases"]):
        row = read(out / f"{case['id']}.json", {"case": case, "outcome": "unjudged", "pending": True})
        if row["case"] != case or row["outcome"] != double_review(row):
            raise ValueError(f"{case['id']} has inconsistent checkpoint data")
        if not row.get("pending") and tuple(row["generation_order"]) != (ARMS if i % 2 == 0 else ARMS[::-1]):
            raise ValueError(f"{case['id']} has inconsistent generation order")
        if row["outcome"] != "unjudged":
            row["scores"] = case_scores(row)
        row["evidence_metrics"] = evidence_metrics(row)
        rows.append(row)
    current = aggregate(rows)
    failed = sorted(failures(rows), key=lambda item: -len(item["reasons"]))
    write(out / "results.json", json.dumps({
        "metadata": meta, "status": status, "indexes": indexes, "metrics": current,
        "previous_metrics": prior, "failures": failed, "cases": rows,
    }, ensure_ascii=False, indent=2) + "\n")
    render(out, status, meta, indexes, current, prior, failed)


if __name__ == "__main__":
    main()
