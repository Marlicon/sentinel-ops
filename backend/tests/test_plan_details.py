from app.domain.agent import FrozenPlan, PlanAction
from app.domain.plan_details import enrich_plan


def test_enrich_plan_fills_readable_steps_outcome_and_precautions():
    plan = FrozenPlan(
        case_id="CASE-208",
        root_cause_label="ONBOARDING_WAVE",
        owner_role="service-ops",
        sop_ref="SOP-ONBOARDING",
        actions=["ACT_ONBOARDING_ENGINEER_ASSIST"],
        impact={"metric": "ticket_count", "category": "IOT"},
    )

    enriched = enrich_plan(plan)

    assert enriched.root_cause_name == "新签合同/新客户集中上线"
    assert "新签合同/新客户集中上线" in enriched.summary
    assert "增派实施顾问支持集中上线" in enriched.summary
    assert len(enriched.action_steps) == 1
    step = enriched.action_steps[0]
    assert step.action_code == "ACT_ONBOARDING_ENGINEER_ASSIST"
    assert step.action_name == "增派实施顾问支持集中上线"
    assert step.owner_role == "service-ops"
    assert "增派" in enriched.action_steps[0].detail
    assert "服务工单数" in enriched.expected_outcome
    assert "服务工单数" in enriched.verification
    assert len(enriched.precautions) >= 1


def test_enrich_plan_keeps_supplied_fields_and_action_details():
    plan = FrozenPlan(
        case_id="CASE-208",
        root_cause_label="ONBOARDING_WAVE",
        root_cause_name="新签客户集中上线",
        summary="新签客户集中上线，开通工单增多。",
        owner_role="service-ops",
        sop_ref="SOP-ONBOARDING",
        actions=["ACT_ONBOARDING_ENGINEER_ASSIST"],
        action_steps=[
            PlanAction(
                action_code="ACT_ONBOARDING_ENGINEER_ASSIST",
                action_name="增派实施顾问",
                detail="先处理临近上线期限的客户。",
                owner_role="实施组",
            )
        ],
        impact={"metric": "ticket_count"},
        expected_outcome="3 天内回到基线。",
        verification="每天复核开通工单。",
        precautions=["先核对合同范围。"],
    )

    enriched = enrich_plan(plan, category="IOT")

    assert enriched.root_cause_name == "新签客户集中上线"
    assert enriched.summary == "新签客户集中上线，开通工单增多。"
    assert enriched.action_steps[0].action_name == "增派实施顾问"
    assert enriched.action_steps[0].detail == "先处理临近上线期限的客户。"
    assert enriched.action_steps[0].owner_role == "实施组"
    assert enriched.expected_outcome == "3 天内回到基线。"
    assert enriched.verification == "每天复核开通工单。"
    assert enriched.precautions == ["先核对合同范围。"]
    assert enriched.impact["category"] == "IOT"
