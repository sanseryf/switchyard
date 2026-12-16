"""The Assay validation stage: call Assay, keep the report if the payload fails."""

from __future__ import annotations

from typing import Any

import httpx

from .config import AssayStage


class AssayError(Exception):
    """Assay could not produce a report: treat it as a transient delivery failure."""


class AssayPermanentError(AssayError):
    """Assay rejected the request itself; retrying the same payload cannot help."""


class AssayValidator:
    """Call Assay's single-payload endpoint and interpret its report."""

    def __init__(
        self,
        *,
        transport: httpx.BaseTransport | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        """Create a validator with an HTTP client or transport."""
        self._client = client or httpx.Client(transport=transport)

    @staticmethod
    def _batch_url(url: str) -> str:
        """Derive Assay's batch endpoint from the single-payload endpoint URL."""
        trimmed = url.rstrip("/")
        if trimmed.endswith("/assay/batch"):
            return trimmed
        if trimmed.endswith("/assay"):
            return trimmed + "/batch"
        return trimmed

    def validate(
        self,
        stage: AssayStage,
        payload: dict[str, Any],
        *,
        raw: str | None = None,
    ) -> dict[str, Any]:
        """POST one payload and schema to Assay, failing closed on an invalid report."""
        if raw is None:
            endpoint = stage.url
            body: dict[str, Any] = {"payload": payload, "schema": stage.schema_ or {}}
        else:
            endpoint = self._batch_url(stage.url)
            body = {"texts": [raw], "schema": stage.schema_ or {}}
        try:
            response = self._client.post(endpoint, json=body, timeout=stage.timeout_seconds)
        except httpx.HTTPError as exc:
            raise AssayError(f"assay unavailable: {exc}") from exc
        if response.status_code in {408, 409, 425, 429} or response.status_code >= 500:
            raise AssayError(f"assay returned HTTP {response.status_code}")
        if response.status_code != 200:
            detail = response.text.strip().replace("\n", " ")[:300]
            suffix = f": {detail}" if detail else ""
            raise AssayPermanentError(f"assay returned HTTP {response.status_code}{suffix}")
        try:
            report = response.json()
        except ValueError as exc:
            raise AssayError("assay returned invalid JSON") from exc
        if not isinstance(report, dict):
            raise AssayError("assay returned an unexpected report")
        errors = report.get("errors")
        warnings = report.get("warnings")
        if (
            not isinstance(errors, int)
            or isinstance(errors, bool)
            or not isinstance(warnings, int)
            or isinstance(warnings, bool)
            or errors < 0
            or warnings < 0
            or not isinstance(report.get("groups"), list)
        ):
            raise AssayError("assay returned a JSON object that is not an Assay report")
        return report

    @staticmethod
    def should_fail(stage: AssayStage, report: dict[str, Any]) -> bool:
        """True when the report's severity reaches the configured threshold."""
        errors = int(report.get("errors", 0) or 0)
        warnings = int(report.get("warnings", 0) or 0)
        return errors > 0 or (stage.fail_on == "warning" and warnings > 0)

    def close(self) -> None:
        """Close the HTTP client."""
        self._client.close()
