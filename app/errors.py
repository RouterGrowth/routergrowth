import uuid


class ApiError(Exception):
    """Consistent public error envelope (brief §6, error model)."""

    status_code = 400

    def __init__(self, code: str, message: str, status_code: int | None = None, details: dict | None = None):
        self.code = code
        self.message = message
        if status_code is not None:
            self.status_code = status_code
        self.details = details or {}
        self.request_id = f"req_{uuid.uuid4().hex}"
        super().__init__(message)

    def to_payload(self) -> dict:
        payload = {
            "error": {
                "code": self.code,
                "message": self.message,
                "request_id": self.request_id,
            }
        }
        if self.details:
            payload["error"]["details"] = self.details
        return payload


STATUS_BY_CODE = {
    "invalid_request": 400,
    "invalid_cursor": 400,
    "invalid_api_key": 401,
    "invalid_credentials": 401,
    "rate_limited": 429,
    "forbidden": 403,
    "email_unverified": 403,
    "capability_not_found": 404,
    "endpoint_not_found": 404,
    "provider_not_available": 409,
    "provider_rate_limited": 429,
    "provider_error": 502,
    "provider_timeout": 504,
    "no_match": 404,
    "no_match_partial_coverage": 404,
    "insufficient_balance": 402,
    "plan_required": 402,
    "insufficient_funds": 402,
    "budget_exceeded": 402,
    "cost_limit_exceeded": 0,
    "account_under_review": 403,
    "payment_unconfirmed": 502,
    "suppressed": 403,
    "repeat_touch": 409,
    "paced": 429,
    "opted_out": 403,
    "duplicate_request": 409,
    "account_exists": 409,
    "disposable_email": 400,
    "not_found": 404,
    "conflict": 409,
    "method_not_allowed": 405,
    "payload_too_large": 413,
    "code_invalid": 400,
    "org_name_required": 400,
    "email_not_configured": 503,
    "email_send_failed": 502,
    "internal_error": 500,
}


def err(code: str, message: str, details: dict | None = None) -> ApiError:
    return ApiError(code, message, STATUS_BY_CODE.get(code, 400), details)
