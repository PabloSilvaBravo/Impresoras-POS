"""Cada Print-Job pide una cara (1-dic-2026, regla de Pablo: la Brother se atasca en doble cara)."""
from app.ipp_client import _attr, _build_print_job_request, TAG_JOB_ATTRS, TAG_END_ATTRS, TAG_INTEGER, TAG_KEYWORD


def test_cada_trabajo_pide_una_cara_en_los_atributos_del_trabajo():
    for copias in (1, 3):
        req = _build_print_job_request("ipp://192.0.2.1:631/ipp/print", b"%PDF-1.4", copies=copias, document_format="image/jpeg")
        grupo = (bytes([TAG_JOB_ATTRS])
                 + _attr(TAG_INTEGER, b"copies", copias.to_bytes(4, "big"))
                 + _attr(TAG_KEYWORD, b"sides", b"one-sided")
                 + bytes([TAG_END_ATTRS]))
        assert grupo in req
        assert b"two-sided" not in req
