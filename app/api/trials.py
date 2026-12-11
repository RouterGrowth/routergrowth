"""Trial minting is hosted only (see app/trials.py)."""


from pydantic import BaseModel, EmailStr, Field

from ..errors import err


class MintTrialBody(BaseModel):
    email: EmailStr
    organization_name: str | None = Field(default=None, max_length=120)
    credit: str = "5"
    expires_days: int = 14
    preset: str | None = None
    task: str | None = Field(default=None, max_length=1000)
    context: str | None = Field(default=None, max_length=600)


def _closed(*_args, **_kwargs):
    raise err("forbidden", "Trial minting is not available on this server.")


mint = listing = revoke = _closed
