"""Import the bundled visitor notification blueprint on request."""

from contextlib import suppress
from pathlib import Path
from stat import S_ISREG
from tempfile import NamedTemporaryFile

from homeassistant.core import HomeAssistant

from .const import DOMAIN

_BUNDLED_BLUEPRINT = Path(__file__).with_name("blueprints") / "visitor.yaml"


async def async_install_blueprint(hass: HomeAssistant) -> bool:
    """Return whether the bundled blueprint is present at the import path."""
    destination = Path(
        hass.config.path("blueprints", "automation", DOMAIN, "visitor.yaml")
    )
    return await hass.async_add_executor_job(_install_blueprint, destination)


def _install_blueprint(destination: Path) -> bool:
    try:
        contents = _BUNDLED_BLUEPRINT.read_bytes()
        with suppress(FileNotFoundError):
            return _matches_blueprint(destination, contents)

        destination.parent.mkdir(parents=True, exist_ok=True)
        # Publish the complete file atomically with an exclusive hard link.
        with NamedTemporaryFile(dir=destination.parent) as staged:
            staged.write(contents)
            staged.flush()
            try:
                destination.hardlink_to(staged.name)
            except FileExistsError:
                return _matches_blueprint(destination, contents)
        return True
    except OSError:
        return False


def _matches_blueprint(destination: Path, contents: bytes) -> bool:
    return S_ISREG(destination.lstat().st_mode) and destination.read_bytes() == contents
