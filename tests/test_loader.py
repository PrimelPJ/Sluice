from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

HEADER = {"Data": [{"VarCharValue": c} for c in
                   ("product_id", "bucket_hour", "open", "high", "low", "close", "volume", "tick_count")]}


def _row(product, close="101.5"):
    vals = [product, "2024-05-01 12:00:00.000", "100", "102", "99.5", close, "1234.5", "60"]
    return {"Data": [{"VarCharValue": v} for v in vals]}


def _setup(h, pages, states=("SUCCEEDED",)):
    athena = MagicMock()
    athena.start_query_execution.return_value = {"QueryExecutionId": "q-1"}
    athena.get_query_execution.side_effect = [
        {"QueryExecution": {"Status": {"State": s, "StateChangeReason": "boom"}}} for s in states
    ]
    athena.get_paginator.return_value.paginate.return_value = [
        {"ResultSet": {"Rows": rows}} for rows in pages
    ]
    table = MagicMock()
    dynamo = MagicMock()
    dynamo.Table.return_value = table
    batch = table.batch_writer.return_value.__enter__.return_value
    return athena, dynamo, batch


def test_loader_drops_header_only_from_first_page_and_writes_items():
    from loader import handler as h

    athena, dynamo, batch = _setup(
        h, [[HEADER, _row("BTC-USD")], [_row("ETH-USD", close="3000.25")]]
    )
    with patch.object(h, "_athena", athena), patch.object(h, "_dynamo", dynamo):
        result = h.handler({}, None)

    assert result == {"written": 2, "query_id": "q-1"}
    items = [c.kwargs["Item"] for c in batch.put_item.call_args_list]
    assert [i["pk"] for i in items] == ["PRODUCT#BTC-USD", "PRODUCT#ETH-USD"]
    assert all(i["sk"] == "SNAPSHOT#LATEST" for i in items)
    assert items[1]["close"] == Decimal("3000.25")
    assert isinstance(items[0]["volume"], Decimal)
    assert items[0]["tick_count"] == 60


@pytest.mark.parametrize("state", ["FAILED", "CANCELLED"])
def test_loader_raises_and_writes_nothing_when_query_fails(state):
    from loader import handler as h

    athena, dynamo, batch = _setup(h, [[HEADER, _row("BTC-USD")]], states=(state,))
    with patch.object(h, "_athena", athena), patch.object(h, "_dynamo", dynamo):
        with pytest.raises(RuntimeError, match=state):
            h.handler({}, None)

    batch.put_item.assert_not_called()
    dynamo.Table.assert_not_called()


def test_loader_times_out_when_query_never_finishes(monkeypatch):
    from loader import handler as h

    monkeypatch.setattr(h, "_MAX_POLLS", 3)
    monkeypatch.setattr(h.time, "sleep", lambda _s: None)
    athena, dynamo, batch = _setup(h, [], states=("RUNNING",) * 3)
    with patch.object(h, "_athena", athena), patch.object(h, "_dynamo", dynamo):
        with pytest.raises(TimeoutError):
            h.handler({}, None)

    batch.put_item.assert_not_called()


def test_loader_polls_until_query_succeeds(monkeypatch):
    from loader import handler as h

    monkeypatch.setattr(h.time, "sleep", lambda _s: None)
    athena, dynamo, batch = _setup(
        h, [[HEADER, _row("BTC-USD")]], states=("QUEUED", "RUNNING", "SUCCEEDED")
    )
    with patch.object(h, "_athena", athena), patch.object(h, "_dynamo", dynamo):
        assert h.handler({}, None)["written"] == 1
    assert athena.get_query_execution.call_count == 3
