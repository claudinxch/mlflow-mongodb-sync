from pydantic import BaseModel, ConfigDict

# Events about one specific version: re-sync that version.
VERSION_EVENTS = {
    ("model_version", "created"),
    ("model_version_tag", "set"),
    ("model_version_tag", "deleted"),
}

# Alias events re-sync EVERY version of the model, because:
# - moving an alias (e.g. champion v4 -> v5) only fires an event for the new holder,
#   so the old holder's document would keep a stale alias / champion=true;
# - alias.deleted payloads carry no version at all: {"name", "alias"}.
MODEL_EVENTS = {
    ("model_version_alias", "created"),
    ("model_version_alias", "deleted"),
}

HANDLED_EVENTS = VERSION_EVENTS | MODEL_EVENTS


class WebhookData(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    version: int | None = None  # MLflow sends a string; pydantic coerces. Absent on alias.deleted.


class WebhookPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    entity: str
    action: str
    timestamp: str
    data: dict
