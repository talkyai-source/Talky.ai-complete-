"""Which fraud rules can be enforced, and how one rule counts."""
import json
import re
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.api.v1.endpoints import abuse_monitoring as api
from app.domain.services import abuse_rules as rules

NUMBER = "+442079460100"


@pytest.mark.parametrize("change,message", [
    (dict(rule_type="premium_rate"), "Premium-rate numbers are always blocked"),
    (dict(rule_type="after_hours"), "Use calling hours in the call limits"),
    (dict(rule_type="geographic_impossibility"), "This type cannot be checked"),
    (dict(rule_type="account_hopping"), "This type cannot be checked"),
    (dict(rule_type="irs_fraud"), "This type cannot be checked"),
    (dict(action_on_trigger="suspend"), "Automatic suspension is not available. Choose block"),
    (dict(block_threshold=None), "Set a block threshold for this action"),
    (dict(action_on_trigger="throttle", block_threshold=None), "Set a block threshold for this action"),
    (dict(action_on_trigger="flag", block_threshold=None), "Set a warn threshold or a block threshold"),
    (dict(block_threshold=0), "Thresholds must be 1 or more"),
    (dict(warn_threshold=9), "The warn threshold cannot be higher than the block threshold"),
    (dict(analysis_window_minutes=1441), "The window must be between 1 and 1440 minutes"),
    (dict(rule_type="short_duration_pattern", parameters={"max_seconds": 0}),
     "max_seconds must be a whole number of 1 or more"),
    (dict(rule_type="toll_fraud", parameters={"countries": "PK"}),
     "countries must be a list of two-letter country codes, such as PK"),
])
async def test_a_rule_no_call_could_obey_is_refused(change, message):
    rule = api.AbuseRuleSchema(**{
        "rule_name": "r", "rule_type": "velocity_spike", "action_on_trigger": "block",
        "block_threshold": 5, **change})
    with pytest.raises(HTTPException) as refused:
        await api.create_abuse_rule(rule, None, db_pool=None, current_user=None, audit_logger=None)
    assert (refused.value.status_code, refused.value.detail) == (400, message)


@pytest.mark.parametrize("rule_type", rules.SUPPORTED_RULE_TYPES)
def test_supported_types_are_accepted(rule_type):
    assert rules.rule_error(rule_type, "block", 1, 5, 1440, {}) is None


def row(**change):
    return {"id": "r1", "tenant_id": None, "rule_name": "r", "rule_type": "velocity_spike",
            "parameters": {}, "warn_threshold": None, "block_threshold": 2,
            "action_on_trigger": "block", "analysis_window_minutes": 60, **change}


@pytest.mark.parametrize("change", [
    dict(block_threshold=0), dict(warn_threshold=-1), dict(analysis_window_minutes=0),
    dict(rule_type="short_duration_pattern", parameters={"max_seconds": True}),
    dict(rule_type="toll_fraud", parameters={"countries": [1]}),
    dict(parameters=["not", "a", "dict"]), dict(action_on_trigger="suspend"),
])
def test_a_bad_stored_rule_is_ignored_and_logged_once(change, caplog):
    rules._ignored.clear()
    assert rules._usable(row(**change)) is None
    assert rules._usable(row(**change)) is None
    assert caplog.text.count("abuse_rule_ignored") == 1


def calls(*numbers):
    return [{"number": n, "age": 10.0 * (i + 1), "finished": True, "duration": 0}
            for i, n in enumerate(numbers)]


def test_only_earlier_numbers_next_to_this_one_are_counted():
    rule = rules._usable(row(rule_type="sequential_dialing"))
    history = calls("+442079460099", "+442079460101", "+442079460102", "+442079460200",
                    "+442079460201", "+442079460202", "+442079460203")
    assert rules._count(rule, NUMBER, history)[0] == 3  # 099, 101, 102


def test_unanswered_calls_are_not_short_calls():
    rule = rules._usable(row(rule_type="short_duration_pattern"))
    history = [{"number": NUMBER, "age": 10.0, "finished": True, "duration": d} for d in (0, 1, 9, 10, 0)]
    assert rules._count(rule, NUMBER, history)[0] == 2


def test_the_shipped_rules_can_be_checked_and_only_record():
    """A new installation must not slow down or stop calls by rules nobody chose."""
    text = Path(__file__).parents[2].joinpath("database/complete_schema.sql").read_text(encoding="utf-8")
    block = text.split("INSERT INTO abuse_detection_rules (")[1].split("ON CONFLICT DO NOTHING;")[0]
    shipped = re.findall(
        r"\(NULL, '[^']+', '(\w+)', '(\{[^']*\})'::jsonb, (\d+), (NULL|\d+), '(\w+)', (\d+), \d+\)", block)
    assert len(shipped) == block.count("(NULL,") == 6
    for kind, parameters, warn, stop, action, window in shipped:
        assert (stop, action) == ("NULL", "flag")
        assert rules.rule_error(kind, action, int(warn), None, int(window), json.loads(parameters)) is None


def test_the_wait_runs_until_the_count_drops_below_the_threshold():
    rule = rules._usable(row())
    assert rules._count(rule, NUMBER, calls(NUMBER, NUMBER, NUMBER)) == (3, 3580)


def test_the_country_wait_runs_until_one_of_the_allowed_countries_leaves():
    rule = rules._usable(row(rule_type="international_spike"))
    history = calls("+33142685300", "+12125550100", "+923001234567")  # 10, 20 and 30 s ago
    assert rules._count(rule, NUMBER, history) == (3, 3580)
