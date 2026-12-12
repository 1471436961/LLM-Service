from dataclasses import dataclass, field
import os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
MODEL_ID = "Qwen/Qwen2.5-7B-Instruct"
MODEL_REVISION = "a09a35458c702b33eeacc393d103063234e8bc28"
ENGINE_VERSION = "0.5.9"


@dataclass(frozen=True)
class Settings:
    profile: str = field(default_factory=lambda: os.getenv("BENCH_PROFILE", "optimized"))
    model: str = field(default_factory=lambda: os.getenv("MODEL_ID", MODEL_ID))
    revision: str = field(default_factory=lambda: os.getenv("MODEL_REVISION", MODEL_REVISION))
    data_dir: Path = field(default_factory=lambda: Path(os.getenv("DATA_DIR", ROOT / ".data")).resolve())
    fixture: bool = field(default_factory=lambda: os.getenv("LLM_CONTRACT_TEST") == "1")
    engine_url: str = field(default_factory=lambda: os.getenv("ENGINE_BASE_URL", "http://127.0.0.1:30001"))
    options: dict = field(init=False)

    def __post_init__(self):
        if self.profile not in {"baseline", "optimized"}:
            raise ValueError("BENCH_PROFILE must be baseline or optimized")
        config = yaml.safe_load((ROOT / "configs" / f"{self.profile}.yaml").read_text())
        config.update(repetition_penalty=1.0, top_p=1.0, top_k=-1)
        object.__setattr__(self, "options", config)
