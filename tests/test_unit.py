import pytest
from pydantic import ValidationError

from opsverity.agents.investigator import find_causes, make_plans
from opsverity.core.config import AppConfig
from opsverity.core.plans import Plan, check_safety
from opsverity.core.redact import is_secret, redact
from opsverity.runner.docker import (
    Runner,
    RunnerError,
    is_deployed,
    make_replica,
    patch,
    remove_project,
    signature,
)

CONFIG = AppConfig.load("examples/miniflux/opsverity.yaml")
OK = {"image": "app:1", "env": {"LISTEN_ADDR": "0.0.0.0:8080", "DATABASE_URL": "secret:aa"}, "stopped": False}
HEALTHY = {"miniflux": OK, "db": {"image": "pg", "env": {}, "stopped": False}}


def plan(**action):
    return Plan.model_validate({"actions": [action]})


@pytest.mark.parametrize(
    "action, allowed",
    [
        (dict(kind="set_config", service="miniflux", key="DATABASE_MAX_CONNS", value="20"), True),
        (dict(kind="set_config", service="miniflux", key="DATABASE_MAX_CONNS", value="5000"), False),
        (dict(kind="set_config", service="miniflux", key="DATABASE_MAX_CONNS", value="20; rm -rf /"), False),
        (dict(kind="set_config", service="miniflux", key="LISTEN_ADDR", value="0.0.0.0:8080\nX=1"), False),
        (dict(kind="set_config", service="miniflux", key="DATABASE_URL", value="x"), False),
        (dict(kind="set_config", service="db", key="LISTEN_ADDR", value="0.0.0.0:8080"), False),
        (dict(kind="rollback_image", service="miniflux", image="app:1"), True),
        (dict(kind="rollback_image", service="miniflux", image="evil:1"), False),
        (dict(kind="start", service="db"), True),
        (dict(kind="start", service="unknown"), False),
    ],
)
def test_safety(action, allowed):
    assert check_safety(plan(**action), CONFIG, HEALTHY)[0] is allowed


def test_unknown_actions_and_extra_fields_are_refused():
    for bad in (
        dict(kind="shell", service="db", command="ls"),
        dict(kind="start", service="db", command="ls"),
    ):
        with pytest.raises(ValidationError):
            plan(**bad)


def test_risk_is_the_highest_of_all_actions():
    p = Plan.model_validate(
        {
            "actions": [
                dict(kind="start", service="db"),
                dict(kind="rollback_image", service="miniflux", image="app:1"),
            ]
        }
    )
    assert check_safety(p, CONFIG, HEALTHY) == (True, "allowed", "medium")


def now(**changes):
    return HEALTHY | {"miniflux": OK | changes}


def test_changed_setting_gives_the_old_value_back():
    causes = find_causes(now(env=OK["env"] | {"LISTEN_ADDR": "127.0.0.1:8080"}), HEALTHY)
    assert make_plans(causes, CONFIG, HEALTHY)[0].describe() == "Set LISTEN_ADDR=0.0.0.0:8080 on miniflux"


def test_changed_secret_is_reported_without_its_value_and_has_no_fix():
    causes = find_causes(now(env=OK["env"] | {"DATABASE_URL": "secret:bb"}), HEALTHY)
    assert causes[0]["text"] == "DATABASE_URL on miniflux changed (value hidden)"
    assert make_plans(causes, CONFIG, HEALTHY) == []


def test_nothing_changed_and_no_history():
    assert find_causes(HEALTHY, HEALTHY) == []
    assert find_causes(HEALTHY, None) == []


def test_two_causes_try_the_small_fix_first():
    plans = make_plans(
        find_causes(now(image="app:2", env=OK["env"] | {"LISTEN_ADDR": "x"}), HEALTHY), CONFIG, HEALTHY
    )
    assert [len(p.actions) for p in plans] == [1, 2]


@pytest.mark.parametrize(
    "text",
    [
        "postgres://bob:hunter22@db/x",
        "password=hunter22",
        'api_key: "hunter22"',
        "Authorization: Bearer hunter22abc",
        "plain hunter22 in a sentence",
    ],
)
def test_redaction(text):
    assert "hunter22" not in redact(text, {"hunter22"} if "plain" in text else set())


def test_ordinary_text_is_kept():
    text = "listen tcp 0.0.0.0:8080: http://miniflux:8080/health status 500"
    assert redact(text) == text
    assert not is_secret("LISTEN_ADDR", "0.0.0.0:8080")


def live(**service):
    return {
        "name": "ov-miniflux",
        "services": {"web": {"image": "x", "environment": {}} | service},
        "volumes": {"data": {"name": "ov-miniflux_data"}},
        "networks": {"default": {"name": "ov-miniflux_default"}},
    }


def test_replica_is_isolated():
    r = make_replica(
        live(
            ports=[1],
            container_name="web",
            volumes=[
                {"type": "volume", "source": "data", "target": "/data"},
                {"type": "bind", "source": "/Users/me/uploads", "target": "/uploads"},
            ],
        ),
        CONFIG,
    )
    text = str(r)
    assert "ov-miniflux" not in text and "/Users/me" not in text
    assert "ports" not in r["services"]["web"] and "container_name" not in r["services"]["web"]
    assert r["networks"]["default"] == {"internal": True}


@pytest.mark.parametrize(
    "service",
    [
        {"privileged": True},
        {"network_mode": "host"},
        {"environment": {"STRIPE_SECRET": "live"}},
        {"volumes": [{"type": "bind", "source": "/var/run/docker.sock", "target": "/s", "read_only": True}]},
    ],
)
def test_unsafe_apps_are_not_copied(service):
    with pytest.raises(RunnerError):
        make_replica(live(**service), CONFIG)


def test_patch_does_not_change_the_original():
    before = live()
    after = patch(before, plan(kind="set_config", service="web", key="A", value="$1"))
    assert after["services"]["web"]["environment"] == {"A": "$$1"}
    assert before["services"]["web"]["environment"] == {}


def test_only_replicas_can_be_removed():
    with pytest.raises(RunnerError):
        remove_project("ov-miniflux")


def test_signature_compares_how_checks_fail():
    a = [{"name": "h", "passed": False, "detail": "status 500"}]
    assert signature(a) != signature([{"name": "h", "passed": False, "detail": "unreachable"}])


@pytest.mark.parametrize(
    "container, expected",
    [
        ({"image": "app:1", "env": {"A=1$x", "PATH=/bin"}}, True),
        ({"image": "app:2", "env": {"A=1$x"}}, False),
        ({"image": "app:1", "env": {"A=2"}}, False),
        (None, False),
    ],
)
def test_a_changed_file_is_not_yet_deployed(container, expected):
    assert is_deployed({"image": "app:1", "environment": {"A": "1$$x", "B": None}}, container) is expected


def test_a_password_with_a_dollar_sign_is_hidden_in_logs(monkeypatch):
    document = {"services": {"web": {"environment": {"DB_PASSWORD": "pa$$word1"}}}}
    monkeypatch.setattr(Runner, "compose_document", lambda self: document)
    monkeypatch.setattr(Runner, "_live", lambda self, *a, **kw: "connecting with pa$word1 now")
    assert Runner(CONFIG).logs("web") == "connecting with [hidden] now"
