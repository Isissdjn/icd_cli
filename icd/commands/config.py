from __future__ import annotations

from pathlib import Path

import typer
import yaml
from rich.console import Console

console = Console()

GLOBAL_CONFIG_PATH = Path.home() / ".icd" / "config.yml"


def _mask(key: str) -> str:
    if len(key) <= 10:
        return "•" * len(key)
    return f"{key[:6]}…{key[-4:]}"


def _load_global_config() -> dict:
    if GLOBAL_CONFIG_PATH.exists():
        return yaml.safe_load(GLOBAL_CONFIG_PATH.read_text(encoding="utf-8")) or {}
    return {}


def _save_global_config(data: dict) -> None:
    GLOBAL_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    GLOBAL_CONFIG_PATH.write_text(
        yaml.dump(data, default_flow_style=False, allow_unicode=True), encoding="utf-8",
    )


def config(
    show: bool = typer.Option(False, "--show", help="Affiche la configuration actuelle sans la modifier"),
) -> None:
    """Configure la clé API OpenRouter utilisée par icd create et icd explain."""
    current = _load_global_config()
    current_key = current.get("openrouter_api_key")

    console.print()
    console.print("  [bold]icd-cli[/bold]  /  config")
    console.print()

    if show:
        if current_key:
            console.print(f"  Clé configurée : [green]{_mask(current_key)}[/green]")
            console.print(f"  Modèle         : {current.get('llm_model', 'openai/gpt-oss-20b:free (défaut)')}")
        else:
            console.print("  [yellow]Aucune clé configurée.[/yellow] Relancez sans --show pour en ajouter une.")
        console.print(f"  Fichier        : {GLOBAL_CONFIG_PATH}")
        console.print()
        return

    if current_key:
        console.print(f"  Une clé est déjà configurée ({_mask(current_key)}).")
        if not typer.confirm("  La remplacer ?", default=False):
            console.print()
            raise typer.Exit(0)
        console.print()

    console.print("  Récupérez une clé gratuite sur [cyan]https://openrouter.ai/keys[/cyan]")
    key = typer.prompt("  Clé API OpenRouter", hide_input=True).strip()

    if not key:
        console.print("  [yellow]Aucune clé saisie — rien n'a été modifié.[/yellow]")
        console.print()
        raise typer.Exit(0)

    current["openrouter_api_key"] = key
    _save_global_config(current)

    console.print()
    console.print(f"  [green]Clé enregistrée[/green] dans {GLOBAL_CONFIG_PATH}")
    console.print("  Elle s'appliquera automatiquement à tous vos projets (icd create, icd explain).")
    console.print()
