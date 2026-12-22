from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from webskrap.driver import targets


async def test_startup_tab_is_replaced_and_restored_tabs_stay() -> None:
    open_targets = [
        {"targetId": "start", "type": "page", "url": "about:blank"},
        {"targetId": "restored", "type": "page", "url": "https://example.com/"},
        {"targetId": "worker", "type": "service_worker", "url": "about:blank"},
    ]
    counts = []

    async def send(method, params=None):
        if method == "Target.createTarget":
            open_targets.append({"targetId": "new", "type": "page", "url": params["url"]})
        elif method == "Target.closeTarget":
            open_targets[:] = [t for t in open_targets if t["targetId"] != params["targetId"]]
        counts.append(len(open_targets))
        return {"targetInfos": list(open_targets)}

    connection = AsyncMock()
    connection.send = AsyncMock(side_effect=send)
    await targets.replace_startup_tab(connection)

    assert [t["targetId"] for t in open_targets] == ["restored", "worker", "new"]
    assert min(counts) >= 3


def test_pointer_is_saved_per_page_and_dropped_with_closed_pages(tmp_path: Path) -> None:
    path = tmp_path / targets.POINTER_FILE

    targets.save_pointer(path, "a", (10.0, 20.5), {"a", "b"})
    targets.save_pointer(path, "b", (3.0, 4.0), {"a", "b"})
    targets.save_pointer(path, "b", (5.0, 6.0), {"b"})

    assert targets.saved_pointer(path, "a") is None
    assert targets.saved_pointer(path, "b") == (5.0, 6.0)


@pytest.mark.parametrize(
    "content", ["not json", "[]", '{"a": [1]}', '{"a": ["x", 2]}', '{"a": [1, NaN]}']
)
def test_invalid_saved_pointer_is_ignored(tmp_path: Path, content: str) -> None:
    path = tmp_path / targets.POINTER_FILE
    path.write_text(content, encoding="utf-8")

    assert targets.saved_pointer(path, "a") is None
