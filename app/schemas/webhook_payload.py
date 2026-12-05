from pydantic import BaseModel, ConfigDict

HANDLED_EVENTS = {
    ("model_version", "created"),
    ("model_version_tag", "set"),
    ("model_version_alias", "created"),
}


class WebhookData(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    version: int  # MLflow sends a string; pydantic coerces


class WebhookPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    entity: str
    action: str
    timestamp: str
    data: dict
