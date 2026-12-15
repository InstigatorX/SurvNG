"""Configure priority on qualifying object activity in named camera zones."""
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

IncidentPriority = Literal["low", "normal", "high"]
IncidentPriorityFilter = Annotated[str, Field(pattern=r"^(low|normal|high)(,(low|normal|high)){0,2}$")]
RuleId = Annotated[int, Path(ge=1, le=2**63 - 1)]


class PriorityTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    camera_id: str = Field(min_length=1, max_length=128)
    zone: str = Field(min_length=1)


class PriorityRuleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = Field(min_length=1, max_length=128)
    priority: IncidentPriority
    targets: list[PriorityTarget] = Field(min_length=1, max_length=512)

    @field_validator("label", mode="before")
    @classmethod
    def normalize_label(cls, value):
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("targets")
    @classmethod
    def unique_targets(cls, targets):
        if len({(target.camera_id, target.zone) for target in targets}) != len(targets):
            raise ValueError("each camera and zone pair must be selected only once")
        return targets


def _configured_targets(manager):
    return [
        {"camera_id": camera.id, "camera_name": camera.name, "zone": zone.name,
         "object_classes": sorted({label.strip().lower() for label in zone.object_classes if label.strip()})}
        for camera in manager.config.cameras for zone in camera.zones
        if zone.enabled and zone.behavior == "incident" and len(zone.points) >= 3 and zone.name
    ]


def _validated_rule(manager, body):
    targets = {(row["camera_id"], row["zone"]) for row in _configured_targets(manager)
               if not row["object_classes"] or body.label in row["object_classes"]}
    for target in body.targets:
        if (target.camera_id, target.zone) not in targets:
            raise HTTPException(422, f"{target.camera_id} / {target.zone} is not an enabled incident zone for {body.label}")
    return body.model_dump()


def register_priority_rule_routes(router: APIRouter, with_manager) -> None:
    path = "/api/incident-priority-rules"

    @router.get(path)
    def list_rules():
        return with_manager(lambda manager: {"rules": manager.events.list_incident_priority_rules(),
                                              "targets": _configured_targets(manager)})

    @router.post(path + "/preview")
    def preview(body: PriorityRuleRequest):
        return with_manager(lambda manager: manager.events.preview_incident_priority(_validated_rule(manager, body)))

    @router.post(path, status_code=201)
    def create_rule(body: PriorityRuleRequest):
        return with_manager(lambda manager: manager.events.save_incident_priority_rule(_validated_rule(manager, body)))

    @router.put(path + "/{rule_id}")
    def update_rule(rule_id: RuleId, body: PriorityRuleRequest):
        def update(manager):
            rule = manager.events.save_incident_priority_rule(_validated_rule(manager, body), rule_id=rule_id)
            if rule is None:
                raise HTTPException(404, "Priority rule was not found")
            return rule
        return with_manager(update)

    @router.delete(path + "/{rule_id}", status_code=204)
    def delete_rule(rule_id: RuleId):
        def delete(manager):
            if not manager.events.delete_incident_priority_rule(rule_id):
                raise HTTPException(404, "Priority rule was not found")
            return Response(status_code=204)
        return with_manager(delete)
