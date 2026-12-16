"""Route configuration: YAML in, validated models out.

A typo in a route file must fail at startup, not produce a route that silently
never matches. Unknown keys are rejected, ids are unique, and a validation schema
referenced by path is read and checked while the config loads.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)


class ConfigError(Exception):
    """The route file is unusable."""


class AssayStage(BaseModel):
    """Call Assay before delivering; a failing report becomes the DLQ attachment."""

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    url: str
    schema_: dict[str, Any] | None = Field(default=None, alias="schema")
    schema_path: Path | None = None
    fail_on: Literal["error", "warning"] = "error"
    timeout_seconds: float = Field(default=10.0, gt=0)

    @field_validator("schema_")
    @classmethod
    def _schema_is_not_empty(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        """An empty schema is a configuration mistake, not a wildcard."""
        if value is not None and not value:
            raise ValueError("assay schema must not be empty")
        return value

    @model_validator(mode="after")
    def _one_schema_source(self) -> AssayStage:
        """Reject ``schema`` and ``schema_path`` together so the source is unambiguous."""
        if self.schema_ is not None and self.schema_path is not None:
            raise ValueError("assay needs either 'schema' or 'schema_path', not both")
        return self


class Route(BaseModel):
    """One event route: match, optionally transform, validate and deliver."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1)
    event: str = "*"
    action: str | None = None
    destination: str
    transform: dict[str, str] | None = None
    headers: dict[str, str] | None = None
    assay: AssayStage | None = None
    retries: int = Field(default=3, ge=0, le=10)
    timeout_seconds: float = Field(default=10.0, gt=0)

    @field_validator("headers")
    @classmethod
    def _valid_headers(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        """Reject empty header names and values that would break the request line."""
        if value is None:
            return value
        for name, header_value in value.items():
            if not name.strip():
                raise ValueError("header names must not be empty")
            if "\r" in name or "\n" in name or "\r" in header_value or "\n" in header_value:
                raise ValueError(f"header {name!r} contains a newline")
        return value

    @field_validator("transform")
    @classmethod
    def _valid_transform(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        """Reject empty keys or expressions that cannot be dotted paths."""
        if value is None:
            return value
        for key, expression in value.items():
            if not key.strip():
                raise ValueError("transform keys must not be empty")
            parts = expression.split(".")
            if not expression or any(not part for part in parts):
                raise ValueError(
                    f"transform expression {expression!r} must be a dotted path such as "
                    "payload.repository.full_name"
                )
        return value

    def matches(self, event: str, payload: dict[str, Any]) -> bool:
        """True when the event name and optional action match this route."""
        if self.event not in {"*", event}:
            return False
        return self.action is None or str(payload.get("action", "")) == self.action


class Config(BaseModel):
    """Validated route file: database, backoff, limits and routes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    database: Path = Path("switchyard.db")
    secret_env: str = "GITHUB_WEBHOOK_SECRET"
    poll_interval_seconds: float = Field(default=2.0, gt=0)
    backoff_seconds: float = Field(default=5.0, gt=0)
    max_body_bytes: int = Field(default=10 * 1024 * 1024, gt=0)
    routes: tuple[Route, ...] = ()

    @model_validator(mode="after")
    def _unique_ids(self) -> Config:
        """Reject duplicate route ids."""
        ids = [route.id for route in self.routes]
        duplicates = sorted({item for item in ids if ids.count(item) > 1})
        if duplicates:
            raise ValueError(f"route ids must be unique; duplicated: {duplicates}")
        return self


def load_config(path: Path) -> Config:
    """Read, validate and resolve a route file, raising :class:`ConfigError`."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror or exc}") from exc
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc
    if document is None:
        document = {}
    if not isinstance(document, dict):
        raise ConfigError(f"{path} must contain a mapping at the top level")
    try:
        config = Config.model_validate(document)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in exc.errors()
        )
        raise ConfigError(f"invalid routes in {path}: {details}") from exc

    resolved: list[Route] = []
    for route in config.routes:
        if route.assay is not None:
            route = _resolve_schema(route, path)
        route = _resolve_headers(route)
        resolved.append(route)

    database = config.database if config.database.is_absolute() else path.parent / config.database
    return config.model_copy(update={"routes": tuple(resolved), "database": database})


_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand_header(route_id: str, name: str, value: str) -> str:
    """Expand ``${ENV}`` placeholders in one header value."""

    def replace(match: re.Match[str]) -> str:
        """Return the environment value for one placeholder."""
        variable = match.group(1)
        resolved = os.environ.get(variable)
        if resolved is None:
            raise ConfigError(
                f"route {route_id!r}: header {name!r} needs environment variable {variable}"
            )
        return resolved

    return _ENV_PATTERN.sub(replace, value)


def _resolve_headers(route: Route) -> Route:
    """Expand ``${ENV}`` in header values at load time, failing on a missing variable."""
    if not route.headers:
        return route
    return route.model_copy(
        update={
            "headers": {
                name: _expand_header(route.id, name, value) for name, value in route.headers.items()
            }
        }
    )


def _resolve_schema(route: Route, config_path: Path) -> Route:
    """Read schema_path and store the schema on the route."""
    stage = route.assay
    assert stage is not None
    if stage.schema_ is not None:
        return route
    if stage.schema_path is None:
        raise ConfigError(f"route {route.id!r}: assay needs either 'schema' or 'schema_path'")
    schema_path = stage.schema_path
    if not schema_path.is_absolute():
        schema_path = config_path.parent / schema_path
    try:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read schema {schema_path}: {exc.strerror or exc}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"schema {schema_path} is not valid JSON: {exc}") from exc
    if not isinstance(schema, dict):
        raise ConfigError(f"schema {schema_path} must be a JSON object")
    return route.model_copy(update={"assay": stage.model_copy(update={"schema_": schema})})
