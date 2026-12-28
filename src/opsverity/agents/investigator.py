"""Investigator and Fix planner, rules version.

Rule: compare what is running now with the last healthy version. This needs no knowledge
of the application. It cannot explain a failure where nothing changed.
"""

from ..core.config import AppConfig
from ..core.plans import Plan, RollbackImage, SetConfig, Start


def find_causes(now: dict, healthy: dict | None) -> list[dict]:
    causes = []
    for service, s in now.items():
        old = (healthy or {}).get(service)
        changed = False
        if old and s["image"] != old["image"]:
            changed = True
            causes.append(
                {
                    "rank": 1,
                    "service": service,
                    "kind": "image",
                    "text": f"{service} was moved to a different image: {s['image']}",
                }
            )
        for key in sorted(set(s["env"]) | set(old["env"])) if old else []:
            before, after = old["env"].get(key), s["env"].get(key)
            if before != after:
                changed = True
                secret = str(before).startswith("secret:") or str(after).startswith("secret:")
                detail = "changed (value hidden)" if secret else f"changed from {before!r} to {after!r}"
                causes.append(
                    {
                        "rank": 2,
                        "service": service,
                        "kind": "config",
                        "key": key,
                        "text": f"{key} on {service} {detail}",
                    }
                )
        if s["stopped"] and not changed:
            causes.append(
                {"rank": 0, "service": service, "kind": "stopped", "text": f"{service} is not running"}
            )
    return sorted(causes, key=lambda c: c["rank"])


def _action(cause: dict, config: AppConfig, healthy: dict | None):
    service = config.services.get(cause["service"])
    allowed = service.actions if service else None
    if not allowed:
        return None
    if cause["kind"] == "stopped" and allowed.start:
        return Start(service=cause["service"])
    if cause["kind"] == "image" and allowed.rollback_image:
        return RollbackImage(service=cause["service"], image=healthy[cause["service"]]["image"])
    if cause["kind"] == "config" and allowed.set_config and cause["key"] in allowed.set_config.keys:
        value = healthy[cause["service"]]["env"].get(cause["key"])
        if value is not None and not value.startswith("secret:"):
            return SetConfig(service=cause["service"], key=cause["key"], value=value)
    return None


def make_plans(causes: list[dict], config: AppConfig, healthy: dict | None) -> list[Plan]:
    """First each likely cause alone (the smallest fix), then all of them together."""
    actions = [a for a in (_action(c, config, healthy) for c in causes) if a]
    if not actions:
        return []
    plans = [Plan(actions=[actions[0]])]
    if len(actions) > 1:
        plans.append(Plan(actions=actions[:5]))
    return plans
