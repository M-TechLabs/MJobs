"""Composition boundary for reviewed receipt and runtime adapters; no live CLI.

The default verifier is unavailable until the separately owned activation-receipt
module is integrated. Injected authorities are for trusted application wiring or
fixtures only; candidate JSON must never select a verifier or approval store.
"""
from lifecycle import Contract, Held, Pool, SharedPair


def prepare_pool(*, adapter, inputs: dict, consumption_directory, stop_at: float,
                 authority=None):
    """Verify receipts, construct exact contracts, burn release, then acquire pool.

    Inputs include fresh authenticated main/fast-lane observations and trusted
    approval objects. The adapter must be constructed without side effects.
    Failure after nonce consumption never rolls it back: reconcile externally.
    This does not implement Docker/GitHub adapters or authorize activation.
    """
    try:
        if authority is None:
            from tools.local_runner import activation_receipts as authority
        values = authority.activation_contract(**inputs)
        pair = SharedPair(**values["shared_pair"])
        contract = Contract(**values["contract"], shared_pair=pair)
        contract.validate(inputs["now"], inputs["main_sha"])
        # Recover acquires a durable journal lock, so consume before even that
        # first mutation, not merely before container creation/registration.
        authority.consume_release(consumption_directory,
                                  authority.receipt_digest(inputs["release"]),
                                  inputs["release"]["nonce"])
        return Pool(adapter, contract, stop_at=stop_at)
    except Exception:  # noqa: BLE001 - never forward receipt or credential details
        raise Held("activation composition unavailable or refused; external reconciliation required") from None
