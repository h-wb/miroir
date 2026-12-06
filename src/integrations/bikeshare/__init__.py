"""Bike Share Toronto mobile-API connection."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from pydantic import Field

from src.integrations import checks
from src.integrations.contracts import (
    CredentialField,
    Fetch,
    IntegrationDefinition,
    ResourceDefinition,
)
from src.kernel.models import StrictModel


class BikeShareSettings(StrictModel):
    verify_tls: bool = Field(
        default=True,
        title="Verify server certificate",
        description="Keep enabled when possible. The mobile API has historically required an explicit certificate-verification exception.",
    )


@contextmanager
def open_fetch(settings: Any, credentials: dict[str, str]) -> Iterator[Any]:
    from src.integrations.bikeshare.source import bikeshare
    from src.integrations.http import open_session

    with open_session("Bike Share", verify=settings.verify_tls) as session:
        yield bikeshare(
            member_id=credentials["member_id"],
            authorization_token=credentials["authorization_token"],
            session=session,
        )


DEFINITION = IntegrationDefinition(
    name="bikeshare",
    title="Bike Share Toronto",
    settings_model=BikeShareSettings,
    credentials=(
        CredentialField(
            "member_id", "Member ID", "Your Bike Share mobile-app member identifier."
        ),
        CredentialField(
            "authorization_token",
            "Authorization token",
            "The Authorization value used by the mobile app. Replace it here when it expires.",
        ),
    ),
    fetch=Fetch(
        "Connect your account",
        "Fetch your closed rentals using your mobile-app credentials.",
        open_fetch,
    ),
    resources=(
        ResourceDefinition("trips", "Trips", "Your Bike Share rental history."),
    ),
    analysis="biking",
    check=checks.bikeshare,
)
