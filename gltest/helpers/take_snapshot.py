from collections.abc import Callable
from dataclasses import dataclass

from gltest.clients import get_gl_provider
from gltest.exceptions import HelperError, InvalidSnapshotError


@dataclass
class SnapshotRestorer:
    """Class responsible for restoring blockchain state to a snapshot."""

    restore: Callable[[], None]
    snapshot_id: int


def take_snapshot() -> SnapshotRestorer:
    """
    Take a snapshot of the current blockchain state and return a function to restore the state and the snapshot ID.
    """
    provider = get_gl_provider()
    response = provider.make_request(method="sim_createSnapshot", params=[])
    snapshot_id = response.get("result")
    if not isinstance(snapshot_id, int):
        raise HelperError(
            f"sim_createSnapshot should return an int, got response {response!r}"
        )

    def restore() -> None:
        response = provider.make_request(
            method="sim_restoreSnapshot", params=[snapshot_id]
        )
        reverted = response.get("result")

        if not isinstance(reverted, bool):
            raise HelperError(
                f"sim_restoreSnapshot should return a bool, got response {response!r}"
            )

        if not reverted:
            raise InvalidSnapshotError("")

    return SnapshotRestorer(restore=restore, snapshot_id=snapshot_id)
