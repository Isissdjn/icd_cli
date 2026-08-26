import os
import json
import time
from pathlib import Path
from typing import Optional

import yaml
from dotenv import load_dotenv
from openai import OpenAI
from openai import RateLimitError

load_dotenv()

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# Variantes ":free" d'OpenRouter — coût nul, seulement rate-limitées.
# Vérifiées présentes sur /api/v1/models. Si OpenRouter retire une variante de
# son catalogue, mettez à jour ces identifiants (ou passez-en un autre via
# .icd/config.yml: llm_model).
#
# 2026-08-26 : "openai/gpt-oss-20b:free" et "nvidia/nemotron-3-ultra-550b-a55b:free"
# ont disparu du catalogue gratuit (passés payants / retirés) — icd create et
# icd explain échouaient réellement avec ces identifiants. Remplacé par
# "dots-studio/dots-3-note-preview:free", verifié en conditions reelles (texte +
# generation JSON stricte du schema de modeles Django — 18 modeles generes,
# structurellement conformes). ATTENTION : OpenRouter annonce ce modele comme
# retire le 30 septembre 2026 — a revalider avant cette date.
MODELS = {
    "primary": "dots-studio/dots-3-note-preview:free",  # verifie texte + JSON strict le 2026-08-26 ; retrait annonce 2026-09-30
    "large": "dots-studio/dots-3-note-preview:free",     # meme modele : seule variante gratuite validee a ce jour
}
DEFAULT_MODEL = MODELS["primary"]


class AIClient:
    DEFAULT_MODEL = DEFAULT_MODEL

    def __init__(self, project_path: Optional[Path] = None):
        api_key = self._resolve_api_key(project_path)
        if not api_key:
            import sys
            set_cmd = (
                r"$env:OPENROUTER_API_KEY = 'votre_cle'"
                if sys.platform == "win32"
                else "export OPENROUTER_API_KEY=votre_cle"
            )
            raise ValueError(
                "\nOPENROUTER_API_KEY introuvable.\n"
                f"Definissez-la avec : {set_cmd}\n"
                "Ou ajoutez-la dans .icd/config.yml : openrouter_api_key: votre_cle\n"
                "Cle gratuite sur : https://openrouter.ai/keys\n"
                "Modele utilise : openai/gpt-oss-20b:free (gratuit, rate-limite)."
            )
        self.client = OpenAI(api_key=api_key, base_url=OPENROUTER_BASE_URL)
        self.model = self._resolve_model(project_path)

    def _resolve_api_key(self, project_path: Optional[Path]) -> Optional[str]:
        # 1. Variable d'environnement
        key = os.getenv("OPENROUTER_API_KEY")
        if key:
            return key
        # 2. Config globale ~/.icd/config.yml
        global_cfg = self._load_global_config()
        key = global_cfg.get("openrouter_api_key")
        if key:
            return key
        # 3. Config locale du projet courant
        if project_path:
            cfg = self._load_config(project_path)
            return cfg.get("openrouter_api_key")
        return None

    def _resolve_model(self, project_path: Optional[Path]) -> str:
        if project_path:
            config = self._load_config(project_path)
            if config.get("llm_model"):
                return config["llm_model"]
        return self._load_global_config().get("llm_model", self.DEFAULT_MODEL)

    def _load_global_config(self) -> dict:
        global_config = Path.home() / ".icd" / "config.yml"
        if global_config.exists():
            return yaml.safe_load(global_config.read_text(encoding="utf-8")) or {}
        return {}

    def _load_config(self, project_path: Path) -> dict:
        config_file = project_path / ".icd" / "config.yml"
        if config_file.exists():
            return yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
        return {}

    def generate_json(self, prompt: str, system: str, max_retries: int = 3) -> dict:
        for attempt in range(max_retries):
            try:
                response = self.client.chat.completions.create(
                    model=self.model,
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": prompt},
                    ],
                    response_format={"type": "json_object"},
                    temperature=0.1,
                    max_tokens=8192,
                )
                content = response.choices[0].message.content
                if not content:
                    # Les modèles "reasoning" (ex. gpt-oss) peuvent épuiser tout le
                    # budget max_tokens en raisonnement interne avant d'écrire la
                    # réponse, laissant message.content vide.
                    if attempt == max_retries - 1:
                        raise ValueError(
                            "L'IA n'a retourné aucun contenu après 3 tentatives "
                            "(budget de raisonnement probablement épuisé). "
                            "Réessayez, ou changez de modèle via .icd/config.yml: llm_model."
                        )
                    time.sleep(1 + attempt)
                    continue
                return json.loads(content)
            except json.JSONDecodeError:
                if attempt == max_retries - 1:
                    raise ValueError("L'IA a retourné un JSON invalide après 3 tentatives.")
                time.sleep(1 + attempt)
            except RateLimitError:
                wait = 2 ** (attempt + 1)
                time.sleep(wait)
        raise RuntimeError("Impossible de générer le JSON après plusieurs tentatives.")

    def generate_text(self, prompt: str, system: str) -> str:
        response = self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            temperature=0.4,
            max_tokens=4096,
        )
        return response.choices[0].message.content
