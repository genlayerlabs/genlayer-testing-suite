# Logging

| Logger | Created in | Default |
|---|---|---|
| `gltest` | `gltest/logging.py` | disabled, with a `NullHandler`, so the framework never prints into a test run |
| `gltest_cli` | `gltest_cli/logging.py` | `INFO` to stderr with colored levels: the plugin's own messages to the user |

## Enabling `gltest`

From a test or `conftest.py`, without touching the framework:

```python
import logging

logger = logging.getLogger("gltest")
logger.disabled = False
logger.setLevel(logging.DEBUG)
handler = logging.StreamHandler()
handler.setFormatter(logging.Formatter("%(name)s - %(levelname)s - %(message)s"))
logger.addHandler(handler)
```

`uv run gltest -o log_cli=true --log-cli-level=DEBUG` shows the same output through pytest, once the logger is enabled

## Adding Log Calls

1. Get the logger with `from gltest.logging import logger`, or `from gltest_cli.logging import logger` in `gltest_cli/`,
   never `logging.getLogger(__name__)`
2. Never log private keys or signed raw transactions
3. Do not commit a change to the default level or `disabled` flag in `gltest/logging.py`
