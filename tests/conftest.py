from __future__ import annotations

from typing import Callable
from unittest.mock import Mock

import pytest


@pytest.fixture
def mock_paginator(mocker) -> Callable[[Mock, dict[str, list[dict]]], Mock]:
    def _configure(client: Mock, pages_by_operation: dict[str, list[dict]]) -> Mock:
        def get_paginator(operation: str) -> Mock:
            paginator = mocker.Mock()
            paginator.paginate.return_value = pages_by_operation.get(operation, [])
            return paginator

        client.get_paginator.side_effect = get_paginator
        return client

    return _configure
