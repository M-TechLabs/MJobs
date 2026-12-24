"""Create only the project's ignored local database secret, without printing it."""
import base64
import os
from pathlib import Path
import secrets
import stat
import sys
import tempfile

from services.documents import private_storage


ROOT = Path(__file__).resolve().parents[1]
_ENV_ACL_ERROR = (
    "Unable to restrict .env Windows permissions to the current user account; "
    "configuration was not used."
)


class PrivateConfigurationError(OSError):
    """Fixed, value-free configuration permission error safe for CLI output."""


def _restrict_descriptor(descriptor: int) -> None:
    if os.name == "nt":
        try:
            private_storage.restrict_file_descriptor_to_current_user(descriptor)
        except Exception:
            raise PrivateConfigurationError(_ENV_ACL_ERROR) from None
    elif hasattr(os, "fchmod"):
        os.fchmod(descriptor, 0o600)


def _restrict_existing_windows(destination: Path) -> None:
    try:
        info = os.lstat(destination)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0)
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
            return
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NOINHERIT", 0)
        descriptor = os.open(destination, flags)
        try:
            opened = os.fstat(descriptor)
            if ((opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)
                    or not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                    or getattr(opened, "st_file_attributes", 0)
                    & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
                raise PrivateConfigurationError(_ENV_ACL_ERROR)
            _restrict_descriptor(descriptor)
        finally:
            os.close(descriptor)
    except PrivateConfigurationError:
        raise
    except OSError:
        raise PrivateConfigurationError(_ENV_ACL_ERROR) from None


def initialize(path: Path | None = None, secret_factory=None, encryption_key_factory=None) -> bool:
    """Publish a complete private .env atomically and only if no file exists."""
    destination = Path(path) if path is not None else ROOT / ".env"
    if os.path.lexists(destination):
        if os.name == "nt":
            _restrict_existing_windows(destination)
        return False

    factory = secret_factory or secrets.token_urlsafe
    key_factory = encryption_key_factory or secrets.token_bytes
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f"{destination.name}.init-", suffix=".tmp", dir=destination.parent
    )
    temporary = Path(temporary_name)
    try:
        _restrict_descriptor(descriptor)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            descriptor = -1
            key = key_factory(32)
            if not isinstance(key, bytes) or len(key) != 32:
                raise ValueError("Credential encryption key generator returned invalid key material")
            stream.write("POSTGRES_PASSWORD=" + factory(32) + "\n")
            stream.write("MJOBS_CREDENTIAL_ENCRYPTION_KEY=" +
                         base64.urlsafe_b64encode(key).decode("ascii") + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        try:
            # A same-directory hard link is atomic create-if-absent: unlike replace,
            # it cannot overwrite configuration installed by a concurrent writer.
            os.link(temporary, destination)
        except FileExistsError:
            return False
        return True
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)


def main() -> int:
    try:
        created = initialize()
    except PrivateConfigurationError as error:
        print(str(error), file=sys.stderr)
        return 2
    if created:
        print("Created project-local ignored .env")
    else:
        print("Existing .env preserved")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
