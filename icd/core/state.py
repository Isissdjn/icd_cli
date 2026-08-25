import json
import hashlib
import shutil
from pathlib import Path
from datetime import datetime, date
from typing import Optional


class StateManager:
    def __init__(self, project_path: Path):
        self.project_path = Path(project_path)
        self.icd_dir = self.project_path / ".icd"
        self.state_file = self.icd_dir / "state.json"

    def init(
        self,
        project_name: str,
        app_name: str,
        framework: str,
        database: str,
        auth: str,
        cicd: str,
    ) -> dict:
        self.icd_dir.mkdir(parents=True, exist_ok=True)
        style_map = {"ninja": "api-first", "drf": "api-first", "pure": "template"}
        state = {
            "icd_version": "1.0.0",
            "project": {
                "name": project_name,
                "app_name": app_name,
                "style": style_map.get(framework, "api-first"),
                "framework": framework,
                "database": database,
                "auth": auth,
                "created_at": datetime.utcnow().isoformat() + "Z",
            },
            "components": {
                "docker": {"enabled": False, "icd_managed": False, "checksum": None},
                "ci_cd": {"enabled": False, "provider": cicd or None, "checksum": None},
                "monitoring": {"enabled": False, "icd_managed": False, "checksum": None},
            },
            "generated_files": [],
            "tracking": {"models": None, "requirements": None, "has_tests": False},
        }
        self._write(state)
        return state

    def load(self) -> dict:
        if not self.state_file.exists():
            raise FileNotFoundError(
                "Aucun .icd/state.json trouvé. Lancez 'icd create --name <projet>' d'abord."
            )
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def save(self, state: dict) -> None:
        self._write(state)

    def register_file(self, state: dict, relative_path: str) -> dict:
        abs_path = self.project_path / relative_path
        if not abs_path.exists():
            return state

        checksum = self._checksum(abs_path)
        today = date.today().isoformat()

        for entry in state["generated_files"]:
            if entry["path"] == relative_path:
                entry["checksum"] = checksum
                entry["last_icd_update"] = today
                return state

        state["generated_files"].append({
            "path": relative_path,
            "checksum": checksum,
            "last_icd_update": today,
        })
        return state

    def get_tracking(self, state: dict) -> dict:
        return state.setdefault("tracking", {"models": None, "requirements": None, "has_tests": False})

    def set_known_models(self, state: dict, models: dict) -> dict:
        """models: {model_name: {"fields": [...], "relations": [...]}}"""
        self.get_tracking(state)["models"] = models
        return state

    def set_known_requirements(self, state: dict, requirements: list) -> dict:
        self.get_tracking(state)["requirements"] = requirements
        return state

    def set_has_tests(self, state: dict, has_tests: bool) -> dict:
        self.get_tracking(state)["has_tests"] = has_tests
        return state

    def is_modified(self, state: dict, relative_path: str) -> bool:
        abs_path = self.project_path / relative_path
        if not abs_path.exists():
            return False

        current = self._checksum(abs_path)
        for entry in state["generated_files"]:
            if entry["path"] == relative_path:
                return entry["checksum"] != current
        return False

    def backup(self, relative_path: str) -> Optional[Path]:
        abs_path = self.project_path / relative_path
        if not abs_path.exists():
            return None

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_dir = self.icd_dir / "backups" / timestamp
        backup_dir.mkdir(parents=True, exist_ok=True)

        dest = backup_dir / Path(relative_path).name
        shutil.copy2(abs_path, dest)
        return dest

    def write_config(self, project_name: str, app_name: str, model_name: str = "openai/gpt-oss-20b:free") -> None:
        config = {
            "llm_provider": "openrouter",
            "llm_model": model_name,
            "project_name": project_name,
            "app_name": app_name,
        }
        config_path = self.icd_dir / "config.yml"
        import yaml
        config_path.write_text(yaml.dump(config, default_flow_style=False), encoding="utf-8")

    def _checksum(self, path: Path) -> str:
        return hashlib.md5(path.read_bytes()).hexdigest()

    def _write(self, state: dict) -> None:
        self.icd_dir.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(state, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
