"""DirectShow / kernel-streaming backend for the OV550 + OV5620 film scanner.

The vendor stack exposes the scanner as a DirectShow video capture filter
(``FilmScan.sys`` via USBCAMD2).  This backend talks to that filter:

* device discovery through ``ICreateDevEnum`` in the video input category,
* OV550 bridge register access through the vendor property set on
  ``IKsPropertySet`` (GUID ``{8A576281-DD2E-415D-97D9-0A7C97F0646E}``,
  property id 0, 40-byte payload),
* frame delivery through a ``Sample Grabber`` + ``Null Renderer`` graph.

comtypes does not ship DirectShow interfaces, so they are declared in this
module.  Only the vtable slots that are actually used have meaningful
signatures; the other slots keep their position with placeholder
``ctypes`` types so the vtable offsets stay correct.

COM is initialized (STA) by comtypes when it is imported, and uninitialized
by its ``atexit`` handler; this backend therefore does not call
``CoInitialize``/``CoUninitialize`` itself.  If a backend instance is used
from a thread other than the one that imported comtypes, COM must be
initialized on that thread by the caller, as usual for COM.
"""
from __future__ import annotations

import ctypes
import logging
import struct
import time
from ctypes import wintypes
from typing import Iterator, List, Optional, Tuple

import numpy as np
from comtypes import (
    COMError,
    COMMETHOD,
    GUID,
    HRESULT,
    IUnknown,
    CoCreateInstance,
)
from comtypes.automation import IDispatch, VARIANT

from .base import ScannerBackend, ScannerError

logger = logging.getLogger(__name__)

__all__ = ["KsDirectShowBackend"]

# ---------------------------------------------------------------------------
# Frame geometry (the capture filter's only video mode).
# ---------------------------------------------------------------------------
FRAME_WIDTH = 2592
FRAME_HEIGHT = 1680
FRAME_BYTES = FRAME_WIDTH * FRAME_HEIGHT * 3

# ---------------------------------------------------------------------------
# OV550 vendor property set.
# ---------------------------------------------------------------------------
VENDOR_PROPERTY_SET_GUID = GUID("{8A576281-DD2E-415D-97D9-0A7C97F0646E}")
# The 40-byte register payload embeds a KSPROPERTY header:
#   {GUID Set; ULONG Id; ULONG Flags; ULONG data[4]}
# where Flags is KSPROPERTY_TYPE_GET/SET and data = {value, register, path, 1}.
# path selects the driver transport: 0x80 = OV550 bridge register,
# 4 = sensor pseudo-register bank (SCCB).
VENDOR_PROPERTY_SET_GUID_BYTES = bytes.fromhex("8162578A2EDD5D4197D90A7C97F0646E")
VENDOR_PROPERTY_ID = 0
REGISTER_PAYLOAD_SIZE = 40
KSPROPERTY_TYPE_GET = 1
KSPROPERTY_TYPE_SET = 2
REGISTER_VALUE_OFFSET = 0x18
REGISTER_PATH_BRIDGE = 0x80
REGISTER_PATH_SCCB = 0x04

KSPROPERTY_SUPPORT_GET = 0x1
KSPROPERTY_SUPPORT_SET = 0x2

# ---------------------------------------------------------------------------
# DirectShow CLSIDs / GUIDs.
# ---------------------------------------------------------------------------
CLSID_SystemDeviceEnum = GUID("{62BE5D10-60EB-11D0-BD3B-00A0C911CE86}")
CLSID_VideoInputDeviceCategory = GUID("{860BB310-5D01-11D0-BD3B-00A0C911CE86}")
CLSID_FilterGraph = GUID("{E436EBB3-524F-11CE-9F53-0020AF0BA770}")
CLSID_SampleGrabber = GUID("{C1F400A0-3F08-11D3-9F0B-006008039E37}")
CLSID_NullRenderer = GUID("{C1F400A4-3F08-11D3-9F0B-006008039E37}")

MEDIATYPE_Video = GUID("{73646976-0000-0010-8000-00AA00389B71}")
MEDIASUBTYPE_RGB24 = GUID("{E436EB7D-524F-11CE-9F53-0020AF0BA770}")
FORMAT_VideoInfo = GUID("{05589F80-C356-11CE-BF01-00AA0055595A}")

PIN_DIRECTION_INPUT = 0
PIN_DIRECTION_OUTPUT = 1

FILTER_STATE_STOPPED = 0
FILTER_STATE_PAUSED = 1
FILTER_STATE_RUNNING = 2

_ole32 = ctypes.OleDLL("ole32")
_ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
_ole32.CoTaskMemFree.restype = None


# ---------------------------------------------------------------------------
# Plain Win32 / DirectShow structures.
# ---------------------------------------------------------------------------
class AM_MEDIA_TYPE(ctypes.Structure):
    """DirectShow ``AM_MEDIA_TYPE`` (strmif.h)."""

    _fields_ = [
        ("majortype", GUID),
        ("subtype", GUID),
        ("bFixedSizeSamples", wintypes.BOOL),
        ("bTemporalCompression", wintypes.BOOL),
        ("lSampleSize", wintypes.ULONG),
        ("formattype", GUID),
        ("pUnk", ctypes.POINTER(IUnknown)),
        ("cbFormat", wintypes.ULONG),
        ("pbFormat", ctypes.c_void_p),
    ]


class RECT(ctypes.Structure):
    """Win32 ``RECT``."""

    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    """Win32 ``BITMAPINFOHEADER`` (wingdi.h)."""

    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class VIDEOINFOHEADER(ctypes.Structure):
    """DirectShow ``VIDEOINFOHEADER`` (strmif.h)."""

    _fields_ = [
        ("rcSource", RECT),
        ("rcTarget", RECT),
        ("dwBitRate", wintypes.DWORD),
        ("dwBitErrorRate", wintypes.DWORD),
        ("AvgTimePerFrame", ctypes.c_longlong),
        ("bmiHeader", BITMAPINFOHEADER),
    ]


# ---------------------------------------------------------------------------
# DirectShow COM interfaces (declared locally; comtypes ships none of them).
# ---------------------------------------------------------------------------
class IKsPropertySet(IUnknown):
    """``IKsPropertySet`` (ksproxy.h) - kernel streaming property access."""

    _iid_ = GUID("{31EFAC30-515C-11D0-A9AA-00AA0061BE93}")
    _methods_ = [
        COMMETHOD(
            [], HRESULT, "Set",
            (["in"], ctypes.POINTER(GUID), "guidPropSet"),
            (["in"], wintypes.DWORD, "dwPropID"),
            (["in"], ctypes.POINTER(ctypes.c_ubyte), "pInstanceData"),
            (["in"], wintypes.DWORD, "cbInstanceData"),
            (["in"], ctypes.POINTER(ctypes.c_ubyte), "pPropData"),
            (["in"], wintypes.DWORD, "cbPropData"),
        ),
        COMMETHOD(
            [], HRESULT, "Get",
            (["in"], ctypes.POINTER(GUID), "guidPropSet"),
            (["in"], wintypes.DWORD, "dwPropID"),
            (["in"], ctypes.POINTER(ctypes.c_ubyte), "pInstanceData"),
            (["in"], wintypes.DWORD, "cbInstanceData"),
            (["in"], ctypes.POINTER(ctypes.c_ubyte), "pPropData"),
            (["in"], wintypes.DWORD, "cbPropData"),
            (["in"], ctypes.POINTER(wintypes.DWORD), "pcbReturned"),
        ),
        COMMETHOD(
            [], HRESULT, "QuerySupported",
            (["in"], ctypes.POINTER(GUID), "guidPropSet"),
            (["in"], wintypes.DWORD, "dwPropID"),
            (["in"], ctypes.POINTER(wintypes.DWORD), "pTypeSupport"),
        ),
    ]


class IEnumMediaTypes(IUnknown):
    """``IEnumMediaTypes`` (strmif.h)."""

    _iid_ = GUID("{89C31040-846B-11CE-97D3-00AA0055595A}")
    _methods_ = [
        COMMETHOD(
            [], HRESULT, "Next",
            (["in"], wintypes.ULONG, "cMediaTypes"),
            (["in"], ctypes.POINTER(ctypes.POINTER(AM_MEDIA_TYPE)), "ppMediaTypes"),
            (["in"], ctypes.POINTER(wintypes.ULONG), "pcFetched"),
        ),
        COMMETHOD([], HRESULT, "Skip", (["in"], wintypes.ULONG, "cMediaTypes")),
        COMMETHOD([], HRESULT, "Reset"),
        COMMETHOD([], HRESULT, "Clone", (["in"], ctypes.c_void_p, "ppEnum")),
    ]


class IPin(IUnknown):
    """``IPin`` (strmif.h)."""

    _iid_ = GUID("{56A86891-0AD4-11CE-B03A-0020AF0BA770}")
    _methods_ = [
        COMMETHOD(
            [], HRESULT, "Connect",
            (["in"], ctypes.c_void_p, "pReceivePin"),
            (["in"], ctypes.POINTER(AM_MEDIA_TYPE), "pmt"),
        ),
        COMMETHOD(
            [], HRESULT, "ReceiveConnection",
            (["in"], ctypes.c_void_p, "pConnector"),
            (["in"], ctypes.POINTER(AM_MEDIA_TYPE), "pmt"),
        ),
        COMMETHOD([], HRESULT, "Disconnect"),
        COMMETHOD([], HRESULT, "ConnectedTo", (["in"], ctypes.POINTER(ctypes.c_void_p), "pPin")),
        COMMETHOD([], HRESULT, "ConnectionMediaType", (["in"], ctypes.POINTER(AM_MEDIA_TYPE), "pmt")),
        COMMETHOD([], HRESULT, "QueryPinInfo", (["in"], ctypes.c_void_p, "pInfo")),
        COMMETHOD([], HRESULT, "QueryDirection", (["in"], ctypes.POINTER(ctypes.c_int), "pPinDir")),
        COMMETHOD([], HRESULT, "QueryId", (["in"], ctypes.POINTER(ctypes.c_wchar_p), "Id")),
        COMMETHOD([], HRESULT, "QueryAccept", (["in"], ctypes.POINTER(AM_MEDIA_TYPE), "pmt")),
        COMMETHOD(
            [], HRESULT, "EnumMediaTypes",
            (["in"], ctypes.POINTER(ctypes.POINTER(IEnumMediaTypes)), "ppEnum"),
        ),
        COMMETHOD(
            [], HRESULT, "QueryInternalConnections",
            (["in"], ctypes.POINTER(ctypes.c_void_p), "apPin"),
            (["in"], ctypes.POINTER(wintypes.ULONG), "nPin"),
        ),
        COMMETHOD([], HRESULT, "EndOfStream"),
        COMMETHOD([], HRESULT, "BeginFlush"),
        COMMETHOD([], HRESULT, "EndFlush"),
        COMMETHOD(
            [], HRESULT, "NewSegment",
            (["in"], ctypes.c_longlong, "tStart"),
            (["in"], ctypes.c_longlong, "tStop"),
            (["in"], ctypes.c_double, "dRate"),
        ),
    ]


class IEnumPins(IUnknown):
    """``IEnumPins`` (strmif.h)."""

    _iid_ = GUID("{56A86892-0AD4-11CE-B03A-0020AF0BA770}")
    _methods_ = [
        COMMETHOD(
            [], HRESULT, "Next",
            (["in"], wintypes.ULONG, "cPins"),
            (["in"], ctypes.POINTER(ctypes.POINTER(IPin)), "ppPins"),
            (["in"], ctypes.POINTER(wintypes.ULONG), "pcFetched"),
        ),
        COMMETHOD([], HRESULT, "Skip", (["in"], wintypes.ULONG, "cPins")),
        COMMETHOD([], HRESULT, "Reset"),
        COMMETHOD([], HRESULT, "Clone", (["in"], ctypes.c_void_p, "ppEnum")),
    ]


class IPersist(IUnknown):
    """``IPersist`` (objidl.h)."""

    _iid_ = GUID("{0000010C-0000-0000-C000-000000000046}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetClassID", (["in"], ctypes.POINTER(GUID), "pClassID")),
    ]


class IMediaFilter(IPersist):
    """``IMediaFilter`` (strmif.h)."""

    _iid_ = GUID("{56A86899-0AD4-11CE-B03A-0020AF0BA770}")
    _methods_ = [
        COMMETHOD([], HRESULT, "Stop"),
        COMMETHOD([], HRESULT, "Pause"),
        COMMETHOD([], HRESULT, "Run", (["in"], ctypes.c_longlong, "tStart")),
        COMMETHOD(
            [], HRESULT, "GetState",
            (["in"], wintypes.LONG, "dwMilliSecsTimeout"),
            (["in"], ctypes.POINTER(wintypes.LONG), "State"),
        ),
        COMMETHOD([], HRESULT, "SetSyncSource", (["in"], ctypes.c_void_p, "pClock")),
        COMMETHOD([], HRESULT, "GetSyncSource", (["in"], ctypes.POINTER(ctypes.c_void_p), "pClock")),
    ]


class IBaseFilter(IMediaFilter):
    """``IBaseFilter`` (strmif.h)."""

    _iid_ = GUID("{56A86895-0AD4-11CE-B03A-0020AF0BA770}")
    _methods_ = [
        COMMETHOD([], HRESULT, "EnumPins", (["in"], ctypes.POINTER(ctypes.POINTER(IEnumPins)), "ppEnum")),
        COMMETHOD(
            [], HRESULT, "FindPin",
            (["in"], ctypes.c_wchar_p, "Id"),
            (["in"], ctypes.POINTER(ctypes.POINTER(IPin)), "ppPin"),
        ),
    ]


class IPropertyBag(IUnknown):
    """``IPropertyBag`` (oaidl.h) - used for the moniker's FriendlyName."""

    _iid_ = GUID("{55272A00-42CB-11CE-8135-00AA004BB851}")
    _methods_ = [
        COMMETHOD(
            [], HRESULT, "Read",
            (["in"], ctypes.c_wchar_p, "pszPropName"),
            (["in"], ctypes.POINTER(VARIANT), "pVar"),
            (["in"], ctypes.c_void_p, "pErrorLog"),
        ),
        COMMETHOD(
            [], HRESULT, "Write",
            (["in"], ctypes.c_wchar_p, "pszPropName"),
            (["in"], ctypes.POINTER(VARIANT), "pVar"),
        ),
    ]


class IMoniker(IUnknown):
    """``IMoniker`` (objidl.h), flattened to the slots used here.

    ``BindToObject`` and ``BindToStorage`` declare their final ``void **``
    parameters as the concrete interface pointers we request; the ABI is
    identical to the raw ``void **``.
    """

    _iid_ = GUID("{0000000F-0000-0000-C000-000000000046}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetClassID", (["in"], ctypes.POINTER(GUID), "pClassID")),
        COMMETHOD([], HRESULT, "IsDirty"),
        COMMETHOD([], HRESULT, "Load", (["in"], ctypes.c_void_p, "pStm")),
        COMMETHOD(
            [], HRESULT, "Save",
            (["in"], ctypes.c_void_p, "pStm"),
            (["in"], wintypes.BOOL, "fClearDirty"),
        ),
        COMMETHOD([], HRESULT, "GetSizeMax", (["in"], ctypes.POINTER(ctypes.c_ulonglong), "pcbSize")),
        COMMETHOD(
            [], HRESULT, "BindToObject",
            (["in"], ctypes.c_void_p, "pbc"),
            (["in"], ctypes.c_void_p, "pmkToLeft"),
            (["in"], ctypes.POINTER(GUID), "riidResult"),
            (["in"], ctypes.POINTER(ctypes.POINTER(IBaseFilter)), "ppvResult"),
        ),
        COMMETHOD(
            [], HRESULT, "BindToStorage",
            (["in"], ctypes.c_void_p, "pbc"),
            (["in"], ctypes.c_void_p, "pmkToLeft"),
            (["in"], ctypes.POINTER(GUID), "riid"),
            (["in"], ctypes.POINTER(ctypes.POINTER(IPropertyBag)), "ppvObj"),
        ),
    ]


class IEnumMoniker(IUnknown):
    """``IEnumMoniker`` (objidl.h)."""

    _iid_ = GUID("{E431A0E4-0B7C-11D0-94F2-00A0C91EFB8B}")
    _methods_ = [
        COMMETHOD(
            [], HRESULT, "Next",
            (["in"], wintypes.ULONG, "celt"),
            (["in"], ctypes.POINTER(ctypes.POINTER(IMoniker)), "rgelt"),
            (["in"], ctypes.POINTER(wintypes.ULONG), "pceltFetched"),
        ),
        COMMETHOD([], HRESULT, "Skip", (["in"], wintypes.ULONG, "celt")),
        COMMETHOD([], HRESULT, "Reset"),
        COMMETHOD([], HRESULT, "Clone", (["in"], ctypes.c_void_p, "ppEnum")),
    ]


class ICreateDevEnum(IUnknown):
    """``ICreateDevEnum`` (dshow.h)."""

    _iid_ = GUID("{29840822-5B84-11D0-BD3B-00A0C911CE86}")
    _methods_ = [
        COMMETHOD(
            [], HRESULT, "CreateClassEnumerator",
            (["in"], ctypes.POINTER(GUID), "clsidDeviceClass"),
            (["in"], ctypes.POINTER(ctypes.POINTER(IEnumMoniker)), "ppEnumMoniker"),
            (["in"], wintypes.DWORD, "dwFlags"),
        ),
    ]


class ISampleGrabber(IUnknown):
    """``ISampleGrabber`` (qedit.h).

    ``GetCurrentBuffer`` declares its byte buffer as ``POINTER(c_ubyte)`` so
    that callers can pass either a ctypes array or ``None`` (size query).
    """

    _iid_ = GUID("{6B652FFF-11FE-4FCE-92AD-0266B5D7C78F}")
    _methods_ = [
        COMMETHOD([], HRESULT, "SetOneShot", (["in"], wintypes.BOOL, "OneShot")),
        COMMETHOD([], HRESULT, "SetMediaType", (["in"], ctypes.POINTER(AM_MEDIA_TYPE), "pType")),
        COMMETHOD([], HRESULT, "GetConnectedMediaType", (["in"], ctypes.POINTER(AM_MEDIA_TYPE), "pType")),
        COMMETHOD([], HRESULT, "SetBufferSamples", (["in"], wintypes.BOOL, "BufferThem")),
        COMMETHOD(
            [], HRESULT, "GetCurrentBuffer",
            (["in"], ctypes.POINTER(wintypes.LONG), "pBufferSize"),
            (["in"], ctypes.POINTER(ctypes.c_ubyte), "pBuffer"),
        ),
        COMMETHOD([], HRESULT, "GetCurrentSample", (["in"], ctypes.POINTER(ctypes.c_void_p), "ppSample")),
        COMMETHOD(
            [], HRESULT, "SetCallback",
            (["in"], ctypes.c_void_p, "pCallback"),
            (["in"], wintypes.LONG, "WhichMethodToCallback"),
        ),
    ]


class IFilterGraph(IUnknown):
    """``IFilterGraph`` (strmif.h)."""

    _iid_ = GUID("{56A8689F-0AD4-11CE-B03A-0020AF0BA770}")
    _methods_ = [
        COMMETHOD(
            [], HRESULT, "AddFilter",
            (["in"], ctypes.POINTER(IBaseFilter), "pFilter"),
            (["in"], ctypes.c_wchar_p, "pName"),
        ),
        COMMETHOD([], HRESULT, "RemoveFilter", (["in"], ctypes.POINTER(IBaseFilter), "pFilter")),
        COMMETHOD([], HRESULT, "EnumFilters", (["in"], ctypes.c_void_p, "ppEnum")),
        COMMETHOD(
            [], HRESULT, "FindFilterByName",
            (["in"], ctypes.c_wchar_p, "pName"),
            (["in"], ctypes.POINTER(ctypes.POINTER(IBaseFilter)), "ppFilter"),
        ),
        COMMETHOD(
            [], HRESULT, "ConnectDirect",
            (["in"], ctypes.POINTER(IPin), "ppinOut"),
            (["in"], ctypes.POINTER(IPin), "ppinIn"),
            (["in"], ctypes.POINTER(AM_MEDIA_TYPE), "pmt"),
        ),
        COMMETHOD([], HRESULT, "Reconnect", (["in"], ctypes.POINTER(IPin), "ppin")),
        COMMETHOD([], HRESULT, "Disconnect", (["in"], ctypes.POINTER(IPin), "ppin")),
        COMMETHOD([], HRESULT, "SetDefaultSyncSource"),
    ]


class IGraphBuilder(IFilterGraph):
    """``IGraphBuilder`` (strmif.h)."""

    _iid_ = GUID("{56A868A9-0AD4-11CE-B03A-0020AF0BA770}")
    _methods_ = [
        COMMETHOD(
            [], HRESULT, "Connect",
            (["in"], ctypes.POINTER(IPin), "ppinOut"),
            (["in"], ctypes.POINTER(IPin), "ppinIn"),
        ),
    ]


class IAMStreamConfig(IUnknown):
    """``IAMStreamConfig`` (strmif.h) - fallback source of media types."""

    _iid_ = GUID("{C6E13340-30AC-11D0-A18C-00A0C9118956}")
    _methods_ = [
        COMMETHOD([], HRESULT, "SetFormat", (["in"], ctypes.POINTER(AM_MEDIA_TYPE), "pmt")),
        COMMETHOD([], HRESULT, "GetFormat", (["in"], ctypes.POINTER(ctypes.POINTER(AM_MEDIA_TYPE)), "ppmt")),
        COMMETHOD(
            [], HRESULT, "GetNumberOfCapabilities",
            (["in"], ctypes.POINTER(ctypes.c_int), "piCount"),
            (["in"], ctypes.POINTER(ctypes.c_int), "piSize"),
        ),
        COMMETHOD(
            [], HRESULT, "GetStreamCaps",
            (["in"], ctypes.c_int, "iIndex"),
            (["in"], ctypes.POINTER(ctypes.POINTER(AM_MEDIA_TYPE)), "pmt"),
            (["in"], ctypes.POINTER(ctypes.c_ubyte), "pSCC"),
        ),
    ]


class IMediaControl(IDispatch):
    """``IMediaControl`` (control.h) - graph state control."""

    _iid_ = GUID("{56A868B1-0AD4-11CE-B03A-0020AF0BA770}")
    _methods_ = [
        COMMETHOD([], HRESULT, "Run"),
        COMMETHOD([], HRESULT, "Pause"),
        COMMETHOD([], HRESULT, "Stop"),
        COMMETHOD(
            [], HRESULT, "GetState",
            (["in"], wintypes.LONG, "msTimeout"),
            (["in"], ctypes.POINTER(wintypes.LONG), "pfs"),
        ),
    ]


# ---------------------------------------------------------------------------
# Small helpers.
# ---------------------------------------------------------------------------
def _format_hresult(exc: COMError) -> str:
    """Return ``HRESULT 0x........ (text)`` for a comtypes error."""
    code = exc.hresult & 0xFFFFFFFF
    text = exc.text or "no error text"
    return "HRESULT 0x%08X (%s)" % (code, text)


def _video_info_header(media_type: AM_MEDIA_TYPE) -> Optional[VIDEOINFOHEADER]:
    """Return the ``VIDEOINFOHEADER`` view of *media_type*, if it has one."""
    if media_type.formattype != FORMAT_VideoInfo or not media_type.pbFormat:
        return None
    if media_type.cbFormat < ctypes.sizeof(VIDEOINFOHEADER):
        return None
    return ctypes.cast(media_type.pbFormat, ctypes.POINTER(VIDEOINFOHEADER)).contents


def _copy_media_type(
    source: AM_MEDIA_TYPE,
) -> Tuple[AM_MEDIA_TYPE, Optional[ctypes.Array]]:
    """Deep-copy *source*, including its format block.

    Returns the copy and the format buffer.  The buffer must be kept alive
    for as long as the copied ``AM_MEDIA_TYPE.pbFormat`` is used.
    """
    copy = AM_MEDIA_TYPE()
    copy.majortype = source.majortype
    copy.subtype = source.subtype
    copy.bFixedSizeSamples = source.bFixedSizeSamples
    copy.bTemporalCompression = source.bTemporalCompression
    copy.lSampleSize = source.lSampleSize
    copy.formattype = source.formattype
    copy.pUnk = None
    copy.cbFormat = source.cbFormat
    copy.pbFormat = None
    format_buffer = None
    if source.cbFormat and source.pbFormat:
        format_buffer = (ctypes.c_ubyte * source.cbFormat)()
        ctypes.memmove(format_buffer, source.pbFormat, source.cbFormat)
        copy.pbFormat = ctypes.cast(format_buffer, ctypes.c_void_p)
    return copy, format_buffer


def _free_media_type(media_type_ptr: ctypes.POINTER(AM_MEDIA_TYPE)) -> None:
    """Free an ``AM_MEDIA_TYPE`` returned by DirectShow (CoTaskMem)."""
    if not media_type_ptr:
        return
    media_type = media_type_ptr.contents
    if media_type.pUnk:
        media_type.pUnk.Release()
    if media_type.pbFormat:
        _ole32.CoTaskMemFree(media_type.pbFormat)
    _ole32.CoTaskMemFree(media_type_ptr)


# ---------------------------------------------------------------------------
# Backend.
# ---------------------------------------------------------------------------
class KsDirectShowBackend(ScannerBackend):
    """Windows DirectShow/KS backend for the OV550 capture filter.

    Parameters
    ----------
    device_name:
        Case-insensitive substring of the capture filter's friendly name.
        Defaults to ``"35mm Film Scanner"``.
    allow_blank:
        Accept all-black frames instead of raising :class:`ScannerError`
        (useful when the lamp is intentionally off).
    """

    name = "ks-directshow"

    #: The vendor KS driver configures the sensor when it opens the stream.
    sensor_configured_by_driver = True

    #: Conservative frame period.  Measured on the Windows vendor driver: the
    #: Sample Grabber delivers ~2.2 unique fps and repeats a buffer about every
    #: third grab, while 0.30 s is its floor between grabs.  Freshness is
    #: therefore handled by Scanner's content-aware settling, which counts
    #: changed frames rather than grabs (there is no callback in this
    #: implementation to observe sample timestamps).
    _FRAME_INTERVAL = 0.30
    _GRAPH_START_TIMEOUT = 2.0

    def __init__(
        self,
        device_name: str = "35mm Film Scanner",
        allow_blank: bool = False,
    ) -> None:
        if not device_name:
            raise ValueError("device_name must not be empty")
        self._device_name = device_name
        self._allow_blank = allow_blank

        self._friendly_name: Optional[str] = None
        self._filter: Optional[IBaseFilter] = None
        self._ks_property_set: Optional[IKsPropertySet] = None
        self._grabber: Optional[ISampleGrabber] = None
        self._grabber_filter: Optional[IBaseFilter] = None
        self._null_renderer: Optional[IBaseFilter] = None
        self._graph: Optional[IGraphBuilder] = None
        self._control: Optional[IMediaControl] = None

        self._media_type: Optional[AM_MEDIA_TYPE] = None
        self._media_type_format: Optional[ctypes.Array] = None
        self._flip_vertical = True
        self._property_support: Optional[int] = None
        self._running = False
        self._stream_start_time = 0.0
        self._last_grab_time = 0.0

    # -- lifecycle ---------------------------------------------------------
    def open(self) -> None:
        """Find the capture filter and build the DirectShow graph.

        COM is already initialized on this thread by comtypes' import-time
        ``CoInitializeEx`` (STA); see the module docstring.
        """
        if self._filter is not None:
            raise ScannerError("DirectShow backend is already open")
        try:
            self._open_graph()
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        """Stop the graph, remove the filters and release every COM pointer."""
        if self._control is not None:
            try:
                self._control.Stop()
            except COMError as exc:
                logger.debug("IMediaControl.Stop during close failed: %s", _format_hresult(exc))
        if self._graph is not None:
            for filter_obj in (self._grabber_filter, self._null_renderer, self._filter):
                if filter_obj is None:
                    continue
                try:
                    self._graph.RemoveFilter(filter_obj)
                except COMError as exc:
                    logger.debug("IFilterGraph.RemoveFilter during close failed: %s", _format_hresult(exc))

        self._control = None
        self._grabber = None
        self._grabber_filter = None
        self._null_renderer = None
        self._ks_property_set = None
        self._filter = None
        self._graph = None

        self._media_type = None
        self._media_type_format = None
        self._property_support = None
        self._running = False
        self._stream_start_time = 0.0
        self._last_grab_time = 0.0

    def _open_graph(self) -> None:
        """Implementation of :meth:`open` (see there)."""
        logger.debug("Enumerating DirectShow video capture devices")
        self._filter = self._find_capture_filter()
        try:
            self._ks_property_set = self._filter.QueryInterface(IKsPropertySet)
        except COMError as exc:
            raise ScannerError(
                "Capture filter %r does not support IKsPropertySet: %s"
                % (self._friendly_name, _format_hresult(exc))
            ) from exc
        self._check_property_support()

        try:
            self._graph = CoCreateInstance(CLSID_FilterGraph, interface=IGraphBuilder)
        except COMError as exc:
            raise ScannerError(
                "Cannot create the DirectShow filter graph: %s" % _format_hresult(exc)
            ) from exc
        self._add_filter(self._filter, "OV550 capture")

        try:
            self._grabber_filter = CoCreateInstance(CLSID_SampleGrabber, interface=IBaseFilter)
        except COMError as exc:
            raise ScannerError(
                "Cannot create the DirectShow Sample Grabber (qedit.dll not registered?): %s"
                % _format_hresult(exc)
            ) from exc
        try:
            self._grabber = self._grabber_filter.QueryInterface(ISampleGrabber)
        except COMError as exc:
            raise ScannerError(
                "The DirectShow Sample Grabber has no ISampleGrabber interface: %s"
                % _format_hresult(exc)
            ) from exc

        capture_pin, media_type, media_format = self._select_capture_pin_and_type(self._filter)
        self._media_type = media_type
        self._media_type_format = media_format
        header = _video_info_header(media_type)
        if header is not None:
            # DirectShow RGB24 is bottom-up when biHeight is positive.
            self._flip_vertical = header.bmiHeader.biHeight > 0

        # Explicitly select the format. The vendor driver applies its OpenStream
        # register lists (camera power-up, sensor table) on the first bridge
        # write, which the format selection triggers - connecting alone does not.
        try:
            stream_config = capture_pin.QueryInterface(IAMStreamConfig)
            stream_config.SetFormat(ctypes.byref(media_type))
            logger.debug("IAMStreamConfig::SetFormat succeeded on the capture pin")
        except COMError as exc:
            logger.debug("IAMStreamConfig::SetFormat failed: %s", _format_hresult(exc))

        try:
            self._grabber.SetMediaType(ctypes.byref(media_type))
            self._grabber.SetBufferSamples(True)
            self._grabber.SetOneShot(False)
        except COMError as exc:
            raise ScannerError(
                "Cannot configure the DirectShow Sample Grabber: %s" % _format_hresult(exc)
            ) from exc

        self._add_filter(self._grabber_filter, "Sample Grabber")
        try:
            self._null_renderer = CoCreateInstance(CLSID_NullRenderer, interface=IBaseFilter)
        except COMError as exc:
            raise ScannerError(
                "Cannot create the DirectShow Null Renderer: %s" % _format_hresult(exc)
            ) from exc
        self._add_filter(self._null_renderer, "Null Renderer")

        grabber_input = self._find_pin(self._grabber_filter, PIN_DIRECTION_INPUT)
        grabber_output = self._find_pin(self._grabber_filter, PIN_DIRECTION_OUTPUT)
        renderer_input = self._find_pin(self._null_renderer, PIN_DIRECTION_INPUT)

        self._connect_pins(capture_pin, grabber_input, media_type)
        self._connect_pins(grabber_output, renderer_input, media_type)

        try:
            self._control = self._graph.QueryInterface(IMediaControl)
        except COMError as exc:
            raise ScannerError(
                "The DirectShow filter graph has no IMediaControl: %s" % _format_hresult(exc)
            ) from exc
        logger.info(
            "Opened DirectShow capture device %r as %dx%d RGB24",
            self._friendly_name,
            FRAME_WIDTH,
            FRAME_HEIGHT,
        )

    # -- bridge register access -------------------------------------------
    def _register_payload(self, flags: int, reg: int, value: int,
                          path: int = REGISTER_PATH_BRIDGE) -> ctypes.Array:
        """Build the 40-byte KSPROPERTY + register data payload."""
        return (ctypes.c_ubyte * REGISTER_PAYLOAD_SIZE).from_buffer_copy(
            struct.pack(
                "<16sIIIIII",
                VENDOR_PROPERTY_SET_GUID_BYTES,
                VENDOR_PROPERTY_ID,
                flags,
                value & 0xFFFFFFFF,
                reg & 0xFFFFFFFF,
                path,
                1,
            )
        )

    def write_bridge_register(self, reg: int, value: int) -> None:
        """Write one OV550 bridge register through the vendor property set."""
        self._require_open()
        if not 0 <= reg <= 0xFF or not 0 <= value <= 0xFF:
            raise ValueError(
                "bridge register and value must fit in one byte: 0x%X=0x%X"
                % (reg, value)
            )
        if self._ks_property_set is None:
            raise ScannerError("DirectShow backend has no IKsPropertySet")
        payload = self._register_payload(KSPROPERTY_TYPE_SET, reg, value)
        try:
            self._ks_property_set.Set(
                ctypes.byref(VENDOR_PROPERTY_SET_GUID),
                VENDOR_PROPERTY_ID,
                payload,
                REGISTER_PAYLOAD_SIZE,
                payload,
                REGISTER_PAYLOAD_SIZE,
            )
        except COMError as exc:
            raise ScannerError(
                "OV550 bridge register write 0x%02X=0x%02X failed: %s"
                % (reg & 0xFF, value & 0xFF, _format_hresult(exc))
            ) from exc

    def read_bridge_register(self, reg: int) -> int:
        """Read one OV550 bridge register through the vendor property set.

        The request is a KSPROPERTY with the GET flag submitted through
        ``IKsPropertySet::Get``; the driver overwrites data[0] with the value.
        """
        self._require_open()
        if self._ks_property_set is None:
            raise ScannerError("DirectShow backend has no IKsPropertySet")
        payload = self._register_payload(KSPROPERTY_TYPE_GET, reg, 0)
        returned = wintypes.DWORD(0)
        try:
            self._ks_property_set.Get(
                ctypes.byref(VENDOR_PROPERTY_SET_GUID),
                VENDOR_PROPERTY_ID,
                payload,
                REGISTER_PAYLOAD_SIZE,
                payload,
                REGISTER_PAYLOAD_SIZE,
                ctypes.byref(returned),
            )
        except COMError as exc:
            raise ScannerError(
                "OV550 bridge register read 0x%02X failed: %s" % (reg & 0xFF, _format_hresult(exc))
            ) from exc
        value = struct.unpack_from("<I", bytes(payload), REGISTER_VALUE_OFFSET)[0]
        if value > 0xFF:
            logger.debug("Bridge register 0x%02X read returned 0x%X", reg & 0xFF, value)
        return value

    # -- streaming ---------------------------------------------------------
    def start_stream(self) -> None:
        """Run the filter graph and wait until it reports the running state."""
        self._require_open()
        if self._running:
            logger.debug("start_stream() called while the stream is already running")
            return
        if self._control is None:
            raise ScannerError("DirectShow graph has no IMediaControl")
        try:
            self._control.Run()
        except COMError as exc:
            raise ScannerError("Cannot start the DirectShow stream: %s" % _format_hresult(exc)) from exc

        state = wintypes.LONG(0)
        deadline = time.monotonic() + self._GRAPH_START_TIMEOUT
        while time.monotonic() < deadline:
            try:
                self._control.GetState(100, ctypes.byref(state))
            except COMError as exc:
                logger.debug("IMediaControl.GetState failed: %s", _format_hresult(exc))
                break
            if state.value == FILTER_STATE_RUNNING:
                break
            time.sleep(0.02)
        else:
            logger.warning(
                "DirectShow graph did not report the running state within %.1f s",
                self._GRAPH_START_TIMEOUT,
            )

        self._stream_start_time = time.monotonic()
        self._last_grab_time = 0.0
        self._running = True

    def stop_stream(self) -> None:
        """Stop the filter graph."""
        if self._control is None or not self._running:
            self._running = False
            return
        try:
            self._control.Stop()
        except COMError as exc:
            logger.warning("IMediaControl.Stop failed: %s", _format_hresult(exc))
        self._running = False

    def grab_frame(
        self,
        timeout: float = 5.0,
        allow_blank: Optional[bool] = None,
    ) -> np.ndarray:
        """Return the next frame as an ``(1680, 2592, 3)`` RGB ``uint8`` array.

        The Sample Grabber has no callback here, so freshness is enforced by
        waiting at least one frame period after the stream started (or after
        the previous grab) before copying its buffer.
        """
        self._require_open()
        if self._grabber is None:
            raise ScannerError("DirectShow backend has no Sample Grabber")
        if not self._running:
            raise ScannerError("grab_frame() requires start_stream() to have been called")
        if allow_blank is None:
            allow_blank = self._allow_blank

        deadline = time.monotonic() + timeout
        earliest = max(self._stream_start_time, self._last_grab_time) + self._FRAME_INTERVAL
        size = wintypes.LONG(0)
        while True:
            size.value = 0
            try:
                self._grabber.GetCurrentBuffer(ctypes.byref(size), None)
            except COMError as exc:
                logger.debug("GetCurrentBuffer(size) failed while waiting: %s", _format_hresult(exc))
                size.value = 0
            now = time.monotonic()
            if size.value == FRAME_BYTES and now >= earliest:
                break
            if now >= deadline:
                raise ScannerError(
                    "Timed out after %.1f s waiting for a %dx%d RGB24 frame "
                    "(last Sample Grabber buffer size: %d bytes)"
                    % (timeout, FRAME_WIDTH, FRAME_HEIGHT, size.value)
                )
            time.sleep(0.01)

        buffer = (ctypes.c_ubyte * FRAME_BYTES)()
        size.value = FRAME_BYTES
        try:
            self._grabber.GetCurrentBuffer(ctypes.byref(size), buffer)
        except COMError as exc:
            raise ScannerError("ISampleGrabber::GetCurrentBuffer failed: %s" % _format_hresult(exc)) from exc
        self._last_grab_time = time.monotonic()
        if size.value != FRAME_BYTES:
            raise ScannerError(
                "Sample Grabber returned %d bytes, expected %d (%dx%d RGB24); "
                "check that the negotiated media type is 2592x1680 24-bit RGB"
                % (size.value, FRAME_BYTES, FRAME_WIDTH, FRAME_HEIGHT)
            )

        raw = np.frombuffer(buffer, dtype=np.uint8).reshape(FRAME_HEIGHT, FRAME_WIDTH, 3)
        if self._flip_vertical:
            raw = raw[::-1]
        frame = np.ascontiguousarray(raw[:, :, ::-1])  # DirectShow BGR -> RGB
        mean = float(frame.mean())
        if not allow_blank and mean < 1.0:
            raise ScannerError(
                "Captured frame is completely black (mean=%.3f). Check that the scanner "
                "lamp is on and that no other application holds the device; pass "
                "allow_blank=True to accept it." % mean
            )
        return frame

    # -- device discovery --------------------------------------------------
    def _find_capture_filter(self) -> IBaseFilter:
        """Enumerate the video input category and bind the matching filter."""
        try:
            device_enum = CoCreateInstance(CLSID_SystemDeviceEnum, interface=ICreateDevEnum)
        except COMError as exc:
            raise ScannerError(
                "Cannot create the DirectShow device enumerator: %s" % _format_hresult(exc)
            ) from exc

        enum_moniker = ctypes.POINTER(IEnumMoniker)()
        try:
            device_enum.CreateClassEnumerator(
                ctypes.byref(CLSID_VideoInputDeviceCategory),
                ctypes.byref(enum_moniker),
                0,
            )
        except COMError as exc:
            raise ScannerError(
                "Cannot enumerate DirectShow video capture devices: %s" % _format_hresult(exc)
            ) from exc
        if not enum_moniker:
            raise ScannerError(
                "No DirectShow video capture devices are present "
                "(is the 35mm Film Scanner connected?)"
            )

        seen: List[str] = []
        while True:
            moniker = ctypes.POINTER(IMoniker)()
            fetched = wintypes.ULONG(0)
            try:
                enum_moniker.Next(1, ctypes.byref(moniker), ctypes.byref(fetched))
            except COMError as exc:
                logger.debug("IEnumMoniker.Next failed: %s", _format_hresult(exc))
                break
            if not fetched.value or not moniker:
                break
            try:
                friendly_name = self._moniker_friendly_name(moniker)
            except COMError as exc:
                logger.debug("Cannot read the friendly name of a capture device: %s", _format_hresult(exc))
                continue
            if not friendly_name:
                seen.append("<unnamed>")
                continue
            seen.append(friendly_name)
            if self._device_name.lower() not in friendly_name.lower():
                continue

            filter_ptr = ctypes.POINTER(IBaseFilter)()
            try:
                moniker.BindToObject(
                    None,
                    None,
                    ctypes.byref(IBaseFilter._iid_),
                    ctypes.byref(filter_ptr),
                )
            except COMError as exc:
                raise ScannerError(
                    "Found capture device %r but cannot open it "
                    "(is it in use by another application?): %s"
                    % (friendly_name, _format_hresult(exc))
                ) from exc
            if not filter_ptr:
                raise ScannerError("Found capture device %r but got a NULL filter" % friendly_name)
            self._friendly_name = friendly_name
            logger.debug("Matched DirectShow capture device %r", friendly_name)
            return filter_ptr

        raise ScannerError(
            "No DirectShow capture device matching %r was found. Devices present: %s"
            % (self._device_name, ", ".join(seen) if seen else "<none>")
        )

    def _moniker_friendly_name(self, moniker: IMoniker) -> Optional[str]:
        """Read the ``FriendlyName`` property from a moniker's property bag."""
        bag = ctypes.POINTER(IPropertyBag)()
        moniker.BindToStorage(
            None,
            None,
            ctypes.byref(IPropertyBag._iid_),
            ctypes.byref(bag),
        )
        if not bag:
            return None
        variant = VARIANT()
        try:
            bag.Read("FriendlyName", ctypes.byref(variant), None)
            name = variant.value
        finally:
            variant.value = None  # VariantClear
        return name if isinstance(name, str) else None

    # -- pin / media type handling -----------------------------------------
    def _iter_pins(self, filter_obj: IBaseFilter) -> Iterator[IPin]:
        """Yield the pins of *filter_obj* (each holds a COM reference)."""
        enum_pins = ctypes.POINTER(IEnumPins)()
        try:
            filter_obj.EnumPins(ctypes.byref(enum_pins))
        except COMError as exc:
            raise ScannerError("Cannot enumerate DirectShow filter pins: %s" % _format_hresult(exc)) from exc
        if not enum_pins:
            return
        while True:
            pin = ctypes.POINTER(IPin)()
            fetched = wintypes.ULONG(0)
            try:
                enum_pins.Next(1, ctypes.byref(pin), ctypes.byref(fetched))
            except COMError as exc:
                logger.debug("IEnumPins.Next failed: %s", _format_hresult(exc))
                break
            if not fetched.value or not pin:
                break
            yield pin

    @staticmethod
    def _pin_direction(pin: IPin) -> int:
        direction = ctypes.c_int(0)
        pin.QueryDirection(ctypes.byref(direction))
        return int(direction.value)

    def _find_pin(self, filter_obj: IBaseFilter, direction: int) -> IPin:
        """Return the first pin of *filter_obj* with *direction*."""
        for pin in self._iter_pins(filter_obj):
            if self._pin_direction(pin) == direction:
                return pin
        kind = "input" if direction == PIN_DIRECTION_INPUT else "output"
        raise ScannerError("DirectShow filter has no %s pin" % kind)

    def _enumerate_media_types(
        self,
        pin: IPin,
    ) -> List[Tuple[AM_MEDIA_TYPE, Optional[ctypes.Array]]]:
        """Return the media types advertised by *pin* (deep copies)."""
        result: List[Tuple[AM_MEDIA_TYPE, Optional[ctypes.Array]]] = []
        enum_media = ctypes.POINTER(IEnumMediaTypes)()
        try:
            pin.EnumMediaTypes(ctypes.byref(enum_media))
        except COMError as exc:
            logger.debug("IPin.EnumMediaTypes failed: %s", _format_hresult(exc))
            return result
        if not enum_media:
            return result
        while True:
            media_type_ptr = ctypes.POINTER(AM_MEDIA_TYPE)()
            fetched = wintypes.ULONG(0)
            try:
                enum_media.Next(1, ctypes.byref(media_type_ptr), ctypes.byref(fetched))
            except COMError as exc:
                logger.debug("IEnumMediaTypes.Next failed: %s", _format_hresult(exc))
                break
            if not fetched.value or not media_type_ptr:
                break
            try:
                result.append(_copy_media_type(media_type_ptr.contents))
            finally:
                _free_media_type(media_type_ptr)
        return result

    def _media_types_from_stream_config(
        self,
        pin: IPin,
    ) -> List[Tuple[AM_MEDIA_TYPE, Optional[ctypes.Array]]]:
        """Return media types through ``IAMStreamConfig::GetStreamCaps``."""
        result: List[Tuple[AM_MEDIA_TYPE, Optional[ctypes.Array]]] = []
        try:
            config = pin.QueryInterface(IAMStreamConfig)
        except COMError:
            return result
        count = ctypes.c_int(0)
        size = ctypes.c_int(0)
        try:
            config.GetNumberOfCapabilities(ctypes.byref(count), ctypes.byref(size))
        except COMError as exc:
            logger.debug("IAMStreamConfig.GetNumberOfCapabilities failed: %s", _format_hresult(exc))
            return result
        if count.value <= 0:
            return result
        stream_caps = (ctypes.c_ubyte * max(size.value, 1))()
        for index in range(count.value):
            media_type_ptr = ctypes.POINTER(AM_MEDIA_TYPE)()
            try:
                config.GetStreamCaps(index, ctypes.byref(media_type_ptr), stream_caps)
            except COMError as exc:
                logger.debug("IAMStreamConfig.GetStreamCaps(%d) failed: %s", index, _format_hresult(exc))
                continue
            if not media_type_ptr:
                continue
            try:
                result.append(_copy_media_type(media_type_ptr.contents))
            finally:
                _free_media_type(media_type_ptr)
        return result

    @staticmethod
    def _is_target_media_type(media_type: AM_MEDIA_TYPE) -> bool:
        """True for a 2592x1680 24-bit uncompressed video media type."""
        if media_type.majortype != MEDIATYPE_Video:
            return False
        if media_type.formattype != FORMAT_VideoInfo:
            return False
        header = _video_info_header(media_type)
        if header is None:
            return False
        bitmap = header.bmiHeader
        return (
            bitmap.biWidth == FRAME_WIDTH
            and abs(bitmap.biHeight) == FRAME_HEIGHT
            and bitmap.biBitCount == 24
            and bitmap.biCompression == 0
        )

    def _select_capture_pin_and_type(
        self,
        filter_obj: IBaseFilter,
    ) -> Tuple[IPin, AM_MEDIA_TYPE, Optional[ctypes.Array]]:
        """Pick the output pin and 2592x1680 RGB24 media type to use."""
        pins = [
            pin
            for pin in self._iter_pins(filter_obj)
            if self._pin_direction(pin) == PIN_DIRECTION_OUTPUT
        ]
        if not pins:
            raise ScannerError("The capture filter has no output pin")

        fallback: Optional[Tuple[IPin, AM_MEDIA_TYPE, Optional[ctypes.Array]]] = None
        for pin in pins:
            candidates = self._enumerate_media_types(pin)
            candidates.extend(self._media_types_from_stream_config(pin))
            for media_type, format_buffer in candidates:
                if not self._is_target_media_type(media_type):
                    continue
                candidate = (pin, media_type, format_buffer)
                if media_type.subtype == MEDIASUBTYPE_RGB24:
                    return candidate
                if fallback is None:
                    fallback = candidate
        if fallback is not None:
            logger.warning("Using a 2592x1680 24-bit media type that is not labelled RGB24")
            return fallback
        raise ScannerError(
            "The capture filter does not advertise a %dx%d 24-bit RGB output media type"
            % (FRAME_WIDTH, FRAME_HEIGHT)
        )

    def _add_filter(self, filter_obj: IBaseFilter, name: str) -> None:
        """Add *filter_obj* to the graph, translating COM errors."""
        if self._graph is None:
            raise ScannerError("DirectShow backend is not open; call open() first")
        try:
            self._graph.AddFilter(filter_obj, name)
        except COMError as exc:
            raise ScannerError(
                "Cannot add %s to the DirectShow graph: %s" % (name, _format_hresult(exc))
            ) from exc

    def _connect_pins(self, output_pin: IPin, input_pin: IPin, media_type: AM_MEDIA_TYPE) -> None:
        """Connect two pins, falling back to ``ConnectDirect``."""
        if self._graph is None:
            raise ScannerError("DirectShow backend is not open; call open() first")
        try:
            self._graph.Connect(output_pin, input_pin)
            logger.debug("Connected DirectShow pins by media type negotiation")
            return
        except COMError as exc:
            logger.debug("IGraphBuilder.Connect failed (%s); trying ConnectDirect", _format_hresult(exc))
        try:
            self._graph.ConnectDirect(output_pin, input_pin, ctypes.byref(media_type))
        except COMError as exc:
            raise ScannerError("Cannot connect DirectShow pins: %s" % _format_hresult(exc)) from exc

    # -- misc --------------------------------------------------------------
    def _check_property_support(self) -> None:
        """Query the vendor property set support flags for diagnostics."""
        if self._ks_property_set is None:
            return
        supported = wintypes.DWORD(0)
        try:
            self._ks_property_set.QuerySupported(
                ctypes.byref(VENDOR_PROPERTY_SET_GUID),
                VENDOR_PROPERTY_ID,
                ctypes.byref(supported),
            )
        except COMError as exc:
            self._property_support = None
            logger.warning(
                "The OV550 vendor property set is not supported by IKsPropertySet (%s); "
                "bridge register access will fail",
                _format_hresult(exc),
            )
            return
        self._property_support = int(supported.value)
        if not (self._property_support & (KSPROPERTY_SUPPORT_GET | KSPROPERTY_SUPPORT_SET)):
            logger.warning(
                "IKsPropertySet reports no get/set support for the OV550 vendor property set "
                "(flags=0x%X)",
                self._property_support,
            )
        else:
            logger.debug("OV550 vendor property set support flags: 0x%X", self._property_support)

    def _require_open(self) -> None:
        if self._filter is None or self._graph is None:
            raise ScannerError("DirectShow backend is not open; call open() first")
