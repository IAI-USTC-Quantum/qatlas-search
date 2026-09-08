"""Safe HTTP validation errors for the survey endpoint only.

Model-level Pydantic errors can contain the entire input object, including
request-injected API keys. Do not emit input, body, ctx, validator messages or
dynamic dictionary keys. Other existing endpoints retain their old contract.
"""
from __future__ import annotations

from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from qatlas_search.survey import Rules, SurveyRequest

_MAX_ISSUES = 20
_SAFE_LOCATION_NAMES = frozenset({"body", *SurveyRequest.model_fields, *Rules.model_fields})
_UNSUPPORTED = frozenset({"ranking", "scorer", "explain"})


def _safe_location(location) -> list[str | int]:
    safe = []
    in_keys = False
    for part in location[:8]:
        if in_keys:
            safe.append("[key]")
        elif type(part) is int:
            safe.append(part)
        elif type(part) is str and part in _SAFE_LOCATION_NAMES:
            safe.append(part)
            in_keys = part == "api_keys"
        else:
            safe.append("[key]")
    return safe


def survey_validation_response(exc: RequestValidationError) -> JSONResponse:
    errors = exc.errors()
    for error in errors:
        if error.get("type") == "unsupported_survey_parameter":
            field = (error.get("ctx") or {}).get("field")
            if field in _UNSUPPORTED:
                return JSONResponse(status_code=400, content={"detail": {
                    "code": "unsupported_survey_parameter",
                    "field": field,
                    "message": f"survey-search does not support {field}; use /v1/search",
                }})
    return JSONResponse(status_code=422, content={"detail": {
        "code": "invalid_survey_request",
        "message": "Invalid survey request; check the reported fields.",
        "errors": [
            {"type": error.get("type", "validation_error"),
             "loc": _safe_location(error.get("loc", ())) }
            for error in errors[:_MAX_ISSUES]
        ],
        "truncated": len(errors) > _MAX_ISSUES,
    }})
