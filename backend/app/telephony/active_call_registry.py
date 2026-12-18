"""Transient in-memory registry mapping active call IDs to caller phone numbers for Deal Alerts."""

import threading

_LOCK = threading.Lock()
_ACTIVE_CALL_PHONES: dict[str, str] = {}
_MAX_ENTRIES = 2048


def register_active_call_phone(call_id: str | None, phone_number: str | None) -> None:
    """Associate an active internal or provider call_id with an E.164 phone number in memory."""
    cid = (call_id or "").strip()
    phone = (phone_number or "").strip()
    if not cid or not phone:
        return
    with _LOCK:
        if len(_ACTIVE_CALL_PHONES) >= _MAX_ENTRIES:
            oldest = next(iter(_ACTIVE_CALL_PHONES))
            _ACTIVE_CALL_PHONES.pop(oldest, None)
        _ACTIVE_CALL_PHONES[cid] = phone


def get_active_call_phone(*call_ids: str | None) -> str | None:
    """Look up the caller's E.164 phone number across one or more candidate call IDs."""
    with _LOCK:
        for raw_id in call_ids:
            cid = (raw_id or "").strip()
            if cid and cid in _ACTIVE_CALL_PHONES:
                return _ACTIVE_CALL_PHONES[cid]
    return None


def clear_active_call_phone(*call_ids: str | None) -> None:
    """Remove call IDs from the in-memory registry once the voice call ends."""
    with _LOCK:
        for raw_id in call_ids:
            cid = (raw_id or "").strip()
            if cid:
                _ACTIVE_CALL_PHONES.pop(cid, None)
