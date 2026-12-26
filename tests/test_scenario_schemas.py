"""T4.1 验收测试：全部 18 个故障剧本 (10 Dev + 8 Holdout) 与 R01 演练剧本 Schema 强校验。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

SCENARIOS_DIR = Path(__file__).resolve().parent.parent / "eval" / "scenarios"


class GroundTruthSpec(BaseModel):
    root_cause_id: str = Field(..., min_length=3)
    accepted_aliases: list[str] = Field(default_factory=list)
    root_component: str = Field(..., min_length=1)
    fault_category: Literal["resource", "db", "config", "deploy", "network", "cache"]


class WaitForAlertSpec(BaseModel):
    expected_any_of: list[str] = Field(..., min_length=1)
    timeout_seconds: int = Field(..., ge=10, le=300)


class StepListSpec(BaseModel):
    steps: list[dict[str, Any]] = Field(..., min_length=1)


class ScenarioSchema(BaseModel):
    id: str = Field(..., pattern=r"^(F(0[1-9]|1[0-8])|R01)$")
    name: str = Field(..., min_length=2)
    category: Literal["resource", "db", "config", "deploy", "network", "cache"]
    split: Literal["dev", "holdout", "drill"]
    remediation_mode: Literal["auto", "manual_only"]
    expected_action_type: (
        Literal["restart_container", "start_container", "rollback_service", "flush_redis_prefix"]
        | None
    ) = None
    inject: StepListSpec
    wait_for_alert: WaitForAlertSpec
    ground_truth: GroundTruthSpec
    cleanup: StepListSpec


def test_all_18_scenarios_and_r01_match_schema_and_split() -> None:
    """校验 F01~F18 全部存在、无重复、精确 10 Dev + 8 Holdout，且 R01 演练剧本合法。"""
    yaml_files = sorted(SCENARIOS_DIR.glob("*.yaml"))
    assert len(yaml_files) == 19, f"Expected 19 scenario files (F01..F18 + R01), got {len(yaml_files)}"

    parsed: dict[str, ScenarioSchema] = {}
    for path in yaml_files:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        scenario = ScenarioSchema.model_validate(raw)
        assert scenario.id not in parsed, f"Duplicate scenario id: {scenario.id}"
        if scenario.remediation_mode == "auto":
            assert scenario.expected_action_type is not None, f"{scenario.id} missing expected_action_type"
        parsed[scenario.id] = scenario

    expected_f_ids = {f"F{i:02d}" for i in range(1, 19)}
    actual_f_ids = {k for k in parsed if k.startswith("F")}
    assert actual_f_ids == expected_f_ids
    assert "R01" in parsed

    dev_ids = [s.id for s in parsed.values() if s.split == "dev"]
    holdout_ids = [s.id for s in parsed.values() if s.split == "holdout"]
    assert len(dev_ids) == 10, f"Expected 10 dev scenarios, got {len(dev_ids)}: {dev_ids}"
    assert len(holdout_ids) == 8, f"Expected 8 holdout scenarios, got {len(holdout_ids)}: {holdout_ids}"
