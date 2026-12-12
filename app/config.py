"""Runtime configuration, read from environment variables (.env via python-dotenv).

Nothing here falls back to a model name: if MODEL_CLASSIFIER / MODEL_REASONER are unset,
code that needs them raises ConfigError.
"""

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent

load_dotenv(PROJECT_ROOT / ".env", override=False)


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    database_url: str
    llm_provider: str
    model_classifier: str | None
    model_reasoner: str | None
    token_budget_per_request: int
    sandbox_path: Path
    worktrees_dir: Path

    def require_models(self) -> tuple[str, str]:
        if not self.model_classifier or not self.model_reasoner:
            raise ConfigError("MODEL_CLASSIFIER and MODEL_REASONER must be set in .env")
        return self.model_classifier, self.model_reasoner


def get_settings() -> Settings:
    return Settings(
        database_url=os.environ.get("DATABASE_URL", "sqlite:///app.db"),
        llm_provider=os.environ.get("LLM_PROVIDER", "groq"),
        model_classifier=os.environ.get("MODEL_CLASSIFIER") or None,
        model_reasoner=os.environ.get("MODEL_REASONER") or None,
        token_budget_per_request=int(os.environ.get("TOKEN_BUDGET_PER_REQUEST", "200000")),
        sandbox_path=Path(os.environ.get("SANDBOX_PATH", PROJECT_ROOT / "sandbox_app")),
        worktrees_dir=Path(os.environ.get("WORKTREES_DIR", PROJECT_ROOT / "worktrees")),
    )
