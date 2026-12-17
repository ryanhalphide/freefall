"""Accessibility (AX) helpers: read the element under a point, press it.

Reading needs the Accessibility permission. All calls fail soft (return None)
so the agent keeps working from pixels when AX is unavailable.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class AXElement:
    role: str = ""
    title: str = ""
    description: str = ""
    value: str = ""
    x: float = 0.0
    y: float = 0.0
    w: float = 0.0
    h: float = 0.0
    ref: object = None

    def label(self) -> str:
        name = self.title or self.description or self.value
        name = (name or "").replace("\n", " ")[:60]
        return f"{self.role.removeprefix('AX') or 'element'} {name!r}".strip()


def _attr(AS, elem, name):
    try:
        err, val = AS.AXUIElementCopyAttributeValue(elem, name, None)
    except Exception:
        return None
    return val if err == 0 else None


def _describe(AS, elem) -> AXElement:
    out = AXElement(ref=elem)
    for field, attr in (
        ("role", "AXRole"),
        ("title", "AXTitle"),
        ("description", "AXDescription"),
        ("value", "AXValue"),
    ):
        v = _attr(AS, elem, attr)
        if isinstance(v, (str, int, float)):
            setattr(out, field, str(v))
    pos = _attr(AS, elem, "AXPosition")
    size = _attr(AS, elem, "AXSize")
    try:
        if pos is not None:
            ok, p = AS.AXValueGetValue(pos, AS.kAXValueCGPointType, None)
            if ok:
                out.x, out.y = float(p.x), float(p.y)
        if size is not None:
            ok, s = AS.AXValueGetValue(size, AS.kAXValueCGSizeType, None)
            if ok:
                out.w, out.h = float(s.width), float(s.height)
    except Exception:
        pass
    return out


def element_chain(gx: float, gy: float, depth: int = 4) -> list[AXElement]:
    """The element at a global point plus up to `depth` ancestors."""
    try:
        import ApplicationServices as AS
    except Exception:
        return []
    try:
        system = AS.AXUIElementCreateSystemWide()
        err, elem = AS.AXUIElementCopyElementAtPosition(system, gx, gy, None)
    except Exception:
        return []
    if err != 0 or elem is None:
        return []
    chain = [_describe(AS, elem)]
    cur = elem
    for _ in range(depth):
        cur = _attr(AS, cur, "AXParent")
        if cur is None:
            break
        d = _describe(AS, cur)
        if d.role in {"AXApplication"}:
            break
        chain.append(d)
    return chain


def press(element: AXElement) -> bool:
    """AXPress the element (live mode only). True on success."""
    try:
        import ApplicationServices as AS

        return AS.AXUIElementPerformAction(element.ref, "AXPress") == 0
    except Exception:
        return False


def is_trusted() -> bool:
    try:
        import ApplicationServices as AS

        return bool(AS.AXIsProcessTrusted())
    except Exception:
        return False


@dataclass
class FinderWindow:
    title: str = ""
    document: str = ""  # folder path from AXDocument, "" when unknown
    x: float = 0.0
    y: float = 0.0
    w: float = 0.0
    h: float = 0.0
    ref: object = None

    @property
    def key(self) -> tuple:
        return (self.title, self.document, round(self.x), round(self.y), round(self.w), round(self.h))


def finder_windows() -> list[FinderWindow]:
    """Every Finder window (title + AXDocument folder path), fail-soft [].

    Cross-run reuse: a Downloads window from an earlier run (or Ryan's own)
    must be raised, not duplicated. AXDocument is a file:// URL for folder
    windows; title alone is the fallback match.
    """
    try:
        import ApplicationServices as AS
        from AppKit import NSWorkspace
        from urllib.parse import unquote, urlparse
    except Exception:
        return []
    try:
        finder = next(
            (a for a in NSWorkspace.sharedWorkspace().runningApplications()
             if a.bundleIdentifier() == "com.apple.finder"),
            None,
        )
        if finder is None:
            return []
        app = AS.AXUIElementCreateApplication(finder.processIdentifier())
        wins = _attr(AS, app, "AXWindows") or []
        out = []
        for w in wins:
            d = _describe(AS, w)
            doc = _attr(AS, w, "AXDocument")
            path = ""
            if isinstance(doc, str) and doc:
                path = unquote(urlparse(doc).path) if doc.startswith("file:") else doc
            out.append(FinderWindow(title=d.title, document=path.rstrip("/"),
                                    x=d.x, y=d.y, w=d.w, h=d.h, ref=w))
        return out
    except Exception:
        return []


def raise_window(win: FinderWindow) -> bool:
    try:
        import ApplicationServices as AS
        AS.AXUIElementSetAttributeValue(win.ref, "AXMain", True)
        return AS.AXUIElementPerformAction(win.ref, "AXRaise") == 0
    except Exception:
        return False


def close_window(win: FinderWindow) -> bool:
    """Close via the window's AX close button (never a key chord)."""
    try:
        import ApplicationServices as AS
        btn = _attr(AS, win.ref, "AXCloseButton")
        return btn is not None and AS.AXUIElementPerformAction(btn, "AXPress") == 0
    except Exception:
        return False
