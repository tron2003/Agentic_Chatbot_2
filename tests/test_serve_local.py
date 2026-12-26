"""The eval server may use a database on this computer, never a remote one."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

NEON = "postgresql://u:p@ep-x-pooler.ap-southeast-1.aws.neon.tech/db?sslmode=require"
LOCAL = "postgresql://u:p@localhost:5432/chatbot"


@pytest.fixture
def serve_local():
    spec = importlib.util.spec_from_file_location("serve_local", Path(__file__).parents[1] / "evals" / "serve_local.py")
    module = importlib.util.module_from_spec(spec)
    before = dict(os.environ)
    spec.loader.exec_module(module)
    assert dict(os.environ) == before  # importing it must not change the environment of the tests after this one
    return module


@pytest.mark.parametrize(("uri", "local"), [
    (LOCAL, True),
    ("postgresql://u:p@127.0.0.1/chatbot", True),
    (NEON, False),
    ("postgresql://u:p@localhost.evil.example/db", False),
    ("postgresql://u:p@localhost:5432,db.example:5432/x", False),
    ("postgresql://u:p@localhost/x?host=db.example", False),
    ("", False), (None, False),
])
def test_only_a_database_on_this_computer_is_local(serve_local, uri, local):
    assert serve_local.is_local(uri) is local


def test_env_file_database_is_used_only_when_local(serve_local, monkeypatch, tmp_path):
    monkeypatch.setattr(serve_local, "ROOT", tmp_path)
    monkeypatch.delenv("DB_URI", raising=False)
    (tmp_path / ".env").write_text(f"DB_URI={NEON}\n", encoding="utf-8")
    assert serve_local.local_only("DB_URI") == ""
    (tmp_path / ".env").write_text(f"DB_URI={LOCAL}\n", encoding="utf-8")
    assert serve_local.local_only("DB_URI") == LOCAL
