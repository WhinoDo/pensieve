"""Never let test imports or missing-provider tests touch personal data/providers."""
import atexit
import os
from pathlib import Path
import sys
import tempfile

import pytest

_test_storage = tempfile.TemporaryDirectory(prefix='pensieve-tests-default-')
os.environ['PENSIEVE_DB'] = os.path.join(_test_storage.name, 'default.db')
os.environ['PENSIEVE_LITE_REGISTRY_PATH'] = os.path.join(_test_storage.name, 'lite-stores.json')


def _cleanup_default_app():
    # Windows cannot remove the synthetic SQLite file while the module's
    # default application still holds its connection.
    module = sys.modules.get("server.main")
    app = getattr(module, "app", None)
    database = getattr(getattr(app, "state", None), "db", None)
    if database is not None and Path(database.path).resolve() == Path(_test_storage.name, "default.db").resolve():
        database.close()
    _test_storage.cleanup()


atexit.register(_cleanup_default_app)


@pytest.fixture(autouse=True)
def isolated_model_environment(monkeypatch, tmp_path_factory):
    for key in ('PENSIEVE_LLM_API_KEY', 'LLM_API_KEY', 'PENSIEVE_LLM_BASE_URL', 'LLM_BASE_URL'):
        monkeypatch.delenv(key, raising=False)
    isolated_reg = tmp_path_factory.mktemp('pensieve-lite-reg') / 'lite-stores.json'
    monkeypatch.setenv('PENSIEVE_LITE_REGISTRY_PATH', str(isolated_reg))
