"""Run every test in an empty home folder.

solidify(), classify() and the Finder write below ~/.loom, so without this a test
run adds entries to the developer's real knowledge base. Only the embedding model
of the real configuration is used, read-only.
"""
import os
import tempfile
from pathlib import Path

import pytest
import yaml


def _configured_model(home: Path) -> str | None:
    for path in (os.environ.get("LOOM_CONFIG_FILE"), "loom.yaml", home / ".loom" / "loom.yaml"):
        if path and Path(path).is_file():
            data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
            return (data.get("embedding") or {}).get("model")
    return None


# At import time: loom reads the home folder as soon as it is imported.
_real_home = Path.home()
_model = os.environ.get("LOOM_EMBEDDING_MODEL") or _configured_model(_real_home)
_home = tempfile.TemporaryDirectory(prefix="loom-tests-", ignore_cleanup_errors=True)
for _key in [k for k in os.environ if k.startswith("LOOM_") and not k.startswith("LOOM_TEST_")]:
    del os.environ[_key]
os.environ.setdefault("HF_HOME", str(_real_home / ".cache" / "huggingface"))
os.environ["HOME"] = os.environ["USERPROFILE"] = _home.name
if _model:
    os.environ["LOOM_EMBEDDING_MODEL"] = str(Path(_model).expanduser() if _model.startswith("~") else _model)


@pytest.fixture(scope="session")
def embedding_model():
    """The configured embedding model. Without one, the tests that need it are skipped."""
    from loom.knowledge.rag.embedding import get_model

    try:
        return get_model()
    except (ImportError, OSError) as exc:
        if _model:
            raise  # configured but broken: a failure, not a reason to skip
        pytest.skip(f"no embedding model installed ({type(exc).__name__})")
