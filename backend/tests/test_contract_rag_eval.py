from __future__ import annotations

from eval.contract_rag_eval import MODE_GOLD, run_evaluation


def test_offline_contract_eval_counts_and_gates():
    report = run_evaluation()
    summary = report["summary"]

    assert summary["mode"] == "parsed"
    assert summary["core"]["clause_qa_count"] == 30
    assert summary["compensation"]["count"] == 10
    assert summary["refusal"]["count"] == 5
    assert summary["paraphrase"]["count"] == 20
    assert summary["refusal"]["status_accuracy"] == 1.0
    assert summary["paraphrase"]["raw_paraphrase_recall_at_5"] < (
        summary["paraphrase"]["paraphrase_recall_at_5"]
    )
    assert summary["passed"] is True


def test_parsed_mode_reports_fidelity_and_end_to_end_case():
    report = run_evaluation()
    summary = report["summary"]

    fidelity = summary["parse_fidelity"]
    assert fidelity["clause_id_match_rate"] == 1.0
    assert fidelity["page_match_rate"] == 1.0
    assert fidelity["table_match_rate"] == 1.0
    assert len(report["parse_fidelity"]["documents"]) == 10

    end_to_end = summary["end_to_end"]
    assert end_to_end["created"] is True
    assert end_to_end["status"] == "OK"
    assert end_to_end["cited_clause_no"] == "2.3"
    assert end_to_end["citation_exact"] == 1
    assert end_to_end["scanned_rejected"] == 1
    assert end_to_end["scanned_reason"] == "SCANNED_PDF"
    assert end_to_end["scanned_left_no_document"] == 1
    assert end_to_end["unauthorized_refused"] == 1


def test_gold_mode_still_runs_as_comparison_baseline():
    summary = run_evaluation(mode=MODE_GOLD)["summary"]

    assert summary["mode"] == MODE_GOLD
    assert "parse_fidelity" not in summary
    assert "end_to_end" not in summary
    assert summary["core"]["clause_qa_count"] == 30
    assert summary["passed"] is True


def test_hard_variants_report_non_perfect_distribution():
    report = run_evaluation()
    summary = report["summary"]
    hard = summary["hard"]

    assert hard["count"] == 8
    assert hard["by_kind"]["version_override"]["count"] == 2
    assert hard["by_kind"]["multi_hop"]["count"] == 2
    assert hard["by_kind"]["no_contract_filter"]["count"] == 1
    assert hard["by_kind"]["long_query"]["count"] == 1
    assert hard["by_kind"]["no_answer"]["count"] == 2
    # 难度变体的意义就是测出失败：当前链路不该是全 1.0
    assert 0 < hard["pass_rate"] < 1
    assert hard["by_kind"]["no_answer"]["false_answer_count"] >= 1
    assert sum(record["pass"] for record in report["hard_cases"]) == hard["passed"]
