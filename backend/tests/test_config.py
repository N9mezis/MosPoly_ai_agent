from __future__ import annotations

from pathlib import Path

from app.core.config import ENV_FILE, REPO_ROOT, Settings


def test_env_file_is_bound_to_repo_root() -> None:
    assert ENV_FILE.is_absolute()
    assert ENV_FILE == REPO_ROOT / ".env"
    assert Settings.model_config["env_file"] == ENV_FILE
    # REPO_ROOT — корень репозитория, а не папка backend/.
    assert (REPO_ROOT / "backend" / "app" / "core" / "config.py").is_file()


def test_env_file_in_working_directory_is_ignored(tmp_path: Path, monkeypatch) -> None:
    for name in ("LOG_LEVEL", "DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / ".env").write_text(
        "LOG_LEVEL=FROM_CWD\nDATABASE_URL=postgresql+asyncpg://evil:evil@attacker/db\n",
        encoding="utf-8",
    )
    nested = tmp_path / "backend"
    nested.mkdir()
    (nested / ".env").write_text("LOG_LEVEL=FROM_CWD_NESTED\n", encoding="utf-8")

    for cwd in (tmp_path, nested):
        monkeypatch.chdir(cwd)
        settings = Settings()
        assert settings.log_level not in {"FROM_CWD", "FROM_CWD_NESTED"}
        assert "attacker" not in settings.database_url


def test_paths_resolve_from_repo_root_regardless_of_cwd(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    settings = Settings()
    assert (
        settings.resolve_path(Path("data/regulations")) == settings.repo_root / "data/regulations"
    )
