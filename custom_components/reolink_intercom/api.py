"""Client for the add-on's internal control API."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import re
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout

from .const import CONTROL_PORT

CAMERA_ID_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


class IntercomError(Exception):
    """The add-on could not complete the request."""


class IntercomAuthError(IntercomError):
    """The add-on rejected the token."""


class IntercomUntrustedTargetError(IntercomError):
    """Supervisor could not verify the credential destination."""


@dataclass(frozen=True)
class Camera:
    """A configured add-on camera and its call state."""

    label: str
    calling: bool


class IntercomClient:
    """Access the add-on over the internal network."""

    def __init__(
        self,
        session: ClientSession,
        host: str,
        token: str,
        *,
        async_verify_target: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        self._session = session
        self._base_url = f"http://{host}:{CONTROL_PORT}/v1/cameras"
        self._headers = {"Authorization": f"Bearer {token}"}
        self._async_verify_target = async_verify_target

    async def _async_request(
        self, method: str, url: str, expected_status: int
    ) -> Any:
        if self._async_verify_target is not None and not await self._async_verify_target():
            raise IntercomUntrustedTargetError("Supervisor could not verify the Reolink Intercom app")

        try:
            async with self._session.request(
                method,
                url,
                headers=self._headers,
                timeout=ClientTimeout(total=5),
                allow_redirects=False,
            ) as response:
                if response.status in (401, 403):
                    raise IntercomAuthError("The add-on rejected the control token")
                if response.status != expected_status:
                    raise IntercomError(f"The add-on returned HTTP {response.status}")
                if expected_status == 200:
                    return await response.json()
        except (ClientError, TimeoutError, ValueError):
            raise IntercomError("The add-on request failed") from None

    async def async_get_cameras(self) -> dict[str, Camera]:
        """Read the cameras and their live call state."""
        payload = await self._async_request("GET", self._base_url, 200)
        if not isinstance(payload, dict) or not isinstance(payload.get("cameras"), list):
            raise IntercomError("The add-on returned an invalid camera list")

        cameras = {}
        for item in payload["cameras"]:
            if not isinstance(item, dict):
                raise IntercomError("The add-on returned an invalid camera")
            camera_id = item.get("id")
            label = item.get("label")
            calling = item.get("calling")
            if (
                not isinstance(camera_id, str)
                or not CAMERA_ID_PATTERN.fullmatch(camera_id)
                or camera_id in cameras
                or not isinstance(label, str)
                or not isinstance(calling, bool)
            ):
                raise IntercomError("The add-on returned an invalid camera")
            cameras[camera_id] = Camera(label, calling)
        return cameras

    async def async_hangup(self, camera_id: str) -> None:
        """End the camera's talk sessions."""
        if not CAMERA_ID_PATTERN.fullmatch(camera_id):
            raise IntercomError("The camera ID is invalid")
        await self._async_request("POST", f"{self._base_url}/{camera_id}/hangup", 204)
