"""One error type for every refusal the api answers with.

A response body is `{"error": "<CODE>", "codes": [...]}` with fixed upper-case words and never a value from the
request, a path from the disk, an account number or a secret. `ApiError` is raised anywhere below a route and turned
into that body by the handler registered in `app.py`.
"""

from __future__ import annotations


class ApiError(Exception):
    def __init__(self, status: int, code: str, *codes: str, errors: list[str] | None = None) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.codes = codes or (code,)
        self.errors = errors or []

    def body(self) -> dict[str, object]:
        out: dict[str, object] = {"error": self.code, "codes": list(self.codes)}
        if self.errors:
            out["errors"] = self.errors[:10]
        return out


def unauthorized() -> ApiError:
    """The one answer to every authentication failure, so a caller probing the api learns nothing."""
    return ApiError(401, "UNAUTHORIZED")
